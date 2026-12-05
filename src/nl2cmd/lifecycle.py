"""Install, update, remove; systemd --user units per load mode; the zsh integration."""

from __future__ import annotations

import hashlib
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.request
from collections.abc import Callable
from pathlib import Path

from . import config as C
from .assets import LLAMA_CPP, LLAMA_CPP_TAG, MODEL, Asset
from .backend import llama_server_bin, runtime_dir, server_argv

Log = Callable[[str], None]
UNITS = ("nl2cmd.socket", "nl2cmd-proxy.service", "nl2cmd-llama.service")
ZSHRC_MARK = "# nl2cmd-managed: remove with `ownbox uninstall nl2cmd`"


class SetupError(Exception):
    pass


def unit_dir() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd" / "user"


def zshrc_path() -> Path:
    return Path(os.environ.get("ZDOTDIR") or Path.home()) / ".zshrc"


def shell_file() -> Path:
    return C.data_dir() / "nl2cmd.zsh"


def checkout() -> Path:
    return Path(__file__).resolve().parents[2]


def python_bin() -> str:
    return sys.executable


# ------------------------------------------------------------------ downloads
def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _fetch(asset: Asset, dest: Path, log: Log, local: str | None = None) -> None:
    """Download (or copy from `local`) into dest, verifying the pinned sha256. Atomic."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    if local:
        log(f"copying {local} -> {dest}")
        shutil.copyfile(local, tmp)
    else:
        log(f"downloading {asset.url} ({asset.size / 2**20:.0f} MiB)")
        last = 0.0
        with urllib.request.urlopen(asset.url, timeout=60) as r, open(tmp, "wb") as f:
            got = 0
            while chunk := r.read(1 << 20):
                f.write(chunk)
                got += len(chunk)
                if sys.stderr.isatty() and time.monotonic() - last > 0.5:
                    last = time.monotonic()
                    print(f"\r  {got / 2**20:.0f} / {asset.size / 2**20:.0f} MiB", end="",
                          file=sys.stderr)
        if sys.stderr.isatty():
            print(file=sys.stderr)
    sha = _sha256(tmp)
    if sha != asset.sha256:
        tmp.unlink(missing_ok=True)
        raise SetupError(f"{asset.name}: sha256 mismatch (got {sha}, pinned {asset.sha256})")
    tmp.replace(dest)


def _stamp_ok(path: Path, sha: str) -> bool:
    """A sidecar stamp avoids re-hashing a 500 MiB file on every update."""
    st = path.with_name(path.name + ".sha256")
    if not path.exists() or not st.exists():
        return False
    want = f"{sha} {path.stat().st_size} {int(path.stat().st_mtime)}"
    return st.read_text().strip() == want


def _write_stamp(path: Path, sha: str) -> None:
    st = path.with_name(path.name + ".sha256")
    st.write_text(f"{sha} {path.stat().st_size} {int(path.stat().st_mtime)}\n")


# ------------------------------------------------------------------ runtime (llama.cpp)
def _runtime_works(binary: Path) -> bool:
    try:
        r = subprocess.run([str(binary), "--version"], capture_output=True, text=True, timeout=30)
        return "version" in (r.stdout + r.stderr)
    except (OSError, subprocess.TimeoutExpired):
        return False


def ensure_runtime(log: Log) -> Path:
    binary = llama_server_bin()
    if binary.exists() and _runtime_works(binary):
        log(f"llama.cpp {LLAMA_CPP_TAG}: present")
        return binary
    target = binary.parent
    rt = runtime_dir()
    rt.mkdir(parents=True, exist_ok=True)
    asset = LLAMA_CPP.get(platform.machine())
    if asset and platform.system() == "Linux":
        tgz = rt / (asset.name + ".tar.gz")
        try:
            _fetch(asset, tgz, log)
            if target.exists():
                shutil.rmtree(target)
            with tarfile.open(tgz) as t:
                t.extractall(rt, filter="data")
            tgz.unlink()
            if _runtime_works(binary):
                log(f"llama.cpp {LLAMA_CPP_TAG}: installed prebuilt build to {target}")
                return binary
            log("prebuilt llama-server does not run here; building from source instead")
        except (OSError, SetupError, tarfile.TarError) as e:
            log(f"prebuilt llama.cpp failed ({e}); building from source instead")
    return _build_runtime(target, log)


def _build_runtime(target: Path, log: Log) -> Path:
    missing = [t for t in ("git", "cmake", "c++") if not shutil.which(t)]
    if missing:
        raise SetupError(f"cannot build llama.cpp: missing {', '.join(missing)}")
    src = runtime_dir() / f"src-{LLAMA_CPP_TAG}"
    if not src.exists():
        subprocess.run(["git", "clone", "--depth", "1", "--branch", LLAMA_CPP_TAG,
                        "https://github.com/ggml-org/llama.cpp", str(src)], check=True)
    build = src / "build"
    subprocess.run(["cmake", "-S", str(src), "-B", str(build), "-DCMAKE_BUILD_TYPE=Release",
                    "-DLLAMA_CURL=OFF", "-DLLAMA_BUILD_TESTS=OFF", "-DLLAMA_BUILD_EXAMPLES=OFF",
                    "-DBUILD_SHARED_LIBS=OFF"], check=True)
    subprocess.run(["cmake", "--build", str(build), "--target", "llama-server", "-j",
                    str(os.cpu_count() or 4)], check=True)
    target.mkdir(parents=True, exist_ok=True)
    shutil.copy2(build / "bin" / "llama-server", target / "llama-server")
    shutil.rmtree(src)
    if not _runtime_works(target / "llama-server"):
        raise SetupError("built llama-server does not run")
    log(f"llama.cpp {LLAMA_CPP_TAG}: built from source into {target}")
    return target / "llama-server"


def prune_runtimes(log: Log) -> None:
    for d in runtime_dir().glob("llama-b*"):
        if d.is_dir() and d.name != f"llama-{LLAMA_CPP_TAG}":
            shutil.rmtree(d)
            log(f"removed old runtime {d}")


# ------------------------------------------------------------------ model
def ensure_model(cfg: C.Config, log: Log) -> Path:
    path = cfg.model_path
    if _stamp_ok(path, MODEL.sha256):
        log(f"model {MODEL.name}: present in {path.parent}")
        return path
    if path.exists() and _sha256(path) == MODEL.sha256:
        _write_stamp(path, MODEL.sha256)
        log(f"model {MODEL.name}: present (verified) in {path.parent}")
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(path.parent).free
    if free < MODEL.size + 200 * 2**20:
        raise SetupError(f"model_dir {path.parent} has {free / 2**20:.0f} MiB free, needs "
                         f"{(MODEL.size + 200 * 2**20) / 2**20:.0f}; set model_dir in {C.config_path()}")
    _fetch(MODEL, path, log, local=os.environ.get("NL2CMD_MODEL_FILE"))
    _write_stamp(path, MODEL.sha256)
    log(f"model {MODEL.name}: installed in {path.parent}")
    return path


def prune_models(cfg: C.Config, log: Log) -> None:
    """Only files nl2cmd itself names planner-*.gguf are ever deleted."""
    for f in cfg.model_path.parent.glob("planner-*.gguf"):
        if f.name != MODEL.name:
            f.unlink()
            f.with_name(f.name + ".sha256").unlink(missing_ok=True)
            log(f"removed old model {f}")


# ------------------------------------------------------------------ systemd units
def _systemctl(*args: str, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True,
                          check=check)


def have_user_systemd() -> bool:
    if not shutil.which("systemctl"):
        return False
    return _systemctl("show-environment").returncode == 0


def proxyd() -> str | None:
    for p in ("/usr/lib/systemd/systemd-socket-proxyd", "/lib/systemd/systemd-socket-proxyd"):
        if os.access(p, os.X_OK):
            return p
    return None


def render_units(cfg: C.Config) -> dict[str, str]:
    if cfg.mode == "fresh":
        return {}
    argv = " ".join(server_argv(cfg, cfg.backend_port))
    wait = f"{python_bin()} -m nl2cmd wait-ready --port {cfg.backend_port} --timeout 120"
    llama = f"""[Unit]
Description=nl2cmd model server (llama-server, {cfg.mode} mode)
# Rapid stop/start (nl2cmd restart, idle unload followed by a keypress) must never lock the
# unit out; a broken model is still contained by the socket's own trigger limit.
StartLimitIntervalSec=0
{"StopWhenUnneeded=yes" if cfg.mode == "idle" else ""}

[Service]
ExecStart={argv}
ExecStartPost={wait}
Restart=on-failure
RestartSec=2
"""
    units = {"nl2cmd-llama.service": llama}
    if cfg.mode == "idle":
        px = proxyd()
        if not px:
            raise SetupError("idle mode needs systemd-socket-proxyd, not found; use mode = \"resident\"")
        units["nl2cmd.socket"] = f"""[Unit]
Description=nl2cmd socket (starts the model server on first use)

[Socket]
ListenStream=127.0.0.1:{cfg.port}
Service=nl2cmd-proxy.service

[Install]
WantedBy=sockets.target
"""
        units["nl2cmd-proxy.service"] = f"""[Unit]
Description=nl2cmd proxy (unloads the model after {cfg.idle_minutes} idle minutes)
Requires=nl2cmd-llama.service
After=nl2cmd-llama.service
Requires=nl2cmd.socket
After=nl2cmd.socket
StartLimitIntervalSec=0

[Service]
Sockets=nl2cmd.socket
ExecStart={px} --exit-idle-time={cfg.idle_minutes}min 127.0.0.1:{cfg.backend_port}
"""
    return units


def warm_unit(cfg: C.Config) -> str:
    if not cfg.warm_on_shell_start:
        return ""
    # idle: naming the socket too re-arms it if it ever failed (trigger limit), so every new
    # terminal heals a broken idle setup.
    return {"idle": "nl2cmd.socket nl2cmd-proxy.service", "resident": "nl2cmd-llama.service"}.get(cfg.mode, "")


def stop_units(log: Log) -> None:
    # One unit per call: systemctl aborts a multi-unit stop/disable at the first unit it
    # does not know, which left a resident server running after switching to fresh mode.
    for u in UNITS:
        _systemctl("disable", u)
        _systemctl("stop", u)


def install_units(cfg: C.Config, log: Log, start: bool = True) -> None:
    if not have_user_systemd():
        if cfg.mode != "fresh":
            raise SetupError("no systemd --user session; set mode = \"fresh\" in " + str(C.config_path()))
        return
    stop_units(log)
    ud = unit_dir()
    ud.mkdir(parents=True, exist_ok=True)
    units = render_units(cfg)
    for name in UNITS:
        f = ud / name
        if name in units:
            f.write_text(units[name])
        elif f.exists():
            f.unlink()
    _systemctl("daemon-reload")
    if cfg.mode == "idle":
        r = _systemctl("enable", "--now", "nl2cmd.socket")
        if r.returncode:
            raise SetupError(f"enabling nl2cmd.socket failed: {r.stderr.strip()}")
        log(f"idle mode: nl2cmd.socket listening on 127.0.0.1:{cfg.port}; model loads on first use "
            f"and unloads after {cfg.idle_minutes} idle min")
    elif cfg.mode == "resident":
        if start:
            _systemctl("start", "--no-block", "nl2cmd-llama.service")
        log("resident mode: model server starts with the first terminal and stays until logout "
            "or `nl2cmd stop` (not enabled at boot)")
    else:
        log("fresh mode: no units; each request loads the model and exits")


def remove_units(log: Log) -> None:
    if shutil.which("systemctl"):
        stop_units(log)
    for name in UNITS:
        (unit_dir() / name).unlink(missing_ok=True)
    if shutil.which("systemctl"):
        _systemctl("daemon-reload")
        _systemctl("reset-failed", *UNITS)
    log("systemd units removed")


# ------------------------------------------------------------------ zsh integration
def write_shell_file(cfg: C.Config) -> Path:
    f = shell_file()
    f.parent.mkdir(parents=True, exist_ok=True)

    def q(s: str) -> str:
        return "'" + s.replace("'", "'\\''") + "'"

    f.write_text(
        "# Generated by nl2cmd from " + str(C.config_path()) + "; edit that and run `nl2cmd restart`.\n"
        f"typeset -g NL2CMD_PY={q(python_bin())}\n"
        f"typeset -g NL2CMD_KEY={q(cfg.key)}\n"
        f"typeset -g NL2CMD_FORCE_KEY={1 if cfg.force_key else 0}\n"
        f"typeset -g NL2CMD_WARM_UNIT={q(warm_unit(cfg))}\n"
        f"[[ -r {q(str(checkout() / 'zsh' / 'nl2cmd-widget.zsh'))} ]] && "
        f"source {q(str(checkout() / 'zsh' / 'nl2cmd-widget.zsh'))}\n")
    return f


def zshrc_line() -> str:
    f = str(shell_file()).replace(str(Path.home()), "$HOME", 1)
    return f'[[ -r "{f}" ]] && source "{f}"  {ZSHRC_MARK}'


def install_zshrc(log: Log) -> None:
    rc = zshrc_path()
    text = rc.read_text() if rc.exists() else ""
    line = zshrc_line()
    lines = text.splitlines()
    mine = [i for i, ln in enumerate(lines) if ZSHRC_MARK in ln]
    if mine and lines[mine[0]] == line and len(mine) == 1:
        log(f"{rc}: nl2cmd line already present")
        return
    backup = C.data_dir() / "zshrc.before-nl2cmd"
    if rc.exists() and not backup.exists():
        backup.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(rc, backup)
        log(f"backed up {rc} to {backup}")
    lines = [ln for ln in lines if ZSHRC_MARK not in ln]
    lines.append(line)
    _atomic_write(rc, "\n".join(lines) + "\n")
    log(f"{rc}: added one line sourcing {shell_file()}")


def remove_zshrc(log: Log) -> None:
    rc = zshrc_path()
    if not rc.exists():
        return
    text = rc.read_text()
    if ZSHRC_MARK not in text:
        return
    keep = [ln for ln in text.splitlines() if ZSHRC_MARK not in ln]
    if not any(ln.strip() for ln in keep) and not (C.data_dir() / "zshrc.before-nl2cmd").exists():
        rc.unlink()  # nl2cmd created this file; leave no empty .zshrc behind
        log(f"{rc}: removed (nl2cmd had created it)")
        return
    _atomic_write(rc, "\n".join(keep) + ("\n" if keep else ""))
    log(f"{rc}: removed the nl2cmd line")


def _atomic_write(path: Path, text: str) -> None:
    # .zshrc may be a symlink into a dotfiles repo: write through it, not over it.
    real = path.resolve()
    tmp = real.with_name(real.name + ".nl2cmd-tmp")
    tmp.write_text(text)
    if real.exists():
        shutil.copymode(real, tmp)
    tmp.replace(real)


def key_clash(cfg: C.Config) -> str | None:
    """What the configured key is bound to in an interactive zsh with the user's rc, if anything."""
    if not shutil.which("zsh"):
        return None
    try:
        r = subprocess.run(["zsh", "-i", "-c", f"bindkey -- {shlex_q(cfg.key)}"],
                           capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL,
                           env={**os.environ, "NL2CMD_PROBE": "1"})
    except (OSError, subprocess.TimeoutExpired):
        return None
    out = r.stdout.strip().splitlines()
    cur = out[-1].split()[-1] if out else ""
    return None if cur in ("", "undefined-key", "nl2cmd") else cur


def shlex_q(s: str) -> str:
    return "'" + s.replace("'", "'\\''") + "'"


# ------------------------------------------------------------------ top level
def apply_config(log: Log, start: bool = True) -> C.Config:
    cfg = C.load()
    install_units(cfg, log, start=start)
    write_shell_file(cfg)
    clash = key_clash(cfg)
    if clash:
        if cfg.force_key:
            log(f"WARNING: key {cfg.key} was bound to '{clash}'; force_key = true, so nl2cmd overrides it")
        else:
            log(f"WARNING: key {cfg.key} is already bound to '{clash}' in your zsh; nl2cmd will NOT "
                f"bind it. Set key (or force_key = true) in {C.config_path()} and run `nl2cmd restart`.")
    else:
        log(f"key: {cfg.key} (open a new terminal, or `exec zsh`, to pick it up)")
    return cfg


def setup(log: Log) -> None:
    p, created = C.ensure_file()
    log(f"config: {p}" + (" (created with defaults)" if created else " (kept)"))
    cfg = C.load()
    ensure_runtime(log)
    ensure_model(cfg, log)
    from . import flagcheck

    flagcheck.harvest_all(log)
    apply_config(log)
    install_zshrc(log)


def update(log: Log) -> None:
    p, created = C.ensure_file()
    log(f"config: {p}" + (" (created with defaults)" if created else " (kept)"))
    cfg = C.load()
    ensure_runtime(log)
    ensure_model(cfg, log)
    prune_runtimes(log)
    prune_models(cfg, log)
    from . import flagcheck

    flagcheck.harvest_all(log)
    apply_config(log)
    install_zshrc(log)


def _ask_yes(question: str, log: Log) -> bool:
    if not sys.stdin.isatty():
        log(f"{question} -> no TTY, keeping it (safe default)")
        return False
    print(f"{question} [y/N] ", end="", file=sys.stderr, flush=True)
    try:
        return input().strip().lower() in ("y", "yes")
    except EOFError:
        return False


def remove(log: Log, purge: bool | None = None) -> None:
    try:
        cfg = C.load()
    except C.ConfigError:
        cfg = C.Config()
    remove_units(log)
    remove_zshrc(log)
    shell_file().unlink(missing_ok=True)
    if runtime_dir().exists():
        shutil.rmtree(runtime_dir())
        log(f"removed {runtime_dir()}")
    from .flagcheck import cache_dir

    model = cfg.model_path
    data = [x for x in (model, cache_dir(), C.config_dir()) if x.exists()]
    if not data:
        return
    listing = ", ".join(str(x) for x in data)
    do = purge if purge is not None else _ask_yes(f"Also delete the model, cache and config ({listing})?", log)
    if do:
        model.unlink(missing_ok=True)
        model.with_name(model.name + ".sha256").unlink(missing_ok=True)
        for d in (cache_dir(), C.config_dir()):
            shutil.rmtree(d, ignore_errors=True)
        backup = C.data_dir() / "zshrc.before-nl2cmd"
        backup.unlink(missing_ok=True)
        for d in (model.parent, C.data_dir()):
            try:
                d.rmdir()
            except OSError:
                pass
        log("deleted model, cache and config")
    else:
        log(f"kept: {listing}")


def status_lines(cfg: C.Config) -> list[str]:
    from .backend import healthy

    out = [f"mode: {cfg.mode}" + (f" (unload after {cfg.idle_minutes} idle min)" if cfg.mode == "idle" else ""),
           f"config: {C.config_path()}", f"key: {cfg.key}",
           f"model: {cfg.model_path} ({'present' if cfg.model_path.exists() else 'MISSING'})",
           f"runtime: {llama_server_bin()} ({'present' if llama_server_bin().exists() else 'MISSING'})"]
    if shutil.which("systemctl"):
        for u in UNITS:
            r = _systemctl("is-active", u)
            out.append(f"{u}: {r.stdout.strip() or 'unknown'}")
    if cfg.mode != "fresh":
        out.append(f"model server on :{cfg.backend_port}: {'up' if healthy(cfg.backend_port) else 'not loaded'}")
    return out


def strip_ansi(s: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", s)
