#!/usr/bin/env bash
# Free all GPU memory held by local LLM runtimes. Stopping a systemd unit ends
# its model workers (KillMode=control-group); LM Studio keeps its daemon but
# unloads every model. The notification says what was stopped, what failed and
# which units could not be checked.
set -u
freed=() failed=() unknown=()
for unit in llama-server ollama vllm strata; do
  # A unit that is running or starting is stopped. is-active exits 3 for any
  # other state (inactive, failed, ...) and 4 for no such unit; anything else
  # (e.g. no user bus) means the state is unknown: reported, not taken as "off".
  state="$(timeout 10 systemctl --user is-active "$unit.service" 2>/dev/null)"
  rc=$?
  case "$state" in
    active|activating|reloading|refreshing) ;;
    *) case $rc in
         3|4) continue ;;
         *) unknown+=("$unit"); continue ;;
       esac ;;
  esac
  if timeout 60 systemctl --user stop "$unit.service" 2>/dev/null; then
    freed+=("$unit")
  else
    failed+=("$unit")
  fi
done
lms_bin="$(command -v lms || echo "$HOME/.lmstudio/bin/lms")"
if [[ -x "$lms_bin" ]] && pgrep -u "$(id -u)" -f "lm-studio --run-as-service|\.lmstudio/extensions" >/dev/null; then
  if timeout 60 "$lms_bin" unload --all >/dev/null 2>&1; then freed+=("LM Studio models"); else failed+=("LM Studio"); fi
fi
# Stop Strata started via `strata launch` only if the binary stays inside its own terminal folder
# (never execute /usr/bin/strata, which can be an unrelated file manager) and our own server runs.
if [[ "${XDG_DATA_HOME:-}" == /* ]]; then strata_data="$XDG_DATA_HOME/strata"; else strata_data="$HOME/.local/share/strata"; fi
strata_bin="$strata_data/terminal/current/bin/strata"
if [[ -x "$strata_bin" ]] && pgrep -u "$(id -u)" -f "strata.*(serve\.server|serve/server\.py)|(serve\.server|serve/server\.py).*strata" >/dev/null; then
  strata_root="$(realpath -e "$strata_data/terminal" 2>/dev/null || true)"
  strata_real="$(realpath -e "$strata_bin" 2>/dev/null || true)"
  if [[ -n "$strata_root" && -n "$strata_real" && "$strata_real" == "$strata_root"/* ]]; then
    if timeout 60 "$strata_bin" launch --stop >/dev/null 2>&1; then freed+=("Strata"); else failed+=("Strata"); fi
  fi
fi
list() { local IFS=,; echo "$*" | sed 's/,/, /g'; }
if ((${#failed[@]} + ${#unknown[@]})); then
  title="GPU memory not fully freed" body=""
  ((${#failed[@]})) && body+="Could not stop: $(list "${failed[@]}"). "
  ((${#unknown[@]})) && body+="Could not check: $(list "${unknown[@]}") (systemctl --user did not answer). "
  ((${#freed[@]})) && body+="Stopped: $(list "${freed[@]}")."
  body="${body% }"
elif ((${#freed[@]})); then
  title="GPU memory freed" body="Stopped: $(list "${freed[@]}")."
else
  title="Nothing to free" body="No llama-server, Ollama, vLLM or Strata user service and no LM Studio or Strata models are running. Servers started by hand must be stopped where they run."
fi
notify-send -a "LLM Monitor" "$title" "$body" 2>/dev/null || true
((${#failed[@]} + ${#unknown[@]} == 0))
