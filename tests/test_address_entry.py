from __future__ import annotations

import os
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import address_entry as ae
import capture_address_video as cav


class _FakeLocator:
    def __init__(self, page: "_FakePage", selector: str, index: int = 0):
        self._page = page
        self._selector = selector
        self._index = index

    @property
    def first(self) -> "_FakeLocator":
        return _FakeLocator(self._page, self._selector, 0)

    def nth(self, idx: int) -> "_FakeLocator":
        return _FakeLocator(self._page, self._selector, idx)

    def count(self) -> int:
        return len(self._page.get_elements(self._selector))

    def _el(self) -> dict | None:
        els = self._page.get_elements(self._selector)
        if 0 <= self._index < len(els):
            return els[self._index]
        return None

    def is_visible(self) -> bool:
        el = self._el()
        return bool(el and el.get("visible", True))

    def scroll_into_view_if_needed(self) -> None:
        return None

    def bounding_box(self) -> dict[str, float] | None:
        el = self._el()
        if not el:
            return None
        return el.get("box", {"x": 100.0, "y": 200.0, "width": 160.0, "height": 32.0})

    def click(self) -> None:
        el = self._el()
        if not el:
            raise AssertionError(f"Element not found for click: {self._selector}")
        self._page.clicks.append((self._selector, el))
        if el.get("on_click"):
            el["on_click"](self._page)

    def fill(self, value: str) -> None:
        el = self._el()
        if el is not None:
            el["value"] = value

    def input_value(self) -> str:
        el = self._el()
        return str(el.get("value", "")) if el else ""

    def inner_text(self) -> str:
        el = self._el()
        return str(el.get("text", "")) if el else ""

    def select_option(self, *, label: str | None = None, value: str | None = None):
        el = self._el()
        if not el:
            return []
        if label and label in el.get("labels", []):
            el["selected"] = label
            return [label]
        if value and value in el.get("values", []):
            el["selected"] = value
            return [value]
        return []

    def evaluate(self, script: str, arg=None):
        el = self._el()
        if el and "selectedIndex" in script:
            return el.get("selected", "")
        return None


class _FakeMouse:
    def __init__(self, page: "_FakePage"):
        self._page = page

    def move(self, x: float, y: float, steps: int = 1) -> None:
        self._page.mouse_moves.append((x, y, steps))

    def click(self, x: float, y: float) -> None:
        for selector, els in list(self._page.elements.items()):
            for el in els:
                if not el.get("visible", True):
                    continue
                box = el.get("box", {"x": 100.0, "y": 200.0, "width": 160.0, "height": 32.0})
                if (
                    box["x"] <= x <= box["x"] + box["width"]
                    and box["y"] <= y <= box["y"] + box["height"]
                ):
                    self._page.focused = el
                    self._page.clicks.append((selector, el))
                    if el.get("on_click"):
                        el["on_click"](self._page)
                    return


class _FakeKeyboard:
    def __init__(self, page: "_FakePage"):
        self._page = page

    def type(self, text: str, delay: int = 0) -> None:
        if self._page.focused is None:
            return
        for ch in text:
            self._page.focused["value"] = str(self._page.focused.get("value", "")) + ch
            if self._page.on_key:
                self._page.on_key(self._page, self._page.focused)

    def press(self, key: str) -> None:
        return None


class _FakePage:
    def __init__(self, elements: dict[str, list[dict]], on_key=None):
        self.elements = elements
        self.on_key = on_key
        self.focused: dict | None = None
        self.clicks: list[tuple[str, dict]] = []
        self.mouse_moves: list[tuple[float, float, int]] = []
        self.mouse = _FakeMouse(self)
        self.keyboard = _FakeKeyboard(self)

    def get_elements(self, selector: str) -> list[dict]:
        return self.elements.get(selector, [])

    def locator(self, selector: str) -> _FakeLocator:
        return _FakeLocator(self, selector)

    def evaluate(self, script: str, arg=None):
        if "hausnummer" in script.lower() and 'input[name="street[1]"]' in self.elements:
            return 'input[name="street[1]"]'
        return None


def test_suggestion_matching_and_selector_building():
    assert ae.suggestion_matches_target("  Berlin  ", "berlin") is True
    assert ae.suggestion_matches_target("München-Nord", "München") is False
    assert ae.suggestion_matches_target("Hauptstraße, Regensburg", "Hauptstraße") is True
    assert ae.suggestion_matches_target("Hauptstr., Berlin", "Hauptstraße") is True
    assert ae.suggestion_matches_target("Hauptstr. 5, Berlin", "Hauptstraße") is False
    selectors = ae.build_suggestion_selectors(".my-qwfv-item")
    assert selectors[0] == ".my-qwfv-item"
    assert '[role="option"]' in selectors


def test_is_address_complete_and_merge_never_overwrites_existing_columns():
    incomplete = {"postcode": "10115", "city": "", "street": "Hauptstraße", "house_no": None}
    assert ae.is_address_complete(incomplete) is False

    merged = ae.merge_missing_address_fields(
        incomplete,
        {
            "postcode": "99999",
            "city": "Berlin",
            "street": "Nebenstraße",
            "house_no": "12",
            "country": "Deutschland",
        },
    )
    assert merged == {
        "postcode": "10115",
        "city": "Berlin",
        "street": "Hauptstraße",
        "house_no": "12",
        "country": "Deutschland",
    }
    assert ae.is_address_complete(merged) is True


def test_perform_address_entry_with_city_autofill():
    city_el = {"value": "", "box": {"x": 100.0, "y": 260.0, "width": 180.0, "height": 30.0}}
    street_el = {"value": "", "box": {"x": 100.0, "y": 320.0, "width": 180.0, "height": 30.0}}
    postcode_el = {"value": "", "box": {"x": 100.0, "y": 200.0, "width": 180.0, "height": 30.0}}
    suggestion_el = {
        "visible": False,
        "text": "Friedrichstraße",
        "box": {"x": 100.0, "y": 360.0, "width": 180.0, "height": 28.0},
        "on_click": lambda pg: (
            street_el.__setitem__("value", "Friedrichstraße"),
            suggestion_el.__setitem__("visible", False),
        ),
    }

    def on_key(pg: _FakePage, focused: dict):
        if focused is postcode_el and focused["value"] == "10117":
            city_el["value"] = "Berlin"
        if focused is street_el and focused["value"].lower().startswith("fr"):
            suggestion_el["visible"] = True

    page = _FakePage(
        elements={
            'select[name="country_id"]': [
                {"labels": ["Deutschland"], "values": ["DE"], "box": {"x": 100.0, "y": 140.0, "width": 180.0, "height": 30.0}}
            ],
            'input[name="postcode"]': [postcode_el],
            'input[name="city"]': [city_el],
            'input[name="street[0]"]': [street_el],
            '[role="option"]': [suggestion_el],
        },
        on_key=on_key,
    )

    pauses: list[float] = []
    outcome = ae.perform_address_entry_scenario(
        page,
        postcode="10117",
        city="Berlin",
        street="Friedrichstraße",
        house_no="12",
        min_delay_ms=500,
        max_delay_ms=700,
        autofill_wait_ms=300,
        sleep_fn=pauses.append,
    )

    assert outcome.country == "Deutschland"
    assert outcome.city_autofilled is True
    assert outcome.city_suggested is False
    assert outcome.street_suggested is True
    assert outcome.final_postcode == "10117"
    assert outcome.final_city == "Berlin"
    assert outcome.final_street == "Friedrichstraße 12"
    assert any(0.5 <= d <= 0.7 for d in pauses)


def test_perform_address_entry_city_by_letters_when_not_autofilled():
    city_el = {"value": "", "box": {"x": 100.0, "y": 260.0, "width": 180.0, "height": 30.0}}
    street_el = {"value": "", "box": {"x": 100.0, "y": 320.0, "width": 180.0, "height": 30.0}}
    postcode_el = {"value": "", "box": {"x": 100.0, "y": 200.0, "width": 180.0, "height": 30.0}}
    city_opt = {
        "visible": False,
        "text": "Hamburg",
        "box": {"x": 100.0, "y": 295.0, "width": 180.0, "height": 24.0},
        "on_click": lambda pg: (
            city_el.__setitem__("value", "Hamburg"),
            city_opt.__setitem__("visible", False),
        ),
    }
    street_opt = {
        "visible": False,
        "text": "Mönckebergstraße",
        "box": {"x": 100.0, "y": 360.0, "width": 180.0, "height": 24.0},
        "on_click": lambda pg: (
            street_el.__setitem__("value", "Mönckebergstraße"),
            street_opt.__setitem__("visible", False),
        ),
    }

    def on_key(pg: _FakePage, focused: dict):
        if focused is city_el and focused["value"].lower().startswith("ha"):
            city_opt["visible"] = True
        if focused is street_el and focused["value"].lower().startswith("mö"):
            street_opt["visible"] = True

    page = _FakePage(
        elements={
            'select[name="country_id"]': [
                {"labels": ["Deutschland"], "values": ["DE"], "box": {"x": 100.0, "y": 140.0, "width": 180.0, "height": 30.0}}
            ],
            'input[name="postcode"]': [postcode_el],
            'input[name="city"]': [city_el],
            'input[name="street[0]"]': [street_el],
            '[role="option"]': [city_opt, street_opt],
        },
        on_key=on_key,
    )

    pauses: list[float] = []
    outcome = ae.perform_address_entry_scenario(
        page,
        postcode="20095",
        city="Hamburg",
        street="Mönckebergstraße",
        house_no="7",
        min_delay_ms=500,
        max_delay_ms=700,
        autofill_wait_ms=100,
        sleep_fn=pauses.append,
    )

    assert outcome.city_autofilled is False
    assert outcome.city_suggested is True
    assert outcome.street_suggested is True
    assert outcome.final_city == "Hamburg"
    assert outcome.final_street == "Mönckebergstraße 7"
    assert sum(1 for d in pauses if 0.5 <= d <= 0.7) == 4


def test_perform_address_entry_with_separate_house_number_field():
    city_el = {"value": "", "box": {"x": 100.0, "y": 260.0, "width": 180.0, "height": 30.0}}
    street_el = {"value": "", "box": {"x": 100.0, "y": 320.0, "width": 180.0, "height": 30.0}}
    house_el = {"value": "", "box": {"x": 300.0, "y": 320.0, "width": 80.0, "height": 30.0}}
    postcode_el = {"value": "", "box": {"x": 100.0, "y": 200.0, "width": 180.0, "height": 30.0}}
    street_opt = {
        "visible": False,
        "text": "Hauptstraße",
        "box": {"x": 100.0, "y": 360.0, "width": 180.0, "height": 24.0},
        "on_click": lambda pg: (
            street_el.__setitem__("value", "Hauptstraße"),
            street_opt.__setitem__("visible", False),
        ),
    }

    def on_key(pg: _FakePage, focused: dict):
        if focused is postcode_el and focused["value"] == "80331":
            city_el["value"] = "München"
        if focused is street_el and focused["value"].lower().startswith("h"):
            street_opt["visible"] = True

    page = _FakePage(
        elements={
            'select[name="country_id"]': [
                {"labels": ["Deutschland"], "values": ["DE"], "box": {"x": 100.0, "y": 140.0, "width": 180.0, "height": 30.0}}
            ],
            'input[name="postcode"]': [postcode_el],
            'input[name="city"]': [city_el],
            'input[name="street[0]"]': [street_el],
            'input[name*="house_no"]': [house_el],
            '[role="option"]': [street_opt],
        },
        on_key=on_key,
    )

    outcome = ae.perform_address_entry_scenario(
        page,
        postcode="80331",
        city="München",
        street="Hauptstraße",
        house_no="42a",
        autofill_wait_ms=200,
        sleep_fn=lambda _: None,
    )

    assert outcome.final_street == "Hauptstraße"
    assert house_el["value"] == "42a"


def test_perform_address_entry_with_label_detected_hausnummer_field():
    city_el = {"value": "", "box": {"x": 100.0, "y": 260.0, "width": 180.0, "height": 30.0}}
    street_el = {"value": "", "box": {"x": 100.0, "y": 320.0, "width": 180.0, "height": 30.0}}
    street1_house_el = {"value": "", "box": {"x": 300.0, "y": 320.0, "width": 80.0, "height": 30.0}}
    postcode_el = {"value": "", "box": {"x": 100.0, "y": 200.0, "width": 180.0, "height": 30.0}}
    street_opt = {
        "visible": False,
        "text": "Am Mittelhafen",
        "box": {"x": 100.0, "y": 360.0, "width": 180.0, "height": 24.0},
        "on_click": lambda pg: (
            street_el.__setitem__("value", "Am Mittelhafen"),
            street_opt.__setitem__("visible", False),
        ),
    }

    def on_key(pg: _FakePage, focused: dict):
        if focused is postcode_el and focused["value"] == "48155":
            city_el["value"] = "Münster"
        if focused is street_el and focused["value"].lower().startswith("am"):
            street_opt["visible"] = True

    page = _FakePage(
        elements={
            'select[name="country_id"]': [
                {"labels": ["Deutschland"], "values": ["DE"], "box": {"x": 100.0, "y": 140.0, "width": 180.0, "height": 30.0}}
            ],
            'input[name="postcode"]': [postcode_el],
            'input[name="city"]': [city_el],
            'input[name="street[0]"]': [street_el],
            'input[name="street[1]"]': [street1_house_el],
            '[role="option"]': [street_opt],
        },
        on_key=on_key,
    )

    outcome = ae.perform_address_entry_scenario(
        page,
        postcode="48155",
        city="Münster",
        street="Am Mittelhafen",
        house_no="56",
        autofill_wait_ms=200,
        sleep_fn=lambda _: None,
    )

    assert outcome.final_street == "Am Mittelhafen"
    assert street1_house_el["value"] == "56"


def test_ensure_extension_installed_handles_nested_and_zip_download(tmp_path: Path):
    ext_root = tmp_path / "ext"
    nested = ext_root / "inner"
    nested.mkdir(parents=True)
    (nested / "manifest.json").write_text('{"manifest_version": 3}', encoding="utf-8")

    found = cav.ensure_extension_installed(ext_root, auto_download=False)
    assert found == nested.resolve()

    missing_root = tmp_path / "missing_ext"
    with pytest.raises(FileNotFoundError):
        cav.ensure_extension_installed(missing_root, auto_download=False)

    zip_buf_path = tmp_path / "sample_ext.zip"
    with zipfile.ZipFile(zip_buf_path, "w") as zf:
        zf.writestr("qwfv/manifest.json", '{"manifest_version": 3, "name": "QWFV"}')

    fake_resp = SimpleNamespace(content=zip_buf_path.read_bytes(), raise_for_status=lambda: None)
    dl_target = tmp_path / "downloaded_ext"
    with patch("capture_address_video.requests.get", return_value=fake_resp):
        resolved = cav.ensure_extension_installed(dl_target, auto_download=True)
    assert resolved == (dl_target / "qwfv").resolve()


def test_verify_extension_loaded_and_parse_args(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    ctx_ok = SimpleNamespace(
        service_workers=[SimpleNamespace(url="chrome-extension://abcdefghijklmnop/background.js")]
    )
    assert cav.verify_extension_loaded(ctx_ok) == "abcdefghijklmnop"

    content_only_ext = tmp_path / "qwfv_content_only"
    content_only_ext.mkdir()
    (content_only_ext / "manifest.json").write_text(
        '{"manifest_version": 3, "name": "qWFV", "content_scripts": [{"matches": ["<all_urls>"], "js": ["content.bundle.js"]}]}',
        encoding="utf-8",
    )
    fake_ext_page = SimpleNamespace(
        goto=lambda *args, **kwargs: None,
        wait_for_timeout=lambda *args, **kwargs: None,
        evaluate=lambda script, expected_name=None: "qwfv_ext_id_123",
    )
    ctx_content_only = SimpleNamespace(
        service_workers=[],
        pages=[fake_ext_page],
    )
    assert cav.verify_extension_loaded(ctx_content_only, ext_dir=content_only_ext) == "qwfv_ext_id_123"

    ctx_empty = SimpleNamespace(
        service_workers=[],
        pages=[],
        wait_for_event=lambda *args, **kwargs: (_ for _ in ()).throw(TimeoutError("no worker")),
    )
    with pytest.raises(RuntimeError):
        cav.verify_extension_loaded(ctx_empty, timeout_ms=200)

    env_file = tmp_path / "qwfv.env"
    env_file.write_text("QWFV_SERVER_URL=http://localhost:9000\nQWFV_STOP_ON_FIRST=true\n", encoding="utf-8")
    monkeypatch.delenv("QWFV_SERVER_URL", raising=False)
    monkeypatch.delenv("QWFV_STOP_ON_FIRST", raising=False)

    def _fake_load(path=".env"):
        os.environ["QWFV_SERVER_URL"] = "http://localhost:9000"
        os.environ["QWFV_STOP_ON_FIRST"] = "true"

    with patch.object(cav, "load_dotenv_file", side_effect=_fake_load):
        args = cav.parse_args(
            [
                "--env-file",
                str(env_file),
                "--domains-file",
                "mentor_domains.txt",
                "--filename-prefix",
                "Ivanov",
                "--agent-fallback",
            ]
        )
    assert args.server == "http://localhost:9000"
    assert args.stop_on_first is True
    assert args.domains_file == "mentor_domains.txt"
    assert args.filename_prefix == "Ivanov"
    assert args.agent_fallback is True
    assert cav.sanitize_company_filename("ACME GmbH & Co.") == "ACME_GmbH___Co_"
    assert cav.build_video_stem("cloer.de", "Ivanov") == "Ivanov_cloer_de"
    assert cav.build_video_stem("cloer.de", None) == "cloer_de"

    domains_path = tmp_path / "domains.txt"
    domains_path.write_text("# list\ncloer.de\n\ncorso.de\ncloer.de\n", encoding="utf-8")
    assert cav.load_domains_file(domains_path) == ["cloer.de", "corso.de"]


def test_run_task4_agent_to_checkout_works_inside_running_event_loop():
    import asyncio
    import sys
    import types

    calls: list[str] = []

    class _FakeBrowser:
        def __init__(self, cdp_url: str, keep_alive: bool = True):
            calls.append(f"browser:{cdp_url}:{keep_alive}")

        async def stop(self):
            calls.append("stop")

    class _FakeAgent:
        def __init__(self, task: str, llm, browser, tools):
            calls.append(f"agent:{task[:10]}")

    async def _fake_wait(cdp_url: str):
        calls.append(f"wait:{cdp_url}")

    async def _fake_run(agent, max_steps: int, timeout_sec: int):
        calls.append(f"run:{max_steps}:{timeout_sec}")

    fake_task4 = types.SimpleNamespace(
        Agent=_FakeAgent,
        Browser=_FakeBrowser,
        tools=[],
        resolve_llm=lambda *a, **kw: ("deepseek", "fake-model"),
        extract_host=lambda u: "cloer.de",
        wait_for_cdp_ready=_fake_wait,
        build_agent_task_prompt=lambda u: f"go to {u}",
        _run_agent_with_timeout=_fake_run,
        _cdp_url="",
        _current_url="",
        _allowed_hosts=set(),
    )

    async def _outer():
        with patch.dict(sys.modules, {"magento_cart_agent": fake_task4}):
            cav._run_task4_agent_to_checkout(9222, "https://cloer.de", max_steps=10, timeout_sec=30)

    asyncio.run(_outer())
    assert "wait:http://127.0.0.1:9222" in calls
    assert "run:10:30" in calls
    assert "stop" in calls


def test_navigate_to_checkout_waits_when_agent_already_on_checkout():
    polls = {"count": 0}
    checkout_page = SimpleNamespace(
        url="https://cuttools.de/checkout/#shipping",
        evaluate=lambda *a, **kw: None,
    )
    checkout_page.context = SimpleNamespace(pages=[checkout_page])

    def _fake_find(pg):
        polls["count"] += 1
        if polls["count"] >= 2:
            return checkout_page
        return None

    with (
        patch.object(cav, "_run_task4_agent_to_checkout"),
        patch.object(cav, "_find_checkout_page_in_context", side_effect=_fake_find),
        patch.object(cav, "_dismiss_overlays"),
        patch.object(cav, "_scroll_address_form_into_view"),
        patch.object(cav, "_open_checkout_page", side_effect=AssertionError("should not navigate away")),
        patch("capture_address_video.time.sleep", return_value=None),
    ):
        ok, platform, err = cav.navigate_to_checkout_address_form(
            checkout_page,
            "https://cuttools.de",
            use_agent=True,
        )

    assert ok is True
    assert platform == "magento"
    assert err is None
    assert polls["count"] >= 2


def test_reveal_manual_address_fields_runs_and_handles_errors():
    scripts: list[str] = []
    ok_page = SimpleNamespace(evaluate=lambda s: scripts.append(s))
    ae.reveal_manual_address_fields(ok_page)
    assert len(scripts) == 1
    assert "uiRegistry" in scripts[0]

    bad_page = SimpleNamespace(evaluate=lambda s: (_ for _ in ()).throw(RuntimeError("boom")))
    ae.reveal_manual_address_fields(bad_page)
