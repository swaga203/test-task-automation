from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import socket
import time
from dataclasses import dataclass
from enum import IntEnum
from typing import Any
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

MAX_TEXT_CHARS = 8000
HEAD_MARGIN_CHARS = 120
TAIL_MARGIN_CHARS = 400
DEFAULT_DEEPSEEK_URL = "https://api.deepseek.com/chat/completions"
DEFAULT_DEEPSEEK_MODEL = "deepseek-chat"
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

SYSTEM_PROMPT = """\
You extract legally required company information ("Impressum" / "Imprint") from
German-language website text.

Return ONLY a valid JSON object (no markdown fences, no commentary) that parses
with json.loads. The JSON must have exactly these keys:

{
  "company_name": "<string or null>",
  "postal_address": {
    "street": "<string or null>",
    "house_no": "<string or null>",
    "postcode": "<string or null>",
    "city": "<string or null>",
    "country": "<string or null>"
  },
  "handelsregister": "<string or null>",
  "vat_number": "<string or null>",
  "phone": "<string or null>",
  "email": "<string or null>",
  "responsible_person": "<string or null>"
}

Rules:
- Extract ONLY information actually present in the text; use null when absent.
- Do not invent or guess values.
- phone: keep the international format when possible (e.g. +49 ...).
- vat_number: German VAT ids look like DE followed by 9 digits.
- email: lowercase.
- responsible_person: the named person or role legally responsible for the
  content (e.g. Geschaeftsfuehrer, Vorstand, "inhaltlich verantwortlich").
- Output valid JSON only.
"""


class CompanyStatus(IntEnum):
    OK = 0
    NO_IMPRESSUM_LINK_FOUND = 1
    PARSING_FAILED = 2
    ADDRESS_INCOMPLETE = 3
    ERROR = 4
    NO_WEBSITE = 5


class DeepSeekTransportError(RuntimeError):
    """Raised when DeepSeek API fails at HTTP/transport level."""


@dataclass(frozen=True)
class OptimizationResult:
    text: str
    original_chars: int
    optimized_chars: int
    original_tokens: int
    optimized_tokens: int
    strategy: str


def estimate_tokens(text: str) -> int:
    return len(text) // 4


def _is_non_public_ip(ip_str: str) -> bool:
    ip = ipaddress.ip_address(ip_str)
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_public_http_url(url: str, resolve_dns: bool = False) -> str:
    parsed = urlparse(url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Unsupported or invalid URL: {url}")

    hostname = (parsed.hostname or "").strip().lower()
    if not hostname:
        raise ValueError(f"Missing hostname in URL: {url}")

    if hostname in ("localhost", "localhost.localdomain") or hostname.endswith(".local"):
        raise ValueError(f"Blocked local hostname: {hostname}")

    ip_obj = None
    try:
        ip_obj = ipaddress.ip_address(hostname)
    except ValueError:
        ip_obj = None

    if ip_obj is not None:
        if _is_non_public_ip(hostname):
            raise ValueError(f"Blocked non-public IP address: {hostname}")
    elif resolve_dns:
        try:
            infos = socket.getaddrinfo(hostname, None)
            for info in infos:
                addr = info[4][0]
                if _is_non_public_ip(addr):
                    raise ValueError(f"Blocked non-public resolved IP {addr} for {hostname}")
        except socket.gaierror:
            # Let requests handle DNS resolution failure as a normal transport error
            pass

    return url


def normalize_url(raw_url: str | None) -> str | None:
    if raw_url is None:
        return None
    cleaned = raw_url.strip()
    if not cleaned:
        return None
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", cleaned):
        cleaned = f"https://{cleaned}"
    return cleaned


def _make_soup(html: str) -> BeautifulSoup:
    try:
        return BeautifulSoup(html, "lxml")
    except Exception:
        return BeautifulSoup(html, "html.parser")


def find_impressum_link(html: str, base_url: str) -> str | None:
    soup = _make_soup(html)
    anchors = soup.find_all("a", href=True)

    # 1. Exact visible text match: impressum or imprint (case-insensitive)
    for a in anchors:
        href = (a.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        visible = re.sub(r"\s+", " ", a.get_text(" ", strip=True)).strip().lower()
        if visible in ("impressum", "imprint"):
            resolved = urljoin(base_url, href)
            parsed = urlparse(resolved)
            if parsed.scheme.lower() in ("http", "https"):
                return resolved

    # 2. Fallback: href contains impressum or imprint
    for a in anchors:
        href = (a.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        href_lower = href.lower()
        if "impressum" in href_lower or "imprint" in href_lower:
            resolved = urljoin(base_url, href)
            parsed = urlparse(resolved)
            if parsed.scheme.lower() in ("http", "https"):
                return resolved

    return None


def extract_visible_text(html: str) -> str:
    soup = _make_soup(html)
    for tag in soup(["script", "style", "noscript", "svg", "nav", "header", "footer", "form"]):
        tag.decompose()

    raw_text = soup.get_text(separator="\n")
    lines = [re.sub(r"[ \t\r\f\v]+", " ", line).strip() for line in raw_text.splitlines()]
    lines = [line for line in lines if line]
    text = "\n".join(lines)

    # Fallback if a site placed its entire Impressum inside <footer> or <form>
    if not text:
        soup_fb = _make_soup(html)
        for tag in soup_fb(["script", "style", "noscript", "svg"]):
            tag.decompose()
        raw_fb = soup_fb.get_text(separator="\n")
        fb_lines = [re.sub(r"[ \t\r\f\v]+", " ", line).strip() for line in raw_fb.splitlines()]
        fb_lines = [line for line in fb_lines if line]
        text = "\n".join(fb_lines)

    return text


_HEAD_ANCHOR_RE = re.compile(
    r"(?im)\b(?:impressum|imprint|angaben\s+gem(?:ä|ae)ß\s+§\s*5\s*(?:tmg|ddg)|"
    r"anbieter(?:kennzeichnung)?|diensteanbieter)\b"
)

_TAIL_ANCHOR_PATTERNS = [
    re.compile(r"(?:\+49|0049)[\s\-./()]*\d[\d\s\-./()]{4,}"),
    re.compile(r"\bDE\s?\d{9}\b"),
    re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"),
    re.compile(r"(?i)(?:\bHRB\s?\d+|\bHRA\s?\d+|\bRegistergericht\b|\bAmtsgericht\b)"),
    re.compile(
        r"(?i)(?:\bVerantwortlich\b|\bVertreten\s+durch\b|\bGeschäftsführer(?:in)?\b|"
        r"\bInhaltlich\s+verantwortlich\b|\bVorstand\b)"
    ),
]

_LEGAL_KEEP_LINE_RE = re.compile(
    r"(?i)(?:impressum|imprint|tmg|ddg|anbieter|straße|strasse|str\.|\b\d{5}\b|"
    r"tel|telefon|fax|e-?mail|mail|@|\+49|0049|ust|de\s?\d{9}|hrb|hra|register|"
    r"amtsgericht|vertreten|geschäftsführer|verantwortlich|vorstand|gmbh|ag\b|ug\b|kg\b|ohg\b|mbh)"
)

_BOILERPLATE_LINE_RE = re.compile(
    r"(?i)^(?:"
    r"men[üu]|menu|navigation|skip to content|zum hauptinhalt|"
    r"cookie[- ]?(?:einstellungen|hinweis|banner|richtlinie|consent|akzeptieren|ablehnen)|"
    r"alle akzeptieren|nur notwendige|datenschutz(?:erklärung)?|privacy policy|"
    r"agb|allgemeine geschäftsbedingungen|nutzungsbedingungen|barrierefreiheit|"
    r"karriere|newsletter|sitemap|suche|search|"
    r"deutsch|english|français|español|italiano|de|en|fr|"
    r"©\s*\d{4}.*|copyright\s*\d{4}.*"
    r")$"
)


def _strip_boilerplate_lines(text: str) -> str:
    kept: list[str] = []
    seen_short_nav: set[str] = set()
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if _BOILERPLATE_LINE_RE.match(line) and not _LEGAL_KEEP_LINE_RE.search(line):
            continue
        # Drop duplicate short nav items like repeated "Impressum" / "Kontakt" menu entries
        lower = line.lower()
        if len(line) <= 25 and lower in ("kontakt", "contact", "home", "startseite"):
            continue
        if lower in ("impressum", "imprint") and lower in seen_short_nav:
            continue
        if lower in ("impressum", "imprint"):
            seen_short_nav.add(lower)
        kept.append(line)
    return "\n".join(kept)


def _has_strong_signal(text: str) -> bool:
    return any(pattern.search(text) for pattern in _TAIL_ANCHOR_PATTERNS)


def _find_last_tail_end(text: str) -> int | None:
    last_end: int | None = None
    for pattern in _TAIL_ANCHOR_PATTERNS:
        for match in pattern.finditer(text):
            if last_end is None or match.end() > last_end:
                last_end = match.end()
    return last_end


def _extract_keyword_windows(text: str, radius: int = 2) -> str:
    lines = text.splitlines()
    keep_indices: set[int] = set()
    for idx, line in enumerate(lines):
        if _LEGAL_KEEP_LINE_RE.search(line):
            for k in range(max(0, idx - radius), min(len(lines), idx + radius + 1)):
                keep_indices.add(k)
    if not keep_indices:
        return text
    return "\n".join(lines[i] for i in sorted(keep_indices))


def _head_tail_window(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    sep = "\n...\n"
    avail = max(100, max_chars - len(sep))
    head_len = int(avail * 0.65)
    tail_len = avail - head_len
    return text[:head_len].rstrip() + sep + text[-tail_len:].lstrip()


def optimize_impressum_text(text: str, max_chars: int = MAX_TEXT_CHARS) -> OptimizationResult:
    orig_chars = len(text)
    orig_tokens = estimate_tokens(text)

    if orig_chars <= max_chars:
        return OptimizationResult(
            text=text,
            original_chars=orig_chars,
            optimized_chars=orig_chars,
            original_tokens=orig_tokens,
            optimized_tokens=orig_tokens,
            strategy="under_threshold",
        )

    cleaned = _strip_boilerplate_lines(text)
    if len(cleaned) <= max_chars:
        return OptimizationResult(
            text=cleaned,
            original_chars=orig_chars,
            optimized_chars=len(cleaned),
            original_tokens=orig_tokens,
            optimized_tokens=estimate_tokens(cleaned),
            strategy="boilerplate_stripped",
        )

    head_match = _HEAD_ANCHOR_RE.search(cleaned)
    tail_end = _find_last_tail_end(cleaned)

    candidate = cleaned
    strategy = "boilerplate_stripped"

    if head_match is not None and tail_end is not None and tail_end > head_match.start():
        start_idx = max(0, head_match.start() - HEAD_MARGIN_CHARS)
        end_idx = min(len(cleaned), tail_end + TAIL_MARGIN_CHARS)
        sandwich = cleaned[start_idx:end_idx].strip()
        if _HEAD_ANCHOR_RE.search(sandwich) and _has_strong_signal(sandwich):
            candidate = sandwich
            strategy = "sandwich_head_tail"
    elif head_match is not None:
        start_idx = max(0, head_match.start() - HEAD_MARGIN_CHARS)
        candidate = cleaned[start_idx:].strip()
        strategy = "head_anchor_only"
    elif tail_end is not None:
        end_idx = min(len(cleaned), tail_end + TAIL_MARGIN_CHARS)
        candidate = cleaned[:end_idx].strip()
        strategy = "tail_anchor_only"

    if len(candidate) > max_chars:
        windowed = _extract_keyword_windows(candidate, radius=2)
        if _has_strong_signal(windowed):
            candidate = windowed
            strategy = f"{strategy}+keyword_windows"

    if len(candidate) > max_chars:
        candidate = _head_tail_window(candidate, max_chars)
        strategy = f"{strategy}+head_tail_window"

    # Verification: ensure we didn't accidentally strip away all legal signals
    if not _has_strong_signal(candidate) and _has_strong_signal(cleaned):
        candidate = _head_tail_window(cleaned, max_chars)
        strategy = "fallback_head_tail_window"

    return OptimizationResult(
        text=candidate,
        original_chars=orig_chars,
        optimized_chars=len(candidate),
        original_tokens=orig_tokens,
        optimized_tokens=estimate_tokens(candidate),
        strategy=strategy,
    )


def _clean_str(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    if not s or s.lower() in ("null", "none", "n/a"):
        return None
    return s


def format_postal_address(postal_obj: Any) -> str | None:
    if isinstance(postal_obj, str):
        return _clean_str(postal_obj)
    if not isinstance(postal_obj, dict):
        return None

    street = _clean_str(postal_obj.get("street"))
    house_no = _clean_str(postal_obj.get("house_no"))
    postcode = _clean_str(postal_obj.get("postcode"))
    city = _clean_str(postal_obj.get("city"))
    country = _clean_str(postal_obj.get("country"))

    line1 = " ".join(p for p in (street, house_no) if p)
    line2 = " ".join(p for p in (postcode, city) if p)
    parts = [p for p in (line1, line2, country) if p]
    return ", ".join(parts) if parts else None


def evaluate_extraction(parsed_json: Any, csv_company_name: str) -> tuple[CompanyStatus, dict[str, Any]]:
    if not isinstance(parsed_json, dict) or not parsed_json:
        return CompanyStatus.PARSING_FAILED, {
            "legal_name": None,
            "postal_address": None,
            "handelsregister": None,
            "vat_number": None,
            "phone": None,
            "email": None,
            "responsible_person": None,
            "raw_json": parsed_json if isinstance(parsed_json, dict) else {},
        }

    raw_company = _clean_str(parsed_json.get("company_name"))
    postal_raw = parsed_json.get("postal_address")
    if isinstance(postal_raw, dict):
        street = _clean_str(postal_raw.get("street"))
        house_no = _clean_str(postal_raw.get("house_no"))
        postcode = _clean_str(postal_raw.get("postcode"))
        city = _clean_str(postal_raw.get("city"))
        country = _clean_str(postal_raw.get("country"))
    else:
        street = house_no = postcode = city = country = None

    handelsregister = _clean_str(parsed_json.get("handelsregister"))
    vat_number = _clean_str(parsed_json.get("vat_number"))
    phone = _clean_str(parsed_json.get("phone"))
    email = _clean_str(parsed_json.get("email"))
    if email:
        email = email.lower()
    responsible_person = _clean_str(parsed_json.get("responsible_person"))

    any_detected = any(
        val is not None
        for val in (
            raw_company,
            street,
            house_no,
            postcode,
            city,
            country,
            handelsregister,
            vat_number,
            phone,
            email,
            responsible_person,
        )
    )

    if not any_detected:
        return CompanyStatus.PARSING_FAILED, {
            "legal_name": None,
            "postal_address": None,
            "handelsregister": None,
            "vat_number": None,
            "phone": None,
            "email": None,
            "responsible_person": None,
            "raw_json": parsed_json,
        }

    address_complete = all(
        val is not None for val in (postcode, city, street, house_no)
    )
    status = CompanyStatus.OK if address_complete else CompanyStatus.ADDRESS_INCOMPLETE

    return status, {
        "legal_name": raw_company or csv_company_name,
        "postal_address": format_postal_address(postal_raw),
        "handelsregister": handelsregister,
        "vat_number": vat_number,
        "phone": phone,
        "email": email,
        "responsible_person": responsible_person,
        "raw_json": parsed_json,
    }


def extract_impressum_with_deepseek(
    optimized_text: str,
    api_key: str | None = None,
    model: str | None = None,
    api_url: str = DEFAULT_DEEPSEEK_URL,
    max_retries: int = 3,
    timeout: int = 60,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    resolved_key = (api_key if api_key is not None else os.environ.get("DEEPSEEK_API_KEY", "")).strip()
    if not resolved_key:
        raise DeepSeekTransportError("DEEPSEEK_API_KEY environment variable is not set")

    resolved_model = (model or os.environ.get("DEEPSEEK_MODEL") or DEFAULT_DEEPSEEK_MODEL).strip()
    http = session or requests

    payload = {
        "model": resolved_model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": f"Extract the Impressum data from the text below and return JSON:\n\n{optimized_text}",
            },
        ],
        "response_format": {"type": "json_object"},
        "max_tokens": 1024,
        "temperature": 0,
    }
    headers = {"Authorization": f"Bearer {resolved_key}"}

    for attempt in range(1, max_retries + 1):
        try:
            resp = http.post(api_url, headers=headers, json=payload, timeout=timeout)
        except requests.RequestException as exc:
            raise DeepSeekTransportError(f"DeepSeek request failed: {exc}") from exc

        if resp.status_code >= 400:
            raise DeepSeekTransportError(
                f"DeepSeek API returned HTTP {resp.status_code}: {resp.text[:300]}"
            )

        try:
            body = resp.json()
            content = body["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            if attempt < max_retries:
                time.sleep(attempt)
                continue
            return {}

        if not isinstance(content, str) or not content.strip():
            logger.warning("DeepSeek returned empty content (attempt %d/%d)", attempt, max_retries)
            if attempt < max_retries:
                time.sleep(attempt)
                continue
            return {}

        try:
            parsed = json.loads(content)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            logger.warning("DeepSeek returned invalid JSON (attempt %d/%d)", attempt, max_retries)
            if attempt < max_retries:
                time.sleep(attempt)
                continue
            return {}

    return {}
