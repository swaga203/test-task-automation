import argparse
import json
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_FPS = 25
DEFAULT_WIDTH = 1280
DEFAULT_HEIGHT = 720
DEFAULT_ZOOM_FACTOR = 2.0
DEFAULT_RAMP_SEC = 0.5


@dataclass(frozen=True)
class ZoomSegment:
    t_in: float
    t_out: float | None
    x: float
    y: float


def clamp(value: float, min_val: float, max_val: float) -> float:
    return max(min_val, min(value, max_val))


def ease_in_out(progress: float) -> float:
    """Smoothstep easing in [0, 1] so ramps feel natural instead of robotic."""
    p = clamp(progress, 0.0, 1.0)
    return p * p * (3.0 - 2.0 * p)


def ramp_frames(ramp_sec: float, fps: int) -> int:
    if ramp_sec <= 0 or fps <= 0:
        return 0
    return max(1, round(ramp_sec * fps))


def compute_crop_rect(
    px: float,
    py: float,
    zoom: float,
    width: int,
    height: int,
) -> tuple[float, float, float, float]:
    """Return clamped (x, y, crop_w, crop_h) centering zoom on (px, py)."""
    z = max(1.0, float(zoom))
    crop_w = width / z
    crop_h = height / z
    x = clamp(px - crop_w / 2.0, 0.0, width - crop_w)
    y = clamp(py - crop_h / 2.0, 0.0, height - crop_h)
    return x, y, crop_w, crop_h


def normalize_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    Normalize zoom events.
    Supports legacy sidecars without 'type' by alternating 'in' and 'out'.
    """
    normalized: list[dict[str, Any]] = []
    for idx, raw in enumerate(events):
        event_type = raw.get("type")
        if not event_type:
            event_type = "in" if idx % 2 == 0 else "out"
        else:
            event_type = str(event_type).lower()

        normalized.append(
            {
                "t": float(raw["t"]),
                "x": float(raw["x"]),
                "y": float(raw["y"]),
                "type": event_type,
            }
        )

    normalized.sort(key=lambda e: e["t"])
    return normalized


def pair_zoom_events(events: list[dict[str, Any]]) -> list[ZoomSegment]:
    """
    Pair each 'in' event with the next 'out' event into non-overlapping segments.
    An open-ended 'in' without a following 'out' holds zoom until end of video (t_out=None).
    """
    normalized = normalize_events(events)
    segments: list[ZoomSegment] = []
    open_in: dict[str, Any] | None = None

    for ev in normalized:
        if ev["type"] == "in":
            if open_in is None:
                open_in = ev
        elif ev["type"] == "out":
            if open_in is not None:
                t_out = max(open_in["t"], ev["t"])
                segments.append(
                    ZoomSegment(
                        t_in=open_in["t"],
                        t_out=t_out,
                        x=open_in["x"],
                        y=open_in["y"],
                    )
                )
                open_in = None

    if open_in is not None:
        segments.append(
            ZoomSegment(
                t_in=open_in["t"],
                t_out=None,
                x=open_in["x"],
                y=open_in["y"],
            )
        )

    return segments


def parse_sidecar(sidecar_path: str | Path) -> dict[str, Any]:
    path = Path(sidecar_path)
    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)

    viewport = data.get("viewport") or {}
    width = int(viewport.get("width", DEFAULT_WIDTH))
    height = int(viewport.get("height", DEFAULT_HEIGHT))
    fps = int(data.get("fps", DEFAULT_FPS))
    zoom_factor = float(data.get("zoom_factor", DEFAULT_ZOOM_FACTOR))
    ramp_sec = float(data.get("ramp_sec", DEFAULT_RAMP_SEC))
    events = normalize_events(data.get("events") or [])

    return {
        "viewport": {"width": width, "height": height},
        "fps": fps,
        "zoom_factor": zoom_factor,
        "ramp_sec": ramp_sec,
        "events": events,
    }


def compute_zoom_at_time(
    t: float,
    segments: list[ZoomSegment],
    zoom_factor: float = DEFAULT_ZOOM_FACTOR,
    ramp_sec: float = DEFAULT_RAMP_SEC,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
) -> tuple[float, float, float]:
    """Pure-Python evaluator returning (zoom, focus_x, focus_y) at timestamp t."""
    default_fx = width / 2.0
    default_fy = height / 2.0

    for seg in segments:
        if t < seg.t_in:
            continue

        if seg.t_out is None:
            if ramp_sec > 0 and t < seg.t_in + ramp_sec:
                p = (t - seg.t_in) / ramp_sec
                z = 1.0 + (zoom_factor - 1.0) * ease_in_out(p)
            else:
                z = zoom_factor
            return z, seg.x, seg.y

        end_t = seg.t_out + ramp_sec
        if t <= end_t:
            if ramp_sec > 0 and t < seg.t_in + ramp_sec:
                eff_ramp = min(ramp_sec, max(1e-6, seg.t_out - seg.t_in))
                if t <= seg.t_in + eff_ramp:
                    p = (t - seg.t_in) / eff_ramp
                    z = 1.0 + (zoom_factor - 1.0) * ease_in_out(p)
                    return z, seg.x, seg.y
            if t <= seg.t_out:
                return zoom_factor, seg.x, seg.y
            if ramp_sec > 0:
                p = 1.0 - (t - seg.t_out) / ramp_sec
                z = 1.0 + (zoom_factor - 1.0) * ease_in_out(p)
                return z, seg.x, seg.y

    return 1.0, default_fx, default_fy


def _smoothstep_expr(t_expr: str) -> str:
    return f"(3*pow({t_expr},2)-2*pow({t_expr},3))"


def build_zoompan_expressions(
    segments: list[ZoomSegment],
    zoom_factor: float = DEFAULT_ZOOM_FACTOR,
    ramp_sec: float = DEFAULT_RAMP_SEC,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    fps: int = DEFAULT_FPS,
) -> tuple[str, str, str]:
    """Build FFmpeg zoompan expressions (z_expr, x_expr, y_expr)."""
    if not segments:
        return "1", "0", "0"

    z_expr = "1"
    px_expr = f"{width / 2.0:.2f}"
    py_expr = f"{height / 2.0:.2f}"

    for seg in reversed(segments):
        z_delta = f"{zoom_factor - 1.0:.6f}"
        t_in = f"{seg.t_in:.6f}"

        if seg.t_out is None:
            if ramp_sec > 0:
                t_ramp_end = f"{seg.t_in + ramp_sec:.6f}"
                p_in = f"((it-{t_in})/{ramp_sec:.6f})"
                ramp_in_z = f"(1+{z_delta}*{_smoothstep_expr(p_in)})"
                z_expr = (
                    f"if(between(it,{t_in},{t_ramp_end}),{ramp_in_z},"
                    f"if(gte(it,{t_ramp_end}),{zoom_factor:.6f},{z_expr}))"
                )
            else:
                z_expr = f"if(gte(it,{t_in}),{zoom_factor:.6f},{z_expr})"

            px_expr = f"if(gte(it,{t_in}),{seg.x:.2f},{px_expr})"
            py_expr = f"if(gte(it,{t_in}),{seg.y:.2f},{py_expr})"
        else:
            t_out = f"{seg.t_out:.6f}"
            if ramp_sec > 0:
                eff_ramp = min(ramp_sec, max(1e-6, seg.t_out - seg.t_in))
                t_ramp_in_end = f"{seg.t_in + eff_ramp:.6f}"
                t_ramp_out_end = f"{seg.t_out + ramp_sec:.6f}"

                p_in = f"((it-{t_in})/{eff_ramp:.6f})"
                p_out = f"(1-(it-{t_out})/{ramp_sec:.6f})"
                ramp_in_z = f"(1+{z_delta}*{_smoothstep_expr(p_in)})"
                ramp_out_z = f"(1+{z_delta}*{_smoothstep_expr(p_out)})"

                z_expr = (
                    f"if(between(it,{t_in},{t_ramp_in_end}),{ramp_in_z},"
                    f"if(between(it,{t_ramp_in_end},{t_out}),{zoom_factor:.6f},"
                    f"if(between(it,{t_out},{t_ramp_out_end}),{ramp_out_z},{z_expr})))"
                )
                active_cond = f"between(it,{t_in},{t_ramp_out_end})"
            else:
                z_expr = f"if(between(it,{t_in},{t_out}),{zoom_factor:.6f},{z_expr})"
                active_cond = f"between(it,{t_in},{t_out})"

            px_expr = f"if({active_cond},{seg.x:.2f},{px_expr})"
            py_expr = f"if({active_cond},{seg.y:.2f},{py_expr})"

    x_expr = f"clip(({px_expr})-iw/(2*zoom),0,iw-iw/zoom)"
    y_expr = f"clip(({py_expr})-ih/(2*zoom),0,ih-ih/zoom)"
    return z_expr, x_expr, y_expr


def build_ffmpeg_command(
    input_video: str | Path,
    output_video: str | Path,
    segments: list[ZoomSegment],
    zoom_factor: float = DEFAULT_ZOOM_FACTOR,
    ramp_sec: float = DEFAULT_RAMP_SEC,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    fps: int = DEFAULT_FPS,
    ffmpeg_bin: str = "ffmpeg",
) -> list[str]:
    z_expr, x_expr, y_expr = build_zoompan_expressions(
        segments=segments,
        zoom_factor=zoom_factor,
        ramp_sec=ramp_sec,
        width=width,
        height=height,
        fps=fps,
    )
    vf = (
        f"fps={fps},"
        f"zoompan=z='{z_expr}':x='{x_expr}':y='{y_expr}'"
        f":d=1:s={width}x{height}:fps={fps}"
    )
    return [
        ffmpeg_bin,
        "-nostdin",
        "-y",
        "-i",
        str(input_video),
        "-vf",
        vf,
        "-c:v",
        "libvpx-vp9",
        "-crf",
        "30",
        "-b:v",
        "0",
        "-deadline",
        "realtime",
        "-cpu-used",
        "5",
        "-row-mt",
        "1",
        str(output_video),
    ]


def default_output_path(video_path: str | Path) -> Path:
    p = Path(video_path)
    return p.with_name(f"{p.stem}_zoomed{p.suffix or '.webm'}")


def apply_zoom(
    video_path: str | Path,
    output_path: str | Path | None = None,
    sidecar_path: str | Path | None = None,
    ffmpeg_bin: str = "ffmpeg",
    dry_run: bool = False,
) -> Path:
    in_path = Path(video_path)
    out_path = Path(output_path) if output_path else default_output_path(in_path)
    sc_path = Path(sidecar_path) if sidecar_path else Path(f"{in_path}.zoom.json")

    if not sc_path.exists():
        if dry_run:
            print(f"[dry-run] Sidecar not found ({sc_path}); would copy {in_path} -> {out_path}")
        else:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(in_path, out_path)
        return out_path

    sidecar = parse_sidecar(sc_path)
    segments = pair_zoom_events(sidecar["events"])

    if not segments:
        if dry_run:
            print(f"[dry-run] No zoom events in {sc_path}; would copy {in_path} -> {out_path}")
        else:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(in_path, out_path)
        return out_path

    if dry_run:
        cmd = build_ffmpeg_command(
            input_video=in_path,
            output_video=out_path,
            segments=segments,
            zoom_factor=sidecar["zoom_factor"],
            ramp_sec=sidecar["ramp_sec"],
            width=sidecar["viewport"]["width"],
            height=sidecar["viewport"]["height"],
            fps=sidecar["fps"],
            ffmpeg_bin=ffmpeg_bin,
        )
        print(" ".join(shlex.quote(part) for part in cmd))
        return out_path

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = out_path.with_name(f".{out_path.stem}.tmp{out_path.suffix or '.webm'}")
    cmd = build_ffmpeg_command(
        input_video=in_path,
        output_video=tmp_out,
        segments=segments,
        zoom_factor=sidecar["zoom_factor"],
        ramp_sec=sidecar["ramp_sec"],
        width=sidecar["viewport"]["width"],
        height=sidecar["viewport"]["height"],
        fps=sidecar["fps"],
        ffmpeg_bin=ffmpeg_bin,
    )
    try:
        subprocess.run(cmd, check=True, capture_output=True, text=True)
        tmp_out.replace(out_path)
    except subprocess.CalledProcessError as exc:
        if tmp_out.exists():
            tmp_out.unlink()
        err_tail = (exc.stderr or exc.stdout or str(exc)).strip()[-800:]
        raise RuntimeError(f"ffmpeg exited with code {exc.returncode}: {err_tail}") from exc
    except Exception:
        if tmp_out.exists():
            tmp_out.unlink()
        raise
    return out_path


def main() -> None:
    parser = argparse.ArgumentParser(description="Apply Camtasia-style zoompan post-processing to a recorded video")
    parser.add_argument("--video", required=True, help="Path to input .webm video")
    parser.add_argument("--output", default=None, help="Path to output .webm video (default: <stem>_zoomed.webm)")
    parser.add_argument("--sidecar", default=None, help="Path to zoom JSON sidecar (default: <video>.zoom.json)")
    parser.add_argument("--ffmpeg", default="ffmpeg", help="Path to ffmpeg binary (default: ffmpeg)")
    parser.add_argument("--dry-run", action="store_true", help="Print ffmpeg command without encoding")
    args = parser.parse_args()

    out = apply_zoom(
        video_path=args.video,
        output_path=args.output,
        sidecar_path=args.sidecar,
        ffmpeg_bin=args.ffmpeg,
        dry_run=args.dry_run,
    )
    if not args.dry_run:
        print(f"Zoomed video saved to: {out}")


if __name__ == "__main__":
    main()
