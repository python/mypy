"""Test cases for the command line.

To begin we test that "mypy <directory>[/]" always recurses down the
whole tree.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
import sysconfig
import tempfile
from types import SimpleNamespace
from unittest import mock

import mypy
from mypy.build import WorkerClient
from mypy.test.config import test_temp_dir
from mypy.test.data import DataDrivenTestCase, DataSuite
from mypy.test.helpers import (
    Suite,
    assert_string_arrays_equal,
    check_test_output_files,
    normalize_error_messages,
)

try:
    if sys.version_info >= (3, 14) and bool(sysconfig.get_config_var("Py_GIL_DISABLED")):
        # lxml doesn't support free-threading yet
        lxml = None
    else:
        import lxml  # type: ignore[import-untyped]
except ImportError:
    lxml = None

import pytest

# Path to Python 3 interpreter
python3_path = sys.executable

# Files containing test case descriptions.
cmdline_files = ["cmdline.test", "cmdline.pyproject.test", "reports.test", "envvars.test"]


class PythonCmdlineSuite(DataSuite):
    files = cmdline_files
    native_sep = True

    def run_case(self, testcase: DataDrivenTestCase) -> None:
        if lxml is None and os.path.basename(testcase.file) == "reports.test":
            pytest.skip("Cannot import lxml. Is it installed?")
        for step in [1] + sorted(testcase.output2):
            test_python_cmdline(testcase, step)


def test_python_cmdline(testcase: DataDrivenTestCase, step: int) -> None:
    assert testcase.old_cwd is not None, "test was not properly set up"
    # Write the program to a file.
    program = "_program.py"
    program_path = os.path.join(test_temp_dir, program)
    with open(program_path, "w", encoding="utf8") as file:
        for s in testcase.input:
            file.write(f"{s}\n")
    args = parse_args(normalize_devnull("\n".join(testcase.input)), step)
    custom_cwd = parse_cwd(testcase.input[1]) if len(testcase.input) > 1 else None
    args.append("--show-traceback")
    if "--error-summary" not in args:
        args.append("--no-error-summary")
    if "--show-error-codes" not in args:
        args.append("--hide-error-codes")
    if "--disallow-empty-bodies" not in args:
        args.append("--allow-empty-bodies")
    # Type check the program.
    fixed = [python3_path, "-m", "mypy"]
    env = os.environ.copy()
    env.pop("COLUMNS", None)
    extra_path = os.path.join(os.path.abspath(test_temp_dir), "pypath")
    # Use the same mypy installation as pytest, including the compiled wheel in CI.
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = os.path.dirname(os.path.abspath(mypy.__path__[0]))
    if os.path.isdir(extra_path):
        env["PYTHONPATH"] += os.pathsep + extra_path
    if existing:
        env["PYTHONPATH"] += os.pathsep + existing
    cwd = os.path.join(test_temp_dir, custom_cwd or "")
    args = [arg.replace("$CWD", os.path.abspath(cwd)) for arg in args]
    process = subprocess.Popen(
        fixed + args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=cwd, env=env
    )
    outb, errb = process.communicate()
    result = process.returncode
    # Split output into lines.
    out = [s.rstrip("\n\r") for s in str(outb, "utf8").splitlines()]
    err = [s.rstrip("\n\r") for s in str(errb, "utf8").splitlines()]

    if "PYCHARM_HOSTED" in os.environ:
        for pos, line in enumerate(err):
            if line.startswith("pydev debugger: "):
                # Delete the attaching debugger message itself, plus the extra newline added.
                del err[pos : pos + 2]
                break

    # Remove temp file.
    os.remove(program_path)
    # Compare actual output to expected.
    if testcase.output_files:
        # Ignore stdout, but we insist on empty stderr and zero status.
        if err or result:
            raise AssertionError(
                "Expected zero status and empty stderr%s, got %d and\n%s"
                % (" on step %d" % step if testcase.output2 else "", result, "\n".join(err + out))
            )
        check_test_output_files(testcase, step)
    else:
        if testcase.normalize_output:
            out = normalize_error_messages(err + out)
        obvious_result = 1 if out else 0
        if obvious_result != result:
            out.append(f"== Return code: {result}")
        expected_out = testcase.output if step == 1 else testcase.output2[step]
        # Strip "tmp/" out of the test so that # E: works...
        expected_out = [s.replace("tmp" + os.sep, "") for s in expected_out]
        assert_string_arrays_equal(
            expected_out,
            out,
            "Invalid output ({}, line {}){}".format(
                testcase.file, testcase.line, " on step %d" % step if testcase.output2 else ""
            ),
        )


def parse_args(text: str, step: int) -> list[str]:
    """Parse the program for the command line.

    This should have the form

      # cmd[N]: mypy <options>

    For example:

      # cmd: mypy pkg/ or # cmd2: mypy pkg/
    """
    m = re.search("# cmd: mypy (.*)$", text, flags=re.MULTILINE)
    if step > 1:
        alt_m = re.search(f"# cmd{step}: mypy (.*)$", text, flags=re.MULTILINE)
        if alt_m is not None:
            m = alt_m
    if not m:
        return []  # No args; mypy will spit out an error.
    return shlex.split(m.group(1))


def parse_cwd(line: str) -> str | None:
    """Parse the second line of the program for the command line.

    This should have the form

      # cwd: <directory>

    For example:

      # cwd: main/subdir
    """
    m = re.match("# cwd: (.*)$", line)
    return m.group(1) if m else None


def normalize_devnull(line: str) -> str:
    return line.replace("/dev/null", os.devnull)


class ParallelWorkerCmdlineSuite(Suite):
    def test_worker_command_python_path_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            status_file = os.path.join(tmpdir, "status")
            options_data = os.path.join(tmpdir, "options")
            python_path = os.path.join(tmpdir, "configured")
            env = {"PYTHONPATH": python_path, "MYPY_TEST_ENV": "preserved"}
            for version_info, expected_flag in [
                ((3, 10), []),
                ((3, 11), ["-P"]),
            ]:
                fake_sys = SimpleNamespace(executable=sys.executable, version_info=version_info)
                with (
                    mock.patch("mypy.build.sys", fake_sys),
                    mock.patch("mypy.build.subprocess.Popen") as popen,
                ):
                    WorkerClient(status_file, options_data, env)
                command, kwargs = popen.call_args
                assert command[0][: len(expected_flag) + 2] == [
                    sys.executable,
                    *expected_flag,
                    "-c",
                ]
                assert command[0][-2:] == [status_file, options_data]
                assert "console_entry()" in command[0][len(expected_flag) + 2]
                assert kwargs["env"] is env
                assert env == {"PYTHONPATH": python_path, "MYPY_TEST_ENV": "preserved"}

    def test_parallel_worker_does_not_shadow_stdlib(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            source_root = os.path.dirname(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            )
            shutil.copytree(
                os.path.join(source_root, "mypy"),
                os.path.join(tmpdir, "mypy"),
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
            with open(os.path.join(tmpdir, "random.py"), "w", encoding="utf-8") as f:
                f.write("raise RuntimeError('local random.py shadowed the standard library')\n")
            code = (
                "import importlib.util, os, sys\n"
                "package_dir = os.path.join(os.getcwd(), 'mypy')\n"
                "spec = importlib.util.spec_from_file_location("
                "'mypy', os.path.join(package_dir, '__init__.py'), "
                "submodule_search_locations=[package_dir])\n"
                "module = importlib.util.module_from_spec(spec)\n"
                "sys.modules['mypy'] = module\n"
                "spec.loader.exec_module(module)\n"
                "from mypy.__main__ import console_entry\n"
                "console_entry()\n"
            )
            env = os.environ.copy()
            env.pop("PYTHONPATH", None)
            cmd = [sys.executable, "-P", "-c", code, "-n2", "target"]
            os.mkdir(os.path.join(tmpdir, "target"))
            with open(os.path.join(tmpdir, "target", "main.py"), "w", encoding="utf-8") as f:
                f.write("x: int = 1\n")
            proc = subprocess.run(
                cmd,
                cwd=tmpdir,
                env=env,
                capture_output=True,
                text=True,
            )
            assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
            assert "Success: no issues found" in proc.stdout
            assert not any(
                filename.startswith(".mypy_worker.") and filename.endswith(".json")
                for filename in os.listdir(tmpdir)
            )

    def test_parallel_worker_from_installed_mypy(self) -> None:
        installed_mypy = os.path.join(sysconfig.get_paths()["purelib"], "mypy", "__main__.py")
        if not os.path.isfile(installed_mypy):
            pytest.skip("mypy is not installed in this interpreter")

        with tempfile.TemporaryDirectory() as tmpdir:
            with open(os.path.join(tmpdir, "main.py"), "w", encoding="utf-8") as f:
                f.write("x: int = 1\n")
            env = os.environ.copy()
            env.pop("PYTHONPATH", None)
            cmd = [
                sys.executable,
                *(["-P"] if sys.version_info >= (3, 11) else []),
                "-m",
                "mypy",
                "-n2",
                ".",
            ]
            proc = subprocess.run(cmd, cwd=tmpdir, env=env, capture_output=True, text=True)
            assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
            assert "Success: no issues found" in proc.stdout
