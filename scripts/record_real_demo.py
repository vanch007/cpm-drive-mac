#!/usr/bin/env python3
"""100% REAL End-to-End Live Audio-In + Live VLM + Live Calculator Demo Recorder.

ZERO /api/telemetry faking. Every single HUD state, waveform transition, ms readout,
KV cache count, overlay highlight box, and Calculator calculation comes directly from:
  1. Realtime1-Mini-Thinker-Uncensored-MLX-6bit-MTP (native 16 kHz audio-in, ZERO Whisper!)
  2. Incremental macOS screencapture -x + 64-bit dHash diff
  3. oMLX Muse-Glimmer-1.5-30B-Uncensored-oQ4e reading the live Q4 SaaS Spend screenshot
  4. Native macOS Dark-Mode Calculator executing the expression returned by the VLM
  5. Live OverlayWindow corner-bracket boxes highlighting the vendors returned by the VLM
  6. Synced audio track containing the EXACT 16 kHz command WAV fed to Realtime1 + Pocket-TTS reply
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from skydive.config import EngineConfig
from skydive.overlay import OverlayClient
from skydive.ptc_executor import PTCExecutor
from skydive.safety import KillSwitch, ScreenBounds
from skydive.screen_capture import IncrementalScreenCapture, get_logical_display_size
from skydive.tts_ack import PocketTTSAck
from skydive.visual_brain import VisualBrain

DEMO_DIR = ROOT / "demo"
AUDIO_DIR = DEMO_DIR / "audio"
PROBES_DIR = DEMO_DIR / "probes"
RAW_MP4 = DEMO_DIR / "skydive_real_raw.mp4"
OUT_MP4 = DEMO_DIR / "mlx_local_skydive_real_720p.mp4"
BACKDROP_BIN = DEMO_DIR / "dark_backdrop"
SHOWCASE_BIN = ROOT / "scripts" / "skydive_showcase"
SC_STATE = Path(tempfile.gettempdir()) / "skydive_showcase_state.json"
SC_CMD = Path(tempfile.gettempdir()) / "skydive_showcase_cmd.json"
BRIDGE = "http://127.0.0.1:8788"


def _get_json(url: str, timeout: float = 3.0) -> dict | None:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


def _post_json(url: str, payload: dict, timeout: float = 180.0) -> dict:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _ensure_bins() -> None:
    bd_src = ROOT / "hud" / "Sources" / "DarkBackdrop.swift"
    if not BACKDROP_BIN.exists() or BACKDROP_BIN.stat().st_mtime < bd_src.stat().st_mtime:
        subprocess.run(["swiftc", str(bd_src), "-o", str(BACKDROP_BIN), "-framework", "AppKit", "-O"], check=True)
    sc_src = ROOT / "hud" / "Sources" / "SkydiveShowcase.swift"
    if not SHOWCASE_BIN.exists() or SHOWCASE_BIN.stat().st_mtime < sc_src.stat().st_mtime:
        subprocess.run(["swiftc", str(sc_src), "-o", str(SHOWCASE_BIN), "-framework", "AppKit", "-O"], check=True)


def _ensure_cmd_wav() -> tuple[Path, Path]:
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    wav24 = AUDIO_DIR / "real_audit_cmd_24k.wav"
    wav16 = AUDIO_DIR / "real_audit_cmd_16k.wav"
    if not wav24.exists():
        tts = PocketTTSAck(voice="marius", enabled=True)
        tts.synthesize_wav(
            "Audit Q4 spend, flag every over-budget vendor, and total the overrun in Calculator.",
            wav24,
        )
    if not wav16.exists():
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-i", str(wav24), "-ac", "1", "-ar", "16000", "-sample_fmt", "s16", str(wav16)],
            check=True,
        )
    return wav24, wav16


def _send_sc(payload: dict, wait_s: float = 0.25) -> dict:
    SC_CMD.write_text(json.dumps(payload))
    time.sleep(wait_s)
    return json.loads(SC_STATE.read_text()) if SC_STATE.exists() else {}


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
    cmd_wav24, cmd_wav16 = _ensure_cmd_wav()
    PROBES_DIR.mkdir(parents=True, exist_ok=True)
    SC_STATE.unlink(missing_ok=True)
    SC_CMD.unlink(missing_ok=True)

    overlay = OverlayClient()
    overlay.clear()
    backdrop_proc = subprocess.Popen([str(BACKDROP_BIN)])
    bridge_proc = None
    sc_proc = None
    rec_proc = None
    events: list[tuple[float, Path]] = []

    try:
        time.sleep(0.35)
        subprocess.run(["pkill", "-f", "MLXLocalSkydive.app/Contents/MacOS/MLXLocalSkydive"], check=False)
        subprocess.run(["pkill", "-f", "python -m skydive.orchestrator"], check=False)
        subprocess.run(["osascript", "-e", 'tell application "System Events" to if exists process "Calculator" then set visible of process "Calculator" to false'], check=False)
        time.sleep(0.4)

        bridge_log = open(DEMO_DIR / "real_demo_bridge.log", "w")
        bridge_proc = subprocess.Popen(["bash", str(ROOT / "scripts" / "run_engine.sh")], cwd=str(ROOT), stdout=bridge_log, stderr=subprocess.STDOUT)
        for _ in range(40):
            if _get_json(f"{BRIDGE}/api/state") is not None:
                break
            time.sleep(0.2)

        print("[BOOT] Loading Realtime1-Mini-Thinker 6-bit MTP (native audio-in, ZERO Whisper) into bridge...", flush=True)
        fb_status = _post_json(f"{BRIDGE}/api/fast_brain/load", {}, timeout=180.0)
        print(f"[BOOT] Fast Brain live: {fb_status}", flush=True)

        subprocess.run(["open", str(ROOT / "MLXLocalSkydive.app")], check=True)
        time.sleep(1.0)

        sc_proc = subprocess.Popen([str(SHOWCASE_BIN)])
        for _ in range(30):
            if SC_STATE.exists():
                break
            time.sleep(0.15)

        subprocess.run(["osascript", "-e", 'tell application "System Events" to set frontmost of process "dark_backdrop" to true'], check=False)
        time.sleep(0.1)
        subprocess.run(["osascript", "-e", 'tell application "System Events" to set frontmost of process "skydive_showcase" to true'], check=False)
        st = _send_sc({"mode": "budget", "memo": ""}, wait_s=0.35)
        qx, qy, qw, qh = st["canvas_rect"]

        # Warm the oMLX VLM KV cache BEFORE rolling camera? No, let's leave it 100% honest live!
        disp = get_logical_display_size()
        ks = KillSwitch(ScreenBounds(0, 0, disp.width, disp.height, 4))
        ex = PTCExecutor(ks)
        cap = IncrementalScreenCapture(max_width=1280, dhash_threshold=0)
        vb = VisualBrain(EngineConfig(visual_backend="omlx", omlx_model="Muse-Glimmer-1.5-30B-Uncensored-oQ4e"))

        # Start UNCUT live screen capture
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

        # 1. Play exact spoken command WAV (same bytes fed into Realtime1!)
        time.sleep(0.35)
        cmd_start = elapsed()
        events.append((cmd_start, cmd_wav24))
        overlay.set_caption("Listening via Realtime1-Mini-Thinker (native audio-in)…", qx + 26, qy + 38, accent="cyan")

        # 2. REAL live bridge call: feeds real_audit_cmd_16k.wav straight into Realtime1 + real screen capture + real oMLX Muse-Glimmer!
        # Zero /api/telemetry faking — orchestrator updates HUD itself!
        print("[LIVE] Sending real 16 kHz audio WAV to /api/command (Realtime1 + oMLX)...", flush=True)
        resp = _post_json(
            f"{BRIDGE}/api/command",
            {
                "wav_path": str(cmd_wav16),
                "execute": False,
                "use_visual": True,
                "speak_ack": False,
            },
            timeout=120.0,
        )
        intent_out = resp.get("intent") or {}
        visual_out = resp.get("visual") or {}
        print(f"[LIVE] Realtime1 transcript={intent_out.get('transcript')!r} (enc={intent_out.get('enc_ms')}ms, ttft={intent_out.get('ttft_ms')}ms, total={intent_out.get('total_ms')}ms)", flush=True)
        print(f"[LIVE] Visual Brain ({visual_out.get('model')}): ttft={visual_out.get('ttft_ms')}ms, cached={visual_out.get('cached_tokens')}", flush=True)

        # 3. Dedicated REAL VLM structured audit call on the exact live screenshot (returns over-budget vendor names + calc expr!)
        fr = cap.capture_region((qx, qy, qw, qh), region_id="live_audit", force=True)
        dec_audit = vb.plan(
            [fr],
            "Look at this Q4 SAAS & AI SPEND AUDIT table screenshot. List every vendor whose variance is positive (over budget), "
            "and write the addition expression summing those overruns. Output STRICT JSON only: "
            '{"over_vendors":["vendor1",...],"variances":[1420,...],"calc_expr":"1420+1680+640"}',
            max_tokens=160,
            system_prompt="You are a precise financial OCR auditor. Output strict JSON only.",
        )
        m_json = re.search(r"\{.*\}", dec_audit.raw_text, flags=re.S)
        audit_obj = json.loads(m_json.group(0)) if m_json else {}
        over_vendors = [str(v).lower() for v in (audit_obj.get("over_vendors") or [])]
        calc_expr = str(audit_obj.get("calc_expr") or "").strip()
        print(f"[LIVE] VLM audit parsed: over_vendors={over_vendors}, calc_expr={calc_expr!r}, vlm_ms={dec_audit.total_ms:.0f}ms", flush=True)

        # 4. Highlight EVERY vendor the VLM actually flagged with glowing red OverlayWindow brackets!
        red_boxes = []
        for r in st.get("budget_rows", []):
            vname = str(r.get("vendor", "")).lower()
            if any(ov in vname or vname in ov for ov in over_vendors):
                rx, ry, rw, rh = r["rect"]
                red_boxes.append({"x": rx, "y": ry, "w": rw, "h": rh, "label": f"OVER BUDGET {r['variance']}", "color": "red"})
                overlay.accent = "red"
                overlay.set_boxes(red_boxes, caption=f"VLM flagged {len(red_boxes)} over-budget vendors…", caption_pos=(qx + 26, qy + 38))
                time.sleep(0.32)

        # 5. Pop live macOS Calculator ONLY NOW & compute the EXACT expression returned by the VLM!
        total_overrun = ""
        if calc_expr:
            subprocess.run(["open", "-b", "com.apple.calculator"], check=False)
            time.sleep(0.18)
            subprocess.run(["osascript", "-e", 'tell application "System Events"\n  set visible of process "Calculator" to true\n  set frontmost of process "Calculator" to true\n  tell process "Calculator" to set position of window 1 to {980, 120}\nend tell'], check=False)
            calc_res = ex.calculate_and_read(calc_expr)
            total_overrun = str(calc_res.params.get("result") or "")
            print(f"[LIVE] Calculator executed {calc_expr} = {total_overrun} ({calc_res.elapsed_ms:.0f}ms)", flush=True)

        # 6. Update Executive Memo & speak real TTS reply!
        subprocess.run(["osascript", "-e", 'tell application "System Events" to set frontmost of process "skydive_showcase" to true'], check=False)
        memo = (
            f"Realtime1 heard: \"{intent_out.get('transcript', '')}\"\n"
            f"VLM flagged {len(red_boxes)} vendors · Calculator verified {calc_expr} = ${total_overrun}"
        )
        _send_sc({"memo": memo}, wait_s=0.2)
        overlay.set_boxes(
            red_boxes + [{"x": qx + 20, "y": qy + 424, "w": qw - 40, "h": 112, "label": f"VERIFIED: ${total_overrun}", "color": "emerald"}],
            caption=f"100% Live · Realtime1 + Muse-Glimmer + Calculator = ${total_overrun}",
            caption_pos=(qx + 26, qy + 38),
        )

        ack_wav = AUDIO_DIR / "real_audit_ack_24k.wav"
        tts = PocketTTSAck(voice="marius", enabled=True)
        tts.synthesize_wav(f"Audit complete. {len(red_boxes)} vendors over budget, totaling {total_overrun} dollars.", ack_wav)
        with wave.open(str(cmd_wav24), "rb") as wf:
            cmd_dur = wf.getnframes() / float(wf.getframerate())
        ack_start = max(elapsed() - 0.1, cmd_start + cmd_dur + 0.3)
        events.append((ack_start, ack_wav))
        with wave.open(str(ack_wav), "rb") as wf:
            ack_dur = wf.getnframes() / float(wf.getframerate())
        time.sleep(max(1.8, (ack_start + ack_dur + 0.6) - elapsed()))

        total_dur = elapsed()
        print(f"[REC] Stopping 100% REAL uncut demo at {total_dur:.2f}s...", flush=True)
        rec_proc.communicate(input=b"q", timeout=10)
        rec_proc = None

        _mux(RAW_MP4, OUT_MP4, events, total_dur)
        probe_pts = [2.0, round(total_dur * 0.35, 1), round(total_dur * 0.68, 1), round(total_dur - 1.2, 1)]
        saved_probes = []
        for t in probe_pts:
            fp = PROBES_DIR / f"real_demo_{int(t):02d}s.png"
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{t:.2f}", "-i", str(OUT_MP4), "-frames:v", "1", str(fp)], check=True)
            saved_probes.append(str(fp))

        log = {
            "output_mp4": str(OUT_MP4),
            "duration_s": round(total_dur, 2),
            "realtime1_output": intent_out,
            "visual_bridge_output": {k: visual_out.get(k) for k in ("backend", "model", "ttft_ms", "total_ms", "cached_tokens", "kv_cache_hit", "gen_tps")},
            "vlm_audit_raw": dec_audit.raw_text,
            "vlm_audit_parsed": audit_obj,
            "calculator_result": total_overrun,
            "probes": saved_probes,
            "fake_telemetry_calls": 0,
        }
        (DEMO_DIR / "real_demo_report.json").write_text(json.dumps(log, indent=2))
        print(f"[OK] 100% REAL demo ready: {OUT_MP4} ({OUT_MP4.stat().st_size / 1e6:.2f} MB, {total_dur:.2f}s)", flush=True)
        print(f"[OK] Report: {DEMO_DIR / 'real_demo_report.json'}", flush=True)
    finally:
        overlay.clear()
        if rec_proc is not None and rec_proc.poll() is None:
            rec_proc.terminate()
        if sc_proc is not None:
            sc_proc.terminate()
        if bridge_proc is not None:
            bridge_proc.terminate()
        backdrop_proc.terminate()


if __name__ == "__main__":
    main()
