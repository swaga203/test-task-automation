import csv
import io
import json
import os
import sys
import threading
import psycopg2
from psycopg2.extras import RealDictCursor
from flask import Flask, request, jsonify, g, send_from_directory, render_template_string

from apply_zoom import apply_zoom, default_output_path

app = Flask(__name__)

UPLOAD_FOLDER = os.environ.get("UPLOAD_FOLDER", "/app/uploads")
os.makedirs(UPLOAD_FOLDER, exist_ok=True)
app.config["UPLOAD_FOLDER"] = UPLOAD_FOLDER

DB_HOST = os.environ.get("DB_HOST", "db")
DB_PORT = os.environ.get("DB_PORT", "5432")
DB_NAME = os.environ.get("DB_NAME", "videos")
DB_USER = os.environ.get("DB_USER", "video_user")
DB_PASSWORD = os.environ.get("DB_PASSWORD", "video_pass")
FFMPEG_BIN = os.environ.get("FFMPEG_BIN", "ffmpeg")
AUTO_PROCESS_ZOOM = os.environ.get("AUTO_PROCESS_ZOOM", "true").lower() in ("1", "true", "yes")


def _connect_db():
    return psycopg2.connect(
        host=DB_HOST,
        port=DB_PORT,
        dbname=DB_NAME,
        user=DB_USER,
        password=DB_PASSWORD,
        cursor_factory=RealDictCursor,
    )


def get_db():
    db = getattr(g, "_database", None)
    if db is None:
        db = g._database = _connect_db()
    return db


@app.teardown_appcontext
def close_connection(exception):
    """Закрывает соединение с БД по окончании запроса."""
    db = getattr(g, "_database", None)
    if db is not None:
        db.close()


def init_db():
    try:
        conn = psycopg2.connect(
            host=DB_HOST,
            port=DB_PORT,
            dbname=DB_NAME,
            user=DB_USER,
            password=DB_PASSWORD,
            connect_timeout=5,
        )
        conn.autocommit = True
        with conn.cursor() as cursor:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS videos (
                    id SERIAL PRIMARY KEY,
                    company_name TEXT NOT NULL UNIQUE,
                    file_path TEXT NOT NULL,
                    video_url TEXT NOT NULL,
                    processed_file_path TEXT,
                    processed_video_url TEXT,
                    zoom_events JSONB,
                    zoom_status TEXT NOT NULL DEFAULT 'pending',
                    zoom_error TEXT,
                    created_at TIMESTAMP NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMP NOT NULL DEFAULT NOW()
                );
            """)
            cursor.execute("ALTER TABLE videos ADD COLUMN IF NOT EXISTS processed_file_path TEXT;")
            cursor.execute("ALTER TABLE videos ADD COLUMN IF NOT EXISTS processed_video_url TEXT;")
            cursor.execute("ALTER TABLE videos ADD COLUMN IF NOT EXISTS zoom_events JSONB;")
            cursor.execute("ALTER TABLE videos ADD COLUMN IF NOT EXISTS zoom_status TEXT NOT NULL DEFAULT 'pending';")
            cursor.execute("ALTER TABLE videos ADD COLUMN IF NOT EXISTS zoom_error TEXT;")
            cursor.execute(
                "UPDATE videos SET zoom_status = 'pending', updated_at = NOW() WHERE zoom_status = 'processing';"
            )
            cursor.execute("""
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
            """)
        conn.close()
        print("[init_db] Tables 'videos' and 'companies' verified/created.")
    except Exception as e:
        print(f"[init_db] Warning: {e}", file=sys.stderr)


init_db()


def _run_background_job(video_id: int, base_url: str) -> None:
    try:
        process_video_job(video_id, base_url)
    except Exception as exc:
        print(f"[process_video_job] Job {video_id} failed: {exc}", file=sys.stderr)


def process_video_job(video_id: int, base_url: str) -> dict:
    """Run apply_zoom post-processing for a video record and update PostgreSQL."""
    conn = _connect_db()
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT * FROM videos WHERE id = %s", (video_id,))
            row = cursor.fetchone()
            if not row:
                raise LookupError(f"Video job {video_id} not found")

            cursor.execute(
                "UPDATE videos SET zoom_status = 'processing', zoom_error = NULL, updated_at = NOW() WHERE id = %s",
                (video_id,),
            )
            conn.commit()

        input_path = row["file_path"]
        sidecar_path = f"{input_path}.zoom.json"
        out_path = str(default_output_path(input_path))

        apply_zoom(
            video_path=input_path,
            output_path=out_path,
            sidecar_path=sidecar_path,
            ffmpeg_bin=FFMPEG_BIN,
            dry_run=False,
        )

        processed_filename = os.path.basename(out_path)
        processed_url = f"{base_url.rstrip('/')}/media/{processed_filename}"
        status = "done" if os.path.exists(sidecar_path) else "skipped"

        with conn.cursor() as cursor:
            cursor.execute(
                """
                UPDATE videos
                SET processed_file_path = %s,
                    processed_video_url = %s,
                    zoom_status = %s,
                    zoom_error = NULL,
                    updated_at = NOW()
                WHERE id = %s
                RETURNING id, company_name, video_url, processed_video_url, zoom_status, zoom_error, updated_at
                """,
                (os.path.abspath(out_path), processed_url, status, video_id),
            )
            updated = dict(cursor.fetchone())
            conn.commit()
        return updated

    except Exception as exc:
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE videos
                    SET zoom_status = 'failed',
                        zoom_error = %s,
                        updated_at = NOW()
                    WHERE id = %s
                    """,
                    (str(exc), video_id),
                )
                conn.commit()
        except Exception:
            pass
        raise
    finally:
        conn.close()


@app.route("/")
def index():
    return jsonify({
        "status": "online",
        "service": "Flask Video Web Service",
        "web_server": "Apache + mod_wsgi",
        "database": "PostgreSQL 16",
        "endpoints": {
            "upload": "POST /upload",
            "process_job": "POST /jobs/<id>/process",
            "get_job": "GET /jobs/<id>",
            "get_video_url": "GET /get_video_url?company_name=...",
            "list_videos": "GET /videos",
            "upload_companies_form": "GET /upload_companies",
            "upload_companies": "POST /upload_companies",
            "list_companies": "GET /companies",
            "get_company": "GET /companies/<company_name>",
        },
    }), 200


UPLOAD_COMPANIES_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Upload Companies CSV</title>
</head>
<body>
  <h1>Upload Companies CSV</h1>
  <p>CSV format: UTF-8, semicolon-delimited (<code>;</code>), double-quoted (<code>"</code>).</p>
  <form action="/upload_companies" method="post" enctype="multipart/form-data">
    <input type="file" name="file" accept=".csv,text/csv" required>
    <button type="submit">Upload CSV</button>
  </form>
  <p><a href="/companies">View imported companies (JSON)</a></p>
</body>
</html>
"""


def _norm_csv_cell(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned if cleaned else None


@app.route("/upload_companies", methods=["GET", "POST"])
def upload_companies():
    if request.method == "GET":
        return render_template_string(UPLOAD_COMPANIES_HTML), 200

    file = request.files.get("file")
    if not file or not file.filename:
        return jsonify({"error": "Missing CSV file field 'file'"}), 400

    raw_bytes = file.read()
    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        return jsonify({"error": "CSV file must be UTF-8 encoded"}), 400

    reader = csv.DictReader(io.StringIO(text), delimiter=";", quotechar='"')
    if not reader.fieldnames:
        return jsonify({"error": "CSV file is empty or missing header row"}), 400

    reader.fieldnames = [h.strip() if h else "" for h in reader.fieldnames]
    if "Company Name" not in reader.fieldnames or "Web" not in reader.fieldnames:
        return jsonify({"error": "CSV must contain 'Company Name' and 'Web' columns"}), 400

    imported = 0
    updated = 0
    total_rows = 0

    db = get_db()
    with db.cursor() as cursor:
        for row in reader:
            company_name = _norm_csv_cell(row.get("Company Name"))
            if not company_name:
                continue

            total_rows += 1
            cursor.execute(
                """
                INSERT INTO companies (
                    company_name, language, country, postcode, city, street, house_no, web, updated_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW())
                ON CONFLICT (company_name) DO UPDATE SET
                    language = EXCLUDED.language,
                    country = EXCLUDED.country,
                    postcode = EXCLUDED.postcode,
                    city = EXCLUDED.city,
                    street = EXCLUDED.street,
                    house_no = EXCLUDED.house_no,
                    web = EXCLUDED.web,
                    updated_at = NOW()
                RETURNING (xmax = 0) AS inserted;
                """,
                (
                    company_name,
                    _norm_csv_cell(row.get("Language")),
                    _norm_csv_cell(row.get("Country")),
                    _norm_csv_cell(row.get("Postcode")),
                    _norm_csv_cell(row.get("City")),
                    _norm_csv_cell(row.get("Street")),
                    _norm_csv_cell(row.get("HouseNo")),
                    _norm_csv_cell(row.get("Web")),
                ),
            )
            res = cursor.fetchone()
            if res and res["inserted"]:
                imported += 1
            else:
                updated += 1
        db.commit()

    return jsonify({
        "imported": imported,
        "updated": updated,
        "total_rows": total_rows,
    }), 200


@app.route("/companies", methods=["GET"])
def list_companies():
    status_param = request.args.get("status")
    db = get_db()
    with db.cursor() as cursor:
        if status_param is not None and status_param != "":
            try:
                status_code = int(status_param)
            except ValueError:
                return jsonify({"error": "Query parameter 'status' must be an integer"}), 400
            cursor.execute(
                "SELECT * FROM companies WHERE status = %s ORDER BY id ASC",
                (status_code,),
            )
        else:
            cursor.execute("SELECT * FROM companies ORDER BY id ASC")
        rows = cursor.fetchall()
    return jsonify([dict(row) for row in rows]), 200


@app.route("/companies/<path:company_name>", methods=["GET"])
def get_company(company_name: str):
    db = get_db()
    with db.cursor() as cursor:
        cursor.execute(
            "SELECT * FROM companies WHERE company_name = %s LIMIT 1",
            (company_name.strip(),),
        )
        row = cursor.fetchone()
    if not row:
        return jsonify({"error": "Company not found"}), 404
    return jsonify(dict(row)), 200


@app.route("/upload", methods=["POST"])
def upload_video():
    file = request.files.get("file") or request.files.get("video")
    sidecar_file = request.files.get("sidecar") or request.files.get("zoom_json")
    company_name = request.form.get("company_name")

    if not file or not company_name or file.filename == "":
        return jsonify({"error": "Missing company_name or file"}), 400

    company_name = company_name.strip()
    safe_name = "".join(c if c.isalnum() else "_" for c in company_name)

    _, ext = os.path.splitext(file.filename)
    if not ext:
        ext = ".webm"
    filename = f"{safe_name}{ext}"

    file_path = os.path.join(UPLOAD_FOLDER, filename)
    file.save(file_path)
    absolute_file_path = os.path.abspath(file_path)

    sidecar_path = f"{absolute_file_path}.zoom.json"
    zoom_payload_json = None

    if sidecar_file and sidecar_file.filename:
        raw_bytes = sidecar_file.read()
        with open(sidecar_path, "wb") as sf:
            sf.write(raw_bytes)
        try:
            zoom_payload_json = json.loads(raw_bytes.decode("utf-8"))
        except Exception:
            zoom_payload_json = None
    elif request.form.get("zoom_events"):
        try:
            zoom_payload_json = json.loads(request.form["zoom_events"])
            with open(sidecar_path, "w", encoding="utf-8") as sf:
                json.dump(zoom_payload_json, sf, indent=2)
        except Exception:
            zoom_payload_json = None
    elif os.path.exists(sidecar_path):
        os.remove(sidecar_path)

    base_url = request.host_url.rstrip("/")
    video_url = f"{base_url}/media/{filename}"

    db = get_db()
    with db.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO videos (
                company_name, file_path, video_url,
                processed_file_path, processed_video_url,
                zoom_events, zoom_status, zoom_error, updated_at
            )
            VALUES (%s, %s, %s, NULL, NULL, %s::jsonb, 'pending', NULL, NOW())
            ON CONFLICT (company_name) DO UPDATE SET
                file_path = EXCLUDED.file_path,
                video_url = EXCLUDED.video_url,
                processed_file_path = NULL,
                processed_video_url = NULL,
                zoom_events = EXCLUDED.zoom_events,
                zoom_status = 'pending',
                zoom_error = NULL,
                updated_at = NOW()
            RETURNING id;
            """,
            (
                company_name,
                absolute_file_path,
                video_url,
                json.dumps(zoom_payload_json) if zoom_payload_json is not None else None,
            ),
        )
        video_id = cursor.fetchone()["id"]
        db.commit()

    should_auto_process = bool(AUTO_PROCESS_ZOOM and os.path.exists(sidecar_path))
    if should_auto_process:
        thread = threading.Thread(
            target=_run_background_job,
            args=(video_id, base_url),
            daemon=False,
        )
        thread.start()

    return jsonify({
        "status": "success",
        "id": video_id,
        "company_name": company_name,
        "video_url": video_url,
        "zoom_status": "pending",
        "auto_process": should_auto_process,
    }), 200


@app.route("/jobs/<int:video_id>/process", methods=["POST"])
def process_job(video_id: int):
    base_url = request.host_url.rstrip("/")
    try:
        result = process_video_job(video_id, base_url)
        return jsonify({"status": "success", **result}), 200
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except Exception as exc:
        return jsonify({"error": str(exc), "zoom_status": "failed"}), 500


@app.route("/jobs/<int:video_id>", methods=["GET"])
def get_job(video_id: int):
    db = get_db()
    with db.cursor() as cursor:
        cursor.execute(
            """
            SELECT id, company_name, video_url, processed_video_url,
                   zoom_status, zoom_error, zoom_events, created_at, updated_at
            FROM videos WHERE id = %s
            """,
            (video_id,),
        )
        row = cursor.fetchone()
    if not row:
        return jsonify({"error": "Job not found"}), 404
    return jsonify(dict(row)), 200


@app.route("/get_video_url", methods=["GET"])
def get_video_url():
    company_name = request.args.get("company_name")
    if not company_name:
        return jsonify({"error": "Missing company_name parameter"}), 400

    db = get_db()
    with db.cursor() as cursor:
        cursor.execute(
            "SELECT video_url, processed_video_url, zoom_status FROM videos WHERE company_name = %s LIMIT 1",
            (company_name.strip(),),
        )
        row = cursor.fetchone()

    if not row:
        return jsonify({"error": "Company not found"}), 404

    return jsonify({
        "company_name": company_name,
        "video_url": row["video_url"],
        "processed_video_url": row["processed_video_url"],
        "zoom_status": row["zoom_status"],
    }), 200


@app.route("/media/<path:filename>", methods=["GET"])
def serve_media(filename):
    return send_from_directory(UPLOAD_FOLDER, filename)


@app.route("/videos", methods=["GET"])
def list_videos():
    db = get_db()
    with db.cursor() as cursor:
        cursor.execute(
            """
            SELECT id, company_name, video_url, processed_video_url,
                   file_path, processed_file_path, zoom_status, zoom_error,
                   created_at, updated_at
            FROM videos ORDER BY id DESC
            """
        )
        rows = cursor.fetchall()
    return jsonify([dict(row) for row in rows]), 200


if __name__ == "__main__":
    host = os.environ.get("FLASK_HOST", "0.0.0.0")
    port = int(os.environ.get("FLASK_PORT", 8000))
    app.run(host=host, port=port, debug=False)
