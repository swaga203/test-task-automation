from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import psycopg2
from psycopg2.extras import Json, RealDictCursor
import requests

from impressum import (
    BROWSER_USER_AGENT,
    CompanyStatus,
    DeepSeekTransportError,
    evaluate_extraction,
    extract_impressum_with_deepseek,
    extract_visible_text,
    find_impressum_link,
    normalize_url,
    optimize_impressum_text,
    validate_public_http_url,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("enrich_companies")


def load_dotenv_file(env_path: str | Path = ".env") -> None:
    path = Path(env_path)
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            os.environ.setdefault(key, value)


def get_db_connection():
    return psycopg2.connect(
        host=os.environ.get("DB_HOST", "db"),
        port=os.environ.get("DB_PORT", "5432"),
        dbname=os.environ.get("DB_NAME", "videos"),
        user=os.environ.get("DB_USER", "video_user"),
        password=os.environ.get("DB_PASSWORD", "video_pass"),
        cursor_factory=RealDictCursor,
        connect_timeout=10,
    )


def ensure_companies_table() -> None:
    conn = get_db_connection()
    try:
        conn.autocommit = True
        with conn.cursor() as cursor:
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS companies (
                    id SERIAL PRIMARY KEY,
                    company_name TEXT NOT NULL UNIQUE,
                    language TEXT,
                    country TEXT,
                    postcode TEXT,
                    city TEXT,
                    street TEXT,
                    house_no TEXT,
                    web TEXT,
                    status INTEGER,
                    impressum_url TEXT,
                    legal_name TEXT,
                    postal_address TEXT,
                    handelsregister TEXT,
                    vat_number TEXT,
                    phone TEXT,
                    email TEXT,
                    responsible_person TEXT,
                    raw_json JSONB,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                """
            )
    finally:
        conn.close()


def fetch_target_companies(
    company_name: str | None = None,
    limit: int | None = None,
    status_filter: int | None = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []

    if company_name:
        clauses.append("company_name = %s")
        params.append(company_name.strip())
    elif status_filter is not None:
        clauses.append("status = %s")
        params.append(status_filter)
    else:
        clauses.append("(status IS NULL OR status <> %s)")
        params.append(int(CompanyStatus.OK))

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    limit_sql = ""
    if limit is not None and limit > 0:
        limit_sql = "LIMIT %s"
        params.append(limit)

    query = f"SELECT * FROM companies {where_sql} ORDER BY id ASC {limit_sql};"

    conn = get_db_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(query, tuple(params))
            return [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()


def update_company_status(
    company_id: int,
    status: CompanyStatus,
    impressum_url: str | None = None,
    fields: dict[str, Any] | None = None,
) -> None:
    conn = get_db_connection()
    try:
        with conn.cursor() as cursor:
            if fields is not None:
                cursor.execute(
                    """
                    UPDATE companies
                    SET status = %s,
                        impressum_url = %s,
                        legal_name = %s,
                        postal_address = %s,
                        handelsregister = %s,
                        vat_number = %s,
                        phone = %s,
                        email = %s,
                        responsible_person = %s,
                        raw_json = %s,
                        updated_at = NOW()
                    WHERE id = %s;
                    """,
                    (
                        int(status),
                        impressum_url,
                        fields.get("legal_name"),
                        fields.get("postal_address"),
                        fields.get("handelsregister"),
                        fields.get("vat_number"),
                        fields.get("phone"),
                        fields.get("email"),
                        fields.get("responsible_person"),
                        Json(fields.get("raw_json")) if fields.get("raw_json") is not None else None,
                        company_id,
                    ),
                )
            else:
                cursor.execute(
                    """
                    UPDATE companies
                    SET status = %s,
                        impressum_url = COALESCE(%s, impressum_url),
                        updated_at = NOW()
                    WHERE id = %s;
                    """,
                    (int(status), impressum_url, company_id),
                )
            conn.commit()
    finally:
        conn.close()


def safe_http_get(
    url: str,
    session: requests.Session,
    timeout: int = 15,
    max_redirects: int = 5,
) -> requests.Response:
    current_url = validate_public_http_url(url, resolve_dns=True)
    headers = {
        "User-Agent": BROWSER_USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
    }

    for _ in range(max_redirects + 1):
        resp = session.get(current_url, headers=headers, timeout=timeout, allow_redirects=False)
        if resp.is_redirect or resp.is_permanent_redirect:
            location = resp.headers.get("Location")
            if not location:
                break
            current_url = validate_public_http_url(urljoin(current_url, location), resolve_dns=True)
            continue
        resp.raise_for_status()
        if not resp.encoding or resp.encoding.lower() == "iso-8859-1":
            resp.encoding = resp.apparent_encoding or "utf-8"
        return resp

    raise requests.TooManyRedirects(f"Exceeded {max_redirects} redirects for {url}")


def _fetch_rendered_html_playwright(url: str, timeout_ms: int = 15000) -> str | None:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return None

    try:
        validate_public_http_url(url, resolve_dns=True)
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(user_agent=BROWSER_USER_AGENT)
                page.goto(url, wait_until="networkidle", timeout=timeout_ms)
                return page.content()
            finally:
                browser.close()
    except Exception as exc:
        logger.debug("Playwright fallback failed for %s: %s", url, exc)
        return None


def enrich_one_company(
    row: dict[str, Any],
    session: requests.Session,
    timeout: int = 15,
    delay_sec: float = 0.5,
    use_playwright_fallback: bool = True,
) -> CompanyStatus:
    company_id = int(row["id"])
    company_name = row["company_name"]
    raw_web = row.get("web")

    normalized_web = normalize_url(raw_web)
    if not normalized_web:
        logger.info("[%s] Empty web column -> status=%s (%d)", company_name, CompanyStatus.NO_WEBSITE.name, CompanyStatus.NO_WEBSITE)
        update_company_status(company_id, CompanyStatus.NO_WEBSITE)
        return CompanyStatus.NO_WEBSITE

    impressum_url: str | None = None

    try:
        home_resp = safe_http_get(normalized_web, session=session, timeout=timeout)
        home_final_url = home_resp.url or normalized_web
        impressum_url = find_impressum_link(home_resp.text, home_final_url)

        if not impressum_url and use_playwright_fallback:
            rendered_home = _fetch_rendered_html_playwright(home_final_url)
            if rendered_home:
                impressum_url = find_impressum_link(rendered_home, home_final_url)

        if not impressum_url:
            logger.info(
                "[%s] No Impressum/Imprint link on %s -> status=%s (%d)",
                company_name,
                home_final_url,
                CompanyStatus.NO_IMPRESSUM_LINK_FOUND.name,
                CompanyStatus.NO_IMPRESSUM_LINK_FOUND,
            )
            update_company_status(company_id, CompanyStatus.NO_IMPRESSUM_LINK_FOUND)
            return CompanyStatus.NO_IMPRESSUM_LINK_FOUND

        if delay_sec > 0:
            time.sleep(delay_sec)

        imp_resp = safe_http_get(impressum_url, session=session, timeout=timeout)
        resolved_imp_url = imp_resp.url or impressum_url
        visible_text = extract_visible_text(imp_resp.text)

        if not visible_text and use_playwright_fallback:
            rendered_imp = _fetch_rendered_html_playwright(resolved_imp_url)
            if rendered_imp:
                visible_text = extract_visible_text(rendered_imp)

        opt = optimize_impressum_text(visible_text)
        saved_pct = (
            round(100.0 * (opt.original_chars - opt.optimized_chars) / opt.original_chars, 1)
            if opt.original_chars > 0
            else 0.0
        )
        logger.info(
            "[%s] Token optimization (%s): %d -> %d chars (~%d -> ~%d tokens, -%.1f%%)",
            company_name,
            opt.strategy,
            opt.original_chars,
            opt.optimized_chars,
            opt.original_tokens,
            opt.optimized_tokens,
            saved_pct,
        )

        if not opt.text.strip():
            logger.info(
                "[%s] Empty visible text at %s -> status=%s (%d)",
                company_name,
                resolved_imp_url,
                CompanyStatus.PARSING_FAILED.name,
                CompanyStatus.PARSING_FAILED,
            )
            update_company_status(
                company_id,
                CompanyStatus.PARSING_FAILED,
                impressum_url=resolved_imp_url,
                fields={
                    "legal_name": None,
                    "postal_address": None,
                    "handelsregister": None,
                    "vat_number": None,
                    "phone": None,
                    "email": None,
                    "responsible_person": None,
                    "raw_json": {},
                },
            )
            return CompanyStatus.PARSING_FAILED

        parsed_json = extract_impressum_with_deepseek(opt.text, session=session)
        status, fields = evaluate_extraction(parsed_json, company_name)

        update_company_status(
            company_id,
            status,
            impressum_url=resolved_imp_url,
            fields=fields,
        )
        logger.info(
            "[%s] Completed (%s) -> status=%s (%d)",
            company_name,
            resolved_imp_url,
            status.name,
            int(status),
        )
        return status

    except (requests.RequestException, DeepSeekTransportError, ValueError) as exc:
        logger.error(
            "[%s] Transport/API failure: %s -> status=%s (%d)",
            company_name,
            exc,
            CompanyStatus.ERROR.name,
            CompanyStatus.ERROR,
        )
        update_company_status(company_id, CompanyStatus.ERROR, impressum_url=impressum_url)
        return CompanyStatus.ERROR


def main() -> int:
    load_dotenv_file()

    parser = argparse.ArgumentParser(
        description="Enrich PostgreSQL companies with Impressum/Imprint data via DeepSeek"
    )
    parser.add_argument("--company", default=None, help="Process only this exact company_name")
    parser.add_argument("--limit", type=int, default=None, help="Process at most N rows")
    parser.add_argument(
        "--status",
        type=int,
        default=None,
        help="Process only rows with this integer status code (default: status IS NULL OR status <> 0)",
    )
    parser.add_argument("--delay", type=float, default=0.5, help="Polite delay in seconds between requests")
    parser.add_argument("--timeout", type=int, default=15, help="HTTP request timeout in seconds")
    parser.add_argument(
        "--no-playwright",
        action="store_true",
        help="Disable Playwright fallback for JavaScript-rendered pages",
    )
    args = parser.parse_args()

    ensure_companies_table()
    rows = fetch_target_companies(
        company_name=args.company,
        limit=args.limit,
        status_filter=args.status,
    )

    if not rows:
        logger.info("No matching companies to process.")
        return 0

    logger.info("Found %d company row(s) to process.", len(rows))
    counts: dict[str, int] = {}

    with requests.Session() as session:
        for idx, row in enumerate(rows):
            status = enrich_one_company(
                row=row,
                session=session,
                timeout=args.timeout,
                delay_sec=args.delay,
                use_playwright_fallback=not args.no_playwright,
            )
            counts[status.name] = counts.get(status.name, 0) + 1
            if args.delay > 0 and idx < len(rows) - 1:
                time.sleep(args.delay)

    logger.info("Enrichment batch finished. Summary: %s", counts)
    return 0


if __name__ == "__main__":
    sys.exit(main())
