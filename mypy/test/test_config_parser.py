from __future__ import annotations

import contextlib
import os
import tempfile
import unittest
from collections.abc import Generator
from pathlib import Path

from mypy.config_parser import _find_config_file
from mypy.defaults import CONFIG_NAMES, SHARED_CONFIG_NAMES
from mypy.options import Options


@contextlib.contextmanager
def chdir(target: Path) -> Generator[None]:
    # Replace with contextlib.chdir in Python 3.11
    dir = os.getcwd()
    os.chdir(target)
    try:
        yield
    finally:
        os.chdir(dir)


def write_config(path: Path, content: str | None = None) -> None:
    if path.suffix == ".toml":
        if content is None:
            content = "[tool.mypy]\nstrict = true"
        path.write_text(content)
    else:
        if content is None:
            content = "[mypy]\nstrict = True"
        path.write_text(content)


class FindConfigFileSuite(unittest.TestCase):

    def test_no_config(self) -> None:
        with tempfile.TemporaryDirectory() as _tmpdir:
            tmpdir = Path(_tmpdir)
            (tmpdir / ".git").touch()
            with chdir(tmpdir):
                result = _find_config_file()
                assert result is None

    def test_parent_config_with_and_without_git(self) -> None:
        for name in CONFIG_NAMES + SHARED_CONFIG_NAMES:
            with tempfile.TemporaryDirectory() as _tmpdir:
                tmpdir = Path(_tmpdir)

                config = tmpdir / name
                write_config(config)

                child = tmpdir / "child"
                child.mkdir()

                with chdir(child):
                    result = _find_config_file()
                    assert result is not None
                    assert Path(result[2]).resolve() == config.resolve()

                    git = child / ".git"
                    git.touch()

                    result = _find_config_file()
                    assert result is None

                    git.unlink()
                    result = _find_config_file()
                    assert result is not None
                    hg = child / ".hg"
                    hg.touch()

                    result = _find_config_file()
                    assert result is None

    def test_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as _tmpdir:
            tmpdir = Path(_tmpdir)

            pyproject = tmpdir / "pyproject.toml"
            setup_cfg = tmpdir / "setup.cfg"
            mypy_ini = tmpdir / "mypy.ini"
            dot_mypy = tmpdir / ".mypy.ini"

            child = tmpdir / "child"
            child.mkdir()

            for cwd in [tmpdir, child]:
                write_config(pyproject)
                write_config(setup_cfg)
                write_config(mypy_ini)
                write_config(dot_mypy)

                with chdir(cwd):
                    result = _find_config_file()
                    assert result is not None
                    assert os.path.basename(result[2]) == "mypy.ini"

                    mypy_ini.unlink()
                    result = _find_config_file()
                    assert result is not None
                    assert os.path.basename(result[2]) == ".mypy.ini"

                    dot_mypy.unlink()
                    result = _find_config_file()
                    assert result is not None
                    assert os.path.basename(result[2]) == "pyproject.toml"

                    pyproject.unlink()
                    result = _find_config_file()
                    assert result is not None
                    assert os.path.basename(result[2]) == "setup.cfg"

    def test_precedence_missing_section(self) -> None:
        with tempfile.TemporaryDirectory() as _tmpdir:
            tmpdir = Path(_tmpdir)

            child = tmpdir / "child"
            child.mkdir()

            parent_mypy = tmpdir / "mypy.ini"
            child_pyproject = child / "pyproject.toml"
            write_config(parent_mypy)
            write_config(child_pyproject, content="")

            with chdir(child):
                result = _find_config_file()
                assert result is not None
                assert Path(result[2]).resolve() == parent_mypy.resolve()


class PerModuleGlobSuite(unittest.TestCase):
    def test_leading_star_matches_zero_or_more_components(self) -> None:
        options = Options()
        pattern = options.compile_glob("*.foo.bar")
        assert pattern.match("foo.bar")
        assert pattern.match("x.foo.bar")
        assert pattern.match("x.y.foo.bar")
        assert not pattern.match("xfoo.bar")
        assert not pattern.match("foo.bar.baz")

    def test_star_only_pattern_applies_to_all_modules(self) -> None:
        options = Options()
        options.per_module_options = {"*": {"ignore_errors": True}}
        assert options.clone_for_module("foo").ignore_errors
        assert options.clone_for_module("foo.bar").ignore_errors
        assert options.get_unused_configs() == set()

    def test_leading_star_per_module_options(self) -> None:
        options = Options()
        options.per_module_options = {"*.foo": {"ignore_errors": True}}
        assert options.clone_for_module("foo").ignore_errors
        assert options.clone_for_module("x.foo").ignore_errors
        assert not options.clone_for_module("bar").ignore_errors

    def test_star_only_pattern_is_least_specific(self) -> None:
        # A bare "*" matches every module, so narrower sections must win
        # over it instead of the other way around.
        options = Options()
        options.per_module_options = {
            "*": {"ignore_errors": True},
            "foo.*": {"ignore_errors": False},
        }
        assert not options.clone_for_module("foo.bar").ignore_errors
        assert options.clone_for_module("other.mod").ignore_errors

        options = Options()
        options.per_module_options = {
            "*": {"ignore_errors": True},
            "foo.bar": {"ignore_errors": False},
        }
        assert not options.clone_for_module("foo.bar").ignore_errors
        assert options.clone_for_module("foo.baz").ignore_errors
