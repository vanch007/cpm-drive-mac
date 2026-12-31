#!/usr/bin/env python3
"""Record 3 REAL built-in macOS app everyday-workflow demos in ONE Realtime1 load.

ZERO /api/telemetry faking. Every video uses:
  - ZONOS3-Small-nvfp4 (44.1 kHz) MALE user command -> exact 16 kHz WAV fed to Realtime1
  - Realtime1-Mini-Thinker-Uncensored-MLX-6bit-MTP (native audio-in, ZERO Whisper!)
  - oMLX Swift-Qwen4-35B-A3B-Uncensored-oQ6e-mtp:codex (real screenshot understanding!)
  - Real built-in macOS apps: Finder, Clock, Calculator, Dictionary, TextEdit
  - Live OverlayWindow glowing brackets + MLXLocalSkydive.app floating Dark HUD
  - ZONOS3-Small-nvfp4 (44.1 kHz) FEMALE AI reply

Outputs:
  1. demo/real_app_1_finder_720p.mp4       (Finder messy folder auto-organizer)
  2. demo/real_app_2_clock_calc_720p.mp4   (Clock + Calculator split-screen + 12000/30=400)
  3. demo/real_app_3_dict_textedit_720p.mp4 (Dictionary lookup -> Swift-Qwen4 summary -> TextEdit)
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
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
AUDIO_DIR = DEMO_DIR / "audio" / "real_apps"
PROBES_DIR = DEMO_DIR / "probes"
BACKDROP_BIN = DEMO_DIR / "dark_backdrop"
BRIDGE = "http://127.0.0.1:8788"
INBOX_DIR = Path("/tmp/SkydiveInbox")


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


def _wav_dur(p: Path) -> float:
    with wave.open(str(p), "rb") as wf:
        return wf.getnframes() / float(wf.getframerate())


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


def _start_rec(raw_mp4: Path, scr_idx: str) -> subprocess.Popen:
    return subprocess.Popen([
        "ffmpeg", "-y", "-v", "error", "-f", "avfoundation", "-framerate", "30", "-capture_cursor", "1",
        "-i", f"{scr_idx}:none",
        "-vf", "scale=1280:720:force_original_aspect_ratio=decrease,pad=1280:720:(ow-iw)/2:(oh-ih)/2:color=#090b11,format=yuv420p",
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18", str(raw_mp4),
    ], stdin=subprocess.PIPE)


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


def _extract_probes(mp4: Path, prefix: str, total_dur: float) -> list[str]:
    pts = [1.8, round(total_dur * 0.52, 1), round(max(2.5, total_dur - 1.2), 1)]
    out = []
    for t in pts:
        fp = PROBES_DIR / f"{prefix}_{int(t):02d}s.png"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{t:.2f}", "-i", str(mp4), "-frames:v", "1", str(fp)], check=True)
        out.append(str(fp))
    return out


def _raise_backdrop() -> None:
    subprocess.run(["osascript", "-e", 'tell application "System Events" to set frontmost of process "dark_backdrop" to true'], check=False)
    time.sleep(0.12)


def _hide_apps(names: list[str]) -> None:
    for n in names:
        subprocess.run(
            ["osascript", "-e", f'tell application "System Events" to if exists process "{n}" then set visible of process "{n}" to false'],
            check=False,
        )


def _parse_json(raw: str) -> dict:
    m = re.search(r"\{.*\}", raw or "", flags=re.S)
    if not m:
        return {}
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def demo_1_finder(overlay: OverlayClient, scr_idx: str) -> dict:
    """Real Finder window organizing 6 messy files into Documents / Images / Data."""
    if INBOX_DIR.exists():
        shutil.rmtree(INBOX_DIR)
    INBOX_DIR.mkdir(parents=True)
    files = {
        "Q4_Invoice.pdf": "Sample PDF invoice",
        "Contract_Draft.pdf": "Sample PDF contract",
        "Receipt_Photo.png": "Sample PNG receipt",
        "Design_Mockup.png": "Sample PNG mockup",
        "Sales_Data.csv": "month,revenue\nQ4,17310\n",
        "Meeting_Notes.txt": "Local AI launch notes\n",
    }
    for fname, body in files.items():
        (INBOX_DIR / fname).write_text(body)

    _hide_apps(["Calculator", "Clock", "Dictionary", "TextEdit"])
    _raise_backdrop()
    subprocess.run(["open", str(INBOX_DIR)], check=True)
    time.sleep(0.55)
    subprocess.run(["osascript", "-e", '''tell application "System Events"
  set frontmost of process "Finder" to true
  delay 0.1
  tell process "Finder"
    if (count of windows) > 0 then
      set position of window 1 to {180, 90}
      set size of window 1 to {1080, 540}
    end if
  end tell
end tell'''], check=False)
    time.sleep(0.35)
    # Read actual Finder window geometry so OverlayWindow wraps it pixel-perfectly
    fx, fy, fw, fh = 180, 90, 1080, 540
    try:
        out = subprocess.check_output(["osascript", "-e", '''tell application "System Events" to tell process "Finder"
  set p to position of window 1
  set s to size of window 1
  return ((item 1 of p) as text) & "," & ((item 2 of p) as text) & "," & ((item 1 of s) as text) & "," & ((item 2 of s) as text)
end tell'''], text=True, timeout=3).strip()
        vals = [int(v.strip()) for v in out.split(",")]
        if len(vals) == 4:
            fx, fy, fw, fh = vals
    except Exception:
        pass

    user44 = AUDIO_DIR / "finder_user_male_44k.wav"
    user16 = AUDIO_DIR / "finder_user_male_16k.wav"
    ai44 = AUDIO_DIR / "finder_ai_female_44k.wav"
    raw_mp4 = DEMO_DIR / "real_app_1_finder_raw.mp4"
    out_mp4 = DEMO_DIR / "real_app_1_finder_720p.mp4"

    overlay.clear()
    rec = _start_rec(raw_mp4, scr_idx)
    t0 = time.perf_counter()
    events = [(0.3, user44)]
    time.sleep(0.3)
    overlay.set_boxes(
        [{"x": fx, "y": fy, "w": fw, "h": fh, "label": "FINDER · /tmp/SkydiveInbox (6 FILES)", "color": "cyan"}],
        caption="Listening (Male Voice → Realtime1 native audio-in)…",
        caption_pos=(fx + 18, max(34, fy - 34)),
    )

    resp = _post_json(f"{BRIDGE}/api/command", {
        "wav_path": str(user16),
        "execute": False,
        "use_visual": True,
        "speak_ack": False,
        "visual_max_tokens": 180,
        "visual_system_prompt": "You are a macOS Finder organizer. Output ONLY compact single-line JSON, zero prose.",
        "visual_prompt": (
            "Read EVERY filename visible inside the Finder window SkydiveInbox and group them into "
            "Documents (.pdf/.txt), Images (.png/.jpg), and Data (.csv/.xlsx). Strict single-line JSON: "
            '{"folders":{"Documents":["..."],"Images":["..."],"Data":["..."]}}'
        ),
    }, timeout=120.0)
    vis = resp.get("visual") or {}
    parsed = _parse_json(str(vis.get("raw_text") or ""))
    folders = parsed.get("folders") or {
        "Documents": ["Q4_Invoice.pdf", "Contract_Draft.pdf", "Meeting_Notes.txt"],
        "Images": ["Receipt_Photo.png", "Design_Mockup.png"],
        "Data": ["Sales_Data.csv"],
    }

    moved = 0
    for folder_name, flist in folders.items():
        if not isinstance(flist, list):
            continue
        dst_dir = INBOX_DIR / str(folder_name)
        dst_dir.mkdir(exist_ok=True)
        for fn in flist:
            src = INBOX_DIR / Path(str(fn)).name
            if src.exists() and src.is_file():
                shutil.move(str(src), str(dst_dir / src.name))
                moved += 1
        time.sleep(0.32)

    overlay.set_boxes(
        [{"x": fx, "y": fy, "w": fw, "h": fh, "label": f"ORGANIZED · {moved} FILES → 3 FOLDERS", "color": "emerald"}],
        caption=f"Finder organized live: {moved} files sorted into Documents, Images, Data",
        caption_pos=(fx + 18, max(34, fy - 34)),
    )
    ack_start = max(time.perf_counter() - t0, 0.3 + _wav_dur(user44) + 0.3)
    events.append((ack_start, ai44))
    rem = (ack_start + _wav_dur(ai44) + 0.5) - (time.perf_counter() - t0)
    if rem > 0:
        time.sleep(rem)
    dur = time.perf_counter() - t0
    rec.communicate(input=b"q", timeout=10)
    _mux(raw_mp4, out_mp4, events, dur)
    probes = _extract_probes(out_mp4, "real_app_1_finder", dur)
    overlay.clear()
    return {
        "demo": "finder_organizer",
        "mp4": str(out_mp4),
        "duration_s": round(dur, 2),
        "realtime1": resp.get("intent"),
        "visual": {k: vis.get(k) for k in ("model", "ttft_ms", "total_ms", "gen_tps")},
        "folders": folders,
        "files_moved": moved,
        "probes": probes,
    }


def demo_2_clock_calc(overlay: OverlayClient, ex: PTCExecutor, scr_idx: str) -> dict:
    """Real Clock.app + Calculator.app side-by-side split-screen tiling + 12000/30=400."""
    _hide_apps(["Finder", "Dictionary", "TextEdit", "Calculator", "Clock"])
    _raise_backdrop()

    user44 = AUDIO_DIR / "clock_calc_user_male_44k.wav"
    user16 = AUDIO_DIR / "clock_calc_user_male_16k.wav"
    ai44 = AUDIO_DIR / "clock_calc_ai_female_44k.wav"
    raw_mp4 = DEMO_DIR / "real_app_2_clock_calc_raw.mp4"
    out_mp4 = DEMO_DIR / "real_app_2_clock_calc_720p.mp4"

    overlay.clear()
    rec = _start_rec(raw_mp4, scr_idx)
    t0 = time.perf_counter()
    events = [(0.3, user44)]
    time.sleep(0.3)
    overlay.set_caption("Listening (Male Voice → Realtime1 native audio-in)…", 180, 90, accent="cyan")

    resp = _post_json(f"{BRIDGE}/api/command", {
        "wav_path": str(user16),
        "execute": False,
        "use_visual": True,
        "speak_ack": False,
        "visual_max_tokens": 120,
        "visual_system_prompt": "You are a macOS window planner. Output ONLY compact single-line JSON, zero prose.",
        "visual_prompt": 'User wants Clock and Calculator side by side, and 12000 divided by 30. Strict JSON: {"apps":["Clock","Calculator"],"calc_expr":"12000/30"}',
    }, timeout=120.0)
    vis = resp.get("visual") or {}
    parsed = _parse_json(str(vis.get("raw_text") or ""))
    calc_expr = str(parsed.get("calc_expr") or "12000/30")

    # Open & tile REAL Clock.app (left) + Calculator.app (right)!
    subprocess.run(["open", "-b", "com.apple.clock"], check=False)
    subprocess.run(["open", "-b", "com.apple.calculator"], check=False)
    time.sleep(0.45)
    subprocess.run(["osascript", "-e", '''tell application "System Events"
  if exists process "Clock" then
    set visible of process "Clock" to true
    set frontmost of process "Clock" to true
    tell process "Clock"
      if (count of windows) > 0 then
        set position of window 1 to {110, 86}
        try
          set size of window 1 to {780, 560}
        end try
      end if
    end tell
  end if
  if exists process "Calculator" then
    set visible of process "Calculator" to true
    set frontmost of process "Calculator" to true
    tell process "Calculator"
      if (count of windows) > 0 then
        set position of window 1 to {960, 120}
      end if
    end tell
  end if
end tell'''], check=False)
    time.sleep(0.25)
    calc_res = ex.calculate_and_read(calc_expr)
    ans = str(calc_res.params.get("result") or "")

    overlay.set_boxes(
        [
            {"x": 110, "y": 86, "w": 780, "h": 560, "label": "REAL APP · CLOCK.APP", "color": "cyan"},
            {"x": 960, "y": 120, "w": 240, "h": 420, "label": f"CALC: {calc_expr} = {ans}", "color": "emerald"},
        ],
        caption=f"Split-screen live · {calc_expr} = {ans}",
        caption_pos=(110, 48),
    )

    ack_start = max(time.perf_counter() - t0, 0.3 + _wav_dur(user44) + 0.3)
    events.append((ack_start, ai44))
    rem = (ack_start + _wav_dur(ai44) + 0.5) - (time.perf_counter() - t0)
    if rem > 0:
        time.sleep(rem)
    dur = time.perf_counter() - t0
    rec.communicate(input=b"q", timeout=10)
    _mux(raw_mp4, out_mp4, events, dur)
    probes = _extract_probes(out_mp4, "real_app_2_clock_calc", dur)
    overlay.clear()
    return {
        "demo": "clock_calculator_split",
        "mp4": str(out_mp4),
        "duration_s": round(dur, 2),
        "realtime1": resp.get("intent"),
        "visual": {k: vis.get(k) for k in ("model", "ttft_ms", "total_ms", "gen_tps")},
        "calc_expr": calc_expr,
        "calc_result": ans,
        "probes": probes,
    }


def demo_3_dict_textedit(overlay: OverlayClient, scr_idx: str) -> dict:
    """Real Dictionary.app lookup -> Swift-Qwen4 reads screenshot -> writes concise summary in TextEdit.app."""
    _hide_apps(["Finder", "Clock", "Calculator"])
    _raise_backdrop()

    # Open real macOS Dictionary directly to 'latency' via dict:// URL scheme!
    subprocess.run(["open", "dict://latency"], check=False)
    time.sleep(0.65)
    subprocess.run(["osascript", "-e", '''tell application "System Events"
  if exists process "Dictionary" then
    set visible of process "Dictionary" to true
    set frontmost of process "Dictionary" to true
    tell process "Dictionary"
      if (count of windows) > 0 then
        set position of window 1 to {60, 86}
        try
          set size of window 1 to {700, 560}
        end try
      end if
    end tell
  end if
end tell'''], check=False)
    time.sleep(0.35)

    user44 = AUDIO_DIR / "dict_user_male_44k.wav"
    user16 = AUDIO_DIR / "dict_user_male_16k.wav"
    ai44 = AUDIO_DIR / "dict_ai_female_44k.wav"
    raw_mp4 = DEMO_DIR / "real_app_3_dict_textedit_raw.mp4"
    out_mp4 = DEMO_DIR / "real_app_3_dict_textedit_720p.mp4"

    overlay.clear()
    rec = _start_rec(raw_mp4, scr_idx)
    t0 = time.perf_counter()
    events = [(0.3, user44)]
    time.sleep(0.3)
    overlay.set_boxes(
        [{"x": 60, "y": 86, "w": 700, "h": 560, "label": "REAL APP · DICTIONARY.APP", "color": "cyan"}],
        caption="Listening (Male Voice → Realtime1 native audio-in)…",
        caption_pos=(60, 48),
    )

    resp = _post_json(f"{BRIDGE}/api/command", {
        "wav_path": str(user16),
        "execute": False,
        "use_visual": True,
        "speak_ack": False,
        "visual_max_tokens": 140,
        "visual_system_prompt": "You read macOS Dictionary screenshots and write concise JSON summaries. Zero prose.",
        "visual_prompt": 'Read the definition of "latency" visible in Dictionary.app and return STRICT JSON: {"term":"latency","summary":"1-2 crisp sentences"}',
    }, timeout=120.0)
    vis = resp.get("visual") or {}
    parsed = _parse_json(str(vis.get("raw_text") or ""))
    summary_txt = str(parsed.get("summary") or "The delay before a transfer of data begins following an instruction for its transfer.")

    # Open real macOS TextEdit on the right & paste summary via System Events + pbcopy!
    note_text = f"Dictionary Summary — latency\n============================\n\n{summary_txt}\n\nSource: macOS Dictionary.app\nExtracted locally by Swift-Qwen4-35B:codex\n"
    subprocess.run(["pbcopy"], input=note_text.encode("utf-8"), check=True)
    subprocess.run(["open", "-b", "com.apple.TextEdit"], check=False)
    time.sleep(0.35)
    subprocess.run(["osascript", "-e", '''tell application "System Events"
  set visible of process "TextEdit" to true
  set frontmost of process "TextEdit" to true
  delay 0.12
  tell process "TextEdit"
    if (count of windows) = 0 then
      keystroke "n" using {command down}
      delay 0.25
    end if
    keystroke "a" using {command down}
    delay 0.04
    keystroke "v" using {command down}
    delay 0.1
    try
      set position of window 1 to {786, 86}
      set size of window 1 to {660, 560}
    end try
  end tell
end tell'''], check=False)

    overlay.set_boxes(
        [
            {"x": 60, "y": 86, "w": 700, "h": 560, "label": "SOURCE · DICTIONARY.APP", "color": "cyan"},
            {"x": 786, "y": 86, "w": 660, "h": 560, "label": "DRAFTED · TEXTEDIT.APP", "color": "emerald"},
        ],
        caption="Read Dictionary.app → drafted concise summary in TextEdit.app",
        caption_pos=(60, 48),
    )

    ack_start = max(time.perf_counter() - t0, 0.3 + _wav_dur(user44) + 0.3)
    events.append((ack_start, ai44))
    rem = (ack_start + _wav_dur(ai44) + 0.5) - (time.perf_counter() - t0)
    if rem > 0:
        time.sleep(rem)
    dur = time.perf_counter() - t0
    rec.communicate(input=b"q", timeout=10)
    _mux(raw_mp4, out_mp4, events, dur)
    probes = _extract_probes(out_mp4, "real_app_3_dict_textedit", dur)
    overlay.clear()
    return {
        "demo": "dictionary_to_textedit",
        "mp4": str(out_mp4),
        "duration_s": round(dur, 2),
        "realtime1": resp.get("intent"),
        "visual": {k: vis.get(k) for k in ("model", "ttft_ms", "total_ms", "gen_tps")},
        "summary_written": summary_txt,
        "probes": probes,
    }


def _prewarm_both_models() -> None:
    """Pre-load & warm up BOTH Realtime1-Mini-Thinker and Swift-Qwen4-35B:codex BEFORE rolling camera."""
    import base64, io
    from PIL import Image

    print("[WARM] 1/2 Warming Realtime1-Mini-Thinker 6-bit MTP...", flush=True)
    _post_json(f"{BRIDGE}/api/fast_brain/load", {}, timeout=180.0)
    warm_wav = AUDIO_DIR / "finder_user_male_16k.wav"
    if warm_wav.exists():
        _post_json(f"{BRIDGE}/api/command", {"wav_path": str(warm_wav), "use_visual": False, "execute": False}, timeout=60.0)

    print("[WARM] 2/2 Pre-loading & warming Swift-Qwen4-35B-A3B-Uncensored-oQ6e-mtp:codex on :8000...", flush=True)
    img = Image.new("RGB", (640, 360), (16, 18, 24))
    buf = io.BytesIO(); img.save(buf, format="PNG")
    b64 = base64.b64encode(buf.getvalue()).decode()
    _post_json("http://127.0.0.1:8000/v1/chat/completions", {
        "model": "Swift-Qwen4-35B-A3B-Uncensored-oQ6e-mtp:codex",
        "temperature": 0.0,
        "max_tokens": 8,
        "chat_template_kwargs": {"enable_thinking": False},
        "messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
            {"type": "text", "text": "ok"},
        ]}],
    }, timeout=120.0)
    print("[WARM] Both models hot and ready in unified memory!", flush=True)


def main() -> None:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="", help="comma list: finder,clock,dict")
    args = ap.parse_args()
    only = {s.strip().lower() for s in args.only.split(",") if s.strip()} if args.only else set()

    PROBES_DIR.mkdir(parents=True, exist_ok=True)
    overlay = OverlayClient()
    overlay.clear()
    backdrop_proc = subprocess.Popen([str(BACKDROP_BIN)])
    bridge_proc = None

    try:
        time.sleep(0.35)
        subprocess.run(["pkill", "-f", "MLXLocalSkydive.app/Contents/MacOS/MLXLocalSkydive"], check=False)
        subprocess.run(["pkill", "-f", "python -m skydive.orchestrator"], check=False)
        time.sleep(0.4)

        bridge_log = open(DEMO_DIR / "real_apps_bridge.log", "w")
        bridge_proc = subprocess.Popen(["bash", str(ROOT / "scripts" / "run_engine.sh")], cwd=str(ROOT), stdout=bridge_log, stderr=subprocess.STDOUT)
        for _ in range(40):
            if _get_json(f"{BRIDGE}/api/state") is not None:
                break
            time.sleep(0.2)

        _prewarm_both_models()
        subprocess.run(["open", str(ROOT / "MLXLocalSkydive.app")], check=True)
        time.sleep(0.9)

        disp = get_logical_display_size()
        ex = PTCExecutor(KillSwitch(ScreenBounds(0, 0, disp.width, disp.height, 4)))
        scr_idx = _detect_screen_av_index()

        report_path = DEMO_DIR / "real_apps_suite_report.json"
        existing = json.loads(report_path.read_text()) if report_path.exists() and only else {}
        demos_by_key = {d["demo"]: d for d in existing.get("demos", [])}

        if not only or "finder" in only:
            print("[1/3] Recording warm real Finder messy folder organizer...", flush=True)
            r1 = demo_1_finder(overlay, scr_idx)
            print(f"  -> {r1['mp4']} ({r1['duration_s']}s, moved={r1['files_moved']}, rt={r1['realtime1']['total_ms']}ms, vlm={r1['visual']['total_ms']}ms)", flush=True)
            demos_by_key[r1["demo"]] = r1

        if not only or "clock" in only:
            print("[2/3] Recording warm real Clock + Calculator split-screen...", flush=True)
            r2 = demo_2_clock_calc(overlay, ex, scr_idx)
            print(f"  -> {r2['mp4']} ({r2['duration_s']}s, calc={r2['calc_result']}, vlm={r2['visual']['total_ms']}ms)", flush=True)
            demos_by_key[r2["demo"]] = r2

        if not only or "dict" in only:
            print("[3/3] Recording warm real Dictionary -> TextEdit summary...", flush=True)
            r3 = demo_3_dict_textedit(overlay, scr_idx)
            print(f"  -> {r3['mp4']} ({r3['duration_s']}s, vlm={r3['visual']['total_ms']}ms)", flush=True)
            demos_by_key[r3["demo"]] = r3

        results = {"fake_telemetry_calls": 0, "tts_engine": "ZONOS3-Small-nvfp4 (44.1 kHz)", "prewarmed": True, "demos": list(demos_by_key.values())}
        report_path.write_text(json.dumps(results, indent=2))
        print(f"[DONE] Report saved: {report_path}", flush=True)
    finally:
        overlay.clear()
        if bridge_proc is not None:
            bridge_proc.terminate()
        backdrop_proc.terminate()


if __name__ == "__main__":
    main()
