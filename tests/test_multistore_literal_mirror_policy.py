"""Literal lookup follows the same write-mirror policy as MultiStore.all()."""
import os
import tempfile
import unittest
from unittest.mock import patch

from logica_mind import Memory
from logica_mind.stores import InMemoryStore, MultiStore, ObsidianStore


class CountingStore(InMemoryStore):
    def __init__(self, *, mirror_only=False):
        super().__init__()
        self.mirror_only = mirror_only
        self.all_calls = 0

    def all(self, *args, **kwargs):
        self.all_calls += 1
        return super().all(*args, **kwargs)


class MultiStoreLiteralMirrorPolicyTests(unittest.TestCase):
    def memory(self, identifier, owner="qa"):
        return Memory(id=identifier, namespace="qa", content="mirror lookup marker",
                      metadata={"ownerId": owner})

    def test_secondary_write_only_mirror_is_not_enumerated(self):
        primary, mirror = InMemoryStore(), CountingStore(mirror_only=True)
        good = self.memory("canonical")
        primary.add([good, self.memory("other-owner", "other")])
        mirror.add([good])
        rows = MultiStore([primary, mirror], require_primary=True).literal_matches(
            "qa", "lookup marker", metadata_filter={"ownerId": "qa"})
        self.assertEqual([memory.id for memory in rows], [good.id])
        self.assertEqual(mirror.all_calls, 0, "write-only mirrors must not scan their corpus")

    def test_required_primary_failure_is_not_acknowledged_by_write_mirror(self):
        primary, mirror = InMemoryStore(), CountingStore(mirror_only=True)
        mirror.add([self.memory("mirror-copy")])

        def unavailable(*args, **kwargs):
            raise OSError("synthetic primary unavailable")

        primary.literal_matches = unavailable
        with self.assertRaisesRegex(RuntimeError, "Canonical memory store unavailable"):
            MultiStore([primary, mirror], require_primary=True).literal_matches("qa", "marker")
        self.assertEqual(mirror.all_calls, 0)

    def test_standalone_and_primary_obsidian_still_read(self):
        with tempfile.TemporaryDirectory() as vault, patch.dict(os.environ, {"LM_OBSIDIAN_READ": "0"}):
            obsidian = ObsidianStore(vault=vault)
            note = self.memory("standalone-note")
            obsidian.add([note])
            self.assertTrue(obsidian.mirror_only)
            self.assertEqual([m.id for m in obsidian.literal_matches("qa", "lookup marker")], [note.id])
            self.assertEqual([m.id for m in MultiStore([obsidian], require_primary=True)
                              .literal_matches("qa", "lookup marker")], [note.id])

    def test_readable_secondary_still_merges_deduplicates_and_filters_owner(self):
        primary, secondary = InMemoryStore(), CountingStore(mirror_only=False)
        shared, extra = self.memory("shared"), self.memory("secondary-only")
        primary.add([shared])
        secondary.add([shared, extra, self.memory("private-other-owner", "other")])
        rows = MultiStore([primary, secondary], require_primary=True).literal_matches(
            "qa", "lookup marker", metadata_filter={"ownerId": "qa"})
        self.assertEqual({memory.id for memory in rows}, {shared.id, extra.id})
        self.assertEqual(len(rows), 2)
        self.assertEqual(secondary.all_calls, 1)


if __name__ == "__main__":
    unittest.main()
