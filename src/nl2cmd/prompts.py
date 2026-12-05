"""Prompt formats shared by training and every inference path (ChatML, as Qwen2.5 uses)."""

PLANNER_SYS = ("You are a shell assistant on Arch Linux. Turn the user's request into a single bash command line. "
               "Reply with the command only: no explanation, no code fences.")
CHECKER_SYS = ("You review a bash command written for a user's request, using the man page excerpts for the options it uses. "
               "If the command does exactly what the request asks, reply OK. Otherwise reply FIX: followed by the corrected command.")


def chatml(system: str, user: str) -> str:
    return (f"<|im_start|>system\n{system}<|im_end|>\n<|im_start|>user\n{user}<|im_end|>\n"
            f"<|im_start|>assistant\n")


def planner_user(request: str, prev: str | None = None, reason: str | None = None) -> str:
    if prev is None:
        return request
    return f"{request}\n\nYour previous command was:\n{prev}\nIt was rejected: {reason}\nWrite a corrected command."


def planner_prompt(request, prev=None, reason=None) -> str:
    return chatml(PLANNER_SYS, planner_user(request, prev, reason))


def checker_user(request: str, command: str, docs: str) -> str:
    return f"Request: {request}\nCommand: {command}\nDocs:\n{docs}"


def checker_prompt(request, command, docs) -> str:
    return chatml(CHECKER_SYS, checker_user(request, command, docs))


def clean_command(text: str) -> str:
    """First non-empty line, minus code fences, prompts and backticks."""
    t = text.strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[1] if "\n" in t else ""
        t = t.split("```", 1)[0]
    for line in t.splitlines():
        line = line.strip()
        if line and not line.startswith("```"):
            if line.startswith("$ "):
                line = line[2:]
            if len(line) > 1 and line[0] == line[-1] == "`":
                line = line[1:-1]
            return line.strip()
    return ""


def parse_checker(text: str) -> tuple[str, str]:
    t = text.strip()
    if t.upper().startswith("OK"):
        return "ok", ""
    if t.upper().startswith("FIX"):
        return "fix", clean_command(t.split(":", 1)[1] if ":" in t else t[3:])
    return "unparsed", ""


# ------------------------------------------------------------------ v2: current directory in the prompt
PLANNER_SYS_V2 = ("You are a shell assistant on Arch Linux. Turn the user's request into a single bash command line. "
                  "You are shown the current directory and what is in it: when the request refers to something "
                  "vaguely (\"my logs\", \"the backup\"), use the matching name from that listing, with a relative path. "
                  "Reply with the command only: no explanation, no code fences.")
LISTING_MAX = 64
PER_DIR_MAX = 8


def bfs_entries(tree: dict) -> list[str]:
    """tree: {name: subtree-dict for a directory | None for a file}, hidden names already removed.
    Returns the top level (directories end in '/'), then the second level as 'dir/name', each level
    sorted, at most PER_DIR_MAX children per directory. The total cap is applied by format_listing,
    so the top level always comes first."""
    def tag(name, sub):
        name = f"'{name}'" if " " in name else name
        return name + "/" if isinstance(sub, dict) else name
    top = sorted(tree)
    out = [tag(n, tree[n]) for n in top]
    for n in top:
        if isinstance(tree[n], dict):
            kids = sorted(tree[n])
            out += [tag(f"{n}/{c}", tree[n][c]) for c in kids[:PER_DIR_MAX]]
            if len(kids) > PER_DIR_MAX:
                out.append(f"{n}/...(+{len(kids) - PER_DIR_MAX})")
    return out


def format_listing(entries: list[str], limit: int = LISTING_MAX) -> str:
    more = len(entries) - limit
    s = " ".join(entries[:limit])
    return s + (f" ... (+{more} more)" if more > 0 else "")


def planner_user_v2(request: str, cwd: str, entries: list[str], prev: str | None = None,
                    reason: str | None = None) -> str:
    ctx = f"Current directory: {cwd}\nContents: {format_listing(entries) or '(empty)'}\n\nRequest: {request}"
    if prev is None:
        return ctx
    return f"{ctx}\n\nYour previous command was:\n{prev}\nIt was rejected: {reason}\nWrite a corrected command."


def planner_prompt_v2(request, cwd, entries, prev=None, reason=None) -> str:
    return chatml(PLANNER_SYS_V2, planner_user_v2(request, cwd, entries, prev, reason))
