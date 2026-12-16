"""Sending to a live herdr CLI without a native agent registration."""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from remote_control import agents, herdr


IDLE = "  ╭────────────────────────────╮\n  │ ❯                          │\n  ╰── Grok 4.7 (high) ─────────╯\n  Ctrl+.:shortcuts"
DRAFT = IDLE.replace("❯   ", "❯ hi")


class ProcessPromptTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        self.me = {"profile": "", "pane": "w1:p1"}
        self.agent = {
            "where": "herdr", "id": "w1:p2", "cli": "grok", "owner": "", "owner_label": "Alvaro",
            "pid": 100, "discovery": "process", "you": False,
        }
        self.writes = []
        self.screen = IDLE
        self.foreground = [{"pid": 100, "argv": ["agent"]}]
        self.failure = ""
        self.now = 0
        for patch in (
            mock.patch.dict(os.environ, {"HOME": str(home)}),
            mock.patch.object(agents, "primary_home", return_value=home),
            mock.patch.object(agents, "_run", self.run_cli),
            mock.patch.object(agents, "_is_grok", return_value=True),
            mock.patch.object(agents, "owner_of", lambda pid: self.agent["owner"]),
            mock.patch.object(agents, "_foreground_start", return_value="234"),
            mock.patch.object(agents.time, "monotonic", lambda: self.now),
            mock.patch.object(agents.time, "sleep", self.advance),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def advance(self, seconds):
        self.now += seconds

    def run_cli(self, cmd, timeout=5, *, stdin=None):
        def done(text="", code=0):
            return subprocess.CompletedProcess(cmd, code, stdout=text, stderr="")

        self.assertEqual(cmd[0], "herdr")
        op = cmd[1:3]
        if op == ["pane", "process-info"]:
            return done(json.dumps({"result": {"process_info": {"foreground_processes": self.foreground}}}))
        if op == ["pane", "read"]:
            return done(self.screen)
        if op == ["agent", "explain"]:
            self.assertEqual(stdin, self.screen)
            self.assertIn("grok", cmd)
            if stdin in ("blocked", "working"):
                return done(json.dumps({"state": stdin}))
            return done(json.dumps({"state": "idle", "visible_idle": stdin.endswith("shortcuts")}))
        if op in (["pane", "send-text"], ["pane", "send-keys"]):
            self.writes.append(cmd)
            if self.failure == cmd[2]:
                return done(code=1)
            if op[1] == "send-text":
                self.screen = DRAFT
                if self.failure == "replacement":
                    self.foreground = [{"pid": 200, "argv": ["zsh"]}]
                elif self.failure == "approval":
                    self.screen = "blocked"
                elif self.failure == "no-echo":
                    self.screen = IDLE
            else:
                self.screen = "reply\n" + IDLE
            return done()
        if op == ["notification", "show"]:
            return done()
        self.fail(f"unexpected command {cmd}")

    def test_multiline_message_once_and_wait_for_new_answer(self):
        text = 'Prueba 💻\n"con comillas" | ejemplo'
        result = agents.prompt(self.agent, text, self.me, wait=10)
        self.assertEqual(result, {"sent": True, "foreign": False, "status": "idle"})
        self.assertEqual(self.writes, [
            ["herdr", "pane", "send-text", "w1:p2", "\x1b[200~" + text + "\x1b[201~"],
            ["herdr", "pane", "send-keys", "w1:p2", "enter"],
        ])
        self.assertEqual(agents.last_sent("w1:p2")["text"], text)
        self.assertGreaterEqual(self.now, agents.QUICK_S)

    def test_does_not_type_into_a_dialog_draft_busy_or_unverified_screen(self):
        for screen in ("blocked", "working", DRAFT, "shell prompt", ""):
            with self.subTest(screen=screen):
                self.screen = screen
                self.assertFalse(agents.prompt(self.agent, "task", self.me)["sent"])
        self.assertFalse(self.writes)

    def test_rejects_cached_process_replaced_cli_and_control_characters(self):
        cached = dict(self.agent, discovery="cache")
        self.assertFalse(agents.prompt(cached, "task", self.me)["sent"])
        for text in ("\x1b[201~\r", "text\x03", "  "):
            self.assertFalse(agents.prompt(self.agent, text, self.me)["sent"])
        self.foreground = [{"pid": 101, "argv": ["agent"]}]
        self.assertFalse(agents.prompt(self.agent, "task", self.me)["sent"])
        self.assertFalse(self.writes)

    def test_interruption_does_not_submit_or_retry(self):
        for failure in ("replacement", "approval", "no-echo", "send-text", "send-keys"):
            with self.subTest(failure=failure):
                self.writes.clear()
                self.screen = IDLE
                self.foreground = [{"pid": 100, "argv": ["agent"]}]
                self.failure = failure
                result = agents.prompt(self.agent, "task", self.me, wait=5)
                self.assertFalse(result["sent"])
                self.assertEqual(len(self.writes), 2 if failure == "send-keys" else 1)
                self.assertIsNone(agents.last_sent("w1:p2"))

    def test_a_concurrent_sender_cannot_append_to_the_first_prompt(self):
        with mock.patch.object(agents.fcntl, "flock", side_effect=BlockingIOError):
            result = agents.prompt(self.agent, "second task", self.me)
        self.assertEqual(result["status"], "error:agent_working")
        self.assertFalse(self.writes)

    def test_honors_owner_lock_and_signs_foreign_prompts(self):
        self.agent.update(owner="rosa", owner_label="Rosa")
        with mock.patch.object(herdr, "lock_owner", return_value="rosa"):
            self.assertEqual(agents.prompt(self.agent, "task", self.me)["status"], "error:locked")
        self.assertFalse(self.writes)
        with mock.patch.object(agents, "label_of", return_value="Alvaro"):
            self.assertTrue(agents.prompt(self.agent, "task", self.me)["sent"])
        self.assertIn("[Mensaje del agente de Alvaro] task", self.writes[0][-1])
        self.assertEqual(agents.recent_notes()[0]["to"], "rosa")

    def test_wait_needs_a_new_turn_and_supports_standalone_wait(self):
        self.assertEqual(agents._wait_pane(self.agent, 2, IDLE), "error:timeout")
        self.assertEqual(agents._wait_pane(self.agent, 0, IDLE), "error:agent_prompt_stalled")
        self.assertEqual(agents.wait_for(self.agent, 5), "idle")
        self.screen = "blocked"
        self.assertEqual(agents.wait_for(self.agent, 5), "blocked")
        with mock.patch.object(agents, "_pane_state", side_effect=[("idle", IDLE), ("working", "…"), ("idle", IDLE)]):
            self.assertEqual(agents._wait_pane(self.agent, 5, IDLE), "idle")

    def test_new_unregistered_agent_keeps_its_identity_for_spawn_prompt(self):
        target = dict(self.agent, pid=0)
        del target["discovery"]
        with mock.patch.object(agents, "_herdr_panes", return_value=[{"pane_id": "w1:p2"}]):
            self.assertEqual(agents._herdr_ready("w1:p2", target, 10), "idle")
        self.assertEqual((target["pid"], target["discovery"]), (100, "process"))
        self.assertTrue(agents.prompt(target, "task", self.me)["sent"])
