"""Optional local voice acknowledgement via mlx-pocket-tts (`marius` voice).

Runs in a dedicated subprocess using `POCKET_TTS_PYTHON` (configured via `skydive.config`)
so it never collides with Realtime1 or VLM MLX threads.
"""
from __future__ import annotations

import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Optional

from .config import POCKET_TTS_PYTHON, POCKET_TTS_SRC_DIR, POCKET_TTS_VOICE


class PocketTTSAck:
    """Generates short English voice acknowledgements using local mlx-pocket-tts."""

    def __init__(self, voice: str = POCKET_TTS_VOICE, enabled: bool = True) -> None:
        self.voice = voice
        self.enabled = enabled and POCKET_TTS_PYTHON.exists() and POCKET_TTS_SRC_DIR.exists()
        self._lock = threading.Lock()
        self._play_proc: Optional[subprocess.Popen] = None

    def synthesize_wav(self, text: str, out_wav: Path, voice: Optional[str] = None) -> dict:
        """Render `text` to a 24 kHz mono WAV file via mlx-pocket-tts subprocess."""
        t0 = time.perf_counter()
        v = voice or self.voice
        if not self.enabled:
            raise RuntimeError("mlx-pocket-tts environment is not available.")
        code = (
            "import sys, wave, numpy as np\n"
            f"sys.path.insert(0, {str(POCKET_TTS_SRC_DIR)!r})\n"
            "from mlx_pocket_tts import load\n"
            "m = load()\n"
            f"st = m.get_state_for_audio_prompt({v!r})\n"
            f"chunks = [np.clip(np.asarray(c, dtype=np.float32).reshape(-1), -1.0, 1.0) for c in m.generate_audio_stream(st, {text!r})]\n"
            "pcm = (np.concatenate(chunks) * 32767.0).astype('<i2')\n"
            f"with wave.open({str(out_wav)!r}, 'wb') as wf:\n"
            "    wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(24000)\n"
            "    wf.writeframes(pcm.tobytes())\n"
            "print(len(pcm)/24000.0)\n"
        )
        proc = subprocess.run(
            [str(POCKET_TTS_PYTHON), "-c", code],
            capture_output=True,
            text=True,
            timeout=90,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"mlx-pocket-tts failed: {proc.stderr[-500:]}")
        dur_s = float(proc.stdout.strip().splitlines()[-1]) if proc.stdout.strip() else 0.0
        return {
            "wav": str(out_wav),
            "voice": v,
            "duration_s": round(dur_s, 3),
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }

    def stop_playback(self) -> None:
        with self._lock:
            if self._play_proc and self._play_proc.poll() is None:
                self._play_proc.terminate()
            self._play_proc = None

    def speak_async(self, text: str) -> None:
        if not self.enabled or not text.strip():
            return

        def _worker():
            tmp = Path(tempfile.mktemp(prefix="skydive_ack_", suffix=".wav"))
            try:
                self.synthesize_wav(text, tmp)
                with self._lock:
                    self._play_proc = subprocess.Popen(["afplay", str(tmp)])
                self._play_proc.wait()
            except Exception:
                pass
            finally:
                tmp.unlink(missing_ok=True)

        threading.Thread(target=_worker, daemon=True).start()
