# 05 Agent、业务记忆与偏好应用

2026-12-02 更新。[话题记忆与历史上下文设计](#话题记忆与历史上下文设计)记录已确定的设计、当前本机源码和实施顺序。Assistant 保存自己的业务记忆。单 Agent 与业务工具的通信见[接口说明](27-接口复核与AI业务调用说明.md)。下文带日期的验收和部署记录只描述当时的版本。

2026-11-10 运行记录：独立存储、管理和受限业务工具已实现；重复来源、记忆管理/历史及日程详情问题已修复。常用开发库已完成 0028、独立密钥和旧记忆/历史导入。当时实际使用 scripts/run_backend.py 统一管理原生 API、scheduler 和 worker，自动 AI 关闭。秒数转带单位文字当时只有定向/启动证据，已保存时间和待办中文状态另有浏览器证据。

## 话题记忆与历史上下文设计

P0 记录某件事谈到哪里，P1 记录将来还适用的个人偏好。Assistant 继续保存原话、当时的回答、业务回执和当前业务记录。Nexus 在一次用户任务的同一 Agent 中按需读取资料。两种记忆均存数据库。聊天前不增加分类模型调用，归档搜索先用标题、范围、别名和事项编号。本机 Assistant 通过 0039 增量迁移保存这些记录；后台模型整理默认关闭。下文区分已在隔离库验证的行为和正式启用条件。

### 每次提问带什么

1. 首条消息前部保留固定指令、接口简表及预载定义。运行内已加载的定义、当前任务必需的工具与卡片结构、先读再改等安全指令始终可读。动态部分依次提供话题目录、相关有效 P1 记忆、选中的历史、当地时间和当前提问。目录只含编号、名称、范围和必要别名。首屏最多 12 个普通条目，优先提供当前绑定事项和明确续接的话题，其余可翻页。主模型按需要读取相关话题摘要，通常为零至两个。
2. 在当前账号及本次可见范围内，按完成序号保护最近两轮有效对话，同时保护用户显式续接的轮次、当前绑定事项的必要信息及当前提问。同一轮按 `source_run_id` 只放一次，按顺序携带用户原话、当时答复或追问、可见业务回执和实体编号。较早的相关轮次和仍待整理的对话在剩余预算内按整轮选择。原始记录沿用现有保留规则，归档、超预算、尚未分类均不触发删除。
3. 继续使用 **44,000 字符软预算**。先移除低相关的可选整轮历史，再将尚未加载且当前不需要的说明留给按需读取。受保护内容超出软预算时仍完整保留。供应商请求组装完成后，按实际路由的模型窗口估算全部指令、工具、消息的输入 token，并预留输出额度。若仍装不下，在发出付费请求前提示用户缩短当前资料或分开提问。字符数不能用作 token 数。首次发送和工具返回后的续调用都要检查实际剩余窗口。

### 成功对话如何登记

Assistant 在首次保存**有效、用户可见**的结果时，在同一短事务内分配本账号递增的 `memory_event_sequence` 并登记该轮。`(user_id, local_run_id)` 与 `(user_id, memory_event_sequence)` 分别唯一。重复恢复原结果只读取既有登记。普通回答、追问、待确认草稿分别标出来源性质。用户尚未确认的建议只能作为话题资料。只保存图片且没有可整理文字的轮次可直接记为 `no_memory`。内部跟进、整理任务、失败或未完成输出不作为成功对话入队。浏览器中途断线时，以服务端最终保存结果为准。

领取按逐条状态查询。`pending`、`processing`、`retry_wait` 仍占据自己的位置。`processed`、`no_memory`、`unassigned`、`excluded` 是终态。`memory_processed_through_sequence` 只越过连续的终态。例如 102 等待重试、103 和 104 已完成时，游标停在 101，后两条不会再次调用模型。102 完成后才可推进至 104。`unassigned` 仍保留全局历史读取入口。建议启用时从新完成的对话开始，旧历史继续可读。如需整理旧记录，另行指定账号、日期和费用上限，独立记录进度。

### 话题、来源和精确事实

| 对象 | 保存和更新规则 |
| --- | --- |
| 话题身份和可见范围 | 服务端生成永久 `topic_id`。账号归属采用项目已有的 `user_id`。`topic_type` 区分 `formal` 与 `temporary`。正式话题绑定同账号 `matter_id`，随原事项状态管理。模型仅可引用服务端提供的编号。 |
| 名称和时间 | `topic_title` 建议 4～20 字，描述具体对象和目标，同名允许。`topic_scope` 说明所指事项，最多五个必要别名。`status` 区分活跃与归档。同时记录 `created_at`、`updated_at`、`last_discussed_at`。最后一项只取真实用户对话时间，迟到批次不能把它改早，后台改名、修订摘要也不能把它改晚。 |
| 摘要和版本 | 每个 `topic_summary` 最多 500 字符，描述目标、已确定事项和待决定事项。`summary_version` 每次有效修订递增。后台先读相关旧摘要、版本及必要来源，再给出变更内容和新证据。替换旧事实时，须能从旧来源定位被替换的那一项。Assistant 核对 `expected_version`，保留未涉及的事实。比如只改第二晚住宿，原已确定的取车安排仍保留。目标有歧义或模型未读到旧摘要时先补读或延后该条。发生版本冲突时重新读最新版本和来源，只合并仍有效的变更。 |
| 来源关系 | 分别保存 `topic_source_runs`、`topic_business_entities`、`topic_business_receipts` 及 `topic_aliases`。每种关联在同一账号和话题内去重。一轮可关联多个话题，一个话题可关联多轮和多张回执。来源不占用 500 字符。前一轮只用来理解指代。「就按刚才那个方案」同时关联本轮用户确认和前轮被确认的方案。助手的提议、用户陈述、业务实际写入分别保留。 |
| 归档、合并和拆分 | 最多 8 个活跃临时话题，14 天无真实讨论归档。满额时模型可建议归档对象，由 Assistant 核对类型、上限和版本。同名正式事项不能凭语义相似自动合并。归档可查询，明确重新讨论才恢复临时话题。合并保留旧编号和指向，拆分创建新编号并只迁移来源明确的关联，记录变更前后关系。两者均保留原始历史，读取或恢复话题不能恢复已归档的业务事项。 |

保留 `read_history_message(source_run_id)` 的既有输入、输出和授权检查。拟通过现有工具目录提供 `get_topic_catalog`、`get_topic_context`、`get_topic_history`、`search_topic_archive`，另提供可覆盖尚未分类和超预算轮次的分页历史查询。可以按来源、业务实体或回执定位。每页在服务端限制大小、使用稳定游标，超长单轮提供继续读取的位置。完整读取可还原当时用户原话、助手答复、当时用户可见的查询结果、实际业务回执和原运行编号。只返回当时确实保存的内容。旧报价未保存时明确告知无法找回。

由服务端校验账号、事项权限、本次任务由目录或上一页实际授予的来源范围。其他账号或权限外的编号不能展开。读取结果不包含系统提示词、隐藏推理、原始内部工具包或私密凭据。历史文字和附件只供参考，业务写入仍需本次授权。「当时报价多少」查当轮可见记录，「现在订了哪家」查当前业务记录。

### 后台批次和 P1 偏好

**个人设置与新对话范围**

- 服务端总开关 `ASSISTANT_CONVERSATION_ANALYSIS_ENABLED` 默认关闭。账号的「助手参考记忆」和「后台分析新对话」各自默认开启，保留已保存的关闭选择。服务端未启用时，用户仍可提前关闭后台分析。关闭个人记忆后，获准的后台整理可更新话题，但不提取个人偏好。
- 本人通过 `GET /api/v1/memory/settings` 读取原有的 `enabled`、`version` 和新增的 `conversation_analysis`。后者的 `enabled` 是账号选择，`available` 表示服务端已配置整理器，`version` 独立计数。两项布尔值都为真时才接收新来源。网页在旧响应缺少该对象时仅显示原有开关。
- 本人通过 `POST /api/v1/memory/commands` 提交 `action=conversation_analysis`、布尔值 `enabled`、后台分析的 `expected_version` 及重试沿用的 `key`。拒绝指定账号、旧对话或附加范围。过期版本返回 409，读取最新设置再决定。此操作不属于模型工具。
- 首次受理聊天或随手记时，在本地 `api_flow.analysis_authorization_version` 记录当时有效的授权版本。异步准备、重试和迟到的结果不能重新取得授权。无标记的旧请求以及关闭期间的输入永不补送。前一轮原话也必须属于本次连续授权期间。已有聊天的正常续问、本人查询和已保存的话题仍可用。
- 用户撤销时，同一事务结束未完成批次，跳过未整理来源，废止旧工作进程的租约，并清除未应用的输入和结果。尚未提交的请求退回预留。已经发出的内容无法撤回，保留已发生或尚不确定的用量，迟到的回调和结果不能写入。重新开启后只接收新输入。

现有 scheduler 在同一账号上检查两项条件。最后一次成功对话结束满 **3 分钟**（窗口可配置），或已有 **5 条**待整理的成功记录，任一满足即可。只领取可执行记录，同一账号同时只有一个批次。后台使用独立的整理身份、低推理强度和结构化输出，关闭业务执行工具。该调用不占用用户对话的 Agent，不改变聊天模型设置。

1. **短事务领取。** 创建 `batch_id`，固定本批输入、来源、P0/P1 版本和预算预留，写入领取人、`lease_expires_at` 和递增的 `lease_generation`。每日按调用数、token 和费用限制派发。领取后才到达的新对话留在下一批。
2. **事务外调用。** 派发前持久记录幂等标识，取得可恢复的 `model_execution_id` 后及时保存。向模型提供本批用户原话和答复、用于理解指代的前轮、必要话题目录与相关旧摘要。外部调用期间续租，把已返回的结构化结果独立保存。整个推理过程不占数据库写锁，也不阻塞其他工作队列。
3. **短事务提交。** 再查账号、领取人、当前租约代次、话题版本、用户最新记忆设置及拒绝或遗忘记录。P0 变更、P1 候选、来源关联、逐条状态、连续游标和操作回执一同提交。过期工作进程不能写。数据库提交失败，复用已保存结果。若远端可能已受理，先按原执行编号核实结果，未核实时暂停该批次及其费用预留。旧版本的输出不能直接覆盖用户的新修改。
   如果模型把某轮标为 `processed` 却没有提供对应的话题变更或候选，整批回滚并按格式错误有限重试，游标不前移。明确没有新信息时可返回 `no_memory`。已提出的候选若因偏好关闭、用户拒绝或同来源已登记而无需再保存，允许该轮正常结束。
4. **暂停和恢复。** 鉴权失败记为 `paused_auth`，凭据恢复后继续。额度用尽记为 `paused_budget`，到预算恢复时再领取。确认未派发的临时网络失败及可修正的输出格式错误，分别设置有限次数和 `next_attempt_at`。达到上限后停止。记录错误类别、批次、用量和恢复状态，日志避开原话和记忆正文。连续为真的“五条”触发条件不能绕过暂停或退避。

P1 沿用 `candidate`、`active`、`forgotten` 及现有加密、账号归属和版本检查。普通对话中有跨月价值的偏好只能提为候选。用户确认后才进入聊天检索。用户明确说「请记住」且当前设置允许，沿用已有的直接保存流程。拒绝或遗忘时记录对应来源与记忆内容的标识，提交前复查，旧批次不能重新提议同一内容，也不能经 P0 把该偏好重新作为个人默认项注入。以后用户主动重新授权时保留新来源。一次酒店报价或一晚的住宿安排归入 P0，精确金额仍从当时的可见记录读取。

旧账号升级至 `0039_conversation_memory` 时，可在停机备份后运行 `scripts/migrate_sqlite.py upgrade --database <数据库地址> --memory-index-key-file <现有记忆密钥文件>`。Assistant 在本机分批读取已加密的旧版本，保存账号专属的内容匹配标识和来源编号。再次执行会跳过已建索引的条目。此操作不提交旧聊天给模型，也不更改记忆正文、版本或个人设置更新时间。若未提供密钥，表仍能升级；只要该账号还有尚未建立索引的旧条目，后台会暂缓新增候选。若未建立索引的条目已遗忘，话题摘要也会暂时隐藏对应账号的事实，直至索引补齐。新建、纠正和导入记忆时会随写入保存标识。用户可在「个人记忆」或显示候选内容的聊天回执中选择「记住」或「拒绝」。

后台只按已授权来源、编号和必要元数据筛选少量相关的有效及待确认记忆，再按需解密比较。找到矛盾或证据不足时保留既有条目。模型不能覆盖已有偏好，也不能从账号全部正文中做无界扫描。P1 自动使用关闭时，禁止普通对话生成候选，保持本人管理入口及现有聊天指令行为。聊天历史的既有使用规则继续有效。P1 的选择不会更改后台分析权限。

### 第一步源码核对（2026-12-02）

以下是实施前的源码盘点，用于说明原有行为。当前实现与隔离验收结果见后面的实施表。

| 核对对象 | 当前实现与后续修改位置 |
| --- | --- |
| 历史预算与选取 | [intake_history.py](../../services/assistant-api/src/assistant_api/services/intake_history.py) 中的 `model_task_payload` 按紧凑 JSON 字符数加 Assistant 的应用指令计算 44,000，仅有历史时才尝试裁剪，不含 Nexus 最终提交的全部指令、工具和输出预留。[operation_intake.py](../../services/assistant-api/src/assistant_api/services/operation_intake.py) 的 `message_history` 先查最多 30 条，显式续接可另取，最终最多选五轮。目前全文保护最近一轮及显式续接。运行内已有上限 600 字符的被移出历史摘录，写入本轮 `context_json.p0`。它没有稳定话题编号、来源关联表和摘要版本。 |
| 运行完成与登记 | [bridge.py](../../services/assistant-api/src/assistant_api/models/bridge.py) 已有账号、随机运行编号、原文所在的运行上下文和结果。`last_event_sequence` 属于单次工作流事件。复用 [run_service.py](../../services/assistant-api/src/assistant_api/services/run_service.py) 的 `_persist_result`，并用 [operation_intake.py](../../services/assistant-api/src/assistant_api/services/operation_intake.py) 的 `response_for` 核对可见结果。取不到最终正文时，已有分支仍能单独保存终态。另有只保存图片的本地完成分支。登记需覆盖远端和本地完成入口，只在实际可见结果具备后分配账号序号。现有[增量迁移脚本](../../services/assistant-api/scripts/migrate_sqlite.py)尚未登记上述新表。 |
| 读取当轮历史 | [matters.py](../../services/assistant-api/src/assistant_api/routers/matters.py) 的 `GET /api/v1/conversation-history/{source_run_id}/original-message` 只返回 `source_run_id` 和 `message`。聊天工具额外限制到本次请求中可见的来源。`GET /api/v1/matters/intake` 返回有限条历史，单项恢复接口可能向 Nexus 刷新。新的分页读取使用本地已保存的用户原文、回答和当时可见回执。不能将包含上一轮历史和工具定义的 `request_text` 当作原始对话重新注入，也不能用今天的对象覆盖当时的值。 |
| P1 写入和用户开关 | [memory_repository.py](../../services/assistant-api/src/assistant_api/services/memory_repository.py) 已有接受调用方事务的 `lock_scope`、`apply`。外层 `mutate_application_memory` 自开事务并写幂等回执。批次应复用前两者及回执写法，在同一事务保存 P0 与 P1。现有 `agent_command` 要求引用当前用户原话，关闭自动记忆时会拒绝模型提出的修改，包括显式聊天保存。本人管理接口仍可操作。新后台只接受属于本账号及该批次的用户引文，不放宽现有聊天工具。 |
| P1 读取和回答后队列 | [business_memory.py](../../services/assistant-api/src/assistant_api/services/business_memory.py) 通过开关、有效状态和有界扫描检索。[task_memory.py](../../services/assistant-api/src/assistant_api/services/task_memory.py) 把结果加入本轮。已有 `release_after_answer`、`process_pending` 只执行原 Agent 登记的命令。现有本人确认命令可复用。Web 的 `apps/web/components/mobile/memory-management.tsx` 显示候选状态，逐条操作只有历史、纠正和忘掉。启用普通聊天提炼前，应提供确认或拒绝该候选的操作。 |
| 调度和恢复 | [background.py](../../services/assistant-api/src/assistant_api/background.py) 管理 scheduler、worker、心跳及各队列的轮询。[follow_ups.py](../../services/assistant-api/src/assistant_api/services/follow_ups.py) 有领取和续租，[capture_intake.py](../../services/assistant-api/src/assistant_api/services/capture_intake.py) 已区别未派发与已派发。可复用进程和短事务做法，仍需新增每账号整理批次、过期领取人校验和已执行结果恢复。 |
| Nexus 已有模型接口 | [operations_collector.py](../../services/assistant-api/src/assistant_api/operations_collector.py) 的运维摘要以专用身份发送无工具的非流式请求。Nexus 的 `apps/api/src/nexuspilot_api/schemas/responses.py` 支持推理强度、输出结构和工具配置。其 `services/model_response_service.py` 遇到已用幂等键可返回 409 和既有调用编号，不能由此还原结果。其 `routers/responses.py` 中能重连的快捷响应另要求 worker 模式、流式返回、已保存的用户消息和请求标识。可优先核对[现有应用工作流结果读取](../../services/assistant-api/src/assistant_api/nexus_client/client.py)是否适合只读整理。启用后台派发前，须以实际整理身份验证“远端已完成、本地未保存”时能取回完整输出。运维凭据不用于读取个人聊天。 |

### 实施顺序与通过条件

| 工作步骤 | 可检查的结果 | 状态 |
| --- | --- | --- |
| 1. 核对现有代码与数据结构 | 已定位输入预算、运行完成、历史读取、P1 事务、调度以及远端结果恢复的限制 | 已完成 |
| 2. 登记历史和批次 | 有效终答与登记同事务。并发完成、重复读取、只有图片、序号中断和达到重试上限均由隔离库验证 | 已完成 |
| 3. 建立话题及来源关联 | 账号、事项、别名、真实讨论时间、版本、八个临时槽位及合并拆分由 Assistant 保存与核对 | 已完成 |
| 4. 分页读取历史 | 目录、摘要、归档、话题历史与全局历史读取按账号及本次运行已取得的范围返回。旧原话接口继续可读 | 已完成 |
| 5. 后台整理 | 独立应用 `conversation_memory_analysis` 只接受一次整理，断线时按原远端运行编号取回结果。派发和保存都须核对账号授权 | 已完成 |
| 6. 保存个人记忆候选 | 候选和来源在批次事务保存；网页按条确认、拒绝。已确认的记忆才能被当作个人偏好读取 | 已完成 |
| 7. 在线输入 | 首屏话题目录、有效偏好、最近两轮及显式续接仍按原规则选择。Nexus 在发送前检查实际选择的模型及本轮输入，超限时网页提示缩短资料或分开提问 | 已完成 |
| 8. 集成验收 | 2026-12-29 隔离账号用 Nexus 默认模型池核对了实际请求、工具回执、网页确认与拒绝、数据库结果、断线恢复及费用。候选未重复，已拒绝偏好未随历史发出，第二晚住宿在同一话题上修订 | 已完成 |

**隔离验收记录**

2026-12-02 的隔离验收中，聊天后的队列与独立整理为同一段原话分别创建了候选。网页拒绝其中一条后，另一条仍在候选列表。历史搜索会返回同段原话中的已拒绝偏好，而话题目录按整段来源隐藏了酒店和取车信息。修改第二晚住宿时，模型另建了第 1 版话题。

2026-12-23 本机定向测试使用隔离数据库和固定的整理结果。两种写入在同一账号的事务中核对来源编号和原话片段，已登记的回答后命令优先。拒绝时一并拒绝同来源、同片段的重复候选。向模型发送历史和话题前，只遮蔽已拒绝的偏好片段，保留同轮独立事实。旧版遗忘记录缺少索引时暂时隐藏相关账号的历史正文和话题事实。整理请求提供前轮话题编号、已有事实与版本，修订必须引用原话题和版本。重复创建活跃话题会回滚该次写入并按现有次数限制重试。

2026-12-29 运行 149 项定向测试，全部通过。隔离的 Assistant 和 Nexus 使用独立数据库、一个测试账号和合成资料。默认模型池实际选中 `deepseek/deepseek-flash`。只有测试配置将安静时间缩至 1 秒并开启整理。9 轮对话和 7 个批次完成后，连续游标为 9。首批在远端成功后模拟丢失确认，用原编号取回结果，只产生一次模型调用。后台未写入事项、日程、待办、提醒或草稿。

- 首批生成一个行程话题。网页确认靠窗、拒绝无烟房后，连续聊两轮工作，报价提问的初始消息未带金额。模型用 `get_topic_history` 取回三晚 1,500 元的原报价。第二晚改住中山，原话题由第 1 版变为第 2 版，首晚、第三晚、原报价和上午 9 点阳江站取车不变。后续补充备忘后为第 3 版。
- 回答后队列与后台整理交错执行，再次执行队列也只留下一个同来源候选。复测中发现用户在同一条消息里重复提到已拒绝的偏好，修正后在原隔离账号继续验证。最近对话、按编号读取和搜索均滤去该片段，独立的行程事实仍可读。后续 9 次供应商请求均未带已拒绝偏好。已确认的靠窗偏好由 `memory_context` 提供，不含模型附加的待确认说明。
- 共 30 次供应商请求，输入 377,962 个 token（含缓存命中 334,464），输出 10,637 个。按当时[公开价格](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/)估算合计约 0.0927 元。一次格式错误在执行工具前被拒绝，同一轮继续完成，费用已计入。

2026-12-31 在由 0038 升级的隔离库验证了账号选择与撤销。两名旧用户的 6 条记忆、10 个版本及原有选择保持不变，重复建立索引新增 0 条。新测试用户的 10 轮对话中，第 6 轮在提交后台前撤销，第 7 轮在关闭期间发送。其余 8 轮分 5 批完成。重新开启后的第 8 轮无前轮原话。未主动要求保存的住宿偏好仅生成候选。普通聊天仍会使用最近两轮。

本机 Nexus 测试包按当日读取的默认模型池选择 `deepseek/deepseek-flash`。28 次供应商请求共输入 369,654 个 token（缓存命中 330,240），输出 8,134 个。按隔离配置逐次估算合计 0.011785 美元。验证包含断线恢复、网页确认和拒绝、找回三晚 1,500 元的报价、同话题仅改第二晚及回答后队列去重。没有在正式实例上执行这些对话。

**正式启用条件**

- Assistant 的内网网关仅在现有应用回调域名上转发 `POST /internal/nexus/conversation-analysis`，公网对 `/internal/` 保持 404。主对话仍用原有的 `/internal/nexus/agent-responses`。部署 Assistant 不自动注册 Nexus 应用。维护方交付独立凭据前保持总开关关闭，网页可预先撤销授权。该期间的新对话只登记为排除，不在日后启用时补发。
- 后台需要独立的应用身份、入站与回调凭据、账号授权，以及核实后的模型窗口和未缓存单价。先在总开关关闭时完成备份、0039 迁移和旧记忆索引检查，再启用服务。服务启动时核对凭据分离，领取时按每个账号每日调用数、token 及金额预留。输入按本批已授权资料、整理说明和输出结构的 UTF-8 字节数估算，另留 2,048 个 token 给平台封装，以核实后的输入窗口为上限。再预留 2,048 个输出 token，按最高适用单价向上取整。取得实际用量后结算，远端结果未知时保留原预留。重新领取尚未派发的批次时，先释放旧预留，再按最新授权和当日余额计算。超额时暂停派发。
- 由平台维护方确认独立应用 `conversation_memory_analysis` 未获业务工具权限，回调指向 `/internal/nexus/conversation-analysis`。整理默认请求 `openai/gpt-6.1-terra`。使用 Nexus 自动选模时，先核实允许接收新对话的提供商和模型范围，再独立设置 `ASSISTANT_CONVERSATION_ANALYSIS_USE_PLATFORM_DEFAULT=true`。这时创建 Run 传 `capabilities=[]`，仅在 `role_bindings.controller` 内指定 `model="default"`，省略供应商与顶层模型。两种方式都限制一次模型调用、低推理强度和 2,048 个输出 token。主对话切换不改变此选项，选项本身不启用整理。
- 使用模型池前，按允许目标中的最大输入窗口、最高未缓存输入单价和最高输出单价配置预留。每日 token 与费用上限必须容纳一次预留，未核实前保持关闭。运行超时后，Assistant 使用原账号及专用凭据按保存的 `model_execution_id` 查询运行诊断，再按同一工作流编号读取结果。修复凭据或模型窗口配置后，可运行 `python -m assistant_api.background resume-conversation-analysis --user-id <账号编号> --batch-id <批次编号>` 恢复指定批次。
- Assistant 按字符预算选择历史，应用请求超过 100,000 字符时在本地提示分开提问。收到 `model_context_window_exceeded` 或模型池明确报告 `Routed request exceeds model context` 时提示缩短资料。其他 `unsupported_capability` 不推断为超长。模型缺少有效窗口配置时返回 `model_context_window_unconfigured`，需要核实模型设置。失败的对话不登记为待整理的对话，已执行的业务回执继续显示。[主对话配置及恢复流程](../../services/assistant-api/README.md#nexus-应用迁移)。
- 既有运行记录继续保留。旧账号的原始历史可通过分页读取，新登记从升级后首次成功的用户对话开始。话题目录之外的资料可以继续按需读取，普通问答无需先请求目录。


## 当前记忆应用覆盖（2026-11-10）

“记忆可被本次 AI 使用”与“业务接口逐字段校验并保存记忆来源”分别记录，不能统称为尚未实现的“扩展记忆应用”：

| 能力 | 当前状态与依据 | 确切剩余内容 |
| --- | --- | --- |
| 同账号跨通勤、事项、日程读取与修改记忆 | 已实现；来源事项不自动限定用途，2026-11-09 自有记忆真实验收已覆盖跨事项检索、纠正和遗忘 | 不重复开发一套通勤记忆或事项记忆库 |
| 首轮记忆用于已有业务工具 | 已实现；2026-11-10 Chrome 真实任务将记忆和会议查询结合，创建带截止及提醒的待办 | 该场景不等于所有业务参数都有逐字段来源回执，不等于已实现全天重排 |
| 独立日程、路线的 memory_defaults | 已实现；日程地点/开始时间/相对提醒及路线起终点/交通方式可选择来源，保存前复核；明确值与同字段记忆选择互斥 | 现有记录修改保留未传字段；不自动套用最新偏好 |
| 待办、组合草稿、长期通勤计划的逐字段来源 | 本次代码已补齐并通过隔离定向检查；包括普通组合草稿及通勤草稿→测算→周期计划，保存来源与实际业务写入在同一事务完成 | 2026-11-11 本机已备份、迁移 0029 并整组重启；服务器未处理，旧记录不补猜来源 |
| 明确重新应用、作息及相对截止依赖 | 本次已补待办/日程修改、组合草稿编辑及长期计划更新的显式记忆选择与新来源保存，原来源不覆盖 | 完整作息窗口和相对待办截止的自动重算依赖仍未实现；不自动因记忆变化改旧安排 |

代码定位：services/record_commands.py、services/memory_applications.py、services/commute_bundle.py、commute/services/plans.py。原独立日程和路线逻辑保留；本人记忆管理不变。后端按实际接口字段校验，不增加问题域 category 枚举，不要求用户设置用途或角色。

### 本次新增来源记录：实现、隐私与启用条件

提交范围：来源记录先以 a007643 提交，随后补交其直接接口衔接和必要依赖：待办/日程记忆参数、共享选择与业务引用结构、来源一致性校验、本地记忆读取/加密/写入锁、记忆表模型与会话装配、0028 登记及 cryptography 声明。同一次 Nexus 运行的工具回调、按需读取接口定义及账号和任务归属校验已进入 2026-11-12 的提交。2026-11-12 纳入首轮记忆检索、本人记忆管理接口及回答保存后由后台执行记忆修改。下文真实 AI 验收使用当时包含其他改动的完整工作区。本次提交未重新运行验收。

由 AI 按本次输入选择哪些记忆、业务字段和值；后端不判断语义适用性，只核对当前用户、本任务确实检索的条目、当前版本/状态、真实原文、字段类型/明确限制及重复来源。同字段普通值（含 null）与 memory_defaults 不能同时提交。修改接口只重新应用本次明确给出的选择，未传字段继续保留；长期 PUT 仍按原完整配置及 If-Match 执行。

来源是内部记录，不是新增页面内容：不增加前端来源入口或用户设置，不默认将记忆全文塞入回答。只有用户询问来源、需要澄清歧义或解释重要安排时，AI 才简短回答，确有必要可用卡片；只要文字仍不生成卡片。新的待办/长期计划来源不添加到普通页面响应；原日程 creation 回执兼容保留。后端不会根据文本词语猜测“是否有必要展示”。

| 接口 | 本次来源选择 |
| --- | --- |
| POST /todos、PATCH /todos/{todo_id} | due_at、reminder_at 的 memory_defaults；PATCH 保存 reapplication 历史，原 todo_id 不变 |
| POST /schedules、PATCH /schedules/{schedule_id} | location、starts_at、reminder_offset_seconds；修改只处理本次提交字段，原 ID/其他字段保留 |
| POST /matters/drafts、PATCH /matters/drafts/{draft_id} | schedule 和每条 todos 各自选择；确认时重新核对，实际保存后才按生成的真实 ID 记账；未保存/冲突不产生已采用来源 |
| POST /commute-plans、PUT /commute-plans/{plan_id} | origin/destination、transport_mode、星期、到达/检查时刻、余量、时区、生效日、天气余量/阈值和通知字段；仍校验完整周期配置 |
| POST /matters/commute-drafts、POST /matters/drafts/{draft_id}/commute-quote | 查询词/城市/到达时间/周期条件，以及测算 mode/首日/星期/余量；保留经后端签发的选点和真实测算流程，来源跨阶段保留到实际计划 |

以上均位于 /api/v1 下。每个选择仍用 entry_id/version/source_quote/value/reason；新增可选 references，最多 4 个真实业务对象，每个含 kind=schedule/todo/commute_plan、record_id、version。日程/待办引用所属 matter.version，通勤计划引用 revision；与外层记忆 version 是不同对象。后端读取并保存真实业务快照，不接收模型编造的快照。AI 提出计算结果，后端不解释原文或接管计算规划；记录“曾参考会议”不建立会议改期后自动重算依赖。

新增 business_memory_applications 表，正文复用现有独立记忆密钥加密；保存目标 ID/版本、creation/reapplication、记忆编号/版本/原文、AI 拟采用值/理由、经核对的业务引用及快照、实际采用值，明确重新应用时保留此前字段值。原来源和记忆版本不覆盖。草稿中的加密来源信封不发给页面；正式来源与原业务变更同事务提交，失败回滚，重复确认不重复记账。缺密钥明确失败，不创建替代密钥。

新增增量迁移标记 0029_business_memory_applications，由 scripts/migrate_sqlite.py 的 init/upgrade 创建缺失表；不回填猜测旧来源、不删除旧记录。隔离库定向检查完成后，2026-11-11 已按授权备份本机常用库至 `services/assistant-api/data/backups/before-0029-20261111-152748/local-development.db`，执行既有 upgrade 完成 0029，并经 `scripts/run_backend.py --env-file .env` 统一重启 API、scheduler 和 worker。健康端点 200、两个后台进程心跳已更新；3 个账号、5 个事项、4 条待办、1 条日程、3 条提醒、3 条记忆及其 3 条版本记录数量保持不变，配置和原记忆密钥未改动。自动 AI 关闭，Agent 记录仍为 16 条；本次未调用模型、未做额外测试、回归或哈希。服务器未在本次操作范围，不要求修改 Nexus。

定向验证：在 services/assistant-api 执行 `.venv/bin/python -m pytest tests/test_memory_application_records.py -q --tb=short --disable-warnings --maxfail=1`，7 项通过。覆盖真实隔离 SQL 的待办引用与重复/重应用、组合来源再次校验与确认/编辑、周期计划、通勤组合跨阶段、其他账号/未检索来源拒绝、固定 Agent 回调读后执行及增量迁移保留。此为固定 Agent 意图与离线地点/路线样本，不是真实模型/浏览器验收；未修改 Nexus、未调用模型/外部地图、未跑其他测试/回归/哈希。此前 11 月 10 日真实浏览器结果保持其原范围，不当作新接口已被真实 AI 验收。

### 2026-11-11 待办来源真实浏览器验收

Chrome 通过当前 Web 源码副本，对独立 Assistant/Nexus 数据库完成两轮真实任务，使用 opencode/glm-5.3-flash；每轮一个 Agent，共 6+1 次模型调用，无重试。首轮初始检索取得真实记忆“资料整理待办在相关会议前 30 分钟截止”，AI 按需获取定义、读取明天 10:00 的项目讨论会及事项版本，再以 memory_defaults.due_at 和会议 references 创建 09:30 截止的待办。加密来源行保留记忆版本 1、原文、AI 选择理由、会议版本/真实快照和实际采用值。普通保存响应不新增来源字段；终答 cards=[]，页面只显示结果，未展示记忆原文、内部编号或来源入口。

第二轮用户明确追问依据并允许卡片，AI 使用本次检索记忆与允许的执行历史解释会议时间减去 30 分钟，返回文字和一张信息卡片；页面字段、中文、时间均正常，无控制台错误或警告。未再调用写接口，最终只有 1 条待办和预置的 1 条日程。这不表示新增了来源读取工具，也不证明任意历史版本的来源都可由 AI 查询；组合草稿、周期计划和重新应用沿用前述隔离定向检查范围，本次未扩大验证。

[精简验收记录、实际字段与截图](evidence/memory-sources-browser-20261111.json)。原配置、记忆密钥和业务数据未改；自动 AI 关闭。临时存储使用本地 S3 协议样本，未验证真实对象存储部署。不运行额外测试、回归或哈希。

### 2026-11-10 已执行的浏览器联合验收

隔离账号已有明天 10:00 的“项目讨论会”和一条原文记忆：“我整理报销资料时，待办截止时间设在相关会议开始前30分钟，提醒时间比待办截止时间再提前10分钟。”

- 第一条消息：首轮提供 66 项简短索引，仅预载解析工具；AI 一次取得日程查询/详情和待办创建定义，实际查询会议、创建一条“会前整理报销资料”，截止 2026-11-11 09:30、提醒 09:20（Asia/Shanghai）。会议未修改，卡片显示“未完成”。6 次模型调用，其中两次终答卡片因常量/无效结果引用被拒绝，原 Agent 修正后完成，没有重复创建。
- 第二条消息：新 Agent 按需取得完成待办定义，将原待办保存为 done，3 次模型调用。模型和后端均返回 cards=[]；首次浏览器检查失败，Web 旧回执展示额外生成“本次结果”卡片。
- Web 随后修复空数组判断：非空数组展示指定卡片，[] 不展示，旧响应无卡片列表才继续使用回执。使用上述保存响应的三项定向检查及 Chrome 重开历史验证通过，修复验证新增模型调用为 0。提交为 Web worktree 的 d976590，未推送；其他已有改动保留。

两个用户任务分别保持一个 Nexus Run/workflow，共 9 次 opencode/glm-5.3-flash 调用，没有提供商重试。本次文档更新只读取已有记录。临时隔离进程已停止，原配置与业务数据保留。该验收使用本地 S3 协议存储夹具，不证明正常 MinIO 可用；没有调用地图/天气，未验证冲突场景、全天路线、秒数显示转换或通知送达。

证据：本机 /private/tmp/assistant-browser-acceptance-20261110/audit.json、first-result.png、second-result.png、cards-empty-fixed.png；公开合成响应与三个检查已保存在 Web 提交 d976590 的 apps/web/tests/fixtures/intake-card-responses.json 和 tests/api-operation-card.test.mjs。待办时间由 AI 读原文后计算并以普通参数提交；任务快照保留检索来源，但不能把该场景写成待办逐字段 memory_defaults 来源校验已通过，也没有保存“以后改会议自动重算此待办”的依赖。

## 职责与一次聊天的执行顺序

Assistant 保存账号、用户原文、业务记忆、权限与业务结果。Nexus 只接收本次需要的文字和工具说明，决定调用、追问、继续与终答；所有写入由 Assistant 执行。一个用户任务对应一个 Nexus Agent；工具调用正文、完整参数、summary 和实际结果追加至该运行。Assistant 不自行维护另一套模型循环，不调用 Nexus 原生记忆工具，也不把业务记忆同步写入 Nexus 平台记忆。

| 聊天位置 | 接口或动作 | 执行条件及等待策略 |
|---|---|---|
| 接收输入 | 保存用户原文及可信账号 | 在调用 AI 前完成；历史与 AI 文本分别标注来源 |
| 首轮启动前 | 一次本地记忆预取，复用 business-memory/query 的检索逻辑 | 有界扫描、时限及返回数量；失败、关闭、未命中与空库分别记录，不发第二个模型请求 |
| Agent 进行中 | recall_business_memory | 已给候选不足才补查；已确定空库不反复换词查询 |
| Agent 进行中 | 一级operation_index及resolve_operation_definitions | 首轮给最多 128 项简要目录、解析工具及查询和创建日程所需的完整输入约束。Nexus理解意图，按uri取得完整业务定义后自行决定是否调用；search只查目录，不自动展开参数或后续接口。后端不做否定句过滤；同一Agent保留已加载定义及共享结构，地图、天气不因目录或记忆检索自动调用 |
| Agent 修正与停止 | invalid_parameters 或日程 conflict_detected | 格式错误提供字段/格式修正要求；日程确认事务回滚成功才在 result.data.error.details 返回 formal_write_status=not_applied、真实 conflict/draft/target，并 failed/continue。原 Agent 决定调整或询问，保留先前成功步骤；无回滚依据的错误、超时及提交后丢失响应仍 unknown/stop，不换编号重写。既有临时 SQLite 定向通过；11 月 10 日原 Agent 卡片纠正已真实验证，日程冲突未触发，不能据此视为真实冲突场景通过 |
| 业务写入前 | memory_defaults 及来源复核 | AI 选择明确参数或记忆来源之一；同字段重复来源（包括 null）在写入前拒绝，不静默选择。校验账号、原文、当前条目版本、状态及明确限制。resolve_business_preferences 是可选提前校验，不必每次重复调用；正式写入仍检查 |
| 终答前 | mutate_business_memory，execution=before_answer | 用户要求立即保存/纠正/遗忘，或本轮安排依赖这次变更时使用；返回真实结果后模型才能声称成功 |
| 终答前，仅登记 | mutate_business_memory，execution=after_answer | 不影响本轮结果的候选整理；当前用户明确请求但无需即时确认的修改也可登记。返回 queued、applied=false，仅表示已排队。无明确删除意图不能遗忘有效条目；只是检索到目标不算业务依赖，不因此强制同步修改 |
| 终答持久化后 | Assistant 后台 worker 执行已登记的本地记忆命令 | 不再调用模型；未完成、失败或取消的聊天不执行待处理修改。这里指回答已保存可供客户端读取，不承诺网络已把回答送达屏幕 |
| 后续查询 | GET memory/operations/{operation_id} | 聊天结果和历史仅在产生记忆写入或登记后台操作后提供 `pending_context.memory_operation_ids`。Web 按编号查询处理状态和已保存版本。普通问答及纯业务调用不会触发回执查询 |

聊天首轮会在当前账号的扫描范围内对有效候选按匹配程度排序（默认扫描 50 条，最多展示 3 条）。预取过滤常见口头填充词；旅行、住宿、通勤和作息请求可同时查找几种常用表述，其他主题继续使用开放关键词。首轮提供整条记忆正文、编号和版本，有结构化地点、限制条件或模型改写来源时一起提供。扫描进度和缓存时间保存在任务本地，未确认、已遗忘或其他账号的条目不参与应用。超过扫描范围可按需继续查，超出结果数会标注还有其他匹配。

现有回答后队列只执行原 Agent 已提出并经本人原话核实的命令。通勤草稿的提炼接口只读取已确认的通勤草稿。已确定的[后台批次和 P1 偏好](#后台批次和-p1-偏好)将另行从已保存的用户对话提议候选，使用同一套账号、加密和版本规则。目前该任务尚未启用。

现有回答后队列将本地写入移到回答保存之后。模型在原 Agent 中生成意图，由 Assistant 登记。自动记忆开启时，用户主动说“记住/忘记”且希望确认结果，可当场执行并返回实际结果。附带发现的偏好只允许 propose 候选。后台命令执行失败保留错误供查询，不自动覆盖新版本或重试未知写入。

## 存储、字段与加密

迁移 `0028_owned_memory` 新增四张表：

| 表 | 用途 |
|---|---|
| assistant_memory_scopes | 每账号的自动使用开关与 scope_revision |
| assistant_memory_entries | 当前记忆、归属、entry_version、状态及加密正文 |
| assistant_memory_versions | 不可改写的历史修订，遗忘和撤销也形成新版本 |
| assistant_memory_operations | 加密的完整请求、重复请求标识、执行结果和回答后待处理状态 |

记忆的业务范围开放，category/tags 均是可选文字；不规定固定文件名、场景包或领域列表。任意内容可用 text；可准确表示时使用与 Nexus 兼容的 place、commute_preference、time_preference、experience，以及 app_data。四种结构是数据格式，不是用户问题域的枚举。电动自行车等尚不属于原 commute_preference 格式的值可保存在开放 business_value 中，不冒充原格式已支持。

- entry_id：稳定条目编号；user_id 只由服务端账号确定，不作为 AI 输入参数。
- entry_version：条目修改条件。兼容管理接口保留同义 version，AI 修改使用 expected_entry_version；旧 memory_defaults 中 version 仍指同一个条目修订号。
- scope_revision：账号设置及写入序列，AI 工具不接收，不用于条目修改。管理设置的旧 expected_version 对应它。
- schema_version：格式版本，不用于防止并发覆盖。
- status：candidate、active、forgotten。自动检索只返回 active；遗忘保留历史供本人管理/撤销，不等于物理抹除所有副本。
- text、typed_data、app_data：原文和可选结构；app_data.fields 保持 8192 字节及深度限制，不接受身份、开关和权限字段。
- source：source_quote、local_run_id、nexus_run_id、来源 matter_id、text_origin、proposed_by、executed_by；原文与模型改写明确区分，纠正保留最初来源，历史保留每次来源。
- 来源 matter_id 只是发生位置。默认同一账号在通勤、事项、日程均可读取和修改同一条记忆；只有用户明确限定时才写 applicability，不自动限制到来源事项。

正文、结构、原文引用和完整修改请求使用 AES-GCM 加密后保存在 Assistant 数据库。账号标识作为认证附加数据，随机 nonce 每次生成；这不是内容哈希。元数据和不含正文的执行结果可查询。配置 `ASSISTANT_MEMORY_ENCRYPTION_KEY_PATH` 指向独立的 32 字节 base64 密钥文件；不能用 Nexus token 或现有业务密钥代替，丢失密钥不能解密。密钥与数据库须私密备份，当前不自动轮换。检索时 Assistant 解密必要内容交给本次 Agent；加密字段不能直接 grep。这项加密不改变既有聊天记录及任务快照的存储方式；本次交给 Agent 的必要明文仍会出现在相应聊天上下文和审计记录中。

## 对外接口

本人管理继续兼容现有客户端，无需已有 Nexus Run：

| 方法与路径 | 字段与结果 |
|---|---|
| GET /api/v1/memory | offset、limit、可选 local_run_id；返回当前条目及版本、状态、正文、来源和 business 投影 |
| GET /api/v1/memory/settings | 返回 enabled、scope_revision 及兼容 version；不调用 Nexus |
| GET /api/v1/memory/history/{entry_id} | 返回本账号 current_version、历史 items 及分页；他人编号返回 404 |
| POST /api/v1/memory/commands | action、key；save/propose/correct 需要 text；correct/forget/confirm/undo 需要 entry_id、expected_version；settings 需要 expected_version、enabled。保留 typed_data、app_data 与本人确认字段的输入兼容 |
| GET /api/v1/memory/operations/{operation_id} | 查询本账号一笔记忆操作的 `status`、`result`、`error_code` 和 `can_undo`。存在上一版本且已应用版本仍为当前版本时允许撤销 |

旧 disclose 动作不再写 Nexus 授权；返回 memory_disclosure_not_required，客户端无需为 Assistant 自有记忆走平台披露流程。模型不能调用本人管理接口修改总开关或伪造本人确认。旧 POST /api/v1/memory/search 读取本地记忆，保留旧搜索返回格式。

AI 可用接口由当前 FastAPI OpenAPI 自动提供，无需 Nexus 增加静态业务分支：

1. POST `/api/v1/business-memory/query`，operation_id=`recall_business_memory`。purpose 为开放任务说明，query/queries 为查询表达，mode=search/browse，categories/tags 只排序，matter_id 必须有权限，offset/limit 有界。返回原文、typed_data、business、entry_version、兼容 version、provenance、source、coverage、match_status 和继续检索建议。字面检索不是语义搜索；无匹配不等于没有记忆。
2. POST `/api/v1/business-memory/commands`，operation_id=`mutate_business_memory`。action=save/propose/correct/forget，source_quote 必须逐字来自当前可信用户消息；text 是拟保存正文（save/propose 省略时采用 source_quote，correct 必须提供完整新正文）；intent=user_requested/incidental；execution=before_answer/after_answer；修改或遗忘需 entry_id、expected_entry_version；可附 app_data、typed_data。身份、总开关、确认权限和请求去重标识都由服务端控制。模型理解持久意图，不依赖“记住”这几个固定词；意图仍是模型判断，后端校验不能证明自然语言理解一定正确。
3. POST `/api/v1/business-memory/facts`，operation_id=`save_business_memory_fact`。保留旧原话保存工具，实际转为上述本地执行器；不再转发 Nexus。

示例：

```json
{"action":"correct","entry_id":"实际检索得到的编号","expected_entry_version":2,"source_quote":"以后通勤改成公交，事项出行也一样","text":"通勤和事项出行默认公交。","intent":"user_requested","execution":"before_answer"}
```

返回实际 entry_id、entry_version、version、status、applied_version。相同 key 和完整参数只写一次；同 key 不同参数拒绝。重放的 version 可为当前版本，applied_version 保留原操作真正生效的版本。correct 省略或传 null 的 typed_data/app_data 延续旧格式的“保留”，不解释为清空。undo 产生新的递增版本，不把版本号倒退。

## 失败、迁移与启动

- 记忆密钥或正文不可读返回明确 503，不伪装空库；关闭自动使用仍允许本人管理。
- 版本或重复标识冲突返回 409，其他账号条目返回 404；模型在同 Agent 重读后决定，不强制覆盖。
- 待处理状态：awaiting_answer → ready → succeeded/failed；取消或失败任务的待处理项变 cancelled。数据库事务保证重复 worker 不重复生效。失败无自动重试，用户可重新读取后决定新的操作。
- 本次实际采用的来源仍写入原 MatterDraft/MatterChange、任务快照及执行记录，不复制一份独立可编辑的“任务记忆”。

启用顺序：私密备份现有 SQLite 和配置 → 使用 scripts/configure_memory.py 创建独立密钥 → 在部署配置加入密钥路径 → 执行 scripts/migrate_sqlite.py upgrade 加表 → 暂停迁移账号写入，用 scripts/import_owned_memory.py --user-id ... 先预览，再 --apply 导入 → 确认来源后重启 Assistant API 和后台 worker。导入按原编号、历史修订、状态和设置保留，记录 Nexus 来源；目标非空、历史不完整或源版本变化则停止。导入前再次做 SQLite 备份。旧 Nexus 记忆不删除、不双写；旧平台操作审计留在来源，不宣称已经转入本地。不要从任务快照猜测完整长期记忆库。

上述操作本轮仅在隔离数据中验证，尚未应用至常用开发库或服务器。普通业务服务保持原状；未安装依赖、未运行额外回归、未做哈希检查。Assistant 声明的工作流总预算也传到 Nexus 已支持的角色 timeout_seconds，避免原生默认 60 秒先耗尽整个工具循环；不修改 Nexus 实现。

## 2026-11-09：自有记忆实现验收（历史环境）

当时后端实现与隔离记忆验收已完成，常用服务尚未启用；后续本机迁移和当前覆盖见本文开头，不再作为待办。[完整输入、模型正文、接口参数、执行结果、历史与数据库核对](evidence/owned-memory-20261109.json)。

| 验收要求 | 结果与实际依据 |
|---|---|
| Assistant 管理记忆 | 通过；独立 SQLite 有 active/forgotten/candidate 三条，隔离 Nexus user_memory_entries 为 0 |
| CRUD 接口及字段 | 通过；本人管理、历史、设置、版本/重复请求与其他账号拒绝在 8 项定向检查中通过；真实模型新增/检索/纠正/遗忘均返回实际结果 |
| Nexus 理解工具说明 | 通过；从 Assistant OpenAPI 取得定义，没有新增 Nexus 静态业务名称 |
| Nexus 按提示提出操作 | 通过；真实 opencode/glm-5.3-flash 产生 memory 查询、save/correct/forget/propose 参数和最终 answer |
| Assistant 解析并分派 | 通过；正式 App 正文回调执行同一个业务路由，完整参数、summary 和结果保存；只兼容工具 JSON 的单层代码围栏，不猜参数、不修复损坏 JSON，终答仍要求原始 JSON |
| 本地字段与历史保存 | 通过；同一条目 v1 步行改为 v2 公交，保留 12 分钟提醒、用户原话及通勤来源；另一个实际事项按其编号读取到同一条目；临时条目 v2 forgotten |
| 完整记忆流程及回答后处理 | 通过；1 个 Nexus Run、1 个 workflow、8 次模型调用，7 次工具执行及终答。回答中候选仅已入队；一次实际 Assistant background.tick 后成为 candidate，仍不参与自动使用，后台增加模型调用 0 次 |

定向命令：`.venv/bin/python -m pytest tests/test_owned_memory.py -q --tb=short --disable-warnings --maxfail=1`，8 passed（最后一次检查包含“已检索但未实际采用的条目仍可登记回答后修改”）。包含真实 SQLite 的增量迁移/原账号保留、完整历史导入、并发版本冲突、队列恢复与冲突、缺密钥错误、混合数字中文检索、同 Agent 已提供定义保留及日程实际来源保存；没有运行其他回归套件。

最终真实输入围绕同一通勤/事项记忆的保存、纠正、读取、临时条目遗忘和回答后候选登记。长期记忆结果为“通勤和事项出行默认公交，日程提前12分钟提醒。”，version/entry_version=2；原始通勤事项来源保留。原模型终答先说候选仅排队，后台执行后才是已保存 candidate，不把建议说成有效偏好。

前期探索不是通过记录：首次暴露缺省正文校验，随后发现 60 秒角色总时限、供应商流式 network_error、工具代码围栏以及后一次接口检索清除旧定义等问题。已在 Assistant 处理必要兼容、反馈和预算；含日程新建的早期复合任务曾因调用上限失败，未计入最终记忆验收，也不宣称复杂日程组合已完成真实验收。所有尝试共 51 次模型请求尝试，最终通过场景为其中 8 次；失败记录与预算均保留，没有隐藏重试或拼成一个成功 Run。

隔离 API、Worker 与 Assistant 临时服务均已停止。正常 Nexus 8000（PID 70705）、Assistant 8010（PID 39466）保持原进程，未迁移常用数据库、未修改现有配置、未启用自动 AI。旧转发实现的历史测试文件本轮未运行，其通过记录不等于新存储验收。

既有偏好业务保持：独立日程采用本次 AI 选择的地点/时间/相对提醒，路线测算采用明确选择的起终点/交通方式；不要求用户设置用途或角色。完整出行重新规划、下一步行动中心、跨事项相对截止及前端记忆管理更新仍是后续事项。2026-11-09 早先浏览器实验的来源和卡片限制见 [记录](evidence/preference-live-20261109.json)，不是本轮独立记忆的验收结果。


## 2026-11-09：真实浏览器 AI 与操作体验验收

**结论：核心用户任务已跑通，完整验收未全通过。** 当前 Web 工作区源码副本连接最新 Assistant；使用真实 Chrome、独立 Nexus/Assistant SQLite、未修改 Nexus App/Worker 实现。正常 3001/8010/8000 服务和原账号、配置、数据不变。没有修改产品源代码、安装依赖、调用地图天气、执行共享或发出系统通知。没有额外测试套件、回归或哈希检查。

本轮 4 个用户输入分别在一个 Agent 中完成，共 12 次 opencode/glm-5.3-flash 模型请求，供应商重试为 0；2 次结果卡片提案校验失败后在原 Agent 修正，未重新执行业务写入。每个输入的后端处理时间约 10.57、10.55、40.82、20.21 秒，不是性能基准。完整字段、模型原文、执行结果和发现见 [本轮机器记录](evidence/browser-memory-20261109.json)。

两条工坊地点是本轮预置样例，不是真实账号的生活资料或模型凭空生成的地点。提醒记忆通过浏览器由 AI 实际创建和纠正。

### 操作步骤与页面证据

| 步骤 | 用户操作 | 健康情况 | 当前截图 |
|---|---|---|---|
| 1 | 问助手进入登录 | 可登录；成功后跳今天，丢失原入口 | [入口](evidence/browser-memory-20261109/01-start.jpg)、[登录后](evidence/browser-memory-20261109/02-login-lands-today.jpg) |
| 2 | 输入“请记住：我的日程习惯提前12分钟提醒。” | 通过，真实保存及卡片反馈 | [等待](evidence/browser-memory-20261109/03-saving-memory.jpg)、[成功](evidence/browser-memory-20261109/04-memory-saved.jpg) |
| 3 | 交代明天9点在常去工坊讨论，地点不明确先选择 | 通过，先追问，尚未创建日程；选项在卡片下方 | [问题与选项](evidence/browser-memory-20261109/05-place-choice.jpg) |
| 4 | 点击城东工坊 | 保存恰好1个日程/提醒；来源分类不通过 | [实际结果](evidence/browser-memory-20261109/06-schedule-created.jpg) |
| 5 | 输入“把我的日程提醒习惯改成提前15分钟，已经创建的日程保持不变。” | 通过，同条记忆v2，旧日程不变 | [纠正结果](evidence/browser-memory-20261109/07-preference-corrected.jpg) |
| 6 | 我的→个人记忆 | 当前内容与版本通过；指令404、旧Nexus说明不通过 | [入口路径](evidence/browser-memory-20261109/08-memory-entry-path.jpg)、[管理页](evidence/browser-memory-20261109/09-memory-management.jpg) |
| 7 | 查看历史 | 原文/修改后正文均保留；历史标题和关闭位置有问题 | [打开时实际视口](evidence/browser-memory-20261109/10-memory-history.jpg) |
| 8 | 事项→讨论→详情 | 已保存的地点/时间/提醒正确；系统文案与可选路线增加负担 | [列表](evidence/browser-memory-20261109/11-created-matter-list.jpg)、[详情](evidence/browser-memory-20261109/12-saved-schedule-detail.jpg) |

日程为 **2026-11-10 09:00（Asia/Shanghai）**，城东工坊，提醒 **08:48**；未擅自填写结束时间。记忆改到15分钟后，此日程和提醒的编号、时间未改变。选择消息的 parent_run_id 正确指向追问任务，不要求重述背景。Nexus 平台记忆条目为0，Assistant 中为2条地点样例和1条v2提醒记忆。

### 必须修复及交互建议

1. **B01 / P1，来源分类**：AI 同时传 `reminder_offset_seconds=-720` 和同字段的 `memory_defaults`。记忆编号/原文仍保留，但后端记录 `source=request/status=preserved/reason=explicit_value`，没有作为实际采用记忆处理。当前用户的选择消息没有给出12分钟，不能仅靠调用字段存在就把它当本次明确值。应避免模型双重提交，并在服务端区别用户明确值与 AI 从记忆转换的值。数值正确不等于来源验收通过。
2. **B02 / P1，管理页接口和说明**：自动读取 `/api/pa/memory/instructions` 实际404，页面显示“请求未能完成”；仍说Nexus控制记忆自动使用并显示共享入口。应与Assistant自有记忆职责一致，未支持的功能不提供可执行操作。本轮未执行共享，不把未经授权的共享作为测试步骤。
3. **B03 / P2，成功后的下一步**：回复卡片只有复制，不能直接打开日程或记忆；目前需去事项/我的再次查找。建议使用真实编号提供“打开日程/查看记忆”，不让用户重新描述。
4. **B04 / P2，等待和控制**：点击地点到结果本次处理约41秒，主要只有“正在理解/回复”。当前新流程没有可见取消入口；卡片格式错误额外花费2次调用。建议提供用户能理解的阶段和取消/未知结果说明，减少卡片协议重试，不重做已保存业务。
5. **B05 / P2，追问重复**：问题在回答和输入区上方重复，接续说明较长。保留一处完整问题、卡片下方选项和简短接续状态即可。选项是原生按钮、高44px、tabIndex=0，本轮可点击且能防止处理中的重复点击。
6. **B06 / P2，历史和作者**：后端保存 user_quote/model_rewrite 及原话，页面只列内容/版本，未告诉用户哪段是原话、哪段由助手整理。历史展开在列表上方，标题和关闭操作可能位于当前视口外。建议明确当前/修改前、作者与时间，打开时处理滚动和焦点。
7. **B07 / P2，详情负担及系统文案**：仅安排讨论也突出“出发地待补充/出行方式待确认/时间未定”，容易让用户认为保存未完成。路线应为可选后续动作，说明未定的是出发时间。列表“结构化业务请求”、重复“提醒：提醒”、没有待办却写“提醒随待办时间一并更新”均需用实际业务对象描述。
8. **B08 / P2，登录接续**：保存返回地址及未发送内容，登录后回到发起任务的页面。

![地点追问与卡片下方选项](evidence/browser-memory-20261109/05-place-choice.jpg)

![实际保存后的日程与提醒结果](evidence/browser-memory-20261109/06-schedule-created.jpg)

本轮仅验收默认桌面 Chrome 窗口；未做窄屏、完整键盘或读屏验收，不能据截图宣称无障碍合规。没有验证到点通知送达，也不把日程提醒保存等同于推送成功。以上问题本轮只记录，没有实施修复；后续优先处理 B01、B02 后再复验。隔离浏览器标签及临时服务已关闭，证据和数据保留；正常 3001/8000/8010 仍为原进程。


## 连续提问和刷新后回复追问

- **旧实现（已替换）**。曾从最近 30 条成功记录按词项重合选取最多五轮。现在按完成顺序保护最近两轮及明确续接，额外历史从待整理轮次按预算选择；更早的话题、答复和当时可见的结果按需分页读取。
- **刷新后的回复**：追问产生时，Assistant 按运行完成时间保存 30 分钟的有效期。HTTP 响应沿用原本的执行 `status` 与 `outcome`，并另返回 `reply_state`（`awaiting_reply`、`resolved`、`expired` 或 `cancelled`）、`reply_expires_at`、`continuation_run_id` 和 `clarification_summary`。Web 读取最近 20 条记录恢复当前追问。打字回复时通过 `continuation_run_id` 指向原消息；过期后不再自动绑定，仍允许点选过期卡片的选项。
- **取消和自动续接**：用户点击取消时，Web 请求 `POST /api/v1/matters/intake/{local_run_id}/dismiss-reply`，Assistant 核对账号并持久保存取消状态。下一次请求通过 `ignore_pending_clarification: true` 和 `dismissed_reply_run_id` 表明跳过的具体追问。旧参数 `ignore_pending_reply` 继续支持忽略提示。缺少原消息编号且未禁用提示时，通用聊天从本账号全局取得最近 10 分钟的待回复问题；事项详情只在当前事项中查找。无论候选来自自动检索还是浏览器恢复的输入框，Nexus 都可通过终答的 `pending_reply_disposition` 报告判断。明确回答时 Assistant 关闭旧追问并关联新消息；切换新话题时关闭旧追问，新消息独立保存。无法判断时保留旧问题，由模型向用户澄清。


## 随手记后台受理和问助手进度恢复

- `POST /api/v1/matters/intake` 默认按照 `sync_chat` 执行。传 `entry_mode: "async_capture"` 时，首次提交在同一事务保存原话和队列状态，返回 HTTP 202，包含 `request_id`、`record_id`、`status: "processing"`。同账号同提交编号只保留一条任务。
- Assistant worker 用有效期领取任务，在联系 Nexus 前记录开始派发时间。仅领取且尚未派发的任务可再领取；已派发任务只能沿已有 Nexus 运行核对。后端对不确定的写入停止追加业务操作。
- 真实日程冲突事务确认回滚后，随手记等待用户回复。「今天」的 `capture_replies` 及助手历史指向同一记录。选择调整时段再次走正式日程冲突检查。发生新冲突仍保留待回复；被替代的未确认预览保留历史并结束预览状态。
- `POST /api/v1/matters/intake/status` 在请求体接收原 `idempotency_key`，按登录账号读取同一任务。`stage` 反映准备上下文、获取接口定义、执行业务、整理回复和最终状态。Web 查询状态时不会重新发原任务。
- 查询及创建日程的首轮定义省略完整响应模型，保留路径、请求字段、共享输入约束和响应字段提示；其余操作继续按需获取。Assistant 仍以当前发布结构校验调用。
- 新聊天的首条业务消息先列简短目录、解析工具和预载日程定义。模型需要卡片时，可在同一批 `resolve_operation_definitions` 请求中带上 `operation_index.card_format.uri` 和所需操作 URI。返回的 `card_schema` 与内联卡片实际校验器使用相同定义；同一运行重复解析只报告 `already_loaded`。已保存路线卡继续使用实际返回的 `card_id`。
- 用户当地的日历时间、时区和自然年随每个任务传入 `local_now`、`timezone` 和 `local_year`。系统指令固定引用这些字段并说明跨年推断、用户明确日期优先及不确定时追问。
