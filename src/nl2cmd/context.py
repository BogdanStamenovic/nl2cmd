"""The current directory listing that prompt v2 shows the model, built the same way as in
shell-assist-bench (prompts.bfs_entries): top level, then up to PER_DIR_MAX entries per directory."""

from __future__ import annotations

import os
import re
import time

from .prompts import LISTING_MAX, PER_DIR_MAX, bfs_entries

SCAN_CAP = 2000          # entries read per directory; a 50k-file dir must not stall the keypress
TIME_BUDGET = 0.05       # seconds for the second level; slow mounts just get a shorter listing


def _scan(path: str) -> dict:
    out: dict = {}
    try:
        with os.scandir(path) as it:
            for n, e in enumerate(it):
                if n >= SCAN_CAP:
                    break
                if e.name.startswith("."):
                    continue
                try:
                    out[e.name] = {} if e.is_dir() else None
                except OSError:
                    out[e.name] = None
    except OSError:
        pass
    return out


def tree(cwd: str) -> dict:
    top = _scan(cwd)
    end = time.monotonic() + TIME_BUDGET
    for name in sorted(top)[:LISTING_MAX]:
        if isinstance(top[name], dict):
            if time.monotonic() > end:
                break
            p = os.path.join(cwd, name)
            if not os.path.islink(p):
                top[name] = _scan(p)
    return top


def entries(cwd: str, request: str = "") -> list[str]:
    """When the listing is longer than the prompt shows, entries whose name shares a word (3+
    letters) with the request are kept first, so "the nl2cmd repo" in a 500-entry directory still
    shows nl2cmd/. Order stays as bfs_entries gives it, the format the model was trained on."""
    ents = bfs_entries(tree(cwd))
    if len(ents) <= LISTING_MAX or not request:
        return ents
    words = {w for w in re.findall(r"[a-z0-9]{3,}", request.lower())}
    def hit(e: str) -> bool:
        parts = re.findall(r"[a-z0-9]{3,}", e.lower())
        return any(w in p or p in w for w in words for p in parts)
    keep = {i for i, e in enumerate(ents) if hit(e)}
    for i in range(len(ents)):
        if len(keep) >= LISTING_MAX:
            break
        keep.add(i)
    chosen = [ents[i] for i in sorted(keep)][:LISTING_MAX]
    return chosen + [f"...(+{len(ents) - len(chosen)} more not shown)"]


def display_cwd(cwd: str) -> str:
    home = os.path.expanduser("~")
    if cwd == home:
        return "~"
    if cwd.startswith(home + os.sep):
        return "~" + cwd[len(home):]
    return cwd
