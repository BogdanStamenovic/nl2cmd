"""Config file (~/.config/nl2cmd/config.toml) and the paths derived from it."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, fields
from pathlib import Path

MODES = ("resident", "idle", "fresh")

DEFAULT_TEXT = """\
# nl2cmd configuration. Apply changes with: nl2cmd restart
# (ownbox update keeps this file; delete a line to get its default back.)

# How the model is kept in memory:
#   idle     - loaded on first use (or when a terminal opens), unloaded after idle_minutes
#   resident - loaded when the first terminal opens, stays until logout or `nl2cmd stop`
#   fresh    - loaded for each request and gone afterwards; nothing stays running
mode = "idle"
idle_minutes = 10

# Start loading the model in the background when an interactive zsh starts (idle/resident).
warm_on_shell_start = true

# zsh key sequence (bindkey syntax). ^X^G = Ctrl-X then Ctrl-G.
key = "^X^G"
# Bind the key even if something else already uses it.
force_key = false

# Port the client talks to. In idle mode the model server itself uses port + 1.
port = 18917
threads = 4
# Layers to offload to a GPU. The bundled llama.cpp build is CPU-only, so leave 0.
gpu_layers = 0

# Where the model file lives (about 510 MiB).
model_dir = "~/.local/share/nl2cmd/models"

# Check options against this machine's man pages; on an invented option, retry and warn.
flagcheck = true
max_attempts = 3
"""


@dataclass
class Config:
    mode: str = "idle"
    idle_minutes: int = 10
    warm_on_shell_start: bool = True
    key: str = "^X^G"
    force_key: bool = False
    port: int = 18917
    threads: int = 4
    gpu_layers: int = 0
    model_dir: str = "~/.local/share/nl2cmd/models"
    flagcheck: bool = True
    max_attempts: int = 3

    @property
    def model_path(self) -> Path:
        from .assets import MODEL

        return Path(os.path.expanduser(self.model_dir)) / MODEL.name

    @property
    def backend_port(self) -> int:
        return self.port + 1 if self.mode == "idle" else self.port


class ConfigError(Exception):
    pass


def config_dir() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "nl2cmd"


def data_dir() -> Path:
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "nl2cmd"


def config_path() -> Path:
    return Path(os.environ.get("NL2CMD_CONFIG") or config_dir() / "config.toml")


def load(path: Path | None = None) -> Config:
    path = path or config_path()
    cfg = Config()
    if not path.exists():
        return cfg
    try:
        raw = tomllib.loads(path.read_text())
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise ConfigError(f"{path}: {e}") from None
    known = {f.name: f for f in fields(Config)}
    for k, v in raw.items():
        if k not in known:
            # ignored, not fatal: a rollback to an older nl2cmd must still read a newer config
            import sys

            print(f"nl2cmd: {path}: ignoring unknown key '{k}'", file=sys.stderr)
            continue
        want = type(getattr(cfg, k))
        if want is int and isinstance(v, bool) or not isinstance(v, want):
            raise ConfigError(f"{path}: '{k}' must be {want.__name__}, got {v!r}")
        setattr(cfg, k, v)
    if cfg.mode not in MODES:
        raise ConfigError(f"{path}: mode must be one of {', '.join(MODES)}, got {cfg.mode!r}")
    return cfg


def ensure_file() -> tuple[Path, bool]:
    """Create the config with defaults if missing. Never overwrites. Returns (path, created)."""
    p = config_path()
    if p.exists():
        return p, False
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(DEFAULT_TEXT)
    return p, True


def set_value(key: str, value: str) -> None:
    """Set one key in place, keeping comments; appends the key if it is absent."""
    import re

    p, _ = ensure_file()
    text = p.read_text()
    line = f"{key} = {value}"
    new, n = re.subn(rf"(?m)^{re.escape(key)}\s*=.*$", line, text)
    if n == 0:
        new = text.rstrip("\n") + "\n" + line + "\n"
    p.write_text(new)
