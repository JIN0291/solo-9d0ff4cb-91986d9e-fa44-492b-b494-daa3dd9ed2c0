"""Pure image-pull rehearsal rules.

The rehearsal answers one question: if a Pod for this merged config were
(re)created on a given node right now, which digest would each container
actually run, and where would it come from?

The decision for one container is a pure function of:

* the requested pull policy (``IfNotPresent`` or ``Always``),
* the node-local cache (reference -> digest pointers and cached digests),
* the simulated registry (reference -> digest and downloadable digests).

The caller (``app.pull_service``) serializes concurrent rehearsals with
``BEGIN IMMEDIATE`` and persists the cache effects of successful pulls.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

PullPolicy = Literal["IfNotPresent", "Always"]
PULL_POLICIES: tuple[str, str] = ("IfNotPresent", "Always")

# Where the runnable digest came from.
SOURCE_NODE_CACHE = "node-cache"  # reference hit in node cache, registry not queried
SOURCE_NODE_DIGEST_CACHE = "node-digest-cache"  # registry resolved, digest cached
SOURCE_DOWNLOAD = "download"  # registry resolved, digest downloaded now

# Failure codes.
FAIL_REFERENCE_NOT_FOUND = "reference_not_found"
FAIL_DIGEST_NOT_DOWNLOADABLE = "digest_not_downloadable"


@dataclass
class ContainerPull:
    """Outcome of one simulated pull; effects are applied by the caller."""

    container: str
    image: str
    policy: str
    pulled: bool
    digest: str | None = None
    source: str | None = None
    registry_lookup: bool = False
    reference_cache_hit: bool = False
    digest_cache_hit: bool = False
    downloaded: bool = False
    failure_code: str | None = None
    detail: str = ""


def decide_pull(
    container: str,
    image: str,
    policy: str,
    *,
    node_images: dict[str, str],
    node_digests: set[str],
    registry_images: dict[str, str],
    registry_blobs: set[str],
) -> ContainerPull:
    """Decide one container pull against the latest committed state.

    ``node_images`` maps image reference -> digest on this node;
    ``node_digests`` is the set of digests already downloaded on this node;
    ``registry_images`` maps reference -> digest in the simulated registry;
    ``registry_blobs`` is the set of digests the registry can serve.
    """
    base = dict(container=container, image=image, policy=policy)

    # IfNotPresent: a reference already present on the node is used as-is;
    # the registry is never consulted, so a re-pointed tag is NOT picked up.
    if policy == "IfNotPresent" and image in node_images:
        digest = node_images[image]
        return ContainerPull(
            **base,
            pulled=True,
            digest=digest,
            source=SOURCE_NODE_CACHE,
            registry_lookup=False,
            reference_cache_hit=True,
            digest_cache_hit=True,
            downloaded=False,
            detail=(
                f"IfNotPresent：节点已缓存引用 {image}（指向 {digest}），"
                "直接使用节点缓存，未查询仓库。"
            ),
        )

    # Otherwise (Always, or IfNotPresent without a node-cache hit) the
    # registry is consulted to resolve the reference to a digest.
    if image not in registry_images:
        return ContainerPull(
            **base,
            pulled=False,
            registry_lookup=True,
            failure_code=FAIL_REFERENCE_NOT_FOUND,
            detail=(
                f"{policy}：模拟仓库中不存在引用 {image}，无法解析摘要。"
            ),
        )

    digest = registry_images[image]

    # The resolved digest may already be on the node (pulled earlier under
    # another reference); then no download is needed.
    if digest in node_digests:
        return ContainerPull(
            **base,
            pulled=True,
            digest=digest,
            source=SOURCE_NODE_DIGEST_CACHE,
            registry_lookup=True,
            reference_cache_hit=False,
            digest_cache_hit=True,
            downloaded=False,
            detail=(
                f"{policy}：仓库解析 {image} -> {digest}，"
                "该摘要已在节点缓存中，无需下载。"
            ),
        )

    # The digest is missing locally: it must be downloadable from the
    # registry for the simulated pull to succeed.
    if digest not in registry_blobs:
        return ContainerPull(
            **base,
            pulled=False,
            digest=digest,
            registry_lookup=True,
            failure_code=FAIL_DIGEST_NOT_DOWNLOADABLE,
            detail=(
                f"{policy}：仓库解析 {image} -> {digest}，"
                "但仓库中该摘要不可下载，节点也未缓存。"
            ),
        )

    return ContainerPull(
        **base,
        pulled=True,
        digest=digest,
        source=SOURCE_DOWNLOAD,
        registry_lookup=True,
        reference_cache_hit=False,
        digest_cache_hit=False,
        downloaded=True,
        detail=(
            f"{policy}：仓库解析 {image} -> {digest}，"
            "节点缺失该摘要，已模拟下载并写入节点缓存。"
        ),
    )
