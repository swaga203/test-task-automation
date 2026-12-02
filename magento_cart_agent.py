from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Sequence

try:
    from dotenv import load_dotenv
except ImportError:
    def load_dotenv(*_args: Any, **_kwargs: Any) -> bool:
        return False

try:
    from browser_use import Agent, Browser, Tools
except ImportError:
    Agent = None
    Browser = None

    class _FallbackTools:
        def action(self, *_args: Any, **_kwargs: Any):
            def _decorator(fn):
                return fn

            return _decorator

    Tools = _FallbackTools


LOGGER = logging.getLogger("magento_cart_agent")

MAGE_CACHE_JS = """(() => {
    const raw = localStorage.getItem('mage-cache-storage');
    if (raw == null) return { found: false };
    const data = JSON.parse(raw);
    return { found: true, cart: (data && data.cart) ? data.cart : null };
})()"""

PAGE_INSPECT_JS = """(() => {
    const html = document.documentElement ? document.documentElement.outerHTML.slice(0, 120000) : '';
    const lsKeys = [];
    try {
        for (let i = 0; i < localStorage.length; i++) {
            const k = localStorage.key(i);
            if (k) lsKeys.push(k);
        }
    } catch (e) {}
    const hasChallengeForm = Boolean(
        document.querySelector('#challenge-form, #challenge-running, .cf-turnstile, iframe[src*="challenges.cloudflare.com"]')
    );
    const globals = {
        shopify: typeof window.Shopify !== 'undefined',
        shopware: typeof window.shopware !== 'undefined',
        woocommerce: typeof window.wc_add_to_cart_params !== 'undefined' || typeof window.woocommerce_params !== 'undefined',
        magento: Boolean(document.querySelector('script[type="text/x-magento-init"], input[name="form_key"]'))
    };
    return {
        url: window.location.href,
        title: document.title || '',
        html,
        localStorageKeys: lsKeys,
        hasChallengeForm,
        globals
    };
})()"""

STEALTH_INIT_SCRIPT = """
(() => {
    Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
    Object.defineProperty(navigator, 'languages', { get: () => ['de-DE', 'de', 'en-US', 'en'] });
    Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] });
    if (!window.chrome) {
        window.chrome = { runtime: {} };
    }
    if (window.navigator.permissions && window.navigator.permissions.query) {
        const origQuery = window.navigator.permissions.query.bind(window.navigator.permissions);
        window.navigator.permissions.query = (params) => (
            params && params.name === 'notifications'
                ? Promise.resolve({ state: Notification.permission })
                : origQuery(params)
        );
    }
})();
"""

CHECKOUT_URL_TOKENS = ("checkout", "onepage", "kasse", "cassa")
KNOWN_NON_MAGENTO_PLATFORMS = (
    "shopify",
    "woocommerce",
    "shopware",
    "jtl",
    "prestashop",
    "oxid",
    "bigcommerce",
    "wix",
    "squarespace",
)

_cdp_url: str = ""
_current_url: str = ""
_allowed_hosts: set[str] = set()

tools = Tools()


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def load_env_from_argv(argv: Sequence[str] | None = None) -> str | None:
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--env-file", default=os.environ.get("MAGENTO_ENV_FILE", ".env"))
    pre_args, _ = pre.parse_known_args(list(argv) if argv is not None else None)
    env_file = pre_args.env_file
    if env_file and os.path.exists(env_file):
        load_dotenv(env_file, override=False)
    elif env_file == ".env":
        load_dotenv(override=False)
    return env_file


def _env_bool(name: str, default: bool = False) -> bool:
    val = os.environ.get(name)
    if val is None:
        return default
    return val.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    val = os.environ.get(name)
    if not val:
        return default
    try:
        return int(val.strip())
    except ValueError:
        return default


def normalize_url(url: str) -> str:
    cleaned = url.strip()
    if not cleaned:
        return ""
    return cleaned if "://" in cleaned else "https://" + cleaned


def load_urls(path: str | Path) -> list[str]:
    file_path = Path(path)
    if not file_path.exists():
        raise FileNotFoundError(f"URLs file not found: {file_path}")
    urls: list[str] = []
    for raw_line in file_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        urls.append(normalize_url(line))
    return urls


def extract_host(url: str) -> str:
    if not url:
        return ""
    parsed = urllib.parse.urlparse(url if "://" in url else f"https://{url}")
    return (parsed.hostname or "").lower().rstrip(".")


def _strip_www(host: str) -> str:
    return host[4:] if host.startswith("www.") else host


def hosts_match(page_url: str, target_url: str, extra_hosts: set[str] | None = None) -> bool:
    page_host = extract_host(page_url)
    if not page_host:
        return False

    candidate_hosts: set[str] = set()
    target_host = extract_host(target_url)
    if target_host:
        candidate_hosts.add(target_host)
    if extra_hosts:
        candidate_hosts.update(h.lower().rstrip(".") for h in extra_hosts if h)

    for cand in candidate_hosts:
        core_page = _strip_www(page_host)
        core_cand = _strip_www(cand)
        if (
            page_host == cand
            or core_page == core_cand
            or core_page.endswith(f".{core_cand}")
            or core_cand.endswith(f".{core_page}")
        ):
            return True
    return False


def _to_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        match = re.search(r"-?\d+", value)
        if match:
            try:
                return int(match.group(0))
            except ValueError:
                return default
    return default


def _to_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        cleaned = re.sub(r"[^\d.,-]", "", value).replace(",", ".")
        if cleaned:
            try:
                return float(cleaned)
            except ValueError:
                return default
    return default


def parse_mage_cache_result(raw_eval: Any) -> dict[str, Any]:
    empty = {
        "found": False,
        "in_cart": False,
        "summary_count": 0,
        "items_count": 0,
        "subtotal": 0.0,
        "skus": [],
    }
    if not isinstance(raw_eval, dict) or not raw_eval.get("found"):
        return empty

    cart = raw_eval.get("cart")
    if not isinstance(cart, dict):
        return {**empty, "found": True}

    summary_count = _to_int(cart.get("summary_count"), 0)
    raw_items = cart.get("items")
    items = raw_items if isinstance(raw_items, list) else []
    items_count = len(items)

    skus: list[str] = []
    for item in items:
        if isinstance(item, dict):
            sku = item.get("product_sku") or item.get("sku")
            if sku is not None:
                sku_str = str(sku).strip()
                if sku_str and sku_str not in skus:
                    skus.append(sku_str)

    subtotal = _to_float(cart.get("subtotalAmount"), -1.0)
    if subtotal < 0:
        subtotal = _to_float(cart.get("subtotal"), 0.0)

    in_cart = summary_count > 0 or items_count > 0
    return {
        "found": True,
        "in_cart": in_cart,
        "summary_count": summary_count,
        "items_count": items_count,
        "subtotal": round(subtotal, 2),
        "skus": skus,
    }


def sanitize_domain_filename(url: str) -> str:
    host = extract_host(url) or "unknown"
    return re.sub(r"[^a-zA-Z0-9._-]+", "_", host)


def build_screenshot_path(screenshot_dir: str | Path, index: int, url: str) -> Path:
    domain = sanitize_domain_filename(url)
    return Path(screenshot_dir) / f"{index:02d}_{domain}.png"


def parse_proxy_config(proxy_url: str | None) -> dict[str, str] | None:
    if not proxy_url:
        return None
    raw = proxy_url.strip()
    if not raw:
        return None
    normalized = raw if "://" in raw else f"http://{raw}"
    parsed = urllib.parse.urlparse(normalized)
    if not parsed.hostname:
        raise ValueError(f"Invalid proxy URL: {proxy_url}")
    server = f"{parsed.scheme}://{parsed.hostname}"
    if parsed.port:
        server = f"{server}:{parsed.port}"
    cfg: dict[str, str] = {"server": server}
    if parsed.username:
        cfg["username"] = urllib.parse.unquote(parsed.username)
    if parsed.password:
        cfg["password"] = urllib.parse.unquote(parsed.password)
    return cfg


def load_cookies_file(cookies_path: str | Path) -> list[dict[str, Any]]:
    path = Path(cookies_path)
    if not path.exists():
        raise FileNotFoundError(f"Cookies file not found: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict) and isinstance(data.get("cookies"), list):
        data = data["cookies"]
    if not isinstance(data, list):
        raise ValueError("Cookies JSON must be a list of cookie objects")
    normalized: list[dict[str, Any]] = []
    same_site_map = {
        "strict": "Strict",
        "lax": "Lax",
        "none": "None",
        "no_restriction": "None",
        "unspecified": "Lax",
    }
    for cookie in data:
        if not isinstance(cookie, dict):
            continue
        item = dict(cookie)
        if "sameSite" in item and isinstance(item["sameSite"], str):
            mapped = same_site_map.get(item["sameSite"].strip().lower())
            if mapped:
                item["sameSite"] = mapped
            else:
                item.pop("sameSite", None)
        normalized.append(item)
    return normalized


def detect_cloudflare_signals(
    *,
    title: str = "",
    html: str = "",
    cookies: Sequence[dict[str, Any]] | None = None,
    status_code: int | None = None,
    headers: dict[str, str] | None = None,
    has_challenge_dom: bool = False,
    agent_text: str = "",
) -> dict[str, Any]:
    markers: list[str] = []
    blocked = False

    title_l = (title or "").lower()
    html_l = (html or "").lower()
    headers_l = {str(k).lower(): str(v).lower() for k, v in (headers or {}).items()}
    server_hdr = headers_l.get("server", "")

    if any(tok in title_l for tok in ("just a moment", "attention required", "one more step")):
        markers.append(f"title:{title.strip()}")
        blocked = True

    if has_challenge_dom or any(
        tok in html_l
        for tok in (
            'id="challenge-form"',
            "id='challenge-form'",
            'id="challenge-running"',
            "id='challenge-running'",
            "challenges.cloudflare.com",
            "cf-turnstile",
            "cf-browser-verification",
            "checking your browser before accessing",
            "enable javascript and cookies to continue",
        )
    ):
        markers.append("dom:challenge")
        blocked = True

    if status_code in (403, 503) and "cloudflare" in server_hdr:
        markers.append(f"http:{status_code}:cloudflare")
        blocked = True

    cf_cookies = {"__cf_bm", "cf_clearance"}
    for cookie in cookies or ():
        name = str(cookie.get("name", ""))
        if name in cf_cookies:
            markers.append(f"cookie:{name}")

    agent_l = (agent_text or "").lower()
    if any(
        phrase in agent_l
        for phrase in (
            "blocked by cloudflare",
            "cloudflare challenge",
            "cloudflare protection",
            "cloudflare captcha",
        )
    ):
        markers.append("agent:cloudflare")
        blocked = True

    deduped = list(dict.fromkeys(markers))
    return {"blocked": blocked, "markers": deduped}


def detect_platform_signals(
    *,
    html: str = "",
    globals_info: dict[str, Any] | None = None,
    local_storage_keys: Sequence[str] | None = None,
    cookies: Sequence[dict[str, Any]] | None = None,
    mage_cache_found: bool = False,
    agent_text: str = "",
) -> str:
    html_l = (html or "").lower()
    globals_map = globals_info or {}
    ls_keys = [str(k).lower() for k in (local_storage_keys or ())]
    cookie_names = {str(c.get("name", "")).lower() for c in (cookies or ())}

    if (
        mage_cache_found
        or "mage-cache-storage" in ls_keys
        or "mage-cache-sessid" in cookie_names
        or globals_map.get("magento")
        or "text/x-magento-init" in html_l
        or "magento_" in html_l
        or "requirejs-config" in html_l
    ):
        return "magento"

    if (
        globals_map.get("shopify")
        or any(k.startswith("shopify:") or "shopify" in k for k in ls_keys)
        or "cdn.shopify.com" in html_l
        or "powered by shopify" in html_l
        or ("/cart.js" in html_l and "shopify" in html_l)
    ):
        return "shopify"

    if (
        globals_map.get("woocommerce")
        or ("woocommerce" in html_l and ("/wp-content/" in html_l or "/wp-json/" in html_l or "wc-ajax" in html_l))
        or "woocommerce_items_in_cart" in cookie_names
    ):
        return "woocommerce"

    if (
        globals_map.get("shopware")
        or "window.shopware" in html_l
        or ("shopware" in html_l and ("sw-" in html_l or "swag" in html_l))
    ):
        return "shopware"

    if (
        globals_map.get("jtl")
        or "jtl-shop" in html_l
        or "jtl_token" in html_l
        or ('class="jtl-' in html_l or ("jtl-" in html_l and "jtl" in html_l))
    ):
        return "jtl"

    if "prestashop" in html_l:
        return "prestashop"

    if "oxid esales" in html_l or "oxloadid" in html_l:
        return "oxid"

    agent_l = (agent_text or "").lower()
    for plat in ("magento", *KNOWN_NON_MAGENTO_PLATFORMS):
        if re.search(rf"\bplatform\s*[:=-]\s*{plat}\b", agent_l) or re.search(
            rf"\b(?:runs on|built on|is a|detected)\s+{plat}\b", agent_l
        ):
            return plat

    return "unknown"


def resolve_llm(llm_choice: str, model: str | None, api_key: str | None) -> tuple[str, str]:
    choice = (llm_choice or "auto").strip().lower()

    if choice == "auto":
        if api_key or os.environ.get("DEEPSEEK_API_KEY"):
            choice = "deepseek"
        elif os.environ.get("OPENAI_API_KEY"):
            choice = "openai"
        elif os.environ.get("ANTHROPIC_API_KEY"):
            choice = "anthropic"
        elif os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY"):
            choice = "google"
        else:
            raise ValueError(
                "No LLM API key found. Set DEEPSEEK_API_KEY (or pass --api-key / --env-file)."
            )

    if choice == "deepseek":
        key = api_key or os.environ.get("DEEPSEEK_API_KEY", "")
        if not key:
            raise ValueError("DEEPSEEK_API_KEY is required when using DeepSeek.")
        os.environ["DEEPSEEK_API_KEY"] = key
        selected_model = (model or "deepseek-flash").strip()
        if ":" not in selected_model:
            selected_model = f"deepseek:{selected_model}"
        return choice, selected_model

    if choice == "openai":
        key = api_key or os.environ.get("OPENAI_API_KEY", "")
        if not key:
            raise ValueError("OPENAI_API_KEY is required when using OpenAI.")
        os.environ["OPENAI_API_KEY"] = key
        selected_model = (model or "gpt-4o-mini").strip()
        if ":" not in selected_model:
            selected_model = f"openai:{selected_model}"
        return choice, selected_model

    if choice == "anthropic":
        key = api_key or os.environ.get("ANTHROPIC_API_KEY", "")
        if not key:
            raise ValueError("ANTHROPIC_API_KEY is required when using Anthropic.")
        os.environ["ANTHROPIC_API_KEY"] = key
        selected_model = (model or "claude-sonnet-4-5").strip()
        if ":" not in selected_model:
            selected_model = f"anthropic:{selected_model}"
        return choice, selected_model

    if choice == "google":
        key = api_key or os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY", "")
        if not key:
            raise ValueError("GOOGLE_API_KEY or GEMINI_API_KEY is required when using Google.")
        os.environ["GOOGLE_API_KEY"] = key
        selected_model = (model or "gemini-2.5-flash").strip()
        if ":" not in selected_model:
            selected_model = f"google-gla:{selected_model}"
        return choice, selected_model

    raise ValueError(f"Unsupported --llm provider: {llm_choice}")


def build_agent_task_prompt(target_url: str) -> str:
    return f"""Target shop URL: {target_url}
If the active browser tab is not already on {target_url}, navigate to {target_url} first.

Follow these 5 steps carefully without assuming the site layout:

1. Detect & inspect:
   - First inspect the live page and determine the e-commerce platform (Magento vs Shopify / WooCommerce / Shopware / JTL / other) and whether Cloudflare is protecting/blocking the site ("Just a moment...", "Attention Required", CAPTCHA interstitial, __cf_bm cookie challenge, HTTP 403).
   - Determine what kind of page you landed on (homepage, category grid, product page, search/CMS/cart/error page). Look at the real page; do not assume.
   - If Cloudflare blocks you with a challenge/CAPTCHA/403, immediately report "blocked by Cloudflare" and finish — do not retry endlessly.

2. Dismiss overlays:
   - Dismiss all cookie banners, consent managers (Usercentrics, CookieFirst, eRecht24, Cookiebot, etc.), newsletter popups, age/region gates, and chat widgets.
   - Prefer clicking "Accept all" / "Alle akzeptieren" / "Alles akzeptieren", or use any safe dismissal method so nothing covers buttons or blocks clicks.
   - Re-check for overlays after every navigation.
   - If a hard CAPTCHA or mandatory login wall blocks progress, report the blocker and finish.

3. Add a product to the cart:
   - From a product page, select any required options (size, color, variant, etc.) and click "Add to Cart" / "In den Warenkorb".
   - From a homepage or category/listing page, open an available in-stock product first, select required options if any, and add it to the cart.

4. Verify with the tool:
   - Call verify_magento_cart as a tool / function call, NOT as Python code.
   - Only continue toward checkout after verify_magento_cart returns in_cart: true.
   - If the shop is not Magento (for example Shopify, WooCommerce, Shopware, JTL), verify_magento_cart will legitimately return in_cart: false because there is no mage-cache-storage. In that case, report the detected platform (e.g. "platform: shopify") and finish instead of fabricating a Magento cart or retrying forever.

5. Checkout:
   - Open the cart, click "Proceed to Checkout" / "Zur Kasse" / "Checkout" / "Kasse", and reach the step showing the delivery / shipping address form (email, name, street, ZIP, city, country, phone).
   - Do NOT fill in or submit the checkout form. Scroll the delivery/shipping address form into view, leave the browser open on that page, and finish.

In your final response, briefly state the detected platform (e.g. "platform: magento"), whether Cloudflare blocked the site, and the final page URL."""


async def wait_for_cdp_ready(cdp_url: str, timeout_sec: float = 20.0) -> dict[str, Any]:
    version_url = f"{cdp_url.rstrip('/')}/json/version"
    deadline = time.monotonic() + timeout_sec
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(version_url, timeout=1.5) as resp:
                if resp.status == 200:
                    return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            last_err = exc
        await asyncio.sleep(0.25)
    raise RuntimeError(f"Timed out waiting for CDP endpoint {version_url}: {last_err}")


async def read_magento_cart_over_cdp(
    cdp_url: str,
    target_url: str,
    extra_hosts: set[str] | None = None,
) -> dict[str, Any]:
    from playwright.async_api import async_playwright

    if not cdp_url:
        return parse_mage_cache_result(None)

    pw = await async_playwright().start()
    cdp_browser = None
    try:
        cdp_browser = await pw.chromium.connect_over_cdp(cdp_url)
        best_result = parse_mage_cache_result(None)

        pages: list[Any] = []
        for context in cdp_browser.contexts:
            for page in context.pages:
                try:
                    page_url = page.url or ""
                except Exception:
                    continue
                if hosts_match(page_url, target_url, extra_hosts):
                    pages.append(page)

        for page in reversed(pages):
            try:
                raw_eval = await page.evaluate(MAGE_CACHE_JS)
            except Exception:
                continue
            parsed = parse_mage_cache_result(raw_eval)
            if parsed["in_cart"]:
                return parsed
            if parsed["found"] and not best_result["found"]:
                best_result = parsed
        return best_result
    finally:
        if cdp_browser is not None:
            try:
                await cdp_browser.close()
            except Exception:
                pass
        await pw.stop()


@tools.action(
    "Verify the Magento shopping cart. Reads the 'mage-cache-storage' key from the "
    "page's localStorage and reports whether an item is actually in the cart. Call this "
    "after clicking 'Add to Cart' to confirm the item landed in the cart. Returns JSON "
    "with 'in_cart', 'summary_count', 'items_count', 'subtotal' and 'skus'."
)
async def verify_magento_cart() -> str:
    if not _cdp_url or not _current_url:
        return json.dumps(
            {
                "in_cart": False,
                "summary_count": 0,
                "items_count": 0,
                "subtotal": 0.0,
                "skus": [],
                "error": "CDP session or current URL is not initialized",
            }
        )
    cart = await read_magento_cart_over_cdp(_cdp_url, _current_url, _allowed_hosts)
    payload = {
        "in_cart": cart["in_cart"],
        "summary_count": cart["summary_count"],
        "items_count": cart["items_count"],
        "subtotal": cart["subtotal"],
        "skus": cart["skus"],
    }
    return json.dumps(payload, ensure_ascii=False)


async def inspect_site_over_cdp(
    cdp_url: str,
    target_url: str,
    extra_hosts: set[str] | None = None,
    initial_status: int | None = None,
    initial_headers: dict[str, str] | None = None,
    mage_cache_found: bool = False,
    agent_text: str = "",
) -> dict[str, Any]:
    from playwright.async_api import async_playwright

    pw = await async_playwright().start()
    cdp_browser = None
    try:
        cdp_browser = await pw.chromium.connect_over_cdp(cdp_url)
        matched_pages: list[Any] = []
        all_cookies: list[dict[str, Any]] = []
        for context in cdp_browser.contexts:
            try:
                all_cookies.extend(await context.cookies([target_url]))
            except Exception:
                pass
            for page in context.pages:
                try:
                    page_url = page.url or ""
                except Exception:
                    continue
                if hosts_match(page_url, target_url, extra_hosts):
                    matched_pages.append(page)

        title = ""
        html = ""
        ls_keys: list[str] = []
        has_challenge_dom = False
        globals_info: dict[str, Any] = {}

        if matched_pages:
            page = matched_pages[-1]
            try:
                info = await page.evaluate(PAGE_INSPECT_JS)
                if isinstance(info, dict):
                    title = str(info.get("title") or "")
                    html = str(info.get("html") or "")
                    ls_keys = list(info.get("localStorageKeys") or [])
                    has_challenge_dom = bool(info.get("hasChallengeForm"))
                    globals_info = dict(info.get("globals") or {})
            except Exception:
                pass

        cf = detect_cloudflare_signals(
            title=title,
            html=html,
            cookies=all_cookies,
            status_code=initial_status,
            headers=initial_headers,
            has_challenge_dom=has_challenge_dom,
            agent_text=agent_text,
        )
        platform = detect_platform_signals(
            html=html,
            globals_info=globals_info,
            local_storage_keys=ls_keys,
            cookies=all_cookies,
            mage_cache_found=mage_cache_found,
            agent_text=agent_text,
        )
        return {
            "cloudflare": cf["blocked"],
            "cloudflare_markers": cf["markers"],
            "platform": platform,
            "title": title,
        }
    finally:
        if cdp_browser is not None:
            try:
                await cdp_browser.close()
            except Exception:
                pass
        await pw.stop()


async def capture_checkout_screenshot(
    cdp_url: str,
    target_url: str,
    extra_hosts: set[str] | None,
    screenshot_path: Path,
) -> str | None:
    from playwright.async_api import async_playwright

    screenshot_path.parent.mkdir(parents=True, exist_ok=True)
    pw = await async_playwright().start()
    cdp_browser = None
    try:
        cdp_browser = await pw.chromium.connect_over_cdp(cdp_url)
        host_pages: list[tuple[Any, str]] = []
        all_checkout_pages: list[tuple[Any, str]] = []

        for context in cdp_browser.contexts:
            for page in context.pages:
                try:
                    page_url = page.url or ""
                except Exception:
                    continue
                url_l = page_url.lower()
                is_checkout = any(tok in url_l for tok in CHECKOUT_URL_TOKENS)
                if hosts_match(page_url, target_url, extra_hosts):
                    host_pages.append((page, page_url))
                    if is_checkout:
                        chosen_page = page
                        await chosen_page.bring_to_front()
                        await chosen_page.screenshot(path=str(screenshot_path), full_page=False)
                        return str(screenshot_path)
                elif is_checkout:
                    all_checkout_pages.append((page, page_url))

        fallback_page = None
        if host_pages:
            fallback_page = host_pages[-1][0]
        elif all_checkout_pages:
            fallback_page = all_checkout_pages[-1][0]

        if fallback_page is None:
            return None

        await fallback_page.bring_to_front()
        await fallback_page.screenshot(path=str(screenshot_path), full_page=False)
        return str(screenshot_path)
    finally:
        if cdp_browser is not None:
            try:
                await cdp_browser.close()
            except Exception:
                pass
        await pw.stop()


async def _run_agent_with_timeout(agent: Any, max_steps: int, timeout_sec: int) -> Any:
    sig = inspect.signature(agent.run)
    kwargs: dict[str, Any] = {"max_steps": max_steps}
    if "timeout" in sig.parameters:
        kwargs["timeout"] = timeout_sec
        return await agent.run(**kwargs)
    return await asyncio.wait_for(agent.run(**kwargs), timeout=float(timeout_sec))


def _extract_agent_outcome(result: Any) -> tuple[bool | None, str | None, str | None]:
    if result is None:
        return None, None, None
    final_res: str | None = None
    if hasattr(result, "final_result") and callable(result.final_result):
        try:
            raw_final = result.final_result()
            final_res = None if raw_final is None else str(raw_final)
        except Exception:
            final_res = None
    elif hasattr(result, "final_result"):
        raw_final = getattr(result, "final_result")
        final_res = None if raw_final is None else str(raw_final)

    success = getattr(result, "success", None)
    if success is None and hasattr(result, "is_successful") and callable(result.is_successful):
        try:
            success = result.is_successful()
        except Exception:
            success = None

    err = getattr(result, "error", None)
    err_str = None if err is None else str(err)
    return success, err_str, final_res


async def process_urls(args: argparse.Namespace) -> list[dict[str, Any]]:
    global _cdp_url, _current_url, _allowed_hosts

    if Agent is None or Browser is None:
        raise RuntimeError(
            "browser-use==1.0.6 is not installed. Run: pip install -r requirements.txt"
        )

    from playwright.async_api import async_playwright

    urls = load_urls(args.urls)
    if not urls:
        LOGGER.warning("No URLs found in %s", args.urls)
        return []

    provider, llm_model = resolve_llm(args.llm, args.model, args.api_key)
    LOGGER.info("Using LLM provider=%s model=%s", provider, llm_model)

    temp_profile_dir: str | None = None
    if args.profile_dir:
        user_data_dir = str(Path(args.profile_dir).resolve())
        Path(user_data_dir).mkdir(parents=True, exist_ok=True)
    else:
        temp_profile_dir = tempfile.mkdtemp(prefix="magento_cart_profile_")
        user_data_dir = temp_profile_dir

    cdp_port = args.cdp_port
    _cdp_url = f"http://127.0.0.1:{cdp_port}"

    launch_args = [
        f"--remote-debugging-port={cdp_port}",
        "--remote-allow-origins=*",
        "--disable-blink-features=AutomationControlled",
    ]
    launch_kwargs: dict[str, Any] = {
        "headless": bool(args.headless),
        "args": launch_args,
        "viewport": {"width": 1366, "height": 900},
    }
    if args.channel:
        launch_kwargs["channel"] = args.channel
    if args.executable_path:
        launch_kwargs["executable_path"] = args.executable_path
    proxy_cfg = parse_proxy_config(args.proxy)
    if proxy_cfg:
        launch_kwargs["proxy"] = proxy_cfg
    if args.user_agent:
        launch_kwargs["user_agent"] = args.user_agent

    results: list[dict[str, Any]] = []
    pw = None
    context = None
    bu_browser = None

    try:
        pw = await async_playwright().start()
        LOGGER.info("Launching persistent Chromium context (profile=%s, cdp_port=%d)", user_data_dir, cdp_port)
        context = await pw.chromium.launch_persistent_context(user_data_dir, **launch_kwargs)

        if args.stealth_js:
            await context.add_init_script(STEALTH_INIT_SCRIPT)

        if args.cookies:
            cookies = load_cookies_file(args.cookies)
            if cookies:
                await context.add_cookies(cookies)
                LOGGER.info("Loaded %d cookie(s) from %s", len(cookies), args.cookies)

        version_info = await wait_for_cdp_ready(_cdp_url)
        LOGGER.info("CDP ready: %s", version_info.get("Browser", "Chromium"))

        bu_browser = Browser(cdp_url=_cdp_url, keep_alive=True)

        for idx, url in enumerate(urls, start=1):
            LOGGER.info("[%d/%d] Processing %s", idx, len(urls), url)
            _current_url = url
            _allowed_hosts = {extract_host(url)}

            initial_status: int | None = None
            initial_headers: dict[str, str] = {}

            page = await context.new_page()
            try:
                resp = await page.goto(url, wait_until="domcontentloaded", timeout=30000)
                if resp is not None:
                    initial_status = resp.status
                    try:
                        initial_headers = await resp.all_headers()
                    except Exception:
                        initial_headers = dict(resp.headers)
                await page.wait_for_timeout(1500)
                landed_host = extract_host(page.url)
                if landed_host:
                    _allowed_hosts.add(landed_host)
            except Exception as nav_exc:
                LOGGER.warning("[%s] Initial navigation warning: %s", url, nav_exc)

            pre_inspect = await inspect_site_over_cdp(
                _cdp_url,
                _current_url,
                _allowed_hosts,
                initial_status=initial_status,
                initial_headers=initial_headers,
            )

            if pre_inspect["cloudflare"]:
                LOGGER.warning(
                    "[%s] Blocked by Cloudflare (%s); skipping agent run",
                    url,
                    ", ".join(pre_inspect["cloudflare_markers"]),
                )
                results.append(
                    {
                        "url": url,
                        "platform": pre_inspect["platform"],
                        "cloudflare": True,
                        "cloudflare_markers": pre_inspect["cloudflare_markers"],
                        "status": "blocked",
                        "agent_success": False,
                        "error": "Blocked by Cloudflare challenge/interstitial",
                        "final_result": None,
                        "cart": parse_mage_cache_result(None),
                        "screenshot": None,
                    }
                )
                continue

            agent_result = None
            run_error: str | None = None
            try:
                task_prompt = build_agent_task_prompt(url)
                agent = Agent(
                    task=task_prompt,
                    llm=llm_model,
                    browser=bu_browser,
                    tools=tools,
                )
                agent_result = await _run_agent_with_timeout(
                    agent,
                    max_steps=args.max_steps,
                    timeout_sec=args.timeout,
                )
            except asyncio.TimeoutError:
                run_error = f"Agent timed out after {args.timeout}s"
                LOGGER.error("[%s] %s", url, run_error)
            except Exception as exc:
                run_error = str(exc)
                LOGGER.error("[%s] Agent execution error: %s", url, run_error)

            agent_success, result_error, final_result = _extract_agent_outcome(agent_result)
            combined_error = run_error or result_error

            cart = await read_magento_cart_over_cdp(_cdp_url, _current_url, _allowed_hosts)
            post_inspect = await inspect_site_over_cdp(
                _cdp_url,
                _current_url,
                _allowed_hosts,
                initial_status=initial_status,
                initial_headers=initial_headers,
                mage_cache_found=bool(cart.get("found")),
                agent_text=final_result or "",
            )

            platform = post_inspect["platform"]
            if platform == "unknown" and pre_inspect["platform"] != "unknown":
                platform = pre_inspect["platform"]

            cloudflare_blocked = bool(post_inspect["cloudflare"])
            markers = list(dict.fromkeys([*pre_inspect["cloudflare_markers"], *post_inspect["cloudflare_markers"]]))

            screenshot_saved: str | None = None
            if cloudflare_blocked:
                status = "blocked"
            elif cart["in_cart"]:
                status = "success"
                shot_path = build_screenshot_path(args.screenshot_dir, idx, url)
                screenshot_saved = await capture_checkout_screenshot(
                    _cdp_url,
                    _current_url,
                    _allowed_hosts,
                    shot_path,
                )
            elif platform != "unknown" and platform != "magento":
                status = "platform_mismatch"
            elif combined_error:
                status = "error"
            else:
                status = "failed"

            record = {
                "url": url,
                "platform": platform,
                "cloudflare": cloudflare_blocked,
                "cloudflare_markers": markers,
                "status": status,
                "agent_success": agent_success,
                "error": combined_error,
                "final_result": final_result,
                "cart": cart,
                "screenshot": screenshot_saved,
            }
            results.append(record)
            LOGGER.info(
                "[%s] status=%s platform=%s cloudflare=%s in_cart=%s summary_count=%s screenshot=%s",
                url,
                status,
                platform,
                cloudflare_blocked,
                cart["in_cart"],
                cart["summary_count"],
                screenshot_saved,
            )

            if args.stop_on_success and status == "success":
                LOGGER.info("--stop-on-success triggered after verified cart on %s", url)
                break
    finally:
        if bu_browser is not None:
            try:
                await bu_browser.stop()
            except Exception as exc:
                LOGGER.debug("Ignoring browser.stop() cleanup error: %s", exc)
        if context is not None:
            try:
                await context.close()
            except Exception as exc:
                LOGGER.debug("Ignoring context.close() cleanup error: %s", exc)
        if pw is not None:
            try:
                await pw.stop()
            except Exception as exc:
                LOGGER.debug("Ignoring pw.stop() cleanup error: %s", exc)
        if temp_profile_dir and os.path.exists(temp_profile_dir):
            shutil.rmtree(temp_profile_dir, ignore_errors=True)

    return results


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    load_env_from_argv(argv)

    parser = argparse.ArgumentParser(
        description="AI browser agent to add a Magento product to cart and capture the checkout form."
    )
    parser.add_argument(
        "--env-file",
        default=os.environ.get("MAGENTO_ENV_FILE", ".env"),
        help="Path to .env file (loaded before resolving env-var defaults).",
    )
    parser.add_argument(
        "--urls",
        default=os.environ.get("MAGENTO_URLS", "urls.txt"),
        help="Plain-text file with one shop URL or bare domain per line (default: urls.txt).",
    )
    parser.add_argument(
        "--llm",
        choices=("auto", "deepseek", "openai", "anthropic", "google"),
        default=os.environ.get("MAGENTO_LLM", "auto"),
        help="LLM provider (default: auto, prefers DeepSeek if DEEPSEEK_API_KEY is set).",
    )
    parser.add_argument(
        "--model",
        default=os.environ.get("MAGENTO_MODEL"),
        help="LLM model name (DeepSeek default: deepseek-flash).",
    )
    parser.add_argument(
        "--api-key",
        default=os.environ.get("MAGENTO_API_KEY"),
        help="Optional API key override (otherwise uses DEEPSEEK_API_KEY / provider env var).",
    )
    parser.add_argument(
        "--cdp-port",
        type=int,
        default=_env_int("MAGENTO_CDP_PORT", 9222),
        help="Remote debugging port for Playwright Chromium CDP bridge (default: 9222).",
    )
    parser.add_argument(
        "--profile-dir",
        default=os.environ.get("MAGENTO_PROFILE_DIR"),
        help="Persistent Chromium profile directory (defaults to temporary directory cleaned on exit).",
    )
    parser.add_argument(
        "--channel",
        default=os.environ.get("MAGENTO_CHANNEL"),
        help="Installed browser channel, e.g. 'chrome' or 'msedge'.",
    )
    parser.add_argument(
        "--executable-path",
        default=os.environ.get("MAGENTO_EXECUTABLE_PATH"),
        help="Explicit path to Chromium/Chrome/Edge executable.",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        default=_env_bool("MAGENTO_HEADLESS", False),
        help="Run Chromium in headless mode.",
    )
    parser.add_argument(
        "--proxy",
        default=os.environ.get("MAGENTO_PROXY"),
        help="Optional proxy URL: scheme://[user:pass@]host[:port].",
    )
    parser.add_argument(
        "--user-agent",
        default=os.environ.get("MAGENTO_USER_AGENT"),
        help="Optional custom User-Agent string.",
    )
    parser.add_argument(
        "--cookies",
        default=os.environ.get("MAGENTO_COOKIES"),
        help="Optional path to JSON cookies file to preload into the browser context.",
    )
    parser.add_argument(
        "--stealth-js",
        action="store_true",
        default=_env_bool("MAGENTO_STEALTH_JS", False),
        help="Inject stealth init script (hide navigator.webdriver, spoof languages/plugins).",
    )
    parser.add_argument(
        "--max-steps",
        type=int,
        default=_env_int("MAGENTO_MAX_STEPS", 30),
        help="Maximum agent steps per URL (default: 30).",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=_env_int("MAGENTO_TIMEOUT", 180),
        help="Per-URL timeout in seconds (default: 180).",
    )
    parser.add_argument(
        "--stop-on-success",
        action="store_true",
        default=_env_bool("MAGENTO_STOP_ON_SUCCESS", False),
        help="Stop processing remaining URLs after the first verified Magento cart.",
    )
    parser.add_argument(
        "--screenshot-dir",
        default=os.environ.get("MAGENTO_SCREENSHOT_DIR", "checkout_screenshots"),
        help="Directory for checkout screenshots (default: checkout_screenshots).",
    )
    parser.add_argument(
        "--output",
        default=os.environ.get("MAGENTO_OUTPUT", "magento_cart_results.json"),
        help="Path to write JSON results file (default: magento_cart_results.json).",
    )
    return parser.parse_args(list(argv) if argv is not None else None)


def main(argv: Sequence[str] | None = None) -> int:
    configure_logging()
    args = parse_args(argv)
    try:
        results = asyncio.run(process_urls(args))
    except Exception as exc:
        LOGGER.error("Fatal error: %s", exc)
        return 1

    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    LOGGER.info("Saved %d result(s) to %s", len(results), output_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
