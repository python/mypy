from __future__ import annotations

import os.path
import shutil
import tempfile
from typing import Any

import pytest

from mypyc.test.c_object_cache import C_OBJECT_CACHE_DIR, USE_C_OBJECT_CACHE

pytest_plugins = ["mypy.test.data"]


def pytest_configure(config: pytest.Config) -> None:
    mypy_source_root = os.path.dirname(os.path.abspath(__file__))
    if os.getcwd() != mypy_source_root:
        os.chdir(mypy_source_root)
    if USE_C_OBJECT_CACHE:
        # All test workers share a cache directory created by the main process.
        if hasattr(config, "workerinput"):
            cache_dir = config.workerinput["mypyc_c_object_cache_dir"]
        else:
            cache_dir = tempfile.mkdtemp(prefix="mypyc-c-objects-")
        config.stash[C_OBJECT_CACHE_DIR] = cache_dir


@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node: Any) -> None:
    if C_OBJECT_CACHE_DIR in node.config.stash:
        node.workerinput["mypyc_c_object_cache_dir"] = node.config.stash[C_OBJECT_CACHE_DIR]


def pytest_unconfigure(config: pytest.Config) -> None:
    if not hasattr(config, "workerinput") and C_OBJECT_CACHE_DIR in config.stash:
        shutil.rmtree(config.stash[C_OBJECT_CACHE_DIR], ignore_errors=True)


# This function name is special to pytest.  See
# https://doc.pytest.org/en/latest/how-to/writing_plugins.html#initialization-command-line-and-configuration-hooks
def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--bench", action="store_true", default=False, help="Enable the benchmark test runs"
    )
