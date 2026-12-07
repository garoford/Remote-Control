import unittest
from unittest import mock

from remote_control import herdr


class WhichPaneTests(unittest.TestCase):
    def which(self, pane, lines, texts):
        snap = {"snapshot": {"panes": [{"pane_id": p} for p in texts]}}
        with mock.patch.object(herdr, "_api", return_value=snap), mock.patch.object(herdr, "_pane_text_cached", side_effect=lambda p: texts[p]):
            return herdr.which_pane(pane, lines)

    TEXTS = {"w1:p1": "deploy listo para produccion", "w2:p1": "Responde solo con la palabra listo ok"}

    def test_the_mark_is_kept_when_its_text_matches(self):
        self.assertEqual(self.which("w1:p1", ["deploy listo"], self.TEXTS), {"ok": True, "pane": "w1:p1"})

    def test_a_twin_tabs_mark_gives_way_to_the_pane_showing_the_text(self):
        self.assertEqual(self.which("w1:p1", ["Responde solo con la palabra"], self.TEXTS), {"ok": True, "pane": "w2:p1"})

    def test_no_text_or_no_match_keeps_the_mark(self):
        self.assertEqual(self.which("w1:p1", [], self.TEXTS)["pane"], "w1:p1")
        self.assertEqual(self.which("w1:p1", ["nada de esto aparece"], self.TEXTS)["pane"], "w1:p1")


if __name__ == "__main__":
    unittest.main()
