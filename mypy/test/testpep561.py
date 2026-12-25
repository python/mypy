from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Generator
from contextlib import contextmanager

import filelock

import mypy.api
from mypy.dmypy_os import alive
from mypy.test.config import package_path, pip_lock, pip_timeout, test_temp_dir
from mypy.test.data import DataDrivenTestCase, DataSuite
from mypy.test.helpers import Suite, assert_string_arrays_equal, perform_file_operations

# NOTE: options.use_builtins_fixtures should not be set in these
# tests, otherwise mypy will ignore installed third-party packages.


class PEP561Suite(DataSuite):
    files = ["pep561.test"]
    base_path = "."

    def run_case(self, testcase: DataDrivenTestCase) -> None:
        test_pep561(testcase)


@contextmanager
def virtualenv(python_executable: str = sys.executable) -> Generator[tuple[str, str]]:
    """Context manager that creates a virtualenv in a temporary directory

    Returns the path to the created Python executable
    """
    with tempfile.TemporaryDirectory() as venv_dir:
        proc = subprocess.run(
            [python_executable, "-m", "venv", venv_dir], cwd=os.getcwd(), capture_output=True
        )
        if proc.returncode != 0:
            err = proc.stdout.decode("utf-8") + proc.stderr.decode("utf-8")
            raise Exception("Failed to create venv.\n" + err)
        if sys.platform == "win32":
            yield venv_dir, os.path.abspath(os.path.join(venv_dir, "Scripts", "python"))
        else:
            yield venv_dir, os.path.abspath(os.path.join(venv_dir, "bin", "python"))


def install_package(
    pkg: str, python_executable: str = sys.executable, editable: bool = False
) -> None:
    """Install a package from test-data/packages/pkg/"""
    working_dir = os.path.join(package_path, pkg)
    with tempfile.TemporaryDirectory() as dir:
        install_cmd = [python_executable, "-m", "pip", "install"]
        if editable:
            install_cmd.append("-e")
        install_cmd.append(".")

        # Note that newer versions of pip (21.3+) don't
        # follow this env variable, but this is for compatibility
        env = {"PIP_BUILD": dir}
        # Inherit environment for Windows
        env.update(os.environ)
        try:
            with filelock.FileLock(pip_lock, timeout=pip_timeout):
                proc = subprocess.run(install_cmd, cwd=working_dir, capture_output=True, env=env)
        except filelock.Timeout as err:
            raise Exception(f"Failed to acquire {pip_lock}") from err
    if proc.returncode != 0:
        raise Exception(proc.stdout.decode("utf-8") + proc.stderr.decode("utf-8"))


def test_pep561(testcase: DataDrivenTestCase) -> None:
    """Test running mypy on files that depend on PEP 561 packages."""
    assert testcase.old_cwd is not None, "test was not properly set up"
    python = sys.executable

    assert python is not None, "Should be impossible"
    pkgs, pip_args = parse_pkgs(testcase.input[0])
    mypy_args = parse_mypy_args(testcase.input[1])
    editable = False
    for arg in pip_args:
        if arg == "editable":
            editable = True
        else:
            raise ValueError(f"Unknown pip argument: {arg}")
    assert pkgs, "No packages to install for PEP 561 test?"
    with virtualenv(python) as venv:
        venv_dir, python_executable = venv
        for pkg in pkgs:
            install_package(pkg, python_executable, editable)

        cmd_line = list(mypy_args)
        has_program = not ("-p" in cmd_line or "--package" in cmd_line)
        if has_program:
            program = testcase.name + ".py"
            with open(program, "w", encoding="utf-8") as f:
                for s in testcase.input:
                    f.write(f"{s}\n")
            cmd_line.append(program)

        cmd_line.extend(["--no-error-summary", "--hide-error-codes"])
        if python_executable != sys.executable:
            cmd_line.append(f"--python-executable={python_executable}")

        steps = testcase.find_steps()
        if steps != [[]]:
            steps = [[]] + steps

        for i, operations in enumerate(steps):
            perform_file_operations(operations)

            output = []
            # Type check the module
            out, err, returncode = mypy.api.run(cmd_line)

            # split lines, remove newlines, and remove directory of test case
            for line in (out + err).splitlines():
                if line.startswith(test_temp_dir + os.sep):
                    output.append(line[len(test_temp_dir + os.sep) :].rstrip("\r\n"))
                else:
                    # Normalize paths so that the output is the same on Windows and Linux/macOS.
                    # Yes, this is naive: replace all slashes preceding first colon, if any.
                    path, *rest = line.split(":", maxsplit=1)
                    if rest:
                        path = path.replace(os.sep, "/")
                    output.append(":".join([path, *rest]).rstrip("\r\n"))
            iter_count = "" if i == 0 else f" on iteration {i + 1}"
            expected = testcase.output if i == 0 else testcase.output2.get(i + 1, [])

            assert_string_arrays_equal(
                expected,
                output,
                f"Invalid output ({testcase.file}, line {testcase.line}){iter_count}",
            )

        if has_program:
            os.remove(program)


def parse_pkgs(comment: str) -> tuple[list[str], list[str]]:
    if not comment.startswith("# pkgs:"):
        return ([], [])
    else:
        pkgs_str, *args = comment[7:].split(";")
        return ([pkg.strip() for pkg in pkgs_str.split(",")], [arg.strip() for arg in args])


def parse_mypy_args(line: str) -> list[str]:
    m = re.match("# flags: (.*)$", line)
    if not m:
        return []  # No args; mypy will spit out an error.
    return m.group(1).split()


class IncrementalUntypedPackageSuite(Suite):
    def test_installing_untyped_package_invalidates_cache(self) -> None:
        # A missing package that gets installed without type hints should
        # change the cached import-not-found error to import-untyped,
        # instead of replaying the stale error from the cache.
        with virtualenv() as venv, tempfile.TemporaryDirectory() as project_dir:
            _, python_executable = venv
            site_packages = subprocess.check_output(
                [python_executable, "-c", "import site; print(site.getsitepackages()[0])"],
                text=True,
            ).strip()
            main = os.path.join(project_dir, "main.py")
            with open(main, "w", encoding="utf-8") as f:
                f.write("import untyped_pkg_xyz\n")
            args = [
                main,
                f"--python-executable={python_executable}",
                f"--cache-dir={os.path.join(project_dir, '.mypy_cache')}",
                "--no-error-summary",
            ]

            out, _, _ = mypy.api.run(args)
            assert "import-not-found" in out, out

            pkg_dir = os.path.join(site_packages, "untyped_pkg_xyz")
            os.makedirs(pkg_dir)
            with open(os.path.join(pkg_dir, "__init__.py"), "w", encoding="utf-8") as f:
                f.write("x = 1\n")

            out, _, _ = mypy.api.run(args)
            assert "import-untyped" in out, out
            assert "import-not-found" not in out, out

            # The updated result is itself cached correctly.
            out, _, _ = mypy.api.run(args)
            assert "import-untyped" in out, out

    def test_installing_untyped_package_updates_daemon(self) -> None:
        # Same as above, but with a running dmypy daemon: installing the
        # package changes no known file, so the daemon must notice the
        # suppressed import's reason changed on its own.
        with virtualenv() as venv, tempfile.TemporaryDirectory() as project_dir:
            _, python_executable = venv
            site_packages = subprocess.check_output(
                [python_executable, "-c", "import site; print(site.getsitepackages()[0])"],
                text=True,
            ).strip()
            with open(os.path.join(project_dir, "main.py"), "w", encoding="utf-8") as f:
                f.write("import untyped_pkg_xyz\n")
            status_file = os.path.join(project_dir, ".dmypy.json")

            def dmypy(*args: str) -> str:
                env = dict(os.environ)
                assert mypy.__file__ is not None
                package_parent = os.path.dirname(os.path.dirname(os.path.abspath(mypy.__file__)))
                env["PYTHONPATH"] = package_parent + os.pathsep + env.get("PYTHONPATH", "")
                proc = subprocess.run(
                    [sys.executable, "-m", "mypy.dmypy", "--status-file", status_file, *args],
                    cwd=project_dir,
                    capture_output=True,
                    text=True,
                    env=env,
                )
                return proc.stdout + proc.stderr

            run_args = [
                "run",
                "--",
                f"--python-executable={python_executable}",
                f"--cache-dir={os.path.join(project_dir, '.mypy_cache')}",
                "--no-error-summary",
                "main.py",
            ]
            try:
                out = dmypy(*run_args)
                assert "import-not-found" in out, out

                pkg_dir = os.path.join(site_packages, "untyped_pkg_xyz")
                os.makedirs(pkg_dir)
                with open(os.path.join(pkg_dir, "__init__.py"), "w", encoding="utf-8") as f:
                    f.write("x = 1\n")

                out = dmypy(*run_args)
                assert "import-untyped" in out, out
                assert "import-not-found" not in out, out
            finally:
                # dmypy stop returns before the daemon process has exited,
                # and on Windows the still-running daemon keeps the project
                # directory locked, so wait for it to actually go away
                # before the temporary directory is cleaned up.
                try:
                    with open(status_file, encoding="utf-8") as f:
                        daemon_pid = json.load(f)["pid"]
                except (OSError, ValueError, KeyError):
                    daemon_pid = None
                dmypy("stop")
                if daemon_pid is not None:
                    for _ in range(300):
                        if not alive(daemon_pid):
                            break
                        time.sleep(0.1)
