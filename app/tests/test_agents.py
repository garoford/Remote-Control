import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from remote_control import agents


def done(stdout: str, code: int = 0) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], code, stdout=stdout, stderr="")


class AgentsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        for p in (
            mock.patch.dict(os.environ, {"HOME": str(self.home)}),
            mock.patch.object(agents, "primary_home", lambda: self.home),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.repo = self.home / "proj"
        (self.repo / ".git").mkdir(parents=True)
        (self.repo / "web").mkdir()

    def fake_run(self, cmd, timeout=5):
        if cmd[:3] == ["herdr", "agent", "list"]:
            listed = [
                {"pane_id": "w1:p1", "agent": "claude", "agent_status": "idle", "cwd": str(self.repo)},
                {"pane_id": "w1:p2", "agent": "pi", "name": "helper", "agent_status": "working", "cwd": str(self.repo / "web")},
            ]
            return done(json.dumps({"result": {"agents": listed}}))
        if cmd[:3] == ["herdr", "pane", "process-info"]:
            return done(json.dumps({"result": {"process_info": {"shell_pid": 100 if cmd[-1] == "w1:p1" else 200}}}))
        if cmd[:2] == ["tmux", "-L"] and "list-panes" in cmd:
            return done(f"hv-dx-rcabc\t300\t/x\t0\nrcabcdef0123456789\t400\t/tmp\t{int(__import__('time').time())}\n")
        return done("")

    def listed(self, me=None):
        with mock.patch.object(agents, "_run", self.fake_run), \
             mock.patch.object(agents, "owner_of", lambda pid: "rosa" if pid == 201 else ""), \
             mock.patch.object(agents, "find_cli", lambda pid: {400: ("codex", 401), 100: ("claude", 101), 200: ("pi", 201)}.get(pid, ("", 0))), \
             mock.patch.object(agents, "label_of", lambda pid: pid or "main"):
            return agents.list_agents(me)

    def test_lists_herdr_and_tab_agents_with_owner(self) -> None:
        found = {a["id"]: a for a in self.listed({"profile": "", "pane": "w1:p1"})}
        self.assertEqual(set(found), {"w1:p1", "w1:p2", "rc:rcabcdef0123456789"})
        self.assertEqual(found["w1:p2"]["owner"], "rosa")
        self.assertEqual(found["w1:p2"]["root"], str(self.repo))
        self.assertTrue(found["w1:p1"]["you"])
        self.assertEqual(found["rc:rcabcdef0123456789"]["cli"], "codex")
        self.assertEqual(found["rc:rcabcdef0123456789"]["status"], "working")

    def test_here_shows_the_others_in_the_same_repo(self) -> None:
        others = agents.same_project(self.listed({"profile": "", "pane": "w1:p1"}), str(self.repo / "web"))
        self.assertEqual([a["id"] for a in others], ["w1:p2"])

    def test_herdr_panes_include_unregistered_agents_but_not_shells(self) -> None:
        panes = [
            {"pane_id": "w1:p1", "agent": "codex", "agent_status": "idle", "cwd": str(self.repo)},
            {"pane_id": "w1:p2", "terminal_title_stripped": "chat", "foreground_cwd": str(self.repo / "web")},
            {"pane_id": "w1:p3", "terminal_title_stripped": "grok"},
            {"pane_id": "w1:p4"},
            {"pane_id": "w1:p5"},
        ]
        argv = [["codex"], ["agent"], ["zsh"], ["less", "claude"], ["node", "/bin/custom-ai.js"]]

        def run(cmd, timeout=5):
            if cmd[1:3] == ["pane", "list"]:
                return done(json.dumps({"result": {"panes": panes}}))
            self.assertEqual(cmd[1:3], ["pane", "process-info"])
            n = int(cmd[-1][-1])
            info = {"shell_pid": n, "foreground_processes": [{"pid": 100 + n, "argv": argv[n - 1]}]}
            return done(json.dumps({"result": {"process_info": info}}))

        with (
            mock.patch.object(agents, "_run", run),
            mock.patch.object(agents, "owner_of", lambda pid: "rosa" if pid == 102 else ""),
            mock.patch.object(agents, "_is_grok", lambda pid: pid == 102),
            mock.patch.object(agents.adapters, "known", return_value={"custom-ai"}),
            mock.patch.object(agents, "find_cli", side_effect=AssertionError("must ignore background jobs")),
            mock.patch.object(agents, "foreground_argv", lambda pid: argv[pid - 1]),
            mock.patch.object(agents, "_foreground_start", return_value="200"),
        ):
            names = set()
            found = agents.herdr_agents(candidates=names)
        self.assertEqual([a["cli"] for a in found], ["codex", "grok", "custom-ai"])
        self.assertEqual(found[0]["status"], "idle")
        self.assertEqual(found[1]["owner"], "rosa")
        self.assertEqual(found[1]["discovery"], "process")
        self.assertEqual(found[1]["cwd"], str(self.repo / "web"))
        self.assertEqual(found[1]["status"], "unknown")
        self.assertIn("custom-ai", names)
        self.assertIn("less", names)

    def test_grok_alias_survives_a_binary_update_without_capturing_cursor(self) -> None:
        with mock.patch.object(agents.os.path, "realpath", return_value="/home/u/.grok/downloads/agent-host-2.0.9-linux-x86_64"):
            self.assertTrue(agents._is_grok(101))
        with mock.patch.dict(os.environ, {"PATH": str(self.home)}):
            self.assertFalse(agents._is_grok(99999999))

    def test_herdr_host_is_not_a_second_agent_in_tmux(self) -> None:
        with mock.patch.object(agents, "_cmdline", lambda pid: ["herdr"] if pid == 1 else ["codex"]), \
             mock.patch.object(agents, "_children", return_value=[2]):
            self.assertEqual(agents.find_cli(1), ("", 0))

    def test_proxy_finds_herdr_without_an_interactive_shell(self) -> None:
        binary = self.home / ".local/bin/herdr"
        binary.parent.mkdir(parents=True)
        binary.write_text("#!/bin/sh\necho '{\"result\":{\"panes\":[]}}'\n")
        binary.chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}):
            self.assertEqual(agents._herdr("pane", "list"), {"panes": []})

    def test_read_process_only_agent_uses_the_pane(self) -> None:
        target = {"id": "w1:p2", "where": "herdr", "discovery": "process"}
        with mock.patch.object(agents, "_run", return_value=done("answer\n")) as run:
            self.assertEqual(agents.read_screen(target, 20).strip(), "answer")
        run.assert_called_once_with(["herdr", "pane", "read", "w1:p2", "--source", "recent-unwrapped", "--lines", "20"])

    def blocked_command(self, argv):
        def blocked(cmd, timeout=5):
            error = "kind: PermissionDenied" if cmd[0] == "herdr" else "Operation not permitted"
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr=error)

        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(agents, "_run", blocked),
            mock.patch.dict(os.environ, {"HERDR_PANE_ID": "w1:p1"}),
            redirect_stdout(out), redirect_stderr(err),
        ):
            code = agents.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_restricted_listing_is_read_only_and_distinguishes_reused_pids(self) -> None:
        rows = [
            {"id": f"w1:p{n}", "pid": n, "cli": "grok", "cwd": str(self.repo), "owner": "", "name": "private title"}
            for n in (1, 2, 3, 4)
        ]
        with mock.patch.object(agents, "_foreground_start", return_value="100"):
            agents._save_inventory(rows)
        path = agents._inventory_path()
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("private title", path.read_text())
        with mock.patch.object(agents, "_foreground_start", lambda pid: {1: "100", 2: "100", 3: "200", 4: ""}[pid]):
            code, out, err = self.blocked_command(["agents", "--here", str(self.repo), "--json"])
            self.assertEqual(code, 0)
            self.assertIn("herdr, tmux", err)
            self.assertIn("incomplete", err)
            result = json.loads(out)
            self.assertEqual([a["id"] for a in result], ["w1:p2"])
            self.assertEqual(result[0]["discovery"], "cache")
            self.assertEqual(result[0]["status"], "unknown")
            with mock.patch.object(agents, "_send") as send:
                code, _, err = self.blocked_command(["prompt", "w1:p2", "task"])
                self.assertEqual(code, 1)
                self.assertIn("access to herdr denied", err)
                send.assert_not_called()

    def test_access_denied_does_not_report_zero_agents(self) -> None:
        code, out, err = self.blocked_command(["agents", "--here"])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("permission", err)
        agents._inventory_path().parent.mkdir(parents=True)
        agents._inventory_path().write_text("{broken")
        code, out, err = self.blocked_command(["agents", "--json"])
        self.assertEqual((code, json.loads(out)), (1, []))
        self.assertIn("incomplete", err)

    def test_genuinely_empty_listing_is_successful(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(agents, "_run", return_value=done("")), redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(agents.main(["agents"]), 0)
        self.assertIn("(no agents)", out.getvalue())
        self.assertEqual(err.getvalue(), "")

    def test_caller_from_a_profile_home(self) -> None:
        env = {"HOME": str(self.home / ".local/share/remote-control/profiles/rosa"), "HERDR_PANE_ID": "w1:p2"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(agents.caller(), {"profile": "rosa", "pane": "w1:p2"})

    def test_prompt_to_another_users_agent_is_signed_and_noted(self) -> None:
        sent = []
        target = {"id": "w1:p2", "where": "herdr", "cli": "pi", "owner": "rosa", "owner_label": "Rosa"}

        def run(cmd, timeout=5):
            sent.append(cmd)
            return done("")

        with mock.patch.object(agents, "_run", run), mock.patch.object(agents, "label_of", lambda pid: pid or "main"):
            self.assertEqual(agents.prompt(target, "hola", {"profile": "", "pane": "w1:p1"})["foreign"], True)
        self.assertEqual(sent[0], ["herdr", "agent", "prompt", "w1:p2", "[Mensaje del agente de main] hola"])
        notes = agents.recent_notes()
        self.assertEqual((notes[0]["to"], notes[0]["from"], notes[0]["target"]), ("rosa", "", "w1:p2"))
        self.assertEqual(agents.recent_notes(now=notes[0]["t"] + agents.NOTES_FRESH + 1), [])

    def test_prompt_to_own_agent_is_plain(self) -> None:
        sent = []
        target = {"id": "w1:p1", "where": "herdr", "cli": "claude", "owner": "", "owner_label": "main"}
        with mock.patch.object(agents, "_run", lambda cmd, timeout=5: sent.append(cmd) or done("")):
            self.assertEqual(agents.prompt(target, "hola", {"profile": "", "pane": "w1:p2"}), {"sent": True, "foreign": False, "status": ""})
        self.assertEqual(sent, [["herdr", "agent", "prompt", "w1:p1", "hola"]])
        self.assertEqual(agents.recent_notes(), [])

    def test_prompt_to_a_locked_pane_of_another_user_is_refused(self) -> None:
        from remote_control import herdr

        sent = []
        target = {"id": "w1:p2", "where": "herdr", "cli": "pi", "owner": "rosa", "owner_label": "Rosa"}
        with (
            mock.patch.object(agents, "_run", lambda cmd, timeout=5: sent.append(cmd) or done("")),
            mock.patch.object(agents, "label_of", lambda pid: pid or "main"),
            mock.patch.object(herdr, "lock_owner", lambda target: "rosa"),
        ):
            res = agents.prompt(target, "hola", {"profile": "", "pane": "w1:p1"})
            self.assertEqual((res["sent"], res["status"], res["holder"]), (False, "error:locked", "rosa"))
            # Its owner's own agents still write there.
            self.assertTrue(agents.prompt(target, "hola", {"profile": "rosa", "pane": "w1:p1"})["sent"])
        self.assertEqual(len(sent), 1)

    def test_herdr_status_after_a_wait(self) -> None:
        ok = done(json.dumps({"result": {"agent": {"agent_status": "done"}}}))
        late = done(json.dumps({"error": {"code": "timeout"}}), code=1)
        self.assertEqual(agents._herdr_status(ok), "done")
        self.assertEqual(agents._herdr_status(late), "error:timeout")
        self.assertEqual(agents._herdr_status(None), "error:timeout")

    def test_prompt_wait_on_herdr_waits_in_the_same_call(self) -> None:
        sent = []
        target = {"id": "w1:p1", "where": "herdr", "cli": "claude", "owner": "", "owner_label": "main"}

        def run(cmd, timeout=5):
            sent.append((cmd, timeout))
            return done(json.dumps({"result": {"agent": {"agent_status": "idle"}}}))

        with mock.patch.object(agents, "_run", run):
            result = agents.prompt(target, "task", {"profile": "", "pane": "w1:p2"}, wait=30)
        self.assertEqual(result, {"sent": True, "foreign": False, "status": "idle"})
        cmd, timeout = sent[0]
        self.assertEqual(cmd[:6], ["herdr", "agent", "prompt", "w1:p1", "task", "--wait"])
        self.assertIn("blocked", cmd)
        self.assertEqual(cmd[-2:], ["--timeout", "30000"])
        self.assertEqual(timeout, 45)

    def test_blocked_agent_gets_nothing_and_no_note(self) -> None:
        target = {"id": "w1:p2", "where": "herdr", "cli": "pi", "owner": "rosa", "owner_label": "Rosa"}
        blocked = done(json.dumps({"error": {"code": "agent_blocked"}}), code=1)
        with mock.patch.object(agents, "_run", lambda cmd, timeout=5: blocked), \
             mock.patch.object(agents, "label_of", lambda pid: pid or "main"):
            result = agents.prompt(target, "task", {"profile": "", "pane": ""}, wait=10)
        self.assertFalse(result["sent"])
        self.assertEqual(agents.recent_notes(), [])

    def test_herdr_rejection_does_not_replace_last_prompt_or_claim_delivery(self) -> None:
        target = {"id": "w1:p2", "where": "herdr", "cli": "grok", "owner": ""}
        agents.remember_sent(target["id"], "previous", 123)
        for code in ("agent_not_ready", "agent_not_found", "agent_blocked"):
            response = done(json.dumps({"error": {"code": code}}), code=1)
            with mock.patch.object(agents, "_run", return_value=response) as run:
                result = agents.prompt(target, "next", {"profile": "", "pane": "w1:p1"}, wait=5)
                self.assertFalse(result["sent"])
                self.assertEqual(result["status"], "error:" + code)
                self.assertEqual(agents.last_sent(target["id"])["text"], "previous")
                run.assert_called_once()

    def test_tab_status_from_last_output(self) -> None:
        with mock.patch.object(agents, "_tmux", lambda *a, **k: "Edit file?\n Do you want to make this edit to x.py?\n > 1. Yes\n\n"):
            self.assertEqual(agents._status_from(100, "=rcabc:", now=101), "working")
            self.assertEqual(agents._status_from(100, "=rcabc:", now=110), "blocked")
        with mock.patch.object(agents, "_tmux", lambda *a, **k: "done.\n> "):
            self.assertEqual(agents._status_from(100, "=rcabc:", now=110), "idle")

    def wait_tab(self, states, sent_at):
        states = iter(states)
        with mock.patch.object(agents, "tab_state", lambda agent: next(states)), \
             mock.patch.object(agents.time, "sleep", lambda s: None), \
             mock.patch.object(agents.time, "time", lambda: 1000), \
             mock.patch.object(agents.time, "monotonic", iter(range(1000)).__next__):
            return agents._wait_tab({"id": "rc:rcabc", "where": "tab"}, 120, sent_at)

    def test_tab_wait_ends_when_the_turn_after_the_prompt_ends(self) -> None:
        # Idle from before the prompt, then working, then idle again.
        states = [("idle", 900)] * 2 + [("working", 996)] * 3 + [("idle", 996)]
        self.assertEqual(self.wait_tab(states, sent_at=995), "idle")

    def test_tab_wait_reports_a_permission_question(self) -> None:
        self.assertEqual(self.wait_tab([("working", 996), ("blocked", 996)], sent_at=990), "blocked")

    def test_tab_agent_that_never_reacts_stalls(self) -> None:
        self.assertEqual(self.wait_tab([("idle", 900)] * 30, sent_at=995), "error:agent_prompt_stalled")

    def test_rc_command_points_at_this_package(self) -> None:
        agents.write_rc_command(self.home)
        text = agents.rc_command(self.home).read_text()
        self.assertIn(str(Path(agents.__file__).resolve().parent.parent), text)
        self.assertTrue(os.access(agents.rc_command(self.home), os.X_OK))


if __name__ == "__main__":
    unittest.main()
