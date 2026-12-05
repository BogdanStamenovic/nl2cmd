"""Command-line interface for nl2cmd.

stdout carries only real output (the command, or `status` lines); progress, warnings and
errors go to stderr. Exit codes: 0 success, 1 failure (e.g. model server down),
2 usage error / aborted.

`ask --zle` is the protocol the zsh widget reads: one line per item on stdout,
"C<command>", "W<warning>", "E<error>". It always exits 0 unless interrupted.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from typing import NoReturn

from . import __version__


class _UsageError(Exception):
    pass


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise _UsageError(message)


def _build_parser() -> argparse.ArgumentParser:
    p = _ArgumentParser(prog="nl2cmd", description="Turn an English request into a shell command "
                        "with a local 0.5B model. In zsh, press the key (default Ctrl-X Ctrl-G).")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument("-q", "--quiet", action="store_true", help="suppress progress output")
    sub = p.add_subparsers(dest="cmd", metavar="COMMAND")
    a = sub.add_parser("ask", help="print the command for a request (never runs it)")
    a.add_argument("request", nargs="+")
    a.add_argument("--zle", action="store_true", help=argparse.SUPPRESS)
    a.add_argument("-v", "--verbose", action="store_true", help="show attempts and timing on stderr")
    sub.add_parser("status", help="show mode, units and whether the model is loaded")
    sub.add_parser("restart", help="apply the config: rewrite units and the zsh file, restart")
    sub.add_parser("start", help="load the model now (resident/idle)")
    sub.add_parser("stop", help="unload the model now")
    sub.add_parser("config", help="print the config file path")
    sub.add_parser("harvest", help="rebuild the flag-checker option inventory from man pages")
    sub.add_parser("check", help="flag-check a command").add_argument("command", nargs="+")
    sub.add_parser("setup", help=argparse.SUPPRESS)
    sub.add_parser("update", help=argparse.SUPPRESS)
    r = sub.add_parser("remove", help=argparse.SUPPRESS)
    g = r.add_mutually_exclusive_group()
    g.add_argument("--purge", action="store_true", default=None)
    g.add_argument("--keep-data", dest="purge", action="store_false")
    w = sub.add_parser("wait-ready", help=argparse.SUPPRESS)
    w.add_argument("--port", type=int, required=True)
    w.add_argument("--timeout", type=float, default=120)
    return p


def _ask(args: argparse.Namespace) -> int:
    from . import config as C
    from .backend import ServerDown, ask

    request = " ".join(args.request).strip()
    try:
        cfg = C.load()
    except C.ConfigError as e:
        return _ask_out(args, None, [], str(e))
    try:
        ans = ask(cfg, request)
    except ServerDown as e:
        msg = str(e)
        if cfg.mode == "resident" and "not reachable" in msg:
            msg = "model server is not running (mode=resident); start it with: nl2cmd start"
        elif cfg.mode == "idle" and "not reachable" in msg:
            msg = "model socket not listening (mode=idle); run: nl2cmd start (or nl2cmd restart)"
        return _ask_out(args, None, [], msg)
    if args.verbose:
        print(f"attempts={ans.attempts} seconds={ans.seconds:.3f}", file=sys.stderr)
    return _ask_out(args, ans.command, ans.warnings, None)


def _ask_out(args: argparse.Namespace, cmd: str | None, warns: list[str], err: str | None) -> int:
    if args.zle:
        lines = ([f"C{cmd}"] if cmd else []) + [f"W{w}" for w in warns] + ([f"E{err}"] if err else [])
        print("\n".join(x.replace("\n", " ") for x in lines))
        return 0
    if err:
        print(f"nl2cmd: {err}", file=sys.stderr)
        return 1
    print(cmd)
    for w in warns:
        print(f"nl2cmd: warning: {w}", file=sys.stderr)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except _UsageError as exc:
        print(f"nl2cmd: error: {exc}", file=sys.stderr)
        return 2
    if args.cmd is None:
        parser.print_help(sys.stderr)
        return 2
    try:
        if args.cmd == "ask":
            return _ask(args)
    except KeyboardInterrupt:
        return 130

    def log(m: str) -> None:
        if not args.quiet:
            print(m, file=sys.stderr)

    from . import config as C
    from . import lifecycle as L

    try:
        if args.cmd == "wait-ready":
            from .backend import wait_ready

            wait_ready(args.port, args.timeout)
        elif args.cmd == "setup":
            L.setup(log)
        elif args.cmd == "update":
            L.update(log)
        elif args.cmd == "remove":
            L.remove(log, args.purge)
        elif args.cmd == "restart":
            L.apply_config(log)
        elif args.cmd == "config":
            p, _ = C.ensure_file()
            print(p)
        elif args.cmd == "status":
            print("\n".join(L.status_lines(C.load())))
        elif args.cmd == "start":
            cfg = C.load()
            units = {"idle": ["nl2cmd.socket", "nl2cmd-proxy.service"],
                     "resident": ["nl2cmd-llama.service"]}.get(cfg.mode)
            if not units:
                log("fresh mode: nothing to start")
                return 0
            r = L._systemctl("start", *units)
            if r.returncode:
                print(f"nl2cmd: {r.stderr.strip()}", file=sys.stderr)
                return 1
        elif args.cmd == "stop":
            for u in ("nl2cmd-proxy.service", "nl2cmd-llama.service"):
                L._systemctl("stop", u)
        elif args.cmd == "harvest":
            from . import flagcheck

            flagcheck.harvest_all(log)
        elif args.cmd == "check":
            from . import flagcheck

            rep = flagcheck.check(" ".join(args.command))
            for i in rep.issues:
                print(i.msg)
            return 0 if rep.ok else 1
        return 0
    except (C.ConfigError, L.SetupError) as e:
        print(f"nl2cmd: error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    except Exception as e:  # ServerDown from wait-ready, subprocess failures
        print(f"nl2cmd: error: {e}", file=sys.stderr)
        return 1
