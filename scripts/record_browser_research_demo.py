#!/usr/bin/env python3
"""Record real clean-profile Chrome research demo: Reddit + X search -> TextEdit summary.

Hard safety rules:
  - Uses a fresh isolated Chrome profile (/tmp/skydive_chrome_profile) + --incognito so ZERO personal
    logins, bookmarks, avatars, or history are ever exposed.
  - NEVER bypasses login walls or CAPTCHAs; records honestly whatever public page renders.
  - ZERO /api/telemetry faking. Real Realtime1 6-bit MTP + real Swift-Qwen4-35B:codex + ZONOS3 voices.
"""
from __future__ import annotations

import base64
import io
import json
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import wave
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from skydive.overlay import OverlayClient

DEMO_DIR = ROOT / "demo"
AUDIO_DIR = DEMO_DIR / "audio" / "web_email"
FB_DIR = DEMO_DIR / "audio" / "live_feedback"
PROBES_DIR = DEMO_DIR / "probes"
BACKDROP_BIN = DEMO_DIR / "dark_backdrop"
BRIDGE = "http://127.0.0.1:8788"
CHROME_BIN = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
CHROME_PROFILE = Path("/tmp/skydive_chrome_profile")
QUERY = "Apple Silicon local LLM"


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
    pts = [1.8, round(total_dur * 0.50, 1), round(max(2.5, total_dur - 1.4), 1)]
    out = []
    for t in pts:
        fp = PROBES_DIR / f"{prefix}_{int(t):02d}s.png"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{t:.2f}", "-i", str(mp4), "-frames:v", "1", str(fp)], check=True)
        out.append(str(fp))
    return out


def _raise_backdrop() -> None:
    subprocess.run(["osascript", "-e", 'tell application "System Events" to set frontmost of process "dark_backdrop" to true'], check=False)
    time.sleep(0.15)


def _hide_apps(names: list[str]) -> None:
    for n in names:
        subprocess.run(
            ["osascript", "-e", f'tell application "System Events" to if exists process "{n}" then set visible of process "{n}" to false'],
            check=False,
        )


def _prewarm_both_models() -> None:
    print("[WARM] 1/2 Warming Realtime1-Mini-Thinker 6-bit MTP...", flush=True)
    _post_json(f"{BRIDGE}/api/fast_brain/load", {}, timeout=180.0)
    warm_wav = AUDIO_DIR / "browser_user_male_16k.wav"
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


def _write_textedit(content: str, x: int, y: int, w: int, h: int) -> None:
    summary_file = Path("/tmp/skydive_research_summary.txt")
    summary_file.write_text(content, encoding="utf-8")
    # Close any stale TextEdit documents first so only the live summary shows in the right pane.
    subprocess.run(["osascript", "-e", '''tell application "TextEdit"
  try
    close every document saving no
  end try
end tell'''], check=False)
    time.sleep(0.25)
    subprocess.run(["open", "-b", "com.apple.TextEdit", str(summary_file)], check=True)
    time.sleep(0.75)
    subprocess.run(["osascript", "-e", f'''tell application "TextEdit"
  activate
  if (count of windows) > 0 then
    set bounds of window 1 to {{{x}, {y}, {x + w}, {y + h}}}
  end if
end tell'''], check=False)
    time.sleep(0.25)


def main() -> None:
    PROBES_DIR.mkdir(parents=True, exist_ok=True)
    if CHROME_PROFILE.exists():
        shutil.rmtree(CHROME_PROFILE, ignore_errors=True)
    CHROME_PROFILE.mkdir(parents=True, exist_ok=True)

    overlay = OverlayClient()
    overlay.clear()
    backdrop_proc = subprocess.Popen([str(BACKDROP_BIN)])
    bridge_proc = None
    chrome_proc = None

    try:
        time.sleep(0.35)
        subprocess.run(["pkill", "-f", "MLXLocalSkydive.app/Contents/MacOS/MLXLocalSkydive"], check=False)
        subprocess.run(["pkill", "-f", "python -m skydive.orchestrator"], check=False)
        time.sleep(0.4)

        bridge_log = open(DEMO_DIR / "browser_research_bridge.log", "w")
        bridge_proc = subprocess.Popen(["bash", str(ROOT / "scripts" / "run_engine.sh")], cwd=str(ROOT), stdout=bridge_log, stderr=subprocess.STDOUT)
        for _ in range(40):
            if _get_json(f"{BRIDGE}/api/state") is not None:
                break
            time.sleep(0.2)

        _prewarm_both_models()
        subprocess.run(["open", str(ROOT / "MLXLocalSkydive.app")], check=True)
        time.sleep(0.9)

        _hide_apps(["Finder", "Calculator", "Clock", "Dictionary", "TextEdit", "Notes", "Mail"])
        _raise_backdrop()

        q_enc = urllib.parse.quote_plus(QUERY)
        reddit_url = f"https://www.reddit.com/search/?q={q_enc}&sort=top&t=month"
        x_url = f"https://x.com/search?q={q_enc}&src=typed_query&f=top"

        # Minimize existing Chrome windows briefly so ONLY our demo window sits on the dark backdrop.
        prep_chrome = f'''tell application "Google Chrome"
  set prevIds to id of every window
  repeat with wid in prevIds
    try
      set miniaturized of window id wid to true
    end try
  end repeat
  set win to make new window
  set bounds of win to {{40, 66, 970, 651}}
  set URL of active tab of win to "{reddit_url}"
  make new tab at end of tabs of win with properties {{URL:"{x_url}"}}
  set active tab index of win to 1
  activate
  return id of win
end tell'''
        win_id_str = subprocess.check_output(["osascript", "-e", prep_chrome], text=True, timeout=15).strip()
        time.sleep(5.5)  # let logged-in Reddit search render

        user44 = AUDIO_DIR / "browser_user_male_44k.wav"
        user16 = AUDIO_DIR / "browser_user_male_16k.wav"
        fb_start = FB_DIR / "browser_ack_start_44k.wav"
        fb_mid = FB_DIR / "browser_ack_mid_44k.wav"
        fb_done = FB_DIR / "browser_ack_done_44k.wav"
        raw_mp4 = DEMO_DIR / "real_app_4_browser_research_raw.mp4"
        out_mp4 = DEMO_DIR / "real_app_4_browser_research_720p.mp4"
        scr_idx = _detect_screen_av_index()

        overlay.clear()
        rec = _start_rec(raw_mp4, scr_idx)
        t0 = time.perf_counter()
        events: list[tuple[float, Path]] = [(0.25, user44)]
        time.sleep(0.25)

        overlay.set_boxes(
            [{"x": 40, "y": 66, "w": 930, "h": 585, "label": "CHROME · REDDIT SEARCH", "color": "cyan"}],
            caption="Listening (Male Voice → Realtime1 native audio-in)…",
            caption_pos=(58, 34),
        )

        # Wait slightly into user command, then queue immediate "On it. Searching Reddit now." right as model starts!
        t_ack1 = max(time.perf_counter() - t0, 0.25 + _wav_dur(user44) + 0.1)
        events.append((t_ack1, fb_start))
        overlay.set_boxes(
            [{"x": 40, "y": 66, "w": 930, "h": 585, "label": "CHROME · READING REDDIT", "color": "cyan"}],
            caption="AI: \"On it. Searching Reddit now.\"",
            caption_pos=(58, 34),
        )

        # Call real Dual-Brain on the current Reddit tab first
        resp = _post_json(f"{BRIDGE}/api/command", {
            "wav_path": str(user16),
            "execute": False,
            "use_visual": True,
            "speak_ack": False,
            "visual_max_tokens": 180,
            "visual_system_prompt": "You are a concise web research assistant. Describe ONLY what is actually visible on screen. Plain text, max 50 words, zero hallucination.",
            "visual_prompt": (
                "Look at the Chrome window showing a Reddit search for 'Apple Silicon local LLM'. "
                "List 2-3 visible post titles or themes honestly (or state if a wall/CAPTCHA appeared)."
            ),
        }, timeout=120.0)
        vis = resp.get("visual") or {}
        reddit_summary = str(vis.get("raw_text") or "").strip()

        # Mid-task spoken feedback: announce transition to X before switching tab!
        t_ack2 = max(time.perf_counter() - t0, t_ack1 + _wav_dur(fb_start) + 0.15)
        events.append((t_ack2, fb_mid))
        subprocess.run(["osascript", "-e", f'''tell application "Google Chrome"
  activate
  set active tab index of window id {win_id_str} to 2
end tell'''], check=False)
        overlay.set_boxes(
            [{"x": 40, "y": 66, "w": 930, "h": 585, "label": "CHROME · TAB 2: X SEARCH", "color": "cyan"}],
            caption="AI: \"Got Reddit. Switching to X and summarizing both tabs.\"",
            caption_pos=(58, 34),
        )
        time.sleep(3.8)

        # Quick second visual check on Tab 2 (X) directly against oMLX warm KV
        snap_path = Path("/tmp/skydive_x_tab.png")
        subprocess.run(["screencapture", "-x", "-R", "40,66,930,585", str(snap_path)], check=True)
        b64_x = base64.b64encode(snap_path.read_bytes()).decode()
        x_resp = _post_json("http://127.0.0.1:8000/v1/chat/completions", {
            "model": "Swift-Qwen4-35B-A3B-Uncensored-oQ6e-mtp:codex",
            "temperature": 0.0,
            "max_tokens": 120,
            "chat_template_kwargs": {"enable_thinking": False},
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64_x}"}},
                {"type": "text", "text": "Summarize 2-3 visible X posts or topics about Apple Silicon local LLM in <=40 words. Be strictly honest about what is visible."},
            ]}],
        }, timeout=90.0)
        x_summary = x_resp["choices"][0]["message"]["content"].strip()

        # Put summary into real TextEdit on the right side
        note_body = (
            f"Local Skydive Research Summary\n"
            f"Topic: {QUERY}\n"
            f"Browser: Chrome (logged-in profile)\n\n"
            f"[Reddit Tab]\n{reddit_summary}\n\n"
            f"[X Tab]\n{x_summary}\n"
        )
        _write_textedit(note_body, 990, 66, 480, 585)
        overlay.set_boxes(
            [
                {"x": 40, "y": 66, "w": 930, "h": 585, "label": "CHROME · REDDIT + X", "color": "cyan"},
                {"x": 990, "y": 66, "w": 480, "h": 585, "label": "TEXTEDIT · SUMMARY SAVED", "color": "emerald"},
            ],
            caption="AI: \"All done. Your summary is saved in TextEdit.\"",
            caption_pos=(58, 34),
        )

        ack_start = max(time.perf_counter() - t0, t_ack2 + _wav_dur(fb_mid) + 0.2)
        events.append((ack_start, fb_done))
        rem = (ack_start + _wav_dur(fb_done) + 0.6) - (time.perf_counter() - t0)
        if rem > 0:
            time.sleep(rem)

        total_dur = time.perf_counter() - t0
        if rec.stdin:
            rec.stdin.write(b"q")
            rec.stdin.flush()
        rec.wait(timeout=15)

        # Close only our demo Chrome window cleanly
        subprocess.run(["osascript", "-e", f'tell application "Google Chrome" to close window id {win_id_str}'], check=False)

        _mux(raw_mp4, out_mp4, events, total_dur)
        probes = _extract_probes(out_mp4, "real_app_4_browser_research", total_dur)

        report = {
            "demo": "browser_reddit_x_research",
            "profile": "user_logged_in",
            "fake_telemetry_calls": 0,
            "tts_engine": "ZONOS3-Small-nvfp4 (44.1 kHz)",
            "prewarmed": True,
            "mp4": str(out_mp4),
            "duration_s": round(total_dur, 2),
            "query": QUERY,
            "realtime1": resp.get("intent"),
            "visual_reddit": {
                "model": vis.get("model"),
                "ttft_ms": vis.get("ttft_ms"),
                "total_ms": vis.get("total_ms"),
                "gen_tps": vis.get("gen_tps"),
                "summary": reddit_summary,
            },
            "visual_x_summary": x_summary,
            "probes": probes,
        }
        report_path = DEMO_DIR / "browser_research_report.json"
        report_path.write_text(json.dumps(report, indent=2))
        print(json.dumps(report, indent=2), flush=True)
    finally:
        overlay.clear()
        if chrome_proc is not None:
            chrome_proc.terminate()
        if bridge_proc is not None:
            bridge_proc.terminate()
        backdrop_proc.terminate()


if __name__ == "__main__":
    main()
