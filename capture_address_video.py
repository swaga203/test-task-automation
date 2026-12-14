from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import sys
import threading
import time
import zipfile
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import urljoin, urlparse

import requests

from address_entry import (
    CITY_SELECTORS,
    COUNTRY_SELECTORS,
    POSTCODE_SELECTORS,
    STREET_SELECTORS,
    is_address_complete,
    merge_missing_address_fields,
    perform_address_entry_scenario,
    reveal_manual_address_fields,
)
from enrich_companies import (
    enrich_one_company,
    ensure_companies_table,
    get_db_connection,
    load_dotenv_file,
    update_company_status,
)
from impressum import (
    CompanyStatus,
    evaluate_extraction,
    extract_impressum_with_deepseek,
    extract_visible_text,
    find_impressum_link,
    normalize_url,
    optimize_impressum_text,
)
from magento_cart_agent import (
    MAGE_CACHE_JS,
    PAGE_INSPECT_JS,
    detect_cloudflare_signals,
    detect_platform_signals,
    parse_mage_cache_result,
)
from video_client import UploadVideo

QWFV_EXTENSION_URL = (
    "https://download.qaddress.com/test/qwfv-integration-chrome-extension-1.0.0.zip"
)
DEFAULT_EXTENSION_DIR = "./extensions/qwfv-integration-chrome-extension-1.0.0"
DEFAULT_PROFILE_DIR = "./.chrome-profile"

COOKIE_ACCEPT_SELECTORS: tuple[str, ...] = (
    "#uc-btn-accept-banner",
    'button[data-testid="uc-accept-all-button"]',
    "#CybotCookiebotDialogBodyLevelButtonLevelOptinAllowAll",
    "#CybotCookiebotDialogBodyButtonAccept",
    ".cf2-accept-all",
    'button[data-cookiefirst-action="accept"]',
    "#btn-cookie-allow",
    ".amgdprcookie-button",
    ".klaviyo-close-form",
    'button[aria-label="Close dialog"]',
    '[role="dialog"] button[aria-label*="Close" i]',
    'button:has-text("Alle akzeptieren")',
    'button:has-text("Alles akzeptieren")',
    'button:has-text("Cookies ablehnen")',
    'button:has-text("Einstellungen speichern")',
    'button:has-text("Accept all")',
    'button:has-text("Accept All")',
    'button:has-text("Akzeptieren")',
    'button:has-text("Zustimmen")',
    'a:has-text("Alle akzeptieren")',
    'a:has-text("Accept all")',
)

ADD_TO_CART_SELECTORS: tuple[str, ...] = (
    "#product-addtocart-button",
    "button.tocart",
    'button[title="In den Warenkorb"]',
    'button[title="Add to Cart"]',
    'button[aria-label*="Warenkorb" i]',
    'button:has-text("In den Warenkorb")',
    'button:has-text("Add to Cart")',
    'button:has-text("In den Einkaufswagen")',
)

PRODUCT_LINK_SELECTORS: tuple[str, ...] = (
    "a.product-item-link",
    ".product-item-info a.product-item-photo",
    ".product-image-container a[href]",
    ".product-item a[href]",
    ".products-grid a[href]",
    ".product-items a[href]",
    "main a[href$='.html']",
)

CATEGORY_LINK_SELECTORS: tuple[str, ...] = (
    "nav.navigation a[href]",
    "header nav a[href]",
    ".nav-sections a[href]",
)

CHECKOUT_TRIGGER_SELECTORS: tuple[str, ...] = (
    "#top-cart-btn-checkout",
    'button[data-role="proceed-to-checkout"]',
    'button:has-text("Zur Kasse")',
    'a:has-text("Zur Kasse")',
    'button:has-text("Proceed to Checkout")',
    'a:has-text("Proceed to Checkout")',
    'a[href*="/checkout"]',
)

GUEST_CHECKOUT_SELECTORS: tuple[str, ...] = (
    'button:has-text("Als Gast")',
    'a:has-text("Als Gast")',
    'button:has-text("Ohne Registrierung")',
    'a:has-text("Ohne Registrierung")',
    'button:has-text("Guest")',
)

MINICART_SELECTORS: tuple[str, ...] = (
    ".minicart-wrapper a.showcart",
    "a.action.showcart",
    '[data-block="minicart"] a',
)

LOGGER = logging.getLogger("capture_address_video")


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def _pre_load_env(argv: Sequence[str] | None = None) -> str:
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--env-file", default=os.environ.get("QWFV_ENV_FILE", ".env"))
    pre_args, _ = pre.parse_known_args(list(argv) if argv is not None else None)
    load_dotenv_file(pre_args.env_file)
    return pre_args.env_file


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


def sanitize_company_filename(company_name: str) -> str:
    cleaned = "".join(c if c.isalnum() else "_" for c in company_name.strip())
    return cleaned or "company"


def build_video_stem(company_name: str, filename_prefix: str | None = None) -> str:
    base_name = sanitize_company_filename(company_name)
    if filename_prefix and filename_prefix.strip():
        clean_prefix = sanitize_company_filename(filename_prefix).strip("_")
        if clean_prefix:
            return f"{clean_prefix}_{base_name}"
    return base_name


def load_domains_file(domains_file: str | Path) -> list[str]:
    path = Path(domains_file)
    if not path.is_file():
        raise FileNotFoundError(f"Domains file not found: {path}")
    domains: list[str] = []
    seen: set[str] = set()
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line not in seen:
            seen.add(line)
            domains.append(line)
    return domains


def _domain_to_company_and_url(entry: str) -> tuple[str, str]:
    normalized = normalize_url(entry)
    parsed = urlparse(normalized)
    host = (parsed.netloc or entry).strip().lower()
    if host.startswith("www."):
        host = host[4:]
    return host or entry.strip(), normalized


def ensure_domains_in_companies(domains: Sequence[str]) -> list[str]:
    company_names: list[str] = []
    if not domains:
        return company_names
    conn = get_db_connection()
    try:
        with conn.cursor() as cursor:
            for entry in domains:
                company_name, web_url = _domain_to_company_and_url(entry)
                if not company_name:
                    continue
                cursor.execute(
                    """
                    INSERT INTO companies (company_name, web, updated_at)
                    VALUES (%s, %s, NOW())
                    ON CONFLICT (company_name) DO UPDATE SET
                        web = COALESCE(NULLIF(TRIM(companies.web), ''), EXCLUDED.web),
                        updated_at = NOW();
                    """,
                    (company_name, web_url),
                )
                company_names.append(company_name)
            conn.commit()
    finally:
        conn.close()
    return company_names


def _locate_manifest_dir(root_dir: Path) -> Path | None:
    if (root_dir / "manifest.json").is_file():
        return root_dir
    if not root_dir.exists():
        return None
    for candidate in sorted(root_dir.rglob("manifest.json")):
        if candidate.is_file():
            return candidate.parent
    return None


def _safe_extract_zip(zip_path: Path, dest_dir: Path) -> None:
    dest_resolved = dest_dir.resolve()
    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            member_path = (dest_resolved / member.filename).resolve()
            if not str(member_path).startswith(str(dest_resolved)):
                raise ValueError(f"Unsafe zip member path: {member.filename}")
        zf.extractall(dest_resolved)


def ensure_extension_installed(
    extension_dir: str | Path,
    download_url: str = QWFV_EXTENSION_URL,
    auto_download: bool = True,
) -> Path:
    target_dir = Path(extension_dir)
    found = _locate_manifest_dir(target_dir)
    if found is not None:
        return found.resolve()

    if not auto_download:
        raise FileNotFoundError(
            f"QWFV extension manifest.json not found in {target_dir}. "
            f"Download and extract {download_url} there."
        )

    target_dir.mkdir(parents=True, exist_ok=True)
    zip_path = target_dir.parent / "qwfv-integration-chrome-extension-1.0.0.zip"
    LOGGER.info("Downloading QWFV extension from %s ...", download_url)
    resp = requests.get(download_url, timeout=60)
    resp.raise_for_status()
    zip_path.write_bytes(resp.content)

    try:
        _safe_extract_zip(zip_path, target_dir)
    finally:
        if zip_path.exists():
            zip_path.unlink()

    found = _locate_manifest_dir(target_dir)
    if found is None:
        raise FileNotFoundError(
            f"Extracted {download_url}, but manifest.json was not found under {target_dir}"
        )
    return found.resolve()


def fetch_companies_without_video(
    company_name: str | None = None,
    limit: int | None = None,
    company_names: Sequence[str] | None = None,
    include_existing: bool = False,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    if not include_existing:
        clauses.append("(v.company_name IS NULL OR NULLIF(TRIM(v.video_url), '') IS NULL)")
    params: list[Any] = []

    if company_name:
        clauses.append("c.company_name = %s")
        params.append(company_name.strip())
    if company_names:
        placeholders = ", ".join(["%s"] * len(company_names))
        clauses.append(f"c.company_name IN ({placeholders})")
        params.extend(list(company_names))

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    limit_sql = ""
    if limit is not None and limit > 0:
        limit_sql = "LIMIT %s"
        params.append(limit)

    query = f"""
        SELECT c.*
        FROM companies c
        LEFT JOIN videos v ON v.company_name = c.company_name
        {where_sql}
        ORDER BY c.id ASC
        {limit_sql};
    """

    conn = get_db_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(query, tuple(params))
            return [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()


def _fetch_company_by_id(company_id: int) -> dict[str, Any] | None:
    conn = get_db_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT * FROM companies WHERE id = %s LIMIT 1;", (company_id,))
            row = cursor.fetchone()
            return dict(row) if row else None
    finally:
        conn.close()


def update_company_address_and_status(
    company_id: int,
    *,
    postcode: str | None = None,
    city: str | None = None,
    street: str | None = None,
    house_no: str | None = None,
    country: str | None = None,
    status: int | None = None,
) -> None:
    conn = get_db_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                UPDATE companies
                SET postcode = COALESCE(NULLIF(TRIM(postcode), ''), %s),
                    city = COALESCE(NULLIF(TRIM(city), ''), %s),
                    street = COALESCE(NULLIF(TRIM(street), ''), %s),
                    house_no = COALESCE(NULLIF(TRIM(house_no), ''), %s),
                    country = COALESCE(NULLIF(TRIM(country), ''), %s),
                    status = COALESCE(%s, status),
                    updated_at = NOW()
                WHERE id = %s;
                """,
                (postcode, city, street, house_no, country, status, company_id),
            )
            conn.commit()
    finally:
        conn.close()


def _extract_impressum_via_browser_context(
    browser_context: Any,
    row: dict[str, Any],
    timeout_ms: int = 20000,
) -> bool:
    company_id = int(row["id"])
    company_name = str(row["company_name"])
    normalized_web = normalize_url(row.get("web"))
    if not normalized_web or browser_context is None:
        return False

    imp_page = browser_context.new_page()
    try:
        try:
            imp_page.goto(normalized_web, wait_until="domcontentloaded", timeout=timeout_ms)
            imp_page.wait_for_timeout(1500)
            _dismiss_overlays(imp_page)
        except Exception as exc:
            LOGGER.debug("[%s] Browser Impressum home failed: %s", company_name, exc)
            return False

        home_url = imp_page.url or normalized_web
        home_html = imp_page.content()
        impressum_url = find_impressum_link(home_html, home_url)

        resolved_imp_url: str | None = None
        visible_text = ""

        candidate_urls: list[str] = []
        if impressum_url:
            candidate_urls.append(impressum_url)
        for path in ("/impressum", "/impressum/", "/imprint", "/de/impressum", "/de-de/impressum"):
            cand = urljoin(home_url, path)
            if cand not in candidate_urls:
                candidate_urls.append(cand)

        for cand_url in candidate_urls:
            try:
                resp = imp_page.goto(cand_url, wait_until="domcontentloaded", timeout=timeout_ms)
                if resp is not None and resp.status >= 400:
                    continue
                imp_page.wait_for_timeout(1000)
                _dismiss_overlays(imp_page)
                text = extract_visible_text(imp_page.content())
                lower_t = text.lower()
                if text and (
                    cand_url == impressum_url
                    or any(tok in lower_t for tok in ("impressum", "imprint", "ust-id", "hrb", "amtsgericht", "§ 5"))
                ):
                    resolved_imp_url = imp_page.url or cand_url
                    visible_text = text
                    break
            except Exception:
                continue

        if not visible_text:
            return False

        opt = optimize_impressum_text(visible_text)
        if not opt.text.strip():
            return False

        with requests.Session() as session:
            parsed_json = extract_impressum_with_deepseek(opt.text, session=session)
        status, fields = evaluate_extraction(parsed_json, company_name)
        update_company_status(
            company_id,
            status,
            impressum_url=resolved_imp_url,
            fields=fields,
        )
        LOGGER.info("[%s] Browser Impressum fallback (%s) -> status=%s (%d)", company_name, resolved_imp_url, status.name, int(status))
        return True
    except Exception as exc:
        LOGGER.warning("[%s] Browser Impressum fallback failed: %s", company_name, exc)
        return False
    finally:
        try:
            imp_page.close()
        except Exception:
            pass


def ensure_company_postal_address(
    row: dict[str, Any],
    *,
    timeout: int = 15,
    use_playwright_fallback: bool = True,
    browser_context: Any = None,
) -> tuple[dict[str, Any], str, bool]:
    if is_address_complete(row):
        return dict(row), "DB", True

    company_id = int(row["id"])
    company_name = row["company_name"]
    LOGGER.info("[%s] Missing address columns in DB -> running Impressum fallback", company_name)

    with requests.Session() as session:
        enrich_one_company(
            row=row,
            session=session,
            timeout=timeout,
            use_playwright_fallback=False if browser_context is not None else use_playwright_fallback,
        )

    refreshed = _fetch_company_by_id(company_id) or dict(row)
    raw_json = refreshed.get("raw_json")
    if isinstance(raw_json, str):
        try:
            raw_json = json.loads(raw_json)
        except json.JSONDecodeError:
            raw_json = {}
    extracted_postal = raw_json.get("postal_address") if isinstance(raw_json, dict) else None
    merged = merge_missing_address_fields(refreshed, extracted_postal)

    for key in ("postcode", "city", "street", "house_no", "country"):
        if merged.get(key) and not str(refreshed.get(key) or "").strip():
            refreshed[key] = merged[key]

    if not is_address_complete(refreshed) and browser_context is not None and use_playwright_fallback:
        if _extract_impressum_via_browser_context(browser_context, row, timeout_ms=max(timeout * 1000, 15000)):
            refreshed = _fetch_company_by_id(company_id) or refreshed
            raw_json = refreshed.get("raw_json")
            if isinstance(raw_json, str):
                try:
                    raw_json = json.loads(raw_json)
                except json.JSONDecodeError:
                    raw_json = {}
            extracted_postal = raw_json.get("postal_address") if isinstance(raw_json, dict) else None
            merged = merge_missing_address_fields(refreshed, extracted_postal)
            for key in ("postcode", "city", "street", "house_no", "country"):
                if merged.get(key) and not str(refreshed.get(key) or "").strip():
                    refreshed[key] = merged[key]

    complete = is_address_complete(refreshed)
    new_status = int(CompanyStatus.OK) if complete else int(CompanyStatus.ADDRESS_INCOMPLETE)
    update_company_address_and_status(
        company_id,
        postcode=merged.get("postcode"),
        city=merged.get("city"),
        street=merged.get("street"),
        house_no=merged.get("house_no"),
        country=merged.get("country"),
        status=new_status,
    )
    refreshed["status"] = new_status
    return refreshed, "Impressum", complete


def _read_manifest_info(ext_dir: Path | None) -> tuple[str, bool]:
    if ext_dir is None:
        return "qWFV", True
    manifest_path = Path(ext_dir) / "manifest.json"
    if not manifest_path.is_file():
        return "qWFV", True
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        name = str(data.get("name") or "qWFV").strip()
        has_bg_sw = bool((data.get("background") or {}).get("service_worker"))
        return name, has_bg_sw
    except Exception:
        return "qWFV", True


def _inspect_loaded_extensions_page(context: Any, expected_name: str) -> str | None:
    pages = getattr(context, "pages", [])
    if not callable(getattr(context, "new_page", None)) and not pages:
        return None
    page = pages[0] if pages else context.new_page()
    try:
        page.goto("chrome://extensions/", wait_until="domcontentloaded", timeout=10000)
        page.wait_for_timeout(600)
        found_id = page.evaluate(
            """(expectedName) => {
                const mgr = document.querySelector('extensions-manager');
                if (!mgr || !mgr.shadowRoot) return null;
                const itemList = mgr.shadowRoot.querySelector('extensions-item-list');
                if (!itemList || !itemList.shadowRoot) return null;
                const items = Array.from(itemList.shadowRoot.querySelectorAll('extensions-item'));
                const target = expectedName.toLowerCase();
                for (const item of items) {
                    const nameEl = item.shadowRoot ? item.shadowRoot.querySelector('#name') : null;
                    const name = (nameEl ? nameEl.textContent : '').trim().toLowerCase();
                    if (name === target || name.includes(target)) {
                        return item.getAttribute('id') || 'loaded';
                    }
                }
                if (items.length > 0) {
                    return items[0].getAttribute('id') || 'loaded';
                }
                return null;
            }""",
            expected_name,
        )
        return str(found_id) if found_id else None
    except Exception:
        return None


def verify_extension_loaded(
    context: Any,
    ext_dir: Path | None = None,
    timeout_ms: int = 8000,
) -> str:
    expected_name, has_bg_sw = _read_manifest_info(ext_dir)

    def _find_ext_id() -> str | None:
        for sw in getattr(context, "service_workers", []):
            url = getattr(sw, "url", "") or ""
            if url.startswith("chrome-extension://"):
                parts = url.split("/")
                if len(parts) >= 3 and parts[2]:
                    return parts[2]
        return None

    ext_id = _find_ext_id()
    if ext_id:
        return ext_id

    if has_bg_sw:
        deadline = time.monotonic() + (timeout_ms / 1000.0)
        while time.monotonic() < deadline:
            remaining = max(250, int((deadline - time.monotonic()) * 1000))
            try:
                sw = context.wait_for_event("serviceworker", timeout=min(1000, remaining))
                url = getattr(sw, "url", "") or ""
                if url.startswith("chrome-extension://"):
                    parts = url.split("/")
                    if len(parts) >= 3 and parts[2]:
                        return parts[2]
            except Exception:
                ext_id = _find_ext_id()
                if ext_id:
                    return ext_id
                time.sleep(0.2)

    inspected_id = _inspect_loaded_extensions_page(context, expected_name)
    if inspected_id:
        return inspected_id

    raise RuntimeError(
        f"Extension '{expected_name}' did not appear in service_workers or chrome://extensions. "
        "Ensure bundled Playwright Chromium is used in headed mode with persistent context."
    )


def _dismiss_overlays(page: Any) -> None:
    for selector in COOKIE_ACCEPT_SELECTORS:
        try:
            loc = page.locator(selector).first
            if loc.count() > 0 and loc.is_visible():
                loc.click(timeout=1500)
                page.wait_for_timeout(400)
        except Exception:
            continue

    try:
        page.evaluate(
            """() => {
                const uc = document.querySelector('#usercentrics-root');
                if (uc && uc.shadowRoot) {
                    const btn = uc.shadowRoot.querySelector('button[data-testid="uc-accept-all-button"], button[data-testid="uc-deny-all-button"]');
                    if (btn) btn.click();
                }
            }"""
        )
    except Exception:
        pass


def _is_checkout_address_form_visible(page: Any) -> bool:
    has_country_or_postcode = False
    has_street_or_city = False
    for sel in (*COUNTRY_SELECTORS, *POSTCODE_SELECTORS):
        try:
            loc = page.locator(sel)
            for i in range(loc.count()):
                if loc.nth(i).is_visible():
                    has_country_or_postcode = True
                    break
        except Exception:
            continue
        if has_country_or_postcode:
            break

    for sel in (*STREET_SELECTORS, *CITY_SELECTORS):
        try:
            loc = page.locator(sel)
            for i in range(loc.count()):
                if loc.nth(i).is_visible():
                    has_street_or_city = True
                    break
        except Exception:
            continue
        if has_street_or_city:
            break

    return has_country_or_postcode and has_street_or_city


def _scroll_address_form_into_view(page: Any) -> None:
    for sel in (*COUNTRY_SELECTORS, *POSTCODE_SELECTORS, *STREET_SELECTORS):
        try:
            loc = page.locator(sel).first
            if loc.count() > 0 and loc.is_visible():
                loc.scroll_into_view_if_needed()
                return
        except Exception:
            continue


def _select_required_product_options(page: Any) -> None:
    try:
        selects = page.locator("select.super-attribute-select, form#product_addtocart_form select")
        for i in range(selects.count()):
            sel = selects.nth(i)
            if not sel.is_visible():
                continue
            val = sel.evaluate(
                """el => {
                    const opts = Array.from(el.options || []);
                    const valid = opts.find(o => o.value && !o.disabled);
                    return valid ? valid.value : null;
                }"""
            )
            if val:
                sel.select_option(value=val)
                page.wait_for_timeout(250)
    except Exception:
        pass

    try:
        swatch_groups = page.locator(".swatch-attribute")
        for i in range(swatch_groups.count()):
            group = swatch_groups.nth(i)
            if not group.is_visible():
                continue
            if group.locator(".swatch-option.selected").count() > 0:
                continue
            opt = group.locator(".swatch-option:not(.disabled)").first
            if opt.count() > 0 and opt.is_visible():
                opt.click(timeout=1500)
                page.wait_for_timeout(250)
    except Exception:
        pass


def _click_add_to_cart_if_present(page: Any) -> bool:
    for sel in ADD_TO_CART_SELECTORS:
        try:
            btn = page.locator(sel).first
            if btn.count() > 0 and btn.is_visible() and btn.is_enabled():
                _select_required_product_options(page)
                btn.scroll_into_view_if_needed()
                btn.click(timeout=5000)
                return True
        except Exception:
            continue
    return False


def _collect_candidate_hrefs(page: Any, selectors: Sequence[str], limit: int = 8) -> list[str]:
    base_url = page.url
    seen: set[str] = set()
    urls: list[str] = []
    for sel in selectors:
        try:
            loc = page.locator(sel)
            count = min(loc.count(), 25)
            for i in range(count):
                href = loc.nth(i).get_attribute("href")
                if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
                    continue
                abs_url = urljoin(base_url, href.strip())
                if any(
                    skip in abs_url.lower()
                    for skip in ("customer/account", "wishlist", "checkout", "impressum", "datenschutz")
                ):
                    continue
                if abs_url not in seen:
                    seen.add(abs_url)
                    urls.append(abs_url)
                    if len(urls) >= limit:
                        return urls
        except Exception:
            continue
    return urls


def _wait_for_magento_cart_in_storage(page: Any, timeout_sec: float = 8.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_sec
    last_parsed = parse_mage_cache_result(None)
    while time.monotonic() < deadline:
        try:
            raw = page.evaluate(MAGE_CACHE_JS)
            last_parsed = parse_mage_cache_result(raw)
            if last_parsed["in_cart"]:
                return last_parsed
        except Exception:
            pass
        page.wait_for_timeout(400)
    return last_parsed


def _build_store_checkout_urls(current_url: str) -> tuple[list[str], list[str]]:
    parsed = urlparse(current_url)
    origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else ""
    segs = [s for s in (parsed.path or "").split("/") if s]
    prefixes: list[str] = []
    if segs and len(segs[0]) in (2, 5) and ("-" in segs[0] or segs[0].isalpha()):
        if segs[0].lower() not in ("checkout", "customer", "catalog", "media", "static"):
            prefixes.append(f"/{segs[0]}")
    prefixes.append("")

    cart_urls: list[str] = []
    checkout_urls: list[str] = []
    for pref in prefixes:
        for c_path in (f"{pref}/checkout/cart/",):
            u = f"{origin}{c_path}" if origin else c_path
            if u not in cart_urls:
                cart_urls.append(u)
        for chk_path in (f"{pref}/checkout/", f"{pref}/onestepcheckout/", f"{pref}/checkout"):
            u = f"{origin}{chk_path}" if origin else chk_path
            if u not in checkout_urls:
                checkout_urls.append(u)
    return cart_urls, checkout_urls


def _wait_for_checkout_form(page: Any, timeout_sec: float = 6.0) -> bool:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        reveal_manual_address_fields(page)
        if _is_checkout_address_form_visible(page):
            return True
        page.wait_for_timeout(400)
    return False


def _click_checkout_triggers(page: Any) -> bool:
    for chk_sel in CHECKOUT_TRIGGER_SELECTORS:
        try:
            btn = page.locator(chk_sel).first
            if btn.count() > 0 and btn.is_visible():
                btn.click(timeout=5000)
                if _wait_for_checkout_form(page, timeout_sec=6.0):
                    return True
                break
        except Exception:
            continue
    for guest_sel in GUEST_CHECKOUT_SELECTORS:
        try:
            btn = page.locator(guest_sel).first
            if btn.count() > 0 and btn.is_visible():
                btn.click(timeout=3000)
                if _wait_for_checkout_form(page, timeout_sec=5.0):
                    return True
        except Exception:
            continue
    return _is_checkout_address_form_visible(page)


def _open_checkout_page(page: Any) -> bool:
    if _is_checkout_address_form_visible(page):
        return True

    for mini_sel in MINICART_SELECTORS:
        try:
            mini = page.locator(mini_sel).first
            if mini.count() > 0 and mini.is_visible():
                mini.click(timeout=2000)
                page.wait_for_timeout(800)
                break
        except Exception:
            continue

    if _click_checkout_triggers(page):
        return True

    cart_urls, checkout_urls = _build_store_checkout_urls(page.url)
    for cart_url in cart_urls:
        try:
            page.goto(cart_url, wait_until="domcontentloaded", timeout=25000)
            page.wait_for_timeout(1500)
            _dismiss_overlays(page)
            if _click_checkout_triggers(page):
                return True
        except Exception:
            continue

    for chk_url in checkout_urls:
        try:
            page.goto(chk_url, wait_until="domcontentloaded", timeout=25000)
            page.wait_for_timeout(2000)
            _dismiss_overlays(page)
            if _wait_for_checkout_form(page, timeout_sec=6.0):
                return True
            if _click_checkout_triggers(page):
                return True
        except Exception:
            continue

    return _wait_for_checkout_form(page, timeout_sec=4.0)


def _find_checkout_page_in_context(page: Any) -> Any | None:
    if _is_checkout_address_form_visible(page):
        return page
    context = getattr(page, "context", None)
    if context is not None:
        for candidate in reversed(getattr(context, "pages", []) or []):
            try:
                if _is_checkout_address_form_visible(candidate):
                    return candidate
            except Exception:
                continue
    return None


def _run_task4_agent_to_checkout(cdp_port: int, target_url: str, max_steps: int, timeout_sec: int) -> None:
    import magento_cart_agent as task4

    if task4.Agent is None or task4.Browser is None:
        raise RuntimeError("browser-use==1.0.6 is required when --use-agent is enabled")

    _, llm_model = task4.resolve_llm("auto", os.environ.get("MAGENTO_MODEL"), None)
    cdp_url = f"http://127.0.0.1:{cdp_port}"
    task4._cdp_url = cdp_url
    task4._current_url = target_url
    task4._allowed_hosts = {task4.extract_host(target_url)}

    async def _runner() -> None:
        await task4.wait_for_cdp_ready(cdp_url)
        bu_browser = task4.Browser(cdp_url=cdp_url, keep_alive=True)
        try:
            agent = task4.Agent(
                task=task4.build_agent_task_prompt(target_url),
                llm=llm_model,
                browser=bu_browser,
                tools=task4.tools,
            )
            await task4._run_agent_with_timeout(agent, max_steps=max_steps, timeout_sec=timeout_sec)
        finally:
            await bu_browser.stop()

    error_box: list[BaseException] = []

    def _thread_entry() -> None:
        try:
            asyncio.run(_runner())
        except BaseException as exc:
            error_box.append(exc)

    worker = threading.Thread(target=_thread_entry, daemon=True)
    worker.start()
    worker.join()
    if error_box:
        raise error_box[0]


def navigate_to_checkout_address_form(
    page: Any,
    target_url: str,
    *,
    use_agent: bool = False,
    cdp_port: int = 9222,
    max_steps: int = 25,
    timeout_sec: int = 120,
) -> tuple[bool, str, str | None]:
    normalized = normalize_url(target_url)
    if not normalized:
        return False, "unknown", "Empty website URL"

    if use_agent:
        _run_task4_agent_to_checkout(cdp_port, normalized, max_steps=max_steps, timeout_sec=timeout_sec)
        context = getattr(page, "context", None)
        cand_pages = list(getattr(context, "pages", []) or []) if context is not None else [page]
        already_on_checkout = any(
            "checkout" in (getattr(c, "url", "") or "").lower()
            and "/cart" not in (getattr(c, "url", "") or "").lower()
            for c in cand_pages
        )
        deadline = time.monotonic() + (15.0 if already_on_checkout else 6.0)
        checkout_page = None
        while time.monotonic() < deadline:
            for c in reversed(cand_pages):
                if "checkout" in (getattr(c, "url", "") or "").lower() and "/cart" not in (getattr(c, "url", "") or "").lower():
                    try:
                        _dismiss_overlays(c)
                        reveal_manual_address_fields(c)
                        c.evaluate("window.scrollTo(0, 250)")
                    except Exception:
                        pass
            checkout_page = _find_checkout_page_in_context(page)
            if checkout_page is not None:
                break
            time.sleep(0.5)
        if checkout_page is None and not already_on_checkout:
            for cand in reversed(cand_pages):
                try:
                    if _open_checkout_page(cand):
                        checkout_page = _find_checkout_page_in_context(cand) or cand
                        break
                except Exception:
                    continue
        if checkout_page is not None:
            _scroll_address_form_into_view(checkout_page)
            return True, "magento", None
        return False, "unknown", "Checkout address form not visible after Browser-Use agent run"

    initial_status: int | None = None
    initial_headers: dict[str, str] = {}
    resp = page.goto(normalized, wait_until="domcontentloaded", timeout=30000)
    if resp is not None:
        initial_status = resp.status
        try:
            initial_headers = resp.all_headers()
        except Exception:
            initial_headers = dict(resp.headers)
    page.wait_for_timeout(1500)
    _dismiss_overlays(page)

    info = page.evaluate(PAGE_INSPECT_JS)
    cf = detect_cloudflare_signals(
        title=str(info.get("title") or ""),
        html=str(info.get("html") or ""),
        cookies=page.context.cookies([normalized]),
        status_code=initial_status,
        headers=initial_headers,
        has_challenge_dom=bool(info.get("hasChallengeForm")),
    )
    if cf["blocked"]:
        return False, "unknown", f"Blocked by Cloudflare ({', '.join(cf['markers'])})"

    platform = detect_platform_signals(
        html=str(info.get("html") or ""),
        globals_info=dict(info.get("globals") or {}),
        local_storage_keys=list(info.get("localStorageKeys") or []),
        cookies=page.context.cookies([normalized]),
    )
    if platform not in ("magento", "unknown"):
        return False, platform, f"Non-Magento platform detected: {platform}"

    if _is_checkout_address_form_visible(page):
        _scroll_address_form_into_view(page)
        return True, "magento" if platform == "unknown" else platform, None

    added = _click_add_to_cart_if_present(page)
    if not added:
        product_urls = _collect_candidate_hrefs(page, PRODUCT_LINK_SELECTORS, limit=6)
        if not product_urls:
            for cat_url in _collect_candidate_hrefs(page, CATEGORY_LINK_SELECTORS, limit=4):
                try:
                    page.goto(cat_url, wait_until="domcontentloaded", timeout=25000)
                    page.wait_for_timeout(1200)
                    _dismiss_overlays(page)
                    if _click_add_to_cart_if_present(page):
                        added = True
                        break
                    product_urls = _collect_candidate_hrefs(page, PRODUCT_LINK_SELECTORS, limit=6)
                    if product_urls:
                        break
                except Exception:
                    continue

        if not added:
            for prod_url in product_urls:
                try:
                    page.goto(prod_url, wait_until="domcontentloaded", timeout=25000)
                    page.wait_for_timeout(1200)
                    _dismiss_overlays(page)
                    if _click_add_to_cart_if_present(page):
                        added = True
                        break
                except Exception:
                    continue

    if not added:
        return False, platform, "Could not locate or click an Add to Cart button"

    cart = _wait_for_magento_cart_in_storage(page, timeout_sec=8.0)
    if not cart["in_cart"]:
        LOGGER.warning("[%s] mage-cache-storage did not immediately show in_cart=True; attempting checkout anyway", normalized)

    reached = _open_checkout_page(page)
    if not reached:
        return False, "magento" if cart["found"] else platform, "Checkout address form did not appear"

    _dismiss_overlays(page)
    _scroll_address_form_into_view(page)
    return True, "magento" if cart["found"] else platform, None


def _start_page_screencast(page: Any, video_path: Path, width: int, height: int) -> None:
    screencast = getattr(page, "screencast", None)
    if screencast is None:
        raise RuntimeError(
            "page.screencast API is unavailable. Upgrade Playwright to >= 1.59.0 (pip install -U 'playwright>=1.59.0')."
        )
    screencast.show_actions(cursor="pointer", duration=600)
    screencast.start(path=str(video_path), size={"width": width, "height": height})


def _stop_page_screencast(page: Any) -> None:
    screencast = getattr(page, "screencast", None)
    if screencast is not None:
        screencast.stop()


def process_companies(args: argparse.Namespace) -> list[dict[str, Any]]:
    from playwright.sync_api import sync_playwright

    ensure_companies_table()
    target_names: list[str] | None = None
    if getattr(args, "domains_file", None):
        domains = load_domains_file(args.domains_file)
        target_names = ensure_domains_in_companies(domains)

    rows = fetch_companies_without_video(
        company_name=args.company,
        limit=args.limit,
        company_names=target_names,
        include_existing=bool(getattr(args, "re_record", False)),
    )
    if not rows:
        LOGGER.info("No companies without video found.")
        return []

    ext_dir = ensure_extension_installed(
        args.extension_dir,
        auto_download=not args.no_auto_download,
    )
    profile_dir = Path(args.profile_dir).resolve()
    profile_dir.mkdir(parents=True, exist_ok=True)

    video_dir = Path(args.video_dir).resolve()
    video_dir.mkdir(parents=True, exist_ok=True)

    launch_args = [
        f"--disable-extensions-except={ext_dir}",
        f"--load-extension={ext_dir}",
        "--disable-blink-features=AutomationControlled",
    ]
    if args.use_agent or getattr(args, "agent_fallback", False):
        launch_args.extend([
            f"--remote-debugging-port={args.cdp_port}",
            "--remote-allow-origins=*",
        ])

    results: list[dict[str, Any]] = []

    with sync_playwright() as p:
        LOGGER.info(
            "Launching bundled Playwright Chromium (headed) with profile=%s, extension=%s",
            profile_dir,
            ext_dir,
        )
        context = p.chromium.launch_persistent_context(
            str(profile_dir),
            channel="chromium",
            headless=False,
            ignore_default_args=["--disable-extensions"],
            args=launch_args,
            viewport={"width": args.width, "height": args.height},
        )
        try:
            ext_id = verify_extension_loaded(context, ext_dir=ext_dir)
            LOGGER.info("QWFV extension loaded: chrome-extension://%s/", ext_id)

            for idx, raw_row in enumerate(rows, start=1):
                company_name = raw_row["company_name"]
                company_id = int(raw_row["id"])
                LOGGER.info("[%d/%d] Processing company: %s", idx, len(rows), company_name)

                row, address_source, addr_ok = ensure_company_postal_address(
                    raw_row,
                    timeout=args.http_timeout,
                    use_playwright_fallback=not args.no_impressum_playwright,
                    browser_context=context,
                )
                if not addr_ok:
                    results.append(
                        {
                            "company_name": company_name,
                            "status": "address_incomplete",
                            "video_path": None,
                            "video_url": None,
                            "address_source": address_source,
                            "country": None,
                            "city_autofilled": False,
                            "street_suggested": False,
                            "error": "Postal address (postcode/city/street/house_no) incomplete after Impressum fallback",
                        }
                    )
                    continue

                web = str(row.get("web") or "").strip()
                if not web:
                    results.append(
                        {
                            "company_name": company_name,
                            "status": "no_website",
                            "video_path": None,
                            "video_url": None,
                            "address_source": address_source,
                            "country": None,
                            "city_autofilled": False,
                            "street_suggested": False,
                            "error": "Empty web column",
                        }
                    )
                    continue

                extra_pages = list(context.pages[1:])
                for ep in extra_pages:
                    try:
                        ep.close()
                    except Exception:
                        pass
                page = context.pages[0] if context.pages else context.new_page()
                try:
                    page.goto("about:blank", timeout=5000)
                except Exception:
                    pass
                page.bring_to_front()
                active_page = page

                video_stem = build_video_stem(company_name, getattr(args, "filename_prefix", None))
                video_path = video_dir / f"{video_stem}.webm"
                if video_path.exists():
                    video_path.unlink()

                recording_started = False
                video_url: str | None = None
                entry_outcome = None
                run_error: str | None = None
                status_label = "failed"

                try:
                    reached, platform, nav_err = navigate_to_checkout_address_form(
                        page,
                        web,
                        use_agent=args.use_agent,
                        cdp_port=args.cdp_port,
                        max_steps=args.max_steps,
                        timeout_sec=args.agent_timeout,
                    )
                    if (
                        not reached
                        and getattr(args, "agent_fallback", False)
                        and not args.use_agent
                        and platform in ("magento", "unknown")
                        and not (nav_err and "Cloudflare" in nav_err)
                    ):
                        LOGGER.info("[%s] Deterministic checkout failed (%s) -> trying Task 4 AI agent fallback", company_name, nav_err)
                        reached, platform, nav_err = navigate_to_checkout_address_form(
                            page,
                            web,
                            use_agent=True,
                            cdp_port=args.cdp_port,
                            max_steps=args.max_steps,
                            timeout_sec=args.agent_timeout,
                        )

                    if not reached:
                        status_label = "blocked" if (nav_err and "Cloudflare" in nav_err) else (
                            "platform_mismatch" if platform not in ("magento", "unknown") else "checkout_failed"
                        )
                        run_error = nav_err
                    else:
                        active_page = _find_checkout_page_in_context(page) or page
                        active_page.bring_to_front()
                        _start_page_screencast(active_page, video_path, args.width, args.height)
                        recording_started = True

                        entry_outcome = perform_address_entry_scenario(
                            active_page,
                            postcode=str(row["postcode"]).strip(),
                            city=str(row["city"]).strip(),
                            street=str(row["street"]).strip(),
                            house_no=str(row["house_no"]).strip(),
                            custom_suggestion_selector=args.suggestion_selector,
                        )
                        status_label = "recorded"
                except Exception as exc:
                    run_error = str(exc)
                    LOGGER.error("[%s] Recording error: %s", company_name, exc)
                finally:
                    if recording_started:
                        try:
                            _stop_page_screencast(active_page)
                        except Exception as stop_exc:
                            LOGGER.error("[%s] Failed stopping screencast: %s", company_name, stop_exc)
                            if not run_error:
                                run_error = str(stop_exc)

                saved_video_path: str | None = str(video_path) if video_path.exists() else None
                if status_label == "recorded" and saved_video_path and not args.no_upload:
                    try:
                        video_url = UploadVideo(
                            server_url=args.server,
                            video_path=saved_video_path,
                            company_name=company_name,
                            wait_for_zoom=False,
                        )
                        status_label = "uploaded"
                    except Exception as up_exc:
                        run_error = f"Video recorded but upload failed: {up_exc}"
                        LOGGER.error("[%s] %s", company_name, run_error)

                if status_label in ("recorded", "uploaded"):
                    update_company_address_and_status(
                        company_id,
                        postcode=str(row.get("postcode") or "").strip() or None,
                        city=str(row.get("city") or "").strip() or None,
                        street=str(row.get("street") or "").strip() or None,
                        house_no=str(row.get("house_no") or "").strip() or None,
                        country=entry_outcome.country if entry_outcome else "Deutschland",
                        status=int(CompanyStatus.OK),
                    )

                record = {
                    "company_name": company_name,
                    "status": status_label,
                    "video_path": saved_video_path,
                    "video_url": video_url,
                    "address_source": address_source,
                    "country": entry_outcome.country if entry_outcome else None,
                    "city_autofilled": entry_outcome.city_autofilled if entry_outcome else False,
                    "street_suggested": entry_outcome.street_suggested if entry_outcome else False,
                    "error": run_error,
                }
                results.append(record)
                LOGGER.info(
                    "[%s] status=%s address_source=%s city_autofilled=%s street_suggested=%s video_url=%s",
                    company_name,
                    status_label,
                    address_source,
                    record["city_autofilled"],
                    record["street_suggested"],
                    video_url,
                )

                if args.stop_on_first and status_label in ("recorded", "uploaded"):
                    LOGGER.info("--stop-on-first triggered after %s", company_name)
                    break
        finally:
            context.close()

    return results


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    _pre_load_env(argv)

    parser = argparse.ArgumentParser(
        description="Record Magento checkout address entry with the QWFV autofill Chrome extension."
    )
    parser.add_argument(
        "--env-file",
        default=os.environ.get("QWFV_ENV_FILE", ".env"),
        help="Path to .env file loaded before resolving defaults.",
    )
    parser.add_argument(
        "--company",
        default=os.environ.get("QWFV_COMPANY"),
        help="Process only this exact company_name from PostgreSQL.",
    )
    parser.add_argument(
        "--domains-file",
        default=os.environ.get("QWFV_DOMAINS_FILE"),
        help="Optional text file of target domains/URLs (one per line) to seed into companies and process.",
    )
    parser.add_argument(
        "--filename-prefix",
        default=os.environ.get("QWFV_FILENAME_PREFIX"),
        help="Optional prefix (e.g. your surname) prepended to saved .webm filenames.",
    )
    parser.add_argument(
        "--re-record",
        action="store_true",
        default=_env_bool("QWFV_RE_RECORD", False),
        help="Process matching companies even if a video row already exists.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=int(os.environ["QWFV_LIMIT"]) if os.environ.get("QWFV_LIMIT") else None,
        help="Process at most N companies without video.",
    )
    parser.add_argument(
        "--extension-dir",
        default=os.environ.get("QWFV_EXTENSION_DIR", DEFAULT_EXTENSION_DIR),
        help="Directory containing extracted QWFV extension (manifest.json).",
    )
    parser.add_argument(
        "--no-auto-download",
        action="store_true",
        default=_env_bool("QWFV_NO_AUTO_DOWNLOAD", False),
        help="Do not download QWFV extension zip automatically if missing.",
    )
    parser.add_argument(
        "--profile-dir",
        default=os.environ.get("QWFV_PROFILE_DIR", DEFAULT_PROFILE_DIR),
        help="Persistent Chromium profile directory (default: ./.chrome-profile).",
    )
    parser.add_argument(
        "--server",
        default=os.environ.get("QWFV_SERVER_URL", os.environ.get("SERVER_URL", "http://localhost:8000")),
        help="Web-service base URL for POST /upload (default: http://localhost:8000).",
    )
    parser.add_argument(
        "--video-dir",
        default=os.environ.get("QWFV_VIDEO_DIR", "./video"),
        help="Directory to save recorded checkout videos (default: ./video).",
    )
    parser.add_argument(
        "--width",
        type=int,
        default=_env_int("QWFV_WIDTH", 1280),
        help="Viewport and video width (default: 1280).",
    )
    parser.add_argument(
        "--height",
        type=int,
        default=_env_int("QWFV_HEIGHT", 720),
        help="Viewport and video height (default: 720).",
    )
    parser.add_argument(
        "--suggestion-selector",
        default=os.environ.get("QWFV_SUGGESTION_SELECTOR"),
        help="Optional CSS selector override for QWFV autocomplete suggestion items.",
    )
    parser.add_argument(
        "--stop-on-first",
        action="store_true",
        default=_env_bool("QWFV_STOP_ON_FIRST", False),
        help="Stop after recording the first company successfully.",
    )
    parser.add_argument(
        "--no-upload",
        action="store_true",
        default=_env_bool("QWFV_NO_UPLOAD", False),
        help="Record locally without uploading to --server.",
    )
    parser.add_argument(
        "--use-agent",
        action="store_true",
        default=_env_bool("QWFV_USE_AGENT", False),
        help="Use Task 4 Browser-Use AI agent over CDP to reach checkout instead of deterministic selectors.",
    )
    parser.add_argument(
        "--agent-fallback",
        action="store_true",
        default=_env_bool("QWFV_AGENT_FALLBACK", False),
        help="Fall back to Task 4 Browser-Use AI agent over CDP if deterministic checkout navigation fails.",
    )
    parser.add_argument(
        "--cdp-port",
        type=int,
        default=_env_int("QWFV_CDP_PORT", 9222),
        help="CDP port used when --use-agent is active (default: 9222).",
    )
    parser.add_argument(
        "--max-steps",
        type=int,
        default=_env_int("QWFV_MAX_STEPS", 35),
        help="Max agent steps when --use-agent is active (default: 35).",
    )
    parser.add_argument(
        "--agent-timeout",
        type=int,
        default=_env_int("QWFV_AGENT_TIMEOUT", 150),
        help="Agent timeout seconds when --use-agent is active (default: 150).",
    )
    parser.add_argument(
        "--http-timeout",
        type=int,
        default=_env_int("QWFV_HTTP_TIMEOUT", 15),
        help="HTTP timeout seconds for Impressum fallback (default: 15).",
    )
    parser.add_argument(
        "--no-impressum-playwright",
        action="store_true",
        default=_env_bool("QWFV_NO_IMPRESSUM_PLAYWRIGHT", False),
        help="Disable Playwright fallback inside Task 3 Impressum extraction.",
    )
    parser.add_argument(
        "--output",
        default=os.environ.get("QWFV_OUTPUT", "qwfv_results.json"),
        help="Output path for per-company JSON results (default: qwfv_results.json).",
    )
    return parser.parse_args(list(argv) if argv is not None else None)


def main(argv: Sequence[str] | None = None) -> int:
    configure_logging()
    args = parse_args(argv)
    try:
        results = process_companies(args)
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
