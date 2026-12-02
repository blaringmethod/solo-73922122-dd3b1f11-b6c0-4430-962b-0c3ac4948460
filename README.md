# 微缩景观灯片检修接口

用 FastAPI + SQLite 实现的检修调度服务。录入景观（灯片、罩件、无环遮挡关系），登记待换灯片，
服务逐步下发「取罩 → 换片 → 装回」指令；师傅按指令号报工。中途可追加坏灯片：已报的实物状态保留，
未做指令撤销并按现状重排。

## 启动

```bash
docker compose up --build
```

打开 http://localhost:8000/docs 进行演示。SQLite 文件存在命名卷 `diorama-data` 中，
`docker compose restart` / `down`（不加 `-v`）后继续沿用进度。

本地不带 Docker 运行：

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
DIORAMA_DB=data/diorama.db .venv/bin/uvicorn app.main:app --reload
```

## 领域模型

- `shades`：罩件，记录是否在位（`in_place`）。开工时全部在位。
- `panels`：灯片，状态 `ok / broken / replaced`。
- `blocks`：一条边 `shade -> shade` 或 `shade -> panel`，表示该罩件**物理挡着**目标。
  只允许无环图；灯片是汇点，不参与环判定。
- `instructions`：每次重排生成一批指令（`batch`），`seq` 全局递增且永不复用；
  状态 `pending / done / cancelled`。

规则：动任一件之前，挡着它的罩件必须全部已取下；只取为露出待换灯片而**必须**取下的罩件；
换完所有坏片后把取下的罩件按「后取先装」装回。已报完成（done）的指令不可撤销。

## 主要接口

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| POST | `/dioramas` | 录入景观、罩件、灯片、遮挡关系（校验无环，失败整体回滚） |
| GET | `/dioramas/{id}` | 当前实物状态与进度 |
| POST | `/dioramas/{id}/broken-panels` | 登记/追加待换灯片并重排 |
| POST | `/dioramas/{id}/replan` | 仅按现状重排（不追加坏片） |
| GET | `/dioramas/{id}/instructions` | 全部指令（含已撤销与结果） |
| GET | `/dioramas/{id}/next` | 下一条待做指令 |
| POST | `/dioramas/{id}/instructions/{seq}/report` | 按指令号报工 |

报工语义：

- 只允许报当前最早一条 pending 指令；跳号报工返回 `409` 并提示当前有效指令号。
- 对已 done 的指令重发报工：返回**原结果**（含原 `reported_at`），不重复改变状态。
- 对已 cancelled 的指令报工：返回 `410`，进度照旧，响应带当前有效指令号。
- 报工前还会再次校验实物前置条件（挡着的罩件仍在位则拒绝），防止记录与实际矛盾时误操作。

## 演示：拆到一半追加坏片

```bash
# 1. 录入景观：顶罩挡侧板、侧板挡内罩、内罩挡 P1、店招罩挡 P3
curl -s localhost:8000/dioramas -H 'Content-Type: application/json' -d '{
  "name": "老街夜景",
  "shades": [{"name":"顶罩"},{"name":"侧板"},{"name":"内罩"},{"name":"店招罩"}],
  "panels": [{"name":"P1"},{"name":"P2"},{"name":"P3"}],
  "blocks": [
    {"shade":"顶罩","target_type":"shade","target":"侧板"},
    {"shade":"侧板","target_type":"shade","target":"内罩"},
    {"shade":"内罩","target_type":"panel","target":"P1"},
    {"shade":"店招罩","target_type":"panel","target":"P3"}
  ]
}'

# 2. 只登记 P1；计划：取顶罩、侧板、内罩 → 换 P1 → 装内罩、侧板、顶罩
curl -s -X POST localhost:8000/dioramas/1/broken-panels \
  -H 'Content-Type: application/json' -d '{"panels":["P1"]}'

# 3. 做完前两步（已取下顶罩、侧板）
curl -s -X POST localhost:8000/dioramas/1/instructions/1/report
curl -s -X POST localhost:8000/dioramas/1/instructions/2/report

# 4. 拆到一半追加坏片 P3：旧 pending 指令全部 cancelled，按现状重排
curl -s -X POST localhost:8000/dioramas/1/broken-panels \
  -H 'Content-Type: application/json' -d '{"panels":["P3"]}'

# 5. 旧指令 3 的报工被退回（410，进度照旧）
curl -s -X POST localhost:8000/dioramas/1/instructions/3/report

# 6. 旧指令 2 重发返回原结果（200，reported_at 不变）
curl -s -X POST localhost:8000/dioramas/1/instructions/2/report

# 7. 按 /next 继续做完：新计划会再取下内罩、店招罩，换 P1、P3，再全部装回
curl -s localhost:8000/dioramas/1/next
```

每一步的响应体都带 `state`（在位/已取下的罩件、坏/已换灯片）与 `progress`（pending/done/cancelled 计数、当前 `active_seq`），便于核对。

## 测试

```bash
.venv/bin/python -m pytest -q
```

覆盖：无环校验与登记原子性、只取必要罩件、装回逆序、跳号/重复/撤销报工、中途追加重排与实物状态保留、
重启后接着做、全流程收尾。
