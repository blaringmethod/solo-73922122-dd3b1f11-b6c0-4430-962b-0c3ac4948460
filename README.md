# 微缩景观灯片检修接口（含备件配发）

用 FastAPI + SQLite 实现的检修调度服务。录入景观（灯片、罩件、无环遮挡关系），登记待换灯片，
服务逐步下发「取罩 → 换片 → 装回」指令；师傅按指令号报工。中途可追加坏灯片：已报的实物状态保留，
未做指令撤销并按现状重排。

在此之上新增**备件配发**子系统：每个景观可登记一份备件表（每枚备件有唯一编号和可替换的灯片），
为待换灯片申领时返回预配的备件号；支持最小改动调件、凭「灯片+备件号」领件核对、领件记录与换片报工联动。
备件表与领件记录同样存入 SQLite。未登记备件表的景观完全照原流程运行。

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
| GET | `/dioramas/{id}` | 当前实物状态与进度（含 `spare_table_enabled`） |
| POST | `/dioramas/{id}/broken-panels` | 登记/追加待换灯片并重排 |
| POST | `/dioramas/{id}/replan` | 仅按现状重排（不追加坏片） |
| GET | `/dioramas/{id}/instructions` | 全部指令（含已撤销与结果） |
| GET | `/dioramas/{id}/next` | 下一条待做指令 |
| POST | `/dioramas/{id}/instructions/{seq}/report` | 按指令号报工（换片报工附带该灯片的领件记录） |
| POST | `/dioramas/{id}/spare-table` | 登记/补登备件表（批量逐枚：`part_no` + `panel`/`panels`） |
| GET | `/dioramas/{id}/spare-table` | 备件表、当前配对、申领/领件记录、入账流水 |
| POST | `/dioramas/{id}/spare-parts` | 逐枚登记一枚备件 |
| POST | `/dioramas/{id}/spare-allocations` | 申领：为一片待换灯片返回预配备件号（自动最小改动调件） |
| POST | `/dioramas/{id}/spare-reassign` | 调件：按当前全部申领重算最小改动配对（已领锁定） |
| POST | `/dioramas/{id}/spare-claims` | 领件：核对灯片+备件号；不符退回并给出当前配对 |
| GET | `/dioramas/{id}/spare-claims` | 全部领件记录 |

> 另有一组隐藏别名路由（`/spare-requests`、`/spare-pickups`、`/spare-adjust`、
> `/spare-pairing` 等）指向同一处理器，方便不同调用习惯；`/docs` 中只展示上面的规范路径。
> 请求字段也接受 `serial`/`part_code`/`panel_name` 等常见别名。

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

## 备件配发（备件表 → 申领 → 调件 → 领件 → 报工联动）

### 领域规则

- 每个景观**至多一份备件表**；`POST /spare-table` 登记即启用，重复调用用于逐枚补登
  （同 `part_no` 冲突返回 `409`，同批/库内重复与未知灯片整体拒绝、事务回滚）。
- 每枚备件有景观内唯一编号 `part_no`，并声明能替换的灯片：`{"part_no":"BJ-01","panel":"P1"}`
  或多兼容 `{"part_no":"BJ-A","panels":["P1","P3"]}`。
- **配对是 1:1**：每片灯片最多配一枚兼容件，每枚备件最多配一片（数据库 `UNIQUE` 双约束）。
- **申领** `POST /spare-allocations {"panel":"P1"}`：登记一条申领（永久保留），并对当前全部
  待换申领做一次全局最优配对，返回该灯片的 `part_no` 与完整 `pairing`；若需移动旧配对，
  响应里的 `reassigned` 列出 `{panel, old_part_no, new_part_no}`，`changed_count` 即改动的旧配对数。
- **最小改动**：重配先保证所有申领灯片都有兼容件（最大基数/全覆盖），再最大化保留原有配对，
  即「改动的旧配对数最少」。实现是带改动代价的最小费用最大流（`app/spare.py`），
  测试中用暴力枚举逐一比对随机图的最优值。
- **缺料**：无法全覆盖时返回 `409`（`detail.error="shortage"`、`missing_panels`、
  `current_pairing`），**配对表一行不改，原配对照留**；失败的申领仍作为待办需求入账，
  补登备件或调件后可继续配齐。
- **调件** `POST /spare-reassign`：对当前全部申领重算同一最优配对并写回；只能动
  `status='allocated'`（尚未领走）的件。`status='claimed'` 的配对是领件锁，任何重配都
  原样保留给原灯片（含其备件不再被别人占用）。
- **领件** `POST /spare-claims {"panel":"P1","part_no":"BJ-01"}`：与当前配对核对。
  对不上（含已被调件换号、旧号来领）返回 `409` `pair_mismatch`，响应带
  `panel_pairing`（该片当前配对）与 `current_pairing`（全表当前对照）；核对一致才写入
  `spare_claims` 领件记录并把配对置为 `claimed`。同一配对重复领件幂等返回原记录。
- **入账顺序**：申领 / 调件 / 领件 / 登记共用 `spare_ledger` 的每景观单调 `seq`，
  所有写操作在 `BEGIN IMMEDIATE` 事务内串行提交，交错调用按提交（入账）先后生效。
- **报工联动**：启用备件表后，`replace_panel` 报工结果附带 `spare_claim`（该灯片最近一条
  成功领件记录，含 `claim_id/seq/part_no/claimed_at`）。领件按 `panel_id` 关联，
  与指令号无关——追加坏片触发重排、换片指令拿到新 `seq` 后，原领件照样查到
  （见 `tests/test_spare.py::test_replace_report_finds_claim_and_survives_append_replan`）。
  未领件也允许报工（`spare_claim: null`），不改变原流程；未启用备件表的景观响应里
  `spare_table_enabled=false` 且不查询备件。

### /docs 演示：多步调件与拿旧号领件（可直接照敲）

下面的接力链演示「给临时追加的坏片腾备件」： initially 只有一枚万能件 `A`，每追加一片坏片
都先缺料，再补一枚专用件并调件，每次只挪动一对旧配对。服务起来后打开 http://localhost:8000/docs
，在「备件配发」分组里也可以直接用 Swagger 逐项 Try it out。

```bash
BASE=http://localhost:8000

# 1. 录入演练景观：1 个罩件、P1-P4 四片灯片、无遮挡（换片指令直接可做）
DID=$(curl -s $BASE/dioramas -H 'Content-Type: application/json' -d '{
  "name":"备件接力演练",
  "shades":[{"name":"罩A"}],
  "panels":[{"name":"P1"},{"name":"P2"},{"name":"P3"},{"name":"P4"}],
  "blocks":[]}' | python3 -c 'import sys,json;print(json.load(sys.stdin)["diorama_id"])')
echo "diorama_id=$DID"

# 2. 备件表 initially 只有万能件 A（可替换 P1-P4）
curl -s -X POST $BASE/dioramas/$DID/spare-table -H 'Content-Type: application/json' -d '{
  "parts":[{"part_no":"A","panels":["P1","P2","P3","P4"]}]}'

# 3. P1 坏片申领 -> 预配 A
curl -s -X POST $BASE/dioramas/$DID/broken-panels -H 'Content-Type: application/json' -d '{"panels":["P1"]}'
curl -s -X POST $BASE/dioramas/$DID/spare-allocations -H 'Content-Type: application/json' -d '{"panel":"P1"}'
# => {"panel":"P1","part_no":"A","changed_count":0,...}

# 4. 追加 P2 并申领：只有 A，配不齐 -> 409 缺料，原配 P1-A 保留
curl -s -X POST $BASE/dioramas/$DID/broken-panels -H 'Content-Type: application/json' -d '{"panels":["P2"]}'
curl -s -X POST $BASE/dioramas/$DID/spare-allocations -H 'Content-Type: application/json' -d '{"panel":"P2"}'
# => 409 detail.error=shortage, missing_panels=["P2"], current_pairing=[P1->A]

# 5. 补登 P1 专用件 B，调件 #1：P1: A→B，A 腾给 P2（只改 1 对）
curl -s -X POST $BASE/dioramas/$DID/spare-parts -H 'Content-Type: application/json' -d '{"part_no":"B","panel":"P1"}'
curl -s -X POST $BASE/dioramas/$DID/spare-reassign -H 'Content-Type: application/json' -d '{}'
# => changed_count=1, reassigned=[{"panel":"P1","old_part_no":"A","new_part_no":"B"}]
#    pairing: P1-B, P2-A

# 6. 同样的接力再来两步（P3/P4），每步缺料→补专用件→调件
curl -s -X POST $BASE/dioramas/$DID/broken-panels -H 'Content-Type: application/json' -d '{"panels":["P3"]}'
curl -s -X POST $BASE/dioramas/$DID/spare-allocations -H 'Content-Type: application/json' -d '{"panel":"P3"}'   # 409 缺 P3
curl -s -X POST $BASE/dioramas/$DID/spare-parts -H 'Content-Type: application/json' -d '{"part_no":"C","panel":"P2"}'
curl -s -X POST $BASE/dioramas/$DID/spare-reassign -H 'Content-Type: application/json' -d '{}'                 # P2: A→C, P3: A

curl -s -X POST $BASE/dioramas/$DID/broken-panels -H 'Content-Type: application/json' -d '{"panels":["P4"]}'
curl -s -X POST $BASE/dioramas/$DID/spare-allocations -H 'Content-Type: application/json' -d '{"panel":"P4"}'   # 409 缺 P4
curl -s -X POST $BASE/dioramas/$DID/spare-parts -H 'Content-Type: application/json' -d '{"part_no":"D","panel":"P3"}'
curl -s -X POST $BASE/dioramas/$DID/spare-reassign -H 'Content-Type: application/json' -d '{}'                 # P3: A→D, P4: A
# 最终配对：P1-B, P2-C, P3-D, P4-A

# 7. 拿旧号领件：P3 现在配 D，师傅却拿调件前的旧号 A 来领 -> 409 退回并给当前配对
curl -s -X POST $BASE/dioramas/$DID/spare-claims -H 'Content-Type: application/json' \
  -d '{"panel":"P3","part_no":"A","note":"按旧号来领"}'
# => 409 pair_mismatch；detail.panel_pairing.part_no="D"；detail.current_pairing 为全表当前对照

# 8. 按当前配对正确领件（交错顺序 P3/P4/P1/P2），随后再调件为 0 变动（全部锁定）
curl -s -X POST $BASE/dioramas/$DID/spare-claims -H 'Content-Type: application/json' -d '{"panel":"P3","part_no":"D"}'
curl -s -X POST $BASE/dioramas/$DID/spare-claims -H 'Content-Type: application/json' -d '{"panel":"P4","part_no":"A"}'
curl -s -X POST $BASE/dioramas/$DID/spare-claims -H 'Content-Type: application/json' -d '{"panel":"P1","part_no":"B"}'
curl -s -X POST $BASE/dioramas/$DID/spare-claims -H 'Content-Type: application/json' -d '{"panel":"P2","part_no":"C"}'
curl -s -X POST $BASE/dioramas/$DID/spare-reassign -H 'Content-Type: application/json' -d '{}'
# => changed_count=0，pairing 全部 status=claimed

# 9. 换片报工：每条 replace_panel 结果都带 spare_claim（领件记录）
while true; do
  SEQ=$(curl -s $BASE/dioramas/$DID/next | python3 -c 'import sys,json;n=json.load(sys.stdin)["next"];print(n["seq"] if n else "")')
  [ -z "$SEQ" ] && break
  curl -s -X POST $BASE/dioramas/$DID/instructions/$SEQ/report | python3 -c \
    'import sys,json;b=json.load(sys.stdin);print(b["target_name"], b["action"], (b.get("spare_claim") or {}).get("part_no"))'
done
# => P1 replace_panel B / P2 C / P3 D / P4 A
```

一条命令跑完整套带断言的演示（进程内 TestClient 或对已启动服务打 HTTP）：

```bash
python3 scripts/demo_spare_flow.py                          # 进程内、临时 SQLite
python3 scripts/demo_spare_flow.py --base-url http://127.0.0.1:8000   # 对 Compose/uvicorn 服务
```

最近一次实测输出存档在 `docs/spare-demo-transcript.txt`（43 项检查全部 PASS）。
交付核对与实测结果见 `docs/DELIVERY.md`。

## 测试

```bash
python3 -m pytest -q          # 或 .venv/bin/python -m pytest -q
```

原有 `tests/test_api.py`（16 项）覆盖：无环校验与登记原子性、只取必要罩件、装回逆序、跳号/重复/撤销报工、
中途追加重排与实物状态保留、重启后接着做、全流程收尾、并发重复报工。

新增 `tests/test_spare.py`（22 项）覆盖：

- 匹配引擎对 40 组随机图与暴力枚举一致（最小改动、1:1、兼容、锁定）；
- 备件表登记校验、唯一编号/同批重复/未知灯片/缺兼容项的原子拒绝；
- 未启用景观的备件端点返回 404 且原流程不受影响；
- 申领返回预配号、缺料 409 且原配对照不变、失败申领保留为待办并由后续调件配齐；
- 领件核对不符返回当前配对、旧号退回、正确领件与幂等重放；
- 已领件锁定、后续调件不得移动；
- 12 个种子 × 70 步随机交错（申领/调件/领件/旧号试探），每步重配都与暴力最优比对并校验不变量；
- 确定性接力链交错领件；
- 老街夜景「拆到一半追加 P3 重排」后，P1 的领件记录仍被新换片指令的报工查到；
- 备件状态重启持久化、并发同件领件只生成一条记录、OpenAPI 暴露备件路径。

交付核对与实测结果见 [`docs/DELIVERY.md`](docs/DELIVERY.md)。
