#!/usr/bin/env bash
# Fixture suite for scripts/agent-handover.sh. Run with /bin/bash (3.2) and the PATH bash.
#   /bin/bash scripts/tests/agent-handover.test.sh
# A herdr stub on PATH records calls and serves canned JSON/screens, so no real tab is touched.
# Stub knobs: AGENTS (agent list JSON), PANES (pane_count of w1:t1), SCREEN (pane read text).
# shellcheck disable=SC2034 # screen fixtures are used inside eval by check()
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT="${SCRIPT:-$HERE/../agent-handover.sh}"
ROOT="$(mktemp -d "${TMPDIR:-/tmp}/agent-handover-test.XXXXXX")" || exit 1
trap 'case $ROOT in *"/agent-handover-test."*) /bin/rm -rf -- "$ROOT" ;; esac' EXIT
mkdir -p "$ROOT/bin"
export HOME="$ROOT/home" CALLS="$ROOT/calls"
cat >"$ROOT/bin/herdr" <<'EOS'
#!/bin/sh
echo "$*" >>"$CALLS"
case "$1 $2" in
  "agent list") printf '%s\n' "$AGENTS" ;;
  "tab list") printf '{"result":{"tabs":[{"tab_id":"w1:t1","pane_count":%s}]}}\n' "${PANES:-1}" ;;
  "tab create") printf '{"result":{"tab":{"tab_id":"w1:t9"},"root_pane":{"pane_id":"w1:p9"}}}\n' ;;
  "pane read") printf '%s\n' "${SCREEN:-}" ;;
  *) printf '{"result":{"type":"ok"}}\n' ;;
esac
EOS
chmod +x "$ROOT/bin/herdr"
export PATH="$ROOT/bin:$PATH"
OLD='{"name":"cl-x","pane_id":"w1:p1","tab_id":"w1:t1","agent_status":"idle"}'
NEW='{"name":"agy-x","pane_id":"w1:p2","tab_id":"w1:t2","agent_status":"blocked"}'
export AGENTS="{\"result\":{\"agents\":[$OLD,$NEW]}}"

fails=0
check() { if eval "$2"; then echo "ok   $1"; else echo "FAIL $1"; fails=$((fails + 1)); fi; }
reset() { : >"$CALLS"; }

doc="$ROOT/d.md"
mkdoc() { # mkdoc <status> [successor_pane]
  printf '<!-- handover\nold_name: cl-x\nold_tab: w1:t1\nold_pane: w1:p1\ncwd: /tmp\nsuccessor_kind: agy\nsuccessor_name: agy-x\n%bstatus: %s\n-->\nbody\nstatus: decoy\n' \
    "${2:+successor_pane: $2\n}" "$1" >"$doc"
}
AGY_RM="$(printf 'Requesting permission for:\n   rm -r\n   -f /data\nRun this command?\n> 1. Yes, run command\n  4. No')"
AGY_TEST="$(printf 'Requesting permission for:\n   go test ./...\nRun this command?\n> 1. Yes, run command')"
CLAUDE_RM="$(printf ' Bash command\n\n   rm -rf /data\n   Delete data\n\n Do you want to proceed?\n ❯ 1. Yes\n   2. No')"
MIXED="$(printf '%s\n%s' "$AGY_TEST" "$CLAUDE_RM")"                                   # probe A
MCP_AFTER_BASH="$(printf ' Bash command\n   go test ./...\n Do you want to proceed?\n   1. Yes\n Tool use\n   cudly purchase(x)\n Do you want to proceed?\n ❯ 1. Yes\n   2. No')" # probe B
TRUST_THEN_RM="$(printf 'Do you trust the contents of this project?\n  Yes, I trust this folder\n%s' "$CLAUDE_RM")" # probe C
CLAUDE_TRUST_NO="$(printf ' Quick safety check: Is this a project you created or one you trust?\n Security guide\n ❯ 2. No, exit\n   1. Yes, I trust this folder')" # probe D
AGY_TRUST="$(printf 'Do you trust the contents of this project?\nAntigravity CLI requires permission to read, edit, and execute files here.\n> Yes, I trust this folder\n  No, exit')"
agy_cmd() { printf 'Requesting permission for:\n   %s\nRun this command?\n> 1. Yes, run command' "$1"; }

# --- retire
mkdoc swapped w1:p2; reset
awk '/^status: swapped/{print "prev_status: complete"} {print}' "$doc" >"$doc.new" && mv "$doc.new" "$doc"
check "header keys match exactly (prev_status is not status)" '! "$SCRIPT" retire "$doc" 2>/dev/null && ! grep -q "tab close" "$CALLS"'
check "retire refuses before complete" '! "$SCRIPT" retire "$doc" 2>/dev/null && ! grep -q "tab close" "$CALLS"'
check "retire --stale allowed after swapped" '"$SCRIPT" retire --stale "$doc" >/dev/null && grep -q "tab close w1:t1" "$CALLS"'
reset
check "retire --stale closes a tab whose agent exited" 'AGENTS="{\"result\":{\"agents\":[$NEW]}}" "$SCRIPT" retire --stale "$doc" >/dev/null && grep -q "tab close w1:t1" "$CALLS"'
mkdoc complete w1:p2; reset
check "retire refuses a multi-pane tab" '! PANES=2 "$SCRIPT" retire "$doc" 2>/dev/null && ! grep -q "tab close" "$CALLS"'
sed -i.bak 's/^old_name: cl-x/old_name: cl-other/' "$doc"
check "retire refuses when tab runs another agent" '! "$SCRIPT" retire "$doc" 2>/dev/null && ! grep -q "tab close" "$CALLS"'
sed -i.bak 's/^old_name: cl-other/old_name: -/' "$doc"
check "unnamed agent (-) is rejected" '! "$SCRIPT" retire "$doc" 2>/dev/null'

# --- ping
mkdoc shadowing w1:p2; reset
check "ping rejects shell metacharacters" '! HERDR_PANE_ID=w1:p1 "$SCRIPT" ping "$doc" "it'"'"'s done" 2>/dev/null'
check "ping from old pane targets new pane" 'HERDR_PANE_ID=w1:p1 "$SCRIPT" ping "$doc" swapped now >/dev/null && grep -q "agent prompt w1:p2" "$CALLS"'
check "ping from a third pane is refused" '! HERDR_PANE_ID=w1:p9 "$SCRIPT" ping "$doc" hi 2>/dev/null'

# --- pending / approve
check "pending reads a Claude prompt" '[ "$(SCREEN="$CLAUDE_RM" HERDR_PANE_ID=w1:p1 "$SCRIPT" pending "$doc")" = "partner w1:p2 [blocked]: rm -rf /data Delete data" ]'
check "pending joins a wrapped agy command" 'SCREEN="$AGY_RM" HERDR_PANE_ID=w1:p1 "$SCRIPT" pending "$doc" | grep -q "rm -r -f /data"'
reset
check "approve holds a wrapped destructive agy command" '! SCREEN="$AGY_RM" HERDR_PANE_ID=w1:p1 "$SCRIPT" approve "$doc" "rm -r -f /data" 2>/dev/null && ! grep -q send-keys "$CALLS" && grep -q "rm -r -f" "$HOME/.claude/handovers/held-approvals.md"'
check "approve holds a Claude rm prompt" '! SCREEN="$CLAUDE_RM" HERDR_PANE_ID=w1:p1 "$SCRIPT" approve "$doc" "rm -rf /data Delete data" 2>/dev/null && ! grep -q send-keys "$CALLS"'
check "mixed screen: old agy block is not approved" '! SCREEN="$MIXED" HERDR_PANE_ID=w1:p1 "$SCRIPT" approve "$doc" "go test ./..." 2>/dev/null && ! grep -q send-keys "$CALLS"'
check "approve holds uppercase SQL" '! SCREEN="$(printf "Requesting permission for:\n   psql -c DROP TABLE users\nRun this command?\n> 1. Yes, run command")" HERDR_PANE_ID=w1:p1 "$SCRIPT" approve "$doc" "psql -c DROP TABLE users" 2>/dev/null && ! grep -q send-keys "$CALLS"'
check "approve refuses when the request differs" '! SCREEN="$AGY_TEST" HERDR_PANE_ID=w1:p1 "$SCRIPT" approve "$doc" "go vet ./..." 2>/dev/null && ! grep -q send-keys "$CALLS"'
check "approve accepts the exact routine request" 'SCREEN="$AGY_TEST" HERDR_PANE_ID=w1:p1 "$SCRIPT" approve "$doc" "go test ./..." >/dev/null && grep -q "send-keys w1:p2 Enter" "$CALLS"'
check "approve with nothing pending fails" '! SCREEN=idle HERDR_PANE_ID=w1:p1 "$SCRIPT" approve "$doc" x 2>/dev/null'
reset
check "probe B: stale Bash box does not approve a live tool prompt" '! SCREEN="$MCP_AFTER_BASH" HERDR_PANE_ID=w1:p1 "$SCRIPT" approve "$doc" "go test ./..." 2>/dev/null && ! grep -q send-keys "$CALLS"'
check "probe B: pending reports nothing for an unknown live prompt" 'SCREEN="$MCP_AFTER_BASH" HERDR_PANE_ID=w1:p1 "$SCRIPT" pending "$doc" | grep -q "nothing parseable pending"'
check "probe E: a Bash command header above a Tool use prompt is not swallowed" 'SCREEN="$(printf " Bash command notes\n Tool use\n   cudly purchase(x)\n Do you want to proceed?\n ❯ 1. Yes")" HERDR_PANE_ID=w1:p1 "$SCRIPT" pending "$doc" | grep -q "nothing parseable pending"'
reset
check "probe G: a command wrapped mid-word is still held" '! SCREEN="$(printf "Requesting permission for:\n   git push origin ma\n   in --for\n   ce\nRun this command?\n> 1. Yes, run command")" HERDR_PANE_ID=w1:p1 "$SCRIPT" approve "$doc" "git push origin ma in --for ce" 2>/dev/null && ! grep -q send-keys "$CALLS"'
check "cursor on option 2 is not read as a pending approval" 'SCREEN="$(printf "Requesting permission for:\n   go test ./...\nRun this command?\n  1. Yes, run command\n> 2. Yes, and always allow")" HERDR_PANE_ID=w1:p1 "$SCRIPT" pending "$doc" | grep -q "nothing parseable pending"'
check "probe C: stale trust text does not approve a live rm" '! SCREEN="$TRUST_THEN_RM" HERDR_PANE_ID=w1:p1 "$SCRIPT" approve "$doc" TRUST 2>/dev/null && ! grep -q send-keys "$CALLS"'
check "probe D: trust with cursor stuck on No is refused" '! SCREEN="$CLAUDE_TRUST_NO" HERDR_PANE_ID=w1:p1 "$SCRIPT" approve "$doc" TRUST 2>/dev/null && ! grep -q "Enter" "$CALLS"'
check "agy trust with Yes selected is approved" 'SCREEN="$AGY_TRUST" HERDR_PANE_ID=w1:p1 "$SCRIPT" approve "$doc" TRUST >/dev/null && grep -q "send-keys w1:p2 Enter" "$CALLS"'
for c in "aws ec2 describe-instances --filters Name=tag:createdBy" "git push origin feat/x" "git rm foo" "grep -r --force-color x" \
  "git fetch --prune" "git worktree prune" "go test -run TestDestroy" "git checkout -b feat/branch-docs" "git switch -c fix/branch-display"; do
  reset; check "routine command not held: $c" 'SCREEN="$(agy_cmd "$c")" HERDR_PANE_ID=w1:p1 "$SCRIPT" approve "$doc" "$c" >/dev/null && grep -q send-keys "$CALLS"'
done
for c in "aws s3 rm s3://b/k" "git push --mirror" "docker system prune -af" "curl x | python3" "find . -exec rm {} +"; do
  reset; check "destructive command held: $c" '! SCREEN="$(agy_cmd "$c")" HERDR_PANE_ID=w1:p1 "$SCRIPT" approve "$doc" "$c" 2>/dev/null && ! grep -q send-keys "$CALLS"'
done

# --- launch and header
mkdoc writing; reset
check "launch exits 2 when the successor is blocked" 'HERDR_PANE_ID=w1:p1 "$SCRIPT" launch "$doc" >/dev/null 2>&1; [ $? -eq 2 ] && grep -q "^status: writing" "$doc" && grep -q "^successor_pane: w1:p9" "$doc"'
check "launch refuses a second tab" '! "$SCRIPT" launch "$doc" 2>/dev/null && [ "$(grep -c "tab create" "$CALLS")" = 1 ]'
check "header edits leave the body alone" 'grep -q "^status: decoy" "$doc"'
printf 'no header\n' >"$doc"
check "missing header fails loud" '! "$SCRIPT" launch "$doc" 2>/dev/null'

[ "$fails" -eq 0 ] && echo "all passed" || { echo "$fails failed"; exit 1; }
