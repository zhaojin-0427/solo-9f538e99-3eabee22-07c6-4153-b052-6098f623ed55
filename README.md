# 戏服裁片补签与送修 API

服装组裁片管理服务，包含两个相互独立、共用同一 SQLite 库的子系统：

1. **补签**：可拆裁片洗掉标签后，按两处缝边长度与纸样片位重新配对并发签（既有功能）。
2. **送修**（本次新增）：待修裁片常与邻片缝在一起，按**实际取下的范围**整组送修。
   按裁片临时号一次登记“固定在衣身上的片”和“已缝好的接缝”，现场登记接缝开合，
   查询仍与目标片缝在一起的整组及回衣身路径，确认时按入账接缝状态核对，
   脱开才开一张整组送修单，凭当前单号整组归还并保留组内接缝，归还后可再送修。

启动后在 **http://localhost:8000/docs**（Swagger UI）办理全部业务，接口均有中文摘要与示例。

---

## 一、送修子系统（本次新增）

### 1. 领域规则与实现对照

| 需求（题面） | 实现 |
| --- | --- |
| 给同批实物加送修 API | 独立 `/repair/*` 路由、`repair_batches` 等 7 张新表，挂在同一 FastAPI 应用与同一个 SQLite 卷上 |
| 按裁片临时号一次登记固定在衣身上的片和已缝好的接缝 | `POST /repair/batches` 单事务原子提交：`pieces[].temp_no` + `fixed_to_body`，`seams[]` 用两端临时号引用；临时号/接缝号批内唯一、端点必须已登记、不能自缝，否则 422 |
| 现场可登记这些接缝的开合 | `POST /repair/seams/{id}/state`（`state=open` 开缝 / `closed` 复缝），另有 `/open`、`/close` 动作别名；每次变更写 `repair_events` 审计流 |
| 查询时列出仍与目标片缝在一起的整组 | `GET /repair/batches/{id}/pieces/{temp_no}/group`：在**仅闭合（closed）接缝**构成的图上 BFS 求连通分量，返回组内全部片与闭合接缝 |
| 组中有固定片就指出从目标连回衣身的路径 | 组内含 `fixed_to_body=true` 的片时，返回最短 BFS 路径 `path_to_body`：`目标片 → 接缝 → … → 固定片 → 衣身`（末步 `kind=body, label=衣身`），并列出 `fixed_pieces` 与 `body_attachment_seams`（触碰固定片的闭合接缝，即应断开的位置） |
| 确认送修以入账时的接缝状态为准 | `POST /repair/batches/{id}/orders` 在锁内**重新读取当前已持久化的接缝状态**并跑同一套图核对（与查询同一读模型），不接受请求里夹带的状态 |
| 还连着衣身就退回 | 闭合分量含固定片 → **HTTP 409 退回**，响应 `detail` 为中文原因，`details` 为完整 `GroupView`（含路径）；**不建单、不改片状态** |
| 已脱开才给整组开一张送修单 | 分量不含固定片且片均空闲 → 创建 1 张 `RX-000001` 形式单号的送修单，覆盖分量内全部片；快照组内接缝到 `repair_order_seams`，片置为送修中 |
| 送修中的片不能开缝、复缝或另开单 | 接缝任一端片 `active_order_id` 非空 → 开合登记 409；对组内任意片再开单 → 409；向送修片新增接缝 → 409；部分唯一索引 `uq_repair_order_active_piece` 兜底 |
| 凭当前单号整组归还，保留组内接缝 | `POST /repair/orders/{order_no}/return`：按单号找到单，整组片一起释放（`active_order_id=NULL`、明细 `released=1`），**不修改任何接缝状态**；无请求体也可调用 |
| 归还后可以再送修 | 归还后片恢复空闲、旧明细标记释放；再次确认生成**新单号**新明细，部分唯一索引允许同一批片进入新一轮 |
| 旧单不能归还新一轮送修的片 | 归还旧单时若其片已挂到更新的 open 单 → 409 并提示当前单号；旧单本身 `returned` 后重复归还同样 409 |
| 核对送修范围时其他批次仍可登记开合 | 每批次一把 `threading.Lock`（只串行批内核对/变更），不同批次不同锁；SQLite 启用 **WAL + busy_timeout=5000 + foreign_keys**；并发测试用 9 线程验证 A 批核对与 B 批开合同时进行 |
| 沿用 SQLite 卷、Docker Compose 启动、/docs 办理 | `docker-compose.yml` 沿用命名卷 `relabel-data:/data` 与 `DATABASE_URL=sqlite:////data/relabel.db`；新表由 `Base.metadata.create_all` 自动创建；`/docs` 新增“送修登记/接缝开合/送修查询/送修单”四个分组 |

### 2. 数据模型（新表）

```
repair_batches            实物批次（batch_no 唯一，可省略自动 RB-<id>）
repair_pieces             裁片：batch_id + temp_no(批内唯一) + fixed_to_body + active_order_id
repair_seams               接缝：batch_id + seam_no(批内唯一,可空) + 两端 piece + state(open/closed)
repair_orders              送修单：order_no(RX-xxxxxx 唯一) + target_piece_id + status(open/returned)
repair_order_items         单内裁片快照(temp_no/fixed) + released（部分唯一索引：每片至多一条未释放）
repair_order_seams         开单时组内闭合接缝快照(state_at_booking) + 当前状态回读
repair_events              审计事件：registered / seam_opened / seam_closed / seam_registered
                           / order_created / order_returned
```

状态机：

```
登记(pieces+seams, 接缝默认 closed)
   │  开合登记（片不在送修中才允许）
   ▼
POST orders(target_temp_no)
   ├─ 闭合分量含固定片(连衣身) ──► 409 退回（附 path_to_body），可继续开缝/复缝后重试
   └─ 已脱开 ──► open 送修单（整组片冻结：不能动接缝/不能另开单）
                    │  POST /orders/{order_no}/return（凭当前单号）
                    ▼
               returned 已归还（接缝与组内状态原样保留）
                    │  可复缝 → 重新核对 → 再开单（新 RX 单号）
                    └─ 旧单号归还新一轮片 ──► 409
```

### 3. 送修接口一览

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| POST | `/repair/demo` | 生成肩袖演示批次（4 片 3 缝，`Y-10` 为衣身固定片） |
| POST | `/repair/batches` | **一次登记**批次：裁片临时号/固定片 + 接缝 |
| GET | `/repair/batches` | 批次列表（片/缝/开合计数/在修单数） |
| GET | `/repair/batches/{batch_id}` | 批次详情（片、接缝、送修单、事件） |
| GET | `/repair/batches/{batch_id}/events` | 批次审计事件流 |
| POST | `/repair/batches/{batch_id}/seams` | 补登记一条接缝（两端须为已登记临时号） |
| POST | `/repair/seams/{seam_id}/state` | 登记开合：`{"state":"open"}` / `{"state":"closed"}` |
| POST | `/repair/seams/{seam_id}/open` | 登记开缝（别名） |
| POST | `/repair/seams/{seam_id}/close` | 登记复缝/合缝（别名） |
| GET | `/repair/batches/{batch_id}/pieces/{temp_no}/group` | 查询仍缝在一起的整组 + 回衣身路径 |
| GET | `/repair/batches/{batch_id}/scope-check?target_temp_no=...` | 只读核对送修范围（同 group 视图） |
| POST | `/repair/batches/{batch_id}/orders` | 确认送修（body `{"target_temp_no":"Y-01","note":"..."}`） |
| GET | `/repair/orders?batch_id=&status=open\|returned` | 送修单列表 |
| GET | `/repair/orders/{order_no}` | 送修单详情（整组片、入账接缝快照与当前状态） |
| POST | `/repair/orders/{order_no}/return` | 凭当前单号整组归还（body 可空或 `{"note":"..."}`） |

### 4. `/docs` 推荐演示顺序（送修与复缝交错、归还后再送修）

先 `POST /repair/demo`，得到批次 `id`（示例为 `1`）与接缝 id（`J-01/J-02/J-03`）。
拓扑：`Y-10(固定片/衣身) —J-01— Y-01(目标待修) —J-02— Y-02 —J-03— Y-03`，初始全合。

1. `GET /repair/batches/1/pieces/Y-01/group`：整组 4 片，`attached_to_body=true`，
   `path_to_body = [Y-01, 接缝 J-01, Y-10(固定), 衣身]`。
2. `POST /repair/batches/1/orders`，body `{"target_temp_no":"Y-01"}`：
   **409 退回**，`details.path_to_body` 即回衣身路径，不产生单据。
3. `POST /repair/seams/{J-01 的 id}/state`，body `{"state":"open"}`（现场开缝，把组从衣身固定片取下）。
4. 再查 `Y-01` 组：只剩 `{Y-01,Y-02,Y-03}`，`attached_to_body=false`，`sendable=true`。
5. 再次 `POST /repair/batches/1/orders`：**201** 得到 `RX-000001`，覆盖 3 片，
   单内接缝快照为 `J-02/J-03`（入账时均 closed）。
6. 交错封锁验证（均应 **409**）：`POST /repair/seams/{J-01}/close`（送修中复缝）、
   `POST /repair/seams/{J-02}/state {"state":"open"}`（开缝）、
   `POST /repair/batches/1/orders {"target_temp_no":"Y-02"}`（另开单）。
7. 另建一个批次 `POST /repair/batches`（如 `B1—BJ—B2`），在 A 批送修期间对 B 批
   做 open/close —— 全部 200，证明其他批次不受影响。
8. `POST /repair/orders/RX-000001/return`，body `{"note":"修复完成"}`：整组归还；
   查批次详情可见 `J-02/J-03` 仍 closed、`J-01` 仍 open（组内接缝保留）。
9. `POST /repair/seams/{J-01}/close`（归还后复缝）→ 再查 `Y-01` 组，重新 `attached_to_body=true`。
10. 再把 `J-01` 置 open，`POST /repair/batches/1/orders`（目标可用邻片 `Y-02`）→
    得到新单号 `RX-000002`。
11. `POST /repair/orders/RX-000001/return`（旧单归还新一轮片）→ **409**，
    提示“已属于新一轮送修单 RX-000002，请凭当前单号归还”。
12. `POST /repair/orders/RX-000002/return` → 200 归还成功；两轮单据均可在
    `GET /repair/orders` 查到，接缝状态始终保留。

---

## 二、补签子系统（既有功能，保持不变）

可拆裁片洗掉标签后，按两处缝边长度与纸样片位重新配对并发签。

### 领域规则

| 规则 | 实现 |
| --- | --- |
| 至多 40 个裁片 + 等量片位 | `BatchCreate` 校验 `1..40` 且数量相等 |
| 两处缝边长度，整毫米 | `length_a` / `length_b`，`strict=True` 拒绝小数 |
| 全批共用容差 | 批次级 `tolerance_mm`，两处差值均 ≤ 容差（含边界）才可配对 |
| 整批一片一位 | 必须存在**完全匹配**；否则停发 |
| 只给“每种配法都同片位”的裁片发签 | 求所有完全匹配中的强制配对（SCC 判定，多项式时间） |
| 复测可更正裁片尺寸 | `PATCH /batches/{id}/pieces/{piece_id}` |
| 复测后无法唯一证实 → 待揭 | 已发签但不再被强制 → `pending` |
| 配不齐时停发，已发签全列待揭 | 无完全匹配 → 全部 `issued` 降为 `pending` |
| 待揭仍占用裁片和片位 | 发签跳过被 `issued/pending` 占用的片位 |
| 确认揭掉才释放 | `POST /tags/{id}/reveal` 必须 `confirm: true` |
| SQLite 存尺寸与签状态 | `batches/pieces/slots/tags` 四表，签状态 `issued/pending/revealed` |

补签接口：

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| POST | `/demo/batches` | 生成 4 裁片/4 片位示例批次（录入即发签） |
| POST | `/batches` | 录入裁片与片位（录入即发签） |
| GET | `/batches` / `/batches/{id}` | 批次列表 / 详情 |
| GET | `/batches/{id}/analysis` | 整批配法分析（强制配对/存疑） |
| POST | `/batches/{id}/issue` | 按入账尺寸发签（可重复调用） |
| PATCH | `/batches/{id}/pieces/{piece_id}` | 复测更正尺寸 |
| POST | `/tags/{tag_id}/reveal` | 确认揭签并释放 |

补签 `/docs` 演示顺序见 git 历史版本或 `tests/test_api.py::test_demo_batch_workflow`。

---

## 三、运行

### Docker Compose（交付方式，沿用 SQLite 卷）

```bash
docker compose up --build
# 打开 http://localhost:8000/docs
```

- 容器内 `DATABASE_URL=sqlite:////data/relabel.db`，命名卷 `relabel-data` 挂载到 `/data`，
  数据在容器重建后保留；启用 WAL 后会有 `relabel.db-wal/-shm`，同在卷内。
- 镜像 `python:3.11-slim`，仅 `COPY app ./app`，新增模块随镜像发布；
  自带 `/health` 健康检查（compose healthcheck）。
- 新增 `.dockerignore` 排除 `.git`、`__pycache__`、`*.db`、`tests/` 等构建上下文杂物。

### 本地不带 Docker

```bash
python3 -m pip install -r requirements-dev.txt
PYTHONPATH=. uvicorn app.main:app --reload --port 8000
# 或直接跑测试（pytest.ini 已设置 pythonpath=.）
python3 -m pytest -q
```

默认数据库为 `sqlite:///./relabel.db`；可用 `DATABASE_URL` 覆盖。

---

## 四、测试与实测结果

### 自动化测试（已在本环境实际执行）

环境：Debian 12 + Python 3.11.2，虚拟环境按 `requirements-dev.txt` 锁定版本安装
（fastapi 0.165.0、uvicorn 0.55.0、SQLAlchemy 2.1.9、pydantic 2.14.4、pytest 9.2.0、httpx 0.29.0）。

```bash
$ python -m pytest -q
......................................                                   [100%]
38 passed, 1 warning in 3.83s
```

- 既有 `tests/test_api.py` **20 个用例全部保持通过**（补签功能无回归）。
- 新增 `tests/test_repair.py` **18 个用例全部通过**，覆盖：
  - 一次登记成功/自动批号/列表详情/审计事件；
  - 校验：未知临时号端点、临时号重复、接缝号重复、自缝、空片表、非法状态、批次号冲突、资源 404；
  - 整组 BFS、回衣身路径的精确节点序列、固定片自身路径、开缝断开、边界接缝；
  - 开缝/复缝别名与幂等；
  - 连衣身确认 409 且带 `details` 路径、不建单；脱开后开唯一整组单、快照与在修标记；
  - 送修中禁止开缝/复缝/另开单/新增接缝；空闲片补接缝；
  - 整组归还保留接缝、重复归还 409、无体归还；
  - **`test_interleaving_dispatch_resew_rerepair_and_old_order_rejected`**：
    完整走完“退回→开缝→开 RX1→送修中封锁→B 批并行登记→归还→复缝→再开缝→开 RX2→
    旧单 RX1 归还被拒并指向 RX2→RX2 归还成功→接缝全程保留”；
  - `/repair/demo` 全流程、OpenAPI/`/docs` 含全部新路径；
  - `test_concurrent_scope_checks_and_cross_batch_toggles`：9 线程并发
    （4 个 A 批核对 + 5 个 B 批开合，Barrier 齐发）无异常、A 批 attached 时 0 单、
    B 批每次开合成功；脱开后 8 线程并发开单**恰好 1 个成功**，其余 409，
    最终仅 1 张 open 单且 3 片全部挂到该单。
- 新增 `tests/conftest.py`：送修测试用 `monkeypatch` 将 `DATABASE_URL` 指向
  每用例独立的临时 SQLite（经应用 lifespan 建引擎，WAL/busy_timeout 生效），互不污染。

### 真实 uvicorn + HTTP 冒烟（已实际执行）

以与 Compose 同形的绝对路径 URL 启动：
`DATABASE_URL=sqlite:////tmp/repair-smoke.db uvicorn app.main:app --host 127.0.0.1 --port 8011`，
再用 httpx 脚本对运行中的服务走题面全流程，结果：

```
LIVE SMOKE ALL CHECKS PASSED   （33 项断言全部 PASS）
```

关键实测输出：

- `GET /docs` → 200；`/openapi.json` 含全部 14 个 `/repair` 路径分组。
- 路径实际渲染：`path: Y-01 -> J-01 -> Y-10 -> 衣身`。
- 连衣身确认：`409 目标片 Y-01 所在整组仍经闭合接缝连回衣身（组内固定片：Y-10）…`。
- 脱开开单：`RX-000001`，组片 `['Y-01', 'Y-02', 'Y-03']`；再送修 `RX-000002`。
- 旧单归还：`409 裁片 Y-01 已属于新一轮送修单 RX-000002；旧单号 RX-000001 不能归还新一轮送修的片…`。
- 服务日志状态码统计：200×18、201×4、409×5（5 条均为预期业务拒绝），**无 5xx、无 traceback**。
- 冒烟库 `PRAGMA journal_mode=wal` 确认生效，两张单最终均为 `returned`。
- `docker-compose.yml` 经 PyYAML 解析通过，服务/端口/环境变量/卷声明与 Dockerfile 一致。

### Docker Compose 实测状态（如实说明）

当前交付沙箱内**没有 Docker CLI 与 daemon**（`docker: command not found`，无
`/var/run/docker.sock`），因此未能在本机执行 `docker compose up --build`。
已完成的等价验证：Compose YAML 语法与配置核对通过；Dockerfile 所用基础镜像
`python:3.11-slim` 同为 Python 3.11，且 `requirements.txt` 中全部锁定版本已在
Python 3.11.2 环境真实安装并跑通 38 个测试与 live 冒烟。请在有 Docker 的环境执行
`docker compose up --build` 做最终验收（预期 `/docs` 出现“送修”四个分组）。

---

## 五、本次交付内容与改动清单

**新增文件**

- `app/repair_schemas.py`：送修域全部请求/响应 Pydantic 模型与校验。
- `app/repair_service.py`：图遍历/BFS 路径、批次锁、登记/开合/开单/归还/事件/演示种子。
- `app/repair_routes.py`：15 条 `/repair` 路由（OpenAPI 中 14 个路径分组）。
- `tests/conftest.py`：隔离临时库 fixture。
- `tests/test_repair.py`：18 个送修用例。
- `.dockerignore`：构建上下文瘦身。

**修改文件**

- `app/models.py`：导入 `Boolean`；追加送修域 7 个模型（`repair_batches/repair_pieces/
  repair_seams/repair_orders/repair_order_items/repair_order_seams/repair_events`）
  与约束、部分唯一索引。
- `app/db.py`：SQLite 连接事件设置 `WAL / busy_timeout=5000 / foreign_keys=ON / synchronous=NORMAL`。
- `app/services.py`：`ServiceError` 增加可选 `details` 结构化载荷（既有调用不受影响）。
- `app/main.py`：标题/版本升为 1.1.0；挂载 `repair_router`；OpenAPI 增加 4 个送修标签与完整规则说明；
  错误处理器在响应中回传 `details`。
- `README.md`：本交付文档。

**未改动**：补签域的 `matching.py`、补签路由与既有 20 个测试逻辑、`docker-compose.yml`
与 `Dockerfile` 的启动方式（仅新增 `.dockerignore`）。

---

## 六、待补项 / 已知边界

1. **Docker 实跑待验收**：本沙箱无 Docker daemon，Compose 构建/启动未在本机实测；
   需在交付环境 `docker compose up --build` 后按第四节脚本验收 `/docs`。
2. **单实例并发假设**：进程内按批次锁 + SQLite WAL 适合 Compose 单 uvicorn worker；
   若未来多 worker/多副本，进程内锁不跨进程（已有 SQLite 唯一索引与 busy_timeout 兜底，
   但建议换 PostgreSQL 或单 worker + 重试）。未做鉴权与多用户/角色权限。
3. **两套子系统尚未打通**：送修拓扑使用独立的 `repair_batches/repair_pieces`（按临时号），
   与补签的 `batches/pieces`（带尺寸/片位）共享数据库与“临时号”概念但无外键关联；
   后续可把补签批次的实物片一键带入送修登记。
4. **拓扑管理接口有限**：目前支持一次登记 + 事后补接缝 + 改状态；未提供裁片/接缝的
   删除、作废、临时号修改、批次归档；错误登记需直接处理数据库或后续补接口。
5. **路径算法**：返回目标到**最近**固定片的一条最短 BFS 路径；存在多条等长路径时
   只展示一条（全部固定片在 `fixed_pieces`，全部待断接缝在 `body_attachment_seams`）。
6. **未做压测与前端**：并发验证为功能级 9/8 线程测试；操作界面即 Swagger `/docs`，
   暂无独立前端。
7. 既有 `tests/test_api.py` 的 `client` fixture 先挂临时引擎、但 TestClient lifespan
   会按 `DATABASE_URL`/默认值重建引擎（仓库原有现象）；本次新增测试已用环境变量隔离，
   全量测试在设置 `DATABASE_URL` 时不会写工作区 `relabel.db`。
