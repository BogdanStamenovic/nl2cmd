# nl2cmd

You press a key in zsh, type what you want in English, and a command appears in the line
buffer. A local fine-tuned 0.5B model writes the command. Nothing is executed: you read it and
press Enter yourself, or you don't.

```
❯                                        (press Ctrl-X Ctrl-G)
nl2cmd> show the 10 biggest files in /var/log
❯ find /var/log -type f -printf '%s %p\n' | sort -rn | head -n 10█
```

The model sees the current directory's listing, so "my logs" or "the nl2cmd repo" resolve to
real names. It gets about 7 in 10 benchmark tasks right and about half of the requests that
don't name their path (numbers below), so treat what it writes as a draft you check, not a
command you can trust.

## How it works

```
zsh widget ──► nl2cmd ask ──► prompt: cwd + listing + request ──► llama-server (planner GGUF) ──► draft
   ▲               │                                            │
   │               └──── flag checker (man pages) ◄─────────────┘
   │                       invented option? retry with the reason, max 3 attempts
   └──── command in the buffer (+ a warning line if every attempt failed the check)
```

| Part | What it is |
|---|---|
| Planner | Qwen2.5-Coder-0.5B-Instruct plus a LoRA from [shell-assist-bench](https://github.com/BogdanStamenovic/shell-assist-bench), merged and quantized to q8_0 (506 MiB). It runs with greedy decoding, on the exact ChatML prompt it was trained with. Current model: **v2** (release `model-v2`). |
| Directory context | The prompt shows the cwd and a breadth-first listing: the top level, then up to 8 entries per subdirectory, 64 at most, hidden files left out. In bigger directories, entries whose path shares words with the request are kept first (at most 24). The listing is built in about 1 ms with `os.scandir`, and the second level stops after 50 ms on slow mounts. It never leaves the machine. |
| Model server | `llama-server` from llama.cpp, using the prebuilt CPU build `b12556`, pinned by sha256. If that binary doesn't run on the machine, the installer builds the same tag from source. |
| Flag checker | Parses the command with bashlex and checks every option against an inventory taken from **this machine's** man pages and `--help` (bench arm B). It catches invented options. It cannot catch real options used wrongly. |
| Widget | A ZLE widget. It replaces the line buffer and leaves the cursor at the end. One undo restores the original line. |

Ollama was measured as an alternative and was no faster (both 0.20 s p50 on CPU). It lost on
install footprint: llama.cpp's CPU build is a 23 MB tarball that needs no root, while Ollama's
no-root tarball ships GPU libraries measured in GB. The 0.5B "checker model" from the bench is
not shipped, because it made results worse there (68% vs 71%) and doubled latency.

### Load modes

Pick one with `mode` in `~/.config/nl2cmd/config.toml`, then run `nl2cmd restart`.

| Mode | When the model is in RAM (~630 MiB) | How |
|---|---|---|
| `idle` (default) | From the first keypress, or from opening a terminal, until `idle_minutes` (10) pass without a request | systemd socket activation: `nl2cmd.socket` → `systemd-socket-proxyd --exit-idle-time` → `llama-server` (`StopWhenUnneeded`) |
| `resident` | From the first terminal you open until logout or `nl2cmd stop`. Not started at boot. | `nl2cmd-llama.service`, started by the shell hook |
| `fresh` | Only while a request runs | The client starts `llama-server` on a free port, asks, and kills it. `PR_SET_PDEATHSIG` makes the server die with the client. |

With `warm_on_shell_start = true` (default), every interactive zsh runs
`systemctl --user start --no-block …` in the background (`&!`). The shell does not wait for it.
Scripts and `zsh -c` never trigger it. In idle mode this also re-arms the socket if it ever failed.

### Latency

Measured on archserver (Ryzen 5 5600, CPU only, `threads = 4`). Each number is the wall time of
`nl2cmd ask --zle`, which is what the widget waits for between Enter and the command appearing.
Requests are shell-assist-bench test tasks. "Cold" means the model and runtime files were evicted
from the page cache first (`posix_fadvise DONTNEED`).

| Mode | Situation | p50 | Notes |
|---|---|---|---|
Model v2, run from `~/data/nl2cmd` (9 entries):

| Mode | Situation | p50 | Notes |
|---|---|---|---|
| idle | first hit, model files in page cache | 0.85 s | n=6; the server starts, loads the model, and the prompt is not cached yet |
| idle | first hit, page cache cold | 0.99 s | n=5 |
| idle | later hits | 0.31 s | n=18, p90 0.46 s |
| resident | any hit | 0.31 s | n=18, p90 0.53 s |
| fresh | page cache warm | 0.90 s | n=12 |
| fresh | page cache cold | 0.96 s | n=6 |
| idle | later hits, from `~/data` (500+ entries) | 0.59 s | n=18, p90 1.10 s; the listing depends on the request, so llama-server's prompt cache can't help |

v1, which had no listing (about 70 prompt tokens against about 320 for v2), measured 0.28 s for
later hits, 0.61 s for an idle first hit, and 0.69 s for fresh. The directory context therefore
costs about 0.03 s in a small directory and about 0.3 s in a large one.

The slowest single request is 1.0–1.6 s: that is a request where all 3 drafts failed the flag
check. About 65 ms of every request is the Python client: interpreter start, imports, and bashlex
with its parse tables cached on disk (without the cache it is 125 ms). In the widget itself,
`NL2CMD_TIMING=1` shows the time next to the result.

Shell startup with archserver's real `.zshrc`, `zsh -i` driven through a pty, n=40:
**79.5 ms with nl2cmd vs 76.5 ms without** (p50). The hook, including the background warm-up,
costs about 3 ms.

## Install

```bash
ownbox install nl2cmd
```

This runs `./lifecycle.sh setup`. It:

1. creates a venv (uv if present, otherwise `python3 -m venv`; needs Python ≥ 3.11) and installs bashlex;
2. creates `~/.config/nl2cmd/config.toml` if it is missing (an existing one is never overwritten);
3. downloads llama.cpp `b12556` (23 MB) into `~/.local/share/nl2cmd/runtime` and checks its sha256;
4. downloads the model (506 MiB) from this repo's release `model-v2` into `model_dir` and checks its sha256. It refuses to start if `model_dir` lacks the space;
5. builds the option inventory (man pages and `--help` of about 100 common tools) into `~/.cache/nl2cmd/inv`;
6. writes the systemd `--user` units for the configured mode and enables `nl2cmd.socket` (idle);
7. writes `~/.local/share/nl2cmd/nl2cmd.zsh` and adds **one** marked line to `~/.zshrc` that sources it. The original is backed up first to `~/.local/share/nl2cmd/zshrc.before-nl2cmd`.

To put the model somewhere other than `~/.local/share/nl2cmd/models`, create the config before
installing:

```bash
mkdir -p ~/.config/nl2cmd
printf 'model_dir = "/mnt/big/nl2cmd"\n' > ~/.config/nl2cmd/config.toml
ownbox install nl2cmd
```

`ownbox update nl2cmd` keeps your config and key. It downloads a new model only when the pinned
one changed, deletes the old `planner-*.gguf`, re-harvests the inventory, rewrites the units from
your config and restarts them. Running it twice does nothing new.
`ownbox rollback nl2cmd` works too: the older revision's update reads the same config (unknown
keys are ignored with a note).

`ownbox uninstall nl2cmd` stops and removes the units, removes the `.zshrc` line, the generated
zsh file and the runtime. It then asks whether to delete the model, the cache and the config.
Without a TTY it keeps them and says so.

Tested in a fresh Arch KVM guest (cloud image, new user, zsh, ownbox from pipx): install (25 s),
all three modes, idle unload, warm on shell start, update/rollback/update with the config
unchanged (md5), remove with and without a TTY. Then installed for real on archserver.

## Usage

| Action | What happens |
|---|---|
| `Ctrl-X Ctrl-G` on an empty line | `nl2cmd>` prompt; type the request, Enter |
| `Ctrl-X Ctrl-G` with text on the line | the text is the request |
| `Ctrl-_` (undo) | back to what the line was before |
| `Ctrl-C` while it thinks | cancels; the line stays as it was |
| `Ctrl-G` / `Ctrl-C` in the prompt | aborts the prompt |

If the flag checker rejects all three drafts, the least-bad one is still inserted, and a warning
appears under the prompt:

```
❯ git -C ~/data nl2cmd log -5 --oneline
nl2cmd warning (check before running): git: 'nl2cmd' is not a git command
```

If the model server is down, the message says so and the line is not touched.

### Command line

| Command | |
|---|---|
| `nl2cmd ask REQUEST…` | print the command (stdout) and any warnings (stderr); never runs it |
| `nl2cmd status` | mode, units, whether the model is loaded |
| `nl2cmd restart` | apply the config: rewrite the units and the zsh file, restart |
| `nl2cmd start` / `stop` | load / unload the model now |
| `nl2cmd check CMD…` | run the flag checker alone |
| `nl2cmd harvest` | rebuild the option inventory |
| `nl2cmd config` | print the config path |

Exit codes: 0 success, 1 failure (server down, setup error), 2 usage error.

### Config

| Key | Default | |
|---|---|---|
| `mode` | `"idle"` | `idle`, `resident` or `fresh` |
| `idle_minutes` | `10` | idle mode: unload after this long without a request |
| `warm_on_shell_start` | `true` | start loading when an interactive zsh opens |
| `key` | `"^X^G"` | `bindkey` syntax |
| `force_key` | `false` | bind even if the key is taken |
| `port` | `18917` | client port; in idle mode the server uses `port + 1` |
| `threads` | `4` | llama.cpp threads (6 measured no faster than 4 on a 6-core CPU) |
| `gpu_layers` | `0` | the bundled build is CPU-only |
| `model_dir` | `"~/.local/share/nl2cmd/models"` | |
| `flagcheck` | `true` | |
| `max_attempts` | `3` | planner attempts when the flag checker objects |

**Why `Ctrl-X Ctrl-G`.** It is unbound in zsh's emacs and viins keymaps and in a typical compsys
setup. `Ctrl-X n` looked free in `zsh -f`, but compinit binds it to `_next_tags`. Alt keys were
avoided because in vi mode `ESC j` means "enter command mode, move down". If the key you configure
is already bound, install prints what holds it, and the shell leaves that binding alone unless
`force_key = true`.

## Limitations

- **About 70% correct on the bench, and lower in real use.** These are shell-assist-bench numbers, with the flag checker on:

  | Held-out set | v1 (no listing) | v2 (listing in prompt) |
  |---|---|---|
  | 125 test tasks (requests name their paths) | 89 (71%) | 89 (71%) |
  | 99 tasks on a renamed fixture | 58 | 71 |
  | 30 tasks that don't name their path ("my logs") | 4 | 17 |

  Each set is small (±8 points at n=125, ±18 at n=30). In v1, 28 of the 36 test failures were valid commands that do the wrong thing: `tar x` instead of `tar t`, `sed` without `-i`, a wrong `-A`/`-B`. The flag checker cannot see that class at all, and v2 still makes these mistakes.
- **It never runs anything, and you shouldn't run what it writes without reading it.** For "find big files number 25" it once wrote `… | xargs -0 rm`.
- **The listing helps, but the model still invents paths.** It only sees two levels of the cwd. When nothing in the listing matches, it can fall back on names from its training fixture: asked in `~/data/shell-assist-bench/data` for "the users spreadsheet", it wrote `data/users.csv`, which does not exist there. All training data came from one synthetic home directory, with renames and distractor entries mixed in. Paths outside the cwd (`/etc`, `~/.config`) work only when the request names them.
- **It can loop.** On long, odd requests the 0.5B model sometimes repeats itself until it hits the 128-token cap. Anything longer than 250 characters gets a warning.
- **Bash syntax, Arch flavour.** It was trained on bash commands for an Arch machine (`pacman`, GNU tools). zsh-only syntax, other distros' package managers and BSD userlands are out of its training data.
- **The flag checker warns and never blocks.** Out of sample it had precision 0.55, recall 0.72, and falsely rejected about 2.5% of valid commands, so some warnings are wrong. It checks options only: not `sed` scripts, not positional arguments, not semantics. Tools without man pages are not checked.
- **Unknown tools get only their man page.** A tool name that came from the model is never executed on the host. Its `--help` is read only inside bubblewrap (`--unshare-all`), and when bwrap is missing, from the man page alone. About 100 common tools get `--help` harvested directly at install.
- **CPU only.** `gpu_layers` exists, but the pinned llama.cpp build has no GPU backend. At 0.28 s per answer the GPU wasn't worth a 230 MB CUDA tarball.
- **x86-64 Linux with systemd --user and zsh.** On other architectures the installer builds llama.cpp from source (needs git, cmake, a C++ compiler). Without a systemd user session, only `mode = "fresh"` works. No bash or fish widget.
- **Idle mode needs `systemd-socket-proxyd`**, found in `/usr/lib/systemd` or `/lib/systemd`. If it is missing, setup says so; use resident.
- **One request at a time per terminal.** Two terminals asking at once share the server (2 slots).
- **Model RAM: about 630 MiB RSS while loaded.** In fresh mode that is only during a request, but every request pays 0.4–0.5 s of loading.

## Files

| Path | What |
|---|---|
| `src/nl2cmd/prompts.py` | prompt formats v1 and v2, copied verbatim from shell-assist-bench |
| `src/nl2cmd/context.py` | the cwd listing for prompt v2, with request-aware selection in large directories |
| `src/nl2cmd/flagcheck.py` | the bench's flag checker, with host-side harvesting, a per-tool cache and the bashlex table cache |
| `src/nl2cmd/backend.py` | llama-server client, fresh-mode server, retry loop |
| `src/nl2cmd/lifecycle.py` | setup/update/remove, units, `.zshrc` line |
| `src/nl2cmd/assets.py` | pinned llama.cpp and model (URL, sha256) |
| `zsh/nl2cmd-widget.zsh` | the ZLE widget and the shell-start hook |
| `lifecycle.sh` | ownbox entry point: venv, then `nl2cmd setup/update/remove` |

## License

MIT
