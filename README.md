# DuckDuckGo Playwright Automation & Camtasia-Style Zoom Service

Решение задач стажировки (Task 1 + Task 2): запись сценариев браузера в Playwright, захват событий зума (клавиша `F5` и `window.__zoomAt(x, y)`), постобработка видео через `ffmpeg` (`zoompan`) и контейнеризованный веб-сервис на Flask + Apache + PostgreSQL.

## Структура проекта
- `qscript.py` — автоматизация поиска DuckDuckGo, визуальные эффекты курсора и захват событий зума (`F5`, `window.__zoomAt(x, y)`, цветное кольцо-индикатор, sidecar `<video>.zoom.json`).
- `apply_zoom.py` — CLI-утилита постобработки видео с помощью `ffmpeg` (`zoompan`, плавный smoothstep ease-in/hold/ease-out, `clip`-центрирование, поддержка нескольких пар `in`/`out` и открытого `in`, флаги `--dry-run` и `--ffmpeg`).
- `capture_video.py` — CSV-раннер записи и загрузки видео (включая `.zoom.json`) на сервер.
- `video_client.py` — HTTP-клиент для загрузки видео/sidecar и запуска/проверки обработки.
- `web_service.py` — Flask-сервис с хранением метаданных и статусов обработки в PostgreSQL (`POST /upload`, `POST /jobs/<id>/process`, `GET /jobs/<id>`, `GET /get_video_url`, `GET /videos`).
- `tests/test_zoom.py` — unit- и интеграционные тесты (`pytest`).
- `Dockerfile`, `docker-compose.yml`, `apache-config.conf`, `app.wsgi` — Docker-стек с установленным `ffmpeg` и PostgreSQL 16.

## Быстрый старт (локально)
Запись видео с событиями зума:
```bash
python capture_video.py --csv input.csv
```

Постобработка видео через `apply_zoom.py`:
```bash
python apply_zoom.py --video video/TestCompany.webm --dry-run
python apply_zoom.py --video video/TestCompany.webm
```

Запуск тестов:
```bash
pytest -v
```

## Запуск Docker-сервиса
```bash
docker compose up --build
```
После загрузки видео на `POST /upload` (с файлом `sidecar`) сервис автоматически запускает `apply_zoom.py` в фоне или по запросу `POST /jobs/<id>/process` и сохраняет `processed_video_url` и `zoom_status` в PostgreSQL.
