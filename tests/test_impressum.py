import json
from unittest.mock import MagicMock

import pytest

import impressum
from impressum import CompanyStatus, DeepSeekTransportError


def test_normalize_url():
    assert impressum.normalize_url(None) is None
    assert impressum.normalize_url("   ") is None
    assert impressum.normalize_url("www.example.de") == "https://www.example.de"
    assert impressum.normalize_url("https://acme-gmbh.de/path") == "https://acme-gmbh.de/path"
    assert impressum.normalize_url("http://example.org") == "http://example.org"


def test_validate_public_http_url_blocks_private_and_bad_schemes():
    assert impressum.validate_public_http_url("https://www.acme-gmbh.de") == "https://www.acme-gmbh.de"
    with pytest.raises(ValueError):
        impressum.validate_public_http_url("file:///etc/passwd")
    with pytest.raises(ValueError):
        impressum.validate_public_http_url("http://127.0.0.1/admin")
    with pytest.raises(ValueError):
        impressum.validate_public_http_url("http://169.254.169.254/latest/meta-data/")
    with pytest.raises(ValueError):
        impressum.validate_public_http_url("http://localhost:8000")


def test_find_impressum_link_text_priority_and_href_fallback():
    html_text_match = """
    <html><body>
      <a href="/about">Über uns</a>
      <a href="/legal/contact">  Impressum  </a>
      <a href="/impressum-alt">Legal Note</a>
    </body></html>
    """
    assert (
        impressum.find_impressum_link(html_text_match, "https://example.de/home")
        == "https://example.de/legal/contact"
    )

    html_href_fallback = """
    <html><body>
      <a href="/about">About</a>
      <a href="../de/impressum.html">Rechtliche Hinweise</a>
    </body></html>
    """
    assert (
        impressum.find_impressum_link(html_href_fallback, "https://example.de/en/index.html")
        == "https://example.de/de/impressum.html"
    )

    html_none = '<html><body><a href="/kontakt">Kontakt</a></body></html>'
    assert impressum.find_impressum_link(html_none, "https://example.de") is None


def test_extract_visible_text_strips_boilerplate_tags():
    html = """
    <html>
      <head><style>.x{color:red}</style><script>var a=1;</script></head>
      <body>
        <header><nav>Menu Home Kontakt</nav></header>
        <main>
          <h1>Impressum</h1>
          <p>ACME GmbH</p>
          <p>Hauptstraße 12, 10115 Berlin</p>
        </main>
        <footer>© 2026 ACME</footer>
      </body>
    </html>
    """
    text = impressum.extract_visible_text(html)
    assert "ACME GmbH" in text
    assert "Hauptstraße 12, 10115 Berlin" in text
    assert "var a=1" not in text
    assert "Menu Home Kontakt" not in text


def test_optimize_under_threshold_unchanged():
    short = "Impressum\nACME GmbH\nTel: +49 30 123456\nE-Mail: info@acme.de"
    res = impressum.optimize_impressum_text(short, max_chars=8000)
    assert res.text == short
    assert res.strategy == "under_threshold"
    assert res.original_chars == res.optimized_chars


def test_optimize_over_threshold_cuts_head_and_tail_preserving_legal_block():
    head_noise = ("Cookie-Einstellungen\nMenü\nDeutsch\n" + ("Lorem ipsum dolor sit amet. " * 200))
    legal_block = (
        "\nImpressum\n"
        "Angaben gemäß § 5 TMG\n"
        "ACME Tech GmbH\n"
        "Main Street 12\n"
        "10115 Berlin\n"
        "Tel: +49 30 9876543\n"
        "E-Mail: legal@acme-tech.de\n"
        "Registergericht: Amtsgericht Charlottenburg, HRB 123456\n"
        "USt-IdNr.: DE123456789\n"
        "Geschäftsführer: Max Mustermann\n"
    )
    tail_noise = ("\nDatenschutz\nAGB\n" + ("Allgemeine Hinweise und Marketingtext. " * 300))
    full_text = head_noise + legal_block + tail_noise

    assert len(full_text) > 8000
    res = impressum.optimize_impressum_text(full_text, max_chars=8000)

    assert res.optimized_chars <= 8000
    assert res.optimized_tokens < res.original_tokens
    assert "ACME Tech GmbH" in res.text
    assert "HRB 123456" in res.text
    assert "DE123456789" in res.text
    assert "legal@acme-tech.de" in res.text


def test_evaluate_extraction_status_codes():
    # 2: PARSING_FAILED on empty / all-null dict
    s_empty, fields_empty = impressum.evaluate_extraction({}, "ACME GmbH")
    assert s_empty == CompanyStatus.PARSING_FAILED
    assert fields_empty["legal_name"] is None

    s_nulls, _ = impressum.evaluate_extraction(
        {
            "company_name": None,
            "postal_address": {"street": None, "house_no": None, "postcode": None, "city": None, "country": None},
            "handelsregister": None,
            "vat_number": None,
            "phone": None,
            "email": None,
            "responsible_person": None,
        },
        "ACME GmbH",
    )
    assert s_nulls == CompanyStatus.PARSING_FAILED

    # 3: ADDRESS_INCOMPLETE when fields exist but postcode/city/street/house_no missing
    s_inc, fields_inc = impressum.evaluate_extraction(
        {
            "company_name": "ACME GmbH",
            "postal_address": {"street": "Main St", "house_no": None, "postcode": "10115", "city": "Berlin", "country": None},
            "email": "INFO@ACME.DE",
        },
        "ACME CSV",
    )
    assert s_inc == CompanyStatus.ADDRESS_INCOMPLETE
    assert fields_inc["email"] == "info@acme.de"
    assert fields_inc["postal_address"] == "Main St, 10115 Berlin"

    # 0: OK when all 4 address components are present (country optional)
    s_ok, fields_ok = impressum.evaluate_extraction(
        {
            "company_name": None,
            "postal_address": {"street": "Main St", "house_no": "12", "postcode": "10115", "city": "Berlin", "country": None},
            "vat_number": "DE123456789",
        },
        "ACME CSV",
    )
    assert s_ok == CompanyStatus.OK
    assert fields_ok["legal_name"] == "ACME CSV"
    assert fields_ok["postal_address"] == "Main St 12, 10115 Berlin"


def test_deepseek_client_retries_on_blank_then_parses_json(monkeypatch):
    monkeypatch.setattr(impressum.time, "sleep", lambda _: None)

    resp_blank = MagicMock()
    resp_blank.status_code = 200
    resp_blank.json.return_value = {"choices": [{"message": {"content": "   "}}]}

    valid_obj = {
        "company_name": "ACME GmbH",
        "postal_address": {"street": "Main St", "house_no": "12", "postcode": "10115", "city": "Berlin", "country": "Germany"},
        "handelsregister": "HRB 12345",
        "vat_number": "DE123456789",
        "phone": "+49 30 1234",
        "email": "info@acme.de",
        "responsible_person": "Max Mustermann",
    }
    resp_ok = MagicMock()
    resp_ok.status_code = 200
    resp_ok.json.return_value = {"choices": [{"message": {"content": json.dumps(valid_obj)}}]}

    session = MagicMock()
    session.post.side_effect = [resp_blank, resp_ok]

    parsed = impressum.extract_impressum_with_deepseek(
        "Impressum text",
        api_key="test-key",
        session=session,
    )
    assert parsed["company_name"] == "ACME GmbH"
    assert session.post.call_count == 2
    sent_payload = session.post.call_args.kwargs["json"]
    assert sent_payload["response_format"] == {"type": "json_object"}
    assert "json" in sent_payload["messages"][0]["content"].lower()


def test_deepseek_client_raises_transport_error_on_http_500():
    resp_err = MagicMock()
    resp_err.status_code = 500
    resp_err.text = "Internal Server Error"
    session = MagicMock()
    session.post.return_value = resp_err

    with pytest.raises(DeepSeekTransportError):
        impressum.extract_impressum_with_deepseek(
            "Impressum text",
            api_key="test-key",
            session=session,
        )
