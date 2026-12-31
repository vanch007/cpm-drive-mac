"""Configuration and constants for MLXLocalSkydive.

Path resolution precedence (zero hardcoded usernames):
  1. Environment variables (SKYDIVE_*)
  2. Optional TOML config file (~/.skydive/config.toml)
  3. Portable home-relative defaults and PATH lookups
"""
from __future__ import annotations

import os
import shutil
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
HOME_DIR = Path.home()
SKYDIVE_DATA_DIR = Path(os.environ.get("SKYDIVE_DATA_DIR", str(HOME_DIR / ".skydive"))).expanduser()
CONFIG_TOML_PATH = Path(
    os.environ.get("SKYDIVE_CONFIG_TOML", str(SKYDIVE_DATA_DIR / "config.toml"))
).expanduser()


def _load_toml_config(path: Path = CONFIG_TOML_PATH) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        with path.open("rb") as fh:
            data = tomllib.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


_TOML = _load_toml_config()


def _cfg_str(env_key: str, toml_section: str, toml_key: str, default: str) -> str:
    env_val = os.environ.get(env_key)
    if env_val is not None and env_val != "":
        return env_val
    sec = _TOML.get(toml_section)
    if isinstance(sec, dict) and toml_key in sec and sec[toml_key] is not None:
        return str(sec[toml_key])
    return default


def _cfg_bool(env_key: str, toml_section: str, toml_key: str, default: bool) -> bool:
    env_val = os.environ.get(env_key)
    if env_val is not None and env_val != "":
        return env_val.strip().lower() in {"1", "true", "yes", "on"}
    sec = _TOML.get(toml_section)
    if isinstance(sec, dict) and toml_key in sec:
        return bool(sec[toml_key])
    return default


def _cfg_float(env_key: str, toml_section: str, toml_key: str, default: float) -> float:
    env_val = os.environ.get(env_key)
    if env_val is not None and env_val != "":
        return float(env_val)
    sec = _TOML.get(toml_section)
    if isinstance(sec, dict) and toml_key in sec:
        return float(sec[toml_key])
    return default


def _cfg_int(env_key: str, toml_section: str, toml_key: str, default: int) -> int:
    env_val = os.environ.get(env_key)
    if env_val is not None and env_val != "":
        return int(env_val)
    sec = _TOML.get(toml_section)
    if isinstance(sec, dict) and toml_key in sec:
        return int(sec[toml_key])
    return default


def _first_existing(candidates: list[Path], fallback: Path) -> Path:
    for cand in candidates:
        if cand.exists():
            return cand
    return fallback


# Optional legacy / auxiliary local sources (auto-discovered relative to $HOME, never required for core duplex)
REALTIME1_SRC_DIR = Path(
    _cfg_str("SKYDIVE_REALTIME1_DIR", "paths", "realtime1_dir", str(HOME_DIR / "projects" / "01-mlx-ports" / "realtime1-mlx"))
).expanduser()
OMLX_SRC_DIR = Path(
    _cfg_str("SKYDIVE_OMLX_SRC_DIR", "paths", "omlx_src_dir", str(HOME_DIR / "projects" / "04-upstream-clones" / "omlx-v41-main"))
).expanduser()
REALTIME1_MODEL_DIR = Path(
    _cfg_str(
        "SKYDIVE_REALTIME1_MODEL",
        "models",
        "realtime1_model",
        str(HOME_DIR / "models" / "Realtime1-Mini-Thinker-Uncensored-MLX-6bit-MTP"),
    )
).expanduser()
POCKET_TTS_DIR = Path(
    _cfg_str("SKYDIVE_POCKET_TTS_DIR", "paths", "pocket_tts_dir", str(HOME_DIR / "projects" / "01-mlx-ports" / "mlx-pocket-tts"))
).expanduser()
POCKET_TTS_PYTHON = Path(_cfg_str("SKYDIVE_POCKET_TTS_PYTHON", "paths", "pocket_tts_python", str(POCKET_TTS_DIR / ".venv" / "bin" / "python"))).expanduser()
POCKET_TTS_SRC_DIR = POCKET_TTS_DIR / "src"
POCKET_TTS_VOICE = _cfg_str("SKYDIVE_TTS_VOICE", "audio", "tts_voice", "marius")

BRIDGE_HOST = _cfg_str("SKYDIVE_HOST", "server", "host", "127.0.0.1")
BRIDGE_PORT = _cfg_int("SKYDIVE_PORT", "server", "port", 8798)

# Single-core MiniCPM-o 5.5 (Q4_K_M, resident Metal mode, fc_duplex ONLY)
_default_omni_dir = _first_existing(
    [
        HOME_DIR / "bench_sandbox" / "openbmb-minicpm-o-5_5",
        HOME_DIR / "models" / "openbmb-minicpm-o-5_5",
        SKYDIVE_DATA_DIR / "minicpm-o-5_5",
    ],
    HOME_DIR / "bench_sandbox" / "openbmb-minicpm-o-5_5",
)
MINICPM_SANDBOX_DIR = Path(
    _cfg_str("SKYDIVE_OMNI_DIR", "omni", "dir", str(_default_omni_dir))
).expanduser()
LLAMA_OMNI_CWD = MINICPM_SANDBOX_DIR / "llama.cpp-omni"
_which_omni = shutil.which("llama-omni-server")
_default_omni_bin = _first_existing(
    [
        LLAMA_OMNI_CWD / "build" / "bin" / "llama-omni-server",
        SKYDIVE_DATA_DIR / "bin" / "llama-omni-server",
        *([Path(_which_omni)] if _which_omni else []),
    ],
    LLAMA_OMNI_CWD / "build" / "bin" / "llama-omni-server",
)
LLAMA_OMNI_BIN = Path(
    _cfg_str("SKYDIVE_OMNI_BIN", "omni", "bin", str(_default_omni_bin))
).expanduser()
_default_omni_model = _first_existing(
    [
        MINICPM_SANDBOX_DIR / "models" / "MiniCPM-o-5_5-Q4_K_M.gguf",
        HOME_DIR / "models" / "MiniCPM-o-5_5-Q4_K_M.gguf",
        SKYDIVE_DATA_DIR / "models" / "MiniCPM-o-5_5-Q4_K_M.gguf",
    ],
    MINICPM_SANDBOX_DIR / "models" / "MiniCPM-o-5_5-Q4_K_M.gguf",
)
MINICPM_GGUF = Path(
    _cfg_str("SKYDIVE_OMNI_MODEL", "omni", "model", str(_default_omni_model))
).expanduser()
OMNI_HOST = _cfg_str("SKYDIVE_OMNI_HOST", "omni", "host", "127.0.0.1")
OMNI_PORT = _cfg_int("SKYDIVE_OMNI_PORT", "omni", "port", 19095)
OMNI_CTX_SIZE = _cfg_int("SKYDIVE_OMNI_CTX", "omni", "ctx_size", 32768)
OMNI_ENV_OVERRIDES: dict[str, str] = {
    "OMNI_TTS_RETRY_FIRST": "1",
    "OMNI_O5_WINDOW_MODE": "kv_surgery",
    "OMNI_O5_CONTEXT_MAX_TOKENS": "26000",
    "OMNI_O5_CONTEXT_LOW_TOKENS": "16000",
    "OMNI_O5_BATCH_UNITS": "8",
    "OMNI_O5_EAGER_PCM": "1",
    "OMNI_O5_AUDIO_GRACE_MS": "120",
    "OMNI_O5_REQUIRE_PROMPT_CACHE": "1",
}

# Optional background /computer-use driver (cua-driver)
_which_cua = shutil.which("cua-driver")
CUA_DRIVER_BIN = Path(
    _cfg_str(
        "SKYDIVE_CUA_BIN",
        "paths",
        "cua_bin",
        _cfg_str(
            "CUA_DRIVER_BIN",
            "paths",
            "cua_bin",
            _which_cua or str(HOME_DIR / ".local" / "bin" / "cua-driver"),
        ),
    )
).expanduser()

# 14 Password Managers & Credential Vaults — Privacy Curtain.
VAULT_APPS: set[str] = {
    "1password",
    "1password 7",
    "1password 8",
    "bitwarden",
    "vaultwarden",
    "lastpass",
    "dashlane",
    "nordpass",
    "keepassxc",
    "keepass",
    "keeper",
    "keeper password manager",
    "enpass",
    "roboform",
    "strongbox",
    "proton pass",
    "keychain access",
    "passwords",
    "icloud passwords",
}

VAULT_BUNDLE_IDS: set[str] = {
    "com.1password.1password",
    "com.agilebits.onepassword7",
    "com.bitwarden.desktop",
    "com.lastpass.LastPass",
    "com.dashlane.Dashlane",
    "com.nordpass.macos.NordPass",
    "org.keepassxc.keepassxc",
    "com.keepersecurity.passwordmanager",
    "in.sinew.Enpass-Desktop",
    "com.siber.roboform",
    "com.markmcguill.strongbox.mac",
    "me.proton.pass.electron",
    "com.apple.keychainaccess",
    "com.apple.Passwords",
}

VAULT_URL_KEYWORDS: tuple[str, ...] = (
    "passwords.google.com",
    "vault.bitwarden",
    "1password.com",
    "icloud.com/passwords",
    "lastpass.com/vault",
    "pass.proton.me",
    "dashlane.com",
    "nordpass.com",
    "keepersecurity.com",
)

# Tiered macOS app allowlists.
SAFE_DEMO_APPS: dict[str, str] = {
    "calculator": "Calculator",
    "dictionary": "Dictionary",
    "clock": "Clock",
    "notes": "Notes",
    "textedit": "TextEdit",
    "freeform": "Freeform",
    "google chrome": "Google Chrome",
    "chrome": "Google Chrome",
    "safari": "Safari",
    "finder": "Finder",
    "preview": "Preview",
}

TIER1_AUTO_APPS: set[str] = set(SAFE_DEMO_APPS.values())

TIER2_COMPOSE_APPS: dict[str, str] = {
    "mail": "Mail",
}

TIER3_CONFIRM_ACTIONS: set[str] = {
    "send_mail",
    "delete_file",
    "run_shell",
}

BLOCKED_SYSTEM_APPS: set[str] = {
    "terminal",
    "iterm",
    "iterm2",
    "system settings",
    "system preferences",
    "disk utility",
    "keychain access",
    "activity monitor",
    "passwords",
}

APP_ALIASES: dict[str, str] = {
    "微信": "WeChat",
    "weixin": "WeChat",
    "wechat": "WeChat",
    "飞书": "Lark",
    "feishu": "Lark",
    "lark": "Lark",
    "浏览器": "Google Chrome",
    "谷歌浏览器": "Google Chrome",
    "chrome": "Google Chrome",
    "google chrome": "Google Chrome",
    "safari": "Safari",
    "访达": "Finder",
    "finder": "Finder",
    "计算器": "Calculator",
    "calculator": "Calculator",
    "备忘录": "Notes",
    "notes": "Notes",
    "文本编辑": "TextEdit",
    "textedit": "TextEdit",
    "词典": "Dictionary",
    "dictionary": "Dictionary",
    "时钟": "Clock",
    "clock": "Clock",
    "日历": "Calendar",
    "calendar": "Calendar",
    "音乐": "Music",
    "music": "Music",
    "预览": "Preview",
    "preview": "Preview",
    "邮件": "Mail",
    "mail": "Mail",
    "无边记": "Freeform",
    "freeform": "Freeform",
}

APP_SEARCH_DIRS: tuple[Path, ...] = (
    Path("/Applications"),
    Path("/System/Applications"),
    Path("/System/Library/CoreServices"),
    HOME_DIR / "Applications",
)

SAFE_WORKSPACE_ROOTS: tuple[Path, ...] = (
    Path("/tmp"),
    Path("/private/tmp"),
    HOME_DIR / "Desktop",
    HOME_DIR / "Downloads",
    HOME_DIR / "Documents",
    PROJECT_ROOT,
)

SAFE_BUNDLE_IDS: dict[str, str] = {
    "Calculator": "com.apple.calculator",
    "Dictionary": "com.apple.Dictionary",
    "Clock": "com.apple.clock",
    "Notes": "com.apple.Notes",
    "TextEdit": "com.apple.TextEdit",
    "Freeform": "com.apple.freeform",
    "Google Chrome": "com.google.Chrome",
    "Safari": "com.apple.Safari",
    "Finder": "com.apple.finder",
    "Preview": "com.apple.Preview",
    "Mail": "com.apple.mail",
}

# Protected services that MLXLocalSkydive must never interfere with.
PROTECTED_PORTS = (8000, 8765, 8790)


@dataclass
class EngineConfig:
    """Runtime settings for the full-duplex desktop orchestrator."""

    core_mode: str = field(
        default_factory=lambda: _cfg_str("SKYDIVE_CORE_MODE", "engine", "core_mode", "minicpm_duplex")
    )
    omni_auto_start: bool = field(
        default_factory=lambda: _cfg_bool("SKYDIVE_OMNI_AUTO_START", "omni", "auto_start", True)
    )
    tool_cooldown_s: float = 8.0
    duplex_frame_max_width: int = 768
    duplex_frame_quality: int = 72
    frame_cache_ttl_s: float = 2.5
    idle_timeout_s: float = field(
        default_factory=lambda: _cfg_float("SKYDIVE_IDLE_TIMEOUT_S", "engine", "idle_timeout_s", 180.0)
    )
    barge_in_write_defer_s: float = 0.6
    visual_backend: str = field(
        default_factory=lambda: _cfg_str("SKYDIVE_VISUAL_BACKEND", "planner", "visual_backend", "auto")
    )
    oxil_base_url: str = field(
        default_factory=lambda: _cfg_str("SKYDIVE_OXIL_URL", "planner", "oxil_url", "http://127.0.0.1:8080")
    )
    oxil_model: str = field(
        default_factory=lambda: _cfg_str("SKYDIVE_OXIL_MODEL", "planner", "oxil_model", "Mistral-5-OXIL-Lite")
    )
    omlx_base_url: str = field(
        default_factory=lambda: _cfg_str("SKYDIVE_OMLX_URL", "planner", "omlx_url", "http://127.0.0.1:8000")
    )
    omlx_model: str = field(
        default_factory=lambda: _cfg_str(
            "SKYDIVE_OMLX_MODEL", "planner", "omlx_model", "Swift-Qwen4-35B-A3B-Uncensored-oQ6e-mtp:codex"
        )
    )
    omlx_asr_model: str = field(
        default_factory=lambda: _cfg_str(
            "SKYDIVE_OMLX_ASR_MODEL", "audio", "omlx_asr_model", "mlx-community--Qwen3-ASR-0.6B-8bit"
        )
    )
    planner_api_url: str = field(
        default_factory=lambda: _cfg_str("SKYDIVE_PLANNER_API_URL", "planner", "api_url", "")
    )
    planner_api_key: str = field(
        default_factory=lambda: _cfg_str("SKYDIVE_PLANNER_API_KEY", "planner", "api_key", "")
    )
    planner_model: str = field(
        default_factory=lambda: _cfg_str("SKYDIVE_PLANNER_MODEL", "planner", "model", "")
    )
    planner_max_steps: int = 6
    foreground_lean: bool = field(
        default_factory=lambda: _cfg_bool("SKYDIVE_FOREGROUND_LEAN", "engine", "foreground_lean", False)
    )
    quiet_skip_enabled: bool = field(
        default_factory=lambda: _cfg_bool("SKYDIVE_QUIET_SKIP", "audio", "quiet_skip", True)
    )
    quiet_skip_rms: float = field(
        default_factory=lambda: _cfg_float("SKYDIVE_QUIET_SKIP_RMS", "audio", "quiet_skip_rms", 0.0063)
    )
    quiet_heartbeat_s: float = field(
        default_factory=lambda: _cfg_float("SKYDIVE_QUIET_HEARTBEAT_S", "audio", "quiet_heartbeat_s", 8.0)
    )
    eco_mode: bool = field(
        default_factory=lambda: _cfg_bool("SKYDIVE_ECO_MODE", "eco", "enabled", False)
    )
    eco_idle_after_s: float = field(
        default_factory=lambda: _cfg_float("SKYDIVE_ECO_IDLE_S", "eco", "idle_after_s", 30.0)
    )
    eco_vision_interval_s: float = field(
        default_factory=lambda: _cfg_float("SKYDIVE_ECO_VISION_INTERVAL_S", "eco", "vision_interval_s", 5.0)
    )
    bus_max_parallel: int = field(
        default_factory=lambda: max(1, min(4, _cfg_int("SKYDIVE_BUS_MAX_PARALLEL", "engine", "bus_max_parallel", 2)))
    )
    mlx_vlm_model: str = field(
        default_factory=lambda: _cfg_str(
            "SKYDIVE_MLX_VLM_MODEL", "planner", "mlx_vlm_model", "mlx-community/Qwen2.5-VL-7B-Instruct-4bit"
        )
    )
    enable_tts_ack: bool = field(
        default_factory=lambda: _cfg_bool("SKYDIVE_TTS_ACK", "audio", "tts_ack", True)
    )
    tts_voice: str = POCKET_TTS_VOICE
    capture_max_width: int = 1280
    dhash_threshold: int = 0
    use_mtp: bool = True
    max_visual_tokens: int = 320
    request_timeout_s: float = 120.0
    screen_margin_px: int = 4
