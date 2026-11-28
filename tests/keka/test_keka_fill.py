"""Checks for keka_fill.py that need no browser. Run: python -m unittest discover tests/keka"""
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src" / "Nyvora.App" / "keka"))
import keka_fill  # noqa: E402


class FakeEl:
    def __init__(self, y, popup=False):
        self.y, self.popup = y, popup

    def is_visible(self):
        return True

    def bounding_box(self):
        return {"x": 10, "y": self.y, "width": 200, "height": 20}

    def evaluate(self, script, arg=None):
        return self.popup


class FakeLoc:
    def __init__(self, els):
        self.els = els

    def count(self):
        return len(self.els)

    def nth(self, i):
        return self.els[i]


class FakePage:
    def __init__(self, els):
        self.els = els

    def get_by_text(self, text, exact=False):
        return FakeLoc(self.els)


class WorkItemRowTests(unittest.TestCase):
    def test_skips_the_item_in_the_open_add_time_entry_list(self):
        # On a new week the list is still open right after choosing the work item; its entry sits above the new row.
        page = FakePage([FakeEl(380, popup=True), FakeEl(455)])
        self.assertEqual(keka_fill.work_item_row(page, "INKARP", below_y=350)["y"], 455)

    def test_only_the_list_means_no_row_yet(self):
        self.assertIsNone(keka_fill.work_item_row(FakePage([FakeEl(380, popup=True)]), "INKARP", below_y=350))

    def test_ignores_matches_above_the_day_header(self):
        self.assertEqual(keka_fill.work_item_row(FakePage([FakeEl(100), FakeEl(455)]), "INKARP", below_y=350)["y"], 455)


class LaunchRetryTests(unittest.TestCase):
    def test_waits_for_the_previous_edge_to_let_go_of_the_profile(self):
        calls = []

        class Ctx:
            pages = []

            def new_page(self):
                class Page:
                    url = "https://x.keka.com/"

                    def set_default_timeout(self, ms): pass

                    def goto(self, *a, **k): pass

                    def wait_for_load_state(self, *a, **k): pass
                return Page()

        class Chromium:
            def launch_persistent_context(self, profile, **kw):
                calls.append(1)
                if len(calls) < 3:
                    raise RuntimeError("Opening in existing browser session.")
                return Ctx()

        class P:
            chromium = Chromium()

        class Args:
            browser_path, profile, url = None, "profile", "https://x.keka.com/"

        sleep = keka_fill.time.sleep
        keka_fill.time.sleep = lambda s: None
        try:
            keka_fill.launch(P(), Args(), headless=False)
        finally:
            keka_fill.time.sleep = sleep
        self.assertEqual(len(calls), 3)


if __name__ == "__main__":
    unittest.main()
