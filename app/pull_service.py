"""Transactional pull-rehearsal, simulated-registry, and node-cache service.

Every rehearsal runs inside one ``BEGIN IMMEDIATE`` transaction: it reads the
merged container images, the simulated registry, and the node cache, then
writes cache effects and its own audit row before committing. Concurrent
rehearsals on the same node (or any node) therefore serialize, and each
recorded round can be explained by the ascending rehearsal id order.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any

from .ownership import container_name, is_image_field
from .pull import ContainerPull, decide_pull
from .service import load_state


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class PullRehearsalError(Exception):
    """Request cannot be rehearsed against the current committed state."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        **extra: Any,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.extra = extra

    def payload(self) -> dict[str, Any]:
        return {
            "accepted": False,
            "code": self.code,
            "message": self.message,
            "detail": {"code": self.code, "message": self.message, **self.extra},
            **self.extra,
        }


# ---------------------------------------------------------------------------
# Simulated registry
# ---------------------------------------------------------------------------


def registry_view(conn: sqlite3.Connection) -> dict[str, Any]:
    """Return reference -> digest and the downloadable digest set."""
    images = {
        row["reference"]: row["digest"]
        for row in conn.execute(
            "SELECT reference, digest FROM registry_image ORDER BY reference"
        )
    }
    blobs = [
        row["digest"]
        for row in conn.execute("SELECT digest FROM registry_blob ORDER BY digest")
    ]
    return {"images": images, "downloadable_digests": blobs}


def set_registry_image(
    conn: sqlite3.Connection,
    reference: str,
    digest: str,
    *,
    downloadable: bool,
) -> dict[str, Any]:
    """Point a reference at a digest (tag push / re-point) atomically."""
    now = _utc_now()
    conn.execute("BEGIN IMMEDIATE")
    try:
        previous = conn.execute(
            "SELECT digest FROM registry_image WHERE reference = ?",
            (reference,),
        ).fetchone()
        conn.execute(
            """
            INSERT INTO registry_image (reference, digest, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(reference) DO UPDATE SET
                digest = excluded.digest,
                updated_at = excluded.updated_at
            """,
            (reference, digest, now),
        )
        if downloadable:
            conn.execute(
                "INSERT OR IGNORE INTO registry_blob (digest, created_at)"
                " VALUES (?, ?)",
                (digest, now),
            )
        view = registry_view(conn)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    repointed = previous is not None and previous["digest"] != digest
    return {
        "reference": reference,
        "digest": digest,
        "downloadable": downloadable,
        "created": previous is None,
        "repointed": repointed,
        "previous_digest": previous["digest"] if previous else None,
        "message": (
            f"标签已重新指向：{reference} 现在解析为 {digest}。"
            if repointed
            else f"引用已登记：{reference} -> {digest}。"
        ),
        "registry": view,
    }


def delete_registry_image(conn: sqlite3.Connection, reference: str) -> dict[str, Any]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        cursor = conn.execute(
            "DELETE FROM registry_image WHERE reference = ?", (reference,)
        )
        view = registry_view(conn)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return {
        "reference": reference,
        "removed": cursor.rowcount > 0,
        "registry": view,
    }


def add_registry_blob(conn: sqlite3.Connection, digest: str) -> dict[str, Any]:
    now = _utc_now()
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "INSERT OR IGNORE INTO registry_blob (digest, created_at) VALUES (?, ?)",
            (digest, now),
        )
        view = registry_view(conn)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return {"digest": digest, "downloadable": True, "registry": view}


def delete_registry_blob(conn: sqlite3.Connection, digest: str) -> dict[str, Any]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        cursor = conn.execute(
            "DELETE FROM registry_blob WHERE digest = ?", (digest,)
        )
        view = registry_view(conn)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return {
        "digest": digest,
        "removed": cursor.rowcount > 0,
        "downloadable": False,
        "registry": view,
    }


# ---------------------------------------------------------------------------
# Node cache
# ---------------------------------------------------------------------------


def node_cache_view(conn: sqlite3.Connection, node: str) -> dict[str, Any]:
    """Return the node's reference pointers and cached digests."""
    images = {
        row["reference"]: row["digest"]
        for row in conn.execute(
            "SELECT reference, digest FROM node_image WHERE node = ?"
            " ORDER BY reference",
            (node,),
        )
    }
    digests = [
        row["digest"]
        for row in conn.execute(
            "SELECT digest FROM node_blob WHERE node = ? ORDER BY digest",
            (node,),
        )
    ]
    return {"node": node, "images": images, "digests": digests}


def clear_node_cache(conn: sqlite3.Connection, node: str) -> dict[str, Any]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        images = conn.execute(
            "DELETE FROM node_image WHERE node = ?", (node,)
        ).rowcount
        blobs = conn.execute(
            "DELETE FROM node_blob WHERE node = ?", (node,)
        ).rowcount
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return {
        "node": node,
        "cleared": True,
        "removed_references": images,
        "removed_digests": blobs,
        "cache": {"node": node, "images": {}, "digests": []},
    }


# ---------------------------------------------------------------------------
# Pull rehearsal
# ---------------------------------------------------------------------------


def _merged_images(values: dict[str, Any]) -> dict[str, str]:
    """Extract container -> image from the flat merged config, name-sorted."""
    images = {
        container_name(key): value
        for key, value in values.items()
        if is_image_field(key)
    }
    return dict(sorted(images.items()))


def _load_registry(conn: sqlite3.Connection) -> tuple[dict[str, str], set[str]]:
    images = {
        row["reference"]: row["digest"]
        for row in conn.execute("SELECT reference, digest FROM registry_image")
    }
    blobs = {row["digest"] for row in conn.execute("SELECT digest FROM registry_blob")}
    return images, blobs


def _load_node_cache(
    conn: sqlite3.Connection, node: str
) -> tuple[dict[str, str], set[str]]:
    images = {
        row["reference"]: row["digest"]
        for row in conn.execute(
            "SELECT reference, digest FROM node_image WHERE node = ?", (node,)
        )
    }
    digests = {
        row["digest"]
        for row in conn.execute(
            "SELECT digest FROM node_blob WHERE node = ?", (node,)
        )
    }
    return images, digests


def _record_cache_hit(
    conn: sqlite3.Connection,
    node: str,
    reference: str,
    digest: str,
    rehearsal_id: int,
    now: str,
) -> None:
    """Persist the reference pointer and cached digest of a successful pull."""
    conn.execute(
        """
        INSERT INTO node_image (node, reference, digest, pulled_at, rehearsal_id)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(node, reference) DO UPDATE SET
            digest = excluded.digest,
            pulled_at = excluded.pulled_at,
            rehearsal_id = excluded.rehearsal_id
        """,
        (node, reference, digest, now, rehearsal_id),
    )
    conn.execute(
        """
        INSERT INTO node_blob (node, digest, pulled_at, rehearsal_id)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(node, digest) DO UPDATE SET
            pulled_at = excluded.pulled_at,
            rehearsal_id = excluded.rehearsal_id
        """,
        (node, digest, now, rehearsal_id),
    )


def _result_entry(outcome: ContainerPull) -> dict[str, Any]:
    failure = None
    if not outcome.pulled:
        failure = {"code": outcome.failure_code, "message": outcome.detail}
    return {
        "container": outcome.container,
        "image": outcome.image,
        "policy": outcome.policy,
        "status": "pulled" if outcome.pulled else "failed",
        "digest": outcome.digest,
        "source": outcome.source,
        "registry_lookup": outcome.registry_lookup,
        "reference_cache_hit": outcome.reference_cache_hit,
        "digest_cache_hit": outcome.digest_cache_hit,
        "downloaded": outcome.downloaded,
        "failure": failure,
        "detail": outcome.detail,
    }


def run_pull_rehearsal(
    conn: sqlite3.Connection,
    deployment: str,
    node: str,
    default_policy: str | None,
    policies: dict[str, str],
) -> dict[str, Any]:
    """Simulate pulling every merged container image on one node, in order.

    The whole round is one serialized write transaction, so the recorded
    results and cache changes of concurrent rounds on the same node always
    match some sequential execution order (the rehearsal id order).
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        version, values, _owners = load_state(conn, deployment)
        if version == 0:
            raise PullRehearsalError(
                404,
                "deployment_not_found",
                f"演练对象 {deployment!r} 还没有任何已生效声明，请先用 /claims 提交合并配置。",
                deployment=deployment,
            )

        images = _merged_images(values)
        if not images:
            raise PullRehearsalError(
                409,
                "no_merged_images",
                f"演练对象 {deployment!r} 的合并配置中没有容器镜像，无法演练拉取。",
                deployment=deployment,
            )

        missing = [
            container
            for container in images
            if container not in policies and default_policy is None
        ]
        if missing:
            raise PullRehearsalError(
                409,
                "missing_pull_policies",
                "以下容器缺少拉取策略（IfNotPresent 或 Always）："
                + ", ".join(missing)
                + "。请在 policies 中逐个指定，或提供 default_policy。",
                missing_containers=missing,
            )

        effective = {
            container: policies.get(container, default_policy)
            for container in images
        }
        unused = sorted(name for name in policies if name not in images)

        registry_images, registry_blobs = _load_registry(conn)
        node_images, node_digests = _load_node_cache(conn, node)

        now = _utc_now()
        request_record = {
            "deployment": deployment,
            "node": node,
            "default_policy": default_policy,
            "policies": effective,
        }
        cursor = conn.execute(
            """
            INSERT INTO pull_rehearsal
                (deployment, node, pod_started, request_json, result_json,
                 created_at)
            VALUES (?, ?, 0, ?, '{}', ?)
            """,
            (deployment, node, json.dumps(request_record, ensure_ascii=False), now),
        )
        rehearsal_id = int(cursor.lastrowid)

        outcomes: list[ContainerPull] = []
        for container, reference in images.items():
            outcome = decide_pull(
                container,
                reference,
                effective[container],
                node_images=node_images,
                node_digests=node_digests,
                registry_images=registry_images,
                registry_blobs=registry_blobs,
            )
            if outcome.pulled:
                # Successful pulls keep their cache effects even if a later
                # container fails: record the reference pointer and digest.
                assert outcome.digest is not None
                _record_cache_hit(
                    conn, node, reference, outcome.digest, rehearsal_id, now
                )
                node_images[reference] = outcome.digest
                node_digests.add(outcome.digest)
            outcomes.append(outcome)

        pod_started = all(outcome.pulled for outcome in outcomes)
        failed = [outcome.container for outcome in outcomes if not outcome.pulled]
        if pod_started:
            message = "全部容器镜像就绪，Pod 可以在该节点启动。"
        else:
            message = (
                f"容器 {', '.join(failed)} 拉取失败，Pod 无法在该节点启动；"
                "已成功拉取的镜像仍保留在节点缓存中。"
            )

        payload: dict[str, Any] = {
            "rehearsal_id": rehearsal_id,
            "deployment": deployment,
            "node": node,
            "pod_started": pod_started,
            "containers": [_result_entry(outcome) for outcome in outcomes],
            "unused_policies": unused,
            "registry": registry_view(conn),
            "node_cache": node_cache_view(conn, node),
            "created_at": now,
            "message": message,
        }
        conn.execute(
            "UPDATE pull_rehearsal SET pod_started = ?, result_json = ?"
            " WHERE id = ?",
            (
                1 if pod_started else 0,
                json.dumps(payload, ensure_ascii=False),
                rehearsal_id,
            ),
        )
        conn.execute("COMMIT")
    except PullRehearsalError:
        conn.execute("ROLLBACK")
        raise
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return payload


def list_pull_rehearsals(
    conn: sqlite3.Connection,
    *,
    node: str | None,
    deployment: str | None,
    limit: int,
) -> dict[str, Any]:
    """Return recorded rounds, oldest first, so rounds can be replayed in
    the exact serialized order in which they ran."""
    clauses: list[str] = []
    params: list[Any] = []
    if node is not None:
        clauses.append("node = ?")
        params.append(node)
    if deployment is not None:
        clauses.append("deployment = ?")
        params.append(deployment)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""

    rows = conn.execute(
        f"""
        SELECT result_json FROM pull_rehearsal
        {where}
        ORDER BY id DESC
        LIMIT ?
        """,
        (*params, limit),
    ).fetchall()

    rehearsals = [json.loads(row["result_json"]) for row in reversed(rows)]
    return {
        "count": len(rehearsals),
        "node": node,
        "deployment": deployment,
        "rehearsals": rehearsals,
    }
