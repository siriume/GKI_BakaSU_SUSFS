"""Checks for the Release-backed ccache snapshot helpers."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import ccache_release


class MemoryStore:
    def __init__(self, assets, metadata):
        self._assets = assets
        self.metadata = metadata
        self.tag = "ccache-android13-5.15"
        self.deleted = []

    def assets(self):
        return list(self._assets)

    def read_metadata(self, name):
        return self.metadata.get(name)

    def delete_asset(self, name):
        self.deleted.append(name)
        self.metadata.pop(name, None)


class CcacheReleaseTests(unittest.TestCase):
    def test_indexes_are_newest_first_and_scoped_to_family(self):
        family = "ccache-ecsv5-5.15-lts-0123456789abcdef"
        newer = f"{family}-200-1.json"
        older = f"{family}-100-1.json"
        assets = [
            {"name": older, "id": 10},
            {"name": newer, "id": 20},
            {"name": f"{family}-100-1.part0000", "id": 30},
            {"name": "ccache-ecsv5-6.6-lts-0123456789abcdef-200-1.json", "id": 40},
        ]
        store = MemoryStore(assets, {})
        self.assertEqual(list(ccache_release.cache_indexes(store, family)), [newer, older])
        self.assertEqual(list(ccache_release.cache_indexes(store, "")), [])

    def test_restore_falls_back_and_replaces_existing_cache_dir(self):
        family = "ccache-ecsv5-5.15-lts-0123456789abcdef"
        bad = f"{family}-300-1.json"
        good = f"{family}-200-1.json"
        metadata = {
            bad: {"schema": 1, "marker": bad, "parts": [{"name": "broken"}]},
            good: {"schema": 1, "marker": good, "parts": [{"name": "good"}]},
        }
        store = MemoryStore([{"name": bad, "id": 2}, {"name": good, "id": 1}], metadata)

        def fake_restore(store, parts, destination, work):
            if parts[0]["name"] == "broken":
                raise RuntimeError("corrupt archive")
            destination.mkdir(parents=True)
            (destination / "object").write_text("fresh")

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / ".ccache"
            root.mkdir()
            (root / "stale").write_text("old")
            with patch.object(ccache_release, "restore_archive", side_effect=fake_restore):
                self.assertTrue(ccache_release.restore_cache(store, root, family))
            self.assertEqual(sorted(p.name for p in root.iterdir()), ["object"])
            self.assertEqual((root / "object").read_text(), "fresh")

    def test_prune_keeps_only_newest_snapshot_in_family(self):
        family = "ccache-ecsv5-5.15-lts-0123456789abcdef"
        keep = f"{family}-300-1.json"
        old = f"{family}-200-1.json"
        metadata = {
            keep: {"schema": 1, "marker": keep, "parts": [{"name": "keep.tar.zst"}]},
            old: {"schema": 1, "marker": old, "parts": [{"name": "old.tar.zst"}]},
        }
        store = MemoryStore(
            [{"name": old, "id": 10}, {"name": keep, "id": 20}], metadata
        )
        ccache_release.prune_cache_family(store, family, keep)
        self.assertEqual(set(store.deleted), {old, "old.tar.zst"})
        self.assertIn(keep, store.metadata)
        self.assertIn("keep.tar.zst", metadata[keep]["parts"][0]["name"])

    def test_restore_failure_keeps_existing_dir(self):
        family = "ccache-ecsv5-5.15-lts-0123456789abcdef"
        bad = f"{family}-300-1.json"
        store = MemoryStore(
            [{"name": bad, "id": 1}],
            {bad: {"schema": 1, "marker": bad, "parts": [{"name": "broken"}]}},
        )
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / ".ccache"
            root.mkdir()
            (root / "keep").write_text("old")
            with patch.object(ccache_release, "restore_archive", side_effect=RuntimeError("bad")):
                self.assertFalse(ccache_release.restore_cache(store, root, family))
            self.assertEqual((root / "keep").read_text(), "old")


if __name__ == "__main__":
    unittest.main()