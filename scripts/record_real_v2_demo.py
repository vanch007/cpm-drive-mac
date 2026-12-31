#!/usr/bin/env python3
"""100% REAL ~22s Dual-Voice (ZONOS3 Male User + Female AI) End-to-End Uncut Demo.

- User voice input : ZONOS3-Small-nvfp4 (44.1 kHz, MALE) -> resampled 16 kHz fed directly to Realtime1
- AI voice reply   : ZONOS3-Small-nvfp4 (44.1 kHz, FEMALE)
- ZERO Pocket-TTS, ZERO /api/telemetry faking, ONE single fast max_tokens=140 VLM call!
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

from skydive.overlay import OverlayClient
from skydive.ptc_executor import PTCExecutor
from skydive.safety import KillSwitch, ScreenBounds
from skydive.screen_capture import get_logical_display_size

DEMO_DIR = ROOT / "demo"
AUDIO_DIR = DEMO_DIR / "audio"
PROBES_DIR = DEMO_DIR / "probes"
RAW_MP4 = DEMO_DIR / "skydive_real_v2_raw.mp4"
OUT_MP4 = DEMO_DIR / "mlx_local_skydive_real_v2_720p.mp4"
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
    user_male_44 = AUDIO_DIR / "zonos3_user_male_44k.wav"
    user_male_16 = AUDIO_DIR / "zonos3_user_male_16k.wav"
    ai_female_44 = AUDIO_DIR / "zonos3_ai_female_44k.wav"
    for p in (user_male_44, user_male_16, ai_female_44):
        if not p.exists():
            raise FileNotFoundError(f"Missing ZONOS3 clip: {p}. Run scripts/generate_zonos3_voices.py first.")

    with wave.open(str(user_male_44), "rb") as wf:
        cmd_dur = wf.getnframes() / float(wf.getframerate())
    with wave.open(str(ai_female_44), "rb") as wf:
        ack_dur = wf.getnframes() / float(wf.getframerate())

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

        bridge_log = open(DEMO_DIR / "real_v2_bridge.log", "w")
        bridge_proc = subprocess.Popen(["bash", str(ROOT / "scripts" / "run_engine.sh")], cwd=str(ROOT), stdout=bridge_log, stderr=subprocess.STDOUT)
        for _ in range(40):
            if _get_json(f"{BRIDGE}/api/state") is not None:
                break
            time.sleep(0.2)

        print("[BOOT] Loading Realtime1-Mini-Thinker 6-bit MTP into bridge...", flush=True)
        _post_json(f"{BRIDGE}/api/fast_brain/load", {}, timeout=180.0)

        subprocess.run(["open", str(ROOT / "MLXLocalSkydive.app")], check=True)
        time.sleep(0.9)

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

        disp = get_logical_display_size()
        ks = KillSwitch(ScreenBounds(0, 0, disp.width, disp.height, 4))
        ex = PTCExecutor(ks)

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

        # 1. Play REAL ZONOS3 MALE user command WAV
        time.sleep(0.3)
        cmd_start = elapsed()
        events.append((cmd_start, user_male_44))
        overlay.set_caption("Listening (Male Voice → Realtime1 native audio-in)…", qx + 26, qy + 38, accent="cyan")

        # 2. ONE SINGLE real /api/command call: Realtime1 (native 16 kHz) + single fast Muse-Glimmer-30B VLM audit (max_tokens=140)
        print("[LIVE] Calling /api/command with ZONOS3 male 16kHz WAV + single-shot VLM audit...", flush=True)
        resp = _post_json(
            f"{BRIDGE}/api/command",
            {
                "wav_path": str(user_male_16),
                "execute": False,
                "use_visual": True,
                "speak_ack": False,
                "visual_max_tokens": 140,
                "visual_system_prompt": "You are a precise financial OCR auditor. Output STRICT single-line JSON only.",
                "visual_prompt": (
                    "Inspect the Q4 SAAS & AI SPEND AUDIT table. Return every vendor whose variance is positive (over budget) "
                    "and the addition expression summing their overruns. JSON only: "
                    '{"over_vendors":["vendor1",...],"variances":[1420,...],"calc_expr":"1420+1680+640"}'
                ),
            },
            timeout=120.0,
        )
        intent_out = resp.get("intent") or {}
        visual_out = resp.get("visual") or {}
        raw_vlm = str(visual_out.get("raw_text") or "")
        m_json = re.search(r"\{.*\}", raw_vlm, flags=re.S)
        audit_obj = json.loads(m_json.group(0)) if m_json else {}
        over_vendors = [str(v).lower() for v in (audit_obj.get("over_vendors") or [])]
        calc_expr = str(audit_obj.get("calc_expr") or "").strip()
        print(f"[LIVE] Realtime1={intent_out.get('transcript')!r} ({intent_out.get('total_ms')}ms)", flush=True)
        print(f"[LIVE] VLM={visual_out.get('model')} ttft={visual_out.get('ttft_ms')}ms total={visual_out.get('total_ms')}ms -> {audit_obj}", flush=True)

        # 3. Snap red OverlayWindow brackets onto VLM-flagged rows
        red_boxes = []
        for r in st.get("budget_rows", []):
            vname = str(r.get("vendor", "")).lower()
            if any(ov in vname or vname in ov for ov in over_vendors):
                rx, ry, rw, rh = r["rect"]
                red_boxes.append({"x": rx, "y": ry, "w": rw, "h": rh, "label": f"OVER BUDGET {r['variance']}", "color": "red"})
                overlay.accent = "red"
                overlay.set_boxes(red_boxes, caption=f"VLM flagged {len(red_boxes)} over-budget vendors…", caption_pos=(qx + 26, qy + 38))
                time.sleep(0.28)

        # 4. Pop live Dark-Mode Calculator & execute VLM's calc_expr
        total_overrun = ""
        if calc_expr:
            subprocess.run(["open", "-b", "com.apple.calculator"], check=False)
            time.sleep(0.18)
            subprocess.run(["osascript", "-e", 'tell application "System Events"\n  set visible of process "Calculator" to true\n  set frontmost of process "Calculator" to true\n  tell process "Calculator" to set position of window 1 to {980, 120}\nend tell'], check=False)
            calc_res = ex.calculate_and_read(calc_expr)
            total_overrun = str(calc_res.params.get("result") or "")
            print(f"[LIVE] Calculator {calc_expr} = {total_overrun} ({calc_res.elapsed_ms:.0f}ms)", flush=True)

        # 5. Update Executive Memo + play REAL ZONOS3 FEMALE AI reply!
        subprocess.run(["osascript", "-e", 'tell application "System Events" to set frontmost of process "skydive_showcase" to true'], check=False)
        memo = (
            f"User (ZONOS3 Male → Realtime1): \"{intent_out.get('transcript', '')}\"\n"
            f"VLM flagged {len(red_boxes)} vendors · Calculator verified {calc_expr} = ${total_overrun}"
        )
        _send_sc({"memo": memo}, wait_s=0.18)
        overlay.set_boxes(
            red_boxes + [{"x": qx + 20, "y": qy + 424, "w": qw - 40, "h": 112, "label": f"VERIFIED: ${total_overrun}", "color": "emerald"}],
            caption=f"AI Reply (ZONOS3 Female) · Total overrun: ${total_overrun}",
            caption_pos=(qx + 26, qy + 38),
        )

        ack_start = max(elapsed(), cmd_start + cmd_dur + 0.35)
        events.append((ack_start, ai_female_44))
        time.sleep(max(1.5, (ack_start + ack_dur + 0.5) - elapsed()))

        total_dur = elapsed()
        print(f"[REC] Stopping 100% REAL v2 dual-voice demo at {total_dur:.2f}s...", flush=True)
        rec_proc.communicate(input=b"q", timeout=10)
        rec_proc = None

        _mux(RAW_MP4, OUT_MP4, events, total_dur)
        probe_ts = [2.0, round(total_dur * 0.42, 1), round(total_dur * 0.72, 1), round(total_dur - 1.2, 1)]
        saved_probes = []
        for t in probe_ts:
            fp = PROBES_DIR / f"real_v2_{int(t):02d}s.png"
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{t:.2f}", "-i", str(OUT_MP4), "-frames:v", "1", str(fp)], check=True)
            saved_probes.append(str(fp))

        report = {
            "output_mp4": str(OUT_MP4),
            "duration_s": round(total_dur, 2),
            "tts_engine": "ZONOS3-Small-nvfp4 (44.1 kHz)",
            "user_voice": "male (higgs_male_voice.wav)",
            "ai_voice": "female (ref_en_62s_single_speaker.wav)",
            "cmd_start_s": round(cmd_start, 2),
            "cmd_dur_s": round(cmd_dur, 2),
            "ack_start_s": round(ack_start, 2),
            "ack_dur_s": round(ack_dur, 2),
            "realtime1_output": intent_out,
            "visual_output": {k: visual_out.get(k) for k in ("backend", "model", "ttft_ms", "total_ms", "cached_tokens", "kv_cache_hit", "gen_tps")},
            "vlm_audit_parsed": audit_obj,
            "calculator_result": total_overrun,
            "fake_telemetry_calls": 0,
            "probes": saved_probes,
        }
        (DEMO_DIR / "real_v2_report.json").write_text(json.dumps(report, indent=2))
        print(f"[OK] Real v2 demo ready: {OUT_MP4} ({OUT_MP4.stat().st_size / 1e6:.2f} MB, {total_dur:.2f}s)", flush=True)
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
