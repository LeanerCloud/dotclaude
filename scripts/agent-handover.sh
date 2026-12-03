#!/usr/bin/env bash
# Mechanics for the agent-handover skill (skills/agent-handover/SKILL.md). Local herdr only.
# usage: agent-handover.sh launch [--prompt-only] <doc>
#        agent-handover.sh ping <doc> <plain text>
#        agent-handover.sh pending <doc>
#        agent-handover.sh approve <doc> <exact pending command, or TRUST>
#        agent-handover.sh retire [--stale] <doc>
set -euo pipefail

# Backstop only: the agent decides what to approve; this refuses obvious destruction regardless.
HOLD='(^|[;&|] *|xargs +|exec +)(rm|rmdir|shred|unlink|mkfs|sudo)( |$)|git (clean|reset --hard|branch -[dD]|filter-repo|checkout -- |restore|stash (drop|clear)|update-ref -d|worktree remove)|git push.*( -f| -d| --delete| --force| --mirror| \+| :)|(terraform|tofu) (apply|destroy|import|state)|(aws|gcloud|az) .* (delete|terminate|remove|rm|rb|purchase|deregister|put|create|update|modify|apply)[a-z-]*( |$)|(aws|gcloud|az) .*--delete|(kubectl|helm) (delete|apply|uninstall|upgrade|install)|gh (pr merge|repo (create|delete|archive|edit)|release delete)|gh api .*-X *(delete|patch|post|put)|drop (table|database)|delete from|truncate|migrate reset|docker .*prune|chmod -R|dd if=|find .*-delete|\| *((ba|z)?sh|python3?|node|perl)( |$)'
HOLD_JOINED='push.*(--force|--mirror|--delete)|(aws|gcloud|az).*(--delete|purchase|terminate)|(^|[;&|])rm-|reset--hard|gitbranch-d|drop(table|database)|deletefrom|docker.*prune|(terraform|tofu)destroy'
LOGDIR="$HOME/.claude/handovers"

die() { echo "agent-handover: $*" >&2; exit 1; }

hdr() { # hdr <doc> <key>: value of <key> in the leading <!-- handover --> block
  tr -d '\r' <"$1" | awk -v k="$2" '/^<!-- handover/{f=1;next} /^-->/{exit} f && $1==k":"{sub(/^[^:]*: */,""); print; exit}'
}

set_hdr() { # set_hdr <doc> <key> <value>: replace or append the key inside the header block
  grep -q '^<!-- handover' "$1" || die "no <!-- handover header in $1"
  local tmp; tmp=$(mktemp)
  K="$2" V="$3" awk '
    /^<!-- handover/{f=1; print; next}
    f && /^-->/{ if(!done) print ENVIRON["K"]": "ENVIRON["V"]; f=0; print; next }
    f && $1==ENVIRON["K"]":"{ print ENVIRON["K"]": "ENVIRON["V"]; done=1; next }
    { print }' "$1" >"$tmp" && cat "$tmp" >"$1" && rm -f "$tmp"
}

need() {
  local v; v=$(hdr "$doc" "$1")
  [[ -n $v && $v != - && $v != null ]] || die "header key '$1' missing or unnamed in $doc"
  echo "$v"
}

partner_pane() { # the other agent's pane, seen from the caller's pane
  local old_pane new_pane me="${HERDR_PANE_ID:-}"
  old_pane=$(need old_pane); new_pane=$(need successor_pane)
  if [[ $me == "$old_pane" ]]; then echo "$new_pane"
  elif [[ $me == "$new_pane" ]]; then echo "$old_pane"
  else die "caller pane '${me:-unset}' is neither $old_pane nor $new_pane"; fi
}

agents_json() { herdr agent list; }
pane_status() { agents_json | jq -r --arg p "$1" '.result.agents[]|select(.pane_id==$p)|.agent_status'; }

move_after() { # move_after <tab> <anchor-tab>: place <tab> right after <anchor-tab>; non-fatal
  local idx
  idx=$(herdr tab list --workspace "${2%%:*}" | jq -r --arg a "$2" '[.result.tabs[].tab_id] | index($a) // empty')
  [[ -n $idx ]] || { echo "warn: anchor tab $2 not found; tab left in place" >&2; return 0; }
  python3 -I - "${HERDR_SOCKET_PATH:-$HOME/.config/herdr/herdr.sock}" "$1" "$((idx + 1))" <<'PY' || echo "warn: tab.move failed; tab left in place" >&2
import json, socket, sys
s = socket.socket(socket.AF_UNIX); s.connect(sys.argv[1])
s.sendall((json.dumps({"id": "mv", "method": "tab.move", "params": {"tab_id": sys.argv[2], "insert_index": int(sys.argv[3])}}) + "\n").encode())
r = json.loads(s.recv(65536).decode().splitlines()[0])
sys.exit(0 if "result" in r else 1)
PY
}

cmd_launch() {
  local prompt_only=0
  [[ ${1:-} == --prompt-only ]] && { prompt_only=1; shift; }
  doc=${1:?doc}; [[ -s $doc ]] || die "missing $doc"
  local kind name cwd old_tab old_name pane st
  kind=$(need successor_kind); name=$(need successor_name); cwd=$(need cwd)
  old_tab=$(need old_tab); old_name=$(need old_name); need old_pane >/dev/null
  if (( !prompt_only )); then
    [[ -z $(hdr "$doc" successor_pane) ]] || die "successor_pane already set; use --prompt-only"
    local out tab
    out=$(herdr tab create --workspace "${old_tab%%:*}" --cwd "$cwd" --label "$name" --no-focus)
    tab=$(jq -r .result.tab.tab_id <<<"$out"); pane=$(jq -r .result.root_pane.pane_id <<<"$out")
    set_hdr "$doc" successor_pane "$pane"
    move_after "$tab" "$old_tab"
    if [[ $kind == claude ]]; then set -- -- -n "$name"; else set --; fi
    herdr agent start "$name" --kind "$kind" --pane "$pane" --timeout 60000 "$@" >/dev/null 2>&1 || true
  fi
  pane=$(need successor_pane)
  st=$(pane_status "$pane")
  if [[ $st == blocked || -z $st ]]; then
    echo "$name in $pane is '${st:-not detected}' (trust or login prompt); resolve it, then: launch --prompt-only $doc"
    exit 2
  fi
  herdr agent prompt "$pane" "Invoke the agent-handover skill as the incoming agent. Your handover doc is $doc. $old_name still drives until it sets status swapped; shadow it until then." |
    jq -e '.result' >/dev/null || die "prompt to $name failed"
  set_hdr "$doc" status shadowing
  echo "launched $name in $pane next to $old_tab; status shadowing"
}

cmd_ping() {
  doc=${1:?doc}; shift; local text="$*" target
  [[ $text != *[\'\"\$\<\>\`]* ]] || die "ping text must be plain (no quotes, \$, <, >, backticks)"
  target=$(partner_pane)
  herdr agent prompt "$target" "agent-handover $doc: $text" | jq -e '.result' >/dev/null || die "ping to $target failed"
  echo "pinged $target"
}

screen_request() { # "TRUST", or the command of the prompt that is actually waiting; empty if unknown
  # Anchors on the last cursor line (the live menu), requires its question right above the options,
  # and reads only the block that question closes. Stale prompts higher up are never considered.
  herdr pane read "$1" --source visible | tr -d '\r' | awk '
    { line[NR] = $0 }
    END {
      for (L = NR; L > 0 && line[L] !~ /^ *[>❯] /; L--) ;
      if (L == 0) exit
      if (line[L] ~ /Yes, I trust this folder|No, exit/) {
        for (i = L - 8; i < L; i++) if (i > 0 && line[i] ~ /Do you trust|you created or one you trust/) { print "TRUST"; exit }
        exit
      }
      if (line[L] !~ /^ *[>❯] *1\. Yes/) exit
      for (E = L - 1; E > 0 && E >= L - 6 && line[E] ~ /^ *([0-9]+\.|$)/; E--) ;
      q = line[E]
      if (q ~ /Run this command\?/) head = "Requesting permission for:"
      else if (q ~ /Do you want to proceed\?/) head = "^ *Bash command"
      else exit
      for (S = E - 1; S > 0 && S >= E - 12 && line[S] !~ head; S--)
        if (line[S] ~ /Run this command\?|Do you want to proceed\?|^ *[>❯] |^ *Tool use/) exit
      if (S == 0 || line[S] !~ head) exit
      for (i = S + 1; i < E; i++) if (line[i] ~ /[^ ]/) { t = line[i]; sub(/^ +/, "", t); out = out (out ? " " : "") t }
      print out
    }'
}

cursor_line() { herdr pane read "$1" --source visible | tr -d '\r' | grep -E '^ *[>❯] ' | tail -1; }

cmd_pending() {
  doc=${1:?doc}; local p req; p=$(partner_pane)
  req=$(screen_request "$p")
  echo "partner $p [$(pane_status "$p")]: ${req:-nothing parseable pending}"
}

cmd_approve() {
  doc=${1:?doc}; local expected=${2:?exact pending command (or TRUST) you decided to approve}
  local p req; p=$(partner_pane); mkdir -p "$LOGDIR"
  req=$(screen_request "$p")
  [[ -n $req ]] || die "nothing parseable pending in $p; inspect it with herdr pane read"
  [[ $req == "$expected" ]] || die "pending request in $p is now '$req', not '$expected'"
  # A command wrapped mid-word joins as "ma in --for ce"; also check it with the spaces removed.
  if [[ $req != TRUST ]] && { grep -Eiq -e "$HOLD" <<<"$req" || tr -d ' ' <<<"$req" | grep -Eiq -e "$HOLD_JOINED"; }; then
    echo "- $(date '+%F %T') $p: \`$req\`" >>"$LOGDIR/held-approvals.md"
    die "held for the owner: $req"
  fi
  if [[ $req == TRUST ]]; then
    [[ $(cursor_line "$p") == *"Yes, I trust"* ]] || herdr pane send-keys "$p" Down >/dev/null # Claude preselects "No, exit"
    [[ $(cursor_line "$p") == *"Yes, I trust"* ]] || die "cannot put the cursor on 'Yes, I trust' in $p"
  fi
  [[ $(screen_request "$p") == "$req" && $(pane_status "$p") == blocked ]] || die "screen in $p changed; not approving"
  herdr pane send-keys "$p" Enter >/dev/null
  echo "$(date '+%F %T') approved in $p: $req" >>"$LOGDIR/approvals.log"
  echo "approved in $p: $req"
}

cmd_retire() {
  local stale=0
  [[ ${1:-} == --stale ]] && { stale=1; shift; }
  doc=${1:?doc}; local st old_tab old_name old_pane names panes
  st=$(need status); old_tab=$(need old_tab); old_name=$(need old_name); old_pane=$(need old_pane)
  [[ $st == complete || ( $stale == 1 && $st == swapped ) ]] || die "status is '$st'; retire needs complete (or --stale after swapped)"
  panes=$(herdr tab list --workspace "${old_tab%%:*}" | jq -r --arg t "$old_tab" '.result.tabs[]|select(.tab_id==$t)|.pane_count')
  [[ -n $panes ]] || die "tab $old_tab not found"
  [[ $panes == 1 ]] || die "tab $old_tab has $panes panes; close it by hand"
  names=$(agents_json | jq -r --arg t "$old_tab" '[.result.agents[]|select(.tab_id==$t)|.name // "-"]|unique|join(",")')
  if [[ $names == "$old_name" ]]; then :
  elif (( stale )) && [[ -z $names ]] && [[ -z $(pane_status "$old_pane") ]]; then :
  else die "tab $old_tab runs '${names:-nothing}', not $old_name; refusing to close"; fi
  herdr tab close "$old_tab" | jq -e '.result' >/dev/null
  echo "closed $old_tab ($old_name)"
}

sub=${1:-}; shift || true
case $sub in
  launch) cmd_launch "$@" ;;
  ping) cmd_ping "$@" ;;
  pending) cmd_pending "$@" ;;
  approve) cmd_approve "$@" ;;
  retire) cmd_retire "$@" ;;
  *) sed -n '2,7p' "$0"; exit 1 ;;
esac
