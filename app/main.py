"""FastAPI application for shared Kubernetes Deployment claim rehearsals."""

from __future__ import annotations

import os
import sqlite3
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, Path, Query
from fastapi.responses import JSONResponse, RedirectResponse

from .db import init_db
from .ownership import OwnershipConflictError
from .pull_service import (
    PullRehearsalError,
    add_registry_blob,
    clear_node_cache,
    delete_registry_blob,
    delete_registry_image,
    list_pull_rehearsals,
    node_cache_view,
    registry_view,
    run_pull_rehearsal,
    set_registry_image,
)
from .schemas import (
    ClaimRequest,
    ClaimResponse,
    ConflictResponse,
    NodeCacheClearResponse,
    NodeCacheView,
    PullRehearsalErrorResponse,
    PullRehearsalHistory,
    PullRehearsalRequest,
    PullRehearsalResponse,
    RegistryBlobUpsert,
    RegistryImageMutation,
    RegistryImageUpsert,
    RegistryRemoval,
    RegistryView,
    StateResponse,
)
from .service import (
    conflict_payload,
    get_state,
    reset_state,
    submit_claim,
)

DB_PATH = os.getenv("DB_PATH", "rehearsal.db")


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db(DB_PATH)
    yield


app = FastAPI(
    title="Shared Deployment Release Rehearsal",
    description=(
        "接收管理方声明，只协调 `replicas` 与 `images.<容器名>`。\n\n"
        "- 同值声明自动共管；\n"
        "- 新声明省略本方管理的字段即退出，最后一方退出才删除字段；\n"
        "- 非接管改他方管理的值会返回 409，并列出冲突字段和管理方，整份不生效；\n"
        "- `takeover=true` 显式接管后，冲突字段只归提交方；\n"
        "- SQLite `BEGIN IMMEDIATE` 事务按最新已生效状态判断冲突，并一起提交配置与归属。\n\n"
        "另提供本地拉取演练：选定 Deployment 和节点，用已合并的容器镜像模拟"
        " kubelet 拉取（IfNotPresent / Always），回答“标签重新指向后，该节点"
        "重建 Pod 会用哪个摘要”。模拟仓库、节点缓存和演练记录都持久化在 SQLite。"
    ),
    version="1.1.0",
    lifespan=lifespan,
)


def get_db() -> sqlite3.Connection:
    # The generator dependency is provided explicitly so DB_PATH is read at
    # request time/import time consistently for local and Docker runs.
    from .db import connection_dependency

    yield from connection_dependency(DB_PATH)


Database = Annotated[sqlite3.Connection, Depends(get_db)]
DeploymentPath = Annotated[
    str,
    Path(
        ...,
        min_length=1,
        max_length=64,
        description="演练 Deployment 标识",
    ),
]
DeploymentQuery = Annotated[
    str,
    Query(
        min_length=1,
        max_length=64,
        description="演练 Deployment 标识",
    ),
]


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse(url="/docs")


@app.get("/health", tags=["system"])
def health() -> dict[str, str]:
    return {"status": "ok"}


def _submit(
    conn: sqlite3.Connection,
    deployment: str,
    payload: ClaimRequest,
):
    try:
        return submit_claim(
            conn,
            deployment=deployment,
            manager=payload.manager,
            declared_values=payload.declared_values(),
            takeover=payload.takeover,
        )
    except OwnershipConflictError as error:
        return JSONResponse(
            status_code=409,
            content=conflict_payload(error, deployment),
        )


@app.post(
    "/claims",
    response_model=ClaimResponse,
    responses={409: {"model": ConflictResponse}},
    tags=["claims"],
    summary="提交管理方声明（请求体可指定 deployment）",
)
@app.post(
    "/claim",
    response_model=ClaimResponse,
    responses={409: {"model": ConflictResponse}},
    include_in_schema=False,
)
@app.post(
    "/api/claims",
    response_model=ClaimResponse,
    responses={409: {"model": ConflictResponse}},
    include_in_schema=False,
)
@app.post(
    "/api/v1/claims",
    response_model=ClaimResponse,
    responses={409: {"model": ConflictResponse}},
    include_in_schema=False,
)
def submit_claim_default(payload: ClaimRequest, conn: Database):
    return _submit(conn, payload.deployment, payload)


@app.post(
    "/deployments/{deployment}/claims",
    response_model=ClaimResponse,
    responses={409: {"model": ConflictResponse}},
    tags=["claims"],
    summary="向指定 Deployment 提交声明",
)
@app.post(
    "/api/v1/deployments/{deployment}/claims",
    response_model=ClaimResponse,
    responses={409: {"model": ConflictResponse}},
    include_in_schema=False,
)
def submit_claim_for_deployment(
    deployment: DeploymentPath,
    payload: ClaimRequest,
    conn: Database,
):
    return _submit(conn, deployment, payload)


@app.get(
    "/state",
    response_model=StateResponse,
    tags=["state"],
    summary="查看合并配置和归属",
)
@app.get("/api/state", response_model=StateResponse, include_in_schema=False)
@app.get("/api/v1/state", response_model=StateResponse, include_in_schema=False)
def read_state(conn: Database, deployment: DeploymentQuery = "default"):
    return get_state(conn, deployment)


@app.get(
    "/deployments/{deployment}/state",
    response_model=StateResponse,
    tags=["state"],
    summary="按路径查看合并配置和归属",
)
@app.get(
    "/api/v1/deployments/{deployment}/state",
    response_model=StateResponse,
    include_in_schema=False,
)
def read_deployment_state(deployment: DeploymentPath, conn: Database):
    return get_state(conn, deployment)


@app.delete(
    "/state",
    tags=["state"],
    summary="清空某个演练 Deployment（不接触真实 Kubernetes）",
)
def delete_state(conn: Database, deployment: DeploymentQuery = "default"):
    return reset_state(conn, deployment)


@app.delete(
    "/deployments/{deployment}",
    tags=["state"],
    summary="按路径清空演练 Deployment",
)
def delete_deployment_state(deployment: DeploymentPath, conn: Database):
    return reset_state(conn, deployment)


# ---------------------------------------------------------------------------
# Pull rehearsal: simulated registry, node cache, and per-node pull rounds
# ---------------------------------------------------------------------------

NodePath = Annotated[
    str,
    Path(..., min_length=1, max_length=64, description="演练节点名"),
]

PULL_ERROR_RESPONSES = {
    404: {"model": PullRehearsalErrorResponse},
    409: {"model": PullRehearsalErrorResponse},
}


def _run_rehearsal(
    conn: sqlite3.Connection,
    deployment: str,
    payload: PullRehearsalRequest,
):
    try:
        return run_pull_rehearsal(
            conn,
            deployment=deployment,
            node=payload.node,
            default_policy=payload.default_policy,
            policies=payload.policies,
        )
    except PullRehearsalError as error:
        return JSONResponse(
            status_code=error.status_code,
            content=error.payload(),
        )


@app.post(
    "/pull-rehearsals",
    response_model=PullRehearsalResponse,
    responses=PULL_ERROR_RESPONSES,
    tags=["pull-rehearsal"],
    summary="本地拉取演练：指定 Deployment 和节点，按容器名顺序试拉取",
)
def create_pull_rehearsal(payload: PullRehearsalRequest, conn: Database):
    return _run_rehearsal(conn, payload.deployment, payload)


@app.post(
    "/deployments/{deployment}/pull-rehearsals",
    response_model=PullRehearsalResponse,
    responses=PULL_ERROR_RESPONSES,
    tags=["pull-rehearsal"],
    summary="按路径指定 Deployment 的本地拉取演练",
)
def create_pull_rehearsal_for_deployment(
    deployment: DeploymentPath,
    payload: PullRehearsalRequest,
    conn: Database,
):
    return _run_rehearsal(conn, deployment, payload)


@app.get(
    "/pull-rehearsals",
    response_model=PullRehearsalHistory,
    tags=["pull-rehearsal"],
    summary="查看拉取演练历史（按轮次序号升序，可串行解释缓存变化）",
)
def read_pull_rehearsals(
    conn: Database,
    node: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
    deployment: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
):
    return list_pull_rehearsals(
        conn, node=node, deployment=deployment, limit=limit
    )


@app.get(
    "/registry",
    response_model=RegistryView,
    tags=["registry"],
    summary="查看模拟仓库：镜像引用、对应摘要和可下载的摘要",
)
def read_registry(conn: Database):
    return registry_view(conn)


@app.put(
    "/registry/images",
    response_model=RegistryImageMutation,
    tags=["registry"],
    summary="登记或重新指向镜像引用（模拟推送/改标签）",
)
def put_registry_image(payload: RegistryImageUpsert, conn: Database):
    return set_registry_image(
        conn,
        payload.reference,
        payload.digest,
        downloadable=payload.downloadable,
    )


@app.delete(
    "/registry/images/{reference:path}",
    tags=["registry"],
    summary="从模拟仓库删除镜像引用（演练 reference_not_found）",
)
def remove_registry_image(
    reference: Annotated[str, Path(min_length=1, max_length=512)],
    conn: Database,
):
    return delete_registry_image(conn, reference)


@app.put(
    "/registry/blobs",
    tags=["registry"],
    summary="把摘要登记为可下载",
)
def put_registry_blob(payload: RegistryBlobUpsert, conn: Database):
    return add_registry_blob(conn, payload.digest)


@app.delete(
    "/registry/blobs/{digest}",
    tags=["registry"],
    summary="把摘要标记为不可下载（演练 digest_not_downloadable）",
)
def remove_registry_blob(
    digest: Annotated[str, Path(min_length=1, max_length=256)],
    conn: Database,
):
    return delete_registry_blob(conn, digest)


@app.get(
    "/nodes/{node}/cache",
    response_model=NodeCacheView,
    tags=["nodes"],
    summary="查看节点缓存：引用指向和已缓存摘要",
)
def read_node_cache(node: NodePath, conn: Database):
    return node_cache_view(conn, node)


@app.delete(
    "/nodes/{node}/cache",
    response_model=NodeCacheClearResponse,
    tags=["nodes"],
    summary="清空节点缓存（重新开始演练）",
)
def delete_node_cache(node: NodePath, conn: Database):
    return clear_node_cache(conn, node)
