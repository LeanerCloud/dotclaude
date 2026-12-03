---
name: agent-handover
description: Hand work between agents (Claude, agy, Codex) in herdr tabs. Write a handover doc, launch the successor next to you, shadow and agree, swap writers, reverse-shadow until the old agent signs off. Use when told to hand over or replace an agent, or on the incoming side.
---

# Agent handover

Hands a live piece of work to a successor agent with no lost state and no micromanaging prompts.
The handover doc is the single source of truth. The two agents run side by side in adjacent herdr
tabs. First the successor shadows the predecessor. Then they swap, and the predecessor shadows the
successor until it is satisfied. They approve each other's sensible actions throughout.

The script is `~/.claude/scripts/agent-handover.sh` with subcommands `launch`, `ping`, `pending`,
`approve` and `retire`. The doc is `~/.claude/handovers/<old-name>.md` on the host where the work
runs.

## Phases

The doc's `status` line tracks the phase. The table says who may write in each one.

| status | Writer | The other agent |
|---|---|---|
| `writing` | old | not started |
| `shadowing` | old | new: reads the doc, verifies live state, asks, proposes |
| `swapped` | new | old: reviews every step, objects early |
| `complete` | new | old: idle, tab closed by `retire` |

There is exactly one writer at a time. The writer is the only agent that edits files, commits,
pushes, comments on PRs or issues, or runs anything with side effects. The other agent reads,
checks and advises.

The handover doc is the exception. Both agents write to it, but each one appends only to its own
sections:
- Old agent: the header and the template sections, `## Answers`, `## Swap`, `## Sign-off`.
- New agent: `## Incoming review`, `## Shadow log`, and the dated status sections.
- Both: `## Agreed plan`. The current writer edits it, and the other agent appends its
  acknowledgement.

## Outgoing (old agent)

1. **Checkpoint.** Start no new work. Let background agents and shells reach a safe point, or
   record what each one was doing and how to restart it. Save every change to disk. Commits are
   optional, but nothing may exist only in memory, a subagent or a terminal buffer.
2. **Name yourself** if `herdr agent get "$HERDR_PANE_ID"` shows no name:
   `herdr agent rename "$HERDR_PANE_ID" <name>`. The script refuses unnamed agents.
3. **Write the doc** from the template below. Take `old_tab` and `old_pane` from `$HERDR_TAB_ID`
   and `$HERDR_PANE_ID`. Verify each state claim live (git, `gh`, CI, `ps`) as you write it.
4. **Launch** with `agent-handover.sh launch <doc>`. It opens the successor's tab right after
   yours, starts it and briefs it. Once the briefing succeeds, it sets `status: shadowing`. Exit 2
   means the new agent is blocked on a trust or login prompt. Check `agent-handover.sh pending
   <doc>`. If it shows `TRUST` for the owner's repo, run `agent-handover.sh approve <doc> TRUST`.
   Otherwise report it in one line. Then run `launch --prompt-only <doc>`.
5. **Shadowing.** Keep driving the work. Answer the new agent's questions under `## Answers` and
   fix any gaps it finds. Converge on `## Agreed plan`, signed by both, within at most 3 rounds.
6. **Swap.** When the plan is agreed and the doc is complete, bring the work to a clean pause point.
   Set `status: swapped`, add `## Swap` with the time and the exact state you are handing over, and
   run `agent-handover.sh ping <doc> "swapped: you drive now"`. From here on, you are read-only.
7. **Reverse shadowing.** Watch each step the new agent logs: read its diffs, commits, CI and pane.
   Object through `ping` when it drifts from the plan or misses context only you have. The new
   agent now decides. An objection still open after 2 exchanges is recorded as dissent in the
   doc (or goes to the owner if it is owner-only), and it does not hold up sign-off. Stay until
   you consider the work in good hands. That means at least the first agreed task has landed or
   checkpointed, and every objection is resolved or recorded.
8. **Sign off.** Add `## Sign-off` (what you checked, any residual concerns), set
   `status: complete`, and go idle.

## Incoming (new agent)

1. Read the doc fully, then the project `AGENTS.md`/`CLAUDE.md`. Verify the live state it
   describes, because things may have moved.
2. **Shadowing.** Write `## Incoming review` with discrepancies, questions and a proposed plan, then
   `ping`. Do not write to the work yet. Converge on `## Agreed plan`. If you still disagree after
   3 rounds, the old agent decides, because it still drives. Record your dissent next to the
   decision. Owner-only items go to the owner, with options.
3. **After the swap**, you are the writer. Execute the agreed plan. After each meaningful step, add
   a one-line entry under `## Shadow log` and `ping` the old agent. Treat its objections as review
   findings: fix them, or answer with evidence.
4. **Retire the predecessor** with `agent-handover.sh retire <doc>` once `status: complete`. If the
   old agent stays silent for 2 hours after your last ping, or has exited, record that in the doc
   and run `retire --stale <doc>`. Retire checks the status, that the tab has a single pane, and
   that the pane holds the old agent (or no agent at all, with `--stale`). Then it closes exactly
   that tab. Never close any other tab.
5. Continue to completion. At the end of each work session, append a dated status section to the
   doc.

## Approving each other

Either agent may get stuck on a permission prompt. Each one checks its partner's pane whenever it
pings or is pinged, and at least every few minutes while the other is working:
`agent-handover.sh pending <doc>` prints the partner's pending command (or `TRUST`). Decide, then
run `agent-handover.sh approve <doc> "<that exact text>"`. It re-reads the screen and presses the key
only if the same prompt is still waiting. As a backstop, it refuses and logs anything that matches
its destructive-command pattern. An empty `pending` means the format is unknown: read the pane
yourself and escalate.

- **Approve:** the prompt fits the current phase and the agreed plan, and it is folder trust for
  the owner's repo, a read-only command, a build or test, a normal git operation, or
  `reclaim-merged-worktrees.sh`.
- **Never approve, and escalate to the owner:** tenet 9 deletes, force pushes, `reset --hard`,
  `branch -D`, terraform apply or destroy, live-cloud or production changes, spending money,
  `gh pr merge --admin`, creating or deleting repos, a write by the non-writer, and anything unclear.
  Log held items to `~/.claude/handovers/held-approvals.md`.

Only approve your partner's pane. Fleet-wide approval is a separate approver agent per host.

## Coordinator (many tabs at once)

Send each agent one line: `Invoke the agent-handover skill as outgoing; successor kind agy.` The
skill does the rest. Do not write per-agent briefs. A remote host (e.g. `oma` over ssh) runs its
own handovers locally. The script does not reach across hosts.

## Doc template

```markdown
<!-- handover
old_name: <herdr agent name>
old_kind: claude|agy|codex|...
old_tab: <herdr tab id, e.g. w1:t7R>
old_pane: <herdr pane id>
cwd: <absolute path>
successor_kind: agy|claude|codex|...
successor_name: <new herdr agent name, e.g. agy-mslc>
status: writing
-->
# Handover: <name>

## Goal and definition of done
## Live state (verified <date>)   repos and worktrees: branch, HEAD, dirty files; PRs and CI; processes; cloud resources touched
## Done
## In progress and next steps (ordered, with exact commands)
## Decisions and why
## Blocked on the owner (each with options)
## Gotchas, paths, transcripts, plans
## Do not
```

`launch` fills in `successor_pane`.

## Gotchas

- Prompts sent over ssh lose single quotes and break on `<`, `>` and `$`. `ping` takes plain text
  only.
- After an account switch, older sessions can show "can't use thinking from another organization"
  and stop. Send them one more message.
- `done` in `herdr agent list` means the turn ended, not that the work is finished. Read the doc's
  `status`.
- If a swap stalls (the old agent idle at `shadowing` for more than 2 hours after a ping), the new
  agent records that and asks the owner. It does not take the writer role on its own.
