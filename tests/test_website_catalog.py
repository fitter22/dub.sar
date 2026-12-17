"""Catalog metadata used by the website, read from examples/*.dub."""

import importlib.util
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
PREPARE_ASSETS = REPO_ROOT / "website" / "scripts" / "prepare_assets.py"


def _load_prepare_assets():
    spec = importlib.util.spec_from_file_location("prepare_assets", PREPARE_ASSETS)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load {PREPARE_ASSETS}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


RUNNER_PATH = REPO_ROOT / "website" / "runtime" / "runner.py"


def _load_runner():
    spec = importlib.util.spec_from_file_location("website_runner", RUNNER_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load {RUNNER_PATH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class WebsiteCatalogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = {
            entry["id"]: entry
            for entry in _load_prepare_assets().build_catalog(REPO_ROOT / "examples")
        }
        cls.runner = _load_runner()

    def test_first_tablet_scholar_is_beginner_scholar(self):
        entry = self.catalog["first_tablet_scholar"]
        self.assertEqual(entry["difficulty"], "beginner")
        self.assertEqual(entry["mode"], "scholar")
        self.assertIn("problem section", entry["purpose"])
        self.assertIn("problem", entry["source"])

    def test_reciprocal_lookup_is_tablet_mastery(self):
        entry = self.catalog["reciprocal_lookup"]
        self.assertEqual(entry["mode"], "tablet")
        self.assertEqual(entry["difficulty"], "mastery")

    def test_first_tablet_is_mixed(self):
        self.assertEqual(self.catalog["first_tablet"]["mode"], "mixed")

    def test_every_example_has_source(self):
        self.assertGreaterEqual(len(self.catalog), 40)
        for entry in self.catalog.values():
            self.assertTrue(entry["source"].strip())
            self.assertIn(entry["mode"], {"scholar", "tablet", "mixed"})

    def test_runner_executes_scholar_interpreter_and_vm(self):
        import json

        source = (
            "problem\n"
            "    w : 3 meter\n"
            "    h : 4 meter\n"
            "    hyp_sq : w w multiply h h multiply add\n"
            "    hyp : hyp_sq square-root\n"
            "result\n"
            "    hyp\n"
        )
        for backend in ("interpreter", "vm"):
            raw = self.runner.execute(source, backend, "")
            res = json.loads(raw)
            self.assertTrue(res["ok"])
            self.assertEqual(res["output"], ["5 meter"])

    def test_runner_reports_diagnostics_and_position(self):
        import json

        bad_source = "problem\n    x : 3 meter + 2 day\nresult\n    x\n"
        raw = self.runner.execute(bad_source, "interpreter", "")
        res = json.loads(raw)
        self.assertFalse(res["ok"])
        self.assertEqual(res["errorType"], "DubSarUnitError")
        self.assertEqual(res["line"], 2)
        self.assertEqual(res["col"], 17)
        self.assertIn("DubSarUnitError", res["diagnostic"])

    def test_runner_handles_interactive_input(self):
        import json

        source = "problem\n    a : ask \"first\"\n    b : ask \"second\"\nresult\n    a b add\n"
        raw = self.runner.execute(source, "interpreter", "12\n34\n")
        res = json.loads(raw)
        self.assertTrue(res["ok"])
        self.assertEqual(res["output"], ["46"])


if __name__ == "__main__":
    unittest.main()
