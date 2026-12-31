#!/usr/bin/env python3
"""Generate crisp English voice command & ack WAVs locally using mlx-pocket-tts (marius)."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "demo" / "audio"
POCKET_PY = Path.home() / "projects/01-mlx-ports/mlx-pocket-tts/.venv/bin/python"
POCKET_SRC = Path.home() / "projects/01-mlx-ports/mlx-pocket-tts/src"

CLIPS = [
    ("cmd_calc_notes", "Open Notes and Calculator side by side, compute forty-seven times sixteen, and write the result in Notes."),
    ("cmd_correction", "Open Calculator... wait, no, open Notes instead."),
    ("ack_done", "Done. Forty-seven times sixteen is seven fifty-two, saved to Notes."),
    ("ack_bargein", "Got it. Switching from Calculator to Notes."),
    ("ack_boot", "MLX Local Skydive online. Safe demo mode active."),
]


def synth_batch_with_pocket(out_dir: Path, voice: str = "marius") -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    code = f"""
import json, sys, time, wave
from pathlib import Path
import numpy as np
sys.path.insert(0, {str(POCKET_SRC)!r})
from mlx_pocket_tts import load

t0 = time.perf_counter()
model = load()
load_s = time.perf_counter() - t0
state = model.get_state_for_audio_prompt({voice!r})
out_dir = Path({str(out_dir)!r})
clips = {CLIPS!r}
meta = {{"engine": "mlx-pocket-tts", "voice": {voice!r}, "load_s": round(load_s, 2), "clips": []}}

for name, text in clips:
    tc = time.perf_counter()
    chunks = [np.clip(np.asarray(c, dtype=np.float32).reshape(-1), -1.0, 1.0) for c in model.generate_audio_stream(state, text)]
    pcm = np.concatenate(chunks)
    wav24 = out_dir / f"{{name}}_24k.wav"
    with wave.open(str(wav24), "wb") as wf:
        wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(24000)
        wf.writeframes((pcm * 32767.0).astype("<i2").tobytes())
    dur = len(pcm) / 24000.0
    ms = (time.perf_counter() - tc) * 1000
    meta["clips"].append({{"name": name, "text": text, "wav24": str(wav24), "duration_s": round(dur, 2), "synth_ms": round(ms, 1)}})
print("JSON_META:" + json.dumps(meta))
"""
    proc = subprocess.run([str(POCKET_PY), "-c", code], capture_output=True, text=True, timeout=180)
    if proc.returncode != 0:
        raise RuntimeError(f"Pocket-TTS failed:\n{proc.stderr[-800:]}")
    line = next((l[len("JSON_META:"):] for l in reversed(proc.stdout.splitlines()) if l.startswith("JSON_META:")), None)
    if not line:
        raise RuntimeError(f"Pocket-TTS produced no JSON_META:\n{proc.stdout[-500:]}\n{proc.stderr[-500:]}")
    meta = json.loads(line)
    # Also resample each clip to 16 kHz mono s16 for Realtime1 native audio-in!
    for item in meta["clips"]:
        src = Path(item["wav24"])
        dst16 = out_dir / f"{item['name']}_16k.wav"
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-i", str(src), "-ac", "1", "-ar", "16000", "-sample_fmt", "s16", str(dst16)],
            check=True,
        )
        item["wav16"] = str(dst16)
    (out_dir / "manifest.json").write_text(json.dumps(meta, indent=2))
    return meta


def main() -> None:
    if not POCKET_PY.exists():
        print("mlx-pocket-tts venv missing!", file=sys.stderr)
        sys.exit(1)
    # Handle any stray stderr/stdout lines cleanly.
    meta = synth_batch_with_pocket(OUT_DIR, voice="marius")
    print(f"[OK] Generated {len(meta['clips'])} clips via mlx-pocket-tts (marius) in {OUT_DIR}")
    for c in meta["clips"]:
        print(f"  - {c['name']}: {c['duration_s']}s (synth {c['synth_ms']}ms)")


if __name__ == "__main__":
    main()
