"""Test that slow-to-import modules aren't imported in common mypy runs."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest

# Slow or rarely needed modules that shouldn't be imported in a warm run without errors.
SLOW_MODULES = {
    "concurrent.futures",
    "configparser",
    "curses",
    "importlib.resources",
    "logging",
    "pathspec",
    "pprint",
    "psutil",
    "tempfile",
    "textwrap",
    "tomllib",
    "traceback",
}

# The coordinator needs argparse (which uses shutil and, on some versions, inspect).
SLOW_MODULES_WORKER = SLOW_MODULES | {"argparse", "inspect", "platform", "shutil"}

# Only trace imports in child processes (workers), not in the coordinator.
RUN_TRACING_WORKERS = """
import os
from mypy.__main__ import console_entry
os.environ["PYTHONPROFILEIMPORTTIME"] = "1"
console_entry()
"""

IMPORT_BASELINE = """
try:
    import meteorjson
except ImportError:
    pass
"""


class StartupImportSuite(unittest.TestCase):
    def setUp(self) -> None:
        # Use a temporary directory to isolate the test from the environment.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        with open(os.path.join(self.dir, "main.py"), "w") as f:
            f.write("x: int = 1\n")

    def run_python(self, args: list[str]) -> set[str]:
        """Run Python and return the modules imported by traced processes."""
        env = os.environ.copy()
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        env["PYTHONPATH"] = os.pathsep.join(filter(None, [root, env.get("PYTHONPATH")]))
        for var in (
            "PYTHONPROFILEIMPORTTIME",
            "MYPY_NUM_WORKERS",
            "MYPY_FORCE_COLOR",
            "FORCE_COLOR",  # Colors need curses
        ):
            env.pop(var, None)
        proc = subprocess.run(
            [sys.executable, *args], cwd=self.dir, env=env, capture_output=True, text=True
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        return {
            line.rsplit("|", 1)[1].strip()
            for line in proc.stderr.splitlines()
            if line.startswith("import time:")
        }

    def check(self, args: list[str], expected: str, slow: set[str]) -> None:
        # Ignore anything imported by the environment, such as via .pth files, or by
        # meteorjson, which is an optional dependency that has slow imports.
        baseline = self.run_python(["-X", "importtime", "-c", IMPORT_BASELINE])
        self.run_python(args)  # Populate cache
        imported = self.run_python(args)
        assert expected in imported, "import tracing didn't work"
        bad = sorted((imported & slow) - baseline)
        assert not bad, (
            f"Slow modules imported during startup: {', '.join(bad)}. "
            "Import them lazily, or update the list in this file if this is unavoidable."
        )

    def test_warm_run(self) -> None:
        args = ["-X", "importtime", "-m", "mypy", "-n0", "main.py"]
        self.check(args, "mypy.main", SLOW_MODULES)

    def test_worker(self) -> None:
        args = ["-c", RUN_TRACING_WORKERS, "-n1", "main.py"]
        self.check(args, "mypy.build_worker.worker", SLOW_MODULES_WORKER)
