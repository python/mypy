"""End-to-end test cases for the daemon (dmypy).

These are special because they run multiple shell commands.

This also includes some unit tests.
"""

from __future__ import annotations

import os
import pathlib
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock

from mypy.build import ChangedSinceCache, build, load_trusted_cache
from mypy.dmypy_server import filter_out_missing_top_level_packages
from mypy.fscache import FileSystemCache
from mypy.modulefinder import BuildSource, SearchPaths
from mypy.options import Options
from mypy.test.config import PREFIX, test_temp_dir
from mypy.test.data import DataDrivenTestCase, DataSuite
from mypy.test.helpers import assert_string_arrays_equal, normalize_error_messages

# Files containing test cases descriptions.
daemon_files = ["daemon.test"]


class DaemonSuite(DataSuite):
    files = daemon_files

    def run_case(self, testcase: DataDrivenTestCase) -> None:
        try:
            test_daemon(testcase)
        finally:
            # Kill the daemon if it's still running.
            run_cmd("dmypy kill")


def test_daemon(testcase: DataDrivenTestCase) -> None:
    assert testcase.old_cwd is not None, "test was not properly set up"
    for i, step in enumerate(parse_script(testcase.input)):
        cmd = step[0]
        expected_lines = step[1:]
        assert cmd.startswith("$")
        cmd = cmd[1:].strip()
        cmd = cmd.replace("{python}", sys.executable)
        sts, output = run_cmd(cmd)
        output_lines = output.splitlines()
        output_lines = normalize_error_messages(output_lines)
        if sts:
            output_lines.append("== Return code: %d" % sts)
        assert_string_arrays_equal(
            expected_lines,
            output_lines,
            "Command %d (%s) did not give expected output" % (i + 1, cmd),
        )


def parse_script(input: list[str]) -> list[list[str]]:
    """Parse testcase.input into steps.

    Each command starts with a line starting with '$'.
    The first line (less '$') is sent to the shell.
    The remaining lines are expected output.
    """
    steps = []
    step: list[str] = []
    for line in input:
        if line.startswith("$"):
            if step:
                assert step[0].startswith("$")
                steps.append(step)
                step = []
        step.append(line)
    if step:
        steps.append(step)
    return steps


def run_cmd(input: str) -> tuple[int, str]:
    if input[1:].startswith("mypy run --") and "--show-error-codes" not in input:
        input += " --hide-error-codes"
    if input.startswith("dmypy "):
        input = sys.executable + " -m mypy." + input
    if input.startswith("mypy "):
        input = sys.executable + " -m" + input
    env = os.environ.copy()
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = PREFIX + (os.pathsep + existing if existing else "")
    try:
        output = subprocess.check_output(
            input, shell=True, stderr=subprocess.STDOUT, text=True, cwd=test_temp_dir, env=env
        )
        return 0, output
    except subprocess.CalledProcessError as err:
        return err.returncode, err.output


class DaemonUtilitySuite(unittest.TestCase):
    """Unit tests for helpers"""

    def test_filter_out_missing_top_level_packages(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            self.make_file(td, "base/a/")
            self.make_file(td, "base/b.py")
            self.make_file(td, "base/c.pyi")
            self.make_file(td, "base/missing.txt")
            self.make_file(td, "typeshed/d.pyi")
            self.make_file(td, "typeshed/@python2/e")  # outdated
            self.make_file(td, "pkg1/f-stubs")
            self.make_file(td, "pkg2/g-python2-stubs")  # outdated
            self.make_file(td, "mpath/sub/long_name/")

            def makepath(p: str) -> str:
                return os.path.join(td, p)

            search = SearchPaths(
                python_path=(makepath("base"),),
                mypy_path=(makepath("mpath/sub"),),
                package_path=(makepath("pkg1"), makepath("pkg2")),
                typeshed_path=(makepath("typeshed"),),
            )
            fscache = FileSystemCache()
            res = filter_out_missing_top_level_packages(
                {"a", "b", "c", "d", "e", "f", "g", "long_name", "ff", "missing"}, search, fscache
            )
            assert res == {"a", "b", "c", "d", "f", "long_name"}

    @unittest.skipIf(sys.platform == "win32", "needs symlinks")
    def test_changed_since_cache_matches_resolved_path_below_cwd(self) -> None:
        # getcwd() need not spell the working directory resolved, as on Windows with a
        # short name: here it names it through a symlink.
        with tempfile.TemporaryDirectory() as td:
            self.make_file(td, "real/pkg/__init__.py")
            link = os.path.join(td, "link")
            os.symlink(os.path.join(td, "real"), link)
            listed = os.path.realpath(os.path.join(td, "real", "pkg", "__init__.py"))
            with unittest.mock.patch("os.getcwd", return_value=link):
                changed = ChangedSinceCache([listed])
            assert os.path.join("pkg", "__init__.py") in changed
            assert changed.under_changed_package(os.path.join("pkg", "mod.py"))

    def test_trusted_cache_is_read_once(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            old_cwd = os.getcwd()
            os.chdir(td)
            try:
                self.make_file(td, "a.py")
                self.make_file(td, "pkg/__init__.py")
                self.make_file(td, "pkg/b.py")
                with open("changed.txt", "w") as f:
                    f.write("pkg/__init__.py\n")
                sources = [
                    BuildSource("a.py", "a", None, td),
                    BuildSource(os.path.join("pkg", "__init__.py"), "pkg", None, td),
                    BuildSource(os.path.join("pkg", "b.py"), "pkg.b", None, td),
                ]

                options = Options()
                options.cache_dir = os.path.join(td, ".mypy_cache")
                options.cache_fine_grained = True
                options.sqlite_cache = False
                options.follow_imports = "error"
                build(sources, options)

                options.use_fine_grained_cache = True
                options.fine_grained_incremental = True
                options.changed_since_cache_file = "changed.txt"
                trusted_cache = load_trusted_cache(options, sys.stdout)
                assert trusted_cache is not None
                ours = {source.path for source in sources}

                def our_modules(modules: dict[str, str]) -> dict[str, str]:
                    return {path: id for path, id in modules.items() if path in ours}

                assert our_modules(trusted_cache.modules) == {
                    "a.py": "a",
                    os.path.join("pkg", "__init__.py"): "pkg",
                    os.path.join("pkg", "b.py"): "pkg.b",
                }
                # pkg/b.py is below a changed __init__, so its module may have changed.
                assert our_modules(trusted_cache.known_modules()) == {"a.py": "a"}
                assert trusted_cache.files

                result = build(sources, options, trusted_cache=trusted_cache)
                assert result.used_cache
                assert result.manager.changed_since_cache is trusted_cache.changed
                # The build took every cache file read before it rather than reading it.
                assert trusted_cache.files == {}
            finally:
                os.chdir(old_cwd)

    def make_file(self, base: str, path: str) -> None:
        fullpath = os.path.join(base, path)
        os.makedirs(os.path.dirname(fullpath), exist_ok=True)
        if not path.endswith("/"):
            with open(fullpath, "w") as f:
                f.write("# test file")


class DaemonWatchSuite(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.temp_path = pathlib.Path(self.temp_dir.name)
        self.output_lines: list[str] = []
        self.stop_reader = False

    def _read_output(self) -> None:
        assert self.process.stdout
        for line in self.process.stdout:
            self.output_lines.append(line.strip())
            if self.stop_reader:
                break

    def _start_watching(self, args: str, start_daemon: bool = True) -> None:
        if start_daemon:
            subprocess.run(
                [sys.executable, "-m", "mypy.dmypy", "start"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                cwd=self.temp_path,
                check=True,
            )

        self.process = subprocess.Popen(
            [sys.executable, "-m", "mypy.dmypy", "watch", args],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            cwd=self.temp_path,
            text=True,
            universal_newlines=True,
            bufsize=1,
        )

        self.reader_thread = threading.Thread(target=self._read_output, daemon=True)
        self.reader_thread.start()

    def _wait_for_output(self, text: str, timeout: int = 5) -> bool:
        """Wait for text to appear in output within timeout seconds."""
        start_time = time.time()
        while time.time() - start_time < timeout:
            if any(text in line for line in self.output_lines):
                return True
            time.sleep(0.1)
        return False

    def test_watcher_reacts_to_file_changes(self) -> None:
        (self.temp_path / "valid.py").write_text(
            "def hello_world() -> str:\n    return 'Hello World!'"
        )

        self._start_watching(".")

        # The initial run can take a bit longer, therefore the 10s timeout
        self.assertTrue(self._wait_for_output("Success: no issues found in 1 source file", 10))

        (self.temp_path / "invalid.py").write_text(
            "def hello_world() -> int:\n    return 'Hello World!'"
        )

        self.assertTrue(self._wait_for_output("Incompatible return value type"))
        self.assertTrue(self._wait_for_output("Found 1 error in 1 file"))

    def tearDown(self) -> None:
        subprocess.run([sys.executable, "-m", "mypy.dmypy", "stop"], cwd=self.temp_path)

        if self.process.poll() is None:
            if sys.platform == "win32":
                self.process.kill()
            else:
                self.process.send_signal(signal.SIGINT)
                try:
                    self.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.process.kill()

        self.stop_reader = True
        if self.reader_thread.is_alive():
            self.reader_thread.join(timeout=5)

        self.temp_dir.cleanup()
