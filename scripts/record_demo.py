#!/usr/bin/env python3
"""Record an uncut 15-25s 1280x720 H.264/AAC English Dark-Mode desktop demo video.

Captures the live macOS screen (`avfoundation` "Capture screen 0") showing:
  - Clean Dark Studio backdrop covering unrelated personal windows
  - Live Notes + Calculator (Dark Mode, Basic mode) tiled above the HUD
  - Native MLXLocalSkydive.app floating Dark-Mode HUD with real live telemetry
  - Real `oMLX Swift-Qwen4` visual call + live PTC batch (`47 * 16 = 752` -> Notes)
  - Live mid-sentence barge-in demo (`Calculator -> Notes`)
  - Synced English voice commands & pocket-tts (`marius`) acknowledgements

Also extracts probe frames to `demo/probes/` for visual inspection.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEMO_DIR = ROOT / "demo"
AUDIO_DIR = DEMO_DIR / "audio"
PROBES_DIR = DEMO_DIR / "probes"
RAW_MP4 = DEMO_DIR / "skydive_demo_raw.mp4"
OUT_MP4 = DEMO_DIR / "mlx_local_skydive_demo_720p.mp4"
BACKDROP_BIN = DEMO_DIR / "dark_backdrop"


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


def _ensure_backdrop_compiled() -> Path:
    src = ROOT / "hud" / "Sources" / "DarkBackdrop.swift"
    if not BACKDROP_BIN.exists() or BACKDROP_BIN.stat().st_mtime < src.stat().st_mtime:
        subprocess.run(["swiftc", str(src), "-o", str(BACKDROP_BIN), "-framework", "AppKit", "-O"], check=True)
    return BACKDROP_BIN


def _mux_audio_timeline(raw_video: Path, out_video: Path, events: list[tuple[float, Path]], total_dur_s: float) -> None:
    """Mux recorded uncut screen video with timestamped English voice WAVs into 1280x720 H.264/AAC."""
    inputs = ["-i", str(raw_video)]
    filters = []
    labels = []
    for idx, (ts_s, wav_path) in enumerate(events):
        inputs += ["-i", str(wav_path)]
        delay_ms = max(0, int(round(ts_s * 1000)))
        lbl = f"a{idx}"
        filters.append(f"[{idx+1}:a]aresample=48000,adelay={delay_ms}|{delay_ms},volume=1.0[{lbl}]")
        labels.append(f"[{lbl}]")
    mix = "".join(labels) + f"amix=inputs={len(labels)}:duration=longest:normalize=0,apad,atrim=0:{total_dur_s:.2f},alimiter=limit=0.95[aout]"
    filters.append(mix)
    filter_complex = ";".join(filters)

    cmd = [
        "ffmpeg", "-y", "-v", "error",
        *inputs,
        "-filter_complex", filter_complex,
        "-map", "0:v:0",
        "-map", "[aout]",
        "-t", f"{total_dur_s:.2f}",
        "-vf", "scale=1280:720:force_original_aspect_ratio=decrease,pad=1280:720:(ow-iw)/2:(oh-ih)/2:color=#090b11,format=yuv420p",
        "-c:v", "libx264", "-preset", "medium", "-crf", "20", "-r", "30",
        "-c:a", "aac", "-b:a", "192k", "-ac", "2", "-ar", "48000",
        "-movflags", "+faststart",
        str(out_video),
    ]
    subprocess.run(cmd, check=True)


def _extract_probe_frames(video: Path, times: list[float]) -> list[Path]:
    PROBES_DIR.mkdir(parents=True, exist_ok=True)
    out = []
    for t in times:
        fp = PROBES_DIR / f"demo_frame_{int(t):02d}s.png"
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-ss", f"{t:.2f}", "-i", str(video), "-frames:v", "1", str(fp)],
            check=True,
        )
        out.append(fp)
    return out


def _detect_screen_av_index() -> str:
    proc = subprocess.run(
        ["ffmpeg", "-f", "avfoundation", "-list_devices", "true", "-i", ""],
        capture_output=True, text=True,
    )
    for line in proc.stderr.splitlines():
        if "Capture screen 0" in line:
            import re
            m = re.search(r"\[(\d+)\]\s*Capture screen 0", line)
            if m:
                return m.group(1)
    return "2"


def main() -> None:
    DEMO_DIR.mkdir(parents=True, exist_ok=True)
    PROBES_DIR.mkdir(parents=True, exist_ok=True)

    # Ensure voice clips exist
    # Also keep TextEdit + Calculator cleanly positioned (note: backdrop sits at .normal, ordered front BEFORE TextEdit/Calculator)
    # Use a fresh temp copy of audio_calc matching TextEdit wording? Keep original cmd_calc clip!
    cmd_calc = AUDIO_DIR / "cmd_calc_notes_24k.wav"
    cmd_corr = AUDIO_DIR / "cmd_correction_24k.wav"
    ack_done = AUDIO_DIR / "ack_done_24k.wav"
    ack_barge = AUDIO_DIR / "ack_bargein_24k.wav"
    for p in (cmd_calc, cmd_corr, ack_done, ack_barge):
        if not p.exists():
            raise FileNotFoundError(f"Missing audio clip {p}; run scripts/generate_voice_samples.py first.")

    # Compile clean dark studio backdrop
    backdrop_bin = _ensure_backdrop_compiled()
    backdrop_proc = subprocess.Popen([str(backdrop_bin)])
    hud_proc = None
    rec_proc = None
    events: list[tuple[float, Path]] = []

    try:
        time.sleep(0.5)
        # Ensure clean fresh bridge (inherits Screen Recording permission from runner) + MLXLocalSkydive.app HUD
        subprocess.run(["pkill", "-f", "MLXLocalSkydive.app/Contents/MacOS/MLXLocalSkydive"], check=False)
        subprocess.run(["pkill", "-f", "python -m skydive.orchestrator"], check=False)
        time.sleep(0.6)
        bridge_log = open(DEMO_DIR / "bridge.log", "w")
        hud_proc = subprocess.Popen(
            ["bash", str(ROOT / "scripts" / "run_engine.sh")],
            cwd=str(ROOT),
            stdout=bridge_log,
            stderr=subprocess.STDOUT,
        )
        # Wait for local bridge :8788
        for _ in range(40):
            if _get_json("http://127.0.0.1:8788/api/state") is not None:
                break
            time.sleep(0.25)
        else:
            raise RuntimeError("MLXLocalSkydive bridge :8788 did not come online.")
        subprocess.run(["open", str(ROOT / "MLXLocalSkydive.app")], check=True)
        time.sleep(1.2)

        # Pre-tile windows cleanly before rolling camera so frame 0 looks studio-grade!
        _post_json("http://127.0.0.1:8788/api/reset", {})
        _post_json("http://127.0.0.1:8788/api/capture/probe", {})
        # Warm two visual calls on identical initial state so HUD starts showing real warm KV HIT telemetry
        _post_json(
            "http://127.0.0.1:8788/api/command",
            {"text": "Inspect the desktop and stand by.", "execute": False, "use_visual": True},
        )
        _post_json(
            "http://127.0.0.1:8788/api/command",
            {"text": "Inspect the desktop and stand by.", "execute": False, "use_visual": True},
        )

        # Move backdrop front right before TextEdit/Calculator so zero unrelated windows leak behind!
        # Also remove the pre-existing Calculator focus glitch by warming oMLX BEFORE launching TextEdit/Calc positioning.
        time.sleep(0.35)
        # Re-order DarkBackdrop directly under TextEdit & Calculator (above background apps)
        subprocess.run(["osascript", "-e", 'tell application "System Events" to set frontmost of process "dark_backdrop" to true'], check=False)
        time.sleep(0.25)
        # Open & tile clean blank TextEdit (Plain Text Dark Mode) + Calculator (Basic Dark Mode)
        subprocess.run(["open", "-b", "com.apple.TextEdit"], check=False)
        subprocess.run(["open", "-b", "com.apple.calculator"], check=False)
        time.sleep(0.45)
        # Switch this scratchpad window to Plain Text (automatically dark background in macOS Dark Mode)
        subprocess.run(["osascript", "-e", '''tell application "System Events"
  set frontmost of process "TextEdit" to true
  delay 0.1
  tell process "TextEdit"
    if (count of windows) = 0 then
      keystroke "n" using {command down}
      delay 0.25
    end if
    try
      click menu item "Make Plain Text" of menu "Format" of menu bar 1
      delay 0.1
      try
        click button "OK" of sheet 1 of window 1
        delay 0.1
      end try
    end try
    try
      -- Make text crisp and readable for 1280x720 video
      click menu item "Bigger" of menu "Font" of menu item "Font" of menu "Format" of menu bar 1
      click menu item "Bigger" of menu "Font" of menu item "Font" of menu "Format" of menu bar 1
      click menu item "Bigger" of menu "Font" of menu item "Font" of menu "Format" of menu bar 1
      click menu item "Bigger" of menu "Font" of menu item "Font" of menu "Format" of menu bar 1
      click menu item "Bigger" of menu "Font" of menu item "Font" of menu "Format" of menu bar 1
    end try
    try
      set position of window 1 to {36, 56}
      set size of window 1 to {820, 620}
    end try
  end tell
  try
    tell process "Calculator"
      set position of window 1 to {940, 120}
    end tell
  end try
end tell'''], check=False)
        # Also force clean English title inside TextEdit before rolling camera
        subprocess.run(["pbcopy"], input=b"MLXLocalSkydive - Waiting for voice command...\n\nSafe demo apps: TextEdit, Calculator, Freeform\n", check=False)
        subprocess.run(["osascript", "-e", 'tell application "System Events"\n  set frontmost of process "TextEdit" to true\n  delay 0.1\n  tell process "TextEdit"\n    keystroke "a" using {command down}\n    delay 0.04\n    keystroke "v" using {command down}\n  end tell\nend tell'], check=False)
        # Bring Calculator front alongside TextEdit cleanly above HUD (and over DarkBackdrop)
        subprocess.run(["osascript", "-e", 'tell application "System Events" to set frontmost of process "Calculator" to true'], check=False)
        time.sleep(0.25)

        # Start uncut screen recording!
        scr_idx = _detect_screen_av_index()
        rec_cmd = [
            "ffmpeg", "-y", "-v", "error",
            "-f", "avfoundation",
            "-framerate", "30",
            "-capture_cursor", "1",
            "-i", f"{scr_idx}:none",
            "-vf", "scale=1280:720:force_original_aspect_ratio=decrease,pad=1280:720:(ow-iw)/2:(oh-ih)/2:color=#090b11,format=yuv420p",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18",
            str(RAW_MP4),
        ]
        print(f"[REC] Starting uncut screen capture (avfoundation index {scr_idx})...", flush=True)
        rec_proc = subprocess.Popen(rec_cmd, stdin=subprocess.PIPE)
        t_start = time.perf_counter()

        def elapsed() -> float:
            return time.perf_counter() - t_start

        last_audio_end = 0.0

        def schedule_audio(wav: Path, min_gap_s: float = 0.15) -> None:
            nonlocal last_audio_end
            import wave
            with wave.open(str(wav), "rb") as wf:
                dur = wf.getnframes() / float(wf.getframerate())
            now = elapsed()
            start = max(now, last_audio_end + min_gap_s)
            events.append((start, wav))
            last_audio_end = start + dur

        # T+0.4s: Voice command #1 + live visual probe + live PTC split-screen calc->Notes!
        time.sleep(0.4)
        schedule_audio(cmd_calc, min_gap_s=0.0)
        time.sleep(1.0)
        # Live dHash screen diff probe (shows SKIP hit on unchanged left region)
        _post_json("http://127.0.0.1:8788/api/capture/probe", {})
        # Live split-screen PTC action: tile Notes + Calculator, Basic mode 47*16=752, write into Notes!
        _post_json("http://127.0.0.1:8788/api/demo", {"scenario": "calc_to_notes", "speak_ack": False})
        # Second visual read on the live updated screen (shows live TTFT/KV metrics updating in HUD!)
        _post_json(
            "http://127.0.0.1:8788/api/command",
            {"text": "Verify 47*16=752 is visible in Calculator and Notes.", "execute": False, "use_visual": True},
        )
        schedule_audio(ack_done, min_gap_s=0.2)
        wait1 = max(1.0, (last_audio_end + 0.35) - elapsed())
        time.sleep(wait1)

        # Mid-sentence voice correction / barge-in live showcase!
        schedule_audio(cmd_corr, min_gap_s=0.2)
        time.sleep(0.8)
        _post_json("http://127.0.0.1:8788/api/demo", {"scenario": "barge_in", "speak_ack": False})
        schedule_audio(ack_barge, min_gap_s=0.2)
        wait2 = max(1.2, (last_audio_end + 0.6) - elapsed())
        time.sleep(wait2)

        total_dur = min(24.9, max(16.0, elapsed()))
        print(f"[REC] Stopping uncut capture at {elapsed():.2f}s (target output {total_dur:.2f}s)...", flush=True)
        rec_proc.communicate(input=b"q", timeout=10)
        rec_proc = None

        # Mux crisp synced audio timeline -> final 1280x720 H.264/AAC MP4
        print(f"[MUX] Encoding {OUT_MP4} ({len(events)} synced audio tracks)...", flush=True)
        _mux_audio_timeline(RAW_MP4, OUT_MP4, events, total_dur)

        # Save metadata + extract probe frames for visual inspection
        probe_times = [2.0, round(total_dur * 0.35, 1), round(total_dur * 0.55, 1), round(total_dur * 0.78, 1), round(total_dur - 1.5, 1)]
        frames = _extract_probe_frames(OUT_MP4, probe_times)
        meta = {
            "output_mp4": str(OUT_MP4),
            "duration_s": round(total_dur, 2),
            "audio_events": [{"ts_s": round(t, 2), "clip": p.name} for t, p in events],
            "probe_frames": [str(f) for f in frames],
        }
        (DEMO_DIR / "demo_meta.json").write_text(json.dumps(meta, indent=2))
        print(f"[OK] Uncut demo ready: {OUT_MP4} ({OUT_MP4.stat().st_size / 1e6:.2f} MB)")
        print(f"[OK] Probe frames: {[f.name for f in frames]}")
    finally:
        if rec_proc is not None and rec_proc.poll() is None:
            rec_proc.terminate()
        backdrop_proc.terminate()
        try:
            backdrop_proc.wait(timeout=3)
        except Exception:
            backdrop_proc.kill()
        if hud_proc is not None:
            hud_proc.terminate()


if __name__ == "__main__":
    main()
