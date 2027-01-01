"""Tests for incremental cache invalidation."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest

from mypy.cache import CacheMeta, ReadBuffer, WriteBuffer
from mypy.fscache import FileSystemCache
from mypy.fswatcher import FileSystemWatcher
from mypy.test.config import PREFIX
from mypy.util import stat_mtime_ns


class IncrementalCacheTests(unittest.TestCase):
    def run_mypy(self, src_dir: str, cache_dir: str) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        existing = env.get("PYTHONPATH")
        env["PYTHONPATH"] = PREFIX + (os.pathsep + existing if existing else "")
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "mypy",
                "--cache-dir",
                cache_dir,
                "--show-error-codes",
                "app.py",
            ],
            cwd=src_dir,
            capture_output=True,
            text=True,
            env=env,
        )

    def test_equal_size_edit_within_same_second_is_not_cached(self) -> None:
        # Regression test: cache validation used second-granularity
        # mtimes, so an equal-size edit whose mtime stayed within the
        # same second was silently treated as unchanged.
        src_dir = tempfile.mkdtemp()
        cache_dir = os.path.join(src_dir, "cache")
        lib_path = os.path.join(src_dir, "lib.py")
        with open(lib_path, "w") as f:
            f.write("def f(x: int) -> int: return x\n")
        with open(os.path.join(src_dir, "app.py"), "w") as f:
            f.write("from lib import f\ny: int = f(1)\n")

        result = self.run_mypy(src_dir, cache_dir)
        assert result.returncode == 0, result.stdout + result.stderr

        # Rewrite lib.py with different content of the same size, and
        # set its mtime to a different nanosecond timestamp within the
        # same second as before.
        mtime_ns = os.stat(lib_path).st_mtime_ns
        if (mtime_ns + 1_000_000) // 1_000_000_000 == mtime_ns // 1_000_000_000:
            new_mtime_ns = mtime_ns + 1_000_000
        else:
            new_mtime_ns = mtime_ns - 1_000_000
        with open(lib_path, "w") as f:
            f.write("def f(x: str) -> str: return x\n")
        os.utime(lib_path, ns=(new_mtime_ns, new_mtime_ns))

        result = self.run_mypy(src_dir, cache_dir)
        assert result.returncode == 1, result.stdout + result.stderr
        assert "arg-type" in result.stdout


def synthetic_stat(path: str) -> os.stat_result:
    """Return a synthetic stat result with st_mtime_ns set to None.

    This mirrors the stat results built from a plain sequence, as
    --package-root fake __init__.py handling historically did: the
    nanosecond fields are None even though st_mtime is set.
    """
    st = os.stat_result(list(os.stat(path)))
    # Typeshed declares st_mtime_ns as int, but it is None for stat
    # results constructed from a plain sequence.
    mtime_ns: int | None = st.st_mtime_ns
    assert mtime_ns is None
    return st


class SyntheticStatCache(FileSystemCache):
    """FileSystemCache stub returning a synthetic stat result."""

    def __init__(self, st: os.stat_result) -> None:
        super().__init__()
        self._st = st

    def stat_or_none(self, path: str) -> os.stat_result | None:
        return self._st

    def hash_digest(self, path: str) -> str:
        return "0" * 40


class SyntheticStatMtimeTests(unittest.TestCase):
    # Regression tests for the --package-root interaction: synthetic
    # stat results have st_mtime_ns=None, and cache serialization
    # rejects None. Nanosecond mtimes must fall back to second
    # precision instead of crashing.
    def test_stat_mtime_ns_falls_back_for_synthetic_stat(self) -> None:
        with tempfile.NamedTemporaryFile() as f:
            real = os.stat(f.name)
            assert stat_mtime_ns(real) == real.st_mtime_ns
            synthetic = synthetic_stat(f.name)
            assert stat_mtime_ns(synthetic) == int(synthetic.st_mtime) * 1_000_000_000

    def test_cache_meta_roundtrip_with_synthetic_stat(self) -> None:
        with tempfile.NamedTemporaryFile() as f:
            synthetic = synthetic_stat(f.name)
            meta = CacheMeta(
                id="mod",
                path=f.name,
                mtime=stat_mtime_ns(synthetic),
                size=synthetic.st_size,
                hash="0" * 40,
                dependencies=[],
                data_mtime=0,
                data_file="mod.data.json",
                suppressed=[],
                imports_ignored={},
                options={},
                suppressed_deps_opts=b"",
                dep_prios=[],
                dep_lines=[],
                dep_hashes=[],
                interface_hash=b"",
                trans_dep_hash=b"",
                version_id="test",
                ignore_all=False,
                plugin_data=None,
            )
            buf = WriteBuffer()
            meta.write(buf)  # Must not raise on the mtime.
            read_back = CacheMeta.read(ReadBuffer(buf.getvalue()), "mod.data.json")
            assert read_back is not None
            assert read_back.mtime == int(synthetic.st_mtime) * 1_000_000_000
            # The JSON form used by older cache layouts must also work.
            assert json.loads(json.dumps(meta.serialize()))["mtime"] == read_back.mtime

    def test_fswatcher_with_synthetic_stat(self) -> None:
        with tempfile.NamedTemporaryFile() as f:
            synthetic = synthetic_stat(f.name)
            watcher = FileSystemWatcher(SyntheticStatCache(synthetic))
            watcher.add_watched_paths([f.name])
            assert watcher.find_changed() == {f.name}
            # Unchanged on the second look: the fallback mtime is
            # stable and comparable, and the quickstart dump (which
            # is serialized to JSON) contains an int, not None.
            assert watcher.find_changed() == set()
            dumped = json.loads(json.dumps(watcher.dump_file_data()))
            assert dumped[f.name][0] == int(synthetic.st_mtime) * 1_000_000_000

    def test_fake_init_preserves_nanosecond_timestamps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pkg = os.path.join(tmp, "pkg")
            os.mkdir(pkg)
            fscache = FileSystemCache()
            st = fscache._fake_init(os.path.join(pkg, "__init__.py"))
            assert st.st_mtime_ns == os.stat(pkg).st_mtime_ns
            assert stat_mtime_ns(st) == st.st_mtime_ns
