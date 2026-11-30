# 部署与任务配置

## 当前交通方式（2026-11-06）

高德适配器实现驾车 `driving`、公共交通 `transit`、步行 `walking`、自行车
`bicycling`、电动车 `electrobike`。驾车/公交沿用 v3，新增三种方式使用 v5，
返回供应商耗时及路线坐标；步行/骑行不声称实时路况预测。API 类型、通勤计划、
草稿选择和建议模板使用同一交通方式定义。Apple Maps 适配器仍只提供驾车/步行；
不会因某方式失败而自动切换供应商或交通方式。

AI 固定输入的 `route_capabilities` 来自当前运行适配器，并与本次 `agent_budget`
一起保存。用户明确指定的逐段方式不能被 AI 擅自替换；缺少路线、权限或配额时
保留明确失败状态。24 次模型调用/10 分钟为业务 Agent 默认上限，可由服务端设置，
包含最终回答。新增方式无需数据库迁移；代码加载与实际账号调用验收是不同步骤，
当前验证状态见[接口与 AI 调用说明](../backend-integration/27-接口复核与AI业务调用说明.md)。

## 1. 进程拓扑

```
App ──HTTPS──> API (uvicorn, N 个 worker)
                    │  只读写数据库；没有定时器
                    ▼
                   SQLite
                    ▲
Scheduler (1..N，租约保护) ── 生成实例/入队检查
Worker   (1..N，条件抢占) ── 执行检查、生成建议、发送 Bark
```

- API 可以水平扩容，不会重复调度。
- Scheduler 可以起多个，`commute_leases` 只允许一个持有者；即使租约重叠，
  数据库唯一键仍会去重。
- Worker 可以起多个，`commute_checks` / `notification_outbox` 通过条件 UPDATE 抢占。
- 不需要 Redis；若后续引入，只能做缓存/限流加速，不能替代数据库幂等键。
- 定时天气刷新（`ASSISTANT_COMMUTE_AUTO_WEATHER_ENABLED=true`）与定时 AI 分析
  （`ASSISTANT_COMMUTE_AUTO_AI_ENABLED=false`）分别控制。默认不会在启动后自动
  开启收费分析；测试开启也只对隔离库生效。
- AI 未开启或路线 Provider 不可用时，定时检查使用 `weather_only`：只保存天气，
  不创建/修改 advisory、不调用模型；App 手动检查仍为 `full`。
- 进程心跳独立于长任务更新；worker 心跳同时续期当前 check/outbox 租约。过期阈值
  由 `ASSISTANT_COMMUTE_HEARTBEAT_STALE_SECONDS` 明确配置，默认 60s。
- 结果保存必须通过当前租约条件 UPDATE；失去资格的旧执行者整事务回滚，不能覆盖
  后来处理者的结果。网络等待期间不持有 SQLite 写事务。
- 接口与客户端语义见 [runtime-contract.md](runtime-contract.md)。

## 2. systemd 示例

`/etc/systemd/system/assistant-api.service`：

```ini
[Unit]
Description=Personal Assistant API
After=network-online.target

[Service]
Type=simple
User=assistant
WorkingDirectory=/srv/assistant-api
EnvironmentFile=/etc/assistant/assistant.env
ExecStart=/srv/assistant-api/.venv/bin/uvicorn assistant_api.main:app --host 127.0.0.1 --port 8010 --workers 4
Restart=always
RestartSec=3
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
```

`assistant-commute-scheduler.service`：

```ini
[Service]
Type=simple
User=assistant
WorkingDirectory=/srv/assistant-api
EnvironmentFile=/etc/assistant/assistant.env
Environment=ASSISTANT_ENVIRONMENT=production
Environment=ASSISTANT_COMMUTE_PROVIDER_MODE=live
ExecStart=/srv/assistant-api/.venv/bin/python -m assistant_api.background scheduler
Restart=always
RestartSec=5
```

`assistant-commute-worker.service`：

```ini
[Service]
Type=simple
User=assistant
WorkingDirectory=/srv/assistant-api
EnvironmentFile=/etc/assistant/assistant.env
Environment=ASSISTANT_ENVIRONMENT=production
Environment=ASSISTANT_COMMUTE_PROVIDER_MODE=live
ExecStart=/srv/assistant-api/.venv/bin/python -m assistant_api.background worker
Restart=always
RestartSec=5
```

不要把 scheduler/worker 放在 API 进程内，也不要用 API 的 `--reload` 在运行时轮询任务。

## 3. 数据库

当前项目使用 SQLite + SQLAlchemy/aiosqlite。

```bash
cd services/assistant-api
.venv/bin/python -m scripts.migrate_sqlite init      # 空库
.venv/bin/python -m scripts.migrate_sqlite upgrade   # 既有库增量
.venv/bin/python -m scripts.migrate_sqlite status    # 已应用版本
```

- 增量迁移只添加缺失列，执行前检查 `PRAGMA table_info`；重复执行会记录
  `already_present`，不会吞掉其他 SQL 错误。
- 先备份数据库；迁移失败立即停止并恢复备份，不把失败标记为成功。
- 正式运行设置 `ASSISTANT_ALLOW_SCHEMA_CREATE=false`。
- 每日清理（cron 示例，低峰执行）：

```cron
15 3 * * * cd /srv/assistant-api && .venv/bin/python -m assistant_api.commute.cleanup --days 30 >> /var/log/assistant-cleanup.log 2>&1
```

清理只删除过期执行历史；计划删除会在 API 事务中立即清理子数据。

## 4. 后台运行与恢复检查

### 通勤锁屏通知正文

前晚预告、早间确认和临近出发变更沿用各自的发送名额。正文依次显示路线、
耗时与另留的缓冲（变更时显示原因与缓冲）、天气及行动提示。正文省略计划到达
时间和路线测算时间。只有早间刷新失败且继续使用昨晚有效方案时，正文才写
「今早未刷新｜昨晚方案」。

已有通勤分析或当天通勤跟进可结合起终点、出行方式和已知天气估计起床到出门的准备分钟数。
只有同一账号、计划版本、服务日期和到达目标的估计才能用于通知。正文首行按实际出发时间倒推，
例如「约06:36起床｜乘4路」。如发送时模型还没有给出适用的估计，按时发送路线与天气；
发送通知不会另外调用模型，准备时间也不计入车程和到达缓冲。

新测算把高德提供的线路、上车和下车站名、步行耗时或距离及可用的道路名称
写入现有通知快照，无需迁移。旧快照继续按可用字段显示。站名过长时优先保留
线路，详细路线仍可从带 `service_date` 的当天通勤链接查看。锁屏字数以每行约
16 个汉字、最多四行估算，实际显示行数受设备字体设置影响。

### 进程检查

```bash
# 独立进程（均支持 --once）
.venv/bin/python -m assistant_api.background scheduler
.venv/bin/python -m assistant_api.background worker
.venv/bin/python -m assistant_api.commute.cleanup --days 30

# 运行可用性（需登录；只返回当前账号的队列/最新进度）
curl -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8010/api/v1/commute/runtime
```

- 恢复已有 Nexus 运行先按保存的 `nexus_run_id` 对账；只有本地幂等键、没有保存
  run id 的崩溃窗口标为 `unknown`，不新建第二个 run。
- Bark 请求已发出但结果尚未落库时，租约过期后 outbox 标为
  `unknown(delivery_lease_expired_unknown)`，不盲目重发；`accepted_by_bark` 不等于送达。
- 运行库/共享 8010 本轮不改动、不重启；迁移先在独立副本验证并重复执行：

```bash
.venv/bin/python -m scripts.verify_background_migration --database assistant-dev.db
```

### 4.1 本机开发环境（可重复启动，非共享）

`scripts/dev_env.py` 管理一套持久开发环境：数据库在 `services/assistant-api/data/`
（Git 忽略），API 默认 8093，Nexus 用本地 stub 8191，天气/路线 mock，
自动天气检查开启、自动模型分析关闭、不发送通知。

- `init` 只建库或增量升级；`start` 只检查结构与端口，不建库、不清库、不重置账号。
- `stop` 只停脚本记录的 PID，并核对命令行；不会按名字杀其他 Python 进程。
- 备份用 SQLite 在线备份 API；`restore-check` 在临时副本上核对计数与样本 ID。
- 共同 8010 不由该脚本启动；它也不会安装开机自启。
- 详见服务 README 与 `docs/backend-integration/16-后端运行与客户端交付-20261025.md` 第 10 节。

## 5. 配置检查

生产启动时 `commute_configuration_errors` 会拒绝 `ASSISTANT_COMMUTE_PROVIDER_MODE`
不是 `live` 的配置。Bark 按登录账号在 App 内绑定，不要求全局 owner/key；
Apple WeatherKit/Maps/APNs 凭证不是启动前置。缺失能力按 unavailable 返回，
不会静默生成 mock 数据，也不会假装推送成功。
密钥文件建议权限 `0400`，属主为服务账号；不要写入仓库、镜像层、日志或 App。

## 通勤计划的地点字段

Web 保存长期通勤时，起点和终点使用 `label`、`latitude`、`longitude`，并可带 `city` 和 `coordinate_system`。地点搜索使用 `gcj02`，Safari 当前定位使用 `wgs84`。增量迁移 `0034_commute_location_metadata` 补齐数据库字段，保存和读取均保留原值。

已有客户端仍可以提交三个基本字段。经纬度未变时，省略城市和坐标系会保留此前记录。旧数据缺少坐标系时使用原有高德路线测算约定。明确标记为 GPS 的坐标仅在请求高德之前转换，列表、详情和编辑页仍返回原始坐标。

## 6. 监控建议（不输出地点）

| 指标 | 建议告警 |
|---|---|
| `commute_checks` 按 status 计数 | `failed`/`cancelled` 异常升高 |
| 检查排队时长（created_at → finished_at） | 超过 5 分钟 |
| `notification_outbox` pending 数 | 持续增长（worker 停止/Bark 故障） |
| `push_attempts` error_code | `apns_auth_failed`、`BadDeviceToken` 异常升高 |
| scheduler lease 持有时间 | 长期无更新（scheduler 停止） |
| `commute_advisories.quality` | degraded/unavailable 比例异常 |

日志只输出 plan/check/outbox id，不输出坐标、地点名称、APNs token 或密钥。

## 7. 发布与回滚

1. 备份数据库。
2. 执行迁移（只新增表/索引，不改现有表）。
3. 部署 API（可先于 scheduler/worker）。
4. 部署 scheduler/worker，观察一个执行日。
5. 回滚代码不需要删表；表可保留，旧代码不读取。若要回滚迁移，先确认没有
   `commute_advisory` 通知在途，再按依赖顺序 drop 子表。

## 8. 已知运行限制

- Bark accepted 不等于送达；超时/不可解析标记 unknown，不自动重发或切换 APNs。
- 发送成功但结果提交前进程中断无法判定；本地按 unknown 收敛（at-most-once），
  可能漏发，但不会把未知当成功或静默重复发送。
- 远端已受理但本地 run id 未落库的窗口无上游反查接口，只能显式 unknown。
- 第一版只支持同日本地自然日、driving/walking、固定地点。
- 服务器建议出发时间是 ETA + 预留的估算，不是导航实时值，也不承诺准时。
- 修改计划不会撤回已接受的推送；未发送 outbox 会取消。


## 9. 单日重测与前晚22:00更新

单日修改、立即刷新接口及AI说明见[日程与待办独立操作及AI验收](../backend-integration/28-日程与待办独立操作及AI验收.md)的“三个问题修复与22:00通勤更新”。上线该版前需执行现有迁移命令`python scripts/migrate_sqlite.py upgrade --database <SQLite URL>`，新增0023可空当天覆盖字段。原先隔离验收阶段未迁移原库；2026-11-03经用户授权已完成原库备份及0021/0022/0023升级，当前运行状态见上述验收文档末尾。

统一后台入口为`python -m assistant_api.background scheduler`和`python -m assistant_api.background worker`。启用现有`ASSISTANT_COMMUTE_AUTO_AI_ENABLED`后，scheduler提前建立前晚当地22:00和当天检查时间的持久跟进，由worker通过同一AI/业务接口刷新。通知由现有Assistant跟进消息返回；实际设备推送送达需另行验证，不把模型结果当送达记录。

自动跟进通过 `POST /api/v1/commute-plans/{plan_id}/days/refresh` 刷新指定日期。后端以已存计划的起终点和交通方式测算，目标到达时间优先采用当天覆盖值。缺少首日日程时可按计划生成目标日期的通勤实例、日程和路线。已有目标日程继续使用原编号。公交所需城市可从已存坐标查询。

必要地点无法确认时，刷新在建立草稿前返回 HTTP 422，错误码为 `commute_location_incomplete`。响应中的 `details.fields` 指明需核对的地点字段，`details.formal_write_status` 为 `not_applied`。Assistant 将明确未写入的原因返回给原 Agent，供其解释或向用户询问。
