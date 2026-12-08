#!/usr/bin/env python3
"""Recover crashed herdr agent tabs and background loop panes."""

import argparse, concurrent.futures, http.client, json, os, re, subprocess, sys, threading, time, urllib.error, urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

HANDOVER_RE = re.compile(r"^<!-- handover\n(.*?)\n-->", re.DOTALL)
STAGGER_LOCK = threading.Lock()
LAST_LAUNCH_TS = 0.0


def run_cmd(cmd: list[str], timeout: int = 20, check: bool = True) -> subprocess.CompletedProcess:
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if check and res.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)} failed ({res.returncode}): {res.stderr.strip() or res.stdout.strip()}")
    return res


def herdr_json(args: list[str], timeout: int = 20) -> dict:
    return json.loads(run_cmd(["herdr", *args], timeout=timeout).stdout)

def load_herdr_snapshot() -> dict:
    return herdr_json(["api", "snapshot"])["result"]["snapshot"]


def read_mem_status() -> tuple[int, int, int]:
    """Return (mem_available_mb, swap_total_mb, swap_used_mb) from /proc/meminfo."""
    vals = {p[0].rstrip(":"): int(p[1]) for ln in Path("/proc/meminfo").read_text().splitlines() if len(p := ln.split()) >= 2}
    st = vals.get("SwapTotal", 0) // 1024
    return vals.get("MemAvailable", 0) // 1024, st, max(0, st - vals.get("SwapFree", 0) // 1024)


def _walk_layout_panes(node: object, out: list[str]) -> None:
    if isinstance(node, dict) and "Pane" in node:
        out.append(str(node["Pane"]))
    elif isinstance(node, dict) and isinstance(node.get("Split"), dict):
        _walk_layout_panes(node["Split"].get("first"), out)
        _walk_layout_panes(node["Split"].get("second"), out)

def find_precrash_agents(snapshot_dir: Path, workspace_id: str) -> dict[tuple[str, int], dict]:
    """Return {(tab_custom_name, pane_index): info} from newest snapshot containing agent_name."""
    if not snapshot_dir.is_dir():
        return {}
    for path in sorted((p for p in snapshot_dir.glob("session-*.json") if p.is_file()), key=lambda p: (p.stat().st_mtime, p.name), reverse=True):
        try:
            data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            continue
        ws = next((w for w in ((data.get("workspaces") or []) if isinstance(data, dict) else []) if w.get("id") == workspace_id), None)
        mapping: dict[tuple[str, int], dict] = {}
        for tab in (ws or {}).get("tabs", []):
            tab_name = tab.get("custom_name")
            if not tab_name:
                continue
            panes, order = tab.get("panes", {}), []
            _walk_layout_panes(tab.get("layout"), order)
            order.extend(k for k in sorted(panes, key=lambda s: int(s) if s.isdigit() else 0) if k not in order)
            for idx, pid in enumerate(order):
                pinfo = panes.get(pid, {})
                if pinfo.get("agent_name"):
                    mapping[(tab_name, idx)] = {"agent_name": pinfo["agent_name"], "agent_kind": pinfo.get("managed_agent_kind") or "agy", "cwd": pinfo.get("cwd") or ""}
        if mapping:
            return mapping
    return {}


def discover_worktree_git_common_dirs(worktrees_dir: Path) -> list[str]:
    """Resolve sorted unique .git common dirs for linked worktrees under worktrees_dir."""
    if not worktrees_dir.is_dir():
        return []
    dirs: set[str] = set()
    for entry in os.scandir(worktrees_dir):
        try:
            git_file = Path(entry.path) / ".git"
            lines = git_file.read_text(encoding="utf-8", errors="replace").splitlines() if git_file.is_file() else []
            first = lines[0].strip() if lines else ""
            if not first.startswith("gitdir:"):
                continue
            raw = first.split(":", 1)[1].strip()
            gitdir = raw if os.path.isabs(raw) else os.path.normpath(os.path.join(entry.path, raw))
            cfile = Path(gitdir) / "commondir"
            clines = cfile.read_text(encoding="utf-8", errors="replace").splitlines() if cfile.is_file() else []
            rel = clines[0].strip() if clines else ""
        except OSError:
            continue
        common = os.path.realpath(os.path.normpath(os.path.join(gitdir, rel)) if rel else gitdir)
        parts = common.split(os.sep)
        target = os.sep.join(parts[: parts.index(".git") + 1]) if ".git" in parts else common
        if os.path.isdir(target):
            dirs.add(target)
    return sorted(dirs)


def worker_add_dirs(worktrees_dir: Path, extra_dirs: list[str], home: Path | None = None) -> list[str]:
    """Build deduped existing --add-dir paths for worktree-rooted worker agents."""
    base = home or Path.home()
    candidates = [str(base / ".claude"), str(base / "tmp-opencode"), str(base / ".cache")]
    for path in [*discover_worktree_git_common_dirs(worktrees_dir), *extra_dirs]:
        expanded = os.path.expanduser(path)
        if expanded not in candidates:
            candidates.append(expanded)
    return [d for d in candidates if os.path.exists(d)]


def load_handover_docs(handovers_dir: Path) -> dict[str, str]:
    """Map successor_name -> newest handover doc path."""
    if not handovers_dir.is_dir():
        return {}
    chosen: dict[str, tuple[float, str]] = {}
    for md in handovers_dir.glob("*.md"):
        try:
            text, mtime = (md.read_text(encoding="utf-8", errors="replace"), md.stat().st_mtime) if md.is_file() else ("", 0.0)
        except OSError:
            continue
        m = HANDOVER_RE.search(text)
        if not m:
            continue
        hdr = dict(line.split(":", 1) for line in m.group(1).splitlines() if ":" in line)
        succ = hdr.get("successor_name", "").strip()
        if succ and (succ not in chosen or (mtime, str(md)) > chosen[succ]):
            chosen[succ] = (mtime, str(md))
    return {k: v[1] for k, v in chosen.items()}


def list_agy_conversations(page_size: int = 40, max_pages: int = 5) -> list[dict]:
    """Fetch active conversations from Antigravity ConversationService."""
    addr, token = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip(), os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not addr or not token:
        print("warn: ANTIGRAVITY_LS_ADDRESS or ANTIGRAVITY_CSRF_TOKEN unset; skipping ConversationService", file=sys.stderr)
        return []
    url = f"http://{addr}/product.v1.ConversationService/ListConversations"
    headers = {"Content-Type": "application/json", "Connect-Protocol-Version": "1", "x-antigravity-csrf-token": token}
    convs, page_token = [], ""
    for _ in range(max_pages):
        body = {"pageSize": page_size, "includeArchived": False, **({"pageToken": page_token} if page_token else {})}
        req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, http.client.HTTPException, OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            print(f"warn: ConversationService unreachable: {exc}", file=sys.stderr)
            return convs
        convs.extend(data.get("conversations", []))
        page_token = data.get("nextPageToken", "")
        if not page_token:
            break
    if page_token:
        print(f"warn: ConversationService truncated after {max_pages} pages ({len(convs)} conversations)", file=sys.stderr)
    return convs


def _parse_iso_utc(ts: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00")) if ts else None
        return dt if (dt is None or dt.tzinfo) else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def match_conversation(
    agent_name: str, handover_doc: str | None, conversations: list[dict], overrides: dict[str, dict], active_within_hours: float, now_utc: datetime | None = None
) -> tuple[str | None, bool, str]:
    """Resolve (conv_id, should_prompt, reason) by override, handover doc, or agent name."""
    cutoff = (now_utc or datetime.now(timezone.utc)) - timedelta(hours=active_within_hours)
    ov = overrides.get(agent_name, {})
    by_id = {c.get("id"): c for c in conversations if c.get("id")}
    ordered = sorted(conversations, key=lambda c: _parse_iso_utc((c.get("state") or {}).get("updateTime") or "") or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    matched, reason = None, "unmatched"
    if ov.get("conversation_id"):
        cid = str(ov["conversation_id"])
        matched, reason = by_id.get(cid, {"id": cid, "state": {}}), "override"
    elif handover_doc:
        needle = f"/handovers/{os.path.basename(handover_doc)}"
        for conv in ordered:
            summary = (conv.get("state") or {}).get("summary") or ""
            if handover_doc in summary or needle in summary:
                matched, reason = conv, f"handover:{os.path.basename(handover_doc)}"
                break
    if matched is None and not ov.get("conversation_id"):
        pat = re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(agent_name)}(?![A-Za-z0-9_-])", re.IGNORECASE)
        for conv in ordered:
            title = (conv.get("annotations") or {}).get("title") or ""
            summary = (conv.get("state") or {}).get("summary") or ""
            if pat.search(title) or pat.search(summary):
                matched, reason = conv, "name-match"
                break
    if matched is None:
        return None, False, "unmatched"
    if isinstance(ov.get("send_resume_prompt"), bool):
        return matched["id"], ov["send_resume_prompt"], reason
    ut = _parse_iso_utc((matched.get("state") or {}).get("updateTime") or "")
    return matched["id"], bool(ut and ut >= cutoff), reason


def parse_trust_prompt(screen: str) -> dict | None:
    """Detect interactive folder-trust prompt in visible pane output."""
    lines = screen.splitlines()
    for i in range(len(lines) - 1, -1, -1):
        if re.match(r"^\s*[>❯]\s+", lines[i]):
            cur = lines[i]
            if ("Yes, I trust this folder" in cur or "No, exit" in cur) and any(k in "\n".join(lines[max(0, i - 10) : i + 3]) for k in ("Do you trust", "you created or one you trust")):
                return {"kind": "trust", "cursor_on_yes": "Yes, I trust" in cur}
            return None
    return None


def restart_agy_one(
    name: str, pane: str, conv_id: str, add_dirs: list[str], resume_msg: str | None, stagger_secs: float, mem_floor_mb: int, workspace_id: str
) -> tuple[str, str, str]:
    """Start one agy conversation in pane, handle trust prompt, and send optional resume prompt."""
    global LAST_LAUNCH_TS
    with STAGGER_LOCK:
        if LAST_LAUNCH_TS > 0:
            wait_s = stagger_secs - (time.monotonic() - LAST_LAUNCH_TS)
            if wait_s > 0:
                time.sleep(wait_s)
        avail_mb, _, _ = read_mem_status()
        if avail_mb < mem_floor_mb:
            return ("ERR", name, f"{pane} paused: MemAvailable={avail_mb} MB < {mem_floor_mb} MB")
        LAST_LAUNCH_TS = time.monotonic()

    cmd = ["herdr", "agent", "start", name, "--kind", "agy", "--pane", pane, "--timeout", "90000", "--", "--conversation", conv_id]
    for d in add_dirs:
        cmd.extend(["--add-dir", d])
    res = run_cmd(cmd, timeout=110, check=False)
    if res.returncode != 0:
        time.sleep(1.5)
    agent_info = None
    for _ in range(10):
        parsed = parse_trust_prompt(run_cmd(["herdr", "pane", "read", pane, "--source", "visible"], timeout=15, check=False).stdout)
        if parsed:
            if not parsed["cursor_on_yes"]:
                run_cmd(["herdr", "pane", "send-keys", pane, "Down"], check=False)
                time.sleep(0.2)
                parsed = parse_trust_prompt(run_cmd(["herdr", "pane", "read", pane, "--source", "visible"], timeout=15, check=False).stdout)
            if parsed and parsed["cursor_on_yes"]:
                run_cmd(["herdr", "pane", "send-keys", pane, "Enter"], check=False)
                time.sleep(2.5)
        agents = herdr_json(["agent", "list"]).get("result", {}).get("agents", [])
        agent_info = next((a for a in agents if a.get("workspace_id") == workspace_id and a.get("pane_id") == pane), None)
        if agent_info and agent_info.get("agent_status") != "blocked":
            break
        time.sleep(1.0)
    if not agent_info:
        return ("ERR", name, f"{pane} failed to start (rc={res.returncode}): {(res.stderr or res.stdout).strip()}")
    status = agent_info.get("agent_status", "unknown")
    if status == "blocked":
        return ("ERR", name, f"{pane} remains blocked after trust handling")
    if resume_msg:
        pres = run_cmd(["herdr", "agent", "prompt", pane, resume_msg], timeout=30, check=False)
        if pres.returncode != 0:
            return ("ERR", name, f"{pane} started ({status}) but prompt failed: {(pres.stderr or pres.stdout).strip()}")
    return ("OK", name, f"{pane} conv={conv_id} status={status} {'prompted' if resume_msg else 'idle'}")


def restart_loops(loops: list[dict], tab_panes_by_label: dict[str, list[dict]], self_pane: str) -> list[tuple[str, str, str]]:
    """Restart configured background shell loops if their pgrep pattern is not running."""
    results = []
    for item in loops:
        label, idx, pgrep_pat, shell_cmd = item["tab_label"], int(item.get("pane_index", 0)), item["pgrep"], item["cmd"]
        panes = tab_panes_by_label.get(label, [])
        if idx < 0 or idx >= len(panes):
            results.append(("ERR", label, f"pane_index {idx} missing in tab {label}"))
            continue
        pane = panes[idx]["pane_id"]
        if pane == self_pane:
            results.append(("SKIP", label, f"{pane} is self pane"))
            continue
        try:
            chk = subprocess.run(["pgrep", "-f", pgrep_pat], capture_output=True, text=True, timeout=10)
        except subprocess.TimeoutExpired:
            results.append(("ERR", label, "pgrep timed out"))
            continue
        if chk.returncode >= 2:
            results.append(("ERR", label, f"pgrep failed (rc={chk.returncode}): {chk.stderr.strip()}"))
            continue
        if chk.returncode == 0 and chk.stdout.strip():
            results.append(("SKIP", label, f"{pane} already running (pids={','.join(chk.stdout.strip().splitlines())})"))
            continue
        res = run_cmd(["herdr", "pane", "run", pane, shell_cmd], timeout=15, check=False)
        results.append(("OK", label, f"{pane} started: {shell_cmd}") if res.returncode == 0 else ("ERR", label, f"{pane} pane run failed: {(res.stderr or res.stdout).strip()}"))
    return results


def build_plan(snapshot: dict, args: argparse.Namespace, config: dict) -> tuple[str, list[dict], dict[str, list[dict]], list[str]]:
    """Build recovery plan for workspace from live herdr snapshot, precrash snapshots, and conversations."""
    workspaces = snapshot.get("workspaces", [])
    ws_id = args.workspace or os.environ.get("HERDR_WORKSPACE_ID", "").strip() or next((w["workspace_id"] for w in workspaces if w.get("focused")), "") or (workspaces[0]["workspace_id"] if len(workspaces) == 1 else "")
    if not ws_id:
        raise RuntimeError("Could not determine target workspace; pass --workspace")
    if workspaces and ws_id not in {w.get("workspace_id") for w in workspaces}:
        raise RuntimeError(f"Unknown workspace: {ws_id}")
    tabs_by_id = {t["tab_id"]: t for t in snapshot.get("tabs", []) if t.get("workspace_id") == ws_id}
    panes_by_id = {p["pane_id"]: p for p in snapshot.get("panes", []) if p.get("workspace_id") == ws_id}
    layouts_by_tab = {l["tab_id"]: l for l in snapshot.get("layouts", []) if l.get("workspace_id") == ws_id}
    live_agents = {a["pane_id"]: a for a in snapshot.get("agents", []) if a.get("workspace_id") == ws_id}
    tab_panes_by_label, ordered_panes = {}, []
    for tab_id, tab in tabs_by_id.items():
        label = tab.get("label", "")
        pane_ids = [p["pane_id"] for p in layouts_by_tab.get(tab_id, {}).get("panes", []) if p.get("pane_id") in panes_by_id] or [pid for pid, p in panes_by_id.items() if p.get("tab_id") == tab_id]
        plist = [panes_by_id[pid] for pid in pane_ids]
        tab_panes_by_label[label] = plist
        ordered_panes.extend((label, idx, p) for idx, p in enumerate(plist))
    precrash, handovers, convs = find_precrash_agents(Path(args.snapshot_dir).expanduser(), ws_id), load_handover_docs(Path(args.handovers_dir).expanduser()), list_agy_conversations()
    overrides = {k: dict(v) for k, v in (config.get("agent_overrides") or {}).items()}
    for item in args.map:
        if "=" not in item:
            raise RuntimeError(f"--map expects <agent>=<conv_id>, got {item}")
        k, v = item.split("=", 1)
        overrides.setdefault(k, {})["conversation_id"] = v
    worktrees_dir = Path(args.worktrees_dir).expanduser().resolve()
    w_dirs = worker_add_dirs(worktrees_dir, [*(config.get("extra_add_dirs") or []), *args.extra_dir])
    self_pane, targets = os.environ.get("HERDR_PANE_ID", ""), []
    for label, idx, pane in ordered_panes:
        pid = pane["pane_id"]
        info = precrash.get((label, idx)) or ({"agent_name": label, "agent_kind": "agy", "cwd": pane.get("cwd", "")} if label.startswith("agy-") and idx == 0 else None)
        if not info or info.get("agent_kind", "agy") != "agy":
            continue
        name = info["agent_name"]
        if pid == self_pane or pid in live_agents:
            targets.append({"name": name, "pane": pid, "tab": label, "action": "SKIP", "reason": "self pane" if pid == self_pane else f"already live ({live_agents[pid].get('agent_status')})"})
            continue
        conv_id, should_prompt, reason = match_conversation(name, handovers.get(name), convs, overrides, args.active_within_hours)
        if not conv_id:
            targets.append({"name": name, "pane": pid, "tab": label, "action": "UNMATCHED", "reason": reason})
            continue
        ov = overrides.get(name, {})
        cwd_raw = pane.get("foreground_cwd") or pane.get("cwd") or info.get("cwd") or ""
        pane_cwd = os.path.realpath(cwd_raw) if cwd_raw else ""
        use_dirs = ov["add_worktree_dirs"] if isinstance(ov.get("add_worktree_dirs"), bool) else (bool(pane_cwd) and pane_cwd == str(worktrees_dir))
        targets.append({"name": name, "pane": pid, "tab": label, "action": "RESTART", "conv_id": conv_id, "add_dirs": w_dirs if use_dirs else [], "should_prompt": False if args.no_prompt else should_prompt, "reason": reason})
    return ws_id, targets, tab_panes_by_label, w_dirs


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Print recovery plan without mutating (default)")
    mode.add_argument("--apply", action="store_true", help="Execute agent restarts and loop pane commands")
    ap.add_argument("--workspace", default="", help="Target herdr workspace ID")
    ap.add_argument("--config", default="", help="Config JSON path (default: ~/.config/herdr/recover.json)")
    ap.add_argument("--map", action="append", default=[], help="Override <agent>=<conversation_id>")
    ap.add_argument("--extra-dir", action="append", default=[], help="Extra --add-dir for worker panes")
    ap.add_argument("--active-within-hours", type=float, default=2.0, help="Prompt conversations updated within N hours")
    ap.add_argument("--jobs", type=int, default=2, help="Parallel agent restarts (default: 2)")
    ap.add_argument("--stagger", type=float, default=2.5, help="Seconds between launches (default: 2.5)")
    ap.add_argument("--mem-floor-mb", type=int, default=1500, help="Pause launches below MemAvailable MB")
    ap.add_argument("--no-prompt", action="store_true", help="Do not send resume prompts")
    ap.add_argument("--no-loops", action="store_true", help="Do not restart configured loop panes")
    ap.add_argument("--snapshot-dir", default="~/.config/herdr/session-snapshots")
    ap.add_argument("--handovers-dir", default="~/.claude/handovers")
    ap.add_argument("--worktrees-dir", default="~/.claude/worktrees")
    args = ap.parse_args(argv)

    cfg_path = Path(args.config).expanduser() if args.config else Path("~/.config/herdr/recover.json").expanduser()
    if args.config and not cfg_path.is_file():
        raise RuntimeError(f"Config file not found: {cfg_path}")
    config = (json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.is_file() else {}) or {}

    ws_id, targets, tab_panes_by_label, w_dirs = build_plan(load_herdr_snapshot(), args, config)
    loops = [] if args.no_loops else (config.get("loops") or [])
    avail_mb, swap_total_mb, swap_used_mb = read_mem_status()
    swap_pct = (100 * swap_used_mb // swap_total_mb) if swap_total_mb else 0
    print(f"workspace={ws_id} MemAvailable={avail_mb} MB Swap={swap_used_mb}/{swap_total_mb} MB ({swap_pct}%) worker_add_dirs={len(w_dirs)}")
    if swap_pct >= 90:
        print(f"WARN: swap usage is {swap_pct}% (>= 90%); systemd-oomd risk is elevated", file=sys.stderr)
    for t in targets:
        extra = f"conv={t.get('conv_id', '-')} dirs={len(t.get('add_dirs', []))} prompt={t.get('should_prompt', False)} ({t['reason']})"
        print(f"  {t['action']:<9} {t['name']:<18} {t['pane']:<8} {extra if t['action'] == 'RESTART' else t['reason']}")
    for lp in loops:
        print(f"  LOOP      {lp['tab_label']:<18} idx={lp.get('pane_index', 0)} cmd={lp['cmd']}")

    unmatched = [t for t in targets if t["action"] == "UNMATCHED"]
    if not args.apply:
        return 1 if unmatched else 0

    now_local = datetime.now().astimezone().strftime("%H:%M %Z")
    resume_msg = f"Herdr crashed and restarted (recovered at {now_local}); your conversation was resumed. Any background tasks, subagents, or cron schedules that were running before the crash are now dead. Check live git/worktree/process/PR state first (do not redo completed work), re-arm any needed schedules/watchers, and resume your in-progress work."
    results: list[tuple[str, str, str]] = [("ERR", t["name"], f"{t['pane']} unmatched conversation") for t in unmatched]
    to_restart = [t for t in targets if t["action"] == "RESTART"]
    if to_restart:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
            futs = {pool.submit(restart_agy_one, t["name"], t["pane"], t["conv_id"], t["add_dirs"], resume_msg if t["should_prompt"] else None, args.stagger, args.mem_floor_mb, ws_id): t["name"] for t in to_restart}
            for fut in concurrent.futures.as_completed(futs):
                try:
                    results.append(fut.result())
                except Exception as exc:
                    results.append(("ERR", futs[fut], f"unexpected error: {exc}"))
    if loops:
        results.extend(restart_loops(loops, tab_panes_by_label, os.environ.get("HERDR_PANE_ID", "")))

    failures = sum(1 for tag, _, _ in results if tag == "ERR")
    for tag, name, msg in results:
        print(f"{tag} {name}: {msg}", flush=True)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
