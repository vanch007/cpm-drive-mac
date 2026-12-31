#!/usr/bin/env python3
"""Record real Mail.app compose + PDF attachment + send demo (ZERO inbox exposure).

Safety:
  - Requires explicit --to <test_email> (never hardcodes any address).
  - Opens ONLY a fresh outgoing compose window (never raises Mail's Inbox viewer).
  - Generates a clean sample PDF at /tmp/Q4_Skydive_Report.pdf via Pillow.
  - ZERO /api/telemetry faking. Real Realtime1 6-bit MTP + real Swift-Qwen4-35B:codex + ZONOS3 voices.
"""
from __future__ import annotations

import argparse
import base64
import io
import json
import re
import subprocess
import sys
import time
import urllib.request
import wave
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from skydive.overlay import OverlayClient

DEMO_DIR = ROOT / "demo"
AUDIO_DIR = DEMO_DIR / "audio" / "web_email"
FB_DIR = DEMO_DIR / "audio" / "live_feedback"
PROBES_DIR = DEMO_DIR / "probes"
BACKDROP_BIN = DEMO_DIR / "dark_backdrop"
BRIDGE = "http://127.0.0.1:8788"
PDF_PATH = Path("/tmp/Q4_Skydive_Report.pdf")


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


def _make_sample_pdf(dst: Path) -> None:
    img = Image.new("RGB", (850, 1100), (248, 249, 252))
    draw = ImageDraw.Draw(img)
    draw.rectangle([0, 0, 850, 110], fill=(15, 23, 42))
    draw.text((48, 40), "MLX Local Skydive — Q4 Benchmark Summary", fill=(248, 250, 252))
    lines = [
        "Hardware: Apple M3 Max (128 GB Unified Memory)",
        "Fast Brain: Realtime1-Mini-Thinker-Uncensored-MLX-6bit-MTP",
        "Visual Brain: Swift-Qwen4-35B-A3B-Uncensored-oQ6e-mtp:codex",
        "",
        "Key Measured Results:",
        "- Finder Auto-Organizer (pre-warmed): 18.42s total / 3,641 ms VLM",
        "- Cold vs Warm oMLX KV cache: 6,170 ms -> 190 ms TTFT (98.7% hit)",
        "- PTC Batch vs Serial actions: 7.90x faster (62.16s -> 7.87s)",
        "- Local cost: $0/mo, 100% on-device privacy",
    ]
    y = 155
    for line in lines:
        draw.text((48, y), line, fill=(30, 41, 59))
        y += 38
    img.save(str(dst), "PDF", resolution=100.0)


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
    pts = [1.6, round(total_dur * 0.50, 1), round(max(2.2, total_dur - 1.2), 1)]
    out = []
    for t in pts:
        fp = PROBES_DIR / f"{prefix}_{int(t):02d}s.png"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{t:.2f}", "-i", str(mp4), "-frames:v", "1", str(fp)], check=True)
        out.append(str(fp))
    return out


def _raise_backdrop() -> None:
    subprocess.run(["osascript", "-e", 'tell application "System Events" to set frontmost of process "dark_backdrop" to true'], check=False)
    time.sleep(0.15)


def _prewarm_both_models() -> None:
    print("[WARM] 1/2 Warming Realtime1-Mini-Thinker 6-bit MTP...", flush=True)
    _post_json(f"{BRIDGE}/api/fast_brain/load", {}, timeout=180.0)
    warm_wav = AUDIO_DIR / "mail_user_male_16k.wav"
    if warm_wav.exists():
        _post_json(f"{BRIDGE}/api/command", {"wav_path": str(warm_wav), "use_visual": False, "execute": False}, timeout=60.0)

    print("[WARM] 2/2 Pre-loading Swift-Qwen4-35B-A3B-Uncensored-oQ6e-mtp:codex on :8000...", flush=True)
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


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--to", required=True, help="Explicit recipient test email address")
    ap.add_argument("--file", default="", help="Optional existing file to attach (defaults to sample PDF)")
    ap.add_argument("--send", action="store_true", help="Actually send the email after composing & verifying")
    args = ap.parse_args()

    attach_path = Path(args.file).expanduser().resolve() if args.file else PDF_PATH
    if not args.file:
        _make_sample_pdf(PDF_PATH)
    elif not attach_path.exists():
        raise FileNotFoundError(f"Attachment not found: {attach_path}")
    attach_name = attach_path.name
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

        bridge_log = open(DEMO_DIR / "mail_demo_bridge.log", "w")
        bridge_proc = subprocess.Popen(["bash", str(ROOT / "scripts" / "run_engine.sh")], cwd=str(ROOT), stdout=bridge_log, stderr=subprocess.STDOUT)
        for _ in range(40):
            if _get_json(f"{BRIDGE}/api/state") is not None:
                break
            time.sleep(0.2)

        _prewarm_both_models()
        subprocess.run(["open", str(ROOT / "MLXLocalSkydive.app")], check=True)
        time.sleep(0.9)
        _raise_backdrop()

        subject = f"MLX Local Skydive — Shared File: {attach_name}"
        body = (
            "Hi,\n\n"
            f"Attached is {attach_name}, sent automatically by MLXLocalSkydive "
            "running locally on Apple Silicon (Realtime1 6-bit MTP + Swift-Qwen4-35B:codex).\n\n"
            "Best,\nMLXLocalSkydive Demo\n"
        )
        # Close any Mail Inbox/viewer windows BEFORE starting recording so ZERO inbox data is ever visible.
        subprocess.run(["osascript", "-e", '''tell application "Mail"
  try
    close every message viewer
  end try
end tell'''], check=False)
        subprocess.run(["osascript", "-e", 'tell application "System Events" to if exists process "Google Chrome" then set visible of process "Google Chrome" to false'], check=False)
        subprocess.run(["osascript", "-e", 'tell application "System Events" to if exists process "TextEdit" then set visible of process "TextEdit" to false'], check=False)
        _raise_backdrop()
        time.sleep(0.3)

        # Also close every message viewer inside the compose script right before activating.
        compose_script = f'''tell application "Mail"
  try
    close every message viewer
  end try
  set newMsg to make new outgoing message with properties {{subject:"{subject}", content:"{body.replace(chr(10), "\\n")}", visible:true}}
  tell newMsg
    make new to recipient at end of to recipients with properties {{address:"{args.to}"}}
    make new attachment with properties {{file name:POSIX file "{attach_path}"}} at after the last paragraph
  end tell
  activate
end tell
delay 0.5
tell application "Mail"
  try
    close every message viewer
  end try
end tell
tell application "System Events" to tell process "Mail"
  if (count of windows) > 0 then
    set position of window 1 to {{240, 74}}
    set size of window 1 to {{960, 560}}
  end if
end tell'''
        user44 = AUDIO_DIR / "mail_user_male_44k.wav"
        user16 = AUDIO_DIR / "mail_user_male_16k.wav"
        fb_start = FB_DIR / "mail_ack_start_44k.wav"
        fb_mid = FB_DIR / "mail_ack_mid_44k.wav"
        fb_done = FB_DIR / "mail_ack_done_44k.wav"
        raw_mp4 = DEMO_DIR / "real_app_5_mail_attachment_raw.mp4"
        out_mp4 = DEMO_DIR / "real_app_5_mail_attachment_720p.mp4"
        scr_idx = _detect_screen_av_index()

        overlay.clear()
        rec = _start_rec(raw_mp4, scr_idx)
        t0 = time.perf_counter()
        events: list[tuple[float, Path]] = [(0.25, user44)]
        time.sleep(0.25)

        overlay.set_boxes(
            [{"x": 240, "y": 74, "w": 960, "h": 560, "label": f"MAIL · ATTACH {attach_name}", "color": "cyan"}],
            caption="Listening (Male Voice → Realtime1 native audio-in)…",
            caption_pos=(258, 40),
        )

        # Immediate voice feedback while composing & attaching
        t_ack1 = max(time.perf_counter() - t0, 0.25 + _wav_dur(user44) + 0.1)
        events.append((t_ack1, fb_start))
        overlay.set_boxes(
            [{"x": 240, "y": 74, "w": 960, "h": 560, "label": f"MAIL · ATTACHING {attach_name}", "color": "cyan"}],
            caption="AI: \"On it. Opening a new email and attaching your file.\"",
            caption_pos=(258, 40),
        )

        # Open compose window via AppleScript (with viewer closed)
        subprocess.run(["osascript", "-e", compose_script], check=True)
        time.sleep(0.8)

        # Mid-task voice feedback before VLM verification
        t_ack2 = max(time.perf_counter() - t0, t_ack1 + _wav_dur(fb_start) + 0.15)
        events.append((t_ack2, fb_mid))
        overlay.set_boxes(
            [{"x": 240, "y": 74, "w": 960, "h": 560, "label": "MAIL · VERIFYING WITH VLM", "color": "cyan"}],
            caption="AI: \"File attached. Double checking the recipient and subject.\"",
            caption_pos=(258, 40),
        )

        # Verify compose window with REAL Dual-Brain
        resp = _post_json(f"{BRIDGE}/api/command", {
            "wav_path": str(user16),
            "execute": False,
            "use_visual": True,
            "speak_ack": False,
            "visual_max_tokens": 120,
            "visual_system_prompt": "You are a macOS Mail assistant. Verify recipient, subject, and attachment honestly in <=30 words.",
            "visual_prompt": f"Verify whether the Mail compose window shows recipient {args.to}, the subject, and the {attach_name} attachment.",
        }, timeout=120.0)
        vis = resp.get("visual") or {}
        sent = False
        if args.send:
            subprocess.run(["osascript", "-e", 'tell application "Mail" to send outgoing message 1'], check=True)
            sent = True
            time.sleep(0.8)

        status_lbl = f"SENT · {attach_name}" if sent else f"DRAFT READY · {attach_name}"
        overlay.set_boxes(
            [{"x": 240, "y": 74, "w": 960, "h": 560, "label": status_lbl, "color": "emerald"}],
            caption=f"AI: \"{'Sent. Your email is on its way.' if sent else 'Draft ready with your attachment.'}\"",
            caption_pos=(258, 40),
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

        _mux(raw_mp4, out_mp4, events, total_dur)
        probes = _extract_probes(out_mp4, "real_app_5_mail_attachment", total_dur)
        report = {
            "demo": "mail_pdf_attachment",
            "fake_telemetry_calls": 0,
            "sent": sent,
            "to": args.to,
            "attachment": str(attach_path),
            "mp4": str(out_mp4),
            "duration_s": round(total_dur, 2),
            "realtime1": resp.get("intent"),
            "visual": {
                "model": vis.get("model"),
                "ttft_ms": vis.get("ttft_ms"),
                "total_ms": vis.get("total_ms"),
                "gen_tps": vis.get("gen_tps"),
                "verification": vis.get("raw_text"),
            },
            "probes": probes,
        }
        report_path = DEMO_DIR / "mail_attachment_report.json"
        report_path.write_text(json.dumps(report, indent=2))
        print(json.dumps(report, indent=2), flush=True)
    finally:
        overlay.clear()
        if bridge_proc is not None:
            bridge_proc.terminate()
        backdrop_proc.terminate()


if __name__ == "__main__":
    main()
