# 实训提醒效果月报供数接口

职校教务核对**短信（sms）**与**站内信（in_app）**实训提醒效果的供数服务。
FastAPI + SQLite，单容器 Docker Compose 启动；写入时增量维护配对与月报，
查询只读预计算表，不重扫原始日志。

## 1. 业务规则

| 规则 | 实现 |
| --- | --- |
| 每条记录带记录号、匿名学员号、课次、UTC 秒；提醒另带渠道 | `source_records` 表，`record_id` 主键 |
| 同一学员同一课次只用**首次签到** | `ts ASC, record_id ASC LIMIT 1` |
| 归给签到前 **7 天内（含恰好 7 天前）最后一条提醒**，同一学员同一课次 | `ts BETWEEN checkin-7d AND checkin`，`ts DESC, record_id DESC LIMIT 1` |
| 同类记录同秒按记录号升序 | 记录号按文本字典序；首次签到取升序第一条，最后提醒取降序第一条 |
| 按提醒的 **UTC 发送月**（`YYYY-MM`）+ 渠道汇总 | 月界用 `calendar.timegm` 按 UTC 计算 |
| 批量补报/更正/撤销，批内重号整批拒收 | `POST /v1/records/batch`，409 拒收 |
| 只重算受影响学员课次；跨月/跨渠道移动扣回旧数 | 受影响 (学员,课次) 配对重建 + 受影响 (月,渠道) 整格重建 |
| 来源记录、配对、月报一起生效，失败保留原状 | 单事务 `BEGIN IMMEDIATE`，异常回滚 |
| 查询不重扫原始日志 | 月报读 `monthly_report`，配对读 `pairings` |

月报指标（每个 `月 + 渠道` 一格）：

- `reminders_sent`：该 UTC 月该渠道发送的提醒条数
- `attributed_count`：归因到该格提醒的不同学员课次数（与配对数一致）
- `pairing_ids`：提醒与签到的配对编号列表（`pairings.id`，升序）

## 2. 启动

### Docker Compose（推荐）

```bash
docker compose up --build
# 服务在 http://localhost:8000 ，SQLite 数据在 named volume reminder-data
# 交互式文档：http://localhost:8000/docs
```

### 本地直接运行（无 Docker 时）

```bash
pip install -r requirements.txt
export REMINDER_DB_PATH=/tmp/reminders.db
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 3. API

### 3.1 批量补报 / 更正 / 撤销

`POST /v1/records/batch`，请求体为指令数组，一个事务内整批生效或整批拒收。

| 字段 | 说明 |
| --- | --- |
| `op` | `insert`（补报）/ `update`（更正）/ `delete`（撤销） |
| `record_type` | `reminder` / `checkin`，记录类型不可更改 |
| `record_id` | 记录号，1-64 位字母数字及 `._:-`，全库唯一 |
| `student_id` / `session_id` / `ts` | insert、update 必填；delete 可省略 |
| `channel` | reminder 必填 `sms`/`in_app`；checkin 不允许携带 |

- 批内 `record_id` 重复 → `409` 整批拒收
- insert 撞号、update/delete 记录不存在、类型不符 → `409` 整批拒收
- 字段缺失/非法 → `422`，请求体不合法同样不会落库

### 3.2 月报查询

`GET /v1/reports/monthly?month=2024-10[&channel=sms]`

- `month` 必填，格式 `YYYY-MM`（UTC 月）；`channel` 可选，不传返回该月全部渠道
- 无数据的格返回零值（`reminders_sent=0, attributed_count=0, pairing_ids=[]`）

### 3.3 配对明细（核对用）

`GET /v1/pairings[?month=2024-10][&channel=sms][&student_id=stu1001]`

## 4. 可直接试跑的请求

以下时间戳均为 UTC 秒：`1727740800` = 2024-10-01 00:00:00Z。

```bash
# 1) 补报：同一学员课次两条提醒 + 一条签到（签到在 10-04，两条提醒均在 7 天内）
curl -s -X POST http://localhost:8000/v1/records/batch \
  -H 'Content-Type: application/json' -d '[
  {"op":"insert","record_type":"reminder","record_id":"r-sms-001",
   "student_id":"stu1001","session_id":"ses204","ts":1727740800,"channel":"sms"},
  {"op":"insert","record_type":"reminder","record_id":"r-app-001",
   "student_id":"stu1001","session_id":"ses204","ts":1727913600,"channel":"in_app"},
  {"op":"insert","record_type":"checkin","record_id":"c-001",
   "student_id":"stu1001","session_id":"ses204","ts":1728000000}
]'

# 2) 查 10 月月报（全渠道）：站内信 1 发送 1 归因，短信 1 发送 0 归因
curl -s "http://localhost:8000/v1/reports/monthly?month=2024-10"

# 3) 查配对明细：归因到最后一条提醒 r-app-001
curl -s "http://localhost:8000/v1/pairings?month=2024-10"

# 4) 批内重号 -> 整批拒收（HTTP 409，库不变）
curl -s -i -X POST http://localhost:8000/v1/records/batch \
  -H 'Content-Type: application/json' -d '[
  {"op":"insert","record_type":"reminder","record_id":"dup",
   "student_id":"s","session_id":"x","ts":1727740800,"channel":"sms"},
  {"op":"insert","record_type":"checkin","record_id":"dup",
   "student_id":"s","session_id":"x","ts":1727741000}
]'

# 5) 撤销站内信提醒 -> 归因回落到 7 天内最后剩余的短信提醒
curl -s -X POST http://localhost:8000/v1/records/batch \
  -H 'Content-Type: application/json' -d '[
  {"op":"delete","record_type":"reminder","record_id":"r-app-001"}
]'
curl -s "http://localhost:8000/v1/reports/monthly?month=2024-10"

# 6) 更正：把短信提醒移到 9-28（签到前 2 天），归因从 10 月扣回、移入 9 月
curl -s -X POST http://localhost:8000/v1/records/batch \
  -H 'Content-Type: application/json' -d '[
  {"op":"update","record_type":"reminder","record_id":"r-sms-001",
   "student_id":"stu1001","session_id":"ses204","ts":1727481600,"channel":"sms"}
]'
curl -s "http://localhost:8000/v1/reports/monthly?month=2024-09&channel=sms"
curl -s "http://localhost:8000/v1/reports/monthly?month=2024-10&channel=sms"
```

## 5. 自测

```bash
pip install httpx pytest
pytest tests/ -v
```

15 个用例覆盖：基础归因、最后提醒胜出、7 天边界（含恰好 7 天）、首次签到与同秒排序、
无提醒不配对、批内重号/撞号/缺号/类型不符整批拒收、空批次、跨月跨渠道扣回、
级联撤销、纯提醒撤销的发送数扣回、字段校验、全渠道查询、多学员课次独立计数。

## 6. 存储与增量重算设计

- `source_records`：来源记录（提醒/签到），只在写入路径与受影响课次重算时按索引访问
- `pairings`：预计算配对，`checkin_record` 唯一约束保证一个学员课次至多一条配对
- `monthly_report`：预计算月报，主键 `(report_month, channel)`，`pairing_ids` 存逗号分隔编号

写入一批时：

1. 事务外先查批内重号；事务内 `BEGIN IMMEDIATE` 预校验撞号/缺号/类型
2. 圈定受影响 `(学员,课次)`（记录旧归属 + 载荷新归属）并记下**旧配对格与旧提醒格**
   （删除/更正提醒后原格发送数需要扣回，必须在写入前收集）
3. 落来源记录（delete 先解配对外键）
4. 仅对受影响课次删除旧配对并按规则重新归因
5. 汇总写入后实际涉及的提醒格、新配对格与第 2 步记下的旧格，逐格整表重建月报
   —— 旧格重建即把移走的发送数/归因数/配对编号自然扣回
6. 全部成功才 commit；任一异常 rollback，库保留原状

并发：进程内写锁串行化所有写事务，SQLite 开 WAL + busy_timeout，读写互不阻塞。

## 7. 完工说明（已实现 / 已验证 / 未做）

### 已实现

- 提醒/签到接收，记录号、匿名学员号、课次、UTC 秒、提醒渠道完整落库
- 首次签到、签到前 7 天内最后提醒归因、同秒按记录号排序（文本字典序）
- 按提醒 UTC 发送月 + 渠道的发送数、归因课次数、配对编号月报
- 按记录号批量 insert/update/delete，批内重号及各类冲突整批拒收
- 增量重算：只动受影响学员课次与月-渠道格；跨月/跨渠道移动自动扣回旧数
- 单事务原子性；查询只读预计算表；WAL + 写锁支持并发读
- Dockerfile、docker-compose（named volume 持久化、healthcheck）、OpenAPI 文档

### 已验证

- `pytest` 15/15 通过
- 真实 uvicorn 进程 + curl 端到端冒烟：补报、月报、配对、重号拒收、
  撤销回落、跨月移动扣回、非法参数 422 均符合预期
- compose YAML 语法校验通过
- 自测过程中发现并修复两个真实缺陷：①首批数据的月报格未被收集导致月报缺失；
  ②纯提醒撤销时旧提醒格未重算导致发送数未扣回

### 还没做完 / 已知边界

- 本环境无 Docker daemon，`docker compose up` 未在本机实际拉起，仅做了语法校验；
  镜像内流程与本地 uvicorn 一致，需在有 Docker 的环境复跑一次
- 配对编号为 SQLite 自增 id，课次重算后编号可能变化（月报里的 `pairing_ids`
  始终与当前 `pairings` 表一致）；如需稳定编号可改为业务哈希键
- 未做鉴权/限流、分页（pairings 全量返回）与多实例部署（单卷 SQLite 仅支持单写者）
- 月报只保留被触碰过的格，未出现过的月-渠道查询时返回空列表而非零值行
