import json
import shutil
import subprocess
from pathlib import Path

import apply_zoom
import qscript


def test_ramp_frames_calculation():
    assert apply_zoom.ramp_frames(0.5, 25) == 12 or apply_zoom.ramp_frames(0.5, 25) == 13
    assert apply_zoom.ramp_frames(1.0, 25) == 25
    assert apply_zoom.ramp_frames(0.0, 25) == 0


def test_ease_in_out_bounds_and_symmetry():
    assert apply_zoom.ease_in_out(-0.5) == 0.0
    assert apply_zoom.ease_in_out(0.0) == 0.0
    assert apply_zoom.ease_in_out(0.5) == 0.5
    assert apply_zoom.ease_in_out(1.0) == 1.0
    assert apply_zoom.ease_in_out(1.5) == 1.0
    assert apply_zoom.ease_in_out(0.1) < 0.1
    assert apply_zoom.ease_in_out(0.9) > 0.9


def test_compute_crop_rect_center_and_clamping():
    x, y, cw, ch = apply_zoom.compute_crop_rect(640, 360, 2.0, 1280, 720)
    assert (x, y, cw, ch) == (320.0, 180.0, 640.0, 360.0)

    x0, y0, _, _ = apply_zoom.compute_crop_rect(0, 0, 2.0, 1280, 720)
    assert (x0, y0) == (0.0, 0.0)

    x1, y1, _, _ = apply_zoom.compute_crop_rect(1280, 720, 2.0, 1280, 720)
    assert (x1, y1) == (640.0, 360.0)


def test_pair_multiple_non_overlapping_events():
    events = [
        {"t": 2.0, "x": 300, "y": 200, "type": "in"},
        {"t": 5.0, "x": 300, "y": 200, "type": "out"},
        {"t": 8.0, "x": 900, "y": 500, "type": "in"},
        {"t": 11.0, "x": 900, "y": 500, "type": "out"},
    ]
    segs = apply_zoom.pair_zoom_events(events)
    assert len(segs) == 2
    assert segs[0] == apply_zoom.ZoomSegment(t_in=2.0, t_out=5.0, x=300.0, y=200.0)
    assert segs[1] == apply_zoom.ZoomSegment(t_in=8.0, t_out=11.0, x=900.0, y=500.0)

    z_before, _, _ = apply_zoom.compute_zoom_at_time(1.0, segs, zoom_factor=2.0, ramp_sec=0.5)
    assert z_before == 1.0
    z_ramp, fx1, fy1 = apply_zoom.compute_zoom_at_time(2.25, segs, zoom_factor=2.0, ramp_sec=0.5)
    assert 1.0 < z_ramp < 2.0 and (fx1, fy1) == (300.0, 200.0)
    z_hold, _, _ = apply_zoom.compute_zoom_at_time(3.5, segs, zoom_factor=2.0, ramp_sec=0.5)
    assert z_hold == 2.0
    z_between, _, _ = apply_zoom.compute_zoom_at_time(6.5, segs, zoom_factor=2.0, ramp_sec=0.5)
    assert z_between == 1.0
    z_second, fx2, fy2 = apply_zoom.compute_zoom_at_time(9.0, segs, zoom_factor=2.0, ramp_sec=0.5)
    assert z_second == 2.0 and (fx2, fy2) == (900.0, 500.0)


def test_open_ended_zoom_holds_to_end():
    events = [{"t": 3.0, "x": 640, "y": 360, "type": "in"}]
    segs = apply_zoom.pair_zoom_events(events)
    assert len(segs) == 1
    assert segs[0].t_out is None

    z_ramp, _, _ = apply_zoom.compute_zoom_at_time(3.25, segs, zoom_factor=2.0, ramp_sec=0.5)
    assert 1.0 < z_ramp < 2.0
    z_late, fx, fy = apply_zoom.compute_zoom_at_time(999.0, segs, zoom_factor=2.0, ramp_sec=0.5)
    assert z_late == 2.0 and (fx, fy) == (640.0, 360.0)

    z_expr, x_expr, y_expr = apply_zoom.build_zoompan_expressions(segs)
    assert "gte(it," in z_expr
    assert "clip(" in x_expr and "clip(" in y_expr


def test_legacy_sidecar_without_type(tmp_path: Path):
    sidecar_path = tmp_path / "legacy.webm.zoom.json"
    sidecar_path.write_text(
        json.dumps(
            {
                "viewport": {"width": 1280, "height": 720},
                "fps": 25,
                "zoom_factor": 2.0,
                "ramp_sec": 0.5,
                "events": [
                    {"t": 1.0, "x": 400, "y": 300},
                    {"t": 4.0, "x": 400, "y": 300},
                    {"t": 6.0, "x": 800, "y": 500},
                ],
            }
        ),
        encoding="utf-8",
    )
    parsed = apply_zoom.parse_sidecar(sidecar_path)
    assert [e["type"] for e in parsed["events"]] == ["in", "out", "in"]
    segs = apply_zoom.pair_zoom_events(parsed["events"])
    assert len(segs) == 2
    assert segs[0].t_out == 4.0
    assert segs[1].t_out is None


def test_no_events_copies_unchanged(tmp_path: Path):
    src = tmp_path / "sample.webm"
    src.write_bytes(b"WEBM_TEST_BYTES")
    out = tmp_path / "sample_zoomed.webm"

    result1 = apply_zoom.apply_zoom(src, output_path=out)
    assert result1 == out
    assert out.read_bytes() == b"WEBM_TEST_BYTES"

    out2 = tmp_path / "sample_zoomed_2.webm"
    sidecar = tmp_path / "sample.webm.zoom.json"
    sidecar.write_text(json.dumps({"events": []}), encoding="utf-8")
    result2 = apply_zoom.apply_zoom(src, output_path=out2, sidecar_path=sidecar)
    assert result2 == out2
    assert out2.read_bytes() == b"WEBM_TEST_BYTES"


def test_dry_run_and_custom_ffmpeg_option(tmp_path: Path, capsys):
    src = tmp_path / "clip.webm"
    src.write_bytes(b"WEBM")
    out = tmp_path / "clip_zoomed.webm"
    sidecar = tmp_path / "clip.webm.zoom.json"
    sidecar.write_text(
        json.dumps(
            {
                "viewport": {"width": 1280, "height": 720},
                "fps": 25,
                "zoom_factor": 2.0,
                "ramp_sec": 0.5,
                "events": [
                    {"t": 1.0, "x": 640, "y": 360, "type": "in"},
                    {"t": 3.0, "x": 640, "y": 360, "type": "out"},
                ],
            }
        ),
        encoding="utf-8",
    )

    apply_zoom.apply_zoom(
        src,
        output_path=out,
        sidecar_path=sidecar,
        ffmpeg_bin="/opt/ffmpeg/bin/ffmpeg",
        dry_run=True,
    )
    captured = capsys.readouterr().out
    assert "/opt/ffmpeg/bin/ffmpeg" in captured
    assert "zoompan=" in captured
    assert not out.exists()


def test_qscript_sidecar_not_written_when_empty(tmp_path: Path):
    vid = tmp_path / "normal.webm"
    vid.write_bytes(b"WEBM")
    assert qscript.write_zoom_sidecar(str(vid), []) is None
    assert not (tmp_path / "normal.webm.zoom.json").exists()

    written = qscript.write_zoom_sidecar(
        str(vid), [{"t": 1.5, "x": 640, "y": 360, "type": "in"}]
    )
    assert written == str(tmp_path / "normal.webm.zoom.json")
    assert Path(written).exists()


def test_dockerfile_installs_ffmpeg():
    dockerfile_path = Path(__file__).resolve().parent.parent / "Dockerfile"
    dockerfile = dockerfile_path.read_text(encoding="utf-8")
    assert "ffmpeg" in dockerfile


def test_ffmpeg_integration_smoke(tmp_path: Path):
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        return

    src = tmp_path / "synthetic.webm"
    out = tmp_path / "synthetic_zoomed.webm"
    subprocess.run(
        [
            ffmpeg_bin,
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc=duration=2:size=1280x720:rate=25",
            "-c:v",
            "libvpx-vp9",
            str(src),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    sidecar = tmp_path / "synthetic.webm.zoom.json"
    sidecar.write_text(
        json.dumps(
            {
                "viewport": {"width": 1280, "height": 720},
                "fps": 25,
                "zoom_factor": 2.0,
                "ramp_sec": 0.4,
                "events": [
                    {"t": 0.3, "x": 640, "y": 360, "type": "in"},
                    {"t": 1.3, "x": 640, "y": 360, "type": "out"},
                ],
            }
        ),
        encoding="utf-8",
    )
    res = apply_zoom.apply_zoom(src, output_path=out, sidecar_path=sidecar, ffmpeg_bin=ffmpeg_bin)
    assert res.exists() and res.stat().st_size > 0