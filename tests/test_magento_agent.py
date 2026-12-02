from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

import magento_cart_agent as agent_mod


def test_normalize_url_prepends_https_for_bare_domain():
    assert agent_mod.normalize_url("rupp-onlineshop.de") == "https://rupp-onlineshop.de"
    assert agent_mod.normalize_url("  https://samenfest.de/shop  ") == "https://samenfest.de/shop"
    assert agent_mod.normalize_url("http://example.de") == "http://example.de"


def test_load_urls_skips_comments_and_blank_lines(tmp_path: Path):
    urls_file = tmp_path / "urls.txt"
    urls_file.write_text(
        "# header comment\n\nrupp-onlineshop.de\n  # indented\nhttps://samenfest.de\n",
        encoding="utf-8",
    )
    assert agent_mod.load_urls(urls_file) == [
        "https://rupp-onlineshop.de",
        "https://samenfest.de",
    ]


def test_hosts_match_allows_www_and_subdomains_but_rejects_other_domains():
    assert agent_mod.hosts_match("https://www.rupp-onlineshop.de/checkout", "https://rupp-onlineshop.de")
    assert agent_mod.hosts_match("https://shop.rupp-onlineshop.de/cart", "https://rupp-onlineshop.de")
    assert not agent_mod.hosts_match("https://samenfest.de/checkout", "https://rupp-onlineshop.de")
    assert not agent_mod.hosts_match("about:blank", "https://rupp-onlineshop.de")


def test_parse_mage_cache_result_variants():
    assert agent_mod.parse_mage_cache_result({"found": False}) == {
        "found": False,
        "in_cart": False,
        "summary_count": 0,
        "items_count": 0,
        "subtotal": 0.0,
        "skus": [],
    }

    parsed = agent_mod.parse_mage_cache_result(
        {
            "found": True,
            "cart": {
                "summary_count": 2,
                "subtotalAmount": 29.95,
                "items": [
                    {"product_sku": "SKU-1", "qty": 1},
                    {"sku": "SKU-2", "qty": 1},
                ],
            },
        }
    )
    assert parsed == {
        "found": True,
        "in_cart": True,
        "summary_count": 2,
        "items_count": 2,
        "subtotal": 29.95,
        "skus": ["SKU-1", "SKU-2"],
    }


def test_detect_cloudflare_signals():
    blocked_title = agent_mod.detect_cloudflare_signals(
        title="Just a moment...",
        cookies=[{"name": "__cf_bm"}],
        status_code=403,
        headers={"Server": "cloudflare"},
        has_challenge_dom=True,
    )
    assert blocked_title["blocked"] is True
    assert "dom:challenge" in blocked_title["markers"]
    assert "http:403:cloudflare" in blocked_title["markers"]
    assert "cookie:__cf_bm" in blocked_title["markers"]

    normal_cdn = agent_mod.detect_cloudflare_signals(
        title="Rupp Onlineshop",
        html="<html><body><h1>Shop</h1></body></html>",
        cookies=[{"name": "__cf_bm"}],
        status_code=200,
        headers={"Server": "cloudflare"},
    )
    assert normal_cdn["blocked"] is False
    assert normal_cdn["markers"] == ["cookie:__cf_bm"]


def test_detect_platform_signals():
    assert (
        agent_mod.detect_platform_signals(
            html='<script type="text/x-magento-init"></script>',
            mage_cache_found=True,
        )
        == "magento"
    )
    assert (
        agent_mod.detect_platform_signals(
            html='<script src="https://cdn.shopify.com/s/files/cart.js"></script>',
            globals_info={"shopify": True},
        )
        == "shopify"
    )
    assert (
        agent_mod.detect_platform_signals(
            html='<link rel="stylesheet" href="/wp-content/plugins/woocommerce/style.css">',
        )
        == "woocommerce"
    )
    assert (
        agent_mod.detect_platform_signals(
            html='<div class="sw-cms">Shopware</div>',
            globals_info={"shopware": True},
        )
        == "shopware"
    )
    assert (
        agent_mod.detect_platform_signals(
            html='<body class="jtl-shop-page" data-jtl="1"></body>',
        )
        == "jtl"
    )


def test_resolve_llm_prefers_deepseek_flash(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-placeholder")
    provider, model_str = agent_mod.resolve_llm("auto", None, None)
    assert provider == "deepseek"
    assert model_str == "deepseek:deepseek-flash"

    provider2, model_str2 = agent_mod.resolve_llm("deepseek", "deepseek-chat", None)
    assert provider2 == "deepseek"
    assert model_str2 == "deepseek:deepseek-chat"


def test_parse_proxy_and_screenshot_path():
    assert agent_mod.parse_proxy_config("http://user:pass@127.0.0.1:8080") == {
        "server": "http://127.0.0.1:8080",
        "username": "user",
        "password": "pass",
    }
    shot = agent_mod.build_screenshot_path("checkout_screenshots", 1, "https://www.rupp-onlineshop.de/checkout/")
    assert shot == Path("checkout_screenshots") / "01_www.rupp-onlineshop.de.png"


def test_verify_magento_cart_uses_cdp_ground_truth(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(agent_mod, "_cdp_url", "http://127.0.0.1:9222")
    monkeypatch.setattr(agent_mod, "_current_url", "https://rupp-onlineshop.de")
    monkeypatch.setattr(agent_mod, "_allowed_hosts", {"rupp-onlineshop.de"})

    mock_reader = AsyncMock(
        return_value={
            "found": True,
            "in_cart": True,
            "summary_count": 1,
            "items_count": 1,
            "subtotal": 19.99,
            "skus": ["1234"],
        }
    )
    monkeypatch.setattr(agent_mod, "read_magento_cart_over_cdp", mock_reader)

    raw = asyncio.run(agent_mod.verify_magento_cart())
    data = json.loads(raw)
    assert data == {
        "in_cart": True,
        "summary_count": 1,
        "items_count": 1,
        "subtotal": 19.99,
        "skus": ["1234"],
    }


def test_parse_args_preloads_env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    env_file = tmp_path / "custom.env"
    env_file.write_text("MAGENTO_CDP_PORT=9333\nMAGENTO_CHANNEL=msedge\n", encoding="utf-8")
    monkeypatch.delenv("MAGENTO_CDP_PORT", raising=False)
    monkeypatch.delenv("MAGENTO_CHANNEL", raising=False)

    with patch.object(
        agent_mod,
        "load_dotenv",
        side_effect=lambda p=None, override=False: os.environ.update(
            {"MAGENTO_CDP_PORT": "9333", "MAGENTO_CHANNEL": "msedge"}
        ),
    ):
        args = agent_mod.parse_args(["--env-file", str(env_file)])
    assert args.cdp_port == 9333
    assert args.channel == "msedge"
