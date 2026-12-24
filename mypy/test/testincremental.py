"""Regression tests for incremental cache invalidation."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest

# Equal-size sources: changing int to str keeps the byte length the same.
_LIB_OK = "def f(x: int) -> int: return x\n"
_LIB_BAD = "def f(x: str) -> str: return x\n"
_APP = "from src.lib import f\ny: int = f(1)\n"


class IncrementalCacheMtimeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.mkdtemp()
        self.src = os.path.join(self.tempdir, "src")
        os.makedirs(self.src)
        self.lib = os.path.join(self.src, "lib.py")
        self._write(os.path.join(self.src, "__init__.py"), "")
        self._write(self.lib, _LIB_OK)
        self._write(os.path.join(self.src, "app.py"), _APP)
        assert len(_LIB_OK) == len(_LIB_BAD)

    def tearDown(self) -> None:
        for root, dirs, files in os.walk(self.tempdir, topdown=False):
            for name in files:
                os.remove(os.path.join(root, name))
            for name in dirs:
                os.rmdir(os.path.join(root, name))
        os.rmdir(self.tempdir)

    def _write(self, path: str, content: str) -> None:
        # Keep LF bytes on disk so size checks match the source strings on Windows.
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(content)

    def _run_mypy(self, *extra: str) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env.pop("MYPY_FORCE_COLOR", None)
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "mypy",
                "--show-error-codes",
                "--no-error-summary",
                "src",
                *extra,
            ],
            cwd=self.tempdir,
            capture_output=True,
            text=True,
            env=env,
        )

    def _set_mtime_ns(self, path: str, mtime_ns: int) -> None:
        os.utime(path, ns=(mtime_ns, mtime_ns))

    def test_equal_size_edit_same_second_different_ns(self) -> None:
        first = self._run_mypy()
        assert first.returncode == 0, first.stdout + first.stderr

        original_ns = os.stat(self.lib).st_mtime_ns
        second = original_ns // 1_000_000_000
        # Stay inside the same whole second, but move the sub-second timestamp.
        edited_ns = original_ns + 1_000_000
        if edited_ns // 1_000_000_000 != second:
            edited_ns = original_ns - 1_000_000

        self._write(self.lib, _LIB_BAD)
        self._set_mtime_ns(self.lib, edited_ns)
        st = os.stat(self.lib)
        assert st.st_size == len(_LIB_OK)
        assert int(st.st_mtime) == second

        result = self._run_mypy()
        output = result.stdout + result.stderr
        assert result.returncode != 0, output
        assert "src/app.py" in output.replace("\\", "/")
        assert "arg-type" in output or "return-value" in output

    def test_equal_size_edit_same_mtime_ns(self) -> None:
        first = self._run_mypy()
        assert first.returncode == 0, first.stdout + first.stderr

        original = os.stat(self.lib)
        self._write(self.lib, _LIB_BAD)
        self._set_mtime_ns(self.lib, original.st_mtime_ns)
        st = os.stat(self.lib)
        assert st.st_size == original.st_size
        assert st.st_mtime_ns == original.st_mtime_ns

        result = self._run_mypy()
        output = result.stdout + result.stderr
        assert result.returncode != 0, output
        assert "error:" in output

        clean = self._run_mypy("--no-incremental")
        assert clean.returncode != 0, clean.stdout + clean.stderr

    def test_unchanged_sources_still_use_cache(self) -> None:
        first = self._run_mypy()
        assert first.returncode == 0, first.stdout + first.stderr
        second = self._run_mypy()
        assert second.returncode == 0, second.stdout + second.stderr
