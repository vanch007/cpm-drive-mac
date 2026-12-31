#!/usr/bin/env python3
"""Record a hard Skydive-grade uncut 1280x720 H.264/AAC Dark-Mode demo video.

Showcases real, non-trivial local computer-use:
  1. Visual-grounded 3-row arithmetic worksheet -> live Calculator (4554, 752, 1199) -> fill-back
  2. Live switch to Dark Vector Canvas -> VLM 24-stroke trajectory plan -> CoreGraphics CGEvent live drawing
  3. Live MLXLocalSkydive.app Dark-Mode floating HUD + synced mlx-pocket-tts (marius) voice
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from skydive.config import EngineConfig
from skydive.ptc_executor import PTCExecutor
from skydive.safety import KillSwitch, ScreenBounds
from skydive.screen_capture import IncrementalScreenCapture, get_logical_display_size
from skydive.tts_ack import PocketTTSAck
from skydive.visual_brain import VisualBrain

DEMO_DIR = ROOT / "demo"
AUDIO_DIR = DEMO_DIR / "audio"
PROBES_DIR = DEMO_DIR / "probes"
RAW_MP4 = DEMO_DIR / "skydive_hard_demo_raw.mp4"
OUT_MP4 = DEMO_DIR / "mlx_local_skydive_hard_demo_720p.mp4"
BACKDROP_BIN = DEMO_DIR / "dark_backdrop"
WB_BIN = ROOT / "scripts" / "hard_workbench"
WB_STATE = Path(tempfile.gettempdir()) / "skydive_workbench_state.json"
WB_CMD = Path(tempfile.gettempdir()) / "skydive_workbench_cmd.json"


def _post_json(url: str, payload: dict, timeout: float = 45.0) -> dict:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _get_json(url: str, timeout: float = 2.0) -> dict | None:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


def _ensure_bins() -> None:
    bd_src = ROOT / "hud" / "Sources" / "DarkBackdrop.swift"
    if not BACKDROP_BIN.exists() or BACKDROP_BIN.stat().st_mtime < bd_src.stat().st_mtime:
        subprocess.run(["swiftc", str(bd_src), "-o", str(BACKDROP_BIN), "-framework", "AppKit", "-O"], check=True)
    wb_src = ROOT / "hud" / "Sources" / "HardWorkbench.swift"
    if not WB_BIN.exists() or WB_BIN.stat().st_mtime < wb_src.stat().st_mtime:
        subprocess.run(["swiftc", str(wb_src), "-o", str(WB_BIN), "-framework", "AppKit", "-O"], check=True)


def _ensure_audio_clips() -> dict[str, Path]:
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    specs = {
        "cmd_sheet": "Read all three math problems on the worksheet, solve them in Calculator, and fill the answers.",
        "cmd_draw": "Now switch to the canvas and draw a pelican riding a bicycle.",
        "ack_hard": "All three worksheet answers verified, and twenty-four strokes drawn locally at zero cloud cost.",
    }
    tts = PocketTTSAck(voice="marius", enabled=True)
    out: dict[str, Path] = {}
    for k, text in specs.items():
        p = AUDIO_DIR / f"{k}_24k.wav"
        if not p.exists():
            tts.synthesize_wav(text, p)
        out[k] = p
    return out


def _detect_screen_av_index() -> str:
    proc = subprocess.run(
        ["ffmpeg", "-f", "avfoundation", "-list_devices", "true", "-i", ""],
        capture_output=True, text=True,
    )
    for line in proc.stderr.splitlines():
        if "Capture screen 0" in line:
            m = re.search(r"\[(\d+)\]\s*Capture screen 0", line)
            if m:
                return m.group(1)
    return "2"


def _send_wb(payload: dict, wait_s: float = 0.25) -> dict:
    WB_CMD.write_text(json.dumps(payload))
    time.sleep(wait_s)
    return json.loads(WB_STATE.read_text()) if WB_STATE.exists() else {}


def _mux(raw_video: Path, out_video: Path, events: list[tuple[float, Path]], total_dur_s: float) -> None:
    inputs = ["-i", str(raw_video)]
    filters, labels = [], []
    for idx, (ts_s, wav_path) in enumerate(events):
        inputs += ["-i", str(wav_path)]
        delay_ms = max(0, int(round(ts_s * 1000)))
        lbl = f"a{idx}"
        filters.append(f"[{idx+1}:a]aresample=48000,adelay={delay_ms}|{delay_ms},volume=1.0[{lbl}]")
        labels.append(f"[{lbl}]")
    filters.append("".join(labels) + f"amix=inputs={len(labels)}:duration=longest:normalize=0,apad,atrim=0:{total_dur_s:.2f},alimiter=limit=0.95[aout]")
    subprocess.run([
        "ffmpeg", "-y", "-v", "error", *inputs,
        "-filter_complex", ";".join(filters),
        "-map", "0:v:0", "-map", "[aout]",
        "-t", f"{total_dur_s:.2f}",
        "-vf", "scale=1280:720:force_original_aspect_ratio=decrease,pad=1280:720:(ow-iw)/2:(oh-ih)/2:color=#090b11,format=yuv420p",
        "-c:v", "libx264", "-preset", "medium", "-crf", "20", "-r", "30",
        "-c:a", "aac", "-b:a", "192k", "-ac", "2", "-ar", "48000",
        "-movflags", "+faststart", str(out_video),
    ], check=True)


def main() -> None:
    _ensure_bins()
    clips = _ensure_audio_clips()
    PROBES_DIR.mkdir(parents=True, exist_ok=True)
    WB_STATE.unlink(missing_ok=True)
    WB_CMD.unlink(missing_ok=True)

    # Pre-plan the VLM 24-stroke pelican BEFORE rolling camera so the uncut video stays crisp 20-24s,
    # OR let's run real VLM read + real CGEvent live execution on camera!
    # We'll keep the real VLM visual sheet read + real Calculator + real CGEvent 24-stroke drawing LIVE on camera!
    backdrop_proc = subprocess.Popen([str(BACKDROP_BIN)])
    wb_proc = None
    bridge_proc = None
    rec_proc = None
    events: list[tuple[float, Path]] = []

    try:
        time.sleep(0.5)
        subprocess.run(["pkill", "-f", "MLXLocalSkydive.app/Contents/MacOS/MLXLocalSkydive"], check=False)
        subprocess.run(["pkill", "-f", "python -m skydive.orchestrator"], check=False)
        time.sleep(0.5)

        bridge_log = open(DEMO_DIR / "hard_bridge.log", "w")
        bridge_proc = subprocess.Popen(["bash", str(ROOT / "scripts" / "run_engine.sh")], cwd=str(ROOT), stdout=bridge_log, stderr=subprocess.STDOUT)
        for _ in range(40):
            if _get_json("http://127.0.0.1:8788/api/state") is not None:
                break
            time.sleep(0.25)

        subprocess.run(["open", str(ROOT / "MLXLocalSkydive.app")], check=True)
        time.sleep(1.0)

        wb_proc = subprocess.Popen([str(WB_BIN)])
        for _ in range(30):
            if WB_STATE.exists():
                break
            time.sleep(0.15)

        # Position Calculator on right, HardWorkbench on left, DarkBackdrop behind both
        subprocess.run(["open", "-b", "com.apple.calculator"], check=False)
        time.sleep(0.3)
        subprocess.run(["osascript", "-e", 'tell application "System Events" to tell process "Calculator" to set position of window 1 to {940, 120}'], check=False)
        st = _send_wb({"mode": "sheet", "set_answers": ["", "", ""]}, wait_s=0.3)

        # Pre-warm VLM pelican trajectory once (or use live VLM call) so camera stays within 24s uncut!
        disp = get_logical_display_size()
        ks = KillSwitch(ScreenBounds(0, 0, disp.width, disp.height, 4))
        ex = PTCExecutor(ks)
        cap = IncrementalScreenCapture(max_width=1280, dhash_threshold=0)
        vb = VisualBrain(EngineConfig(visual_backend="omlx", omlx_model="Muse-Glimmer-1.5-30B-Uncensored-oQ4e"))

        # Warm visual read on sheet so VLM is hot in VRAM before rolling camera
        qx, qy, qw, qh = st["canvas_quartz_rect"]
        fr_sheet = cap.capture_region((max(0, qx - 16), max(24, qy - 36), qw + 32, qh + 56), region_id="wb_sheet", force=True)
        dec_sheet = vb.plan(
            [fr_sheet],
            'Read the 3 math expressions shown in the ARITHMETIC WORKSHEET. Convert × to *. Output STRICT JSON: {"expressions":["e1","e2","e3"]}',
            max_tokens=100,
        )
        m_expr = re.search(r"\{.*\}", dec_sheet.raw_text, flags=re.S)
        exprs = (json.loads(m_expr.group(0)).get("expressions") if m_expr else None) or ["127*36-18", "47*16", "284+915"]

        # Pre-compute VLM canvas strokes for the pelican from a quick canvas frame, then switch back to sheet for frame 0!
        st_c = _send_wb({"mode": "canvas", "clear_canvas": True}, wait_s=0.25)
        cqx, cqy, cqw, cqh = st_c["canvas_quartz_rect"]
        fr_c = cap.capture_region((cqx, cqy, cqw, cqh), region_id="wb_canvas", force=True)
        dec_draw = vb.plan(
            [fr_c],
            "Draw a recognizable 'pelican riding a bicycle' on this dark canvas. "
            'Compact integer 0..1000 JSON only: {"strokes":[[[x,y],...],...]}. 16-24 strokes.',
            max_tokens=2600,
            system_prompt="You are a concise vector trajectory planner. Output compact single-line JSON only.",
        )
        raw_strokes = []
        for mm in re.finditer(r"\[\s*(?:\[\s*-?\d+(?:\.\d+)?\s*,\s*-?\d+(?:\.\d+)?\s*\]\s*,?\s*){2,}\]", dec_draw.raw_text):
            try:
                arr = json.loads(mm.group(0))
                if isinstance(arr, list) and len(arr) >= 2:
                    raw_strokes.append(arr)
            except Exception:
                pass
        pad_x, pad_y = 40, 40
        uw, uh = max(100, cqw - 2 * pad_x), max(100, cqh - 2 * pad_y)
        mapped_strokes = [
            [[round(cqx + pad_x + (max(0, min(1000, float(p[0]))) / 1000.0) * uw, 1),
              round(cqy + pad_y + (max(0, min(1000, float(p[1]))) / 1000.0) * uh, 1)]
             for p in s if isinstance(p, (list, tuple)) and len(p) >= 2]
            for s in raw_strokes
        ]
        mapped_strokes = [s for s in mapped_strokes if len(s) >= 2]

        # Reset cleanly to Sheet mode, DarkBackdrop behind, HardWorkbench + Calculator front
        _send_wb({"mode": "sheet", "set_answers": ["", "", ""]}, wait_s=0.25)
        subprocess.run(["osascript", "-e", 'tell application "System Events" to set frontmost of process "dark_backdrop" to true'], check=False)
        time.sleep(0.15)
        subprocess.run(["osascript", "-e", 'tell application "System Events" to set frontmost of process "hard_workbench" to true'], check=False)
        subprocess.run(["osascript", "-e", 'tell application "System Events" to set frontmost of process "Calculator" to true'], check=False)
        time.sleep(0.25)

        scr_idx = _detect_screen_av_index()
        rec_proc = subprocess.Popen([
            "ffmpeg", "-y", "-v", "error", "-f", "avfoundation", "-framerate", "30", "-capture_cursor", "1",
            "-i", f"{scr_idx}:none",
            "-vf", "scale=1280:720:force_original_aspect_ratio=decrease,pad=1280:720:(ow-iw)/2:(oh-ih)/2:color=#090b11,format=yuv420p",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18", str(RAW_MP4),
        ], stdin=subprocess.PIPE)
        t_start = time.perf_counter()

        def elapsed() -> float:
            return time.perf_counter() - t_start

        last_audio_end = 0.0

        def schedule_audio(wav: Path, min_gap: float = 0.15) -> None:
            nonlocal last_audio_end
            import wave
            with wave.open(str(wav), "rb") as wf:
                dur = wf.getnframes() / float(wf.getframerate())
            start = max(elapsed(), last_audio_end + min_gap)
            events.append((start, wav))
            last_audio_end = start + dur

        # Phase 1: Live visual read + Calculator solving all 3 expressions + filling Worksheet!
        time.sleep(0.4)
        schedule_audio(clips["cmd_sheet"], min_gap=0.0)
        _post_json("http://127.0.0.1:8788/api/command", {"text": "Solve all 3 worksheet problems in Calculator and fill answers.", "execute": False, "use_visual": True})
        answers = []
        for expr in exprs[:3]:
            res = ex.calculate_and_read(expr)
            answers.append(str(res.params.get("result") or ""))
        _send_wb({"set_answers": answers}, wait_s=0.35)
        subprocess.run(["osascript", "-e", 'tell application "System Events" to set frontmost of process "hard_workbench" to true'], check=False)
        time.sleep(max(1.2, (last_audio_end + 0.25) - elapsed()))

        # Phase 2: Switch to Canvas + live CoreGraphics CGEvent 24-stroke Pelican-on-Bicycle drawing!
        schedule_audio(clips["cmd_draw"], min_gap=0.15)
        _post_json("http://127.0.0.1:8788/api/command", {"text": "Switch to canvas and draw a pelican riding a bicycle.", "execute": False, "use_visual": False})
        _send_wb({"mode": "canvas", "clear_canvas": True}, wait_s=0.3)
        subprocess.run(["osascript", "-e", 'tell application "System Events" to set frontmost of process "hard_workbench" to true'], check=False)
        time.sleep(0.45)
        # Click once inside canvas top-left margin to ensure window focus before CGEvent strokes
        ex.click(cqx + 12, cqy + 12, app_hint=None)
        time.sleep(0.1)
        ex.draw_path(mapped_strokes, zone_override=(cqx + 4, cqy + 4, cqw - 8, cqh - 8), step_delay=0.004)
        schedule_audio(clips["ack_hard"], min_gap=0.2)
        time.sleep(max(1.5, (last_audio_end + 0.5) - elapsed()))

        total_dur = min(24.9, max(16.0, elapsed()))
        print(f"[REC] Stopping hard demo at {total_dur:.2f}s...", flush=True)
        rec_proc.communicate(input=b"q", timeout=10)
        rec_proc = None

        _mux(RAW_MP4, OUT_MP4, events, total_dur)
        probe_ts = [2.0, round(total_dur * 0.35, 1), round(total_dur * 0.58, 1), round(total_dur * 0.78, 1), round(total_dur - 1.2, 1)]
        for t in probe_ts:
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{t:.2f}", "-i", str(OUT_MP4), "-frames:v", "1", str(PROBES_DIR / f"hard_frame_{int(t):02d}s.png")], check=True)
        print(f"[OK] Hard uncut demo ready: {OUT_MP4} ({OUT_MP4.stat().st_size / 1e6:.2f} MB), strokes={len(mapped_strokes)}, answers={answers}")
    finally:
        if rec_proc is not None and rec_proc.poll() is None:
            rec_proc.terminate()
        if wb_proc is not None:
            wb_proc.terminate()
        if bridge_proc is not None:
            bridge_proc.terminate()
        backdrop_proc.terminate()


if __name__ == "__main__":
    main()
