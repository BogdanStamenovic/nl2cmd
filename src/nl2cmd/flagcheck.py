"""Deterministic flag checker.

check(cmd) parses a bash command line, and for every simple command whose tool has a
man page, verifies each option against an inventory harvested from that tool's own
man page and --help output. Inventories come from this machine's man pages and --help
output, cached per tool (see Harvester). A tool name taken from model output is never
executed on the host: unknown tools get their man page, plus --help only inside bwrap. The same inventory provides the per-flag man excerpts for the checker model.

What it catches: invented options, options valid for a different pacman operation or
git subcommand, unknown git subcommands / systemctl verbs, unknown commands, parse
errors. What it does not catch: real flags used wrongly (that's the checker model's job).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path


def cache_dir() -> Path:
    d = os.environ.get("NL2CMD_CACHE_DIR")
    if d:
        return Path(d)
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "nl2cmd"


def _import_bashlex():
    """Import bashlex with its LALR tables cached on disk.

    bashlex's bundled PLY never reads its parsetab, so every import regenerates the tables:
    ~90 ms, paid on every keypress. Here bashlex.yacc.LRTable is swapped for a subclass that
    loads action/goto tables from a pickle keyed on the grammar, before bashlex.parser runs.
    Falls back to a plain import if anything about bashlex's layout differs."""
    import hashlib
    import importlib.util
    import pickle
    import sys

    if "bashlex" in sys.modules:
        return sys.modules["bashlex"]
    try:
        spec = importlib.util.find_spec("bashlex")
        pkg = importlib.util.module_from_spec(spec)
        sys.modules["bashlex"] = pkg
        import bashlex.yacc as Y

        base = Y.LRTable

        class CachedLRTable(base):
            def __init__(self, grammar, log=None):
                key = hashlib.sha256("\n".join(str(p) for p in grammar.Productions).encode()).hexdigest()[:16]
                f = cache_dir() / f"bashlex-lalr-{key}.pickle"
                try:
                    self.grammar = grammar
                    self.lr_productions = grammar.Productions
                    self.lr_action, self.lr_goto = pickle.loads(f.read_bytes())
                    self.sr_conflicts, self.rr_conflicts = [], []
                    return
                except (OSError, ValueError, EOFError, pickle.UnpicklingError):
                    pass
                base.__init__(self, grammar, log)
                try:
                    f.parent.mkdir(parents=True, exist_ok=True)
                    tmp = f.with_suffix(f".{os.getpid()}.tmp")
                    tmp.write_bytes(pickle.dumps((self.lr_action, self.lr_goto)))
                    tmp.replace(f)
                except OSError:
                    pass

        Y.LRTable = CachedLRTable
        spec.loader.exec_module(pkg)
        Y.LRTable = base
        return pkg
    except Exception:
        for m in [m for m in sys.modules if m == "bashlex" or m.startswith("bashlex.")]:
            del sys.modules[m]
        import bashlex

        return bashlex


bashlex = _import_bashlex()


BUILTINS = set("""cd echo printf read test [ [[ export set unset for while until if then else elif fi do done case esac
function return exit source . eval exec true false local declare typeset let shift trap wait time pwd pushd popd
alias unalias type command builtin hash ulimit umask kill jobs fg bg disown readonly getopts mapfile readarray""".split())
NO_ABBREV = {"rsync", "git", "git-log", "git-show", "git-rev-list", "git-diff", "git-blame", "git-whatchanged",
             "git-shortlog", "git-format-patch"}
GIT_REV_FAMILY = ("git-log", "git-show", "git-rev-list", "git-diff", "git-whatchanged", "git-shortlog", "git-blame")
FIND_GLOBAL = re.compile(r"-[HLP]|-O\d?|-D")
# Options the binaries accept but their docs no longer mention. Only add entries that were
# confirmed by executing the tool (see validate_flagcheck / the filter's reject audit).
UNDOCUMENTED = {"systemctl": ["--no-legend"], "journalctl": ["--no-legend"],
                "git-diff": ["--staged"]}  # git-diff: named only in prose ("--staged is a synonym of --cached")
WRAPPERS = {"sudo", "env", "nice", "nohup", "timeout", "time", "command", "exec", "stdbuf", "ionice", "doas"}
NOSPLIT_NUM = re.compile(r"^[-+]\d")          # -7, +30, -2048k, -1: values, not flags
ALIAS_RE = re.compile(r"^(--?[A-Za-z0-9?][\w?-]*)(\[=?[^\]]*\]|=\S*|\[\S*\]| <[^>]+>| [A-Za-z_]\S*)?")


@dataclass
class Opt:
    arg: str = "none"  # none | req | opt
    desc: str = ""


@dataclass
class Inv:
    opts: dict = field(default_factory=dict)   # name -> Opt
    style: str = "gnu"                          # gnu | find | pacman
    sections: dict = field(default_factory=dict)  # pacman: op letter -> set(opt names)
    subcmds: set = field(default_factory=set)   # git subcommands / systemctl verbs
    summary: str = ""


# ------------------------------------------------------------------ harvesting
def _parse_option_blocks(text: str):
    """Yield (aliases_line, block_text) for option-definition blocks in man/--help text."""
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        ln = lines[i]
        s = ln.lstrip()
        ind = len(ln) - len(s)
        if s.startswith("-") and 1 <= ind <= 16 and not s.startswith("--- ") and len(s) > 1 and s[1] != " ":
            block = [ln]
            j = i + 1
            while j < len(lines):
                nxt = lines[j]
                ns = nxt.lstrip()
                nind = len(nxt) - len(ns)
                if ns and nind <= ind:
                    break
                if not ns and j + 1 < len(lines):
                    after = lines[j + 1]
                    if after.strip() and len(after) - len(after.lstrip()) <= ind:
                        break
                block.append(nxt)
                j += 1
            yield s, "\n".join(x.rstrip() for x in block).strip()
            i = j if j > i + 1 else i + 1
        else:
            i += 1


def _aliases(head: str):
    """'-k, --key=KEYDEF   sort via a key' -> [('-k','req'),('--key','req')]"""
    # --help style: aliases and description separated by 2+ spaces
    head = re.split(r"\s{2,}", head)[0]
    out = []
    for part in re.split(r",\s*|\s+\|\s+", head):
        part = part.strip()
        if not part.startswith("-"):
            continue
        m = ALIAS_RE.match(part)
        if not m:
            continue
        name, tail = m.group(1), (m.group(2) or "")
        arg = "none"
        if tail.startswith("[") or tail.startswith("[="):
            arg = "opt"
        elif tail:
            arg = "req"
        names = [name]
        if "[no-]" in part:  # git: --[no-]foo
            base = part.split("[no-]", 1)[1]
            base = re.match(r"[\w-]+", base)
            if base:
                names = ["--" + base.group(0), "--no-" + base.group(0)]
                arg = "opt" if "=" in part else arg
        for n in names:
            out.append((n.rstrip("?") if n != "-?" else n, arg))
    # '-A, --address-radix=RADIX': the argument is written on one alias only
    rank = {"none": 0, "opt": 1, "req": 2}
    if out:
        best = max((a for _, a in out), key=rank.get)
        if best == "req":
            out = [(n, "req" if n.startswith("--") or a != "opt" else a) for n, a in out]
        elif best == "opt":
            out = [(n, "opt") for n, _ in out]
    return out


def _add_text(inv: Inv, text: str, prose_longs: bool = False):
    for head, block in _parse_option_blocks(text):
        for name, arg in _aliases(head):
            if name in ("-", "--"):
                continue
            o = inv.opts.get(name)
            if o is None:
                inv.opts[name] = Opt(arg, block[:700])
            else:
                if o.arg == "none" and arg != "none":
                    o.arg = arg
                if len(o.desc) < 40 and len(block) > len(o.desc):
                    o.desc = block[:700]
    if not prose_longs:
        return
    # long options mentioned in running text of --help output (e.g. "--version")
    for m in re.finditer(r"(?<![\w-])(--[a-z][\w-]+)", text):
        inv.opts.setdefault(m.group(1), Opt("opt", ""))


def _summary(man: str) -> str:
    m = re.search(r"^NAME\s*\n\s+(.+)$", man, re.M)
    return m.group(1).strip() if m else ""


# Tools whose --help is run directly on the host when the inventory is built at install time.
# Everything else (in particular any tool name taken from model output) gets its --help only
# inside a bubblewrap sandbox, or not at all when bwrap is missing; man pages never execute the tool.
TRUSTED_HELP = set("""awk gawk bzip2 cat chmod chown cp cut date df diff du env file find free grep egrep
gzip head id journalctl less ln ls lsblk md5sum mkdir mv nl od pacman paste ps readlink realpath rm rmdir
rsync sed seq sha256sum sort split stat systemctl tail tar tee touch tr uniq unzip wc which xargs xz zip
zgrep zcat ip ss curl wget kill pgrep pkill basename dirname truncate shuf column comm join""".split())
GIT_SUBS = ["add", "blame", "branch", "checkout", "commit", "diff", "log", "ls-files", "rev-list", "show",
            "status", "tag", "stash", "reset", "restore", "switch", "remote", "fetch", "pull", "push",
            "merge", "rebase", "clean", "rm", "mv", "grep", "shortlog", "describe", "config", "clone"]


def _sh(argv: list[str], timeout: float = 20) -> str:
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LC_ALL": "C", "MANWIDTH": "100",
           "HOME": os.environ.get("HOME", "/tmp"), "MANPAGER": "cat", "PAGER": "cat", "GIT_PAGER": "cat"}
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=env,
                           stdin=subprocess.DEVNULL, errors="replace")
        return (r.stdout or "") + ((r.stderr or "") if "--help" in argv else "")
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _help_sandboxed(path: str) -> str:
    bw = shutil.which("bwrap")
    if not bw:
        return ""
    home = os.environ.get("HOME", "/root")
    argv = [bw, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
            "--tmpfs", home, "--unshare-all", "--die-with-parent", "--new-session",
            "timeout", "5", path, "--help"]
    return _sh(argv, timeout=10)


class Harvester:
    """Per-tool inventory cache in ~/.cache/nl2cmd/inv/<key>.json, refreshed when the binary's
    path or mtime changes (so a package upgrade re-harvests lazily)."""

    def __init__(self, trusted_run: bool = False):
        self.dir = cache_dir() / "inv"
        self.trusted_run = trusted_run
        self.cache: dict = {}

    def _stamp(self, tool: str) -> tuple[str, float]:
        p = shutil.which(tool)
        if not p:
            return "", 0.0
        try:
            return os.path.realpath(p), os.stat(p).st_mtime
        except OSError:
            return p, 0.0

    def raw(self, key: str) -> dict:
        """key = tool name or 'git-<sub>'. Returns {'man':..., 'help':..., 'exists': bool}."""
        if key in self.cache:
            return self.cache[key]
        if not re.fullmatch(r"[A-Za-z0-9_.+-]+", key):
            return {"man": "", "help": "", "exists": False}
        tool = "git" if key.startswith("git-") else key
        path, mtime = self._stamp(tool)
        f = self.dir / f"{key}.json"
        if f.exists():
            try:
                d = json.loads(f.read_text())
                if d.get("path") == path and d.get("mtime") == mtime:
                    self.cache[key] = d
                    return d
            except (OSError, ValueError):
                pass
        d = self.harvest(key, tool, path, mtime)
        self.cache[key] = d
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            tmp = f.with_suffix(".tmp")
            tmp.write_text(json.dumps(d))
            tmp.replace(f)
        except OSError:
            pass
        return d

    def harvest(self, key: str, tool: str, path: str, mtime: float) -> dict:
        exists = bool(path)
        man = _sh(["man", "-P", "cat", key]) if exists and shutil.which("man") else ""
        hlp = ""
        if exists and not key.startswith("git-") and key not in ("bash", "sh", "zsh"):
            if self.trusted_run and key in TRUSTED_HELP:
                hlp = _sh([path, "--help"])
            else:
                hlp = _help_sandboxed(path)
            hlp = "\n".join(hlp.splitlines()[:400])
        d = {"man": man, "help": hlp, "exists": exists, "path": path, "mtime": mtime}
        if key == "git" and exists:
            d["subcmds"] = _sh([path, "help", "-a"])
        if key == "systemctl" and exists:
            d["subcmds"] = _sh([path, "--help"])
        return d


def harvest_all(progress=lambda m: None) -> int:
    """Install-time harvest of the common tools (trusted list + git subcommands)."""
    global _H
    _H = Harvester(trusted_run=True)
    _INV.clear()
    n = 0
    for t in sorted(TRUSTED_HELP) + ["git"] + [f"git-{s}" for s in GIT_SUBS]:
        if _H.raw(t)["exists"]:
            n += 1
    progress(f"flag inventory: {n} tools harvested into {cache_dir() / 'inv'}")
    return n


_H: Harvester | None = None
_INV: dict[str, Inv] = {}


def harvester() -> Harvester:
    global _H
    if _H is None:
        _H = Harvester()
    return _H


def inventory(key: str) -> Inv | None:
    if key in _INV:
        return _INV[key]
    h = harvester()
    raw = h.raw(key)
    if not raw["exists"]:
        _INV[key] = None
        return None
    inv = Inv(summary=_summary(raw["man"]))
    _add_text(inv, raw["man"], prose_longs=not key.startswith("git"))
    _add_text(inv, raw["help"], prose_longs=True)
    for extra in UNDOCUMENTED.get(key, []):
        inv.opts.setdefault(extra, Opt("none", ""))
    if key.startswith("git-"):
        # options that only appear in the SYNOPSIS (git diff --cached, --no-index)
        syn = re.search(r"^SYNOPSIS\s*\n(.*?)^DESCRIPTION", raw["man"], re.M | re.S)
        if syn:
            for m in re.finditer(r"(?<![\w-])(--?[a-z][\w-]*)", syn.group(1)):
                inv.opts.setdefault(m.group(1), Opt("none", ""))
    if key == "find":
        inv.style = "find"
        # arg-taking from man definition lines only ("-mtime n"); --help packs several primaries per line
        takes = set()
        for head, _ in _parse_option_blocks(raw["man"]):
            toks = head.split()
            if toks and len(toks) > 1 and re.fullmatch(r"[-+/]?[A-Za-z\[]\S*", toks[1]) and not toks[1].startswith("--"):
                takes.add(toks[0])  # "-mtime n", "-perm -mode", "-newerXY reference"
        for n, o in inv.opts.items():
            if re.fullmatch(r"-[a-z][a-z0-9_]*", n):
                o.arg = "req" if n in takes else "none"
        for op in ["-not", "-and", "-or", "-a", "-o", "-empty", "-print0", "-delete", "-prune", "-quit", "-ls"]:
            if op in inv.opts:
                inv.opts[op].arg = "none"
        for op in ["-a", "-o", "-not", "-and", "-or", "-print", "-print0", "-prune", "-delete", "-quit", "-true", "-false"]:
            inv.opts.setdefault(op, Opt("none", ""))
    elif key == "pacman":
        inv.style = "pacman"
        man = raw["man"]
        parts = re.split(r"^([A-Z][A-Z ()\-,]+)$", man, flags=re.M)
        general = set()
        per_op = {}
        for hdr, body in zip(parts[1::2], parts[2::2]):
            sub = Inv()
            _add_text(sub, body)
            names = set(sub.opts)
            if hdr.strip() in ("OPERATIONS",):
                inv.subcmds |= {n for n in names if re.fullmatch(r"-[A-Z]|--[a-z]+", n)}
            elif hdr.strip() == "OPTIONS":
                general |= names
            else:
                for op in re.findall(r"-([A-Z])", hdr):
                    per_op.setdefault(op, set()).update(names)
        inv.subcmds |= {"-h", "--help", "-V", "--version"}
        takes = {"-b", "-r", "--dbpath", "--root", "--cachedir", "--config", "--gpgdir", "--hookdir", "--logfile",
                 "--arch", "--sysroot", "--assume-installed", "--ignore", "--ignoregroup", "--overwrite",
                 "--print-format", "--color", "--dbonly-dir"}
        for n, o in inv.opts.items():
            o.arg = "req" if n in takes else "none"
        for op in "QSRUDFTV":
            inv.sections[op] = general | per_op.get(op, set()) | {"-h", "--help"}
    elif key in GIT_REV_FAMILY or key in ("zgrep", "zegrep", "zfgrep"):
        others = ["git-log", "git-rev-list", "git-diff"] if key.startswith("git") else ["grep"]
        for o in others:
            if o != key:
                r2 = h.raw(o)
                _add_text(inv, r2["man"])
                _add_text(inv, r2["help"], prose_longs=True)
    if key == "git":
        inv.subcmds = set(re.findall(r"^\s{3}([a-z][\w-]*)\s", raw.get("subcmds", ""), re.M))
    elif key == "systemctl":
        inv.subcmds = set(re.findall(r"^\s{2}\[?([a-z][a-z-]+)(?:\s|$)", raw.get("subcmds", ""), re.M))
    _INV[key] = inv
    return inv


# ------------------------------------------------------------------ parsing the command line
def simple_commands(cmd: str):
    """-> list of argv lists (quotes removed). Raises ValueError on parse failure."""
    try:
        trees = bashlex.parse(cmd)
    except Exception as e:  # bashlex raises its own ParsingError and sometimes others
        raise ValueError(f"parse error: {e}") from None
    out = []

    class V(bashlex.ast.nodevisitor):
        def visitcommand(self, n, parts):
            argv = [p.word for p in parts if p.kind == "word"]
            if argv:
                out.append(argv)

    for t in trees:
        V().visit(t)
    return out


@dataclass
class Issue:
    tool: str
    token: str
    msg: str


@dataclass
class Report:
    ok: bool
    issues: list
    used: list  # (inventory key, option name) actually used, for excerpts
    tools: list


def _check_gnu(key: str, inv: Inv, args: list[str], issues, used, valid: set | None = None, stop_at_nonopt=False):
    # getopt_long accepts unambiguous abbreviations; rsync (popt) and git's revision parser do not
    allow_prefix = key not in NO_ABBREV and not key.startswith("rsync")
    valid_names = valid if valid is not None else set(inv.opts)
    i = 0
    while i < len(args):
        a = args[i]
        i += 1
        if a == "--":
            break
        if not a.startswith("-") or a == "-" or NOSPLIT_NUM.match(a):
            if stop_at_nonopt:
                break
            continue
        if a.startswith("--"):
            name, eq, _ = a.partition("=")
            cands = [name] if name in valid_names else (
                [n for n in valid_names if n.startswith(name) and n.startswith("--")] if allow_prefix else [])
            if not cands:
                issues.append(Issue(key, a, f"{key}: unknown option '{name}'"))
                continue
            o = inv.opts.get(cands[0], Opt())
            used.append((key, cands[0]))
            if not eq and o.arg == "req" and len(cands) == 1:
                i += 1
            continue
        # short option bundle: -abc, -k4,4, -n5
        letters = a[1:]
        j = 0
        while j < len(letters):
            c = letters[j]
            if not (c.isalpha() or c in "?#@"):
                break
            name = "-" + c
            if name not in valid_names:
                issues.append(Issue(key, a, f"{key}: unknown option '{name}'" + (f" (in '{a}')" if len(a) > 2 else "")))
                break
            used.append((key, name))
            o = inv.opts.get(name, Opt())
            if o.arg in ("req", "opt"):
                if j == len(letters) - 1 and o.arg == "req":
                    i += 1
                break
            j += 1


def _check_find(inv: Inv, args, issues, used, depth):
    i = 0
    while i < len(args) and FIND_GLOBAL.fullmatch(args[i]):
        used.append(("find", args[i][:2]))
        i += 2 if args[i] == "-D" else 1
    # leading -H -L -P -O3 -D
    while i < len(args):
        a = args[i]
        i += 1
        if a in ("(", ")", "!", ",", "\\(", "\\)") or not a.startswith("-") or NOSPLIT_NUM.match(a):
            continue
        if a in ("-exec", "-execdir", "-ok", "-okdir"):
            used.append(("find", a))
            sub = []
            while i < len(args) and args[i] not in (";", "+", "\\;"):
                sub.append(args[i])
                i += 1
            i += 1
            sub = [x for x in sub if x != "{}"]
            if sub:
                _check_argv(sub, issues, used, [], depth + 1)
            continue
        if FIND_GLOBAL.fullmatch(a):
            issues.append(Issue("find", a, f"find: '{a}' must come before the starting paths"))
            continue
        if a not in inv.opts or not re.fullmatch(r"-[a-z][a-z0-9_]*", a):
            issues.append(Issue("find", a, f"find: unknown primary/option '{a}'"))
            continue
        used.append(("find", a))
        if inv.opts[a].arg == "req":
            i += 1


def _check_argv(argv, issues, used, tools, depth=0):
    if depth > 4 or not argv:
        return
    # strip assignments and wrappers
    while argv and re.fullmatch(r"[A-Za-z_]\w*=.*", argv[0]):
        argv = argv[1:]
    if not argv:
        return
    tool = os.path.basename(argv[0])
    args = argv[1:]
    if tool in WRAPPERS:
        k = 0
        while k < len(args) and (args[k].startswith("-") or re.fullmatch(r"[A-Za-z_]\w*=.*", args[k])
                                 or (tool == "timeout" and re.fullmatch(r"[\d.]+[smhd]?", args[k]))):
            k += 1
        tools.append(tool)
        return _check_argv(args[k:], issues, used, tools, depth + 1)
    tools.append(tool)
    if tool in BUILTINS:
        return
    inv = inventory(tool)
    if inv is None:
        issues.append(Issue(tool, tool, f"unknown command '{tool}'"))
        return
    if not inv.opts and tool != "find":
        return  # no documented options: nothing to check
    if tool == "find":
        return _check_find(inv, args, issues, used, depth)
    if tool == "tar" and args and not args[0].startswith("-") and re.fullmatch(r"[A-Za-z]+", args[0]):
        args = ["-" + args[0]] + args[1:]  # old-style bundle: tar czf x
    if tool == "xargs":
        k = 0
        while k < len(args) and args[k].startswith("-"):
            k += 1
            o = inv.opts.get(args[k - 1][:2]) if not args[k - 1].startswith("--") else inv.opts.get(args[k - 1].split("=")[0])
            if o and o.arg == "req" and len(args[k - 1]) == 2:
                k += 1
        _check_gnu("xargs", inv, args[:k], issues, used)
        return _check_argv(args[k:], issues, used, tools, depth + 1)
    if tool == "git":
        k = 0
        while k < len(args) and args[k].startswith("-"):
            if args[k] in ("-C", "-c"):
                k += 1
            k += 1
        _check_gnu("git", inv, args[:k], issues, used)
        if k >= len(args):
            return
        sub = args[k]
        if sub not in inv.subcmds:
            issues.append(Issue("git", sub, f"git: '{sub}' is not a git command"))
            return
        sinv = inventory(f"git-{sub}")
        if sinv and sinv.opts:
            _check_gnu(f"git-{sub}", sinv, args[k + 1:], issues, used)
        return
    if tool == "pacman":
        if not args or not args[0].startswith("-"):
            issues.append(Issue("pacman", " ".join(args[:1]), "pacman: no operation given (-Q, -S, ...)"))
            return
        k = 0
        while k < len(args) and not re.fullmatch(r"-[A-Z][A-Za-z]*|--(query|sync|remove|upgrade|database|files|deptest|version|help)", args[k]):
            k += 1
        if k < len(args):
            args = [args[k]] + args[:k] + args[k + 1:]
        first = args[0]
        if first.startswith("--"):
            op_map = {"--query": "Q", "--sync": "S", "--remove": "R", "--upgrade": "U", "--database": "D",
                      "--files": "F", "--deptest": "T", "--version": "V", "--help": "Q"}
            op = op_map.get(first)
            rest_args = args[1:]
        else:
            op = first[1] if len(first) > 1 else ""
            rest_args = (["-" + first[2:]] if len(first) > 2 else []) + args[1:]
        if op not in inv.sections:
            issues.append(Issue("pacman", first, f"pacman: unknown operation '{first}'"))
            return
        used.append(("pacman", "-" + op))
        _check_gnu("pacman", inv, rest_args, issues, used, valid=inv.sections[op])
        return
    if tool == "systemctl":
        verbs = [a for a in args if not a.startswith("-")]
        if verbs and inv.subcmds and verbs[0] not in inv.subcmds:
            issues.append(Issue("systemctl", verbs[0], f"systemctl: unknown command '{verbs[0]}'"))
        return _check_gnu("systemctl", inv, args, issues, used)
    if tool == "chmod":  # symbolic modes like -x, -w look like options
        args = [a for a in args if not re.fullmatch(r"[-+=][rwxXstugo,+=-]*", a)]
    _check_gnu(tool, inv, args, issues, used, stop_at_nonopt=tool in ("awk", "gawk"))


def check(cmd: str) -> Report:
    issues, used, tools = [], [], []
    try:
        cmds = simple_commands(cmd)
    except ValueError as e:
        return Report(False, [Issue("bash", "", str(e))], [], [])
    for argv in cmds:
        _check_argv(argv, issues, used, tools)
    return Report(not issues, issues, used, tools)


def excerpts(cmd: str, budget_chars: int = 1600) -> str:
    """Man-page excerpts for exactly the options used in cmd (for the checker model)."""
    try:
        rep = check(cmd)
    except Exception:
        return ""
    seen, out = set(), []
    for tool in dict.fromkeys(rep.tools):
        inv = inventory(tool) if tool not in BUILTINS else None
        if inv and inv.summary:
            out.append(f"[{tool}] {inv.summary}")
    for key, name in rep.used:
        if (key, name) in seen:
            continue
        seen.add((key, name))
        inv = inventory(key)
        d = inv.opts.get(name).desc if inv and name in inv.opts else ""
        d = re.sub(r"[ \t]+", " ", d)
        d = re.sub(r"\n\s*\n", "\n", d)
        if d:
            out.append(f"[{key}] " + d[:400])
    text = "\n".join(out)
    return text[:budget_chars]
