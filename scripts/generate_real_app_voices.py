#!/usr/bin/env python3
"""Generate 3 pairs of studio-quality 44.1 kHz English voices via ZONOS3-Small-nvfp4 (1 load)."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "demo" / "audio" / "real_apps"
ZONOS_PY = Path.home() / "bench_sandbox/zonos3-small-nvfp4/.venv/bin/python"
ZONOS_MODEL = "/Volumes/1T ssd/models/ZONOS3-Small-nvfp4"

MALE_REF = str(Path.home() / "mlx-tts-benchmarks/audio/higgs_male_voice.wav")
FEMALE_REF = str(Path.home() / "bench_sandbox/zonos3-small-nvfp4/deep_eval/ref_en_62s_single_speaker.wav")

JOBS = [
    ("finder_user_male", "Organize this messy Finder folder into Documents, Images, and Data.", MALE_REF, 101),
    ("finder_ai_female", "Done. Six files sorted into Documents, Images, and Data.", FEMALE_REF, 102),
    ("clock_calc_user_male", "Open Clock and Calculator side by side, and divide twelve thousand by thirty.", MALE_REF, 103),
    ("clock_calc_ai_female", "Clock and Calculator are ready. Twelve thousand divided by thirty is four hundred.", FEMALE_REF, 104),
    ("dict_user_male", "Look up latency in Dictionary and save a short summary in TextEdit.", MALE_REF, 105),
    ("dict_ai_female", "Found latency in Dictionary and drafted a concise summary in TextEdit.", FEMALE_REF, 106),
]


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
jobs = {JOBS!r}
results = []
for name, text, ref_audio, seed in jobs:
    tc = time.perf_counter()
    chunks = [
        np.clip(np.asarray(res.audio, dtype=np.float32).reshape(-1), -1.0, 1.0)
        for res in model.generate(
            text=text, ref_audio=ref_audio,
            temperature=0.72, top_k=80, top_p=0.69, repetition_penalty=2.3, seed=seed,
        )
    ]
    pcm = np.concatenate(chunks)
    p = out_dir / f"{{name}}_44k.wav"
    with wave.open(str(p), "wb") as wf:
        wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(sr)
        wf.writeframes((pcm * 32767.0).astype("<i2").tobytes())
    results.append({{"name": name, "wav44": str(p), "dur_s": round(len(pcm)/sr, 2), "synth_s": round(time.perf_counter()-tc, 2)}})
print("ZONOS_BATCH:" + json.dumps({{"load_s": round(load_s, 2), "results": results}}))
"""
    print("[ZONOS3] Generating 6 voices (3 male commands + 3 female replies) in 1 load...", flush=True)
    proc = subprocess.run([str(ZONOS_PY), "-c", code], capture_output=True, text=True, timeout=300)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr[-1200:])
    line = next((l[len("ZONOS_BATCH:"):] for l in reversed(proc.stdout.splitlines()) if l.startswith("ZONOS_BATCH:")), None)
    if not line:
        raise RuntimeError(f"Missing ZONOS_BATCH:\n{proc.stdout[-500:]}\n{proc.stderr[-500:]}")
    meta = json.loads(line)
    # Resample male user commands to 16 kHz mono s16 for Realtime1 native audio-in!
    for item in meta["results"]:
        if "user_male" in item["name"]:
            dst16 = OUT_DIR / f"{item['name']}_16k.wav"
            subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-i", item["wav44"], "-ac", "1", "-ar", "16000", "-sample_fmt", "s16", str(dst16)],
                check=True,
            )
            item["wav16"] = str(dst16)
    (OUT_DIR / "manifest.json").write_text(json.dumps(meta, indent=2))
    print(json.dumps(meta, indent=2), flush=True)


if __name__ == "__main__":
    main()
