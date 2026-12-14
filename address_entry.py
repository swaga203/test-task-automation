from __future__ import annotations

import os
import random
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Sequence

DEFAULT_SUGGESTION_SELECTORS: tuple[str, ...] = (
    os.environ.get("QWFV_SUGGESTION_SELECTOR", "").strip(),
    '[role="option"]',
    '[role="listbox"] li',
    ".qAutocomplete li",
    ".qAutocomplete div",
    '[class*="qAutocomplete"] li',
    '[class*="qAutocomplete"] div',
    ".qwfv-suggestion",
    ".qwfv-suggestions li",
    ".qwfv-dropdown li",
    ".qwfv-autocomplete li",
    ".autocomplete-suggestion",
    ".autocomplete-suggestions div",
    ".ui-autocomplete .ui-menu-item",
    ".ui-autocomplete li",
    ".pac-container .pac-item",
    "ul.dropdown-menu li",
)

COUNTRY_SELECTORS: tuple[str, ...] = (
    'select[name="country_id"]',
    'select[name*="country"]',
    'select[id*="country"]',
    'select[name*="land" i]',
    'select[autocomplete="country"]',
    'select[autocomplete="country-name"]',
)

POSTCODE_SELECTORS: tuple[str, ...] = (
    'input[name="postcode"]',
    'input[name*="postcode"]',
    'input[name*="zip"]',
    'input[name*="plz"]',
    'input[name*="postleitzahl" i]',
    'input[id*="postcode"]',
    'input[autocomplete="postal-code"]',
)

CITY_SELECTORS: tuple[str, ...] = (
    'input[name="city"]',
    'input[name*="city"]',
    'input[name*="ort"]',
    'input[name*="stadt"]',
    'input[id*="city"]',
    'input[autocomplete="address-level2"]',
)

STREET_SELECTORS: tuple[str, ...] = (
    'input[name="street[0]"]',
    'input[name="street"]',
    'input[name*="street[0]"]',
    'input[name*="street"]',
    'input[name*="strasse"]',
    'input[name*="anschrift" i]',
    'input[id*="street"]',
    'input[autocomplete="street-address"]',
    'input[autocomplete="address-line1"]',
)

SEPARATE_HOUSE_NO_SELECTORS: tuple[str, ...] = (
    'input[name*="housenumber"]',
    'input[name*="house_no"]',
    'input[name*="house_number"]',
    'input[name*="hausnummer"]',
    'input[name*="hnr"]',
    'input[id*="housenumber"]',
    'input[id*="house_no"]',
    'input[id*="hausnummer"]',
    'input[placeholder*="Hausnummer" i]',
    'input[aria-label*="Hausnummer" i]',
    'input[placeholder*="House number" i]',
    'input[aria-label*="House number" i]',
)

GERMANY_LABELS: tuple[str, ...] = ("Deutschland", "Germany")


@dataclass
class AddressEntryOutcome:
    country: str
    city_autofilled: bool
    city_suggested: bool
    street_suggested: bool
    house_no_entered: bool
    final_postcode: str
    final_city: str
    final_street: str
    final_house_no: str


def normalize_suggestion_text(text: str | None) -> str:
    if not text:
        return ""
    return re.sub(r"\s+", " ", text).strip().casefold()


def _canonicalize_street_token(norm_text: str) -> str:
    s = re.sub(r"straße\b", "str", norm_text)
    s = re.sub(r"strasse\b", "str", s)
    s = re.sub(r"str\.\s*", "str ", s)
    return re.sub(r"\s+", " ", s).strip()


def suggestion_matches_target(candidate_text: str | None, target_text: str) -> bool:
    cand = normalize_suggestion_text(candidate_text)
    target = normalize_suggestion_text(target_text)
    if not cand or not target:
        return False
    if cand == target:
        return True
    cand_primary = cand.split(",", 1)[0].strip()
    if cand_primary == target:
        return True
    return _canonicalize_street_token(cand_primary) == _canonicalize_street_token(target)


def build_suggestion_selectors(custom_selector: str | None = None) -> tuple[str, ...]:
    selectors: list[str] = []
    if custom_selector and custom_selector.strip():
        selectors.append(custom_selector.strip())
    for sel in DEFAULT_SUGGESTION_SELECTORS:
        if sel and sel not in selectors:
            selectors.append(sel)
    return tuple(selectors)


def is_address_complete(row: dict[str, Any]) -> bool:
    return all(
        bool(str(row.get(col) or "").strip())
        for col in ("postcode", "city", "street", "house_no")
    )


def merge_missing_address_fields(
    existing_row: dict[str, Any],
    extracted_postal: dict[str, Any] | None,
) -> dict[str, str | None]:
    postal = extracted_postal if isinstance(extracted_postal, dict) else {}
    merged: dict[str, str | None] = {}
    for col in ("postcode", "city", "street", "house_no", "country"):
        cur = str(existing_row.get(col) or "").strip()
        if cur:
            merged[col] = cur
        else:
            ext = str(postal.get(col) or "").strip()
            merged[col] = ext if ext else None
    return merged


def _find_first_visible_locator(page: Any, selectors: Sequence[str], timeout_ms: int = 2000) -> Any | None:
    for selector in selectors:
        try:
            loc = page.locator(selector)
            count = loc.count()
            for i in range(count):
                item = loc.nth(i)
                if item.is_visible():
                    return item
        except Exception:
            continue

    deadline = time.monotonic() + (timeout_ms / 1000.0)
    while time.monotonic() < deadline:
        for selector in selectors:
            try:
                loc = page.locator(selector)
                count = loc.count()
                for i in range(count):
                    item = loc.nth(i)
                    if item.is_visible():
                        return item
            except Exception:
                continue
        time.sleep(0.15)
    return None


def _move_and_click(page: Any, locator: Any, steps: int = 18) -> None:
    locator.scroll_into_view_if_needed()
    box = locator.bounding_box()
    if box:
        cx = box["x"] + box["width"] / 2.0
        cy = box["y"] + box["height"] / 2.0
        page.mouse.move(cx, cy, steps=steps)
        page.mouse.click(cx, cy)
    else:
        locator.click()


def _clear_and_focus_input(page: Any, locator: Any) -> None:
    _move_and_click(page, locator)
    try:
        locator.fill("")
    except Exception:
        page.keyboard.press("Control+A")
        page.keyboard.press("Backspace")


def _select_country_germany(page: Any) -> str:
    select_loc = _find_first_visible_locator(page, COUNTRY_SELECTORS, timeout_ms=8000)
    if select_loc is None:
        raise RuntimeError("Country <select> control not found on checkout form")

    select_loc.scroll_into_view_if_needed()
    box = select_loc.bounding_box()
    if box:
        page.mouse.move(box["x"] + box["width"] / 2.0, box["y"] + box["height"] / 2.0, steps=15)

    for label in GERMANY_LABELS:
        try:
            chosen = select_loc.select_option(label=label)
            if chosen:
                selected_text = _read_selected_country_label(select_loc)
                return selected_text or label
        except Exception:
            continue

    try:
        chosen = select_loc.select_option(value="DE")
        if chosen:
            selected_text = _read_selected_country_label(select_loc)
            return selected_text or "Deutschland"
    except Exception:
        pass

    matched_val = select_loc.evaluate(
        """el => {
            const opts = Array.from(el.options || []);
            const hit = opts.find(o => {
                const t = (o.textContent || '').trim().toLowerCase();
                const v = (o.value || '').trim().toLowerCase();
                return v === 'de' || t === 'deutschland' || t === 'germany' || t.includes('deutschland');
            });
            return hit ? hit.value : null;
        }"""
    )
    if matched_val:
        select_loc.select_option(value=matched_val)
        selected_text = _read_selected_country_label(select_loc)
        return selected_text or "Deutschland"

    raise RuntimeError("Could not set country to Deutschland (DE)")


def reveal_manual_address_fields(page: Any) -> None:
    try:
        page.evaluate(
            """() => {
                try {
                    const bypassLink = document.querySelector('.address-autofill-bypass a');
                    if (bypassLink && bypassLink.offsetParent !== null) {
                        bypassLink.click();
                    }
                    if (typeof window.require === 'function') {
                        const reveal = (reg) => {
                            if (!reg || typeof reg.filter !== 'function') return;
                            for (const bp of reg.filter(c => c && typeof c.editAddress === 'function')) {
                                try { bp.editAddress(); } catch (e) {}
                            }
                            for (const comp of reg.filter(c => c && typeof c.toggleFields === 'function' && typeof c.visible === 'function')) {
                                try {
                                    comp.visible(false);
                                    comp.toggleFields(true, true);
                                } catch (e) {}
                            }
                        };
                        if (typeof window.require.defined === 'function' && window.require.defined('uiRegistry')) {
                            reveal(window.require('uiRegistry'));
                        } else {
                            window.require(['uiRegistry'], reveal);
                        }
                    }
                } catch (e) {}
            }"""
        )
    except Exception:
        pass


def _read_selected_country_label(select_loc: Any) -> str:
    try:
        return str(
            select_loc.evaluate(
                "el => el.options && el.selectedIndex >= 0 ? (el.options[el.selectedIndex].textContent || '').trim() : ''"
            )
            or ""
        )
    except Exception:
        return ""


def _wait_for_city_autofill(
    city_loc: Any,
    target_city: str,
    poll_timeout_ms: int = 2500,
    poll_interval_ms: int = 200,
) -> tuple[bool, str]:
    deadline = time.monotonic() + (poll_timeout_ms / 1000.0)
    last_val = ""
    while time.monotonic() < deadline:
        try:
            last_val = str(city_loc.input_value() or "").strip()
        except Exception:
            last_val = ""
        if last_val:
            if normalize_suggestion_text(last_val) == normalize_suggestion_text(target_city):
                return True, last_val
            return True, last_val
        time.sleep(poll_interval_ms / 1000.0)
    return False, last_val


def _find_visible_suggestion_by_selectors(
    page: Any,
    target_value: str,
    custom_selector: str | None = None,
) -> Any | None:
    for selector in build_suggestion_selectors(custom_selector):
        try:
            loc = page.locator(selector)
            count = loc.count()
            for i in range(count):
                item = loc.nth(i)
                if not item.is_visible():
                    continue
                txt = item.inner_text()
                if suggestion_matches_target(txt, target_value):
                    return item
        except Exception:
            continue
    return None


def _find_nearby_suggestion_coords(
    page: Any,
    input_loc: Any,
    target_value: str,
) -> tuple[float, float] | None:
    target_norm = normalize_suggestion_text(target_value)
    if not target_norm:
        return None
    try:
        coords = input_loc.evaluate(
            """(el, targetNorm) => {
                const normalize = s => (s || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                const inRect = el.getBoundingClientRect();
                const roots = [];
                if (el.parentElement) roots.push(el.parentElement);
                if (el.parentElement && el.parentElement.parentElement) roots.push(el.parentElement.parentElement);
                roots.push(document.body);

                for (const root of roots) {
                    if (!root) continue;
                    const candidates = root.querySelectorAll('li, [role="option"], button, a, div, span');
                    for (const node of candidates) {
                        if (node === el || node.contains(el)) continue;
                        const rect = node.getBoundingClientRect();
                        if (rect.width <= 0 || rect.height <= 0 || rect.height > 120) continue;
                        if (Math.abs(rect.left - inRect.left) > 350 && Math.abs(rect.top - inRect.bottom) > 450) continue;
                        const text = normalize(node.innerText || node.textContent);
                        if (text === targetNorm) {
                            return { x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 };
                        }
                    }
                }
                return null;
            }""",
            target_norm,
        )
        if isinstance(coords, dict) and "x" in coords and "y" in coords:
            return float(coords["x"]), float(coords["y"])
    except Exception:
        return None
    return None


def find_and_click_suggestion(
    page: Any,
    input_loc: Any,
    target_value: str,
    custom_selector: str | None = None,
) -> bool:
    option_loc = _find_visible_suggestion_by_selectors(
        page,
        target_value,
        custom_selector=custom_selector,
    )
    if option_loc is not None:
        _move_and_click(page, option_loc, steps=15)
        return True

    coords = _find_nearby_suggestion_coords(page, input_loc, target_value)
    if coords is not None:
        cx, cy = coords
        page.mouse.move(cx, cy, steps=15)
        page.mouse.click(cx, cy)
        return True

    return False


def type_letters_and_select_suggestion(
    page: Any,
    input_loc: Any,
    target_value: str,
    *,
    custom_selector: str | None = None,
    min_delay_ms: int = 500,
    max_delay_ms: int = 700,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> bool:
    _clear_and_focus_input(page, input_loc)
    for ch in target_value:
        page.keyboard.type(ch)
        pause_ms = random.randint(min_delay_ms, max_delay_ms)
        sleep_fn(pause_ms / 1000.0)
        if find_and_click_suggestion(page, input_loc, target_value, custom_selector=custom_selector):
            return True
    return False


def _find_house_number_by_label(page: Any) -> Any | None:
    try:
        selector = page.evaluate(
            """() => {
                const isVisible = el => {
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0 && getComputedStyle(el).visibility !== 'hidden';
                };
                const matchRe = /(hausnummer|house\\s*no\\.?|house\\s*number|\\bhnr\\b)/i;
                const excludeRe = /(adresszusatz|address\\s*line\\s*2|zusatz|company|firma)/i;
                const inputs = Array.from(document.querySelectorAll('input'));
                for (const el of inputs) {
                    const t = (el.type || 'text').toLowerCase();
                    if (!['text', 'tel', 'number', 'search', ''].includes(t)) continue;
                    if (!isVisible(el)) continue;

                    const chunks = [el.name || '', el.id || '', el.placeholder || '', el.getAttribute('aria-label') || ''];
                    if (el.id) {
                        const lbl = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
                        if (lbl) chunks.push(lbl.innerText || lbl.textContent || '');
                    }
                    const fieldWrap = el.closest('.field, .form-group, .control, tr, div');
                    if (fieldWrap) {
                        const lbl = fieldWrap.querySelector('label, .label');
                        if (lbl) chunks.push(lbl.innerText || lbl.textContent || '');
                    }
                    const combined = chunks.join(' ').trim();
                    if (matchRe.test(combined) && !excludeRe.test(combined)) {
                        if (el.id) return `#${CSS.escape(el.id)}`;
                        if (el.name) return `input[name="${el.name.replace(/"/g, '\\"')}"]`;
                    }
                }
                return null;
            }"""
        )
        if isinstance(selector, str) and selector:
            return _find_first_visible_locator(page, (selector,), timeout_ms=400)
    except Exception:
        return None
    return None


def _append_house_number_to_street(
    page: Any,
    street_loc: Any,
    street: str,
    house_no: str,
) -> None:
    separate_loc = _find_first_visible_locator(page, SEPARATE_HOUSE_NO_SELECTORS, timeout_ms=500)
    if separate_loc is None:
        separate_loc = _find_house_number_by_label(page)
    if separate_loc is not None:
        _clear_and_focus_input(page, separate_loc)
        page.keyboard.type(house_no, delay=80)
        return

    _move_and_click(page, street_loc, steps=12)
    try:
        current_val = str(street_loc.input_value() or "").strip()
    except Exception:
        current_val = ""

    if not current_val:
        page.keyboard.type(f"{street} {house_no}", delay=80)
        return

    page.keyboard.press("End")
    if not current_val.endswith(house_no):
        page.keyboard.type(f" {house_no}", delay=80)


def perform_address_entry_scenario(
    page: Any,
    postcode: str,
    city: str,
    street: str,
    house_no: str,
    *,
    custom_suggestion_selector: str | None = None,
    min_delay_ms: int = 500,
    max_delay_ms: int = 700,
    autofill_wait_ms: int = 2500,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> AddressEntryOutcome:
    selected_country = _select_country_germany(page)
    reveal_manual_address_fields(page)
    sleep_fn(0.4)

    postcode_loc = _find_first_visible_locator(page, POSTCODE_SELECTORS, timeout_ms=5000)
    if postcode_loc is None:
        raise RuntimeError("Postcode input not found on checkout form")
    _clear_and_focus_input(page, postcode_loc)
    page.keyboard.type(postcode, delay=80)

    city_loc = _find_first_visible_locator(page, CITY_SELECTORS, timeout_ms=5000)
    if city_loc is None:
        raise RuntimeError("City input not found on checkout form")

    city_autofilled, autofilled_val = _wait_for_city_autofill(
        city_loc,
        city,
        poll_timeout_ms=autofill_wait_ms,
    )

    city_suggested = False
    if not city_autofilled:
        city_suggested = type_letters_and_select_suggestion(
            page,
            city_loc,
            city,
            custom_selector=custom_suggestion_selector,
            min_delay_ms=min_delay_ms,
            max_delay_ms=max_delay_ms,
            sleep_fn=sleep_fn,
        )

    street_loc = _find_first_visible_locator(page, STREET_SELECTORS, timeout_ms=5000)
    if street_loc is None:
        raise RuntimeError("Street input not found on checkout form")

    street_suggested = type_letters_and_select_suggestion(
        page,
        street_loc,
        street,
        custom_selector=custom_suggestion_selector,
        min_delay_ms=min_delay_ms,
        max_delay_ms=max_delay_ms,
        sleep_fn=sleep_fn,
    )

    sleep_fn(0.35)
    _append_house_number_to_street(page, street_loc, street, house_no)
    sleep_fn(0.8)

    try:
        final_postcode = str(postcode_loc.input_value() or "").strip()
    except Exception:
        final_postcode = postcode
    try:
        final_city = str(city_loc.input_value() or "").strip() or autofilled_val
    except Exception:
        final_city = autofilled_val or city
    try:
        final_street = str(street_loc.input_value() or "").strip()
    except Exception:
        final_street = f"{street} {house_no}"

    return AddressEntryOutcome(
        country=selected_country,
        city_autofilled=city_autofilled,
        city_suggested=city_suggested,
        street_suggested=street_suggested,
        house_no_entered=True,
        final_postcode=final_postcode,
        final_city=final_city,
        final_street=final_street,
        final_house_no=house_no,
    )
