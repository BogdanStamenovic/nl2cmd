# nl2cmd ZLE widget. Sourced by the generated ~/.local/share/nl2cmd/nl2cmd.zsh, which sets
# NL2CMD_PY, NL2CMD_KEY, NL2CMD_FORCE_KEY and NL2CMD_WARM_UNIT first.
# The widget only ever writes text into the line buffer; it never runs what the model wrote.

autoload -Uz read-from-minibuffer
zmodload -F zsh/datetime p:EPOCHREALTIME 2>/dev/null

_nl2cmd_widget() {
  emulate -L zsh
  local request=$BUFFER line cmd= err= rc
  local -a warns
  if [[ -z ${request//[[:space:]]/} ]]; then
    local REPLY=
    # ^G or ^C inside the minibuffer aborts it; nothing is changed.
    read-from-minibuffer 'nl2cmd> ' || { zle -M ''; return 0 }
    request=$REPLY
    [[ -z ${request//[[:space:]]/} ]] && { zle -M ''; return 0 }
  fi
  if [[ ! -x $NL2CMD_PY ]]; then
    zle -M "nl2cmd: not installed ($NL2CMD_PY missing)"
    return 1
  fi
  # Ctrl-C reaches the client (same process group) and kills it; this trap keeps zsh from
  # also discarding the line, so the buffer survives a cancel unchanged.
  setopt localtraps
  trap ':' INT
  zle -M "nl2cmd: thinking... (Ctrl-C cancels)"
  zle -R
  local out t0=$EPOCHREALTIME
  out=$("$NL2CMD_PY" -m nl2cmd ask --zle -- "$request" </dev/null 2>/dev/null)
  rc=$?
  if (( rc >= 128 )) || [[ -z $out && $rc -ne 0 ]]; then
    zle -M "nl2cmd: cancelled"
    return 1
  fi
  for line in "${(@f)out}"; do
    case $line in
      (C*) cmd=${line#C} ;;
      (W*) warns+=("${line#W}") ;;
      (E*) err=${line#E} ;;
    esac
  done
  if [[ -n $err || -z $cmd ]]; then
    zle -M "nl2cmd: ${err:-no command produced}"
    return 1
  fi
  # one undo step back to the original line
  zle split-undo
  BUFFER=$cmd
  CURSOR=$#BUFFER
  local took=
  [[ -n $NL2CMD_TIMING ]] && took=" [$(printf %.2f $(( EPOCHREALTIME - t0 ))) s]"
  if (( $#warns )); then
    zle -M "nl2cmd warning (check before running): ${(j:; :)warns}$took"
  else
    zle -M "${took# }"
  fi
}
zle -N nl2cmd _nl2cmd_widget

# Bind only if the key is free (or already ours), unless force_key is set.
() {
  local km cur
  for km in emacs viins; do
    cur=$(bindkey -M $km -- "$NL2CMD_KEY" 2>/dev/null)
    cur=${cur##* }
    if [[ $cur == (undefined-key|nl2cmd|) || $NL2CMD_FORCE_KEY == 1 ]]; then
      bindkey -M $km -- "$NL2CMD_KEY" nl2cmd
    else
      typeset -g NL2CMD_KEY_CLASH="$km:$cur"
    fi
  done
}

# Warm the model server when an interactive terminal opens. Fire and forget: the shell does
# not wait, and scripts or `zsh -c` never trigger it.
if [[ -n $NL2CMD_WARM_UNIT && -o interactive && -t 0 && -z $ZSH_EXECUTION_STRING ]]; then
  { systemctl --user start --no-block -- ${=NL2CMD_WARM_UNIT} >/dev/null 2>&1 } &!
fi
