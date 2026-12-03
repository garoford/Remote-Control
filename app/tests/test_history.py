import shutil
import subprocess
import time
import unittest

from remote_control.history import (
    cancel_copy_mode,
    capture_scrollback,
    capture_visible,
    find_suffix,
    history_payload,
    close_session,
    list_sessions,
    normalize_line,
    scroll_history,
    scrollback_payload,
    scrollback_state,
)


class HistorySuffixTests(unittest.TestCase):
    def test_empty_fingerprint_is_full(self):
        lines = [f"line {i}" for i in range(10)]
        mode, out = find_suffix(lines, [])
        self.assertEqual(mode, "full")
        self.assertEqual(out, lines)

    def test_suffix_after_fingerprint(self):
        lines = ["a", "b", "c", "d", "e", "f"]
        mode, out = find_suffix(lines, ["c", "d"])
        self.assertEqual(mode, "suffix")
        self.assertEqual(out, ["e", "f"])

    def test_fingerprint_uses_last_match(self):
        lines = ["x", "y", "x", "y", "z"]
        mode, out = find_suffix(lines, ["x", "y"])
        self.assertEqual(mode, "suffix")
        self.assertEqual(out, ["z"])

    def test_missing_fingerprint_is_full(self):
        lines = ["only", "these"]
        mode, out = find_suffix(lines, ["nope"])
        self.assertEqual(mode, "full")
        self.assertEqual(out, lines)

    def test_trailing_space_does_not_break_match(self):
        lines = ["prompt %  ", "hello"]
        mode, out = find_suffix(lines, ["prompt %"])
        self.assertEqual(mode, "suffix")
        self.assertEqual(out, ["hello"])

    def test_normalize_strips_cr(self):
        self.assertEqual(normalize_line("hi \r\n"), "hi")

    def test_tmux_capture_reconciles_suffix(self):
        if not shutil.which("tmux"):
            self.skipTest("tmux missing")
        socket = "rc-testhist"
        tab = "rcabc1234567aa"
        subprocess.run(["tmux", "-L", socket, "kill-server"], check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        started = subprocess.run(
            ["tmux", "-L", socket, "new-session", "-d", "-s", tab, "--", "bash", "--norc", "--noprofile"],
            check=False,
        )
        if started.returncode != 0:
            self.skipTest("could not start tmux")
        try:
            for text in ("echo rc-hist-one", "echo rc-hist-two", "echo rc-hist-three"):
                subprocess.run(
                    ["tmux", "-L", socket, "send-keys", "-t", tab, text, "Enter"],
                    check=True,
                )
            time.sleep(0.4)
            payload = history_payload(tab, ["rc-hist-one"], socket=socket)
            self.assertIsNotNone(payload)
            self.assertIn("all", payload)
            self.assertIn("rc-hist-one", "\n".join(payload["all"]))
            self.assertIn("rc-hist-three", "\n".join(payload["all"]))
            joined = "\n".join(payload["lines"])
            if payload["mode"] == "suffix":
                self.assertIn("rc-hist-two", joined)
                self.assertIn("rc-hist-three", joined)
                self.assertNotIn("rc-hist-one", joined)
            else:
                self.assertIn("rc-hist-three", joined)
        finally:
            subprocess.run(
                ["tmux", "-L", socket, "kill-server"],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

    def test_cancel_unknown_tab_is_false(self) -> None:
        self.assertFalse(cancel_copy_mode("rcnotasession1"))

    def test_cancel_leaves_copy_mode(self) -> None:
        if not shutil.which("tmux"):
            self.skipTest("tmux missing")
        socket = "rc-testcopy"
        tab = "rcabc1234567bb"
        subprocess.run(
            ["tmux", "-L", socket, "kill-server"],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        started = subprocess.run(
            [
                "tmux",
                "-L",
                socket,
                "new-session",
                "-d",
                "-s",
                tab,
                "--",
                "bash",
                "--norc",
                "--noprofile",
            ],
            check=False,
        )
        if started.returncode != 0:
            self.skipTest("could not start tmux")
        try:
            entered = subprocess.run(
                ["tmux", "-L", socket, "copy-mode", "-t", tab],
                check=False,
            )
            self.assertEqual(entered.returncode, 0)
            mode = subprocess.run(
                ["tmux", "-L", socket, "display-message", "-p", "-t", tab, "#{pane_in_mode}"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(mode.stdout.strip(), "1")
            self.assertTrue(cancel_copy_mode(tab, socket=socket))
            left = subprocess.run(
                ["tmux", "-L", socket, "display-message", "-p", "-t", tab, "#{pane_in_mode}"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(left.stdout.strip(), "0")
            self.assertFalse(cancel_copy_mode(tab, socket=socket))
        finally:
            subprocess.run(
                ["tmux", "-L", socket, "kill-server"],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

    def test_scroll_unknown_tab_is_none(self) -> None:
        self.assertIsNone(scroll_history("rcnotasession1", -8))

    def test_scroll_history_clamps_and_returns(self) -> None:
        if not shutil.which("tmux"):
            self.skipTest("tmux missing")
        socket = "rc-testscroll"
        tab = "rcabc1234567cc"
        subprocess.run(
            ["tmux", "-L", socket, "kill-server"],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        started = subprocess.run(
            [
                "tmux",
                "-L",
                socket,
                "new-session",
                "-d",
                "-s",
                tab,
                "--",
                "bash",
                "--norc",
                "--noprofile",
            ],
            check=False,
        )
        if started.returncode != 0:
            self.skipTest("could not start tmux")
        try:
            for i in range(1, 60):
                subprocess.run(
                    ["tmux", "-L", socket, "send-keys", "-t", tab, f"echo line-{i}", "Enter"],
                    check=True,
                )
            time.sleep(0.4)
            up = scroll_history(tab, -12, socket=socket)
            self.assertIsNotNone(up)
            self.assertTrue(up["ok"])
            self.assertTrue(up["in_mode"])
            self.assertEqual(up["position"], 12)
            self.assertEqual(up["moved"], -12)
            top = scroll_history(tab, -80, socket=socket)
            self.assertIsNotNone(top)
            if top["position"] < top["history"]:
                top = scroll_history(tab, -80, socket=socket)
            self.assertIsNotNone(top)
            self.assertTrue(top["in_mode"])
            self.assertEqual(top["position"], top["history"])
            stuck = scroll_history(tab, -20, socket=socket)
            self.assertIsNotNone(stuck)
            self.assertEqual(stuck["position"], stuck["history"])
            self.assertEqual(stuck["moved"], 0)
            view = subprocess.run(
                ["tmux", "-L", socket, "capture-pane", "-p", "-t", tab],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertIn("line-", view.stdout)
            down = scroll_history(tab, 4, socket=socket)
            self.assertIsNotNone(down)
            self.assertTrue(down["in_mode"])
            self.assertEqual(down["position"], top["history"] - 4)
            live = scroll_history(tab, 80, socket=socket)
            self.assertIsNotNone(live)
            if live["in_mode"]:
                live = scroll_history(tab, 80, socket=socket)
            self.assertIsNotNone(live)
            self.assertFalse(live["in_mode"])
            self.assertEqual(live["position"], 0)
            again = scroll_history(tab, 5, socket=socket)
            self.assertIsNotNone(again)
            self.assertFalse(again["in_mode"])
            self.assertEqual(again["moved"], 0)
        finally:
            subprocess.run(
                ["tmux", "-L", socket, "kill-server"],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

    def test_scrollback_unknown_tab_is_none(self) -> None:
        payload = scrollback_payload("rcnotasession1", None, None)
        self.assertEqual(payload["mode"], "none")
        self.assertEqual(payload["lines"], [])
        self.assertEqual(payload["size"], 0)

    def test_scrollback_excludes_visible_and_append(self) -> None:
        if not shutil.which("tmux"):
            self.skipTest("tmux missing")
        socket = "rc-testsb"
        tab = "rcabc1234567dd"
        subprocess.run(
            ["tmux", "-L", socket, "kill-server"],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        started = subprocess.run(
            [
                "tmux",
                "-L",
                socket,
                "new-session",
                "-d",
                "-s",
                tab,
                "-x",
                "80",
                "-y",
                "10",
                "--",
                "bash",
                "--norc",
                "--noprofile",
            ],
            check=False,
        )
        if started.returncode != 0:
            self.skipTest("could not start tmux")
        try:
            subprocess.run(
                ["tmux", "-L", socket, "resize-window", "-t", tab, "-x", "80", "-y", "10"],
                check=False,
            )
            subprocess.run(
                ["tmux", "-L", socket, "send-keys", "-t", tab, "seq 1 60", "Enter"],
                check=True,
            )
            time.sleep(0.5)
            state = scrollback_state(tab, socket)
            self.assertIsNotNone(state)
            lines = capture_scrollback(tab, None, socket)
            self.assertIsNotNone(lines)
            self.assertEqual(state["history_size"], len(lines))
            self.assertGreater(state["history_size"], 0)
            visible = capture_visible(tab, socket)
            self.assertIsNotNone(visible)
            self.assertTrue(visible)
            if lines:
                self.assertNotEqual(
                    normalize_line(lines[-1]),
                    normalize_line(visible[0]),
                )
            full = scrollback_payload(tab, None, None, socket=socket)
            self.assertEqual(full["mode"], "full")
            self.assertEqual(full["size"], len(full["lines"]))
            self.assertEqual(full["w"], state["pane_width"])
            same = scrollback_payload(tab, full["size"], full["w"], socket=socket)
            self.assertEqual(same["mode"], "append")
            self.assertEqual(same["lines"], [])
            subprocess.run(
                ["tmux", "-L", socket, "send-keys", "-t", tab, "echo rc-sb-more", "Enter"],
                check=True,
            )
            time.sleep(0.4)
            after = scrollback_payload(tab, full["size"], full["w"], socket=socket)
            self.assertEqual(after["mode"], "append")
            self.assertGreater(after["size"], full["size"])
            self.assertEqual(after["size"] - full["size"], len(after["lines"]))
            wrong_w = scrollback_payload(tab, after["size"], full["w"] + 11, socket=socket)
            self.assertEqual(wrong_w["mode"], "full")
            stale = scrollback_payload(tab, after["size"] + 50, after["w"], socket=socket)
            self.assertEqual(stale["mode"], "full")
        finally:
            subprocess.run(
                ["tmux", "-L", socket, "kill-server"],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )


class SessionsTests(unittest.TestCase):
    def test_close_session_rejects_a_bad_name(self) -> None:
        self.assertFalse(close_session("nope"))
        self.assertFalse(close_session("rcshort"))

    def test_list_sessions_unknown_socket_is_empty(self) -> None:
        self.assertEqual(list_sessions(socket="rc-noreplay"), [])

    def test_list_sessions_reports_the_shell(self) -> None:
        if not shutil.which("tmux"):
            self.skipTest("tmux missing")
        socket = "rc-testreplay"
        tab = "rcabc1234567bb"
        subprocess.run(
            ["tmux", "-L", socket, "kill-server"],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        started = subprocess.run(
            [
                "tmux",
                "-L",
                socket,
                "new-session",
                "-d",
                "-s",
                tab,
                "-x",
                "80",
                "-y",
                "8",
                "--",
                "bash",
                "--norc",
                "--noprofile",
            ],
            check=False,
        )
        if started.returncode != 0:
            self.skipTest("could not start tmux")
        try:
            for i in range(12):
                subprocess.run(
                    [
                        "tmux",
                        "-L",
                        socket,
                        "send-keys",
                        "-t",
                        tab,
                        f"echo rc-session-{i}",
                        "Enter",
                    ],
                    check=True,
                )
            time.sleep(0.5)
            sessions = list_sessions(socket)
            self.assertEqual([item["id"] for item in sessions], [tab])
            self.assertEqual(sessions[0]["command"], "bash")
            before = scrollback_state(tab, socket)
            self.assertIsNotNone(before)
            self.assertGreater(before["history_size"], 0)
            subprocess.run(
                ["tmux", "-L", socket, "send-keys", "-t", tab, "clear", "Enter"],
                check=True,
            )
            time.sleep(0.4)
            after = scrollback_state(tab, socket)
            self.assertIsNotNone(after)
            self.assertEqual(after["history_size"], 0)
        finally:
            subprocess.run(
                ["tmux", "-L", socket, "kill-server"],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )


if __name__ == "__main__":
    unittest.main()


class TabSizeTests(unittest.TestCase):
    def size(self, out: str, prof: str) -> dict:
        from unittest import mock

        from remote_control import history

        done = subprocess.CompletedProcess([], 0, stdout=out, stderr="")
        with mock.patch.object(history, "_tmux", lambda *a, **k: done):
            return history.tab_size("rcabcdefghij", prof)

    def test_owner_devices_get_the_size_too(self):
        # A second device of the same profile follows it, scaled.
        self.assertEqual(self.size("120\t40\tpcuenta2\tzsh\n", "pcuenta2"), {"guest": False, "cols": 120, "rows": 40})

    def test_other_profile_is_a_guest(self):
        self.assertEqual(self.size("120\t40\tpcuenta2\tzsh\n", "p"), {"guest": True, "cols": 120, "rows": 40})

    def test_unreadable_size(self):
        self.assertEqual(self.size("", "p"), {"guest": False})


class ClaimTabSizeTests(unittest.TestCase):
    def claim(self, out: str, prof: str, cols: int = 100, rows: int = 30) -> tuple[dict, list]:
        from unittest import mock

        from remote_control import history

        calls = []

        def fake(socket, *args, **kw):
            calls.append(args)
            return subprocess.CompletedProcess([], 0, stdout=out if args[0] == "display-message" else "", stderr="")

        with mock.patch.object(history, "_tmux", fake):
            return history.claim_tab_size("rcabcdefghij", prof, cols, rows), calls

    def test_owner_device_takes_the_size(self):
        result, calls = self.claim("120\t40\tpcuenta2\tzsh\n", "pcuenta2")
        self.assertEqual(result, {"ok": True})
        self.assertIn(("resize-window", "-t", "=rcabcdefghij:", "-x", "100", "-y", "30"), calls)

    def test_other_profile_only_watches(self):
        result, calls = self.claim("120\t40\tpcuenta2\tzsh\n", "p")
        self.assertEqual(result, {"ok": False})
        self.assertFalse(any(c[0] == "resize-window" for c in calls))

    def test_same_size_is_not_resized(self):
        result, calls = self.claim("100\t30\tp\tzsh\n", "p")
        self.assertEqual(result, {"ok": True})
        self.assertFalse(any(c[0] == "resize-window" for c in calls))

    def claim_herdr(self, dev: str, sessions: str, cols: int = 100, rows: int = 30) -> tuple[dict, list]:
        from unittest import mock

        from remote_control import history

        calls = []

        def fake(socket, *args, **kw):
            calls.append(args)
            if args[0] == "display-message":
                out = "120\t40\tpcuenta2\therdr\n"
            elif args[0] == "list-sessions":
                out = sessions
            else:
                out = ""
            return subprocess.CompletedProcess([], 0, stdout=out, stderr="")

        with mock.patch.object(history, "_tmux", fake):
            return history.claim_tab_size("rcabcdefghij", "p", cols, rows, dev=dev), calls

    def test_herdr_tab_sizes_only_this_devices_view(self):
        sessions = "hv-dabcdefgh1-rcabcdefghij\t\t171x35\nrcabcdefghij\tdzzzzzzzz9\t120x40\n"
        result, calls = self.claim_herdr("dabcdefgh1", sessions, cols=174, rows=36)
        self.assertEqual(result, {"ok": True})
        resizes = [c for c in calls if c[0] == "resize-window"]
        self.assertEqual(resizes, [("resize-window", "-t", "=hv-dabcdefgh1-rcabcdefghij:", "-x", "174", "-y", "36")])

    def test_herdr_view_same_size_is_not_resized(self):
        sessions = "hv-dabcdefgh1-rcabcdefghij\t\t100x30\n"
        result, calls = self.claim_herdr("dabcdefgh1", sessions)
        self.assertEqual(result, {"ok": True})
        self.assertFalse(any(c[0] == "resize-window" for c in calls))

    def test_herdr_tab_without_a_view_of_this_device_is_skipped(self):
        sessions = "rcabcdefghij\tdzzzzzzzz9\t120x40\n"
        for dev in ("dabcdefgh1", ""):
            result, calls = self.claim_herdr(dev, sessions)
            self.assertEqual(result, {"ok": False})
            self.assertFalse(any(c[0] == "resize-window" for c in calls))

    def test_bad_size_is_rejected(self):
        result, calls = self.claim("120\t40\tp\tzsh\n", "p", cols=0)
        self.assertEqual(result, {"ok": False})
        self.assertEqual(calls, [])


class HerdrSizeTests(unittest.TestCase):
    def test_view_gets_its_own_screen_size_back(self):
        from unittest import mock

        from remote_control import history

        calls = []

        def fake(socket, *args, **kw):
            calls.append(args)
            if args[0] == "list-sessions":
                out = "hv-dabcdefgh1-rcabcdefghij\t\nrcabcdefghij\tdzzzzzzzz9\n"
            elif args[0] == "list-clients":
                out = "/dev/pts/6\thv-dabcdefgh1-rcabcdefghij\t237\t49\tattached,ignore-size,UTF-8\n/dev/pts/7\trcabcdefghij\t42\t34\tattached\n"
            else:
                out = ""
            return subprocess.CompletedProcess([], 0, stdout=out, stderr="")

        with mock.patch.object(history, "_tmux", fake):
            self.assertEqual(history.herdr_size("rcabcdefghij", "dabcdefgh1"), {"guest": False, "view": "237x49"})
        self.assertIn(("refresh-client", "-t", "/dev/pts/6", "-f", "!ignore-size"), calls)
        self.assertIn(("resize-window", "-t", "=hv-dabcdefgh1-rcabcdefghij:", "-x", "237", "-y", "49"), calls)
        # The other device's session is left alone.
        self.assertFalse(any("/dev/pts/7" in c for c in calls))
