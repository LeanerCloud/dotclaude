#!/usr/bin/env python3
"""Unit tests for scripts/herdr-recover.py."""

import argparse
import contextlib
import importlib.util
import io
import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

SCRIPT_PATH = Path(__file__).resolve().parent.parent / "herdr-recover.py"
SPEC = importlib.util.spec_from_file_location("herdr_recover", SCRIPT_PATH)
assert SPEC is not None and SPEC.loader is not None
MOD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MOD)


class HerdrRecoverTests(unittest.TestCase):
    def test_find_precrash_agents_skips_postcrash_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sdir = Path(tmp)
            pre = sdir / "session-100.json"
            post = sdir / "session-200.json"
            pre.write_text(json.dumps({
                "workspaces": [{
                    "id": "w3",
                    "tabs": [
                        {
                            "custom_name": "approver",
                            "layout": {"Split": {"first": {"Pane": 1}, "second": {"Pane": 2}}},
                            "panes": {"1": {"cwd": "/tmp/u", "agent_name": "agy-approver"}, "2": {"cwd": "/tmp/u"}},
                        },
                        {
                            "custom_name": "agy-worker1",
                            "layout": {"Pane": 4},
                            "panes": {"4": {"cwd": "/tmp/u/.claude/worktrees", "agent_name": "agy-worker1", "managed_agent_kind": "agy"}},
                        },
                    ],
                }]
            }))
            post.write_text(json.dumps({
                "workspaces": [{"id": "w3", "tabs": [{"custom_name": "agy-worker1", "layout": {"Pane": 4}, "panes": {"4": {"cwd": "/tmp/u/.claude/worktrees"}}}]}]
            }))
            os.utime(pre, (1000, 1000))
            os.utime(post, (2000, 2000))

            got = MOD.find_precrash_agents(sdir, "w3")
            self.assertEqual(got[("approver", 0)]["agent_name"], "agy-approver")
            self.assertEqual(got[("agy-worker1", 0)]["agent_name"], "agy-worker1")
            self.assertNotIn(("approver", 1), got)

    def test_discover_worktree_git_common_dirs_resolves_linked_and_submodule(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wts = root / "worktrees"
            repo1 = root / "repo1"
            repo2 = root / "repo2"
            (repo1 / ".git" / "worktrees" / "wt1").mkdir(parents=True)
            (repo1 / ".git" / "worktrees" / "wt1" / "commondir").write_text("../..\n")
            (repo2 / ".git" / "modules" / "sub" / "worktrees" / "wt2").mkdir(parents=True)
            (repo2 / ".git" / "modules" / "sub" / "worktrees" / "wt2" / "commondir").write_text("../..\n")

            (wts / "wt1").mkdir(parents=True)
            (wts / "wt1" / ".git").write_text(f"gitdir: {repo1 / '.git' / 'worktrees' / 'wt1'}\n")
            (wts / "wt1b").mkdir(parents=True)
            (wts / "wt1b" / ".git").write_text(f"gitdir: {repo1 / '.git' / 'worktrees' / 'wt1'}\n")
            (wts / "wt2").mkdir(parents=True)
            (wts / "wt2" / ".git").write_text(f"gitdir: ../../repo2/.git/modules/sub/worktrees/wt2\n")

            got = MOD.discover_worktree_git_common_dirs(wts)
            self.assertEqual(got, sorted([str((repo1 / ".git").resolve()), str((repo2 / ".git").resolve())]))

    def test_load_handover_docs_picks_newest_mtime(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hdir = Path(tmp)
            old = hdir / "old.md"
            new = hdir / "new.md"
            old.write_text("<!-- handover\nsuccessor_name: agy-x\n-->\n")
            new.write_text("<!-- handover\nsuccessor_name: agy-x\n-->\n")
            (hdir / "other.md").write_text("# not a handover\n")
            os.utime(old, (1000, 1000))
            os.utime(new, (2000, 2000))

            got = MOD.load_handover_docs(hdir)
            self.assertEqual(got, {"agy-x": str(new)})

    def test_match_conversation_priority_and_cutoff(self) -> None:
        now = datetime(2026, 12, 8, 22, 0, tzinfo=timezone.utc)
        convs = [
            {"id": "c-name-old", "annotations": {"title": "agy-alpha task"}, "state": {"summary": "", "updateTime": "2026-12-08T18:00:00Z"}},
            {"id": "c-doc-new", "annotations": {"title": "other"}, "state": {"summary": "Read /tmp/handovers/cl-alpha.md", "updateTime": "2026-12-08T21:30:00Z"}},
            {"id": "c-beta", "annotations": {"title": "agy-beta2 run"}, "state": {"summary": "", "updateTime": "2026-12-08T21:45:00Z"}},
            {"id": "c-override", "annotations": {"title": ""}, "state": {"summary": "", "updateTime": "2026-12-08T15:00:00Z"}},
            {"id": "c-nulls", "annotations": None, "state": None},
        ]
        cid, prompt, reason = MOD.match_conversation("agy-alpha", "/tmp/handovers/cl-alpha.md", convs, {}, 2.0, now)
        self.assertEqual((cid, prompt, reason), ("c-doc-new", True, "handover:cl-alpha.md"))

        cid2, prompt2, reason2 = MOD.match_conversation("agy-alpha", None, convs, {"agy-alpha": {"conversation_id": "c-override"}}, 2.0, now)
        self.assertEqual((cid2, prompt2, reason2), ("c-override", False, "override"))

        cid3, _, _ = MOD.match_conversation("agy-beta", None, convs, {}, 2.0, now)
        self.assertIsNone(cid3)

        cid4, prompt4, reason4 = MOD.match_conversation("agy-beta2", None, convs, {}, 2.0, now)
        self.assertEqual((cid4, prompt4, reason4), ("c-beta", True, "name-match"))

    def test_worker_add_dirs_gating_in_build_plan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            wts = home / ".claude" / "worktrees"
            (home / ".claude").mkdir(parents=True)
            wts.mkdir(parents=True)
            snapshot = {
                "workspaces": [{"workspace_id": "w3", "focused": True}],
                "tabs": [
                    {"tab_id": "t1", "workspace_id": "w3", "label": "agy-w1"},
                    {"tab_id": "t2", "workspace_id": "w3", "label": "agy-coord"},
                ],
                "layouts": [
                    {"tab_id": "t1", "workspace_id": "w3", "panes": [{"pane_id": "p1"}]},
                    {"tab_id": "t2", "workspace_id": "w3", "panes": [{"pane_id": "p2"}]},
                ],
                "panes": [
                    {"pane_id": "p1", "tab_id": "t1", "workspace_id": "w3", "cwd": str(wts)},
                    {"pane_id": "p2", "tab_id": "t2", "workspace_id": "w3", "cwd": ""},
                ],
                "agents": [],
            }
            convs = [
                {"id": "c1", "annotations": {"title": "agy-w1"}, "state": {"summary": "", "updateTime": "2026-12-08T21:55:00Z"}},
                {"id": "c2", "annotations": {"title": "agy-coord"}, "state": {"summary": "", "updateTime": "2026-12-08T21:55:00Z"}},
            ]
            args = argparse.Namespace(
                workspace="w3", map=[], extra_dir=[], active_within_hours=2.0, no_prompt=False,
                snapshot_dir=str(root / "none"), handovers_dir=str(root / "none"), worktrees_dir=str(wts),
            )
            with mock.patch.object(MOD, "list_agy_conversations", return_value=convs), \
                 mock.patch.object(MOD, "worker_add_dirs", return_value=[str(home / ".claude")]), \
                 mock.patch.object(MOD.os, "getcwd", return_value=str(wts)), \
                 mock.patch.dict(os.environ, {"HERDR_PANE_ID": ""}):
                _, targets, _, _ = MOD.build_plan(snapshot, args, {})
            by_name = {t["name"]: t for t in targets}
            self.assertEqual(by_name["agy-w1"]["add_dirs"], [str(home / ".claude")])
            self.assertEqual(by_name["agy-coord"]["add_dirs"], [])

            with mock.patch.object(MOD, "list_agy_conversations", return_value=convs), \
                 mock.patch.object(MOD, "worker_add_dirs", return_value=[str(home / ".claude")]), \
                 mock.patch.dict(os.environ, {"HERDR_PANE_ID": ""}):
                _, targets2, _, _ = MOD.build_plan(snapshot, args, {"agent_overrides": {"agy-coord": {"add_worktree_dirs": True}}})
            self.assertEqual({t["name"]: t for t in targets2}["agy-coord"]["add_dirs"], [str(home / ".claude")])

    def test_parse_trust_prompt(self) -> None:
        yes_screen = "Do you trust the contents of this project?\n> Yes, I trust this folder\n  No, exit\n"
        no_screen = "Do you trust the contents of this project?\n  Yes, I trust this folder\n❯ No, exit\n"
        normal_screen = "Ready\n> help\n"
        self.assertEqual(MOD.parse_trust_prompt(yes_screen), {"kind": "trust", "cursor_on_yes": True})
        self.assertEqual(MOD.parse_trust_prompt(no_screen), {"kind": "trust", "cursor_on_yes": False})
        self.assertIsNone(MOD.parse_trust_prompt(normal_screen))

    def test_restart_agy_one_trust_prompt_and_mem_floor(self) -> None:
        MOD.LAST_LAUNCH_TS = 0.0
        with mock.patch.object(MOD, "read_mem_status", return_value=(1200, 2000, 100)):
            res = MOD.restart_agy_one("agy-a", "w3:p1", "conv1", [], None, 0.0, 1500, "w3")
        self.assertEqual(res[0], "ERR")
        self.assertIn("MemAvailable=1200 MB", res[2])

        calls: list[list[str]] = []
        moved = {"down": False}

        def fake_run(cmd, timeout=20, check=True):
            calls.append(cmd)
            if cmd[:4] == ["herdr", "pane", "send-keys", "w3:p1"] and cmd[4] == "Down":
                moved["down"] = True
            if cmd[:3] == ["herdr", "pane", "read"]:
                line = "> Yes, I trust this folder\n  No, exit\n" if moved["down"] else "  Yes, I trust this folder\n> No, exit\n"
                return subprocess.CompletedProcess(cmd, 0, f"Do you trust?\n{line}", "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(MOD, "read_mem_status", return_value=(5000, 2000, 100)), \
             mock.patch.object(MOD, "run_cmd", side_effect=fake_run), \
             mock.patch.object(MOD, "herdr_json", return_value={"result": {"agents": [{"workspace_id": "w3", "pane_id": "w3:p1", "agent_status": "idle"}]}}), \
             mock.patch.object(MOD.time, "sleep"):
            res_ok = MOD.restart_agy_one("agy-a", "w3:p1", "conv1", ["/d"], "resume!", 0.0, 1500, "w3")
        self.assertEqual(res_ok[0], "OK")
        self.assertIn(["herdr", "pane", "send-keys", "w3:p1", "Down"], calls)
        self.assertIn(["herdr", "pane", "send-keys", "w3:p1", "Enter"], calls)
        self.assertIn(["herdr", "agent", "prompt", "w3:p1", "resume!"], calls)

        calls.clear()
        with mock.patch.object(MOD, "read_mem_status", return_value=(5000, 2000, 100)), \
             mock.patch.object(MOD, "run_cmd", side_effect=lambda cmd, timeout=20, check=True: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, "Do you trust?\n  Yes, I trust this folder\n> No, exit\n" if cmd[:3] == ["herdr", "pane", "read"] else "", "")), \
             mock.patch.object(MOD, "herdr_json", return_value={"result": {"agents": [{"workspace_id": "w3", "pane_id": "w3:p1", "agent_status": "blocked"}]}}), \
             mock.patch.object(MOD.time, "sleep"):
            res_stuck = MOD.restart_agy_one("agy-a", "w3:p1", "conv1", [], None, 0.0, 1500, "w3")
        self.assertEqual(res_stuck[0], "ERR")
        self.assertNotIn(["herdr", "pane", "send-keys", "w3:p1", "Enter"], calls)

        calls.clear()
        with mock.patch.object(MOD, "read_mem_status", return_value=(5000, 2000, 100)), \
             mock.patch.object(MOD, "run_cmd", side_effect=lambda cmd, timeout=20, check=True: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", "")), \
             mock.patch.object(MOD, "herdr_json", return_value={"result": {"agents": [{"workspace_id": "w3", "pane_id": "w3:p1", "agent_status": "idle"}]}}), \
             mock.patch.object(MOD.time, "sleep"):
            res_idle = MOD.restart_agy_one("agy-a", "w3:p1", "conv1", [], None, 0.0, 1500, "w3")
        self.assertEqual(res_idle[0], "OK")
        self.assertFalse(any(c[:3] == ["herdr", "agent", "prompt"] for c in calls))

    def test_restart_loops(self) -> None:
        tab_panes = {"l1": [{"pane_id": "p1"}], "l2": [{"pane_id": "p2"}], "l3": [{"pane_id": "p3"}], "l4": [{"pane_id": "p4"}]}
        loops = [
            {"tab_label": "l1", "pane_index": 0, "pgrep": "pat1", "cmd": "cmd1"},
            {"tab_label": "l2", "pane_index": 0, "pgrep": "pat2", "cmd": "cmd2"},
            {"tab_label": "l3", "pane_index": 0, "pgrep": "pat3", "cmd": "cmd3"},
            {"tab_label": "l4", "pane_index": -1, "pgrep": "pat4", "cmd": "cmd4"},
            {"tab_label": "l4", "pane_index": 0, "pgrep": "bad(", "cmd": "cmd4"},
        ]

        def fake_subproc(cmd, capture_output=True, text=True, timeout=10):
            if cmd[2] == "pat1":
                return subprocess.CompletedProcess(cmd, 0, "123\n", "")
            if cmd[2] == "bad(":
                return subprocess.CompletedProcess(cmd, 2, "", "regex error")
            return subprocess.CompletedProcess(cmd, 1, "", "")

        with mock.patch.object(MOD.subprocess, "run", side_effect=fake_subproc), \
             mock.patch.object(MOD, "run_cmd", return_value=subprocess.CompletedProcess([], 0, "", "")) as m_run:
            res = MOD.restart_loops(loops, tab_panes, self_pane="p3")
        self.assertEqual([(r[0], r[1]) for r in res], [("SKIP", "l1"), ("OK", "l2"), ("SKIP", "l3"), ("ERR", "l4"), ("ERR", "l4")])
        m_run.assert_called_once_with(["herdr", "pane", "run", "p2", "cmd2"], timeout=15, check=False)

    def test_dry_run_makes_no_mutating_herdr_calls(self) -> None:
        snapshot = {
            "workspaces": [{"workspace_id": "w3", "focused": True}],
            "tabs": [{"tab_id": "t1", "workspace_id": "w3", "label": "agy-x"}],
            "layouts": [{"tab_id": "t1", "workspace_id": "w3", "panes": [{"pane_id": "p1"}]}],
            "panes": [{"pane_id": "p1", "tab_id": "t1", "workspace_id": "w3", "cwd": "/tmp"}],
            "agents": [],
        }
        convs = [{"id": "c1", "annotations": {"title": "agy-x"}, "state": {"summary": "", "updateTime": "2026-12-08T21:55:00Z"}}]
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "cfg.json"
            cfg.write_text(json.dumps({"loops": [{"tab_label": "agy-x", "pane_index": 0, "pgrep": "x", "cmd": "echo x"}]}))
            with mock.patch.object(MOD, "load_herdr_snapshot", return_value=snapshot), \
                 mock.patch.object(MOD, "list_agy_conversations", return_value=convs), \
                 mock.patch.object(MOD, "read_mem_status", return_value=(4000, 1000, 100)), \
                 mock.patch.object(MOD, "restart_agy_one") as m_agy, \
                 mock.patch.object(MOD, "restart_loops") as m_loops:
                rc = MOD.main(["--dry-run", "--config", str(cfg), "--snapshot-dir", tmp, "--handovers-dir", tmp, "--worktrees-dir", tmp])
                with self.assertRaises(SystemExit):
                    MOD.main(["--dry-run", "--apply"])
        self.assertEqual(rc, 0)
        m_agy.assert_not_called()
        m_loops.assert_not_called()

    def test_list_agy_conversations_pagination_timeout_and_truncation(self) -> None:
        seen: list[tuple[dict, int]] = []
        pages = [
            {"conversations": [{"id": "c1"}], "nextPageToken": "tok2"},
            {"conversations": [{"id": "c2"}], "nextPageToken": "tok3"},
        ]

        class FakeResp:
            def __init__(self, payload: dict) -> None:
                self._raw = json.dumps(payload).encode("utf-8")

            def read(self) -> bytes:
                return self._raw

            def __enter__(self):
                return self

            def __exit__(self, *_args) -> None:
                return None

        def fake_urlopen(req, timeout=0):
            seen.append((json.loads(req.data.decode("utf-8")), timeout))
            return FakeResp(pages[len(seen) - 1])

        err = io.StringIO()
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:9999", "ANTIGRAVITY_CSRF_TOKEN": "tok"}), \
             mock.patch.object(MOD.urllib.request, "urlopen", side_effect=fake_urlopen), \
             contextlib.redirect_stderr(err):
            convs = MOD.list_agy_conversations(max_pages=2)
        self.assertEqual([c["id"] for c in convs], ["c1", "c2"])
        self.assertEqual(seen, [({"pageSize": 40, "includeArchived": False}, 30), ({"pageSize": 40, "includeArchived": False, "pageToken": "tok2"}, 30)])
        self.assertIn("truncated after 2 pages", err.getvalue())

        with mock.patch.dict(os.environ, {"ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:9999", "ANTIGRAVITY_CSRF_TOKEN": "tok"}), \
             mock.patch.object(MOD.urllib.request, "urlopen", side_effect=MOD.urllib.error.URLError("timed out")):
            self.assertEqual(MOD.list_agy_conversations(), [])


if __name__ == "__main__":
    unittest.main()
