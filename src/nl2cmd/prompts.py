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
