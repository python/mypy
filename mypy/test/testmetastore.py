"""Tests for the SQLite metadata store, in particular when using multiple shards.

Most other tests use only two shards, since it's faster (see use_few_cache_shards()).
"""

from __future__ import annotations

import os
import tempfile
import unittest

from mypy.defaults import SQLITE_NUM_SHARDS
from mypy.metastore import SqliteMetadataStore


class SqliteMetadataStoreSuite(unittest.TestCase):
    def setUp(self) -> None:
        # Resolve symlinks, since the temporary directory can be one on macOS.
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.dir = os.path.realpath(temp_dir.name)

    def open_store(self, num_shards: int) -> SqliteMetadataStore:
        store = SqliteMetadataStore(os.path.join(self.dir, "cache"), num_shards=num_shards)
        # Connections must be closed before the directory can be removed on Windows.
        self.addCleanup(store.close)
        return store

    def check_store(self, num_shards: int) -> None:
        entries = {
            f"pkg/mod{i}.{kind}.ff": f"{kind} {i}".encode()
            for i in range(50)
            for kind in ("meta", "data")
        }
        store = self.open_store(num_shards)
        for name, data in entries.items():
            assert store.write(name, data, mtime=12.5)
        store.commit()
        store.close()

        # Use new connections to check that everything was committed to disk.
        store = self.open_store(num_shards)
        assert sorted(store.list_all()) == sorted(entries)
        for name, data in entries.items():
            assert store.read(name) == data
            assert store.getmtime(name) == 12.5
        store.remove("pkg/mod7.meta.ff")
        assert store.write("pkg/mod8.meta.ff", b"new")
        store.commit()
        store.close()

        store = self.open_store(num_shards)
        with self.assertRaises(FileNotFoundError):
            store.read("pkg/mod7.meta.ff")
        assert store.read("pkg/mod7.data.ff") == b"data 7"
        assert store.read("pkg/mod8.meta.ff") == b"new"
        assert len(list(store.list_all())) == len(entries) - 1

    def test_single_shard(self) -> None:
        self.check_store(1)
        assert os.listdir(os.path.join(self.dir, "cache")) == ["cache.db"]

    def test_multiple_shards(self) -> None:
        self.check_store(SQLITE_NUM_SHARDS)
        assert sorted(os.listdir(os.path.join(self.dir, "cache"))) == sorted(
            f"cache.{i}.db" for i in range(SQLITE_NUM_SHARDS)
        )

    def test_entries_are_split_between_shards(self) -> None:
        store = self.open_store(SQLITE_NUM_SHARDS)
        for i in range(50):
            store.write(f"mod{i}.meta.ff", b"x")
            store.write(f"mod{i}.data.ff", b"x")
            # Each module must be in a single shard, so that it can be committed separately.
            assert len(store.dirty_shards) == 1
            store.commit_path(f"mod{i}.data.ff")
            assert not store.dirty_shards
        used = [db for db in store.dbs if db.execute("SELECT path FROM files2").fetchone()]
        assert len(used) > 1
