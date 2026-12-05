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


STOP = set("""the and for with from that this these those what which where when how much many show list find
get give print count all any each every some my our your its file files folder folders dir directory
directories here there into onto over under about does did doing use used using make last first most recent
size space big bigger biggest small new old please just only one two three five ten""".split())
MATCH_MAX = 24


def _tokens(s: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", s.lower())


def _score(entry: str, words: set[str]) -> int:
    toks = _tokens(entry)
    return sum(1 for w in words if any(t == w or (min(len(t), len(w)) >= 4 and (t.startswith(w) or w.startswith(t)))
                                       for t in toks))


def entries(cwd: str, request: str = "") -> list[str]:
    """When the listing is longer than the prompt shows, entries whose name matches words of the
    request (best matches first, at most MATCH_MAX) are kept, then the rest is filled in listing
    order. So "the shell assist bench folder" in a 500-entry directory still shows
    shell-assist-bench/. The output order is bfs_entries' order, the format the model was trained on."""
    ents = bfs_entries(tree(cwd))
    if len(ents) <= LISTING_MAX or not request:
        return ents
    words = {w for w in _tokens(request) if len(w) >= 3 and w not in STOP}
    scored = sorted(((sc, i) for i, e in enumerate(ents) if (sc := _score(e, words)) > 0), key=lambda x: (-x[0], x[1]))
    keep = {i for _, i in scored[:MATCH_MAX]}
    for i in range(len(ents)):
        if len(keep) >= LISTING_MAX:
            break
        keep.add(i)
    chosen = [ents[i] for i in sorted(keep)]
    return chosen + [f"...(+{len(ents) - len(chosen)} more not shown)"]


def display_cwd(cwd: str) -> str:
    home = os.path.expanduser("~")
    if cwd == home:
        return "~"
    if cwd.startswith(home + os.sep):
        return "~" + cwd[len(home):]
    return cwd
