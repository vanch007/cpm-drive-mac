#!/usr/bin/env python3
"""Generate ultra-natural 44.1 kHz English voices via local ZONOS3-Small-nvfp4 (NO Pocket-TTS).

- User command  : MALE   (ref: higgs_male_voice.wav)
- AI reply      : FEMALE (ref: ref_en_62s_single_speaker.wav)
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "demo" / "audio"
ZONOS_PY = Path.home() / "bench_sandbox/zonos3-small-nvfp4/.venv/bin/python"
ZONOS_MODEL = "/Volumes/1T ssd/models/ZONOS3-Small-nvfp4"

MALE_REF = str(Path.home() / "mlx-tts-benchmarks/audio/higgs_male_voice.wav")
FEMALE_REF = str(Path.home() / "bench_sandbox/zonos3-small-nvfp4/deep_eval/ref_en_62s_single_speaker.wav")

USER_TEXT = "Audit Q4 spend, flag every over-budget vendor, and total the overrun in Calculator."
AI_TEXT = "Audit complete. Three vendors are over budget, totaling three thousand seven hundred forty dollars."


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    code = f"""
import json, time, wave
from pathlib import Path
import numpy as np
from mlx_audio.tts.utils import load_model

t0 = time.perf_counter()
model = load_model({ZONOS_MODEL!r})
load_s = time.perf_counter() - t0
sr = 44100
out_dir = Path({str(OUT_DIR)!r})

jobs = [
    ("zonos3_user_male_44k.wav", {USER_TEXT!r}, {MALE_REF!r}, 42),
    ("zonos3_ai_female_44k.wav", {AI_TEXT!r}, {FEMALE_REF!r}, 43),
]
results = []
for fname, text, ref_audio, seed in jobs:
    tc = time.perf_counter()
    chunks = []
    for res in model.generate(
        text=text,
        ref_audio=ref_audio,
        temperature=0.72,
        top_k=80,
        top_p=0.69,
        repetition_penalty=2.3,
        seed=seed,
    ):
        chunks.append(np.clip(np.asarray(res.audio, dtype=np.float32).reshape(-1), -1.0, 1.0))
    pcm = np.concatenate(chunks)
    wav_path = out_dir / fname
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(sr)
        wf.writeframes((pcm * 32767.0).astype("<i2").tobytes())
    results.append({{"file": str(wav_path), "dur_s": round(len(pcm)/sr, 2), "synth_s": round(time.perf_counter()-tc, 2), "sr": sr}})
print("ZONOS_META:" + json.dumps({{"load_s": round(load_s, 2), "results": results}}))
"""
    print("[ZONOS3] Generating realistic Male (user) + Female (AI) 44.1 kHz voices...", flush=True)
    proc = subprocess.run([str(ZONOS_PY), "-c", code], capture_output=True, text=True, timeout=240)
    if proc.returncode != 0:
        raise RuntimeError(f"ZONOS3 failed:\n{proc.stderr[-1200:]}")
    line = next((l[len("ZONOS_META:"):] for l in reversed(proc.stdout.splitlines()) if l.startswith("ZONOS_META:")), None)
    if not line:
        raise RuntimeError(f"Missing ZONOS_META:\n{proc.stdout[-600:]}\n{proc.stderr[-600:]}")
    meta = json.loads(line)
    # Resample male user command to exact 16 kHz mono s16 for Realtime1 native audio-in!
    src_m = OUT_DIR / "zonos3_user_male_44k.wav"
    dst_m16 = OUT_DIR / "zonos3_user_male_16k.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-i", str(src_m), "-ac", "1", "-ar", "16000", "-sample_fmt", "s16", str(dst_m16)],
        check=True,
    )
    meta["user_16k"] = str(dst_m16)
    (OUT_DIR / "zonos3_manifest.json").write_text(json.dumps(meta, indent=2))
    print(json.dumps(meta, indent=2), flush=True)


if __name__ == "__main__":
    main()
