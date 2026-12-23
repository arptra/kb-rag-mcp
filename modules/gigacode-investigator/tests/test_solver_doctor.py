"""The optional solver must not make doctor or an installed update unusable."""

import contextlib
import io
import os
import sys
import tempfile
import unittest
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from investigator import cli


class SolverDoctor(unittest.TestCase):
    def diagnose(self, **overrides):
        cfg = {
            "active_experiments": True,
            "experiment_passes": 2,
            "solver_backend": "auto",
            "solver_timeout_ms": 721,
            "solver_max_nodes": 890,
            "sources": {},
            **overrides,
        }
        stream = io.StringIO()
        with patch.object(cli, "cli_info", return_value={"available": True}):
            with contextlib.redirect_stdout(stream):
                self.assertEqual(cli.doctor(cfg, False, None), 0)
        return stream.getvalue()

    def test_auto_displays_budgets_and_actual_fallback(self):
        with tempfile.TemporaryDirectory() as path:
            Path(path, "z3.py").write_text("raise ImportError('unavailable')")
            with patch.dict(os.environ, PYTHONPATH=path):
                text = self.diagnose()
        for term in (
            "auto",
            "4096",
            "721 мс",
            "890 узлов",
            sys.executable,
            "z3-solver недоступен",
            "резервный решатель Python · тест пройден",
        ):
            self.assertIn(term, text)

    def test_failing_native_import_is_isolated(self):
        with tempfile.TemporaryDirectory() as path:
            Path(path, "z3.py").write_text("import sys\nsys.exit(5)")
            with patch.dict(os.environ, PYTHONPATH=path):
                text = self.diagnose(solver_backend="z3")
        self.assertIn("не пройдена", text)
        self.assertIn("solver_backend=python", text)
        self.assertNotIn("тест пройден", text)

    def test_disabled_and_python_mode_skip_native_import(self):
        with patch.object(cli, "proc") as launch:
            self.assertIn("не используется", self.diagnose(active_experiments=False))
            self.assertIn("не используется", self.diagnose(experiment_passes=0))
            self.assertIn("Используется Python", self.diagnose(solver_backend="python"))
            launch.assert_not_called()

    @unittest.skipUnless(find_spec("z3"), "optional z3-solver binding")
    def test_z3_can_actually_solve_the_probe(self):
        text = self.diagnose(solver_backend="z3")
        self.assertIn("z3-solver доступен", text)
        self.assertIn("тест Z3 пройден", text)
