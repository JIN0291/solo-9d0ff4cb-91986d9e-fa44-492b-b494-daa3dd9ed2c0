# Shared Deployment Release Rehearsal

一个用 FastAPI + SQLite 实现的发版前归属演练服务，模拟“应用发布器”和“平台发布器”修改同一个 Kubernetes Deployment 时的字段共管、退出、冲突退回和显式接管。

服务不访问真实 Kubernetes 集群，只保存演练后的合并配置和字段归属；配置范围严格限定为：

- `replicas`：副本数；
- `images.<容器名>`：按容器名区分的镜像。

另提供**本地拉取演练**：镜像标签重新指向新版后，值班员可以选定 Deployment 和节点，用已合并的容器镜像模拟 kubelet 拉取，回答“该节点重建 Pod 时每个容器实际会用哪个摘要”。

## 核心规则

1. **同值共管**：当前字段已有管理方时，如果新管理方提交完全相同的值，则把该管理方加入归属列表。
2. **省略即退出**：每份声明是该管理方“当前仍管理字段”的完整集合。新声明省略（或显式传 `null`）其当前管理的字段时，该管理方退出此字段。
3. **最后一方退出才删除**：共管字段的一方退出后，只要还有其他管理方，合并配置和当前值保留；最后一个管理方退出时，才从合并配置中删除字段。
4. **他方改值整份退回**：如果提交值与最新已生效值不同，且字段还有提交方之外的管理方，则返回 `409 Conflict`。响应列出每个冲突字段、当前值、提交值以及管理方；整份声明不产生任何配置或归属变更。
5. **显式接管**：请求中设置 `"takeover": true` 后，可以修改这些冲突字段；成功后，本次发生冲突并改值的字段只归提交方。同值字段不会被独占，仍保持共管。
6. **并发按最新状态判断**：每个声明在 SQLite 上使用 `BEGIN IMMEDIATE` 先取写锁，再读取最新已提交状态，随后在同一个事务中写入配置、归属和版本号。即使使用多个 Uvicorn 进程，也由 SQLite 写事务串行化。

## Docker Compose 启动

```bash
docker compose up --build
```

打开：

- Swagger UI：<http://localhost:8000/docs>
- ReDoc：<http://localhost:8000/redoc>
- 健康检查：<http://localhost:8000/health>

SQLite 数据库保存在 Compose 命名卷 `rehearsal-sqlite` 中，容器内路径为 `/data/rehearsal.db`。

## 在 `/docs` 中演练共管后退出

进入 `POST /claims` → **Try it out**。可以给每次演练使用不同的 `deployment` 名称以获得干净状态。

### 1. 应用发布器创建字段

```json
{
  "manager": "app-publisher",
  "deployment": "demo",
  "replicas": 3,
  "images": {
    "web": "registry.example/web:1.27.0"
  }
}
```

成功响应中的关键字段：

```json
{
  "version": 1,
  "config": {
    "replicas": 3,
    "images": { "web": "registry.example/web:1.27.0" }
  },
  "ownership": {
    "replicas": ["app-publisher"],
    "images": { "web": ["app-publisher"] }
  }
}
```

### 2. 平台发布器提交同值声明，形成共管

```json
{
  "manager": "platform-publisher",
  "deployment": "demo",
  "replicas": 3,
  "images": {
    "web": "registry.example/web:1.27.0"
  }
}
```

此时 `ownership` 中两个字段都会包含：

```json
["app-publisher", "platform-publisher"]
```

### 3. 平台发布器提交空声明，退出其管理的全部字段

```json
{
  "manager": "platform-publisher",
  "deployment": "demo"
}
```

因为应用发布器仍是最后管理方，所以配置不会被删除；响应中可以看到 `changes.released` 包含 `images.web` 和 `replicas`，归属只剩 `app-publisher`。

随后可在 `GET /state?deployment=demo` 中查看合并配置和归属。

### 4. 冲突和显式接管

应用发布器仍管理 `replicas: 3` 时，其他管理方直接改副本数：

```json
{
  "manager": "infra-publisher",
  "deployment": "demo",
  "replicas": 9
}
```

会得到 `409`，响应体包含：

```json
{
  "code": "ownership_conflict",
  "conflicts": [
    {
      "field": "replicas",
      "submitted": 9,
      "current": 3,
      "managers": ["app-publisher"],
      "other_managers": ["app-publisher"]
    }
  ]
}
```

整份请求不会生效。显式接管：

```json
{
  "manager": "platform-publisher",
  "deployment": "demo",
  "replicas": 5,
  "takeover": true
}
```

成功后 `replicas` 的归属变为 `["platform-publisher"]`。

## 在 `/docs` 中演练本地拉取（改标签场景）

场景：`registry.example/web:1.27.0` 这个标签被重新指向了新版摘要，值班员想知道节点 `node-a` 重建 Pod 时实际会用哪个版本。

### 1. 准备合并配置

`POST /claims`：

```json
{
  "manager": "app-publisher",
  "deployment": "pull-demo",
  "images": {
    "web": "registry.example/web:1.27.0",
    "sidecar": "registry.example/sidecar:2.0"
  }
}
```

### 2. 在模拟仓库登记镜像

`PUT /registry/images`（各执行一次）：

```json
{ "reference": "registry.example/web:1.27.0", "digest": "sha256:aaaa…（64 位十六进制）" }
{ "reference": "registry.example/sidecar:2.0", "digest": "sha256:bbbb…" }
```

`GET /registry` 可随时查看模拟仓库的全部镜像引用、对应摘要和可下载的摘要。

### 3. 第一轮拉取演练

`POST /pull-rehearsals`：

```json
{
  "deployment": "pull-demo",
  "node": "node-a",
  "policies": { "web": "IfNotPresent", "sidecar": "Always" }
}
```

冷节点上两个容器都会 `download`；响应按容器名顺序（`sidecar` 在前）给出每个容器的实际摘要和来源，并附本轮看到的仓库快照和演练后的节点缓存。

### 4. 模拟改标签

`PUT /registry/images` 把同一引用指向新摘要：

```json
{ "reference": "registry.example/web:1.27.0", "digest": "sha256:cccc…" }
```

响应会显示 `repointed: true` 和 `previous_digest`。

### 5. 再演练，对比两种策略

同样的请求再发一次：

- `web`（IfNotPresent）：命中节点上的原引用缓存，**仍用旧摘要**，`source = node-cache`，不查仓库；
- `sidecar`（Always）：查仓库解析，摘要已在节点缓存，`source = node-digest-cache`。

把 `web` 的策略改成 `"Always"` 再演练：仓库解析到新摘要并模拟下载，`source = download`，节点缓存中该引用改指新摘要，旧摘要仍留在缓存里。

### 6. 演练失败与历史

- 用 `DELETE /registry/images/{reference}` 删除引用可演练 `reference_not_found`；
- 用 `PUT /registry/images` 传 `"downloadable": false`（或 `DELETE /registry/blobs/{digest}`）可演练 `digest_not_downloadable`；
- 任一容器失败时响应 `pod_started: false`（Pod 无法启动），但成功项已写入节点缓存，下一轮可直接复用；
- `GET /pull-rehearsals?node=node-a` 按轮次序号（`rehearsal_id`）升序回放每轮结果和缓存变化；同一节点的并发演练在 SQLite 写事务中串行执行，因此每轮结果总能按某个先后顺序解释；
- `GET /nodes/{node}/cache` 查看节点缓存，`DELETE /nodes/{node}/cache` 清空重练；缓存、仓库和演练历史都在 SQLite 中，重启服务后仍可复用。

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/claims` | 提交声明；请求体中用 `deployment` 指定演练对象，默认 `default` |
| `GET` | `/state?deployment=default` | 查看合并配置、归属和版本号 |
| `POST` | `/deployments/{deployment}/claims` | 路径指定 Deployment 的提交入口 |
| `GET` | `/deployments/{deployment}/state` | 路径指定 Deployment 的状态入口 |
| `DELETE` | `/state?deployment=...` | 清空某个演练对象，仅删除本服务的 SQLite 演练状态 |
| `POST` | `/pull-rehearsals` | 本地拉取演练：选 Deployment 和节点，按容器名顺序试拉取 |
| `GET` | `/pull-rehearsals?node=...` | 演练历史，按轮次序号升序回放 |
| `GET` | `/registry` | 模拟仓库：镜像引用、对应摘要和可下载的摘要 |
| `PUT` | `/registry/images` | 登记或重新指向镜像引用（模拟推送/改标签） |
| `DELETE` | `/registry/images/{reference}` | 删除镜像引用 |
| `PUT` | `/registry/blobs` | 把摘要登记为可下载 |
| `DELETE` | `/registry/blobs/{digest}` | 把摘要标记为不可下载 |
| `GET` | `/nodes/{node}/cache` | 查看节点缓存的引用指向和已缓存摘要 |
| `DELETE` | `/nodes/{node}/cache` | 清空节点缓存 |
| `GET` | `/health` | 健康检查 |

为了兼容常见调用方式，也保留了 `/claim`、`/api/claims`、`/api/v1/claims` 等别名。请求还接受：

- `manager` / `owner` / `publisher` / `manager_id` 等管理方字段；
- 嵌套 `declaration`、`claim`、`payload`；
- `container_images` 或 Kubernetes 风格 `containers: [{"name": "...", "image": "..."}]`；
- `spec.replicas` 与 `spec.template.spec.containers` 的简化提取；
- `takeover` / `take_over` / `force` / `override`。

标准响应同时提供 `config` 和同义字段 `merged_config`。

## 本地开发运行

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt

# SQLite 默认写入当前目录 rehearsal.db；可用 DB_PATH 覆盖
DB_PATH=./rehearsal.db uvicorn app.main:app --reload --port 8000
```

## 自动化实测脚本

`scripts/verify_flow.py` 只使用 Python 标准库，可直接对运行中的服务执行：

```bash
python scripts/verify_flow.py http://127.0.0.1:8000
```

脚本使用每次随机的 Deployment 标识，覆盖：

- 创建、同值共管；
- 部分省略退出、一方退出不删除、最后一方退出删除；
- 单字段和多字段冲突、冲突管理方列表、整份不生效；
- 显式接管及接管后的最新归属；
- 8 个管理方并发提交同值声明，确认没有丢失归属；
- 并发执行“显式接管改值”和“非接管改值”，确认恰好一个成功、一个按最新状态返回 `409`，最终值和独占归属正确；
- 拉取演练：容器名顺序、冷节点下载、节点缓存复用、响应内仓库快照；
- 改标签：`IfNotPresent` 继续用节点缓存的旧摘要，`Always` 拉取新摘要，引用改指且双摘要并存；
- 部分失败：`reference_not_found` 与 `digest_not_downloadable`、`pod_started=false`、成功项留在节点缓存、修复后重试只补拉失败项；
- 请求校验：未知 Deployment 404、无镜像 409、缺策略 409 并列出容器、非法策略/摘要 422；
- 6 个并发拉取演练（混合两种策略）：恰好一轮下载、轮次序号唯一、历史可按序号串行回放、最终缓存一致。

最后一次针对交付代码的完整运行结果为 **61 项检查全部通过**；也曾分别在单 Uvicorn 进程和 `uvicorn --workers 2` 下完整复测通过。

## 数据与并发设计

SQLite 中有三张核心表：

- `deployment_state`：每个演练 Deployment 的单调版本号；
- `config_field`：扁平字段键和 JSON 值，例如 `replicas`、`images.web`；
- `field_owner`：字段管理方及共管顺序。

拉取演练另有五张表：

- `registry_image`：模拟仓库中镜像引用当前指向的摘要；
- `registry_blob`：模拟仓库中可下载的摘要；
- `node_image`：节点上引用 → 摘要的指向（引用缓存）；
- `node_blob`：节点已下载缓存的摘要；
- `pull_rehearsal`：每轮演练的请求与完整结果，`id` 即串行轮次序号。

提交事务的关键顺序是：

```sql
BEGIN IMMEDIATE;
-- 读取最新 version/config_field/field_owner
-- 纯函数计算冲突、退出、共管、接管和最终状态
-- 写入新的 deployment_state/config_field/field_owner
COMMIT;
```

`BEGIN IMMEDIATE` 在读取前获取写锁，因此等待中的并发提交会在前一个事务提交后读取最新状态，不会基于旧归属误判。

拉取演练同样整轮包在一个 `BEGIN IMMEDIATE` 事务里：读取合并镜像、模拟仓库和节点缓存 → 按容器名顺序逐个决策（纯函数 `app/pull.py`）→ 成功项写入节点缓存 → 写入演练记录后一起提交。因此同一节点的并发演练总能按 `rehearsal_id` 的先后顺序解释每轮结果和缓存变化；节点缓存、模拟仓库和演练历史都在 SQLite 中，重启服务后仍可复用。

每容器的拉取决策：

1. `IfNotPresent` 且节点缓存已有该引用 → 直接用缓存摘要，不查仓库（改标签后仍用旧摘要）；
2. 否则查模拟仓库解析引用 → 摘要；引用不存在则 `reference_not_found`；
3. 摘要已在节点缓存 → 不下载（`node-digest-cache`）；
4. 摘要缺失且仓库可下载 → 模拟下载并写入缓存（`download`）；不可下载则 `digest_not_downloadable`；
5. 任一容器失败则 `pod_started=false`，已成功项的缓存效果保留。

## 交付核对

已实现：

- FastAPI + Swagger `/docs`；
- 副本数和按容器名镜像的合并配置；
- 同值共管、省略退出、最后一方退出删除；
- 冲突字段、当前值、提交值和管理方列表；
- 整份原子退回；
- 显式接管及冲突字段独占；
- SQLite 配置与归属同事务提交；
- 基于最新已生效状态的并发冲突判断；
- 本地拉取演练：按容器名顺序试拉取，逐容器返回实际摘要、来源或失败原因；
- `IfNotPresent` 命中节点引用缓存即用缓存，`Always` 必查仓库；摘要先查节点缓存，缺失才模拟下载；
- 任一容器失败则 `pod_started=false`，成功项仍写入节点缓存；
- 模拟仓库管理（引用 → 摘要、可下载摘要）与改标签；
- 节点缓存查看/清空，演练历史按轮次序号回放；
- 节点缓存、模拟仓库、演练历史持久化在 SQLite，重启可复用；
- 同节点并发演练由 `BEGIN IMMEDIATE` 串行化，结果可按序号解释；
- Dockerfile、Docker Compose、健康检查和命名卷；
- 端到端验证脚本。

已实测：

- `scripts/verify_flow.py`：61/61 通过；
- 单进程 Uvicorn 通过；
- 双 Uvicorn worker 的跨进程 SQLite 并发复测通过；
- 改标签场景实测：`IfNotPresent` 用旧摘要、`Always` 拉新摘要、引用改指且双摘要并存；
- 部分失败实测：两种失败原因、成功项留缓存、修复后重试只补拉失败项；
- 6 路并发演练实测：恰好一轮下载，历史可按 `rehearsal_id` 串行回放；
- 重启服务后节点缓存、模拟仓库、演练历史均保留（本地 Uvicorn 重启实测）；
- `/docs` 与 `/openapi.json` 均返回 `200`；
- `python -m compileall app scripts` 通过；
- `python -m unittest discover -s tests`：11 项单元测试通过。

当前环境未完成/未执行：

- 此沙箱中没有 Docker daemon，且用户命名空间创建被拒绝（`unshare -Ur` 返回 `Operation not permitted`），因此没有实际执行 `docker compose up --build`；已用等价的本地 Uvicorn（含双 worker）完成运行和并发实测。Compose 配置未改动（新功能复用原有 `DB_PATH` 卷，无需调整）。
- 未实现真实 Kubernetes API apply/回滚和真实 kubelet 拉取；本服务按需求定位为发版前演练和归属状态服务，拉取为纯模拟。
- 镜像引用按完整字符串精确匹配，不做 `nginx` → `docker.io/library/nginx:latest` 之类的归一化；按 digest 引用（`name@sha256:...`）需在模拟仓库中登记同名字符串。
- 未加入鉴权和多用户权限控制；当前面向本地/受信演练环境。
