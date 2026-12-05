"""Talking to llama-server, and starting one per request in fresh mode."""

from __future__ import annotations

import ctypes
import json
import os
import signal
import socket
import subprocess
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config, data_dir
from .prompts import clean_command, planner_prompt, planner_prompt_v2


class ServerDown(Exception):
    pass


def runtime_dir() -> Path:
    return data_dir() / "runtime"


def llama_server_bin() -> Path:
    from .assets import LLAMA_CPP_TAG

    return runtime_dir() / f"llama-{LLAMA_CPP_TAG}" / "llama-server"


def server_argv(cfg: Config, port: int) -> list[str]:
    # -np 2: two terminals asking at once share the server instead of queueing behind each other.
    return [str(llama_server_bin()), "-m", str(cfg.model_path), "--host", "127.0.0.1",
            "--port", str(port), "-t", str(cfg.threads), "-c", "4096", "-np", "2",
            "-ngl", str(cfg.gpu_layers), "--no-webui"]


def _post(port: int, path: str, body: dict, timeout: float) -> dict:
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def healthy(port: int, timeout: float = 1.0) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=timeout) as r:
            return r.status == 200
    except (OSError, urllib.error.URLError):
        return False


def wait_ready(port: int, timeout: float, proc: subprocess.Popen | None = None) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if proc is not None and proc.poll() is not None:
            raise ServerDown(f"llama-server exited with code {proc.returncode} while loading")
        if healthy(port, timeout=0.5):
            return
        time.sleep(0.02)
    raise ServerDown(f"model server on port {port} not ready after {timeout:.0f} s")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _die_with_parent() -> None:
    # PR_SET_PDEATHSIG: if the client is killed outright (SIGKILL, closed terminal), the kernel
    # sends the server SIGTERM, so fresh mode never leaves a llama-server behind.
    try:
        ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGTERM)
    except OSError:
        pass


@contextmanager
def fresh_server(cfg: Config) -> Iterator[int]:
    if not llama_server_bin().exists() or not cfg.model_path.exists():
        raise ServerDown("nl2cmd is not set up (runtime or model missing); run: nl2cmd setup")
    port = _free_port()
    proc = subprocess.Popen(server_argv(cfg, port), stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            preexec_fn=_die_with_parent)
    try:
        wait_ready(port, 60, proc)
        yield port
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def complete(port: int, prompt: str, timeout: float = 60) -> str:
    body = {"prompt": prompt, "n_predict": 128, "temperature": 0, "stop": ["<|im_end|>"],
            "cache_prompt": True}
    try:
        return _post(port, "/completion", body, timeout)["content"]
    except urllib.error.HTTPError as e:
        if e.code == 503:  # still loading the model (socket-activated start)
            raise ServerDown("loading") from None
        raise ServerDown(f"model server error: HTTP {e.code}") from None
    except (OSError, urllib.error.URLError) as e:
        raise ServerDown(f"model server not reachable on 127.0.0.1:{port} ({getattr(e, 'reason', e)})") from None


def complete_retry_loading(port: int, prompt: str, deadline: float = 60) -> str:
    end = time.monotonic() + deadline
    while True:
        try:
            return complete(port, prompt)
        except ServerDown as e:
            if str(e) != "loading" or time.monotonic() > end:
                raise
            time.sleep(0.05)


@dataclass
class Answer:
    command: str
    warnings: list[str] = field(default_factory=list)
    attempts: int = 0
    seconds: float = 0.0


def plan(cfg: Config, request: str, port: int) -> Answer:
    """Arm B of shell-assist-bench: planner, flag check, retry with the checker's reason
    (max cfg.max_attempts); if every draft fails, return the one with fewest issues plus a warning."""
    t0 = time.perf_counter()
    from .assets import MODEL

    if MODEL.prompt >= 2:
        from . import context

        cwd = os.getcwd()
        ents, shown = context.entries(cwd, request), context.display_cwd(cwd)

        def pp(r: str, prev: str | None = None, reason: str | None = None) -> str:
            return planner_prompt_v2(r, shown, ents, prev, reason)
    else:
        pp = planner_prompt
    prev = reason = None
    drafts: list[tuple[int, int, str, list[str]]] = []
    fc = None
    if cfg.flagcheck:
        try:
            from . import flagcheck as fc
        except ImportError:  # bashlex missing: degrade to the planner alone
            fc = None
    n = 0
    for attempt in range(max(1, cfg.max_attempts)):
        n += 1
        d = clean_command(complete_retry_loading(port, pp(request, prev, reason)))
        if not d:
            drafts.append((99, attempt, d, ["the model returned an empty command"]))
            prev, reason = d, "empty command"
            continue
        if fc is None:
            return Answer(d, _long_warning(d), n, time.perf_counter() - t0)
        try:
            rep = fc.check(d)
            issues = [i.msg for i in rep.issues]
        except Exception as e:  # the checker must never cost the user the command
            issues = []
            drafts.append((0, attempt, d, [f"flag check crashed: {e}"]))
            return Answer(d, [], n, time.perf_counter() - t0)
        if not issues:
            return Answer(d, _long_warning(d), n, time.perf_counter() - t0)
        drafts.append((len(issues), attempt, d, issues))
        prev, reason = d, issues[0]
    best = sorted(drafts, key=lambda x: (x[0], x[1]))[0]
    return Answer(best[2], best[3], n, time.perf_counter() - t0)


LONG = 250  # characters; a 0.5B model that starts repeating itself runs into n_predict


def _long_warning(cmd: str) -> list[str]:
    return [f"unusually long ({len(cmd)} chars): the model may have looped"] if len(cmd) > LONG else []


def ask(cfg: Config, request: str) -> Answer:
    if cfg.mode == "fresh":
        with fresh_server(cfg) as port:
            return plan(cfg, request, port)
    return plan(cfg, request, cfg.port)


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False
