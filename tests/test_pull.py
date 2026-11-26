"""Pure pull-rehearsal rule unit tests.

HTTP-level behavior, SQLite persistence, and concurrency are covered by
``scripts/verify_flow.py``; these tests document the pull decisions directly.
"""

from __future__ import annotations

import unittest

from app.pull import (
    FAIL_DIGEST_NOT_DOWNLOADABLE,
    FAIL_REFERENCE_NOT_FOUND,
    SOURCE_DOWNLOAD,
    SOURCE_NODE_CACHE,
    SOURCE_NODE_DIGEST_CACHE,
    decide_pull,
)

REF = "registry.example/web:1.27.0"
DIGEST_A = "sha256:" + "a" * 64
DIGEST_B = "sha256:" + "b" * 64


def decide(
    policy: str,
    *,
    image: str = REF,
    node_images: dict[str, str] | None = None,
    node_digests: set[str] | None = None,
    registry_images: dict[str, str] | None = None,
    registry_blobs: set[str] | None = None,
):
    return decide_pull(
        "web",
        image,
        policy,
        node_images=node_images or {},
        node_digests=node_digests or set(),
        registry_images=registry_images or {},
        registry_blobs=registry_blobs or set(),
    )


class PullDecisionTest(unittest.TestCase):
    def test_if_not_present_uses_node_cache_without_registry(self) -> None:
        # Tag re-pointed in the registry, but the node still has the old
        # reference cached: the old digest wins and the registry is not
        # consulted at all.
        outcome = decide(
            "IfNotPresent",
            node_images={REF: DIGEST_A},
            node_digests={DIGEST_A},
            registry_images={REF: DIGEST_B},
            registry_blobs={DIGEST_B},
        )
        self.assertTrue(outcome.pulled)
        self.assertEqual(outcome.digest, DIGEST_A)
        self.assertEqual(outcome.source, SOURCE_NODE_CACHE)
        self.assertFalse(outcome.registry_lookup)
        self.assertTrue(outcome.reference_cache_hit)
        self.assertFalse(outcome.downloaded)

    def test_if_not_present_miss_queries_registry_and_downloads(self) -> None:
        outcome = decide(
            "IfNotPresent",
            registry_images={REF: DIGEST_A},
            registry_blobs={DIGEST_A},
        )
        self.assertTrue(outcome.pulled)
        self.assertEqual(outcome.digest, DIGEST_A)
        self.assertEqual(outcome.source, SOURCE_DOWNLOAD)
        self.assertTrue(outcome.registry_lookup)
        self.assertTrue(outcome.downloaded)

    def test_resolved_digest_already_on_node_skips_download(self) -> None:
        outcome = decide(
            "IfNotPresent",
            node_digests={DIGEST_A},
            registry_images={REF: DIGEST_A},
            registry_blobs={DIGEST_A},
        )
        self.assertTrue(outcome.pulled)
        self.assertEqual(outcome.source, SOURCE_NODE_DIGEST_CACHE)
        self.assertTrue(outcome.digest_cache_hit)
        self.assertFalse(outcome.downloaded)

    def test_always_queries_registry_even_with_node_cache(self) -> None:
        outcome = decide(
            "Always",
            node_images={REF: DIGEST_A},
            node_digests={DIGEST_A},
            registry_images={REF: DIGEST_A},
            registry_blobs={DIGEST_A},
        )
        self.assertTrue(outcome.pulled)
        self.assertTrue(outcome.registry_lookup)
        self.assertFalse(outcome.reference_cache_hit)
        self.assertEqual(outcome.source, SOURCE_NODE_DIGEST_CACHE)

    def test_always_picks_up_repointed_tag_and_downloads(self) -> None:
        outcome = decide(
            "Always",
            node_images={REF: DIGEST_A},
            node_digests={DIGEST_A},
            registry_images={REF: DIGEST_B},
            registry_blobs={DIGEST_B},
        )
        self.assertTrue(outcome.pulled)
        self.assertEqual(outcome.digest, DIGEST_B)
        self.assertEqual(outcome.source, SOURCE_DOWNLOAD)
        self.assertTrue(outcome.downloaded)

    def test_missing_reference_fails(self) -> None:
        outcome = decide("Always", registry_images={}, registry_blobs=set())
        self.assertFalse(outcome.pulled)
        self.assertEqual(outcome.failure_code, FAIL_REFERENCE_NOT_FOUND)
        self.assertIsNone(outcome.digest)

    def test_undownloadable_digest_fails_unless_cached(self) -> None:
        outcome = decide(
            "Always",
            registry_images={REF: DIGEST_A},
            registry_blobs=set(),
        )
        self.assertFalse(outcome.pulled)
        self.assertEqual(outcome.failure_code, FAIL_DIGEST_NOT_DOWNLOADABLE)
        self.assertEqual(outcome.digest, DIGEST_A)

        cached = decide(
            "Always",
            node_digests={DIGEST_A},
            registry_images={REF: DIGEST_A},
            registry_blobs=set(),
        )
        self.assertTrue(cached.pulled)
        self.assertEqual(cached.source, SOURCE_NODE_DIGEST_CACHE)


if __name__ == "__main__":
    unittest.main()
