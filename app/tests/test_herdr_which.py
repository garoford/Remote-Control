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


class StaleTitleTests(unittest.TestCase):
    """The client's title names a tab, but the screen shows a twin one."""

    def layout(self, tab, a, b):
        return {
            "tab_id": tab,
            "area": {"x": 0, "y": 0, "width": 160, "height": 40},
            "panes": [
                {"pane_id": a, "rect": {"x": 0, "y": 0, "width": 80, "height": 40}},
                {"pane_id": b, "rect": {"x": 80, "y": 0, "width": 80, "height": 40}},
            ],
        }

    def test_the_text_on_screen_beats_a_stale_title(self):
        boxes = [
            {"x": 0, "y": 0, "w": 80, "h": 40, "lines": ["planner decisiones globales"]},
            {"x": 80, "y": 0, "w": 80, "h": 40, "lines": ["corre un local host de esto"]},
        ]
        titled = self.layout("w9:t1", "w9:p1", "w9:p2")
        twin = self.layout("wE:t1", "wE:p1", "wE:p2")
        snap = {"layouts": [titled, twin]}
        texts = {"w9:p1": "otra cosa", "w9:p2": "nada", "wE:p1": "planner decisiones globales", "wE:p2": "corre un local host de esto"}
        with mock.patch.object(herdr, "_pane_text_cached", side_effect=lambda p: texts[p]):
            ids = herdr._shape_fit(boxes, herdr._layout_panes(titled), herdr.VIEW_TOLERANCE)[0]
            self.assertFalse(herdr._title_holds(boxes, ids, titled, snap))
            ids = herdr._shape_fit(boxes, herdr._layout_panes(twin), herdr.VIEW_TOLERANCE)[0]
            self.assertTrue(herdr._title_holds(boxes, ids, twin, snap))
