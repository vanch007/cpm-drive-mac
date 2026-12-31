#!/usr/bin/env python3
"""Generate concise mid-task progress voice feedback (ZONOS3-Small-nvfp4 44.1 kHz female) in 1 load."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "demo" / "audio" / "live_feedback"
ZONOS_PY = Path.home() / "bench_sandbox/zonos3-small-nvfp4/.venv/bin/python"
ZONOS_MODEL = "/Volumes/1T ssd/models/ZONOS3-Small-nvfp4"
FEMALE_REF = str(Path.home() / "bench_sandbox/zonos3-small-nvfp4/deep_eval/ref_en_62s_single_speaker.wav")

JOBS = [
    ("browser_ack_start", "On it. Searching Reddit now.", 301),
    ("browser_ack_mid", "Got Reddit. Switching to X and summarizing both tabs.", 302),
    ("browser_ack_done", "All done. Your summary is saved in TextEdit.", 303),
    ("mail_ack_start", "On it. Opening a new email and attaching your file.", 304),
    ("mail_ack_mid", "File attached. Double checking the recipient and subject.", 305),
    ("mail_ack_done", "Sent. Your email is on its way.", 306),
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
for name, text, seed in jobs:
    tc = time.perf_counter()
    chunks = [
        np.clip(np.asarray(res.audio, dtype=np.float32).reshape(-1), -1.0, 1.0)
        for res in model.generate(
            text=text, ref_audio={FEMALE_REF!r},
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
    print("[ZONOS3] Generating 6 live mid-task female feedback clips in 1 load...", flush=True)
    proc = subprocess.run([str(ZONOS_PY), "-c", code], capture_output=True, text=True, timeout=300)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr[-1200:])
    line = next((l[len("ZONOS_BATCH:"):] for l in reversed(proc.stdout.splitlines()) if l.startswith("ZONOS_BATCH:")), None)
    if not line:
        raise RuntimeError(f"Missing ZONOS_BATCH:\n{proc.stdout[-500:]}\n{proc.stderr[-500:]}")
    meta = json.loads(line)
    (OUT_DIR / "manifest.json").write_text(json.dumps(meta, indent=2))
    print(json.dumps(meta, indent=2), flush=True)


if __name__ == "__main__":
    main()
