# 运维手册向量检索服务（FastAPI + NumPy）

一个面向运维手册的向量检索服务，核心目标是支持**在线更换文本编码器**：

- 内置 8 篇中文运维手册样例（磁盘、CPU、K8s Pod、MySQL、VPN、备份、值班升级、TLS 证书）。
- 内置**两套固定权重、输出维度不同**的 NumPy 编码器：`v1`（256 维）与 `v2`（512 维）。
  权重由硬编码种子的确定性矩阵 + 从内置语料确定的 IDF 权重构成，进程重启 / 容器重建后逐字节一致，运行期永不更新。
- 查询使用**预计算的手册向量**做余弦比对，返回命中文档、分数、文档 revision 以及**本次查询实际使用的编码器版本与索引快照 ID**。
- 运维可 `POST /admin/upgrade` 发起升级；后台线程重建期间，改稿（`PUT /api/docs/{id}`）与撤稿（`POST /api/docs/{id}/retract`）照常提交并立即反映到当前在线索引。
- 重建候选必须通过**一致性闸门**：所有在用手册都按最新正文编码、所有撤稿都移出候选后，才原子切换查询指针到新版。
- 一次查询从编码搜索词到比对手册向量，全程持有同一个不可变 `IndexSnapshot`（绑定同一编码器与同一向量矩阵），切换中途不串版本。
- 重建失败则任务标记 `failed`，在线指针从未切换，旧版继续服务；可 `POST /admin/upgrade/retry` 重试。
- **首条命中追踪（watch）**：用搜索词开始追踪并拿到游标；补查带原搜索词与游标，按索引
  实际上线顺序返回首条命中的身份变化（文档编号 / 修订号变化、首条出现或消失）与各自快照
  编号，换走又换回逐条列全；游标落后超过 8 次发布、服务重启 / reset 后报游标过期。
- 提供 Docker Compose、可运行的 Python/curl 示例和完整 pytest 自测（含重建中改稿、撤稿、查询跨切换、失败重试、并发收敛、追踪游标生命周期）。

---

## 1. 快速开始（Docker Compose）

> 本仓库在交付环境中已用原生 uvicorn + pytest 实测；该沙箱没有 Docker 守护进程，
> 因此 Compose 文件通过了 YAML 解析与配置核对，但未在沙箱内实际 `docker compose up`。
> 在装有 Docker / Docker Compose v2 的机器上执行：

```bash
docker compose up --build
# 服务启动后：
curl -s http://127.0.0.1:8080/health
# 交互式 API 文档：http://127.0.0.1:8080/docs
```

Compose 把容器内 8080 映射到宿主机 8080，带 healthcheck；镜像基于 `python:3.11-slim`，
依赖固定版本（见 `requirements.txt`），以非 root 用户运行，且**单 uvicorn worker**
（文档库 / 重建任务 / 在线快照都是进程内状态，多 worker 会破坏切换协议）。

## 2. 本地直接运行（无需 Docker）

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt          # 运行时依赖
# 自测还需要： pip install -r requirements-dev.txt

PYTHONPATH=. uvicorn app.main:app --host 0.0.0.0 --port 8080
```

## 3. 可运行的 API 示例

```bash
# 端到端 Python 示例（仅标准库，自动完成：检索 -> 重建中改稿/撤稿 ->
# 故障注入 -> 失败 -> 重试 -> v2 接管 -> 断言）
python3 examples/api_demo.py
# 或指定地址：
BASE_URL=http://127.0.0.1:8080 python3 examples/api_demo.py

# 首条命中追踪端到端示例（开始追踪 -> 改稿/撤稿/恢复 -> 补查 -> 409/422/410 -> 重新追踪）
python3 examples/tracking_demo.py

# curl 分步 walkthrough（同样覆盖改稿/撤稿/暂停闸门/失败重试）
bash examples/api_demo.sh
# 追踪能力的 curl walkthrough
bash examples/tracking_demo.sh
```

手工 curl 速查：

```bash
# 健康 / 编码器清单（含维度与权重指纹）
curl -s http://127.0.0.1:8080/health
curl -s http://127.0.0.1:8080/api/encoders | python3 -m json.tool

# 检索（GET 或 POST）
curl -s 'http://127.0.0.1:8080/api/search?q=数据库慢查询%20EXPLAIN&top_k=3' | python3 -m json.tool
curl -s -X POST http://127.0.0.1:8080/api/search \
  -H 'Content-Type: application/json' \
  -d '{"query":"磁盘使用率超过90%怎么处理","top_k":3}' | python3 -m json.tool

# 文档管理
curl -s http://127.0.0.1:8080/api/docs?status=all | python3 -m json.tool
curl -s -X PUT http://127.0.0.1:8080/api/docs/runbook-alert-oncall \
  -H 'Content-Type: application/json' \
  -d '{"body":"……最新正文……"}'
curl -s -X POST http://127.0.0.1:8080/api/docs/runbook-cert-expiry/retract

# 发起升级 / 查看状态 / 重试
curl -s -X POST http://127.0.0.1:8080/admin/upgrade \
  -H 'Content-Type: application/json' -d '{"target":"v2","reason":"换编码器"}'
curl -s http://127.0.0.1:8080/admin/upgrade | python3 -m json.tool
curl -s -X POST http://127.0.0.1:8080/admin/upgrade/retry
```

一次检索响应示例（注意 `encoder_version` / `encoder_dim` / `snapshot_id` 同源）：

```json
{
  "query": "数据库慢查询 EXPLAIN 联合索引",
  "top_k": 3,
  "total": 3,
  "results": [
    {"doc_id": "runbook-db-slow", "title": "数据库慢查询优化", "score": 0.512, "revision": 1}
  ],
  "encoder_version": "v1",
  "encoder_dim": 256,
  "snapshot_id": "snap-xxxxxxxxxxxx",
  "took_ms": 1.23
}
```

### 3.1 首条命中追踪（watch）

值班台隔几轮索引更新才刷一次推荐，因此提供“开始追踪 + 带游标补查”：

```bash
# 1) 用搜索词开始追踪：返回受理时刻在线快照上的当前首条命中与不透明游标
curl -s -X POST http://127.0.0.1:8080/api/tracking \
  -H 'Content-Type: application/json' \
  -d '{"query":"数据库慢查询 EXPLAIN 联合索引"}' | python3 -m json.tool

# 2) 期间索引照常上线（改稿 / 撤稿 / 恢复 / 换版都会发布新快照），无需等待任何补查
curl -s -X PUT http://127.0.0.1:8080/api/docs/runbook-db-slow \
  -H 'Content-Type: application/json' -d '{"body":"……最新正文……"}'

# 3) 补查必须带原搜索词与上一次返回的游标：
#    按索引实际上线顺序返回游标之后首条命中的身份变化与各自快照编号，并返回新游标
curl -s -X POST http://127.0.0.1:8080/api/tracking/check \
  -H 'Content-Type: application/json' \
  -d '{"query":"数据库慢查询 EXPLAIN 联合索引","cursor":"trk-00000001-xxxxxxxxxxxxxxxx"}' \
  | python3 -m json.tool
```

补查响应示例（`changes` 严格按 `publication_seq` 升序，每条带该次上线的快照编号）：

```json
{
  "query": "数据库慢查询 EXPLAIN 联合索引",
  "cursor": "trk-00000001-新游标",
  "epoch": 1,
  "checked_through_publication_seq": 3,
  "checked_through_snapshot_id": "snap-769d9282eaf0",
  "change_count": 3,
  "changes": [
    {"type": "revision_changed", "publication_seq": 1, "snapshot_id": "snap-...",
     "encoder_version": "v1", "doc_id": "runbook-db-slow", "revision": 2,
     "previous_doc_id": "runbook-db-slow", "previous_revision": 1, "score": 0.51},
    {"type": "hit_changed", "publication_seq": 2, "snapshot_id": "snap-...",
     "encoder_version": "v1", "doc_id": "runbook-cpu-high", "revision": 1,
     "previous_doc_id": "runbook-db-slow", "previous_revision": 2, "score": 0.09},
    {"type": "hit_changed", "publication_seq": 3, "snapshot_id": "snap-...",
     "encoder_version": "v1", "doc_id": "runbook-db-slow", "revision": 4,
     "previous_doc_id": "runbook-cpu-high", "previous_revision": 1, "score": 0.51}
  ],
  "first_hit": {"doc_id": "runbook-db-slow", "title": "数据库慢查询优化", "revision": 4, "score": 0.51},
  "lag_publications": 0,
  "expires_after_lag": 8
}
```

语义与约定：

- **只记身份变化**：`revision_changed`（同一文档修订号变化）、`hit_changed`（文档编号
  变化，含换走又换回，逐条列全不合并）、`appeared`（空索引后首条出现）、
  `disappeared`（撤空后首条消失）。仅分数变化、文档编号与修订号都不变时**不产生事件**。
- **截至受理时在线快照**：每次补查重放游标之后到受理时刻为止的全部在线快照，
  响应返回轮换后的新游标；旧游标立即作废。
- **游标过期**：游标落后在线发布 **超过 8 次**（落后恰好 8 次仍可补查）、服务进程重启、
  或 `POST /admin/reset` 后，补查返回 `410 cursor_expired`，用同一搜索词重新开始追踪即可。
- **其它错误**：复用已轮换的旧游标 → `409 cursor_superseded`（响应中给出当前有效游标）；
  补查搜索词与开始追踪时不一致 → `422 query_mismatch`。
- **不阻塞写路径**：快照发布时只做一次 O(1) 的引用登记，评分在补查时才对不可变快照
  惰性计算，因此普通检索、改稿、撤稿、换版都不需要等待补查评分。

## 4. 在线换编码器的一致性协议（实现要点）

代码在 `app/`：

| 模块 | 职责 |
| --- | --- |
| `app/encoders.py` | 两套固定权重编码器（特征抽取、稳定哈希桶、冻结 `W` 矩阵、确定性 IDF、注册表） |
| `app/seed.py` | 8 篇内置运维手册样例 |
| `app/store.py` | 线程安全文档库：不可变 `Doc`、单调 `revision`/全局 `seq`、提交事件与监听器 |
| `app/index.py` | 不可变 `IndexSnapshot`（编码器+向量矩阵绑定）、revision 守卫的增量事件、`RebuildCandidate` |
| `app/controls.py` | 自测/演示控制面：故障注入（`fail_next`/`fail_always`）、逐篇延迟、编码点/切换前暂停闸门 |
| `app/jobs.py` | 重建任务状态机与结构化日志 |
| `app/manager.py` | 升级管理器：后台重建、追平循环、一致性闸门、原子切换、失败保留旧版、重试 |
| `app/tracking.py` | 首条命中追踪：在线发布历史、游标生命周期、按上线顺序重放身份变化、过期判定 |
| `app/main.py` | FastAPI 路由与依赖组装（`create_app()` 工厂，测试可隔离实例） |
| `app/schemas.py` | Pydantic 请求/响应模型 |

协议时序：

1. **启动**：用 `v1` 对内置手册预计算向量，发布第一份不可变快照 `serving`。
2. **查询**：`manager.search()` 只读取一次 `serving` 引用并在整个请求中持有；
   用 `snapshot.encoder` 编码查询词、用 `snapshot.vectors` 做矩阵比对。
   即使查询途中发生切换，本次请求仍使用同一版本编码器与同一份索引。
3. **写入**：改稿/撤稿在 `DocumentStore` 锁内原子提交（revision 严格递增），
   锁外发布事件；管理器监听器以 revision 守卫把事件增量应用到**当前** serving 快照，
   生成新快照并原子替换指针。因此重建窗口内的新查询始终反映已提交变动。
4. **后台重建**：目标编码器从发起时刻的 `StoreView` 构建候选；随后进入
   *reconcile 循环*——反复读取最新视图，对 revision/正文指纹变化的文档重新编码，
   移除已撤稿文档。
5. **一致性闸门与切换**：每轮结束在**文档库提交锁**内比对候选清单与最新已提交视图
   （逐篇 `revision` + 正文指纹 + 向量维度）。只有完全一致时，才在索引指针锁内
   把 `serving` 原子替换为候选快照；否则继续追平（带 120s 收敛兜底）。
   锁顺序固定为「提交锁 → 指针锁」，写事件监听器不持有提交锁，无死锁环。
6. **切换竞争的处理**：若某变更已提交、其增量回调尚未执行而切换先发生，
   闸门保证候选已包含该 revision；迟到的回调对新快照做幂等应用时被 revision 守卫跳过；
   若回调先执行，则作用于旧快照，切换后由候选接管——不丢更新、不重复编码副作用。
7. **失败与重试**：编码异常、控制面注入故障、闸门超时等都会把任务置为 `failed`，
   切换只可能发生在闸门通过之后，因此失败时 serving 必定仍是旧版；
   `POST /admin/upgrade`（同目标）或 `POST /admin/upgrade/retry` 可再次发起，
   任务历史保留每次 attempt。

> 设计取舍：重建期的在线旧索引通过**增量维护**保持新鲜（蓝绿式双索引），
> 新编码器候选通过**全量重建 + 追平 + 闸门**保证切换点完全一致；
> 切换是一次指针原子替换，查询天然无锁、无混版。

## 5. 自测 / 故障注入

```bash
bash scripts/run_selftest.sh                 # 用 .venv 或系统 python 跑全部 pytest
# 或：
PYTHONPATH=. .venv/bin/python -m pytest tests -v
```

测试覆盖（`tests/`）：

- `test_encoders.py`：两版本维度不同（256/512）、权重跨实例确定性一致、
  向量归一化、编码不改权重、13 条精选运维查询在**两套编码器**下均把正确手册排第一、
  跨维度向量不可相乘。
- `test_store_and_snapshot.py`：CRUD/revision/seq、撤稿幂等、快照一致性视图、
  事件幂等、6 线程并发提交。
- `test_upgrade_lifecycle.py`（任务要求的四个场景）：  - `test_edit_and_retract_during_rebuild_then_v2_takes_over`：
    用暂停闸门确定性地把重建停在编码阶段 → API 改稿（写入唯一标记
    `OPS-ZL-7788-TEST`）+ 撤稿 `runbook-cert-expiry` → 断言切换前 v1 查询
    已命中新稿（revision=2）且撤稿不在结果中 → 放行 → 任务成功、v2 接管、
    文档数 7 → v2 查询同样命中新稿、撤稿缺席、日志含 reconcile/cutover。
  - `test_concurrent_searches_observed_both_versions_during_switch` 与
    `test_query_pins_snapshot_for_whole_request_across_cutover`：
    8 线程在切换前后持续查询，断言每个结果的版本/维度与所钉快照一致、
    观测到 v1 与 v2 两代快照；并直接验证切换后旧快照仍可完整服务 v1 查询。
  - `test_encode_failure_keeps_v1_and_retry_succeeds`、
    `test_finalize_failure_after_full_build_does_not_partially_switch`、
    `test_fail_always_then_controls_off_allows_recovery`：
    注入一次性/持续性故障，断言任务 failed、在线仍 v1、查询正常；
    解除故障后 retry 成功切到 v2，任务历史保留失败与成功记录。
  - `test_upgrade_converges_under_churn_and_matches_committed_store`：
    4 个写线程持续改稿/反复撤稿恢复 + 查询线程并发，重建后停写再等切换，
    逐篇断言在线快照的文档集合、revision、正文指纹、向量与文档库最新状态
    **完全一致**（`allclose`），并再做一次 v2→v1 反向切换收敛验证。
- `test_delivery_artifacts.py`：Dockerfile / Compose / 示例 / README / 脚本齐全，
  Compose YAML 可解析且包含单 worker 与端口映射。
- `test_tracking.py`（首条命中追踪，16 个用例）：
  - 开始追踪返回当前首条与游标；无变化补查、游标轮换、旧游标复用 409、
    搜索词不一致 422、未知游标 410。
  - 同文档修订号变化（`revision_changed`）、撤稿/恢复驱动的换走又换回
    （两条 `hit_changed` 逐条列全、身份链连贯、快照编号各异）。
  - 非首条手册改稿与仅分数变化不产生事件；撤空索引触发 `disappeared`、
    恢复触发 `appeared`。
  - 编码器换版本身是一次发布、补查截至 v2 快照、换版后的修订在 v2 上被观察到。
  - 落后恰好 8 次发布仍可补查、第 9 次发布后 410；reset 后全部游标作废、序号归零。
  - 3 写线程 + 3 补查线程并发无异常且发布序号单调；同一游标并发补查恰有一个赢家。

### 运行时故障注入控制面（也可手工演练失败重试）

```bash
# 让下一次 v2 重建在编码第一篇时失败一次（fail_next 自动解除）
curl -s -X POST http://127.0.0.1:8080/admin/test/controls \
  -H 'Content-Type: application/json' \
  -d '{"fail_mode":"fail_next","fail_point":"encode"}'
curl -s -X POST http://127.0.0.1:8080/admin/upgrade \
  -H 'Content-Type: application/json' -d '{"target":"v2"}'
curl -s http://127.0.0.1:8080/admin/upgrade | python3 -m json.tool   # latest_job.status=failed, current=v1
curl -s -X POST http://127.0.0.1:8080/admin/upgrade/retry           # 重试 -> succeeded -> v2

# 确定性重建窗口：编码完 2 篇后暂停，等待 POST /admin/test/controls/release
curl -s -X POST http://127.0.0.1:8080/admin/test/controls \
  -H 'Content-Type: application/json' -d '{"pause_at":"encode","pause_after_docs":2}'
# 拉长重建节奏：  {"doc_delay_ms": 50}
# 重置演示状态：  curl -s -X POST http://127.0.0.1:8080/admin/reset
```

## 6. API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康状态 + 当前版本/维度/文档数 |
| GET | `/` | 服务信息与端点索引 |
| GET | `/docs` | FastAPI 自动交互式文档（Swagger） |
| GET | `/api/encoders` | 两套编码器元数据（维度、种子、权重指纹） |
| GET | `/api/docs?status=active\|retracted\|all` | 手册列表 |
| POST | `/api/docs` | 新建手册 `{title, body}` |
| GET | `/api/docs/{id}` | 手册详情 |
| PUT | `/api/docs/{id}` | 改稿 `{title? , body?}`（至少一个），revision+1 |
| POST | `/api/docs/{id}/retract` | 撤稿 |
| POST | `/api/docs/{id}/restore` | 恢复（重新在用） |
| POST | `/api/search` | 检索 `{query, top_k?}` |
| GET | `/api/search?q=...&top_k=...` | 检索（curl 友好） |
| POST | `/api/tracking` | 开始追踪 `{query}` → 201 当前首条命中 + 不透明游标 |
| POST | `/api/tracking/check` | 带原搜索词与游标补查 → 上线顺序的首条变化 + 新游标 |
| POST | `/admin/upgrade` | 发起升级 `{target:"v1"\|"v2", reason?}` → 202 任务 |
| POST | `/admin/upgrade/retry` | 重试最近目标 |
| GET | `/admin/upgrade` | 当前快照 + 最近任务与历史 + 控制面状态 |
| GET | `/admin/jobs/{id}` | 单个任务详情（含结构化日志） |
| POST | `/admin/reset` | 恢复内置样例并把在线版本重置为 v1（无运行任务时） |
| GET/POST | `/admin/test/controls` | 故障注入/暂停/延迟控制面（自测与演示用） |
| POST | `/admin/test/controls/release` | 释放重建暂停闸门 |

错误约定：文档不存在 → 404；枚举非法 → 422；升级进行中再次发起 → 409；
未知编码器（程序化路径）→ 400。追踪接口：游标过期（落后 >8 次发布 / 重启 / reset）→ 410
`cursor_expired`；复用已轮换游标 → 409 `cursor_superseded`；补查搜索词不一致 → 422
`query_mismatch`。

## 7. 已实现 / 实测 / 未完成项

**已实现**

- FastAPI + NumPy 完整服务；8 篇内置中文运维手册；两套确定性固定权重编码器
  （v1=256 维 / v2=512 维，不同特征集/桶数/种子/IDF），权重指纹可核验。
- 预计算手册向量索引；检索返回命中文档、分数、revision 与所用版本/快照 ID。
- 线程安全文档库（改稿/撤稿/恢复/新建，revision 与全局 seq，提交事件）。
- 后台重建 + reconcile 追平 + 提交锁内一致性闸门 + 指针原子切换；
  查询钉住不可变快照，保证单次查询编码器与索引同源。
- 重建期间增量维护当前在线索引，新查询反映已提交变动；切换不丢更新（revision 幂等守卫）。
- 重建失败保留旧版、任务日志与错误原因、可重试；支持故障注入与暂停闸门用于确定性自测。
- 首条命中追踪（`app/tracking.py` + `/api/tracking`、`/api/tracking/check`）：
  在线发布历史（改稿/撤稿/换版均登记）、游标一次性轮换、按上线顺序重放首条身份变化
  （文档编号/修订号变化、出现/消失）、落后 >8 次发布或重启/reset 报 410 过期。
- Dockerfile + docker-compose.yml（健康检查、非 root、单 worker、固定依赖）、
  `examples/api_demo.py`（stdlib 端到端）与 `examples/api_demo.sh`（curl walkthrough）、
  `examples/tracking_demo.py` / `examples/tracking_demo.sh`（追踪能力端到端）、
  `scripts/run_selftest.sh`、完整 pytest。

**已实测（本交付环境，Python 3.11.2 + 独立 venv：numpy 2.4.6 / fastapi 0.165.1 /
uvicorn 0.55.0 / httpx 0.29 / pytest 9）**

- `pytest tests` 全绿：编码器确定性与检索质量、存储/快照语义、
  重建中改稿、重建中撤稿、查询跨切换并发与快照钉住、编码点/闸门点失败后重试、
  持续写入下 v1→v2 与 v2→v1 收敛且快照与文档库逐篇一致、追踪游标全生命周期与并发、
  交付物与 Compose 解析（共 49 个用例）。
- 用真实 uvicorn 启动服务并跑通 `examples/api_demo.py`、`examples/tracking_demo.py`
  与 `examples/tracking_demo.sh` 端到端流程；并手工验证了 v1→v2 换版后追踪补查
  截至 v2 快照、以及进程重启后旧游标返回 410（见交付说明中的运行记录）。
- 13 条精选中文运维查询在两套编码器下 top-1 均为正确手册；重建自测标记短语
  （`OPS-ZL-7788-TEST` / `重建自测标记 专线分机 8899`）在改稿后两版均把目标手册排第一。

**未完成 / 已知限制（如实说明）**

- 交付沙箱内**没有 Docker 守护进程 / docker CLI**，因此未实际执行
  `docker compose up --build`；Compose 与 Dockerfile 仅做了 YAML 解析、
  配置核对与依赖/启动命令核对。在有 Docker 的环境首次构建会从 PyPI 拉取固定版本依赖。
- 编码器是**字符 n-gram 哈希 + 确定性冻结线性矩阵**的轻量实现（无外部模型、
  无分词器、无 GPU），擅长关键词/短语重叠；不是语义向量模型，对同义改写
  （如“磁盘满了” vs “磁盘使用率超过 90%”）的泛化有限。
- 状态全部在进程内存：容器重启后回到内置 8 篇样例（改稿/撤稿不持久化）；
  追踪游标与发布历史也是进程内存态，重启后旧游标统一按 410 过期处理、需重新开始追踪；
  单实例单 worker 是切换协议成立的前提，未做跨进程/多副本索引同步。
- 文档写入没有乐观锁/并发编辑合并（最后提交者胜）；这是演示服务的边界，
  一致性协议保证的是“已提交状态”在切换点被完整编码与查询可见。
- 测试控制面 `/admin/test/controls` 与 `/admin/reset` 无鉴权，仅供本地/演示；
  生产部署应移除或加鉴权，并把状态持久化、加指标/鉴权/多副本等运维能力补齐。
