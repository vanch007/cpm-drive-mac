#!/usr/bin/env python3
"""MLXLocalSkydive environment doctor — verifies minimal core & optional accelerators."""
from __future__ import annotations

import argparse
import importlib.util
import json
import platform
import shutil
import sys
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from skydive.config import (  # noqa: E402
    CONFIG_TOML_PATH,
    CUA_DRIVER_BIN,
    LLAMA_OMNI_BIN,
    MINICPM_GGUF,
    EngineConfig,
)
from skydive.permissions import check_macos_permissions  # noqa: E402


def _check_pkg(name: str) -> dict[str, Any]:
    ok = importlib.util.find_spec(name) is not None
    return {"ok": ok, "hint": "" if ok else f"pip install {name}"}


def _probe_omlx(base_url: str) -> dict[str, Any]:
    url = f"{base_url.rstrip('/')}/api/status"
    try:
        with urllib.request.urlopen(url, timeout=1.5) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        loaded = [m.get("id") for m in (data.get("loaded_models") or []) if isinstance(m, dict)]
        return {"ok": True, "url": base_url, "loaded_models": loaded}
    except Exception as exc:
        return {"ok": False, "url": base_url, "error": str(exc)}


def run_doctor() -> dict[str, Any]:
    cfg = EngineConfig()
    py_ok = sys.version_info >= (3, 11)
    core_pkgs = {pkg: _check_pkg(pkg) for pkg in ("fastapi", "uvicorn", "websockets", "PIL", "numpy")}
    optional_pkgs = {pkg: _check_pkg(pkg) for pkg in ("mlx", "httpx", "certifi")}
    ffmpeg_bin = shutil.which("ffmpeg")
    omni_bin_ok = LLAMA_OMNI_BIN.is_file()
    omni_model_ok = MINICPM_GGUF.is_file()
    cua_ok = CUA_DRIVER_BIN.is_file()
    coding_clis = [c for c in ("claude", "codex") if shutil.which(c)]
    omlx_probe = _probe_omlx(cfg.omlx_base_url)
    perms = check_macos_permissions()

    required_checks = [
        ("python>=3.11", py_ok, f"Python {platform.python_version()} (install Python 3.11+)"),
        ("llama-omni-server", omni_bin_ok, f"{LLAMA_OMNI_BIN} (build OpenBMB llama.cpp-omni or set SKYDIVE_OMNI_BIN)"),
        ("MiniCPM-o-5_5-Q4_K_M.gguf", omni_model_ok, f"{MINICPM_GGUF} (download from Hugging Face or set SKYDIVE_OMNI_MODEL)"),
        ("ffmpeg", bool(ffmpeg_bin), ffmpeg_bin or "brew install ffmpeg"),
    ]
    missing_core = [name for name, ok, _ in required_checks if not ok]
    missing_core += [k for k, v in core_pkgs.items() if not v["ok"]]

    return {
        "ok": len(missing_core) == 0,
        "platform": f"{platform.system()} {platform.mac_ver()[0]} ({platform.machine()})",
        "python": platform.python_version(),
        "config_toml": {"path": str(CONFIG_TOML_PATH), "exists": CONFIG_TOML_PATH.is_file()},
        "required": {
            "python_ok": py_ok,
            "packages": core_pkgs,
            "ffmpeg": {"ok": bool(ffmpeg_bin), "path": ffmpeg_bin or ""},
            "llama_omni_bin": {"ok": omni_bin_ok, "path": str(LLAMA_OMNI_BIN)},
            "minicpm_model": {"ok": omni_model_ok, "path": str(MINICPM_GGUF)},
        },
        "optional": {
            "packages": optional_pkgs,
            "omlx": omlx_probe,
            "cua_driver": {"ok": cua_ok, "path": str(CUA_DRIVER_BIN)},
            "coding_clis": coding_clis,
            "planner_api_configured": bool(cfg.planner_api_url),
        },
        "permissions": perms,
        "missing_core": missing_core,
        "next_steps": [
            hint for _, ok, hint in required_checks if not ok
        ] + [v["hint"] for v in core_pkgs.values() if not v["ok"]],
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Check MLXLocalSkydive runtime dependencies and permissions.")
    ap.add_argument("--json", action="store_true", help="Emit JSON output")
    args = ap.parse_args()

    rep = run_doctor()
    if args.json:
        print(json.dumps(rep, indent=2))
    else:
        status = "READY" if rep["ok"] else "MISSING CORE"
        print(f"MLXLocalSkydive Doctor — {status} ({rep['platform']}, Python {rep['python']})")
        print(f"  Config TOML : {rep['config_toml']['path']} ({'found' if rep['config_toml']['exists'] else 'optional, not present'})")
        print(f"  Core binary : {'OK' if rep['required']['llama_omni_bin']['ok'] else 'MISSING'}  {rep['required']['llama_omni_bin']['path']}")
        print(f"  Core model  : {'OK' if rep['required']['minicpm_model']['ok'] else 'MISSING'}  {rep['required']['minicpm_model']['path']}")
        print(f"  ffmpeg      : {'OK' if rep['required']['ffmpeg']['ok'] else 'MISSING'}  {rep['required']['ffmpeg']['path']}")
        print(f"  oMLX planner: {'OK' if rep['optional']['omlx']['ok'] else 'OFFLINE'}  {rep['optional']['omlx']['url']}")
        print(f"  cua-driver  : {'OK' if rep['optional']['cua_driver']['ok'] else 'MISSING'}  {rep['optional']['cua_driver']['path']}")
        print(f"  Coding CLIs : {rep['optional']['coding_clis'] or 'none'}")
        opt_missing = [k for k, v in (rep["optional"].get("packages") or {}).items() if not v["ok"]]
        if opt_missing:
            print(f"  Opt. pkgs   : missing {', '.join(opt_missing)} (not required for core duplex)")
        p = rep["permissions"]
        print(
            f"  Permissions : mic={p['microphone']['status']} "
            f"screen={p['screen_recording']['status']} ax={p['accessibility']['status']}"
        )
        if rep["next_steps"]:
            print("\nNext steps:")
            for s in rep["next_steps"]:
                print(f"  - {s}")
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
