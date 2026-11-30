# 更新日志

## v1.20.0 — 2026-12-01

- **回复多样性控制器（4 模式）**：新增 `core/reply_diversity.py`（支持 `cache_strict`、`guarded_retry`、`history_decouple`、`multi_candidate`），在保持静态前缀缓存 100% 字节稳定前提下降低群聊同质化，并在私聊/任务/支持/内部回合自动避让；在 `_METRIC_NAMES` 注册多样性指标。
- **轻量前缀标签协议**：统一采用纯文字默认 + `[SILENT]` / `[POKE]` / `[POKE:<uid>]` / `[MEME:<id>]` 前缀控制标签（完整兼容旧版 JSON 回退），纯文本路径同步通过 `JointMemePlan.resolve()` 剥离误回显的表情包元数据。
- **Wave 1–3 全系列协同**：上线群间事件总线（Dynamics Event Bus）、慢回合输入中状态与合并追问回放、`/qunjian` 群间名片、`/dynamics why` 诊断与干跑沙盒、分群档案、共享配置与隐私注册表。
- **拟人精简与 2GB 低内存优化**：推广 `humanlike-slim` 精简提示与信号交接、极速唤醒（wake-speed）、出站台账（outbound ledger）、记忆摘要降级联动与 `series_panels.py` 未实例化 Star 基类 stub 过滤修复。

## v1.19.0 — 2026-11-26

- **正式版发布（GA）**：合并全部 `v1.19.0-rc.x` 系列安全加固、存储与性能调度优化及跨仓工程治理。
- **群间见闻主动查询联动**：更新见闻决策与回复指引，支持合并工具触发的 `horizons` 话题上下文回传反馈。
- **全系列统一契约**：统一管理鉴权与 CSRF 防护、共享 `ProviderBudget` 并发池/遥测及全系列配置 SSOT。

## v1.19.0-rc.11 — 2026-11-25

- 安全加固（Batch 1）：全系列统一管理鉴权与 CSRF 防护，加固 Web API 权限与输入边界。
- 数据与存储修复（Batch 2）：补齐 `narrative` 数据库索引、改为非阻塞 WAL checkpoint，并封堵存储保留策略缺口。
- 性能与调度优化（Batch 3）：修复边界取消与 `afterthought` 锁竞争，优化前缀缓存与 `ProviderBudget` 队列隔离。
- 工程与发布治理（Batch 4）：升级跨仓资产同步脚本、全系列 CI 门禁与面板冲突防护。

## v1.19.0-rc.10 — 2026-11-24

- 升级全系列共享 `ProviderBudget` 与 `series_panels.py`：`ProviderBudgetBusyError` 增加结构化 `retry_after`/`reason`，新增只读预检 `provider_circuit_remaining()`、半开单探针恢复，并排除本地边界/策略拒绝计入上游熔断。
- 修复 `afterthought`/`catchup` 合成事件缺少 `_chat_dynamics_boundary_uid` 导致的 100% 失败与主回复错误率污染，独立 `purpose='afterthought'`，`AgentBridge` 还原 `BoundaryCancelled`，对轻微旁白超长做清洗降级。
- `narrative-delivery.sqlite3` 启用 `PRAGMA auto_vacuum=INCREMENTAL`、定期 `incremental_vacuum`/`wal_checkpoint(TRUNCATE)`、`context_archive`/`archive_only` TTL 与行数上限、`character_blobs` 指纹去重及死信 recipient 7 天过期。
- 解锁 `systemone` Prompt 缓存（移出静态区动态 `learning_context`、补齐 `cached_tokens` 遥测），优化 `title` 路由与 `DiscussionReranker` 超时/单探针退避，止损 `user_revisions` 在途回复浪费。

## v1.19.0-rc.9 — 2026-11-22

- 升级全系列共享 `ProviderBudget` 并发池并新增系列 Token/缓存/延迟遥测存储与看板（`core/series_telemetry.py`、`series-telemetry.sqlite3` WAL 小时/日桶聚合与 30 天自动清理、`/series_telemetry` API 及控制台遥测区块）。
- 总控矩阵（`series_matrix`）重构为全并发聚合 + 3 秒短 TTL 缓存与即时失效，新增整行批量切换与模板下发接口（`/series_matrix_batch`）及矩阵快捷操作菜单。
- 新增内置 4 套新群配置模板（`full_companion` / `light_chat` / `observer_archive` / `core_only`）与持久化自定义模板 CRUD（`core/series_templates.py`、`/series_templates`），同时接入控制台矩阵与快速引导（Setup）页。
- 扩展 `get_series_shared_config()` 暴露规范化时区、`reply_provider`、`exclude_groups` 与实时 `in_quiet_hours`；`series-messages.js` 拆分为轻量加载器 + `en`/`ja`/`ru` 按需语言分包并统一八仓 `series_panels.py`。

## v1.19.0-rc.8 — 2026-11-21

- 升级群间系列面板 v2：新增全系列 8 插件群聊总控矩阵（`series_matrix` / `series_matrix_toggle`）、跨插件联邦快捷搜索（`series_search` / `Ctrl+K`）与共享导航/徽章脉冲体系（`series_ui_kit` 同步产物）。
- 合入生产验证的自然节奏延迟补聊修复（`+rhythm.3`）：延迟补聊保存带独立媒体引用的事件副本，并在撤回、停用、淘汰、切角、重置、执行完毕及关闭时全路径释放临时媒体目录；支持多事件补聊、媒体门闩与 `visible_node_ids`。
- 修复群控矩阵分群角色被宿主默认角色覆盖及 `takeover_all` 模式下单群关闭状态回显问题；优先按分群有效角色生成行标签与筛选条件，仅在无分群角色时回退宿主默认角色。
- 修复联邦搜索同步插件阻塞事件循环问题：同步搜索钩子改由有界线程池并行执行并纳入统一超时预算，保留已完成快插件结果并准确上报 `timed_out_plugins`。
- 完善真实 SDK 路由契约测试与 `scripts/run_checks.py` 维护测试清单（纳入 `test_natural_rhythm`、`test_series_hub_v2`、`test_series_hub_browser`）。

## v1.19.0-rc.7 — 2026-11-20

- 移除 `main.py` 中已弃用的 `@register(...)` 装饰器，全面迁移至 AstrBot 4.x/5.x 推荐的纯 `Star` 子类自动注册，消除 `register_star` 弃用告警。

## v1.19.0-rc.6 — 2026-11-20

- 优化决策与回复链路的前缀缓存稳定性与 Token 成本（CD-1..CD-6）：隔离易变系统尾部、精简上下文区块，并保留生产环境验证的回复请求提示与工具护栏。
- 合并自然回复节奏（`+rhythm.2`）与回复归属（`reply_attribution`）挂钩。
- 全面优化戳一戳交互：支持 `poke_text` 与 `poke_meme` 复合回应模式、连续戳合并、按好感分层的轻戳响应、同行互戳（`poke_peer`）被动/起哄/活跃对话触发及上下文展开。

## v1.19.0-rc.5 — 2026-11-19

- 新增四步 **「快速引导」**（Setup Wizard）配置向导（`pages/app/setup/`）：
  - 新安装且未配置生效群时由入口自动引导（支持「暂不引导」按账号持久化，且可在顶部导航或「参数配置」页随时重新进入），完整兼容原版 AstrBot 4.29.4 沙盒与 `series_workspace` 面板切换。
  - 新增 `GET /setup/groups`（并发自动发现 OneBot 群列表、运行期群会话与已配置群组）与 `POST /setup/probe`（用户手动触发的只读模型连通性探测，自动脱敏凭据与错误堆栈）；扩展 `ui_preferences` 支持 `setup_dismissed`。
  - 引导流程涵盖「选择生效群 → 模型路由与连通性探测 → 四套场景预设（重入时默认保护现有自定义高级参数）→ 预览确认、局部差异保存与系列联动提示」。
- 合并生产环境验证的语气上下文与反讽评价决策修复：
  - 新增 `core/tone_context.py` 与 `core/systemone/window.py`，在 65,536-token 宽决策窗口内保留引用/前文归属证据与允许来源回溯。
  - 新增 `core/evaluative_reading.py`，在参与决策中增加二级语气/反讽与真诚夸赞复核，减少将反讽或敷衍误判为真诚称赞。

## v1.19.0-rc.4

支持在原版 AstrBot 4.29.4 的插件区域直接切换已更新的群间面板。入口和目标均需更新，左侧菜单保留入口。

## v1.19.0-rc.3 — 2026-11-18

CI 使用与发布批次对应的视觉工坊提交运行真实 SDK 图文联动测试。

## v1.19.0-rc.2 — 2026-11-18

叙事快照按游标小批回填，并按待精简状态索引归档记录。面板提供安装版本与源码提交号。

## v1.19.0-rc.1 — 2026-11-17

整合系列面板、记忆与见闻上下文、公开话题参与、图片追问与表情元数据保护，以及戳戳和静默动作。保留配置中的模型与决策路由。统一发布版本和安装包元数据。

## v1.18.3-learning.1-weather.1-reply.1-media.1-world.2-private.1-visual.5.outreach.3-scenes.2-horizons.2.memory.1.reliability.1.prepare.1.grounding.1.imagecontext.1.memenotes.1

- Keep visible message text separate from internal image descriptions in plain extraction, delivery receipts and caption deduplication.

## v1.18.3-learning.1-weather.1-reply.1-media.1-world.2-private.1-visual.5.outreach.3-scenes.2-horizons.2.memory.1

- 对支持分阶段最终复验的记忆来源，将每次模型/发送边界校验限制为总计 5 秒、摘要两阶段累计 3 秒；有效但超过 1 秒的读取可以完成，真正超时仍拒绝。
- 在其他异步校验完成后执行最新摘要来源复验；混合原生/工具来源的末段继续共享最多 1 秒的窗口，冻结本次工具来源集合，防止校验中途被替换。
- 保留旧回调的一秒预算与布尔接口，补充无正文的失败阶段、耗时和 effect 类型诊断，不缓存跨调用的校验成功结果。

## v1.18.3-learning.1-weather.1-reply.1-media.1-world.2-private.1-visual.5.outreach.3 — 群间五插件联动优化与主类模块化

- 将 `main.py` 中的配置面板、群组手记 CRUD、会话生命周期清理及 Web API 路由转发方法抽离至 `core/plugin_web_mixin.py`（`PluginWebAndAdminMixin`），主类体积缩减近 600 行并完整保留 MRO、方法签名与静态契约。
- 为 `NarrativeJournal._connect` 补齐连接级 `PRAGMA busy_timeout=5000` 与 `synchronous=NORMAL`；为 `decision_status.py` 只读历史分页补齐 `PRAGMA busy_timeout=2000`；将 `web_api.py` 叙事归档解压与意图状态写入改为 `asyncio.to_thread` 非阻塞调用。
- 统一五插件共享静态导航条 `series-panels.js` / `series-ui.css`（消除 `@import` 串行瀑布流并合并 `pages/app/*` 同沙盒重复副本）及热重载入口 `reload_bootstrap.py`，并在发布白名单补齐 `reload_bootstrap.py` 与 `series_panels.py`。
- 整合 v1.18.3 系列学习适配、实况环境/天气感知、媒体联动、群间世界生活叙事、私聊与外联回执投递能力。

## v1.18.2-rc.1 — 群间世界原生接入

- 通过公开能力声明发现角色/生活提供者，兼容原有插件。
- 同一种能力的多个启用提供者显示冲突，不静默选源。
- 角色与生活卡片显示实际提供者，停用/重载立即重新解析。
- 不修改接话判断、成员边界和发送回执路径。

## v1.18.1

- 按上架要求统一使用 `from astrbot.api import logger`，移除主插件运行时代码中的内置 logging 日志器；发布检查新增 AST 约束，阻止再次引入。

- 整理 AstrBot 原生插件配置（_conf_schema.json）：按用途排列，精简名称和说明，默认显示 27 项常用配置。
- 增加“显示高级配置”，按所选 Jev／LLM 和功能开关显示关联参数；阈值、缓存、超时与旧路径设置按需展开。
- 决策和回复提示词启用原生多行编辑器；旧的扁平配置键与值保留，不进行嵌套迁移。

## v1.18.0

- 插件详情合并为一个“群间 · Chat Dynamics”页面入口，五个功能区改为内部导航。覆盖安装遗留的旧入口先备份再退役，设置和数据保留。

- 新增可切换的普通 LLM 参与决策，替代 Jev 判断是否接话、动作、状态、长度、目标及等待补充；默认仍为 Jev／原生抉择，两套模型配置分别保留。
- 复用同一有界上下文、闭集问答与参与门槛；LLM 输出严格校验问题、候选、类型、有限分数和概率分布。失败保守处理，不补调另一后端，不采样或训练。
- 按完整会话解析聊天模型；排队和返回时校验模型、配置与关闭状态。切换后端或判断模型会取消旧回合，成员停止仍可取消在途决策。
- 设置页增加独立模型及超时，LLM 模式不要求配置 Jev；控制台和状态页显示实际后端。对象／话题归属、命名和回复生成保持独立。
- 精简 README，集中说明安装、模型用途、常用操作和兼容文档；真实云端 LLM 质量与自然 QQ 效果待验证。

## v1.17.0

- 新增可切换的普通 LLM 归属判断：同次调用推断隐含回复对象和具体讨论，保留规则＋原生 Rerank 为默认模式及旧 Jev 回退开关。
- @、引用优先；LLM 只选择会话内候选，不猜具体回复句，UNKNOWN 与明确无对象分开处理，失败保留规则结论，不串行补调其他归属模型。
- 判断模型、超时和模式可从设置页保存，模型类型分离，切换保留原配置；话题命名仍独立。普通消息按需先判断后决策，显式平台指向和私聊保持快速路径。
- 复核消息、历史、候选、停止版本、会话、模型绑定与配置版本后提交结果，拒绝失效返回；兼容补丁内容沿用 v1.16.0 基准。

## v1.16.0

- 整理插件能力与设置归属：设置页显示伙伴版本、接口状态和依赖要求；伙伴配置继续由各插件管理，刷新状态保留未保存修改。
- 统一通过宿主当前注册表解析伙伴，停用、重载或卸载立即生效；发送前仍核对来源、人格与成员边界。
- 合并 rc.42–rc.50 的规则对象识别、独立 rerank 与话题归纳、私聊链路、流式首句及请求级表情预取；保留完整作用域和取消检查。
- 修复发布包漏掉热重载入口的问题，补充兼容包、迁移说明和新旧路由模式的独立测试。
- 本版要求 AstrBot 4.29.4 或以上（小于 5）。既有模型、接管范围和伙伴数据保留。

## v1.16.0-rc.50

- Stream one complete sentence for bounded, tool-free private greetings or already tool-free plain requests; preserve normal tool/image-plan rounds and confirmation capabilities.
- Validate persona, member boundary and memory sources before publishing/sending. Keep continuation ownership, cancel stale tails and persist only delivered text, including interrupted streams.
- Start the partner's isolated, request-owned meme prefetch alongside independent request hooks. Correct successful final-stream close diagnostics.

## v1.16.0-rc.49

- Distinguish native source identity, callback, tool ownership, persona and validation deadline failures without logging source content or weakening the guard.

## v1.16.0-rc.48

- Require the new delivery telemetry signature during scoped hot reload.
- Preserve per-hook diagnostics and independent successful first-send latency sampling from rc.47.

## v1.16.0-rc.47

- Observe native per-plugin request/response/completion hook timings on owned event clones without replacing dispatch or changing stop handling.
- Retain successful first-send latency in a separate bounded window, including receipt, queue and processing times; silent decisions cannot dilute delivery statistics.

## v1.16.0-rc.46

- Release validated final text to delivery before optional diagnostic finalization; prioritize a complete first sentence while preserving existing paragraph limits and delivery/history checks.
- Record native agent build, request/response hooks, context compaction, model rounds, first visible model content, tool execution, finalization and generation-to-first-send timings without prompt/tool bodies.
- Do not memoize pending evidence views, so newly derived evidence becomes visible without waiting for the read cache to expire.
- Preserve rc.45 structured provider-failure diagnostics. Tool drafts and unconfirmed model chunks remain buffered until final response validation.

## v1.16.0-rc.44

- Combine adjacent fragments of the same native utterance only when recipient, anchor, causal candidate snapshot and boundary checks agree; preserve individual message IDs and confirmation times.
- Skip rerank for pure acknowledgements/media placeholders while retaining source messages; add bounded exact-input caching, cancellation-safe coalescing, and short provider failure backoff.
- Remove embedding waits from rule routing without cancelling background warmups used by other consumers.
- Measure narrative RPCs by decision/reply phase and reuse exact version-validated reads within one turn. Keep recall uncached and bypass reuse when a provider has no revision contract.
- Expose body-free call diagnostics in the overview API; preserve independent LLM topic naming and existing reply policy.

## v1.16.0-rc.43

- Keep low rerank scores as tentative seeds instead of creating singleton topics; promote seeds only after explicit or semantic support, with a recorded confirmation time.
- Reopen untouched rc.42 singleton topics without deleting messages or merging established discussions. Preserve tentative evidence across restart.
- Restore independent, batched LLM topic naming alongside native rerank. Reuse existing titles and prevent representative excerpts from overwriting them.
- Keep title calls outside the state lock, reject stale results, and prohibit the title model from changing membership.

## v1.16.0-rc.42

- Default to explicit recipient rules with 45-second continuation and a 120-second anchor lifetime; stop inferring parent messages or asking Jev for recipient/topic assignments.
- Use a separately bound native rerank provider for discussion membership. Shared participants do not merge discussions; close scores retain unresolved candidates.
- Select substantive representative messages using distinct participants and recency; hide verbatim representatives when message bodies are hidden.
- Preserve native participation/style decisions, boundaries, delivery, and the legacy routing switch for rollback. Unconfigured or failed rerank remains unknown.

## v1.16.0-rc.41

- Add a reviewed 299-character decision view for the exact audited card content; card changes and other personas retain the existing extractor.
- Condense managed decision guidance and shared question focus prose without changing question types, choices, thresholds or full reply personas.
- Keep nearby-context and current/quoted evidence budgets intact; no extra model call is introduced for compaction.

## v1.16.0-rc.40

- Give the decision model up to 20 preceding messages from the same session within 120 seconds, including speakers, ages, actual mentions and quote authors.
- Keep this frozen scene evidence separate from reply targets and authoritative related history; filter blocked sources at capture and before inference.
- Deduplicate and bound scene input, removing it before current/quoted evidence when the existing request or provider window is tight.
- Add closed recipient candidates only for visible nearby speakers; retain one decision call and existing participation boundaries.

## v1.16.0-rc.39

- Unify confidence-aware reply targets, recipient checks and replay diagnostics.
- Preserve confirmed delivery across journal failures; serialize journal IO off the event loop and recover durable receipt records without resending.
- Preserve native attachment references across turns, exclude SDK control notices from history, and suppress duplicate host Agents.
- Activate compact tool discovery for short social replies and add the bundle lookup index.
- Refresh current SDK, configuration and UI regression contracts.

# v1.16.0-rc.35 (2026-11-04)

- Jev / System One 与 OpenAI Decisions 正式实现 AstrBot DecisionProvider.ask，注册到专用抉择模型分类，不再作为聊天模型；保留已配置模型 ID 和绑定，并兼容框架原生抉择服务。
- 参数配置页只从抉择模型列表选择决策服务；保留模型发现功能，退出插件时撤销兼容适配。需要 AstrBot >=4.29.4。
- 新增 AstrBot 原生 OpenAI Decisions 模型服务，默认地址 https://api.openai.com/v1、默认模型 gpt-6-luna；兼容网关可配置自己的地址、模型和请求路径。
- 直接调用 /v1/decisions，将 predicate、choice、score 映射到现有决策契约；保留对象、候选、概率、连续评分和原有参与/停止边界，不通过聊天生成接口猜测决策。
- 单候选通过 predicate 获取真实估计置信度；拒绝、答案缺失/错序、未知选项、非法概率或超时保持安静，不偷偷更换后端或重试聊天接口。
- 设置页同时列出 Jev / System One 与 OpenAI Decisions，新增协议和用量展示数据；缓存读取/写入属于 input_tokens，不重复累计。
- 保留现有模型选择；仅新增可选服务，不自动切换线上 Jev 或回复模型。使用说明见 docs/openai-decisions.md。

# v1.16.0-rc.33 (2026-11-03)

- 在同一次 Jev 判断的剩余预算内补充交流目的、表达方式和本轮新增内容三类判断，不新增模型轮次，也不挤掉已有对象与上下文判断。
- 区分求助、分享、吐槽、寻求陪伴、玩笑和亲近表达；玩梗、接旧梗、反讽、夸张及“玩笑中包含真实问题”分别处理。
- 语义判断带置信度且绑定当前会话、发言者与触发消息，低置信度和未判断项保持不确定。玩梗不构成强制回复、忽略真实困扰或越过互动边界的理由。
- 回复模型接收同一份判断，先回应新增细节、回答或更正，避免重复安慰、建议和已问过的问题；允许按语境自然接梗，不编造梗来源或共同经历。
- 补查后的复判覆盖先前理解；非法可选标签被丢弃，不阻止有效回复或污染记录。

# v1.16.0-rc.32 (2026-11-03)

- 设置页“决策模型”新增“上下文不足时自动补查”开关，默认关闭，可保存后立即生效。
- 开启后，Jev 可按需选择补查来源者近期发言、当前话题背景或长期记忆；补查最多一次、最长八秒，完成后重新判断再生成回复。
- 复判只允许上下文足够或需要澄清，不再提供补查选项。未找到、超时或服务不可用不等于事件未发生；仍缺关键事实时只问一个必要问题。
- 本地补充限于原始消息快照、同一会话三十分钟内的记录，最多八条、三千字；长期记忆复用 LivingMemory 的公开来源校验接口，检查会话、人格、修订和成员边界。
- 不补发或重写输入事件，不改变已发送历史；观察模式、私聊及自主联系不新增这一步，不因补查而强制开口。

# v1.16.0-rc.31 (2026-11-03)

- 戳机器人事件补入当前群内来源者最近三十分钟的发言（最多六条）和机器人对他的已发送回复（最多六条），不再依赖戳戳文本能否匹配话题。
- 保留发言者、消息编号、时间和引用关系；上下文同时进入 Jev 判断和原生 Agent 回复，沿用成员屏蔽过滤与当前消息快照边界。
- 普通回复模式复用同一选取逻辑；过期消息、其他人的无关对话、未发送草稿、后到消息不会作为戳戳来源者背景。
- 叙事记忆检索增加戳戳来源者身份与有限近期上下文；戳戳不自动重启旧任务，也不编造缺失的聊天经历。

# v1.16.0-rc.30 (2026-11-01)

- 同一次 Jev 调用中增加逐条“说话对象”判断：当前消息及背景消息分别判断是对机器人、全群、某位成员还是不明确。成员选项只来自本轮出现过的账号；实际 @ 和引用已确定对象的消息不再重复询问。
- 新增问题只使用请求预算的剩余空间，最多 6 条，不压缩已有上下文；超出预算的消息沿用路由与平台判断。
- 回复请求新增 `conversation_map`：按时间列出每条消息的发言者、对象（附来源 platform/jev/router 与置信度）和话题编号，以及各话题标签和是否属于当前消息。低于 Jev 动作门槛的对象判断不采用。
- 回复指引说明如何使用该映射：区分谁在对谁说，不把发给其他成员的话当成问自己，不混淆话题。

## v1.16.0-rc.29

- Prepare host history evidence concurrently with scoped memory, social context and profiles; retain correction-revision validation.
- Keep peer-directed messages separate from the sender's pending bot request, including queued and buffered turns. Do not promote peer chatter to a request supplement.
- Add regression coverage for recipient isolation, bounded merge windows and cancellation of concurrent reads.

# v1.16.0-rc.28 (2026-10-30)

- 为已送达的成员对话增加续聊候选和下一步上下文；普通对话可在十分钟内重新确认续聊，专注任务保留十五分钟范围。
- 在同一次 Jev 调用中判断当前消息是回答、补充、重新接话、结束还是无关内容。确认对象和续聊关系后，避免被普通插话概率或泛化忽略决定再次截断。
- 机器人问过的问题及用户后续回答共同进入决策和回复上下文；先回应新内容，避免重复询问，适度推进话题。
- 温和收尾可被新的实质内容重新接上；单纯笑声和确认不强制回复，停止交互、其他接收人、媒体隐私和睡眠限制仍生效。
- 增加延迟回答、交错话题、三轮连续回复、边界与收尾重开回归；复用已有模型调用，不增加主动发送任务。

# v1.16.0-rc.27 (2026-10-30)

- 将持续偏好、小打算、随时间淡化的对象情绪和专属昵称接入 Jev 决策及原生回复上下文。
- 昵称只绑定当前成员；拒绝记录优先，不能作为唤醒或身份判定依据。新增材料继续经过成员边界过滤。
- 按当前内容决定表达轻重，允许温和自然收尾，不在结束话题时硬加追问。
- 保持现有主动联系开关、群范围、模型预算和用户自定义提示词。

# v1.16.0-rc.26 (2026-10-28)

- 设置页新增独立的“引用回复对象门槛 (%)”与“昵称回复对象门槛 (%)”，支持0–100，保存即生效，概览显示当前/草稿门槛。
- 对象门槛与动作置信度分开；昵称仍须通过非忽略动作判断。实际@、补充消息、停止/睡眠规则保持原行为。
- 未配置新字段时保持旧门槛35/70；本实例按用户要求将两项保存为45。非法数值在保存前拒绝。

# v1.16.0-rc.25 (2026-10-28)

新增主回复成功后的延迟媒体交接能力，图片通过原始事件、发送锁、边界租约和回执发送；过期、新回复、停止和重置会取消，失败/重复不计成功。提供原始用户文本给表情分析，避免内部规划污染选图。

# v1.16.0-rc.24 (2026-10-28)

- 重写 Jev 对象/参与/动作/状态提示：先确认谁对谁说，再理解当前任务；明确昵称提及与呼唤、群体问候、欢迎者与新人、同话题背景与实际回应对象的区别。
- 重写普通和叙事回复指引：先回应具体问题或情绪，再自然体现人设；当前更正优先，必要时只澄清关键一点，不转答旧问题或机械追问。
- 合并重复的亲近/边界/作息说明，保留善意互动、当前同意、已确认事实及工具回执约束。
- Jev 人设不再重复加入决策规则；叙事回复指引只在系统提示注入一次，请求正文保留实际对话、来源和计划。
- 精确迁移旧默认提示，保留管理员自定义内容；同步配置 schema。未改变对象门槛、概率、模型、回复长度或请求预算。

# v1.16.0-rc.23 (2026-10-28)

- 将真实 OneBot 入群/退群通知作为独立群事件送入后续 Jev 与回复 LLM；区分成员、操作人和欢迎发言者，不把请求或欢迎文字冒认为已入群事实，也不单独触发欢迎回复。
- 群事件按完整会话隔离、去重、10 分钟过期；最多缓存32条、每轮最多4条，优先当前发言/提及成员，并经过成员边界过滤。支持重载时重建剩余时效，重置会清空。
- 已确认同话题检索延长至30分钟、最多扫描400个可见节点，优先保留较早条件。普通同作者/对象历史仍限3分钟；排除其他话题和快照之后的消息，总回复背景仍限15条/6000字符。
- 话题刷新新增来源重新经过成员边界过滤，不能重新带回被屏蔽内容。
- 回复提示先回应当前问题，使用引用、话题和平台事件消解指代；目标不明确时简短澄清，不补编新成员身份或转答旧问题。
- 记录上下文来源消息及群事件ID，便于追踪是否实际进入本轮请求。保留此前导航热修复。

# v1.16.0-rc.22 (2026-10-28)

- 修复晚安安、安安静静、平平安安的昵称误匹配及宿主唤醒标记经碎发聚合重新进入补充唤醒的旁路。
- 昵称和补充消息要求对象置信度至少 0.70 且不低于动作门槛；动作必须有效、达到置信度门槛且不是 ignore。引用保留独立门槛，实际 @ 保留必回。
- 睡眠唤醒独立授权；明确呼唤及引用只简短回应，歧义昵称和继承补充不自动唤醒。保留有明确意图的“我想问某昵称…”候选。
- 取消、成员修订、会话重置、证据失效均记录明确终态；戳一戳超时正确归类。唤醒日志记录消息 ID、对象判断与最终原因，不记录消息正文。
- 记忆降级仅在模型尚未开始调用时重试一次，共享剩余回复预算；拒绝/过滤及已开始调用的轮次不重放。
- 设置面板展示持续生活接管哪些作息规则；记忆页展示全插件库容量、WAL、旧决策库及剩余磁盘。
- 叙事维护移出事件循环；新增 SQLite 一致性归档与还原工具，校验完整性及压缩往返 SHA-256，保留原始库，恢复时禁止覆盖现有文件。

# Changelog

All notable changes to this plugin are recorded here.

## v1.15.6 · 精简回复与 Jev 决策输入（2026-10-04）

- 回复长度默认优先 `brief` / `normal`，简单解释、短列表和少量步骤不再单独要求 `detailed`。`normal` 为 1～2 句或最多两项短列表，普通群聊 `detailed` 要求整轮正文不超过 120 字；明确完整代码、长文或指定更长篇幅可展开。长度由提示词控制，正文仍完整投递；旧默认提示词自动升级，自定义提示词保留。
- 分段发送的默认值和可配置上限提高至 10，普通回复、戳一戳及原生回复共用；超出上限的段落合并到末条，保留正文与代码等完整结构。已有自定义分段数量保留，可在消息节奏设置中调整。
- Jev 每轮先去重身份及辅助字段、清理空值，再按预算压缩；保留账号、引用关系、用户约束和推断置信度。常规话题候选最多 8 个并提供摘录，直接引用与已确认续聊的话题强制保留；冻结水位和预算不足时的保守处理继续生效。
- 引用、昵称和补充输入的软唤醒请求省略未用于准入的 `join` 判断，继续判断对象、完成度和回复样式。长人设使用提取式决策摘要，优先身份、参与倾向与边界；回复 Agent 仍获得完整人设。
- 集中定义回复长度规则，并生成决策判据、默认回复提示词与回复系统指引；发布检查校验配置默认值同步。内置 System One Provider 复用 HTTP 连接，逐请求设置凭据及超时，卸载时关闭连接池。
- 可选读取 Self Learning 当前群、当前发言者已有好感度，采用有界缓存和读取超时；缺少接口、超时或异常时保持原决策，不新增记录或修改分数。好感度只适度影响参与倾向，接话对象、停止要求、参与档位和长度约束仍优先。
- 合并 v1.15.5 的回复、附件、提醒及标注并发修复，补充输入压缩、候选保留、提示词同步、连接复用、好感度与分段回归检查。

## v1.15.5 · 调用与回复链路稳定性修复（2026-10-04）

- 延迟处理的本地附件由插件保管副本；已提交历史引用的副本按会话持久保留，默认有效期 7 天、总上限 256 MiB，未提交副本在回合完成、停止和卸载后释放。修正真实 SDK 的 File 字段及 Pydantic 浅拷贝，复制失败进入文本降级；原生回退仍执行隐私限制。
- 记忆写入成功后才更新缓存，落盘失败返回错误；卸载先取消后台任务，再关闭外部连接，即使关闭失败也完成清理。
- 冷却、回复模型和提示词切换使旧回合及待合并消息失效；回复、工具参数补全和历史摘要共用累计模型超时，工具执行保留独立的 Agent 总时限。SDK 历史截断保留当前请求及工具结果。
- 历史不再保存 SDK 的步数上限提示；成员停止与发送竞态保留已成功发送的消息，分段间隔尊重配置。
- 到期提醒发送前持久化尝试，成功后确认；明确拒绝可重试，回执失败、取消或传输异常的送达不确定状态不会跨重启自动重发，并在记忆页显示。群范围、冷却和观察模式切换取消未完成发送；冷启动提醒保留机器人角色并在收到群消息后补齐身份。
- 标注页面提交服务端版本号，冲突保留未保存的编辑；读写响应统一脱敏，隐藏字段只读，部分修改保留旧标注，清空必须显式提交。纪念日拒绝小数日期；补充后端、真实 SDK 和浏览器回归用例。

## v1.15.4 · 回复按自然段发送（2026-10-03）

- 回复按空行拆成独立消息，短正文同样生效；段内换行不拆分，动作描写与紧接的台词保持在同一条。普通回复、戳一戳与原生回复共用自然段边界。
- `max_fragments` 对普通回复和戳一戳同样生效，默认最多 3 条，超出段落合并到末条而不截断；设为 1 时整段发送。代码、公式、列表、链接和媒体链保留完整结构。
- 回复提示词引导自然段落，不强制条数或添加分段标签；重复的正文段落完整保留，工具与媒体说明继续去重。作息要求简短回应时合并正文，避免截掉尾段。
- 戳一戳分段沿用发送间隔，逐段检查人格及成员停止状态；取消或发送失败后，宿主历史只保存实际送达内容。补充分段上限、格式保护、平台回复身份、停止与真实 AstrBot Agent 回归检查。

## v1.15.3 · 关系上下文、持续聊天与调用链路修复（2026-10-03）

- 按引用祖先、已确认关系和话题检索相关背景，冻结消息入队水位，保留来源与成员归属；Jev 与回复 Agent 共用一致上下文，避免混入无关聊天和后来消息。
- 话题归属复用同一次 Jev 请求，匹配候选与输入预算保持一致；话题标签后台批量生成，沿用已有标签。参与概率与动作置信度分别处理，精简判据并约束整包输入大小。
- 续聊按话题和参与者查找实际送达回复，交错对话仍可接续；日常窗口 2 分钟，确认的任务对话 15 分钟、情绪支持 5 分钟。满队列续聊取得名额后正常进入 Jev 判断。
- Jev 和回复 Agent 获得冻结的对话摘录、待回答问题、用户补充、正文分段及背景年龄；自定义提示词保留，旧默认提示词采用新版。
- 未说完等待改为收到新输入才合并重判，不重复轮询模型；补充输入默认从首条消息等待最多 60 秒，可配置为 1–300 秒，新片段不延长总截止时间。停止、重置与卸载清理旧等待。
- 固定原生 Agent 的真实请求历史边界，工具图片保留自身来源；历史清除内部计划与未送达草稿，保留思考、工具调用与结果配对。戳一戳的实际送达历史在宿主会话锁内提交，取消尾段仍保留已发送部分。
- 成员停止取消其正在执行的 Agent 与工具任务，归还并发名额，其他成员队列继续处理；戳一戳统一遵循成员停止和回复总超时。普通回复与戳一戳共用按 Provider 计算的并发预算及排队、生成统计。
- 兼容工具使用 `send(message=...)`，最终回复同时有文字与媒体时保留完整消息链，避免媒体丢失或正文重复；补充工具、历史、停止、续聊、超时与并发回归测试。

## v1.15.2 · Jev 完整性判断与群成员身份修复（2026-10-02）

- 普通消息最多聚合 0.25 秒后交给 Jev，同一次请求判断是否说完；完整句直接生成首条回复，不再叠加拟人化思考停顿。真实 @机器人立即进入回复流程。
- 仅在 Jev 确认未说完且置信度达标时等待后续碎发，默认每次 1 秒、从首条消息起最多 4 秒；后续消息接管已有内容并使旧判断失效，停止、重置与卸载仍取消旧回合。
- 向量与话题复判改为后台增强，避免阻塞 Jev 参与判断；旧版默认防抖值自动迁移，用户自定义值保留，设置说明和预设同步更新。
- 群成员上下文同时提供昵称与平台账号，QQ（OneBot V11）额外提供 QQ 号；同名不同账号分别识别，改名后仍归属原账号，其他平台及 QQ 官方 OpenID 不冒充 QQ 号。
- Jev、回复、引用、真实 @、运行快照与新保存的宿主历史保留成员归属；纯文本“@昵称”不再作为确定账号依据。旧历史已丢失的归属无法自动补回。
- 长碎发上下文压缩保留消息与账号 ID、引用身份和正文末尾，避免遗漏“等我说完”等完整性线索；补充同名、改名、引用、等待取消及真实 SDK 历史回归检查。

## v1.15.1 · 活跃参与与话题回放修复（2026-10-02）

- 活跃状态允许机器人主动参与与自己无关的公开话题；新增可编辑的参与决策提示词与回复提示词，保存后用于后续回合。
- 修复连续聊天导致话题小标题被丢弃的问题；标题归纳使用独立超时，观察模式也能生成标题，话题模型留空时沿用回复模型。
- 场景回放每 5 秒自动更新，归纳未完成时先显示已形成的话题及归纳状态；查看详情或编辑标注时暂停自动刷新，网络失败保留已显示的话题。
- 话题小标题与消息正文的显示分别控制，默认显示归纳标题并隐藏正文；修复仅有话题、没有决策记录时回放被判为空的问题。
- 消息校准到其他话题后清除原话题的旧标题，避免回放显示错误摘要。
- 修复回复排队时普通聊天取消明确唤醒，以及保存配置后旧消息桥接降级诊断被清除的问题。

## v1.15.0 · 内置 Jev / System One 模型服务（2026-10-02）

- 合并原独立模型服务插件的 AstrBot 原生服务模板、模型列表获取、连接测试及 typed 决策调用；Chat Dynamics 单独安装即可接入 Jev。
- 保留 `systemone_catalog` 类型与现有服务 / 模型 ID、地址、密钥和选择，升级刷新旧 Provider 实例；可停用原独立插件。
- 内置路由逐次解析所选模型，模型切换和卸载后丢弃旧结果；沿用单次超时、响应大小限制和安全错误信息。
- 包含 v1.14 的功能精简、设置页原生模型列表接入和 v1.14.1 的 @必回 / 引用昵称唤醒规则；最低 AstrBot 版本更新为 4.28.2。

## v1.14.1 · 区分 @ 与引用 / 昵称唤醒（2026-10-02）

- 平台 @机器人直接进入回复，绕过 Jev 参与判断；生成失败、空结果或超时后发一条简短兜底，已经发送内容时不重复补发。
- 引用机器人或叫昵称 / 唤醒名交给 Jev 确认实际对象；对象为机器人且置信度至少 0.35 即可回复，不再叠加普通参与概率与动作置信度门槛。
- 连续 @ 不会取消前一条尚未完成的 @；用户停止、重置、卸载与观察模式仍保护发送。
- 同步设置页规则说明；被媒体、作息或社交限制的唤醒可简短文字回应，附件权限继续单独受控。

## v1.14.0 · 原生 Jev 与功能精简（2026-10-02）

- 决策统一使用 AstrBot 原生 Jev 模型服务；删除旧学生训练、教师采集、上线管理及多后端兼容。
- 停用独立发布策略应用与后台氛围模型调用，移除无效权重和重复连接设置；配置收敛为 84 项。
- 合并参与控制到控制台，回放保留人工纠错；决策页改为实时状态与按需只读历史导出。
- 修复点名后普通追问使正在生成的回复过期，以及明确唤醒被参与概率误抑制；停止、重置和社交边界保护保留。
- 保留历史数据库、记忆和人工标注；安装包不包含配置、密钥或群聊数据。

## v1.13.1 · 原生接入与审批移除（2026-10-02）

- 设置页接入原生 Jev 模型列表，决策状态按实际后端展示。
- 删除 AI 标注审批、草稿生成与定时任务，保留人工标注。

## v1.13.0 · Kev 决策接入与学习工作台（2026-09-30）

- 新增 `decision_backend=kev`：使用包含人设、结构化环境 E、消息身份和目标候选的完整决策快照，核对服务检查点身份与上下文契约，保留独立目标选择及五档回复长度。Kev 不可用、超时或答案无效时，本轮保持沉默；回复正文仍由 AstrBot 主 Agent 生成。
- Kev 路径统一处理普通消息和戳一戳，跳过旧的辅助决策与参与回退。参与概率不足 `0.7` 时不采用非忽略动作，避免低参与意愿仍触发回复。
- 更新决策学习的完整输入、教师标签与采集诊断，支持 AgentJev 全题旁路和带检查点哈希的接管条件。设置页展示实际运行路径、保存后预览与冲突定位，控制台和学习页同步更新；历史连接配置继续保留。
- 人设回复的主 Agent 不再提供 `stop_conversation` 工具；停止事件和独立停止标记按失败处理，避免把宿主的“Conversation stopped.”状态当成群聊回复或历史正文。
- 发布包排除源码备份和编辑器临时文件；开发脚本、测试、运行数据、模型权重及工具索引不进入安装包。
- 修复 Kev 成功响应仍显示不可用的问题；每次预测前重新核对服务检查点，拒绝两轮之间已更换模型的服务，设置页明确身份核对发生在预测前。
- 修复新启动宿主首次请求大数据集统计时未调度后台扫描的问题，首屏立即返回并显示统计进行中；恢复各页主题按钮的 44px 最小操作高度。Kev 路径不再显示 API 已禁止的教师比较入口。

## v1.12.4 · 修复学习教师不可用时的人设决策（2026-09-23）

- 开启决策学习采集时，在线教师超时、报错或缺少必需答案后，`decision_backend=model` 回退到原有人设模型决策，避免群聊持续出现 `decision_learning_unavailable` 而无法主动参与。
- 保留学习样本采集和已完成的教师答案；学习层给出完整有效答案时仍照常使用。回退路径继续接收同一轮的结构化环境特征 E。

## v1.12.3 · 人设 LLM 使用环境特征判断开口（2026-09-23）

- 在 `decision_mode=persona_model`、`decision_backend=model` 时，把采集到的结构化环境特征 E 与会话状态一起交给 LLM，明确提示其结合人设、聊天、机器人近期发言和冷却状态判断本轮是否开口；`null` 表示未知，群活跃度本身不要求插话。
- 决策学习教师与常规 LLM 路径共用同一次决策时的 E 快照；修复引用消息已从 DAG 淘汰时，未使用平台保留的引用作者身份而误判 `reply_to_self` 的问题。
- 现有 AgentJev `decision.v1` 在线学生尚未接入 E 编码与融合，仍保持原有服务契约。

## v1.12.2 · AgentJev 决策学习与环境特征采集（2026-09-23）

- 决策学习默认学生改为 AgentJev，新增完整回合的训练转换与服务适配；补齐主要收件人、目标消息及五档回复长度标签。在线接管仍需独立校准与验收。
- 决策快照增加独立结构化环境特征 E：@ 与回复机器人、机器人最近发言间隔及次数、近五分钟群活跃度和冷却剩余时间；缺失或不完整的信号记为 `null`。匿名化样本保留 E，离线 case 单独导出供后续融合训练。当前 AgentJev 服务尚未消费 E。
- 修复 AgentJev 训练与在线输入的候选身份、正文和路由证据一致性；补强群消息交付、成员停止、配置重载与运行时持久化保护，并改进学习页面的错误反馈。

## v1.12.1 · 修复决策训练快照完整性（2026-09-23）

- 修复 token 预算压缩时直接截取 JSON 尾部，导致训练输入残缺的问题；现在只移除完整可选历史条目，关键证据超预算明确拒绝。
- 学习快照保留逐条消息正文、时间、@ 和回复关系，增加目标与收件人的显式候选映射，并过滤晚于当前触发消息的历史。
- 另存完整匿名化源输入；无法适配小模型预算的样本保留完整教师输入，并标记尚未完成 tokenizer 准备。
- 新增快照审计与隔离命令。后台标注、导出、切分和训练入口拒绝残缺输入，不猜补旧记录中丢失的正文。
- 保持普通回复提示词的既有展示预算，以及 v1.12.0 的并行补标与领取锁行为。

## v1.12.0 · 决策学习、并行补标与稳定性修复（2026-09-23）

- 新增可选决策学习、持久化教师补标队列、数据集导出与评估、模型注册及学习管理页面；补充 Laya 服务与部署工具。
- 自动补标改为最多 3 路并行，共享小时预算，保留前台回复容量；空队列轮询从 5 秒降至 1 秒，失败退避从 2～60 秒降至 1～15 秒，关闭时取消并等待所有 worker。

### 审计修复

- 复核后修复读取失败覆盖数据：记忆文件不可读或损坏时拒绝缓存默认值及后续写入，支持 UTF-8 BOM，损坏提醒行不阻塞有效提醒。旧目录迁移失败时明确报错并保留源文件，不静默切换到缺数据的新目录。
- 区分内部请求失效与调用者取消：Embedding 重配回退不取消正常回合，Jev/Laya 在重配或关闭同时发生时仍传播成员停止/卸载取消；可选 Hub 增强失败降级为空上下文。
- debounce 清理保护活跃缓冲与仍被引用的已提取回合，避免丢消息或让旧回合重新有效；重复发送 ID 幂等，避免 deque/set 失配。
- 已降级到 legacy 的宿主可以保存无关配置而保留期望 persona 模式，显式启用不可用模式返回校验错误；修复晚安配额、数值溢出/布尔解析、配置伪漂移、过期 hype 诊断和 Provider getter 的错误签名回退。
- 已公布的草稿冻结快照（包括无快照状态），后台合并不再改变其版本；保留证据参与版本校验和完整恢复索引。话题回放保留遇到未归属消息时不强行关联事件的既有策略。
- Web 请求在宿主提供原始正文接口时先校验 64 KiB 字节上限再解析 JSON，统一草稿/审批错误提示并严格校验生成开关布尔值；宿主仍负责流式接收上限。
- 人设投影改为有界后台任务，当前回合只读取缓存，不持有会话锁等待模型；同人设合并在途请求，不同人设的 KV 写入串行合并，缓存最多保留 128 项。投影使用 ProviderBudget 后台配额，卸载时取消并等待任务结束。
- 会话容量驱逐与闲置清理保留未到期的冷却；过期后清理，显式 reset 仍可解除。冷却保存失败保留待保存状态，按 30 秒周期重试，卸载时再尝试一次。
- legacy 回复在首段成功时立即提交发言额度，后续失败、取消或被新回合替代不会漏记；后续成功分段只更新最近发言身份，不重复计入回合额度。
- 全群遗忘立即失效缓存；远端召回返回后重新校验遗忘/静音策略，请求钩子仅从内存读取仍获允许的标签。
- 记忆小本落盘失败向界面报告失败，保留原缓存和用户输入；纪念日校验真实月日组合，允许 2 月 29 日。
- 修复人设 rubric 的 1/3 档位异常、按会话读取空气诊断时丢失延迟与预算字段，以及 README 版本摘要。

## v1.11.0 · 人设投影进训练数据、trace 文本边界、不确定度闸门（2026-09-22）

- **判断依据随人设变化,此前的训练数据看不到人设**。决策提示词本来就把人设正文拼在后面（`DECISION_INSTRUCTIONS + "\nEffective persona:\n" + persona.prompt`）,所以同样的证据下两个不同人设的正确判断本就不同。而导出的 state 只留 `persona_fingerprint`——一个哈希,等于把决定判断的自变量删了,把人设之间的分歧当噪声喂给模型。新增 `core/persona_axes.py`:把 AstrBot 的人设卡（`persona_manager.personas_v3` 的 `prompt`）由 LLM 判读一次,投影到六条 0–4 序数轴（chattiness / warmth / formality / humour / initiative / boundary）,按现成的 `persona.fingerprint` 缓存；缓存有效时复用投影，同人设的并发计算合并，缓存淘汰或失败重试可能再次调用。
- 投影是**教师侧**的:`decision_backend` 为 `jev`/`laya` 时只读缓存,从不触发判读。学生在线时不该叫教师——「Laya 替代 LLM」只有在教师下线、学生照跑时才算成立。缓存为空就**没有投影**,照常判:一个没被判读过的人设不是「各轴为 0」的人设,是「未知」,补零就是教模型把两者当一回事。
- 投影不占用决策的 `self.slots`，也不使用 `routing` 优先级；它在后台通过 `ProviderBudget` 的 `persona_projection` 用途排队，服从后台容量限制，当前回合只读取已完成缓存。**投影只进入数据记录，不调整参与规则**：`wts_questions` / `gate_questions` / `completeness_question` 的判据文字一个字未动,`rubric()` 已写好但未接线。
- **`decision_trace` 是有界事实记录,任何自由文本一概不进**（对话正文、`response_goal`、人设文本、模型推理）。`tests/test_trace_free_text_boundary.py` 把 "zzsecretxx" 种进每一处散文并断言序列化后不出现,学习层也以「无正文」读它。`TurnDecision` 新增的 `rationale` / `why_rejected` 因此**留在内存供回复阶段用,不落盘**——理由链本该有,但它属于另一份契约（见 `docs/reasoning-store-contract.md`）。
- 写入点放行的只有闭集词表与数字：`reason_category`（13 选 1）、`confidence`（action/state/length 各 0–1）、`evidence`（消息 ID + 闭集 cue 标签 + 权重）、`alternatives`（只留被否的 `action`,剥掉理由文字）、`assessment`（addressee/topic/completeness/ambiguity 四个读数）,外加 `target_message_ids` 与候选集。**消息 ID 按 `turn.allowed_ids` 过滤**:`TurnDecision.parse` 校验过,但 dataclass 构造器直传没这道关,*a field that is safe only on one code path is not a safe field*。
- 「对谁说」此前**一个字都没进 trace**——它是判定的核心产物之一,却因为白名单只放行 action/state/length/reason_code 而被整个丢掉。现已补上,连同候选集（否则只有「选中谁」,负例事后补不回来,而负例正是这个任务最难也最值钱的一半）。
- `TurnDecision.parse` 从 `set(data) != fields` 改为**核心六字段必填 + 增补字段白名单**,且增补部分**畸形时丢弃而不抛异常**:*a half-written record must never cost the decision it describes*。旧的六字段回复照旧能过,所以这是一道开关而不是一次迁移。
- 新增 `DECISION_INSTRUCTIONS_RECORDED`,把判定提示词扩到可作训练的密记录（推理链、逐字段置信、证据引用、被否选项、四个自评读数）。**暂不生效**:让判官多答六个字段本身就是对被测对象的改动——多要字段要花注意力,而要求推理的提示词与不要求的推理方式本就不同。在有基线可对照之前,首个批次的数据会与「提示词被改了」无法区分。`decision_instructions(record=False)` 默认仍是原来那六字段的原文,开关用 `getattr(cfg, "decision_record_prompt", False)` 读取,**不加配置项也零行为变化**。
- 新增 `core/scrub.py` 与 `core/reasoning_store.py`（**尚未接线**）:推理链走自己一份键前缀、自己一份契约的存储,入库前去标识化。假名用**带安装期盐的 HMAC** 而非裸 hash——QQ 号只有十位,裸 hash 可秒级穷举反查;跨记录稳定又是必需的,否则同一实体在不同样本里是不同 token,关联被切断。**这是尽力降低,不是匿名化**,主控制仍在提示词层（要求引用 `message_id`、禁止复述名字与原文）。
- **闸门从「置信度下限」改为「不确定度上限」**：`laya` 报的 `noul.confidence` 是 `max(p, 1-p)`,数学上恒 ≥ 0.5。门槛 ≤ 0.5 闸门永不触发;门槛 0.6 会变成「模型没把握就退、错得越自信越不退」,正好是反的——对安全闸来说这是最坏的一种失效,因为它看起来在工作。新增 `core.integrations.laya.decision_uncertainty` / `decision_usable` 把三类答案归到同一尺度（0 = 完全确定,越大越不确定）:`noul` 取 `min(p, 1-p)`（从能过校验的 `noul` 标量重建）,`choice`/`score` 取 `1 - max(probabilities)`,多信号并存时取**最保守**的那个。新增 `laya_max_uncertainty`（默认 0.25）与 `vibe_max_uncertainty`（默认 0.35,氛围是「读」不是「做」,后面还有迟滞状态机吸收误判）。
- `action.act_probability` **只在 `act_trained=True` 时采信**:上游训练器把 `act_head` 留在 `+ 0.0 * act.sum()`（零梯度,从未训练）,原厂 checkpoint 上那个数是噪声,盲目采信会让每条答案都显得半信半疑、全部退回。带 `act_costs` 的 checkpoint 才是被定价过的「出手还是退给 LLM」决策。
- 验证：新增 `tests/test_decision_uncertainty.py`（noul 置信度下限为何使闸门失效、最保守信号胜出、无法判定一律拒绝、act 头只在受训时采信、阈值夹取）、`tests/test_trace_free_text_boundary.py`、`tests/test_persona_axes.py`、`tests/test_persona_axes_record.py`、`tests/test_decision_prompt_staging.py`。

## v1.10.1 · 修复 noul 决策永不被采纳（2026-09-22）

- 修复 `noul` 类型的小决策（`join`、`completeness`）**永远撑不起决策**：`typesafe` 的共享校验器为 `jev_decision` 有意丢弃 `noul` 自带的 `confidence`，而 `turn_decisions._decision_of` 又要求有 confidence ——同一个校验器的两个消费者约定冲突，导致该槽位一律记 `unusable_answer`。
- `noul` 的置信度改为**从答案本身派生**（概率距 0.5 越远越确定）：一个 `noul` 本就没有自己的 confidence，它不像 `choice`/`score` 那样表达校准置信，硬套那个字段会把「没把握」和「没说话」混为一谈。
- 修正 `_decision_of` 的前置 confidence 检查不分 kind 的问题：它对 `noul` 一视同仁地拦截，只改分支体修不好这个 bug。
- 验证：新增端到端契约检查（插件自己的问题构建器 + 契约校验器打真实服务），确认插件发出的每批问题服务都答得出、插件都收得下。全量 pytest 通过。

## v1.10.0 · Laya 决策层（2026-09-22）

- 人设模式的决策层再加一个后端 `decision_backend=laya`：改由**自建的 Laya typed-decision 服务**答题。它回答的题目（是否开口、怎么回、什么状态、多长、为什么）、封闭词表、映射规则和置信度门槛与 Jev **完全一致**，一次 `POST /predict` 全部答完；选项全部由本插件给定，低于 `laya_min_confidence` 就不采用并回落到本地保守计划。
- 新增 `core/integrations/laya.py`（本地传输与契约校验）。请求/应答校验**直接复用** `core/integrations/typesafe.py` 的校验器，两套后端共用同一份契约实现，避免两份校验各自漂移；差异只有三处：endpoint 为 `/predict`、请求不带 `model`、Laya 在 `noul` 上多给一个 `confidence`（有意丢弃，见该模块文档）。
- `core/jev_decision.py` 的 `decision_from_answers` 增加 `prefix` 参数：两个后端共用同一份答案映射，`jev_*` / `laya_*` 的 reason 前缀是会话轨迹里分辨「这一回合由谁决策」的唯一标记。默认值仍是 `jev_`，既有 Jev 轨迹与断言不变。
- **安全**：Laya 上传的是群聊内容本身（不只是密钥），因此明文 `http` 只放行本机与内网网段（RFC 1918、链路本地、唯一本地、CGNAT），公网地址必须用 `https`，否则降级为不调用并记 `insecure_cleartext`。该网段白名单**显式列出**，不使用 `ipaddress.is_private`——后者的语义是「非全局可路由」，会连文档保留段一起放行。
- 控制台新增 Laya 决策层状态卡（`payload["laya"]`），参数页新增 `laya_base_url`、`laya_timeout`、`laya_min_confidence` 三项；新增计数器 `laya_decision` / `laya_unavailable`。
- 验证：新增 `tests/test_laya_client.py`（真实回环服务器的传输契约、失败码矩阵、明文网段策略、在途请求失效）与 `tests/test_laya_decision_layer.py`（后端路由、reason 前缀、置信度门槛、降级到本地计划）。

- 氛围分类（快嘴玩梗 / 认真探讨 / 冷场衰退）增加独立后端开关 `vibe_backend`（`llm` / `laya`），与决策层后端**分开配置**：回合决策每回合跑一次，氛围是 120 秒一次的低频校准，生命周期不同，绑在一起会做不到「要 Laya 决策但不动氛围」这类组合。`laya` 在封闭三选项里直接选一，没有自由文本要解析。
- 两种后端的判定输入抽到 `_vibe_evidence()` 只组装一次：遥测指标与最近消息同时喂给 prompt 和 `state`。否则「两个后端读数不一致」分不清是判断差异还是输入差异。
- 新增 `vibe_min_confidence`（默认 0.55，低于决策层的 0.6）：氛围是「读」不是「做」，且后面还有 Schmitt 迟滞状态机吸收误判。低于门槛返回「读不出来」，沿用当前氛围判定，而不是判成某个具体档。
- 计数器按实际被问到的后端记账（`llm_vibe_*` / `laya_vibe_*`）；来源从配置推导而不是随答案带回——失败路径恰恰什么都没返回，而那正是需要计数的时刻。
- 验证：新增 `tests/test_vibe_backend.py`，含五种「读不出来」形态（低置信 / 词表外 / 类型不符 / 无置信度 / 服务不可达）的参数化，全部断言不产出氛围。

- 新增 `core/turn_decisions.py`（小决策批量层）：一次 `POST /predict` 批量答完一个回合的全部小决策问题。Laya 在单次前向里批量处理问题行，按决策点各问一次只会平白增加往返。`SmallDecision` 把 `choice`/`score`/`noul` 三种答案归一化，`normalized()` 把标尺分压回 0..1，让发言意愿的加权式能混用三种问题。
- 发言意愿 WTS 接入模型意见，但**只替换关于文本**的三个子分（`topic_relevance` / `question_value` / `professionalism`）。`participation` 与 `fatigue_penalty` 是模型看不到的运行时状态（它无从知道 bot 这一小时说了几次话），仍由规则推导——假装它看得到就是把猜测洗成测量。深度冷却、能量不对称、私密话题等硬规则原地不动，模型意见只作为加权式的**输入**。
- 挂点是回合管道原有的「锁外 await 模型」缝隙：`_enrich_turn` 发这一次请求（吃同一份 enrichment 预算，超预算即放弃），`_finish_turn_locked` 里 `arbiter.evaluate` 用普通查找读结果。**同步决策点全程无网络调用**，不阻塞会话。
- 接受门槛 `laya_min_confidence` 在**加权处**判定，不在取意见处：上游拦掉会把「模型没把握」压平成「模型没说话」，对事后追问「为什么这么判」的机制来说是两个不同的事实。`no_answer`（没被问到）与 `unusable_answer`（答了但撑不起一个决策）两个原因码分开记。
- 修正一处由本次改动引出的配置语义：`decision_backend=laya` **不再**警告「仅 persona_model 使用」——它现在也供 legacy 路径的 WTS 子分。`decision_backend=jev` 仍只答回合决策，警告保留。
- 验证：`tests/test_turn_decisions.py` 共 24 项，含「模型意见绝不覆盖硬规则」「`decisions=None` 时行为逐项不变」（回归护栏）「门槛归调用方所有」「单槽位独立判定」。

- decision_gate 的两个拨盘（`silence_bias` / `force_scale`）也读模型意见。**刻意不覆盖场合标签**：`OccasionClassifier` 把标签与档位绑在一起赋值（NEUTRAL 就有两套数字），只换标签会让一次读数自相矛盾；真正改变行为的是拨盘，标签留给手调档。模型读数落在 [0, 1]，所以它能让 bot 完全闭嘴，但**永远压不过手调档的最响设置**——把音量调小是有用的，盖过人工设定的上限不是。`private_topic` 等硬规则不碰：隐私守卫不该是模型形状的东西。
- 未完成语句检测（`completeness`，noul）由模型复核。问题按消息在**异步路径**发出，防抖缓冲持锁时用普通查找读取（`core/turn_decisions.py` 的 `MessageOpinions`）。模型概率直接替换正则总分而不是与之平均——两个关于同一事实的答案取平均，既不是这个读数也不是那个。**边界**：`debounce.py` 里对聚合文本的那一次读数在多片段回合下命中不到预热，仍走纯正则；单片段回合（最常见）完全覆盖。
- 验证：`tests/test_turn_decisions.py` 扩至 24 项，含「模型意见绝不覆盖硬规则」「`decisions=None` 时行为逐项不变」（回归护栏）。全量 pytest 通过。

## v1.9.5 — Jev 决策层（2026-09-22）

- 人设模式新增决策层后端 `decision_backend=jev`：一次 TypeSafe System One（Jev）调用回答「是否开口、怎么回、什么状态、多长、为什么」，选项全部由本插件给定；回复目标只接受本轮消息。无法精确映射或低于 `jev_min_confidence` 门槛即回落本地保守计划（明确请求才回应，闲聊保持安静）。
- 新增 `core/jev_decision.py`（问答与映射）与 `core/integrations/typesafe.py`（传输与契约校验）：违反契约的响应整体拒绝，不重试，重配置作废在途决策；凭据只从进程环境按名读取，不写配置、不进面板、不进日志，非本机地址填密钥必须 https。`core/integrations/net_policy.py` 收拢凭据携带型客户端共用的主机规则。
- 决策证据随诊断可见：会话轨迹标注决策后端与最弱置信度，互联诊断新增「决策层」卡片（端点、模型与实答模型、调用/失败次数、请求 ID、置信度门槛）；新增指标 `jev_decision` 与 `jev_unavailable`。
- 参数与配置面补齐 `decision_backend`、`jev_base_url`、`jev_model`、`jev_api_key_env`、`jev_timeout`、`jev_min_confidence` 六项及参数页展示。
- 修复：Hub 自取消不再误伤回复（不再依赖 Python 3.11 才有的 `Task.cancelling()`，3.10 同样成立）。
- 验证：新增 `tests/test_jev_client.py`、`tests/test_jev_decision.py`、`tests/test_jev_decision_layer.py`、`tests/test_net_policy.py` 及控制台决策层卡片浏览器断言，全量 pytest（含浏览器测试）通过。

## v1.9.4 — 草稿持久化（2026-09-22）

- 草稿随身携带它写的那条消息：生成时把路由、冻结的决策轨迹、日历时间与正文（仅在开启控制台消息内容显示时）存进草稿自己的 `context`，重启插件或消息超出保留窗口后仍可采纳，不再只能忽略。
- 采纳时优先使用内存里的消息；消息不在了就从快照重建同一条记录，写入的 `predicted_topic`、`routing` 与 `decision_trace` 与重启后重建的标注一致，不新增标注字段。
- 快照有上限：每条约 32 KB、每会话最多 512 条且合计 2 MB；装不下的草稿退回旧行为（仍列出，只能忽略），快照只补不改，后台再生成一轮不会让正在审批的页面失效。
- 审批页区分「已失效（只能忽略）」与「消息已不在内存、按快照采纳」，采纳结果回报其中多少条来自快照；快照不出现在任何页面响应里。

## v1.9.3 — 审核加固、回合管道与新封面（2026-09-16）

- 批量审核按每批 20 条提交并显示逐批进度，写请求等待提高到 30 秒，减少大量标注逐条持久化时的超时重试。
- 待审草稿的覆盖、批量忽略与清空确认改为页面内对话框，兼容宿主禁用原生弹窗的沙箱；覆盖已有标注仍须确认。
- 兼容 AstrBot 不允许同源访问的插件沙箱：会话存储不可用时在当前页面保留采纳请求 ID，继续支持请求核对；仅在仍有待确认结果时提示先核对再离开页面。
- 修复局域网 HTTP 下待审草稿采纳因 `crypto.randomUUID()` 不可用而未发送请求；会话存储失败明确提示并保持可重试，避免误报草稿失效。
- 预标注采用完整 JSON 分批和窗口身份映射，准确区分 @Bot 与 @他人；分别报告漏答、重复、窗外 ID 和非法置信度。
- 草稿生成校验代际、最新人工标签与忽略记录；清空后旧结果不能复活，显式重生成不覆盖人工标注。
- 审核写入支持持久化请求 ID、逐项重放及中断对账，前端保存待确认请求并支持刷新后核对；分片索引不再截断保留会话。
- 确定性回归与真实效果验收分离，合成有标签边界集纳入 CI；暂无独立真实人工标签时返回 `not_ready`。
- 实际参与策略消费不可变回合证据，历史 Trace 一次定稿；迟到推断只更新当前解释，发送结果独立补充。补齐 Persona 等待后停止/reset 校验。
- 增强阶段共享截止时间，Provider 调用按用途共享容量并预留回复位置，提供阶段调用量与 P50/P95；取消与队列释放具有回归保护。
- 回合准备、增强与完成移入 `core/turn_pipeline.py`，原生投递完成逻辑并入 `core/native_delivery.py`，保留宿主钩子与配置默认值。
- 同步 PR1：快照保留边类型和必要语义字段，完整 UTF-8 JSON 大小受预算约束，裁剪有诊断。
- 更新插件封面与 AstrBot 市场 `logo.png`。

## v1.9.2 — 前端操作一致性与审批保护（2026-09-15）

- 配置只提交实际修改字段，并校验字段加载基线，防止旧页面覆盖其他页面的新设置；保护保存过程中的编辑及强制应用操作，严格校验数值并展开、定位错误字段。
- 回放标注绑定完整会话与消息身份，取消刷新不会替换编辑对象；慢保存后保留新输入的未保存状态。
- 草稿单条与批量采纳统一审核，校验人工标注版本并保留无关字段；批量按上限分块，保留未完成选择，勾选保持键盘焦点。
- 草稿采纳默认不审核话题；未审核话题与正确话题分别记录，话题评估排除未审核标签。
- 明确显示历史会话目标、配置学习策略来源；修复控制台档位即时刷新、导航取消后按钮状态及分寸台互斥操作反馈。

## v1.9.1 — 审计修复、会话性能与审核体验（2026-09-15）

- 修复作息误判、门控异常放行、已发送尾段身份登记和卸载取消时的状态清理；门控记账统一使用民用时钟，仅成功发送后计入额度。
- 修复学习策略刷新与基线校验、重启后的决策证据保留、机器人草稿身份判定和旧 Provider 接口的预标注模型选择。
- 接通多模态能力探测；无原生记忆钩子时异步预热 selflearning 批准记忆，请求钩子仅使用缓存，忘记操作会使缓存失效。媒体隐私文案只描述已实现的行为。
- 乱序消息与快照恢复采用一致的时间顺序；清扫共用 debounce 活动快照，生成完成后的清扫按 30 秒节流，保留忙碌会话保护。
- 配置面板与草稿审核拆为独立组件，保留保存锁、失败回滚及人工采纳规则；改进各页面加载、错误提示、导航和草稿失效状态。
- 增加元数据、时钟、指标与翻译的一致性检查，补齐浏览器 CI 套件。
- 新增离线阈值建议脚本：读取人工标注导出，样本和独立验证充分时才给出强寻址阈值候选，不自动写入配置。

验证：本地 2218 项测试及 19 项真实 AstrBot SDK 集成测试通过；合并覆盖率 92.31%，主入口 86.49%；Ruff、mypy、发布结构及页面资源同步检查通过。

## v1.9.0 — AI 预标注：模型起草，人工采纳

学习层的真值一直是人工标注，而理由很具体：回复决策本身就是模型的判断，用模型生成的标签去训练它，
是自己给自己判卷。但冷启动是真实的 —— 消息图只留 500 条 / 60 分钟，没人标注就等于永远没有样本。
这一版把「起草」和「标注」分开：模型出草稿，人按保存才算数。

### 草稿是什么

- 新增 `core/annotation_draft.py`：按当前会话的窗口起草 **该不该回** 与 **是否在对机器人说话**，
  外加置信度与一句话理由。**不猜话题归属** —— 那一半在页面上本来就是一键选择。
- 窗口按时间顺序整段发给模型（机器人自己的消息作为上下文保留），但**只对非机器人且尚无标注的消息**起草；
  没被问到的 `msg_id` 不会成为草稿，会被丢弃并计数上报。
- 模型看不到本体的判定：参与档位、分数、结果段都不在载荷里。看过答案的草稿是橡皮图章，不是第二意见。

### 草稿不是标注

- 草稿写在自己的键 `annotation_drafts_v1_<session>`，`topic_annotations_v1_*` 里不会有它，导出、混淆统计与
  学习层都不会把它当成标签。
- 人在回放页按下「保存标注」才产生记录；保存的值与草稿一致时写入 `label_source: "human"` +
  `accepted_from: "ai"` + `draft_confidence`，改过任何一个值就不再标记。
- 标注指标新增 `ai_assisted` 计数，并在样本说明里写明其中多少条采纳了草稿。

### 面板与配置

- 回放页新增「生成 AI 草稿」与「本页全部按草稿填写」：草稿以一行提示呈现（值 + 置信度 + 理由），
  可逐条或整页填入收件人与回复标签，话题仍由人选择，确认后按保存。
- 新增配置 `annotation_draft_enabled`（默认 false）、`annotation_draft_provider`（留空回退）、
  `annotation_draft_limit`（默认 20，范围 1~40）、`annotation_draft_timeout`（默认 60 秒）。
- 新增接口 `POST annotation_draft`；前端 `apiGet` / `apiPost` 支持按调用覆盖超时（面板读 8 秒，
  等模型的那一次用 180 秒）。
- 适配器新增 `draft` 用途与 `draft_provider_id`：回复、氛围、预标注三者各自独立，一个设置不会悄悄顶掉另一个。

### 验证

- 新增 `tests/test_annotation_draft.py`（15 项）：批次只对未标注的非机器人消息起草、机器人与已标注消息只作上下文、
  窗口上限、无正文不成草稿、提示载荷不含本体判定、合法/围栏/纯文本回复、未被问到的 id 不落库、
  单字段也可成稿、置信度截断、草稿不进标注表、采纳写入来源标记、改一个值就撤销标记、无草稿的标注就是纯人工。
## v1.8.1 — 遥测口径修正与窗口上限外报

两处都不改线上行为，改的是**别人读到的数字**：

- `learning_policy_rejected_overlap` 以前在 `apply_to` 原样返回配置时 +1 —— 也就是说，`off` / `shadow`
  这类「本来就不该应用任何参数」的状态每次刷新都会被记成「策略被拒绝」，一个健康的安装看起来像坏了一样。
  现在只有**真的因为 hover/strong 阈值对重叠而整组丢弃**才走这个计数器；其余情况记到新的
  `learning_policy_not_applied`。运行时把原因写进 `last_apply_reason`（`not_applied` / `no_fields` /
  `overlap` / `applied`），调用方不必再猜是哪一种。
- 运行快照新增 `graph: {max_nodes, ttl_seconds}`：本体消息图的保留规则（默认 500 条 / 3600 秒）随快照
  一起外报，学习层因此可以说清「这条消息还有多久就不能再标注了」，而不是自己假设一遍上限。字段是追加式的，
  旧读取方忽略即可。

验证：策略测试 41 项（新增 5 项覆盖三种 `apply_to` 结果与计数器分流）、快照往返 4 项（新增 `graph` 断言）、
`ruff` / `mypy` / 全量单元与集成套件通过。
## v1.8.0 — Shadow A/B 第一阶段：记录策略判定

本体在 `learning_policy_mode = shadow` 时**不改任何行为**，但每条处理过的消息会同时算出
「baseline 会怎么判」和「策略会怎么判」，写进 schema 3 轨迹的 `shadow` 段。

- `core/learning_policy.py` 新增 `shadow_decision`：**精确复现**准入规则而不是近似它 ——
  结构化证据短路（`structural`）、无前置机器人消息的提前返回（`early_return`）、
  环境层加性分数比阈值（`ambient`）。判定与轨迹一起冻结，学习层才能把两边的结论对上；
- 只有 `shadow` 模式记录。`active` 下策略就是运行时，比较等于和自己比；`off` 下没有可比对象 ——
  两种情况写进去，都会给分歧子集塞进一列「一致」的、其实从未比较过的行；
- 策略没有移动准入阈值时返回 `None`：没有可比的东西，就不该记；
- `shadow_decision` 同时进入 `META_FIELDS`，重启不会把已记录的比较退化成缺失；
- `main.py` 里的运行期部分（基线计算、策略折叠、刷新节流、状态查询、shadow 判定）
  已在 v1.7.0 抽到 `core/learning_policy_runtime.py`，本版只在那里加一层委派。

学习层侧配套：`core/shadow.py` 做配对表与 active 门槛，详见它的 CHANGELOG。

## v1.7.0 — 学习策略消费端、旧学习层清理与跨插件契约

### 学习策略消费端（off / shadow / active）

- 新增 `core/learning_policy.py`：读取 Dynamics Learning 发布的策略并决定是否使用。
  默认 `off`（完全不影响行为）；`shadow` 只解析、算出「会改成什么」、不应用；
  `active` 应用且必须通过全部兼容性检查。
- 三项检查，各自挡住一种过期方式：
  - `policy_contract_version`：发布协议版本，不认识就直接拒绝而不是半读；
  - `validated_host_versions`：**成员判定，不是 SemVer 比较**。`1.7.0 -> 1.7.1`
    可能改掉参与度计算或门禁顺序，而策略里每个阈值都是对着旧分布校准的。列表为空表示
    「学习层不知道数据来自哪个本体版本」，按不匹配处理；`active` 要求 host 版本在列表内
    （今天是严格相等），`shadow` 允许不匹配但打 `version_mismatch` 且绝不应用；
  - `baseline_config_hash`：策略假定的基线配置摘要。运营改过其中任何一个参数，
    这份策略的数字就是对着一个已经不存在的基线校准的。
- 白名单：只应用 `ALLOWED_PARAMS` 里的键。**未知键或超出范围的取值会让整份策略不可用**，
  而不是部分应用 —— 策略是一个被验证过的**集合**，离线结果描述的是整个集合，
  只应用本机认得的那部分等于应用了一个没人量过的配置。`shadow` 仍会解析这个子集，
  因为它标记为「部分」之后是有用的观测对象。
- `dataset_fingerprint` 是来源证明，不是兼容条件：默认不因为它缺失或变化而拒绝，
  只有显式配置 `learning_policy_expected_dataset_fingerprint` 时才做完全匹配。
  「人为批准锁定」的正确位置是 `learning_policy_expected_policy_id`。
- 参数注入点在 `_with_learning_policy`，位于配置解析之后、任何读取之前，所以地址度阈值、
  话题阈值与面板的「生效配置」看到的是同一组值，后续的配置热重载也不会把策略悄悄顶掉。
  阈值对（hover < strong）不成立时整组丢弃，而不是应用一半。
- 基线摘要读的是**配置值**而不是路由器的实时属性：实时属性已经带着上一次应用的策略，
  拿它做摘要会让策略在下一次刷新时否定掉自己的兼容性，模式在两个区间之间来回跳。
  `topic_commit_threshold` 在配置里是 `0.0`（表示「推导」），因此按
  `ThreadRouter.configure_topics` 的同一条规则推导；跨仓库测试把两边钉在一起。
- 面板新增「学习层联动」分组；生效配置与已存配置不一致时，被策略覆盖的键单独列出并给出原因，
  而不是报成一个无法解释的 mismatch。
- 修复一处跨仓库耦合：Learning 的 `BASE_POLICY` 认为 `topic_commit_threshold` 默认 0.58，
  而本体的配置字段默认 0.0（由 `topic_join_threshold` 推导）。不修的话每一份发布摘要都对不上，
  `active` 永远不可达 —— 而且看起来像是「运营改过配置」。

### 清理旧 `core/learning/`

旧的插件内学习层与独立的 Dynamics Learning 插件职责重叠：两边都在把标注转成样本、
都在统计错误分布、都在给方向性建议。两份实现意味着两个答案，而运营只看到其中一个。

- 删除 `core/learning/`（sample / stats / store / recipient_learner / builder / candidates）
  与 `scripts/learning_report.py`，以及它们的三份测试；
- `core/learning/candidates.py` 移到 `core/candidate_metrics.py`：它不是学习层的一部分，
  而是离线路由评测与标注控制台读的实时指标，不依赖样本格式、学习器或存储；
- `core/integrations/selflearning*.py` 保持不动 —— 那是 Self Learning 联动，与学习层无关。

### `main.py` 分阶段拆分（第一阶段）

把学习策略的运行期部分抽到 `core/learning_policy_runtime.py`：配置基线计算、策略折叠、
刷新节流与状态查询。边界刻意收窄 —— 解析与兼容性规则留在 `learning_policy.py`，
运行期模块不知道消息怎么被路由 —— 后续两阶段（回合管线、控制台面）可以各自移动。

### 文档

新增 `docs/learning-contract.md`：两条通道、两个互不推导的协议版本、
trace schema 3 的字段表、发布契约的形态、消费侧的三项检查，
以及旧 `core/learning/` 删除后的去向对照表。

## v1.6.2 — Learning Contract v3：候选逐条证据与最终结果

- 决策轨迹升到 **schema 3**（`trace_schema_version = 3`）：
  - 新增 `routing` 段：`selected_topic` 与结构化 `topic_candidates`
    （`topic_id` / `final_score` / `rank` / `evidence`）。候选逐条证据由
    `TopicResolution.resolve` 为**每一个**被打分的候选保留，而不只是胜出的那一个 ——
    「是哪个分项把错的候选排到了前面」问不出只留胜者分解的快照。
  - 新增 `outcome` 段：`final_outcome` / `delivered` / `suppression_reason` /
    `stage`。轨迹是在决策时冻结的，最终结果当时还不存在，所以它由
    `core/outcome_recorder.py` 在各检查点写入节点元数据，并在标注快照重建时重新挂回。
- 新增 `core/outcome_recorder.py`：`not_attempted` / `suppressed` /
  `generation_failed` / `delivery_failed` / `delivered` 五个检查点集中在一处，
  不再散落在 `main.py` 的五个调用点上。投递是终态：只要有一个分片发出去了，
  这一轮就是 `delivered`。
- schema 号改由 `trace_schema_version` 承载。旧键名 `routing_schema_version` 描述的是
  routing 段，而数字描述的是整条轨迹，名字说错了事；读取端兼容旧键，本模块只写新键。
- 标识脱敏同步覆盖候选集：schema 3 在 `routing` 里重复了每一个话题标识，
  只清理 `topic` 段会让「已脱敏」这句话只对两处中的一处成立。
- 运行时快照新增 `plugin_version`（读 `metadata.yaml`，不用字面量），
  学习层据此记录策略是在哪个本体版本上验证的；读不到就是空字符串，那是「无法验证」，
  不是「匹配」。`outcome` 同时进入 `META_FIELDS`，重启不会把已记录的结果退化成缺失。

这一版回答的是一个具体误判：schema 2 里「准入正确但被作息压掉」和「路由根本没准入」
是同一条记录，所以学习层只能把前者也算成路由漏回复。schema 3 之后两者可以分开。

## v1.6.1 — 审查修复：双时钟、门控降级与存储边界

- 修复墙上时钟与单调时钟混用：决策门闩把同一个时间值同时用于作息小时判断和节点热度判断，而节点时间戳来自单调时钟，生产环境下所有节点时间窗比较都偏移约 1.7e9 秒——「还有多人在聊就不自睡」的保护失效、刚落地的提问被判成悬空 45 秒缺口、机器人刚回答过仍会触发 follow_up。现在 `decision_gate` / `daily_rhythm` / `useful_proactive` 显式区分 `now`（民用时钟，用于小时、日期与配额）与 `node_now`（单调时钟，用于节点时间窗），规则与人设两条链路都传入两个值；不传时保持旧行为，单元测试的 VirtualClock 语义不变。
- 修复对话连续性时间衰减溢出：`time_decay` 在间隔超过约 2900 秒时抛 `OverflowError`，异常穿过路由被防抖回调吞成一行日志，该轮消息无判定也不回复（安静群 48–60 分钟窗口即可命中）。指数改为饱和，超出区间返回 0.0。
- 修复客服套话清理误删正文：「希望」模式里每个分组原本都可选，单独一个「希望」即匹配，导致「我希望明天别下雨」被削成「我明天别下雨」、「希望这个回答能帮到你」整条变空。现在要求同时出现被帮对象与受益者。
- 作息自睡分支补上 `rhythm_timezone`：原来只有这一处按宿主系统时区判断，与同文件其余六处不一致，配置时区与宿主不同时会在当地白天进入自睡。
- 门控异常改为保守判定并记录日志：媒体门闩异常按「先旁听」、作息异常在未点名时保持安静、主动配额异常在未点名时不主动；人设路径的门闩异常不再静默跳过全部分寸、隐私与配额约束。
- 记忆与便签输入校验：`/notebook` 与指令入口对时长、日期与文本做有限性和区间校验，`Infinity` 不再能落盘成永久静音；记忆层兜底把单次静音夹在 720 小时内，落盘失败从 DEBUG 提到 WARNING，两处会话缓存加上限（256）。
- Web 面板：读空气的今日计数改为按所选会话统计（未知名不再回退为全局数据）；批注接口在关闭正文显示时脱敏 `decision_trace` 与收件人标识；请求体上限从请求头读取（宿主对象没有该属性）。便签读写的阻塞 IO 评估后保留在事件循环线程：其内存缓存与消息路径（到期提醒、记忆摘要）共享，只把面板挪到工作线程会引入读写竞争，收益不足以换取该风险。空白会话标识不再阻断回退。
- 集成与提示词：Hub 因重配取消在途请求时不再连带取消整条回复（仅当调用方自身被取消才向上抛）；工具回执不再把工具原始输出写进 system prompt，并随会话重置清理；Hub 凭据变量名限定为 Hub 相关名称，配置了密钥时拒绝非回环的明文 http；Hub v1 的 `/context` 响应现在必须回显 `group_id` 与 `user_id`，缺失或不等一律按 `scope_mismatch` 丢弃本次背景数据（此前缺失即跳过校验）。
- 路由：rerank 失败改为带退避的重试（30 秒起、最长 300 秒），不再一次超时即永久放弃；成题门槛只拦截新建话题，明确续接已有话题不再被清空；burst 连通扫描记忆化 pair 分数（80 节点窗口 85,320 → 3,160 次语义调用）。
- 其它：poke 去重标记在发送失败时释放；生成循环 finally 中的会话清理不再顶替 `CancelledError`；`terminate()` 的兜底快照移入 `finally` 并 shield；快照增加总字节预算（4 MB，超出时从最久未活跃会话开始丢弃）；debounce 世代字典按小时回收；批注读取丢弃损坏行而不是整体失败；embedding 零向量不再被当作有效神经向量。

## v1.6.0 — 行为学习层、对话连续性旋钮与短期语义缓存

- 新增 `core/learning/` 影子学习层：把回放人工标注与既有决策证据转成 `LearningSample`，统计各任务的错误分布与因子差异，并对收件人判定给出「权重偏高 / 权重不足」的方向性建议。样本特征只接受证据白名单，不存消息正文；样本数不足时不给建议，且全程不写入任何配置。
- 对话连续性从四个硬编码二元量改为命名权重（`core/dialogue_continuity.py`）：平滑时间衰减取代固定 60 秒窗口，轮次差与竞争对象取代「中间有消息即否决」，并新增「纯反应是否算答上」的旋钮。默认权重经标定与替换前的判定逐条一致，行为零变更。
- 五个连续性分量以 `dialogue_*` 代码写入证据账本，原始值与加权贡献分开记录，学习层因此可以拟合旋钮而不必重新推导语言。
- Embedding 缓存新增有效期（`embedding_cache_ttl_seconds`，默认 1800 秒）与 `warm()`。缓存命中会决定 `match()` 使用神经还是哈希后端，预热已知语料可消除离线回放对淘汰顺序的依赖。
- 新增 `scripts/learning_report.py`：从导出的回放标注生成样本、错误分布与因子报告，`--recommend` 追加影子推荐。
## v1.5.3 — 集成边界收口、共享语义事实与可解释路由

- 新增 `core/integrations/` 集成层：`CapabilityRegistry` 一次性发现 Self Learning、LivingMemory 与宿主 embedding 能力，业务代码不再自行 `hasattr` 试探；历史 Python 兼容方法隔离到 `legacy/`，仅供管理，不参与普通聊天注入。
- 确立原生 Hook 优先：普通 AstrBot 请求不再由本插件调用搭档 `/context` 或长期记忆检索，改由两个搭档各自的 `on_llm_request` 注入，消除重复查询与重复提示；只有绕过宿主请求钩子的内部 Agent 才使用 Self Learning Hub v1。
- 新增 `selflearning_hub_url` 与 `selflearning_hub_key_env` 配置：Hub 只读取 social / jargon / few_shots 背景文本，凭据仅从进程环境读取，不写入配置或面板，配置变更会使在途请求失效。
- 新增不可变 `MessageFeatures`：统一短句、省略、应答、问句结尾、话题起点与称呼等输入事实，缓存有界且按源文本键控，修复元数据缓存污染；各模块原有语义差异、权重与 TTL 保持不变。
- 新增 Evidence Ledger：topic / parent / recipient / participation 四域记录因子原始值与实际加权贡献，只导出白名单代码与有限数值，并明确标注未经概率校准；回放分列话题、父消息与收件人，标识脱敏统一处理。
- 控制台互联面板新增能力注册表，区分「已发现 / 可用 / 已选择」，配置面板同步暴露 Hub 设置；新增集成注册表、请求边界、消息事实与证据账本回归测试。

## v1.5.2 — 引用识别、参与档位与回放容量优化

- 引用消息在重启或原消息离开图谱后，仍可利用平台提供的作者身份识别收件人及对机器人的直接回复，不虚构原消息内容或话题。
- 人设决策接入分寸档位：活跃模式更主动参与公开讨论；懂事、活跃每会话每分钟分别允许 2 次、4 次主动加入，仅成功发送计数，点名与自然续聊不占额度。
- 新增 `replay_message_limit` 配置，默认 500，支持 80–500 条；已归属与未归属消息共用上限，回放页展示保留数量。缩小展示范围不会删除记录，也不扩大模型上下文。
- 同步配置面板、档位说明与使用文档，补充引用身份、参与额度、配置持久化及回放浏览器回归测试。

## v1.5.1 — 全面板视觉与移动端体验优化

- 统一六个面板的页头、导航选中态、卡片层次和操作反馈；手机端主题切换与品牌并排，减少导航区域占用，并增大表单文字。
- 控制台强化会话选中态、指标卡片与操作区，保留长会话标识的两行截断和紧凑高度。
- 参数配置的 `topic_reranker_provider` 改为模型提供商下拉选择，宿主配置页与插件面板均支持；留空仍沿用当前会话模型。布尔配置显示可键盘操作的开关与明确状态，优化分类、编辑提示和窄屏表单。
- 今日读空气突出氛围概览、参与档位与决策记录；分寸台强化参与度调节区与开关状态；记忆小本优化分类、记录卡片和月日并排录入。
- 场景回放优化筛选区、时间线、事件列表与详情弹窗，保留原有筛选、标注和键盘操作。
- CI 浏览器任务增加配置页、次级工作区与全站主题回归，覆盖日夜主题、移动端布局、配置保存与会话切换。

## v1.5.0 — 面板重写：双图层主题与标签工作区

- 六个面板页（console/config/today/manners/memory/replay）重写为双图层样式：`pages/shared/base.css` 收敛为无颜色的纯结构原语，`pages/shared/theme.css` 成为唯一 token 与组件层。新 day/night 调色板（day 背景 `#f5f6f4` / 正文 `#202e26` / 主色绿 `#286548`；night `#0b1419` / `#e8eee8`），旧遗留变量（`--panel`、`--stat-bg`、`--page-wash` 等）统一映射到语义变量，移除纸张纹理，字体栈改为 `Segoe UI Variable Text` 优先。新色值由主题浏览器测试锁定。
- 控制台改为三标签工作区：会话工作台、运行策略、互联诊断以 `role="tab"` 视图切换（页面私有 `pages/console/workspace.js`），面板保持挂载以免轮询丢失输入，支持方向键 / Home / End 键盘导航与 `aria-selected` 同步；console `style.css` 从约 1690 行精简到 133 行。
- today / manners / memory 重写为统一的次级工作区：`wire-card` 卡片布局、会话选择器、参与旋钮按钮、纪念簿标签页（纪念日 / 提醒 / 黑话试验）。新增浏览器契约测试覆盖三页 × day/night × 1366/375 无溢出、夜色卡片底色、旋钮写入与过期读取保护、分寸开关键盘操作与保存提示、纪念簿增忘 / 草稿加载 / 标签方向键导航 / 过期会话响应不回灌。
- `base.css` 纳入全员同步清单（console 不再例外），`sync_page_assets.py` 与发布校验同步更新；`SYNC_INTO_PAGES.md` 说明改为六页发布。
- 响应式收紧：≤600px 概览指标两列、≤360px 单列；console 320px、各页 1366/375 宽度下无横向溢出，触摸目标保持 ≥44px。config 分类页断言宽度调整为 375px 并补充脏值回退与空搜索用例；replay 甘特图新增窄屏响应式检查与无网络重载下的客户端话题过滤用例；console 相关浏览器测试补齐标签页导航步骤。
- 视觉修复：分寸台空的保存提示条不再以悬浮胶囊形式遮挡「社交与作息」卡片；today/manners/memory 的观察会话下拉在窄屏占满整行，选项文本不再被裁剪。
- 修复 Embedding 资源计数在 Python 3.10 及以下把超时记为普通失败的问题（`asyncio.TimeoutError` 与内建 `TimeoutError` 在 3.11 才合并）；测试用 `VirtualClock.advance` 现在会等完成级联沉降并触发窗口内迟注册的定时器，端到端与场景回归在本机 Python 3.10 上恢复稳定。

## v1.4.3 — 参与策略拆分、等待回答状态与有状态回放

- 参与评分从 `AddressivityRouter` 抽出为纯策略 `ParticipationPolicy`：适配器只采集身份、引用、时间、插话数量、语义匹配、线程与 hover 事实，策略不访问 DAG、时钟、模型或正文，也不重复调用身份与收件人推断。默认阈值、全部权重、理由文本与 0.28 hover 上限完全不变，抽取前的 29 组公共结果固化为 `participation_legacy.json`，行为等价由回归锁定。
- 新增结构化证据账本 `Evidence(code, family, strength, source)`：记录实际加减分贡献，按 baseline / recipient / platform / temporal / dialogue / topic 六族求和，决策记录只导出已知 code、family、source 与有限数值。
- 新增只读 `ActiveDialogue` 投影：从 `last_bot_node` 沿 Bot 分片链回溯最初的用户触发消息，记录 `last_bot_was_question`，不新增需要在发送、取消、重置、裁剪时同步的第二份可变状态。Bot 提问后，目标参与者的第一条不间断回答（60 秒内、无句末分隔、其间无人插话）作为结构性证据，可识别 `1.21.4` 这类无任何语义重叠的回答；明确 @ 他人仍在更早层级胜出，未发送的草稿不构成锚点。
- 修复路由证据残留：话题被 burst、待定后续或 LLM 重排确认后，`topic_ambiguous` 与 `topic_not_formed` 会从 evidence 中移除，最终结论与最终理由不再互相矛盾；重排同时补齐 `addressee_ambiguous`，话题提交不改变收件人结论。
- 回放评估改为有状态执行：逐条按生产顺序“过期缓冲 → 对已提交状态评分 → 提交本条决策”，复用 `SessionRuntime.commit_participation`；Bot 消息只作为锚点参与，不评分。报告新增逐条结果与实际状态（pending hover、对话对象、是否等待回答、中间发言者），trace 不再使用占位值。
- 夹具支持逐条期望与确定性时间偏移（`at`），锁定跨消息边界：旁观者连续两句仍为 hover、同一批消息由对话对象发出则升为 strong、对话对象回答后第三方保持 hover、超过 TTL 的 hover 在评分前失效。
- 新增话题与父消息指标：会话内相等关系比较（与标签命名无关）得出 Wrong Merge / Fragmentation 与精确率/召回率，Parent 精确匹配与覆盖率，候选列表另出 R@1/3/5；缺标签一律不计分，`--check` 只在有监督数据存在时约束；收件人混淆矩阵支持按场景分组并输出精确率/召回率。
- 新增资源计数：Embedding 的 provider 调用、超时、失败、无 provider、缓存命中、单飞合并、超限回退与在途占用；上下文构建输出当前/背景/序列化字符数。两者都不包含正文、昵称或 provider 错误文本，也不进入 LLM 载荷。
- 回放隐藏正文时一并脱敏 Bot 消息标识；决策记录补充 `waiting_for_answer`、`last_bot_was_question`、`last_bot_message_id`。
- 新增文档：[参与策略](docs/participation_policy.md)、[路由证据一致性](docs/routing_evidence.md)、[资源观测](docs/routing_observability.md)。

## v1.4.2 — 收件人契约与话题歧义解耦

- 话题歧义不再否决已明确的收件人：路由分别输出 `topic_ambiguous` 与 `addressee_ambiguous`，Addressivity、消息语义与参与判断只读取收件人歧义；旧快照按置信度兼容，聚合字段仅保留诊断与异步升级用途。
- 统一 Bot 身份识别：新增 `BotIdentityMatcher`，平台提及、呼语与讨论对象各自独立判定；单字中文昵称按句首、标点与命令/问句结构识别，`显卡`、`助手席` 等子串不再误判。快路径、消息语义、Addressivity 与人设共用同一实现。
- 支持多收件人：`@小明 群间你怎么看` 同时记录人类与 Bot，显式 @、平台唤醒与呼语合并为一个收件人集合，不再丢弃第二收件人。
- 收件人推断收敛到 `RecipientResolver` 的不可变结果，引用他人但在对 Bot 说话、进行中对话续接等分支保留原有证据与阈值；纯函数调用不修改会话状态、待定缓冲或话题。
- 新增决策记录：普通与人设两条链路输出 schema 2 决策快照，回放详情可展开查看；隐藏消息内容时清空收件人标识、隐去对话对象并只保留中间发言者数量。人设路径在模型决策与参与闸门之后才写入是否回复。
- 新增固定离线回放评估器与合成基准：14 个场景在普通与人设模式各出一份漏判/误判矩阵，报告带配置与夹具哈希、权重版本；启动时断言加载的是仓库根目录实现，避免测到被忽略的嵌套旧副本。CI 增加 `--check` 门禁，比较报告只读且只比较双方都记录过的字段。
- 收件人标注 schema v2：原话题标注四字段保持兼容，新增收件人是否正确、是否对 Bot 说话、收件人与讨论对象 ID、是否应回复及收件人错误类型；保存时快照当时的诊断与决策记录，实时状态变化不改写已标注内容，正文默认不保存。
- 统一 Agent 上下文构建：自有请求与宿主钩子共用一份归属数据，每条背景消息统一截断 1200 字；自有请求只跳过重复的会话归属注入，氛围、自学习、媒体提示与人设钩子保留。
- Embedding 不同文本的在途请求上限为 8，超出立即回退 hashed 而不排队，同文本等待者仍共享请求；重配置后过期结果与异常不能写回当前代次；匹配结果自带 backend 归属，不再依赖共享的 last_backend。
- 话题神经评分不再计算随即丢弃的哈希向量，也不再重复话题画像已完成的时间窗过滤；现有画像缓存、评分阈值与召回范围保持不变。
- 快路径补充：显式“还没说完/等我说完”仍进入防抖，句首昵称之后的剩余内容参与是否快速放行的判断，呼语清理只删除识别到的位置。
- 新增设计文档 [docs/v1.4.2-group-chat-optimization.md](docs/v1.4.2-group-chat-optimization.md)，逐项标注本版落地范围与推迟项（独立参与策略、进行中对话显式状态、结构化证据、话题与父消息指标、Top-K）。

## v1.4.1 — 作息唤醒与输出容错修复

- 修复白天普通晚安导致长时间入睡；记录实际苏醒时间，恢复醒后窗口，并保持强制入睡语义。
- 新增 `rhythm_timezone` IANA 时区设置，统一作息时段、每日配额与失眠判断，留空兼容系统本地时区。
- 决策输出支持一层完整 JSON Markdown 代码围栏，继续严格校验字段、大小和引用目标。
- 回复分段保留中文标点及原英文空格，合并时不再插入多余中文间空格。
- 会话 JSON 损坏、编码错误或读取失败时告警并降级为空状态，保留原文件及 UMO 归属检查。
- 增加单字中文交错对话回放，验证明确引用、@ 机器人及旁观短句的对象边界；词元算法保持保守，等待真实标注数据评估。

## v1.4.0 — 会话路由提速与生成链路加固

- Embedding 与话题 LLM 等待移到会话锁外，显式唤醒走快速路径；标题后台生成，支持在途去重与失败退避重试，过期结果不会覆盖新会话状态。
- 缓存话题画像、仅刷新受影响话题，减少重复质心和关键词计算；优化 DAG 上下文排序，避免重复线性查找。
- 分离 thread/topic 身份，统一称呼识别；父消息检索使用真实交互证据，高置信自然续聊可以回填待定话题，保留未成题引用和对象证据。
- 新增独立的话题加入、歧义和分差阈值，保留旧参数默认行为；配置只在变化时同步，空闲期不再重复序列化与保存面板状态。
- 普通回复默认 60 秒总超时、工具 Agent 与人设完整处理默认 120 秒；超时和取消释放任务与名额，旧任务不会清除新任务所有权。
- 人设桥接不可用时启动降级到规则模式，并在控制台显示原因；主动启用前仍校验宿主能力。
- 情绪与群记事本使用宿主稳定数据目录，文件名追加 UMO 哈希并校验记录身份；旧文件复制保留、不覆盖目标，缺少 UMO 身份的历史记录不自动归属，避免跨会话串数据。
- 补充并发、超时恢复、存储隔离及浏览器回归；限制 pytest 默认收集范围，CI 增加异步静态规则与基础模块类型检查。

## v1.3.12 — 响应提速、强唤醒修复与简化配置

- 参数页默认收敛为 7 项常用设置，增加生效范围提示和高级设置切换；保留全部参数、搜索与未保存输入。模型列表暂时不可用时仍可读取和保存配置。
- 修复较弱后续消息误使正在生成的强唤醒回复失效，以及生成任务启动、收尾时待处理请求丢失的竞态。
- 支持只有 At 组件、正文为空的机器人呼唤，保留防抖合并；@ 他人不触发此补偿。
- legacy 延迟回复将模型生成耗时计入首段等待，减少重复模拟等待，后续分片节奏和配置默认值不变。
- 新版 AstrBot 人格解析器负责会话人格读取，移除桥接器重复读取，保留旧版兼容路径。
- 统一六个页面的日夜配色、导航图标和手机布局，保留现有表单与页面功能。
- 自学习发送后通知使用独立的后台超时预算，避免正常处理被前台读取超时打断；过期回调不再覆盖当前诊断。

## v1.3.11 — 参数分类与主题布局

- 参数页将 82 项设置归入 15 个明确分类，话题参数不再放在“其他”。
- 拆分社交分寸、主动参与、媒体和记忆设置，新增分类跳转及按分类名称搜索。
- 调整桌面双列与手机单列布局；跳转、搜索保留未保存输入，配置名称和默认值不变。
- 插件主题使用独立属性，避免 AstrBot 宿主主题更新覆盖插件的日夜配色，并同步各页面资源。

## v1.3.10 — 话题归属与审计修复

- 成题前保持未知话题，过滤媒体占位与重复内容；回放展示确认后的话题，避免无效话题块。
- 修复话题回填后的歧义状态不一致，保留各分片独立的引用和收件人。
- 语义特征采用有界缓存与预编译正则，减少逐条路由的重复计算；诊断日志不再包含正文及身份字段。
- 配置保存前检查宿主能力，失败或取消时恢复旧值，避免不可用的人设模式落盘；仲裁例外遵循实际阈值。
- 页面首屏提前应用日夜主题，改善资源加载期间的背景闪烁；补齐 HTML 转义。
- 发布检查加入共享页面资产一致性校验，补充配置、路由、隐私及浏览器回归测试，并更正审计报告的宿主鉴权结论。

## v1.3.9 — 设置页优化与面板持久化

- 设置页优化桌面和手机排版，增加设置搜索、全部展开/收起，并记住分组状态。
- 会话消息图、话题归档、统计、氛围和最近判定通过插件 KV 持久化，正常重载自动恢复。
- 每 30 秒保存一次，卸载前保存，清空会话同步更新存储；未发送任务不恢复。
- 恢复时保持 UMO 隔离、换算停机时间，并恢复迟到回复关系；损坏数据跳过处理。

## v1.3.8 — LLM 话题聚合与自动标题

- LLM 辅助覆盖模糊归属和拟新建话题，结合候选摘要及最近对话减少话题碎片；超时保留本地判断。
- 每个活跃话题生成一次简短中文标题，后续消息沿用，归档后保留；重置期间的过期结果不会写回。
- 场景回放显示生成标题，隐藏消息内容时仍使用匿名编号。
- `topic_reranker_enabled` 默认开启；已有显式 false 配置保持关闭。复用 `topic_reranker_provider` 和 `topic_reranker_timeout`。

## v1.3.7 — 流式话题归属与人工纠错

- 模糊消息先暂存，后续明确证据可回填，超时保持未知，避免污染正式话题。
- 启用话题质心、代表消息、候选上下文与边界检测，并加入可选 LLM 复判和会话内历史摘要召回。
- 场景回放支持人工纠错、错误类型统计及 JSON 导出。
- 修复路由测试残留的未使用导入，恢复完整 Ruff CI 检查。

## v1.3.6 — 场景回放时钟对齐与甘特图交互优化

- **回放时间校准**：将对话图谱节点的单调内部时钟换算为绝对真实时间戳（wall time），使消息节点与场景判断事件在甘特图时间轴上准确重合与关联。
- **甘特图交互优化**：为回放色块引入自适应最小宽度（84px）与弹性约束（`clamp`），防止短场景和瞬时事件在移动端与小屏下挤压为不可见细条，提升触控与点击交互体验。
- **端到端契约**：补齐时间换算单元测试与浏览器端响应式布局尺寸断言。

## v1.3.5 — 主题回放与戳一戳 LLM 回复

- 场景回放改为按群聊主题排列的甘特图，强化日夜主题配色；点击色块打开详情，查看开口情况及逐次判断。主题名称遵循内容显示设置，旧判断按时间关联或归入未关联主题。
- 修复回放请求乱序及失败时残留旧详情的问题。
- 插件作者统一为 `ysyhlly`。

- 戳一戳文字回复改用已配置的回复 LLM，根据当前会话上下文和连续戳动次数生成短句；保留戳回与防刷屏策略，移除固定模板词。模型失败或返回空内容时保持安静，重置期间生成的过期回复不会发送。

## v1.3.4 — 品牌定名「群间」· CI 修复与发布契约

### 品牌与文档

- 插件定名「群间 · Chat Dynamics」：`metadata.yaml`、`@register`、插件市场与控制台 i18n 统一新名称与新简介。
- README 重写为用户向文档：快速开始、两种互动模式对照表、常用配置、控制台指令与使用边界。

### CI 修复

- 控制台搭档快照按 `native_request.hooks_available()` 区分 native 分发能力：legacy+exclusive 且宿主钩子不可用时才显示 `native_hooks_bypassed`。
- 单测替身隔离宿主请求钩子：无注册钩子的环境不再误报 native 分发失败；真实分发契约由 integration/ 覆盖。
- 修复戳一戳兼容性测试在真实 AstrBot SDK 下 `sys.modules` 未导入即取键的 KeyError。
- 新增约 90 个行为测试补齐覆盖率门槛：作息状态机、控制台快照、native 请求钩子、主动插话、媒体/平台桥接、群记忆、投递回执与主插件流程。

## v1.3.3 — 今日作息 · 面板视觉 · 搭档互联（首个公开发布版）

### 今日作息

- Keep 晚安 stickers in daily rhythm (media listen no longer skips wind-down); honor `group_memory_enabled=false`; keep native Image/Record instead of flattening to plain text; config page shows quota 0 as 0.
- Default plugin pages to a daytime paper-white UI; keep the previous night observatory as a toggle (`日间` / `夜间`).
- Pass Image/Record to the host model on @/quote: do not swallow addressed media-only turns, attach files on native `tool_loop_agent` / persona agent events, and request understand even when L2 is off.
- Keep `@register` version in lockstep with `metadata.yaml` (`v1.3.3`).
- Keep winding/asleep across local midnight; morning still wakes. Dashboard `status()` follows the same rule.
- Commit brief-wake counts and `brief_wake` state on send (`note_spoke`), not on `evaluate`.
- Let whitelist gap-fill / 晚安 / 早安 override the default no-ambient arbiter gate; cooling, private-topic and energy-asymmetry still win.
- Detect hanging questions behind the current flush tip so live DAG gap-fill works.
- Honor `proactive_quota_per_hour/topic = 0` and `rhythm_day_share_slots = 0` instead of coercing them back to defaults.
- Keep `@register` repo slot empty (5th arg is the update URL, not the long description).
- Do not let `no_gap` veto a rhythm `day_share` act; console quota 0 stays 0.
- Wire group-notebook snippets into rhythm/day-share; implement night self-sleep when `rhythm_allow_self_sleep` is on.
- Add per-session daily rhythm state machine (`awake` / `winding_down` / `asleep_*` / `brief_wake` / `insomniac`).
- Hard split: saying goodnight enters **收束中**, never jumps straight to asleep; cold 20–40min then sleep; hot chat delays.
- Goodnight text quota default 1 (max 2); first wave may reply, later silence; asleep ambient proactive=0; plain goodnight ≠ wake.
- Wake whitelist (@/quote/help/media/command) → one short reply → brief_wake cooldown → sleep again.
- Optional morning hi + day share slots (0–2) using proactive quota; prefer gap-fill/memory; insomnia default OFF.
- Priority: deciding > manners/media > rhythm > quota. Atmosphere prop, not a real calendar.
- Dashboard read_air status + why_silent codes; manners chips for rhythm switches.

### 面板视觉与主题偏好

- 六个后台页面共用颜色、字体、侧栏、卡片和控件样式，统一日夜模式并适配窄屏。
- 日夜偏好按后台账号存入插件 KV，沙箱禁用 localStorage 时也可恢复；跨页保留当前主题，修复旧 URL 参数覆盖选择的问题。
- 保存失败可重试，连续切换串行保存；延迟返回的偏好不会覆盖用户的新选择。

### SelfLearning 互联补齐

- 三类直连能力全部进入主模型背景，保留批准记忆正文与黑话释义，逐一测试 11 个兼容方法名；保留 UMO/用户边界、审批、长度限制以及忘记/静音检查。
- legacy + exclusive 补上宿主请求钩子分发，兼容 SDK 4.16/4.27；事件副本解除停止状态，原事件保持停止。
- 诊断展示输入采集和管理命令入口；原生学习采集、命令权限仍由宿主管理，不重复自动执行。
- 将已适配的关系提示接入主模型请求，限定当前 UMO 和用户；逐搭档跳过原生注入，保留长度限制和迟到结果检查。
- 自管发送成功后异步调用 SelfLearning 的 `on_bot_message_sent`，传入实际送达片段的独立事件视图；失败不采集、写入不重试、卸载取消并等待。
- 诊断增加 `direct_methods` 和 `delivery_hooks`，区分兼容方法名与实际发现的接口。

### @ 双回复

- 接管事件在 LLM 请求钩子再次拦截额外的宿主请求，覆盖 filter 下其它处理器显式发起请求或改写禁止标志的情况；插件自己的 Agent 使用独立请求标记，正常继承人设和请求钩子。
- 补齐 exclusive 模式的默认 LLM 禁止标志，避免停止结果被清空后，@／引用消息同时进入宿主默认请求和插件延迟回复；重复消息拦截也使用同一保护。
- Forbid AstrBot's default @/wake agent with `should_call_llm(True)` (`call_llm=True` on 4.16/4.27). Incomplete/short/`persona_model` @ no longer dual-sends with the host pipeline.
- Discard a pending incomplete-@ debounce buffer when a later complete @ takes the native fast path.
- Observe streamed native @ answers onto the DAG without rewriting `STREAMING_FINISH` into a second send.

### 戳一戳

- Stop classifying QQ poke / 戳一戳 as a media attachment (`[媒体附件]`).
- Treat poke-at-bot as a social tap: short local replies with more variety, optional poke-back, and streak-aware annoyed lines. Poke-at-others stays quiet and is not sent to the vision/media gate.
- Stop the poke event after one reply so the host pipeline cannot send a second copy; never send a spoken line and a poke-back together.
- Leave other plugins' commands alone after AstrBot strips wake prefixes (`/签到` arrives as `签到`); do not take over or decorate those turns.

### 场景回放

- Ship the scene-replay page as a color-block timeline of why the bot spoke or stayed quiet, with no plaintext and optional presence knobs.

### 审计复核修复

- Sanitize UMO filenames (strip `:`) and write mood/notebook JSON atomically so Windows persistence no longer fails silently.
- Map monotonic plugin clocks onto civil local time for daily-rhythm hours; keep wall-clock tests unchanged.
- Persona-model `decision_gate.evaluate` / `note_spoke` use `wall_time()` so morning/goodnight/day-key/mute windows follow civil time; ambient interval math stays monotonic.
- Persist deep cooling as wall-epoch expiry and restore onto the new process monotonic clock so a restart cannot stretch 15 minutes into many hours.
- Keep CHILL_FADE in the 5–7 MPM hysteresis band instead of flapping into FAST_BANTER.
- Release persona `model_admission` if submit is cancelled before the turn is queued; stamp fast-path flushes with debounce generations after `/dynamics_stop`.
- Do not treat noun `结果`, `90's`, or `5'10"` as incomplete; ignore hanging questions that already have a human answer; keep session sweeper alive after prune errors.

### 记忆搭档互联修复

- Discover live companion instances through AstrBot `StarMetadata.star_cls`; inspect Self Learning and LivingMemory independently, and refresh after initialization/reload.
- Distinguish native request-hook integration from optional direct APIs. Expose per-plugin capabilities/errors instead of treating a missing guessed API as a broken native integration.
- Await scoped direct APIs with a bounded timeout, preserve user arguments, retain failure diagnostics, and cancel/await pending IO on unload.
- Consume opt-in approved mood tags before requests without duplicating native companion injection; await slang approval before notebook writes and reject unapproved generic candidates.
- Honor temporary content-part flags when saving owned Agent history, preventing companion memory hints from being persisted again.
- Add companion regression tests and real AstrBot 4.16/4.27 metadata/dispatcher/runner coverage; update existing SDK smoke expectations for the current route set and media opt-in.

## v1.3.2 — 读空气深化 × 有用主动

- Add occasion sub-state `deciding` (schedule/vote/pick/分工); priority conflict/cool > deciding > help > vent > banter; uncertain ≠ deciding.
- Add useful proactive module: gap-fill whitelist (hanging Q / appointment gap / help follow-up / cold memory nudge), tight hour+topic quotas, same-gap-once.
- Cold-field public-memory nudge **lively-only**; missing group_memory degrades quietly.
- Newcomer caution + pace align (delay/length only; never grants more proactive).
- Wire into decision_gate after manners/media/occasion; why-silent codes: 决策中不插科 / 主动配额用尽 / 新人·更收 / 等待缺口闭合.
- Dashboard read_air exposes deciding + proactive_used/cap; manners chips for gap-fill / cold nudge / newcomer.

## v1.3.1 — 媒体读空气

- Add L1 media air gate for image/voice (defaults ON): short labels steer speak/force; uncertain → listen.
- Add L2 understand-reply switch (default OFF) so only strong relevance pushes multimodal to the main agent.
- Privacy-strict default: private/ID-sensitive media skips detail description and memory; prefer silence unless strongly addressed.
- Console/config reuse existing classes for media toggles + multimodal degrade note; why-silent surfaces media reasons.
- Heuristic-first offline path; quiet degrade when vision/STT/multimodal missing.

## v1.3.0

- Add presence knob (`ghost|sensible|lively`) and social manners (relay baton / private field / hyped quota) with conservative defaults.
- Add occasion skin (serious_help / banter / vent / conflict / neutral) and Chinese why-silent reasons on the console.
- Optional selflearning bridge with quiet degrade; mood/topic tags + group notebook (anniversaries / one-shot reminders / slang trials).
- Console gains today read-air summary, partner lamp, presence control and notebook lite — reusing existing visual language (no reskin).
- Config page groups new switches under「你想 bot 怎样」.

### persona-driven interaction

- Add opt-in `decision_mode=persona_model`, an immutable complete-turn context and validated participation decisions using the effective AstrBot persona.
- Use the real main-agent builder/runner for persona, history, tools and attachments; keep legacy as the migration default and fail explicitly when the bridge is unavailable.
- Preserve distinct users' queued requests, invalidate same-user stale drafts, enforce decision timeout/concurrency and ambient-opening budgets, and support decision-only shadow observation.
- Commit only delivered reply content; keep tool execution receipts separate, preserve media tool results and avoid persisting internal decision JSON.
- Fix lost debounced text, missing selected context, short-reaction incompleteness false positives, negated emotion labels, arbitrary emoji fallback and destructive Markdown emphasis cleanup.
- Add real SDK builder/runner contracts for AstrBot 4.16.0 and 4.27.5, and end-to-end offline lifecycle/queue/send regression scenarios.

### UI wireframe appendix

- Add separate AstrBot pages: 今日读空气 / 分寸台 / 记忆小本 (+ 场景回放 P2 stub).
- Reuse console CSS via `pages/shared/base.css`; keep UMO console as observatory with quiet links.
- Extend `read_air` with confidence/thermometer/decisions; notebook `remove_slang` / `mark_done`.

## v1.2.0

- Stabilize UMO-isolated concurrent generation, reset/cooling ordering, and unload cleanup.
- Add bounded input/session retention, shadow observation mode, provider compatibility split, console presets, and privacy-safe diagnostics.
- Add session-scoped state/send locks, epoch barriers, bounded session/text retention, and a single-writer cooling persistence worker.
- Split explicit `reply_provider` and `vibe_provider` while retaining the legacy `provider` fallback; add `shadow_mode`, privacy-aware console snapshots, rate limits, and preset APIs.
- Keep `vibe_llm_enabled=false` as the public default and add a short failure backoff for invalid calibration labels.
- Make pure media events suppress native LLM in filter mode (or stop exclusive events), keep mixed text/media turns, and record successful native follow-up fragments in the DAG.
- Require real SDK smoke collection in CI, add coverage and release-package gates, and redact message content in the console by default.

## v1.1.0

- Honor `ambient_intervention` in filter mode: weak, high-value turns can be handed back to the native agent; hover / cooling / private topics stay silent.
- Persist deep-cooling timestamps in plugin KV so a reload does not unmute a cooled room.
- Default `pipeline_mode=filter`, disable ambient intervention and vibe LLM calibration, skip debounce for complete @/quote turns, and pass media through.
- Treat polite `好的~~` tails as complete, split acknowledgements from low-effort fillers, and stop treating snake_case as Markdown italics.

- Add optional AstrBot EmbeddingProvider access: neural vectors are cached in-process, semantic edges can use cosine once both sides are ready, and hashed embeddings remain the default fallback.
- Replace lexical-only semantic edges with hashed n-gram embeddings plus a synonym-group concept classifier, still without third-party model weights.
- Replace hash-of-reply Emoji with a scene/emotion acknowledgment policy that stays silent for serious, private, technical, and long replies.
- Assign explicit `thread_id`s, add mention and semantic candidate edges, include sibling branches in thread context, and keep a same-user hover queue for re-evaluation.
- Preserve every debounced source message in the DAG, reconcile out-of-order replies, reject cycles, chain bot fragments, and avoid whole-room context fallback.
- Re-evaluate safe-hover turns when the same user supplies a related follow-up within 120 seconds.
- Add session-scoped debounce discard generations so reset cannot re-inject buffered pre-reset input.
- Split Unicode Emoji and media telemetry, add conservative scene/emotion labels, and include the rolling window plus telemetry in LLM vibe calibration.
- Expose telemetrics window, banter/chill MPM thresholds, and WTS feature weights in the admin schema.
- Expand WTS diagnostics with topic relevance, professionalism, question value, unique-speaker participation, five-minute fatigue, and a conservative private-topic boundary.
- Add soft fragment length control, dynamic inter-burst intervals that follow fragment length and group rate, deterministic casual phrasing, and optional Emoji reactions.
- Align runtime configuration validation with `_conf_schema.json`, including upper bounds and strict integer validation for `max_fragments`.
- Treat an explicit `False` from either AstrBot send path as a failed send.
- Add a default-disabled `vibe_llm_enabled` switch, prevent duplicate concurrent classifiers per UMO session, and expose calibration source/count/age in the console API.
- Reject invalid `/dynamics cool` durations instead of silently applying 15 minutes.
- Document exclusive takeover, UMO session identity, media handling, LLM calibration, retention limits, and API response envelopes.
- Add real AstrBot 4.16/current-4.x SDK smoke tests and GitHub Actions coverage.

## v1.0.1

- Added UMO-isolated runtime state, lifecycle-safe task cancellation, successful-send-only bot state, validated configuration, and the plugin console APIs.
