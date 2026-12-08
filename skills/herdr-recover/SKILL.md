---
name: herdr-recover
description: Restart crashed herdr tabs after a server crash or OOM kill. Discovers prior agy sessions and loop panes, resumes conversations with mounts, and verifies live state.
---

# Herdr Recover - restart crashed tabs after a server crash or OOM kill

Recovers crashed `agy` agent tabs and background shell loop panes in the active herdr workspace using `~/.claude/scripts/herdr-recover.py`, without disturbing your own pane, already-live agents, or plain utility shells.

## 1. Preconditions

1. Confirm you are inside a Herdr pane (`test "${HERDR_ENV:-}" = 1`) and check `herdr status` (run outside sandbox if `~/.config/herdr/herdr.sock` is not mounted).
2. Check why the previous session died and verify current headroom before spawning agents:
   - `free -m` (avoid launching if swap is saturated or `MemAvailable` is below `1500 MB`)
   - `journalctl --since "30 min ago" --no-pager -g "herdr|oom|Killed|SEGV|ABRT"`
   - If `systemd-oomd` killed `herdr` inside a terminal scope or `herdr-headless.service`, note whether the current `herdr server` lacks `ManagedOOMPreference=omit`.

## 2. Dry-run discovery

Run the recovery script in dry-run mode (the default) outside the sandbox so it can reach `~/.config/herdr/herdr.sock`, `~/.config/herdr/session-snapshots/`, and `http://$ANTIGRAVITY_LS_ADDRESS`:

```bash
python3 ~/.claude/scripts/herdr-recover.py
```

The script automatically:
- Reads the newest pre-crash file in `~/.config/herdr/session-snapshots/` containing `agent_name` entries (falling back to tab labels starting with `agy-`).
- Matches each agent to its saved conversation via overrides, `~/.claude/handovers/*.md` (`successor_name`), or `ConversationService/ListConversations` title/summary match.
- Discovers `.git` common directories under `~/.claude/worktrees/` and applies `--add-dir` mounts only to panes rooted in `~/.claude/worktrees` (or explicitly configured with `add_worktree_dirs: true`).
- Marks conversations updated within `--active-within-hours` (default `2.0`) to receive a resume prompt, and older ones to resume idle.

If any tab prints `UNMATCHED`, supply `--map <agent>=<conversation_id>` or add it to `agent_overrides` in the local config.

## 3. Optional per-host config

Store machine-specific loop panes, extra mounts, or overrides in `~/.config/herdr/recover.json` (never commit host-specific IDs to `dotclaude`):

```json
{
  "extra_add_dirs": ["~/src/example-data"],
  "agent_overrides": {
    "agy-coordinator": {
      "conversation_id": "<uuid>",
      "add_worktree_dirs": false,
      "send_resume_prompt": false
    }
  },
  "loops": [
    {
      "tab_label": "pr-review-sweep",
      "pane_index": 0,
      "pgrep": "pr-review-loop\\.sh",
      "cmd": "bash ~/.claude/scripts/pr-review-loop.sh"
    }
  ]
}
```

`pane_index` indexes panes in `herdr api snapshot` layout order (e.g., `1` for the right pane of a horizontal split).

## 4. Apply recovery

Once the dry-run plan looks right, run:

```bash
python3 ~/.claude/scripts/herdr-recover.py --apply
```

Flags:
- `--jobs 2 --stagger 2.5 --mem-floor-mb 1500`: conservative defaults to prevent `systemd-oomd` PSI spikes.
- `--no-prompt`: resume conversations without sending the post-crash resume prompt.
- `--no-loops`: skip restarting configured loop panes.
- `--config <path>`, `--workspace <id>`, `--extra-dir <path>`, `--map <agent>=<conv_id>`.

Execution order:
1. Starts `agy` agents in staggered batches with `herdr agent start <name> --kind agy --pane <pane> --timeout 90000 -- --conversation <id> [--add-dir ...]`, automatically accepting folder-trust dialogs and sending resume prompts where flagged.
2. Starts configured loop panes AFTER all `agy` agents finish (so an approval loop never races startup trust dialogs), skipping any process already matching `pgrep -f`.

## 5. Verify live state and report

After `--apply` exits `0`:
1. `herdr agent list` - confirm all expected agents are live (`idle` or `working`) and none remain `blocked` on trust prompts. If one is stuck, inspect with `herdr pane read <pane> --source visible`.
2. `pgrep -af "<loop-pattern>"` - confirm background loop processes are running.
3. `free -m` - confirm available RAM and swap headroom remain healthy.

Report a concise table of restarted `agy` tabs, restarted loop panes, and untouched panes, plus the crash cause if found.

## Gotchas

- Never run `herdr server stop` or touch your own pane (`$HERDR_PANE_ID`).
- Do not pass `--dangerously-skip-permissions` or `--model` when resuming a saved `--conversation`.
- Always check `herdr-recover.py` dry-run output before `--apply` if new tabs were added since the last snapshot.
