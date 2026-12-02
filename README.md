# 社区堆肥站交班记录变点定位

小蒲社区园艺站四人值班组，负责公共堆放棚交接的纯后端工作流。值班组分时记录棚内空气温湿度和进场周转箱重量。按日均值核对时会漏掉半日换班偏移，多通道同时位移时难定位起始记录，翻日志时常重复查看已经核对过的时段。向园艺站领班发布记录分段和疑似换班断点，按可用查册次数生成带前后窗口范围的复核单。

## 本机启动

```bash
cp .env.example .env
python3 -c 'import pathlib,secrets; p=pathlib.Path(".env"); s=p.read_text(); p.write_text(s.replace("replace-with-a-random-string-of-32-or-more-characters",secrets.token_hex(32))); p.chmod(0o600)'
docker compose up -d --build --wait
curl --fail http://127.0.0.1:18299/healthz
curl --fail http://127.0.0.1:18299/api/workflow
```

直接访问 API 使用端口 19299，通过网关使用 18299，PostgreSQL 映射至 17799。所有对外端口绑定到回环地址。`/openapi.json` 提供请求与响应结构。Redis、PostgreSQL、API、后台作业和 Nginx 网关各自带健康检查。

首次启动会按 `SEED_DEMO=true` 准备 `xiaopu-yard-shift-X14.csv` 的合成观测及三种角色。可在容器里执行 `docker compose exec -T backend python -m scripts.seed_demo` 重跑装载。密码 `Local-community-2026!` 仅供本地演示。非演示部署应设置独立的 `JWT_SECRET` 和 `POSTGRES_PASSWORD`，禁用 `SEED_DEMO`，并按部署环境配置 TLS。手工清理使用 `docker compose down`。只有明确要清除本地数据时才加 `-v`。

| 用户 | 角色权限 |
|---|---|
| analyst | 导入观测、提交计算、浏览并下载已发布产物 |
| reviewer | 审核门槛、记录最终结论、读取审计、下载已发布产物 |
| reader | 查看观测、运行摘要和已发布产物 |

## 按班次交接

1. 分析员在 08:30 从 `POST /api/auth/login` 获得令牌。
2. 值班员通过 `GET /api/compost-station-shift-log` 定位 `xiaopu-yard-shift-X14.csv`。自有批次通过 `POST /api/compost-station-shift-log` 以名称和 JSON 行导入。
3. 通过 `POST /api/runs` 提交 `dataset_id` 及可选 `parameters`。重复请求复用 `Idempotency-Key`。
4. 运行从 `queued` 进入 `running`，最终保存 `succeeded` 或 `failed`。使用 `GET /api/runs/{id}` 获取结果。该结果的 `handoff.review_ids` 列出待复核项。
5. 审核员检查 稳健双窗 CUSUM 变点检测 指标 `holdout_confirmed_share`。门槛为 ≥ 0.67，低质量输出只能拒绝。
6. 审核员向 `PUT /api/runs/{id}/review` 写入 `approve` 或 `reject` 及说明。
7. 下游从 `GET /api/runs/{id}/release` 取带输入 SHA-256 的发布清单，并从同前缀的 `release.csv` 获取观测级或特征级交付。

登录请求样例

```bash
curl --fail http://127.0.0.1:18299/api/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"analyst","password":"Local-community-2026!"}'
```

后续请求需提供 `Authorization: Bearer <access_token>`。读接口使用 `limit`、`offset` 分页。数据名称在同一工程内唯一，重复上传相同内容返回同一批次 ID。

## 容量约束交接

审批通过后，`GET /api/runs/{id}/release/shift-log-windows?capacity=5` 生成本班次计划。
容量接受 0–500 的整数。容量为 0 时交接项为空，同时保留本批的需求摘要。下游可用返回的输入 SHA-256 定位源批次。

上游为社区园艺站棚内的空气温湿度与进场周转箱的总称量记录。值班员导入 `xiaopu-yard-shift-X14.csv` 对应的连续时段 JSON，领班按排班本逐次核对最可能发生转折的记录。种子以 180 个等间距时段模拟进场和棚内读数，其中第 44、90 和 133 槽发生水平变化。

相邻双窗以两侧读数中位数的差作为稳健 CUSUM 对比，用检出子集相邻差的 MAD 估计通道尺度，再取跨通道差向量的二范数识别候选。每三个时段抽出第二个，独立于候选计算，在两侧窗口上复算幅度并核对主通道方向。验收指标是候选的留出确认比例。没有检出候选的批次按 1.0 计，并独立报告候选计数为零。导入槽号有重复、间断，或批次长度不足三倍窗口时应拦截。模型使用前后窗口，仅用于离线复核。

`capacity` 以可人工对照的前后记录窗口对计。容量规划优先分配留出证据强的断点，重叠的窗口仅派发证据更强的一份，最终按时间顺序给出窗口起止槽号以及要对照的读数。偏移可能源于记录方式、天气或运营班次变化，仍需检查原值班记录。

验证时可将额度设为 0、1、4，确认耗用数及未派发量；以固定无变化输入检查零候选行为；打乱行顺序并重新计算可比较断点槽号，移除任何中间槽号可复核间断处理。

## 风机派单与班次交接

疑似变点不必等审核定案，值班组可先按棚派一张风机开机单处置。该闭环由 `backend/migrations/002_fan_workflow.sql` 的 `fan_orders` 与 `shift_handovers` 承载，规则与接口如下：

1. **先派单**：`POST /api/fan-orders`（`analyst`/`reviewer`） body 至少给 `shed`（棚号），可带 `run_id`/`dataset_id`、`candidate_slot`、`shift`、`reason` 与 `Idempotency-Key`。带 `run_id` 时自动取该运行最强候选作为派单缘由（显式 `candidate_slot` 优先）；缘由写入订单且后续不可改。资源别名 `/api/fan-order`、`/api/fan-dispatches`、`/api/dispatch-orders` 同构。
2. **同棚去重、重试不重复出单**：同一 `shed` 同时只允许一张 `status='dispatched'` 的单，数据库用部分唯一索引 `fan_orders_one_open_per_shed` 兜底。已有未回执单时，再次派单（含换 `shift`、不同幂等键、并发重试）返回原单（HTTP 200，`created=false`）；相同 `Idempotency-Key` 重放也返回原单。新单返回 201。
3. **回执记实做**：`POST /api/fan-orders/{id}/receipt`（别名 `/receipts`、`/ack`）。已执行：`{"status":"executed","start_slot":40,"stop_slot":52}`（也接受 `result/outcome`、`fan_start_slot/fan_stop_slot/open_slot/close_slot` 等别名），要求开停槽位齐全且 `start<=stop`，并落在关联批次槽号范围内；未执行：`{"status":"not_executed"}`。重复提交完全相同回执幂等返回；不同回执返回 409 `receipt_finalized`。
4. **开机区间屏蔽温湿度、称重照用**：回执中的实际开停区间进入重算时，`src/domain/algorithm.py` 仅把区间内 `shed_air_c`、`shed_rh_pct` 从发现、留出确认与通道尺度估计中剔除（某半窗无有效读数时该通道对比记 0），`cart_inbound_kg` 始终全量参与，权重通道分数与未屏蔽时逐位一致。只读预览：`POST /api/runs/{run_id}/fan-recompute`，返回带 `fan_masking` 诊断的重算结果。
5. **封班停发当班单**：`POST /api/compost-sheds/{shed}/shift/seal`（body 可带 `shift`、`note`；别名 `.../seal-shift`，另有 `POST /api/shifts/seal`）。封班后向同一 `shift` 派单返回 409 `shift_sealed`；未带 `shift` 时统一归到 `default` 班。封班报告 `GET /api/compost-sheds/{shed}/handover?shift=...`（别名 `.../shift-handover`、`GET /api/shift-handovers?shed=...`）只给处置进度：总数、已回执/已执行/未执行、未回执单清单与文字摘要；未回执单由接班人照单跟进。
6. **晚到记录齐了再重算定案**：一个班的全部订单都有回执后，若该班已封班，最后一张回执会在独立事务里触发重算定案；也可显式 `POST /api/compost-sheds/{shed}/handover/finalize`（body 带 `shift`，别名 `.../finalize`、`POST /api/shift-handovers/finalize`）。仍有未回执单时返回 409 `records_incomplete` 并列出单号。定案结果存 `shift_handovers.final_report`：包含屏蔽重算指标与全部记录、原运行候选、重算候选、以及**逐单保留的派单缘由和回执实做（开停槽位或未执行）台账** `dispatch_records`。即使原变点在屏蔽后消失，台账与原始候选照样保留；未关联批次的手工单则按台账直接定案归档。重复封班/定案幂等，已定案的交班不会被封班重试降级。
7. **查询与审计**：`GET /api/fan-orders? shed=&status=&shift=&limit=&offset=`、`GET /api/fan-orders/{id}`、`GET /api/compost-sheds`（各棚单数/未回执数/封班与定案数）；派单、去重抑制、回执、封班、定案均写 `audit_events`，审核员可经 `GET /api/audit` 查看。

领域规则为纯函数（`src/domain/fan.py` 与 `algorithm.evaluate(..., exclusion_intervals=...)`），`backend/tests/domain_fan_test.py` 与 `backend/tests/api_fan_openapi_test.py` 不依赖数据库/Redis，可在 `backend/` 下直接 `python -m pytest tests/ -q` 运行；端到端 52 项检查覆盖登录鉴权、既有 CUSUM→审核→发布流程回归、去重/封班/回执/自动定案与屏蔽数值。

## 观测与算法

每行均需提供批次内唯一的 `id`。范围、参数默认值和错误由 `/api/workflow` 与 API 共同约束。

| 字段 | 输入范围 |
|---|---|
| `slot` | 1–99999 |
| `shed_air_c` | -20–60 |
| `shed_rh_pct` | 0–100 |
| `cart_inbound_kg` | 0–300 |

调优字段为 `window_slots`。可查阅 `backend/src/domain/algorithm.py` 中的拟合、指标和导出字段。`fixture.py` 固定模拟数据随机种子，作业保存输入哈希及算法参数。演示数据用于验证代码和交接流程，门槛为该模拟团队的验收设置。

## 源码

- `backend/src/domain/` 定义观测、算法（含风机区间温湿度屏蔽）、复核门槛、样本与风机交班纯规则（`fan.py`）。
- `backend/src/routes/`、`schemas/`、`services/`、`models/` 分别处理 HTTP、数据结构、业务和查询；风机派单/回执/交班见 `routes/fan.py`、`schemas/fan.py`、`services/fan.py`、`models/fan_orders.py`、`models/shift_handovers.py`。
- `backend/src/worker.py` 执行后台任务。PostgreSQL 保存队列和领取租约，Redis 加速唤醒并执行请求配额。
- `backend/migrations/` 保存数据库约束（`002_fan_workflow.sql` 为派单与交班表）。角色、作业状态及审核枚举同时见 `backend/src/enums.py`。
- `backend/tests/` 为不依赖外部服务的领域与 OpenAPI 接线测试（`python -m pytest tests/ -q`）。

本地开发可在宿主机运行 Python 3.11。安装 `backend/requirements.txt` 并设置 `DATABASE_URL`、`REDIS_URL`、`JWT_SECRET` 后，在 `backend/` 执行 `uvicorn src.app:app` 及 `python -m src.worker`。也可以直接通过 Compose 验证完整工作流。

License: MIT
