# 钢板涂层复检核算 API（FastAPI + SQLite + Docker Compose）

钢板涂层复检后，质检员需要核对还有多少面积要返涂。本服务按板号登记钢板
长宽，接收检验员补录的检验单（板内唯一序号、整数毫米矩形范围、合格/返涂
结论）或撤单；重叠区域一律采用**仍有效且序号最大**的检验单（与补录到达
先后无关，迟到单也按序号排序），并按板号提供已核算的**合格 / 返涂 / 未检**
面积。检验单与面积在同一个 SQLite 事务内生效，核算失败整体回滚、沿用原数据；
同板交错提交由 `BEGIN IMMEDIATE` 串行化，最终面积反映所有已生效变更。

> **交班清点一致性修复（第二轮）**：`GET /plates` 与单板详情中每块板的
> **总单数（含已撤）、有效单数、三类面积现在取自同一个 SQLite 已提交快照**
> （单个读事务 + 汇总表一行），不再“先读面积、再分两条 COUNT 读计数”地
> 跨语句拼接。计数直接存放在 `plate_areas` 汇总列（`total_order_count` /
> `active_order_count` / `counts_ready`），日常查板只 JOIN 汇总表、不遍历
> 历史单据。旧版 SQLite 库首次连接自动幂等补列；`POST /maintenance/backfill`
> 与 `scripts/backfill_counts.py` 逐板补齐计数，单板失败隔离、读路径同快照
> COUNT 兜底（补齐失败也能正确取数），故障排除后可反复重试；Compose 启动
> 前会 best-effort 跑一次补齐。

- 技术栈：FastAPI + Pydantic v2 + SQLite（WAL）+ Uvicorn
- 启动：`docker compose up --build`，文档地址 <http://localhost:8000/docs>
- 试跑：`docker compose run --rm demo` 或 `bash scripts/demo.sh`
- 复核：`python scripts/verify_live.py`（含撤单恢复、交错并发、暴力预言机对拍）

---

## 1. 需求与实现对照

| 需求 | 实现位置 | 说明 |
| --- | --- | --- |
| 按板号登记钢板长宽 | `POST /plates` → `app/service.py:register_plate` | `plate_no` 主键，长宽为正整数毫米；重复板号 409；登记时即建面积行（整板未检） |
| 检验员补录检验单 | `POST /plates/{plate_no}/inspections` | 任意序号补录（不要求按到达顺序）；板内 `UNIQUE(plate_no, seq)`，重复 409 |
| 撤单 | `POST .../inspections/{seq}/cancel` 与 `DELETE .../inspections/{seq}` | 软撤单（`status=cancelled`，留 `cancelled_at`），撤单后立即重算；重复撤单幂等 |
| 板内唯一检验序号 | `docker-compose` 同构的 `app/db.py` schema | 数据库唯一约束兜底，含并发竞态；撤单后序号也不复用 |
| 板内矩形范围、整数毫米坐标 | `app/schemas.py` + `app/accounting.py:validate_rectangle` | `x1<x2, y1<y2`、非负且不超出板界；非法 422 |
| 合格 / 返涂结论 | `verdict: pass | repaint` | 兼容中文 `合格/返涂/结论` 及 `conclusion/result`、嵌套 `rect`、`x/y/width/height` 等别名 |
| 重叠处取仍有效且序号最大的单 | `app/accounting.py:compute_areas` | 坐标压缩成原子格，每格选 `seq` 最大的 active 单；只按序号排序，迟到同规则 |
| 按板号读取已核算面积 | `GET /plates/{plate_no}/areas` | 读 `plate_areas` 已提交结果：`pass_area_mm2 / repaint_area_mm2 / uninspected_area_mm2` |
| 重算一块板时别的板可先报检并查到新面积 | WAL + 每请求短事务 + `POST .../recalculate` | 无应用级全局锁；读面积不阻塞写；跨板并发实测通过 |
| 同板交错提交反映所有已生效变更 | `service._run_write` 用 `BEGIN IMMEDIATE` | 写事务串行化，事务内读全部 active 单重算后一起提交；并发测试 50 项全绿 |
| 检验单和面积一起生效，核算失败沿用原数据 | 单事务 + 异常 rollback | 故障注入测试验证：核算抛错时 500，单据与面积均回滚 |
| Docker Compose 启动 + 可试跑请求 | `Dockerfile`、`docker-compose.yml`、`scripts/` | 含 API 服务、健康检查、可选 `demo` 一次性试跑容器、curl 脚本、Python 演示与实测脚本 |
| 列表/详情各板计数与三类面积取自同一已提交状态 | `service._read_snapshot` / `_build_snapshot` | 公开查询显式 `BEGIN` 单个读事务，先读 `plates` 再读汇总行/兜底计数，全部语句共享一个快照；写路径在 `BEGIN IMMEDIATE` 事务内复用同一组装函数 |
| 日常查板直接取汇总、不遍历历史单据 | `plate_areas.total_order_count/active_order_count` | 计数与面积在同一写事务内由 `_recompute_and_store` 聚合落库并置 `counts_ready=1`；就绪板列表/详情只 JOIN `plate_areas`，不扫 `inspections` |
| 总单数含已撤、重复撤单不多扣有效数 | `service._order_counts` + 软撤单幂等 | 计数一律 `COUNT(*)` 与 `SUM(status='active')` 聚合，不做增量加减；重复撤单 `changed=false` 且不写汇总 |
| 旧 SQLite 库补计数：可查可补撤、失败可取数、可重试 | `app/db.py:migrate_schema`、`service.backfill_counts/backfill_status`、`scripts/backfill_counts.py`、`POST /maintenance/backfill` | 连接即幂等 `ALTER TABLE ADD COLUMN`；逐板独立立即事务补齐，单板失败回滚并隔离；未就绪板读路径同快照 COUNT 兜底；可按板重试 |
| 读写交错下清单读取不阻塞补单/撤单 | WAL + 短读事务 | 读事务只覆盖几条短查询（就绪板无核算），WAL 下不阻塞写；`scripts/verify_consistency.py` 8 读线程 × 327 轮与并发写交错 0 违规 |

所有业务路由同时挂载在根路径和 `/api` 前缀下（`/plates` 与 `/api/plates`
等价），错误响应同时含 FastAPI 惯例的 `detail` 与结构化 `error.code/message`。

## 2. 核算规则（精确语义）

1. 坐标原点取钢板一角，单位整数毫米；矩形为半开区间
   `[x1, x2) × [y1, y2)`（边界线面积为 0，开闭不影响面积）。
2. 收集钢板边界 `0, length`、`0, width` 与所有有效单的矩形边界，做二维坐标
   压缩；每个原子格内部没有任何矩形边界，面积为整数 `dx·dy`。
3. 对每个原子格，在**仍有效（active）**的检验单中找覆盖该格且 `seq` 最大
   的单：其结论决定该格计入 `pass_area_mm2` 还是 `repaint_area_mm2`；
   无单覆盖则计入 `uninspected_area_mm2`。
4. 三个面积之和恒等于 `length_mm × width_mm`，不等则核算失败（宁可报错
   也不写出错误面积）。

因为坐标都是整数，也可以把每个平方毫米格当作独立单元用暴力遍历交叉验证
（`scripts/verify_live.py` 与 `tests/test_accounting.py` 中的 oracle 即
如此实现，与坐标压缩实现相互独立，30 组随机对拍全部一致）。

**撤单恢复示例**（板 1200×600 = 720000 mm²）：

| 操作 | 合格 | 返涂 | 未检 | 说明 |
| --- | --- | --- | --- | --- |
| 登记 | 0 | 0 | 720000 | 整板未检 |
| seq1 `pass` 整板 | 720000 | 0 | 0 | 初检整板合格 |
| seq2 `repaint` [100,100]-[400,300] | 660000 | 60000 | 0 | 300×200 返涂 |
| 迟到补 seq3 `pass` [0,0]-[200,200] | 670000 | 50000 | 0 | 与 seq2 重叠 100×100=10000 改判合格 |
| 撤 seq3 | 660000 | 60000 | 0 | **恢复 seq2 的较早判定** |
| 撤 seq2（DELETE 别名） | 720000 | 0 | 0 | **恢复 seq1 整板合格** |

## 3. 并发与事务设计

- 每个请求/服务调用使用独立 `sqlite3` 连接（FastAPI 同步端点在线程池执行），
  连接打开即建表、设置 `busy_timeout=30000`、`foreign_keys=ON`、
  `journal_mode=WAL`、`synchronous=NORMAL`。
- 写操作统一走 `_run_write`：`BEGIN IMMEDIATE` 立即获取写锁 →
  校验/插入或撤单 → 读取该板全部 active 单 → 纯函数重算 → upsert
  `plate_areas` → `COMMIT`；任何异常 `ROLLBACK`。
- SQLite 写事务全局串行但每次仅毫秒级；WAL 下 `GET areas` 读已提交结果
  不被阻塞。重算 A 板期间 B 板的报检/查询只在写锁上短暂等待。
- 同一板的交错提交：后获得写锁的事务在重算时能读到所有已提交的单据
  （包括其他线程刚提交的），所以最终面积必然反映全部已生效变更；
  `UNIQUE(plate_no, seq)` 同时防止并发插入同序号。
- 面积表 `plate_areas` 是核算结果的唯一读取来源，与检验单在同一事务更新，
  不存在“单已生效、面积还是旧值”的窗口。

## 4. 目录结构

```
/workspace
├── Dockerfile                  # python:3.12-slim + requirements + app + scripts
├── docker-compose.yml          # api 服务（健康检查、命名卷）+ 可选 demo 服务
├── requirements.txt            # fastapi / uvicorn / pydantic
├── pytest.ini
├── app/
│   ├── main.py                 # FastAPI 路由（根路径与 /api 双挂载）、异常处理、维护接口
│   ├── schemas.py              # Pydantic 模型 + 中英文/别名入站归一化
│   ├── service.py              # 事务性业务层（登记/补录/撤单/重算/同快照查询/旧库补齐）
│   ├── accounting.py           # 纯函数面积核算（坐标压缩 + 最大序号优先）
│   ├── db.py                   # SQLite 连接、PRAGMA、schema、旧库幂等补列迁移
│   └── errors.py               # 领域错误 -> HTTP 状态码
├── scripts/
│   ├── demo.sh                 # 可直接试跑的 curl 请求序列（唯一板号，可反复跑）
│   ├── demo_api.py             # 纯标准库端到端演示（带断言，容器 demo 服务用）
│   ├── verify_live.py          # 收尾实测：撤单恢复 + 同板/跨板并发 + 暴力预言机
│   ├── verify_consistency.py   # 读写交错快照一致性压测（混合快照检测器 + 预言机）
│   └── verify_migration.py     # 旧库补列/补齐失败取数/重试的可复现实测（20 项断言）
└── tests/
    ├── conftest.py             # 每测试独立临时 DB + TestClient
    ├── test_accounting.py      # 算法/优先级/迟到/撤单/30 组随机对拍
    ├── test_api.py             # HTTP 全流程、别名、错误码、故障注入回滚
    ├── test_concurrency.py     # 多线程服务层 + 真实 uvicorn 的 HTTP 交错并发
    ├── test_snapshot_consistency.py  # 同快照不变量 + 6 读线程×读写交错压力
    └── test_migration.py       # 旧库补列、兜底取数、故障隔离与重试、维护 HTTP 端点
```

## 5. 快速开始

### 5.1 Docker Compose（任务指定方式）

```bash
# 在 /workspace 下
docker compose up --build -d          # 构建并后台启动 API（首次约 1-3 分钟）
docker compose ps                     # 看到 api healthy
curl -sS http://localhost:8000/health # {"status":"ok",...}
```

试跑 API 请求（三选一）：

```bash
# A. 一键 Python 端到端演示（在 compose 网络内跑一次性容器，自带断言）
docker compose run --rm demo

# B. 宿主机 curl 序列（自动用时间戳生成唯一板号，可反复执行）
bash scripts/demo.sh

# C. 严格实测脚本（撤单恢复 + 24 单同板交错并发 + 跨板并发 + 预言机）
docker compose exec api python scripts/verify_live.py http://127.0.0.1:8000
# 或宿主机直接：python3 scripts/verify_live.py http://localhost:8000
```

交互式文档：<http://localhost:8000/docs>（OpenAPI），
<http://localhost:8000/redoc>。

数据持久化在命名卷 `coating-accounting-data`（容器内 `/data/coating.db`）：

```bash
docker compose logs -f api
docker compose down          # 停止，保留数据
docker compose down -v       # 停止并删除数据卷（清空全部钢板/单据/面积）
```

### 5.2 本地裸跑（无 Docker 时的等价方式）

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
export DB_PATH=./data/coating.db
uvicorn app.main:app --host 0.0.0.0 --port 8000

# 另一个终端
python scripts/demo_api.py
python scripts/verify_live.py
python -m pytest tests/ -q
```

## 6. API 参考（规范字段）

所有响应为 JSON；业务错误返回对应 HTTP 状态码与
`{"detail": "...", "error": {"code": "...", "message": "..."}}`。

| 方法 | 路径 | 说明 | 成功码 |
| --- | --- | --- | --- |
| GET | `/health` | 健康检查（含一次 SQLite `SELECT 1`） | 200 |
| POST | `/plates` | 登记钢板 `{plate_no, length_mm, width_mm}` | 201 |
| GET | `/plates` | 全部钢板（含各自面积与单据计数） | 200 |
| GET | `/plates/{plate_no}` | 钢板详情 + `areas` | 200 |
| GET | `/plates/{plate_no}/areas` | **读取已核算三块面积** | 200 |
| POST | `/plates/{plate_no}/recalculate` | 按当前有效单强制重算（幂等） | 200 |
| POST | `/plates/{plate_no}/inspections` | 补录检验单 | 201 |
| GET | `/plates/{plate_no}/inspections` | 单据列表；`?include_cancelled=true`（默认）、`?status=active|cancelled` | 200 |
| GET | `/plates/{plate_no}/inspections/{seq}` | 单张单据 | 200 |
| POST | `/plates/{plate_no}/inspections/{seq}/cancel` | 撤单（软删 + 重算，幂等） | 200 |
| DELETE | `/plates/{plate_no}/inspections/{seq}` | 撤单的 REST 别名 | 200 |
| GET | `/maintenance/backfill` | 旧库计数补齐进度（`total_plates/ready_plates/pending/pending_plates`） | 200 |
| POST | `/maintenance/backfill[?plate_no=P-001]` | 逐板补齐计数+面积汇总；单板失败隔离，返回逐板报告，可重复调用重试 | 200（报告 `ok=false` 表示有板失败） |

> 维护路由同样挂在 `/api` 前缀下（如 `POST /api/maintenance/backfill`）。
> 命令行等价物：`python scripts/backfill_counts.py [plate_no]`（有板失败时
> 退出码 2，全部就绪退出码 0）；Compose 中可用
> `docker compose run --rm backfill [plate_no]`。

检验单请求体（规范）：

```json
{
  "seq": 2,
  "x1": 100, "y1": 100, "x2": 400, "y2": 300,
  "verdict": "repaint",
  "note": "涂层划伤返涂区（可选）"
}
```

- `seq`：板内唯一正整数；`x1<x2`、`y1<y2`，坐标为整数毫米且
  `0≤x1<x2≤length_mm`、`0≤y1<y2≤width_mm`。
- `verdict`：`pass`（合格）或 `repaint`（返涂）。入站也接受
  `合格/通过/qualified/ok` 与 `返涂/返工/rework/fail` 等写法，以及
  `sequence`、`conclusion/结论`、嵌套 `rect/range/矩形`、
  `x/y/width/height` 等别名。

面积响应字段（平方毫米，整数）：

```json
{
  "plate_no": "P-001",
  "length_mm": 1200,
  "width_mm": 600,
  "total_area_mm2": 720000,
  "pass_area_mm2": 670000,
  "repaint_area_mm2": 50000,
  "uninspected_area_mm2": 0,
  "active_order_count": 3,
  "computed_at": "2026-12-01 17:21:40",
  "qualified_area_mm2": 670000,
  "untested_area_mm2": 0
}
```

变更类响应为 `{"inspection": {...}, "areas": {...}, "changed": true}`，
同时把面积字段平铺到顶层（`r.json()["repaint_area_mm2"]` 可直接取）。

### 可复制的最小 curl 序列

```bash
BASE=http://localhost:8000
P=P-001   # 重复试跑请换号，或 docker compose down -v 清库

curl -sS -X POST $BASE/plates -H 'Content-Type: application/json' \
  -d '{"plate_no":"'$P'","length_mm":1200,"width_mm":600}'

curl -sS -X POST $BASE/plates/$P/inspections -H 'Content-Type: application/json' \
  -d '{"seq":1,"x1":0,"y1":0,"x2":1200,"y2":600,"verdict":"pass"}'

curl -sS -X POST $BASE/plates/$P/inspections -H 'Content-Type: application/json' \
  -d '{"seq":2,"x1":100,"y1":100,"x2":400,"y2":300,"verdict":"repaint"}'

curl -sS -X POST $BASE/plates/$P/inspections -H 'Content-Type: application/json' \
  -d '{"seq":3,"x1":0,"y1":0,"x2":200,"y2":200,"verdict":"pass"}'

curl -sS $BASE/plates/$P/areas          # 期望 pass=670000 repaint=50000 uninspected=0

curl -sS -X POST $BASE/plates/$P/inspections/3/cancel   # 恢复 seq2：pass=660000 repaint=60000
curl -sS -X DELETE $BASE/plates/$P/inspections/2         # 恢复 seq1：pass=720000
curl -sS $BASE/plates/$P/areas
```

状态码约定：`201` 已创建；`404` 板号/序号不存在；`409` 板号重复或板内序号
重复；`422` 坐标/结论/参数校验失败；`500 accounting_failed` 核算失败且
事务已回滚（原数据不变）。

## 7. 实测结果（本次收尾在工作区实际执行）

> 环境：Debian 12 沙箱（无 Docker 守护进程），Python 3.11 独立虚拟环境，
> FastAPI 0.165 / Pydantic 2.14 / Uvicorn / pytest 9。服务以
> `uvicorn app.main:app --host 127.0.0.1 --port 8000` + 临时 SQLite 库
> 实际启动，以下结果均来自真实 HTTP 请求与测试运行。

**自动化测试：`python -m pytest tests/ -q` → `50 passed`。**

- `test_accounting.py` 36 项：空板全未检、整板合格/返涂、最大序号优先且
  与列表顺序无关、迟到低序号不能覆盖高序号、迟到高序号按序号生效、撤 winner
  后恢复较早判定、**30 组随机矩形与逐毫米暴力预言机全部一致**、非法矩形报错。
- `test_api.py` 10 项：健康检查（含 `/api/health`）、登记初始面积、重复板
  409、完整优先级+撤单恢复链路、重复序号 409 且撤单后序号不可复用、三类
  非法请求 422 且面积不变、中文/别名/嵌套矩形解析、响应平铺字段、重算、
  **故障注入下补录与撤单两条路径均 500 且事务回滚（面积/单据沿用原数据）**。
- `test_concurrency.py` 4 项：32 单 32 线程 Barrier 交错提交后面积等于
  预言机；两板并发写互不污染；后台真实 uvicorn + httpx 下 20 单 HTTP 交错
  提交一致；重算 A 板线程持续运行时 B 板逐单提交并逐次校验面积。

**`python scripts/verify_live.py`（对运行中的服务）→ 18 条断言全部通过，
退出码 0：**

- A 撤单恢复链（1000×500 板）：seq1 整板合格 `(500000,0,0)` → seq2 返涂
  60000 `(440000,60000,0)` → 迟到 seq3 改判重叠 `(450000,50000,0)` →
  撤 seq3 回到 `(440000,60000,0)` → 撤 seq2 回到 `(500000,0,0)` →
  撤 seq1 回到未检 `(0,0,500000)`；active 列表为 0、全量列表保留 3 张
   cancelled 记录。
- B 同板交错并发（96×72，24 张随机单、12 线程、提交顺序已洗牌）：
  **24/24 全部 201，耗时 0.21s**；服务端面积
  `(pass=1651, repaint=3276, uninspected=1985)` 与独立暴力预言机逐格结果
  完全相同，合计 6912=96×72；随后显式 recalculate 结果不变。
- C 跨板：A 板预置整板合格单后，重算线程在约数秒内完成 **25 次
  `POST .../recalculate` 全部 200 无错误**；同期 B 板 12 张单逐张提交，
  每次提交后 GET 面积都与“当前已提交集合”的增量预言机一致（12/12）；
  结束后 B 终态正确，A 始终 `(10000,0,0)` 未受影响。

**`python scripts/demo_api.py` → 退出码 0，全部断言通过**（含中文别名
板 `板号/长度/宽度` + `序号/矩形{x,y,width,height}/结论:返涂` 解析为
100 mm² 返涂；重复序号 409；越界 422 后面积不变；未知板 404）。

**`bash scripts/demo.sh` → 退出码 0**，完整 curl 序列落盘核对：面积依次
为 `(0,0,720000) → (720000,0,0) → (660000,60000,0) →
(670000,50000,0) → GET 一致 → 撤 3 回到 (660000,60000) → 撤 2 回到
(720000,0,0)`，末尾两次错误请求分别返回 409 与 422。

服务运行日志中上述请求全部为预期状态码，无 Traceback；`/docs` 与
`/openapi.json` 均 200（OpenAPI 约 17 KB）；`docker-compose.yml` 已用
YAML 解析校验，服务名 `api`/`demo` 与命名卷 `coating-data` 结构正确，
`scripts/demo.sh` 通过 `bash -n` 语法检查。

## 8. 未完成项与限制（如实说明）

1. **Docker Compose 未在本沙箱实际构建/启动**：该环境没有 `docker`/
   `podman`/`nerdctl` 可执行文件、没有 `/var/run/docker.sock`、当前用户
   无 sudo/root，也不具备 rootless Docker 所需的 `newuidmap` 等工具。
   因此 `docker compose up --build` 这一步留给具备 Docker 的运行环境；
   已做的等价验证是：按 `requirements.txt` 全新安装依赖后，用与
   Dockerfile CMD 相同的 `uvicorn app.main:app --host 0.0.0.0 --port 8000`
   启动并跑完所有脚本与测试，Compose YAML 与 Dockerfile 本身经静态核对。
   在有 Docker 的机器上建议首跑：
   `docker compose up --build` → `docker compose run --rm demo` →
   `docker compose exec api python scripts/verify_live.py http://127.0.0.1:8000`。
2. 未实现认证、授权、多租户与分页（任务未要求）；`GET /plates` 会返回
   全部钢板。生产化时可在前置网关加鉴权，并给列表加 `limit/offset`。
3. 撤单刻意采用**软删除且序号永不复用**（`UNIQUE(plate_no, seq)` 含
   cancelled 行），以保证审计轨迹与“序号最大优先”无歧义；若业务要求
   撤单后序号可重新分配，需要调整唯一约束与历史单语义。
4. 核算为坐标压缩 + 逐格扫描，复杂度约 `O((2n+2)^2·n)`（n 为单板块数），
   对单板几十至几百张单完全够用；若单板达到数千张单，建议改为扫描线 +
   区间优先结构或空间索引。入参坐标上限设为 10 000 000 mm。
5. 按惯例未创建 git commit（用户未明确要求提交）；全部交付物目前为工作区
   未跟踪/未提交状态，可用 `git status`/`git diff` 核对后再决定提交。
6. 本次实测产生的临时数据库与日志位于 `/tmp`（`/tmp/coating-final`、
   `/tmp/final-verify.log`、`/tmp/final-demo.log`、`/tmp/demo-sh.log`），
   不在仓库内；仓库内没有残留 `*.db` 文件（`.gitignore` 已覆盖）。

---

## 9. 交班清点一致性修复（第二轮，2026-12-01）

### 9.1 问题复现与根因

交班清点时有人刚补单，`GET /plates` / `GET /plates/{plate_no}` 可能返回
**新的单据计数与旧的返涂面积**。根因在旧 `service._plate_snapshot`：

```python
areas = _areas_dict(_get_area_row(conn, ...), plate_row)   # 语句 1：读 plate_areas
total_count  = conn.execute("SELECT COUNT(*) ...")        # 语句 2：读 inspections
active_count = conn.execute("SELECT COUNT(*) ... active")  # 语句 3：读 inspections
```

连接为 `isolation_level=None`（autocommit），三条 SELECT 各自开启并结束自己
的读快照；写事务恰好在语句 1 与语句 2 之间提交时，响应就把**旧快照的面积/
汇总有效数**与**新快照的计数**拼在一起。列表逐板循环时窗口更多。此外旧
`plate_areas` 只有 `active_order_count`（且详情顶层计数靠实时 COUNT），
没有“总单数”汇总列，也没有旧库升级/补齐与失败重试机制。

用 git HEAD 基线代码复制到 `/tmp/baseline-repro`，并在 `_plate_snapshot`
两条读取之间注入 50ms 调度延迟（仅测试副本，用于确定性拉开窗口），对
`http://127.0.0.1:8002` 跑 `scripts/verify_consistency.py`：**65 条混合快照
违规**（如 `顶层有效单数=10 与汇总 active_order_count=8 不一致`、
`顶层有效单数=29 与汇总 active_order_count=25 不一致`），脚本退出码 1；
静止终态的面积预言机仍正确——证明缺陷正是读侧跨快照拼接，而非写侧核算。

### 9.2 修复内容

1. **同一快照组装**（`app/service.py`）：新增 `_read_snapshot()`，公开的
   `list_plates` / `get_plate` / `get_areas` 用显式 `BEGIN` 把“读 plates →
   读 plate_areas → 必要时同快照 COUNT/现算”包在一个只读事务里，所有语句
   共享第一个读语句建立的快照，读完即 `COMMIT` 关闭；异常 `ROLLBACK`。
   写路径（登记/补单/撤单）本就在 `BEGIN IMMEDIATE` 事务内，改为复用
   `_build_snapshot()`，读到的是本事务已写入的状态。
2. **计数进入汇总表**（`app/db.py` schema）：`plate_areas` 新增
   `total_order_count`（总单数，含 cancelled）、`counts_ready`（汇总计数是否
   已与 inspections 对齐），`active_order_count` 保留。`_recompute_and_store`
   在同一写事务内用 `_order_counts()`（`COUNT(*)` 与
   `SUM(status='active')`）聚合两个计数并随三类面积一起 upsert，成功即置
   `counts_ready=1`。计数由状态聚合而非增量维护：总单数天然含撤单，重复撤单
   走幂等分支 `changed=false`、不写汇总，绝不会多扣有效数。
3. **日常查板直接取汇总**：`counts_ready=1` 的板，列表/详情/areas 只读取
   `plate_areas` 一行（配合 `plates` 维度字段），不再对 `inspections` 做
   COUNT/遍历；新增 `idx_plate_areas_ready` 辅助待补齐筛选。
4. **旧库幂等迁移**（`db.migrate_schema`）：每次连接 `init_schema` 先
   `CREATE TABLE IF NOT EXISTS`，再用 `PRAGMA table_info` 检查并
   `ALTER TABLE plate_areas ADD COLUMN` 补齐缺失列（并发迁移遇
   duplicate column 按已迁移处理）；新索引在补列之后创建。不删不改历史数据。
5. **补齐/失败/重试**：
   - `service.backfill_counts(plate_no=None)`：逐板在独立
     `BEGIN IMMEDIATE` 事务内复用 `_recompute_and_store` 对齐面积与计数并置
     ready；只处理待补齐板（无汇总行或 `counts_ready=0`），显式板号强制
     重对齐；单板异常回滚并记入报告，**不影响其他板、不影响在线服务**。
   - 读路径三级兜底：ready=1 用汇总列；ready=0 用汇总面积 + **同一快照**
     COUNT 计数；连汇总行都没有的极旧库则同快照现算面积。因此补齐未跑或
     失败时 `GET /plates`、详情、`/areas` 仍返回正确数据。
   - `service.backfill_status()` + `GET /maintenance/backfill`、
     `POST /maintenance/backfill[?plate_no=]`（根路径与 `/api` 双挂载）；
     命令行 `scripts/backfill_counts.py [plate_no]`（有板失败退出码 2）。
   - `docker-compose.yml` 的 `api` 启动命令改为先
     `python scripts/backfill_counts.py || true` 再起 uvicorn（补齐失败不
     阻塞启动）；新增 `maintenance` profile 的一次性 `backfill` 服务用于重试。
6. **响应字段**：`PlateOut`/`AreasOut` 声明 `total_order_count`；板快照
   顶层同时提供 `inspection_count`（总）/`active_inspection_count`（有效）
   与语义别名 `total_order_count`/`active_order_count`，嵌套 `areas` 内同名字段
   与平铺字段全部同源；既有字段与别名保持不变，旧 50 项测试无需改动即全绿。
7. **写入失败沿用已提交数据**的既有保证不变：补单/撤单/登记仍统一走
   `_run_write` 单事务，核算或写入异常整体 rollback（故障注入测试继续通过）。

### 9.3 本轮实测结果（工作区真实执行）

环境：Debian 12 容器内 Python 3.11 + uv 虚拟环境（FastAPI 0.165 /
Pydantic 2.14 / pytest 9 / httpx），以与 Dockerfile CMD 相同的
`uvicorn app.main:app --host 127.0.0.1 --port 8000` 实际启动；日志在
`/tmp/verify-run/`、`/tmp/verify-mig/`、`/tmp/baseline-repro/`。

- **自动化测试 `pytest tests/ -q` → 56 passed**（基线 50 项全绿 + 新增
  `tests/test_migration.py` 4 项、`tests/test_snapshot_consistency.py` 2 项）。
- **`scripts/verify_live.py http://127.0.0.1:8000` → 18/18 断言通过，退出 0**
  （撤单恢复链、24 单同板交错、跨板重算/报检）。
- **`scripts/demo_api.py` → 退出 0，全部断言通过**；**`bash scripts/demo.sh`
  → 退出 0**，curl 序列面积依次为
  `(0,0,720000)→(720000,0,0)→(660000,60000,0)→(670000,50000,0)→撤3→
  (660000,60000)→撤2→(720000,0,0)`，并可见新计数字段。
- **读写交错一致性 `scripts/verify_consistency.py` 对修复版 → 0 违规、退出 0**：
  8 个读线程在 24+12 张并发补单与 20 张并发撤单期间完成 **327 轮**
  `GET /plates`+详情校验（计数同源、`total>=active`、面积合计=板面积）；
  终态 `(pass=1092, repaint=836, uninspected=8872)` 与独立逐格暴力预言机
  一致；总单数 44（含 20 张已撤）、有效 24，与单据列表一致。同一脚本对
  基线副本 → 65 条混合快照违规、退出 1（见 9.1 对照）。
- **旧库补齐（服务层）`scripts/verify_migration.py` → 20/20 断言通过**：
  构造无计数列的旧库（3 板、含已撤单与旧面积行）；首次连接自动补列，补齐前
  列表/详情/areas 即返回 `P-OLD-1 总3/有效2=(8400,1600,0)`、
  `P-OLD-2 总1/有效0=(0,0,2500)`；注入 P-FAIL 补齐故障时报告
  `ok=false, backfilled=2, failed=1`，失败板回滚（ready=0）但仍取数正确、
  状态显示 pending=1；旧库上补 seq2/撤单/重复撤幂等计数正确；移除故障重试后
  `pending=0 ready=3`。
- **旧库补齐（真实 HTTP，:8001 + 旧库 `/tmp/verify-mig/legacy.db`）**：
  含一块带越界历史矩形（`x2=9999`）的 `P-DIRTY`。补齐前 `GET /plates`
  三块板计数均正确（兜底）；`POST /maintenance/backfill` 返回
  `ok=false`（P-DIRTY 失败，错误为矩形超界；P-OK-1/P-OK-2 成功）；失败后
  `GET /plates/P-DIRTY` 仍返回 `3/3` 与旧面积 `(9600,400,0)`；在旧库
  `P-OK-1` 上 HTTP 补 seq10（`4/3,(8300,1700)`）→ 撤 seq10（`4/2,
  (8400,1600)`）→ 重复撤旧单 seq3（`changed=false, 4/2`）均正确；删除脏
  行后 `POST /maintenance/backfill?plate_no=P-DIRTY` → `ok=true`，状态
  `pending=0 ready=3`，详情走汇总返回 `2/2,(9600,400,0)`。
- **CLI**：`DB_PATH=...cli-fail.db python scripts/backfill_counts.py` 首轮
  因脏板失败**退出码 2**（报告 2 成功 1 失败）；修复脏行后重试**退出码 0**、
  全部就绪——与 Compose 中 `... || true; exec uvicorn ...` 的启动方式匹配。
- 运行日志：:8000 共 859 条请求状态 tally 为 753×200 / 102×201 / 2×404 /
  2×409 / 2×422（均为演示的预期错误路径），**无 5xx、无 Traceback**；
  :8001 与基线副本日志同样无 Traceback。`docker-compose.yml` 经 YAML 解析与
  结构核对（api/demo/backfill 三服务、命名卷、启动命令、healthcheck 完整）。

### 9.4 可试跑的 API 请求（Docker Compose 方式）

```bash
# 在 /workspace 下（具备 Docker 的环境）
docker compose up --build -d          # 首次构建并启动；api 启动前自动 best-effort 补齐旧库
docker compose ps                     # api 应为 healthy
curl -sS http://localhost:8000/health

# 可试跑请求（唯一板号；重复跑换号或 docker compose down -v）
B=http://localhost:8000; P=P-SHIFT-$(date +%H%M%S)
curl -sS -X POST $B/plates -H 'Content-Type: application/json' \
  -d '{"plate_no":"'$P'","length_mm":1200,"width_mm":600}'
curl -sS -X POST $B/plates/$P/inspections -H 'Content-Type: application/json' \
  -d '{"seq":1,"x1":0,"y1":0,"x2":1200,"y2":600,"verdict":"pass"}'
curl -sS -X POST $B/plates/$P/inspections -H 'Content-Type: application/json' \
  -d '{"seq":2,"x1":100,"y1":100,"x2":400,"y2":300,"verdict":"repaint"}'
curl -sS $B/plates/$P | python3 -m json.tool   # 总单数=2 有效=2 返涂=60000，同一快照
curl -sS -X POST $B/plates/$P/inspections/2/cancel   # 撤单：总=2（含撤）有效=1，恢复整板合格
curl -sS $B/plates                                  # 列表：每板计数与三类面积同源

# 旧库补齐 / 失败重试
curl -sS $B/maintenance/backfill                    # 查看 pending
curl -sS -X POST $B/maintenance/backfill            # 全量补齐（报告逐板成败）
curl -sS -X POST "$B/maintenance/backfill?plate_no=P-001"  # 重试指定板
docker compose run --rm backfill                    # 等价 CLI 全量补齐
docker compose exec api python scripts/verify_consistency.py http://127.0.0.1:8000
docker compose exec api python scripts/verify_migration.py
docker compose run --rm demo
```

无 Docker 时的等价本地验证（本沙箱实际执行的方式）：

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
DB_PATH=./coating.db uvicorn app.main:app --host 127.0.0.1 --port 8000
# 另一终端
python scripts/demo_api.py
python scripts/verify_live.py
python scripts/verify_consistency.py
python scripts/verify_migration.py
pytest tests/ -q
```

### 9.5 本轮未完成项 / 限制（如实说明）

1. **本沙箱无法实际运行 Docker Compose**：环境本身是特权受限容器
   （`/.dockerenv` 存在但无 `docker`/`docker-compose`/`podman` 可执行文件、
   无 `/var/run/docker.sock`、`CapEff=0` 无 root 能力），无法启动守护进程。
   因此 `docker compose up --build` 留给有 Docker 的环境执行；已做的等价验证：
   按 `requirements.txt` 全新安装依赖后，用与 Dockerfile CMD 完全相同的
   uvicorn 命令实际启动服务并跑完所有脚本/测试；`docker-compose.yml` 与
   `Dockerfile` 经 YAML 解析、结构与命令静态核对，新增脚本均在
   `COPY scripts ./scripts` 范围内。
2. 迁移只覆盖本项目已知的 `plate_areas` 计数列缺失形态（含完全无汇总行的
   兜底现算）；若旧库 schema 还有更老的表结构差异（本仓库历史中不存在），
   需要再补迁移步骤。补齐为逐板短事务，超大库（数万板）首次补齐会逐板提交，
   期间在线读写不受阻但补齐耗时与板数线性相关；可随时用端点/CLI 重试。
3. 维护接口未加鉴权（与既有 API 一致，任务未要求认证）；生产部署应在网关
   加访问控制，必要时把 `POST /maintenance/backfill` 限制为运维角色。
4. 按惯例未创建 git commit（用户未要求）；工作区代码与新增测试/脚本均在
   `/workspace`，可用 `pytest` 与上述脚本复核。
