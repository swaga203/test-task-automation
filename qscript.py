import json
import os
import time
from typing import Any

PATH_TO_VIDEO_FOLDER = "./video"
DEFAULT_VIEWPORT = {"width": 1280, "height": 720}
DEFAULT_FPS = 25
DEFAULT_ZOOM_FACTOR = 2.0
DEFAULT_RAMP_SEC = 0.5


def build_sidecar_payload(
    events: list[dict[str, Any]],
    viewport: dict[str, int] | None = None,
    fps: int = DEFAULT_FPS,
    zoom_factor: float = DEFAULT_ZOOM_FACTOR,
    ramp_sec: float = DEFAULT_RAMP_SEC,
) -> dict[str, Any]:
    return {
        "viewport": viewport or dict(DEFAULT_VIEWPORT),
        "fps": fps,
        "zoom_factor": zoom_factor,
        "ramp_sec": ramp_sec,
        "events": events,
    }


def write_zoom_sidecar(
    video_path: str,
    events: list[dict[str, Any]],
    viewport: dict[str, int] | None = None,
    fps: int = DEFAULT_FPS,
    zoom_factor: float = DEFAULT_ZOOM_FACTOR,
    ramp_sec: float = DEFAULT_RAMP_SEC,
) -> str | None:
    """Write <video>.zoom.json only when at least one zoom event exists."""
    if not events:
        return None

    sidecar_path = f"{video_path}.zoom.json"
    payload = build_sidecar_payload(
        events=events,
        viewport=viewport,
        fps=fps,
        zoom_factor=zoom_factor,
        ramp_sec=ramp_sec,
    )
    with open(sidecar_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    return sidecar_path


def CaptureVideo_Magento(
    url: str,
    company_name: str,
    language: str,
    country: str,
    postcode: str,
    city: str,
    street: str,
    house_no: str,
    enable_zoom: bool = True,
) -> str | None:

    if not url or "html.duckduckgo.com" in url:
        url = "https://duckduckgo.com/"

    cursor_init_script = (
        "const isTopFrame = (window === window.top);"
        "const highlight = document.createElement('div');"
        "highlight.id = 'custom-cursor-highlight';"
        "highlight.style.position = 'fixed';"
        "highlight.style.width = '32px';"
        "highlight.style.height = '32px';"
        "highlight.style.backgroundColor = 'rgba(255, 235, 59, 0.35)';"
        "highlight.style.border = '1px solid rgba(255, 193, 7, 0.5)';"
        "highlight.style.borderRadius = '50%';"
        "highlight.style.pointerEvents = 'none';"
        "highlight.style.zIndex = '2147483646';"
        "highlight.style.transform = 'translate(-50%, -50%)';"
        "highlight.style.transition = 'width 0.15s ease, height 0.15s ease';"
        "highlight.style.overflow = 'hidden';"
        ""
        "const ripple = document.createElement('div');"
        "ripple.style.position = 'absolute';"
        "ripple.style.top = '50%';"
        "ripple.style.left = '50%';"
        "ripple.style.width = '100%';"
        "ripple.style.height = '100%';"
        "ripple.style.border = '2px solid rgba(255, 152, 0, 0.85)';"
        "ripple.style.borderRadius = '50%';"
        "ripple.style.transform = 'translate(-50%, -50%) scale(0.3)';"
        "ripple.style.opacity = '0';"
        "ripple.style.pointerEvents = 'none';"
        "highlight.appendChild(ripple);"
        ""
        "const cursor = document.createElement('div');"
        "cursor.id = 'custom-svg-cursor';"
        "cursor.style.position = 'fixed';"
        "cursor.style.width = '32px';"
        "cursor.style.height = '32px';"
        "cursor.style.pointerEvents = 'none';"
        "cursor.style.zIndex = '2147483647';"
        "cursor.style.transform = 'translate(0, 0)';"
        "cursor.innerHTML = '<svg width=\"24\" height=\"24\" viewBox=\"0 0 24 24\" style=\"filter: drop-shadow(0 2px 4px rgba(0,0,0,0.35));\"><polygon points=\"2,2 2,20 7,15 13,21 15,19 9,13 17,13\" fill=\"white\" stroke=\"black\" stroke-width=\"1.5\" stroke-linejoin=\"round\"/></svg>';"
        ""
        "const callout = document.createElement('div');"
        "callout.id = 'custom-callout';"
        "callout.style.position = 'fixed';"
        "callout.style.top = '20px';"
        "callout.style.left = '50%';"
        "callout.style.transform = 'translateX(-50%)';"
        "callout.style.backgroundColor = '#ffeb3b';"
        "callout.style.color = '#000';"
        "callout.style.fontSize = '16pt';"
        "callout.style.padding = '6px 14px';"
        "callout.style.borderRadius = '4px';"
        "callout.style.pointerEvents = 'none';"
        "callout.style.zIndex = '2147483645';"
        "callout.style.fontFamily = 'Arial, sans-serif';"
        "callout.style.boxShadow = '0 2px 6px rgba(0,0,0,0.2)';"
        "callout.style.display = 'none';"
        ""
        "const zoomRing = document.createElement('div');"
        "zoomRing.id = 'custom-zoom-ring';"
        "zoomRing.style.position = 'fixed';"
        "zoomRing.style.width = '48px';"
        "zoomRing.style.height = '48px';"
        "zoomRing.style.borderRadius = '50%';"
        "zoomRing.style.border = '3px solid #00e676';"
        "zoomRing.style.pointerEvents = 'none';"
        "zoomRing.style.zIndex = '2147483647';"
        "zoomRing.style.transform = 'translate(-50%, -50%) scale(0.5)';"
        "zoomRing.style.opacity = '0';"
        ""
        "function appendCursor() {"
        "    if (isTopFrame && document.body && !document.getElementById('custom-svg-cursor')) {"
        "        document.body.appendChild(highlight);"
        "        document.body.appendChild(cursor);"
        "        document.body.appendChild(callout);"
        "        document.body.appendChild(zoomRing);"
        "    }"
        "}"
        ""
        "if (document.readyState === 'loading') {"
        "    document.addEventListener('DOMContentLoaded', appendCursor);"
        "} else {"
        "    appendCursor();"
        "}"
        ""
        "let lastMouseX = 640;"
        "let lastMouseY = 360;"
        "let isZoomed = false;"
        ""
        "if (typeof window.__getZoomState === 'function') {"
        "    window.__getZoomState().then((s) => {"
        "        if (s) {"
        "            isZoomed = Boolean(s.active);"
        "            if (typeof s.x === 'number') lastMouseX = s.x;"
        "            if (typeof s.y === 'number') lastMouseY = s.y;"
        "        }"
        "    }).catch(() => {});"
        "}"
        ""
        "function updateMousePosition(e) {"
        "    if (!isTopFrame) return;"
        "    lastMouseX = e.clientX;"
        "    lastMouseY = e.clientY;"
        "    cursor.style.left = e.clientX + 'px';"
        "    cursor.style.top = e.clientY + 'px';"
        "    highlight.style.left = e.clientX + 'px';"
        "    highlight.style.top = e.clientY + 'px';"
        "}"
        ""
        "document.addEventListener('mousemove', updateMousePosition, true);"
        "document.addEventListener('pointermove', updateMousePosition, true);"
        ""
        "document.addEventListener('mousedown', (e) => {"
        "    updateMousePosition(e);"
        "    if (!isTopFrame) return;"
        "    highlight.style.width = '38px';"
        "    highlight.style.height = '38px';"
        "    ripple.style.transition = 'none';"
        "    ripple.style.transform = 'translate(-50%, -50%) scale(0.3)';"
        "    ripple.style.opacity = '1';"
        "    void ripple.offsetWidth;"
        "    ripple.style.transition = 'transform 2.0s cubic-bezier(0, .2, .8, 1), opacity 2.0s ease-out';"
        "    ripple.style.transform = 'translate(-50%, -50%) scale(1.2)';"
        "    ripple.style.opacity = '0';"
        "}, true);"
        ""
        "document.addEventListener('mouseup', () => {"
        "    if (!isTopFrame) return;"
        "    highlight.style.width = '44px';"
        "    highlight.style.height = '44px';"
        "}, true);"
        ""
        "window.ShowCallout = function(text) {"
        "    appendCursor();"
        "    callout.innerText = text;"
        "    callout.style.display = 'block';"
        "};"
        ""
        "function showZoomRing(x, y, zoomedIn) {"
        "    if (!isTopFrame) return;"
        "    appendCursor();"
        "    zoomRing.style.left = x + 'px';"
        "    zoomRing.style.top = y + 'px';"
        "    zoomRing.style.borderColor = zoomedIn ? '#00e676' : '#ff5252';"
        "    zoomRing.style.transition = 'none';"
        "    zoomRing.style.transform = 'translate(-50%, -50%) scale(0.5)';"
        "    zoomRing.style.opacity = '1';"
        "    void zoomRing.offsetWidth;"
        "    zoomRing.style.transition = 'transform 0.45s ease-out, opacity 0.45s ease-out';"
        "    zoomRing.style.transform = 'translate(-50%, -50%) scale(1.6)';"
        "    zoomRing.style.opacity = '0';"
        "}"
        ""
        "window.__zoomAt = function(x, y) {"
        "    const px = (typeof x === 'number') ? x : lastMouseX;"
        "    const py = (typeof y === 'number') ? y : lastMouseY;"
        "    isZoomed = !isZoomed;"
        "    const eventType = isZoomed ? 'in' : 'out';"
        "    showZoomRing(px, py, isZoomed);"
        "    if (typeof window.__recordZoomEvent === 'function') {"
        "        Promise.resolve(window.__recordZoomEvent(px, py, eventType)).then((state) => {"
        "            if (state && typeof state.active === 'boolean') {"
        "                isZoomed = state.active;"
        "            }"
        "        }).catch(() => {});"
        "    }"
        "    return eventType;"
        "};"
        ""
        "window.addEventListener('keydown', (e) => {"
        "    if (e.key === 'F5' || e.code === 'F5') {"
        "        e.preventDefault();"
        "        e.stopPropagation();"
        "        if (typeof e.stopImmediatePropagation === 'function') {"
        "            e.stopImmediatePropagation();"
        "        }"
        "        e.returnValue = false;"
        "        if (e.repeat) {"
        "            return;"
        "        }"
        "        if (isTopFrame) {"
        "            window.__zoomAt(lastMouseX, lastMouseY);"
        "        } else if (typeof window.__recordZoomEvent === 'function') {"
        "            window.__recordZoomEvent(null, null, 'toggle');"
        "        }"
        "    }"
        "}, true);"
    )

    zoom_events: list[dict[str, Any]] = []
    zoom_state: dict[str, Any] = {
        "active": False,
        "x": DEFAULT_VIEWPORT["width"] // 2,
        "y": DEFAULT_VIEWPORT["height"] // 2,
    }

    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=False)

            context = browser.new_context(
                record_video_dir=PATH_TO_VIDEO_FOLDER,
                record_video_size=dict(DEFAULT_VIEWPORT),
                viewport=dict(DEFAULT_VIEWPORT),
            )
            video_start = time.monotonic()

            def handle_zoom_event(x: float | None, y: float | None, event_type: str | None = None) -> dict[str, Any]:
                t = round(max(0.0, time.monotonic() - video_start), 3)
                px = int(round(x)) if isinstance(x, (int, float)) else zoom_state["x"]
                py = int(round(y)) if isinstance(y, (int, float)) else zoom_state["y"]
                actual_type = "out" if zoom_state["active"] else "in"
                zoom_state["active"] = not zoom_state["active"]
                zoom_state["x"] = px
                zoom_state["y"] = py
                zoom_events.append(
                    {
                        "t": t,
                        "x": px,
                        "y": py,
                        "type": actual_type,
                    }
                )
                print(f"[zoom] {actual_type} at ({px}, {py}) t={t:.3f}s")
                return dict(zoom_state)

            context.expose_function("__getZoomState", lambda: dict(zoom_state))
            context.expose_function("__recordZoomEvent", handle_zoom_event)
            context.add_init_script(cursor_init_script)

            page = context.new_page()
            video_start = time.monotonic()
            page.bring_to_front()
            page.mouse.move(0, 0)

            page.goto(url)
            page.wait_for_load_state("load")
            time.sleep(1)

            page.evaluate("window.ShowCallout('Test text')")
            time.sleep(1)

            search_box = page.locator('textarea[name="q"], input[name="q"]').first
            search_box.wait_for(state="visible", timeout=15000)

            box = search_box.bounding_box()
            if box:
                sb_x = box["x"] + box["width"] / 2
                sb_y = box["y"] + box["height"] / 2
                page.mouse.move(sb_x, sb_y, steps=45)
                page.mouse.click(sb_x, sb_y)
            else:
                sb_x, sb_y = 640.0, 360.0
                search_box.click()

            time.sleep(0.5)

            if enable_zoom:
                page.evaluate(f"window.__zoomAt({sb_x}, {sb_y})")
                time.sleep(0.6)

            query = f"Magento developer in {city}"
            for char in query:
                page.keyboard.type(char, delay=100)

            time.sleep(0.5)

            if enable_zoom:
                page.evaluate(f"window.__zoomAt({sb_x}, {sb_y})")
                time.sleep(0.6)

            current_x = sb_x
            current_y = sb_y

            page.keyboard.press("Enter")

            result_item = page.locator('a[data-testid="result-title-a"]').first
            result_item.wait_for(state="visible", timeout=20000)
            time.sleep(1)

            res_box = result_item.bounding_box()
            if res_box:
                target_x = res_box["x"] + 15
                target_y = res_box["y"] + 10

                page.mouse.move(current_x, current_y)
                page.mouse.move(target_x, target_y, steps=45)
                time.sleep(0.5)

                if enable_zoom:
                    page.evaluate(f"window.__zoomAt({target_x}, {target_y})")
                    time.sleep(0.6)

                current_x = target_x
                current_y = target_y
                page.mouse.click(target_x, target_y)
            else:
                result_item.click()

            time.sleep(2)

            if enable_zoom and zoom_state["active"]:
                try:
                    page.evaluate(f"window.__zoomAt({current_x}, {current_y})")
                except Exception:
                    handle_zoom_event(current_x, current_y, "out")
                time.sleep(0.6)

            video = page.video
            video_path = video.path()

            context.close()
            browser.close()

            os.makedirs(PATH_TO_VIDEO_FOLDER, exist_ok=True)
            safe_company_name = "".join(c if c.isalnum() else "_" for c in company_name)
            final_video_path = os.path.abspath(
                os.path.join(PATH_TO_VIDEO_FOLDER, f"{safe_company_name}.webm")
            )

            if os.path.exists(video_path):
                if os.path.exists(final_video_path):
                    os.remove(final_video_path)
                os.rename(video_path, final_video_path)
                write_zoom_sidecar(final_video_path, zoom_events)
                return final_video_path

            return None

    except Exception as e:
        print(f"Error during video capture: {e}")
        return None
