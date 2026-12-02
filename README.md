# 戏服裁片补签 API

可拆裁片洗掉标签后，按两处缝边长度与纸样片位重新配对并发签。

## 领域规则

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
| Docker Compose 启动 | `Dockerfile` + `docker-compose.yml`，数据卷 `/data` |

## 运行

```bash
docker compose up --build
# 打开 http://localhost:8000/docs
```

本地不带 Docker：

```bash
python3 -m pip install -r requirements-dev.txt
PYTHONPATH=. uvicorn app.main:app --reload
```

## `/docs` 演示顺序

1. `POST /demo/batches` — 生成 4 裁片 / 4 片位的示例批次（容差 1 mm）。
   录入即按入账尺寸发签；示例批次恰好只有一种整批配法，4 片全部发签。
2. `GET /batches/{batch_id}/analysis` — 查看强制配对与存疑裁片。
3. `PATCH /batches/{batch_id}/pieces/{piece_id}`，body `{"length_b": 101}`
   （对 `T-02` 操作）— 复测后 `T-01`/`T-02` 在 `P-A`/`P-B` 间可互换，
   两签变 `pending`，`T-03`/`T-04` 保持 `issued`。
4. 从第 3 步响应里取一个 `newly_pending` 的 `id`，
   `POST /tags/{tag_id}/reveal`，body `{"confirm": true}` — 揭签并释放裁片与片位。
5. 再次 `PATCH` 把 `T-02` 的 `length_b` 改回 `102`，再 `POST /batches/{batch_id}/issue` —
   被释放的裁片重新拿到新签。

接口一览：

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| POST | `/batches` | 录入裁片与片位（录入即发签） |
| GET | `/batches` / `/batches/{id}` | 批次列表 / 详情 |
| GET | `/batches/{id}/analysis` | 整批配法分析 |
| POST | `/batches/{id}/issue` | 按入账尺寸发签（可重复调用） |
| PATCH | `/batches/{id}/pieces/{piece_id}` | 复测更正尺寸 |
| POST | `/tags/{tag_id}/reveal` | 确认揭签并释放 |

## 测试

```bash
python3 -m pytest -q       # pytest.ini 已设置 pythonpath，无需额外环境变量
```

`tests/test_api.py` 覆盖：录入校验（40 上限、数量相等、临时号唯一、拒绝小数）、
强制配对与暴力枚举对拍、停发、复测降级/保持、揭签确认与重复揭签、
揭签释放后补发、待揭签占用不被重复发签、演示批次全流程、OpenAPI `/docs` 可用性。

## 设计要点

- **强制配对判定**：先求一个完全匹配，再在“裁片→片位（非匹配边）/
  片位→裁片（匹配边）”的有向图上求强连通分量；某裁片能换到别的片位当且仅当
  该片位与它在同一 SCC（可构成交替环）。同片位只剩一个可选即强制发签。
  相比枚举全部配法，40 片规模下稳定。
- **复测只更正、不自动改派**：`PATCH` 仅更正入账尺寸并把失去证明的签降为
  `pending`，绝不把签悄悄改指别处；补发由再次调用 `POST .../issue` 完成。
- **待揭签的占用**：`issued`/`pending` 签对应的裁片与片位在发签时都会被跳过；
  `revealed` 才释放。数据库用部分唯一索引保证同一裁片/片位最多一个未揭签。

## 待补项

- 未做鉴权与多用户并发控制（SQLite 单文件，适合单实例演示）。
- `analysis` 返回的是未加响应模型的字典，便于演示；生产可换成 Pydantic 模型。
- 容差与尺寸上限（10,000 mm）为约定值，需按实际戏服规格调整。
- 未提供删除/作废批次接口。
