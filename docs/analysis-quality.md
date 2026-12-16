# 盘前盘后检索、数据质量与企业微信完整报告

## GitHub Actions Variables

在 Settings → Secrets and variables → Actions → Variables 配置非敏感参数。现有模型、博查、Tavily、Tushare 和企业微信凭据继续使用 Secrets；无需迁移或展示任何密钥。

| Variable | 默认值 | 行为 |
| --- | --- | --- |
| `NEWS_MAX_AGE_DAYS` | `3` | 手动运行的最大新闻天数 |
| `NEWS_STRATEGY_PROFILE` | `short` | 手动运行策略：`ultra_short` / `short` / `medium` / `long` |
| `ENABLE_FUNDAMENTAL_PIPELINE` | `true` | 启用基本面聚合 |
| `FUNDAMENTAL_STAGE_TIMEOUT_SECONDS` | `20` | 每只股票的基本面总预算（秒） |
| `FUNDAMENTAL_FETCH_TIMEOUT_SECONDS` | `10` | 单次获取及其重试共享预算，上限不超过剩余阶段预算 |
| `FUNDAMENTAL_RETRY_MAX` | `1` | 初次失败后最多重试一次；超时请求仍在运行时由熔断隔离，不并发重试 |
| `ENABLE_CHIP_DISTRIBUTION` | Actions `false`，本地 `true` | 云端接口不稳定，默认关闭；启用后异常、超时自动降级 |
| `ENABLE_REALTIME_TECHNICAL_INDICATORS` | `true` | 校验提供者交易日期、时间戳后更新实时技术指标 |
| `WECHAT_MAX_BYTES` | `4000` | 含分页标记的 UTF-8 消息预算；Markdown 硬上限 4096 字节 |
| `REPORT_SUMMARY_ONLY` | `false` | 显式选择摘要；关闭时保留完整报告字段 |

Variables 优先于兼容的同名 Secrets。新闻变量经独立解析步骤传入分析步骤，其他上述变量直接映射；已有筹码开关映射不重复。

## 定时与手动模式

| 触发 cron（UTC） | 北京时间 | 新闻窗口 | 策略 |
| --- | --- | --- | --- |
| `37 0 * * 1` | 周一 08:37 | 3 天 | `short` |
| `37 0 * * 2-5` | 周二至周五 08:37 | 1 天 | `ultra_short` |
| `17 10 * * 1-5` | 周一至周五 18:17 | 3 天 | `short` |
| `workflow_dispatch` | 手动 | Variables，默认 3 天 | Variables，默认 `short` |

按事件中的 **cron 身份** 判断检索策略；错峰兜底继承原计划的策略，不按启动时钟猜测盘前/盘后。超过有效启动窗口的自动任务只发送调度异常提醒，不再执行过期分析。修改 cron 时须同步 `scripts/resolve_news_policy.py` 和测试；未知定时表达式会明确报错，避免默默选错模式。交易日检查、手动强制运行及 full / market-only / stocks-only 模式继续保留。实际新闻窗口沿用 `min(策略窗口, NEWS_MAX_AGE_DAYS)`。

新闻沿用原有时效和相关性过滤；同标题副本按日期、官方来源及相关性择优，另按文章 URL（忽略追踪参数、片段）去重。来源、发布日期和原文链接进入新闻上下文。原日期不可确定的新闻仍沿用已有未知日期策略，不能据检索时间伪造发布日期。

## 基本面及权限证据

优先使用现有 AkShare 适配器取得最新已报告期的营业收入、归母净利润、扣非净利润、经营现金流、ROE 和资产负债率；PE / PB 复用已取得的行情估值。财报金额按明确指标名匹配，避免把同比比例或每股数据当作总额。

财务核心先保存，再获取业绩预告、分红及股东披露。可选接口超时不丢弃财务核心。AkShare 缺项时，复用已配置的 TushareFetcher：`income`、`cashflow`、`fina_indicator` 逐接口降级，保留每字段来源、报告期、缺失原因和接口权限状态。补齐只接受同一报告期，拒绝未来公告和未来报告期。未知报告期的数据不能与另一来源拼成同一份财报。

Tushare 官方文档列明 [财务指标](https://tushare.pro/document/2?doc_id=79) 和 [现金流量表](https://tushare.pro/document/2?doc_id=44) 至少需要 2000 积分。**Token 存在不代表有接口权限**。云端日志 `Financial fallback ... endpoint=... permission=...` 和基本面上下文 `tushare_permissions` 记录实际调用结果：`accessible`、`permission_denied`、`failed`、`not_configured`、`not_checked_budget_exhausted`。`accessible` 表示该请求未返回权限错误，数据仍可能为空；超时或网络失败不能解释为权限不足。现有拒绝权限缓存继续生效。

本地开发和离线测试不读取真实 Token，不执行真实权限探测；实际账户权限应以云端运行证据为准。缺失财务值保持 `None` / `N/A`，禁止 AI 补写或将其当成 0；真实 0 和负利润保留。日志使用英文且不输出凭据。

## 行情质量及降级

检查提供者交易日、日期和时间戳一致性、未来时间、非有限数、异常涨跌幅、价格与昨收推算涨幅、OHLC 范围，以及备用来源价格和涨幅一致性。两来源价格差不超过 1%、涨幅差不超过 0.3 个百分点才可能通过；A 股大于 35% 的变动按异常保留不确定性，上市初期等特殊情形也不会自动变成高置信度。

备用行情检查最多等待 2 秒；筹码每个接口最多等待 3 秒，总预算 5 秒，并复用超时工作线程隔离。无有效来源即继续分析并注明数据不足。指标计算拒绝未知日期、旧交易日、未来日线及乱序数据；缺少成交量、金额或涨幅不补 0。

关键行情未验证时，个股输出低置信度、50 分中性观察及观望建议，移除具体仓位和狙击点位。指数数据同样附带验证状态；市场评分未验证时保持 50 分中性并清除结构化具体仓位。缺少提供者时间信息时即便两个价格接近，也不会判为已验证。API/Web/Desktop 继续使用已有结果结构，增加验证元数据；不添加新页面、CLI 参数或迁移。

行情适配保留新浪日期/时间、腾讯第 30 字段时间戳，以及 Tushare 旧版日期/时间。Tushare Pro 实时行情使用官方 [rt_k](https://tushare.pro/document/1?doc_id=372)，显式请求默认不返回的 `trade_time`；该接口需单独开通权限，失败时沿用旧版降级，不再调用不存在的 `quotation`。接口名错误与真实权限不足分开记录。实时成交量统一为股，不将旧版新浪成交量再次除以 100。

交叉验证优先复用本次字段补齐时取得的完整备用行情，不借用其时间戳冒充主源时间。Tushare 旧版与新浪视为同一底层行情源；Efinance 与东方财富同理，不构成独立验证。备用请求共用 2 秒预算，单源最多 1 秒，失败继续尝试其他源。不同交易日的补充字段不合并。

盘中仍校验时间戳与时效；盘后、周末、节假日和盘前，只有提供者时间达到最近有效交易日的交易所收盘时点（允许 60 秒发布误差），才可复用收盘快照。旧交易日或尚未收盘的快照不因“休市”而通过验证。两源必须同时满足同交易日、时效及价格一致性要求；未知日历或时间仍降级。日志记录交易日、底层来源及各备用源失败原因。

### 盘后指数、新闻与乖离率补充修复

A 股大盘的腾讯、 新浪数据复用个股行情的解码器，各用一次请求取得六个带交易所前缀的指数，保留提供者日期、时间、昨收和真实成交额；上证指数 `sh000001` 不会落到平安银行 `sz000001`。指数路由保留已配置 TickFlow 优先入口，随后优先尝试腾讯、 新浪和 Yahoo，再沿用其他提供者。原有共享 12 秒、单提供者最多 4 秒、超时请求隔离继续生效；直连接口设置 1 秒连接、2 秒读取超时。返回不完整、跨交易日、尚未达到收盘时点或两源不一致时，继续标记未验证。

Yahoo 指数历史窗口由 `2d` 调整为 `5d`；不足两根有效日线时最多再查一次 `1mo`。只接受最新交易日一致的整份补查结果，不拼接旧窗口的昨收，不将重复、无效收盘价当作前一日。仍缺昨收时涨跌幅、振幅保持缺失；Yahoo 不提供的真实成交额也保持缺失，不用价格乘成交量估算。日志增加有效行数、最新/前一日及缺失字段，方便区分接口没返回和字段不全。

应用商店详情、推荐页以及“明日必涨／板块有望爆发”式预测填充不作为市场新闻；目标价问答和明显二次 AI 稿不作为研究证据。相同准入规则也应用于合并后的本地资讯，防止被缓存重新带回报告。关于应用下载量、营收等正常经营事实的新闻继续保留。原始日期未知的分析背景仍标为未知，不补造日期。

严格时效维度（个股最新消息、公告、普通股票风险排查）在完成日期、相关性、质量过滤后为空，或首个搜索引擎失败时，最多尝试一个备用引擎。`max_searches` 保留既有维度覆盖，6 个维度最多额外产生 3 次备用检索；单引擎超时和个股取消检查继续复用。正常有效结果不额外搜索，180 天分析背景不因为空无限换源。未找到可采信材料只代表本次覆盖有限，不能当作“已排除全部风险”。

MA5 乖离率按带符号数处理。负值表示低于均线，关注支撑、下跌及破位风险；不会因取绝对值而解释为追高，也不将负乖离判为安全买点。中英文、普通分析和 Agent 公共后处理均使用同一分类，修正冲突的结构化状态及乖离率检查项，保留原始模型文本。缺失乖离率在提示词中显示 `N/A`。既有评分策略、AI 模型路由及其他检查项不变。

六个指数即使已经交叉验证，关键市场宽度或成交额缺失时，也不进入方向性模型报告，市场评分保持中性占位并隐藏具体仓位。对已经取到但未验证的板块榜，报告明确说明“已取得、尚未核验”；不再统一描述成完全没有数据。接口权限不足和云端网络失败仍会导致降级，本次修复不保证每轮都能取得完整市场数据。

历史日期的复盘正文及提示词不因当前运行器处于盘前而被改写；当日盘前仍使用开盘观察口径。A 股完整性门槛检查关键涨跌家数、涨跌停家数和成交额，平盘家数未知时保持未知，不补 0；其他市场沿用原有指数验证与评分路径。盘后测试固定市场时间，避免测试结果随 CI 的启动小时变化。

## 企业微信长报告

`generate_wechat_dashboard` 和 `generate_single_stock_report` 保留完整业绩预期、新闻舆情、风险、催化、买入点、止损位、目标位及持仓建议，风险和催化列表也完整保留。传输按单只股票、章节、段落、换行或完整句子逐层分段，所有分页标记计入 UTF-8 字节预算。任一段失败会继续尝试其余段，最终返回失败状态。

单个不可分割句子超过预算时，企业微信无法同时满足完整句子和 4096 字节硬限制，自动上传完整 `stock-report.txt` UTF-8 附件；上传失败明确返回失败，不截断句子。Text 类型仍限制为 2000 字节预算。明确标记为“结构化数据附录 / Structured Data Appendix”的系统内容只从推送副本隐藏，内部原始报告和已解析结果继续保留。

本地、Docker、API 和桌面端均复用 Config 默认值和现有通知发送器；只有 Actions 通过 cron 自动覆盖新闻策略。无需更换 AI 模型或企业微信配置。

字符串报告与可选 Jinja 微信模板均保留完整字段及列表。未验证行情集中展示一次风险提示，隐藏买卖点与仓位块，显示具体缺失原因和行情交易日。报告附检索结果的原始标题、来源、发布日期和链接；未知发布日期保持未知。研报及业绩检索仍为 180 天背景窗口，单独标为“研报/业绩背景”，不冒充近期新闻。来源只取实际进入分析的检索证据，不取 AI 生成的链接；Agent 结束后的补查不计入该次来源。

## 云端手动验收

在 Actions → 每日股票分析 → Run workflow 选择优化分支。`stocks-only` 明确不执行大盘；只测大盘选 `market-only`，同时测个股和大盘选 `full`。非交易日测试需勾选 `force_run`。这些模式会调用真实业务接口并可能使用现有生产 Webhook，人工验收前应确认测试范围和推送目标；仓库级 Secrets / Variables 会被各分支共享。离线 CI 不需要业务 Secrets，也不启动日分析工作流。

## Offline verification / English configuration notes

### 盘前边界与运行诊断

盘前和非交易日优先从已保存的最新两根完整日线构造收盘快照，严格检查日期、OHLC、昨收及实际来源；不把交易所收盘时刻冒充提供者时间戳。当前日集合竞价作为另一份观察保留，不混入前一交易日指标。日线快照仍须经过独立来源验证，无法确认时继续中性降级。AkShare 日线底层来源不明确时不凭包装器名称认定独立。报告分别列出期望交易日与上游实际日期/时间。

指数的无效零点价格改为缺失；全零市场宽度、未形成的成交额、领涨领跌重复且全平的占位榜不作为市场事实。未验证大盘生成确定性的数据显示说明，不使用模型生成的仓位、评分理由或交易计划。正常已验证行情继续使用原有模型路径。盘前使用开盘观察口径，报告时间使用市场时区，中文个股通知使用北京时间。

批量任务返回值仍只包含成功分析，失败股票以独立失败清单展示，不记为观望、无评分、不进入回测。全部失败时也保存失败说明；如开启通知则发送失败清单。消息长度预算与分段规则保持不变。Tushare 的频率超限按限流处理，不再进入长期权限熔断；明确无访问权限仍按权限不足降级。

公共大盘上下文在批量预取阶段按市场和目标交易日各准备一次，再启动个股计时，不占用每只股票的 `PER_STOCK_TIMEOUT_SECONDS` 预算。预取仍受现有超时和工作线程隔离约束；准备未完成时，本轮个股使用“无公共上下文”继续，不再次进入生成锁。失败清单移到汇总报告开头，首段即可看到未完成的股票。

指数不会因首个来源返回一条记录就停止补源：所有来源共用 12 秒等待预算，单源最多 4 秒，保留每个指数的一整行来源数据，不跨日拼接字段。A 股六个主要指数未完整覆盖时，即便其中一个已验证，也不会启用市场评分。独立验证继续要求实际来源、交易日及有效时间戳；完整收盘日线按交易所收盘边界判断，缺少时间的盘中行情仍不通过。日线与实时行情、实际数据日期及来源分别展示，缺失值保持缺失。振幅由有效最高、最低及昨收计算，不能用默认 0 占位。

通过验证的个股同样展示期望交易日、提供者日期/时间和主备来源；验证成功不会隐藏证据。盘中、午间休市与收盘集合竞价使用“盘中观察”，避免在收盘前使用全日复盘口径。

交易所已收盘后，仍在十分钟时效窗口内的尾盘快照也必须满足收盘时点证据；例如 15:03 不能把 14:57 快照当作完整收盘。该要求同时适用于个股和指数，保留原有 60 秒发布误差容忍。

公司新闻维度拒绝无直接公司关联的填充消息、其他代码的负面标题、乱码、AI 目标价二次稿及标题明确指向旧年份的无日期研报；不补造发布日期。检索材料不足会明确保留为空。

无日期研报标题中的 `YYMMDD` / `YYYYMMDD` 分隔日期也用于识别过期材料，股票代码本身不当日期，标题日期不回填为发布日期。市场新闻额外排除入门问答、股池营销及明显情绪化标题，多个检索词的结果统一去重；原始来源、日期和链接仍保留。

GitHub 定时只运行默认分支，手动选择优化分支不会更新 main 的定时任务。运行标题保留实际触发 cron，漏跑检查不会把延迟的盘后任务计作盘前任务。运行摘要记录事件、cron、分支、提交、新闻策略、成功/未完成数量及企业微信 API 接受段数；接口接受不等于客户端确认收到。

企业微信逐页记录 `delivery_id`（本次发送）、`report_id`（内容标识）、`page`、UTF-8 `bytes`、完整内容 `sha256` 及 `accepted` / `failed` / `unknown_transport` 状态，不记录正文或凭据。网络超时不自动重发，以免接口已受理但响应丢失时重复推送；其余页继续发送。对照页码和内容摘要可区分同一页重复发送与不同页。Actions 摘要只读取普通日志，并按发送与页码去重，避免普通和调试日志造成双倍计数。分页上限仍包含页码标记。

### 纯 GitHub 定时兜底

`每日股票分析` 保留 08:37 / 18:17 主计划，增加盘前 08:47、08:57 和盘后 18:27、18:47 两轮错峰兜底，均为北京时间工作日。周一盘前继承 3 天 / `short`，周二至周五继承 1 天 / `ultra_short`，盘后继承 3 天 / `short`。不增加平台、长期 Token 或业务配置项。

所有日分析继续共用 `stock-analysis` 并发组。任务在安装依赖前用 `github.token` 的 Actions/Contents 只读权限检查同一计划时段的运行和步骤记录；已进入分析、已尝试发送异常提醒的时段，不再自动重跑，即使上次超时、失败、只发送了部分消息，或人工点击了 Re-run。依赖安装等在进入分析前失败，可在有效窗口内由兜底接替。旧运行标题没有 cron 身份且当天已尝试执行时，保守跳过并在摘要提示人工核实，不根据启动小时猜测其模式。

以触发 cron 和 GitHub 运行创建时间定位计划时段，执行前再次检查实际时间。盘前最迟 09:00、盘后最迟 19:17 开始；自动任务整体超时上限 30 分钟。严重延迟、跨到周末时不添加 `--force-run`，只复用现有企业微信发送器发送简短的调度异常提醒，并让该次 Actions 保持失败状态。平台未提供原始计划日期，跨多个 cron 周期的延迟无法精确还原最初触发日；这些过期运行不会作为历史补报执行。

自动任务还检查业务日志：部分股票失败、没有报告证据、已配置企业微信但没有 API 接收记录、分段发送失败或状态未知，都不能仅凭 Python 返回 0 判为成功。当天合法休市明确标记为跳过，不要求推送。已开始分析但后来被平台硬超时/取消的任务，最终步骤可能来不及发提醒；不会因此自动重复整轮分析。手动 `Run workflow` 保留原模式与 `force_run`，不参与自动时段去重，运行前须自行核实是否会重复发送。

只读 `Analysis schedule diagnostics` 工作流仍在北京时间工作日 10:07、20:07 检查，也可手动运行。它读取分析与业务验证步骤，`completed_or_closed` 只表示验证通过或合法休市，不能证明群客户端收到消息；仅有绿色运行、没有步骤证据时标为未验证。缺失、失败或仍在运行会使检查失败；检查自身不调用业务接口、不发送通知、不补跑。

额外兜底仍依赖同一 GitHub 调度，不能保证准点或完全不漏跑。仅推送优化分支不会改变 main 的定时任务；需要审核并合并 PR 后，默认分支才会使用这些计划。离线 CI 可验证逻辑；自动调度验收需合并后观察主计划或兜底记录、业务摘要和群内实际接收。出现异常可在 main 对合入提交做 revert PR，或临时停用日分析工作流；关闭 Actions 会同时停止主计划和兜底。

Completed daily bars retain their real dates and sources without fabricated provider timestamps. Current-day auction observations remain separate. Independent cross-checks still gate confidence. Invalid zero index prices and empty/placeholder breadth and rankings remain unavailable. Unverified market reports use deterministic observations with no model allocation; verified quotes retain the model path. Incomplete stocks appear separately without scores or backtest records. Rate-limit errors no longer cause permission quarantine. Company evidence rejects unrelated negative headlines, garbled text, secondary AI target-price pages and explicitly old undated research. Clocks and pre-market language follow the market session.

Shared market context is prepared once per market/session before individual stock deadlines start. A timed-out preparation remains unavailable for that batch instead of restarting under every stock's budget. Incomplete targets appear near the report header. Index sources share a 12-second budget with at most four seconds per source; partial coverage is supplemented using complete source rows, never mixed across sessions. All six CN main indices must be covered before market scoring can be enabled. Reports retain actual dates, snapshot types and sources; amplitude is derived from valid high/low/previous-close values. Verified stocks also expose both feeds and provider time. Intraday, lunch and closing-auction reports use observation headings.

Market searches reject educational Q&A, promotional stock pools and sensational filler, then deduplicate across queries. Undated research with a clearly old compact date in its title is rejected without inventing a publication date. Each WeChat page logs a delivery ID, report ID, page number, UTF-8 byte size, SHA-256 and outcome without logging text or credentials. Transport uncertainty is not automatically retried. Summaries exclude debug duplicates and count unique delivery/page outcomes; API acceptance still does not prove client receipt.

After the exchange close, a still-recent intraday timestamp is insufficient evidence of a completed session: a 14:57 snapshot checked at 15:03 remains partial. Both stock and index cross-checks enforce this boundary while retaining the existing 60-second close-publication tolerance.

The read-only schedule diagnostic checks weekday expected runs at 10:07 and 20:07 Beijing time, using only the ephemeral GitHub Actions token. It never dispatches analysis or business notifications, needs no business Secrets, and itself depends on GitHub scheduling. Run summaries distinguish scheduled/manual branches, partial results and API acceptance. A successful request does not prove client receipt; neither this check nor GitHub cron guarantees punctual delivery. New schedules take effect only after review and merge into the default branch.

The configuration table above uses the exact environment keys for local, Docker and Actions deployments. Scheduled news retrieval is resolved from the event's cron identity: Monday pre-market uses 3 days / `short`, Tuesday–Friday pre-market uses 1 day / `ultra_short`, and post-market uses 3 days / `short`. Manual dispatch honors Variables. Existing Secrets and model routes are preserved.

Financial stages default to 20 seconds, fetches to 10 seconds, and one retry after failure. Financial core data survives optional endpoint timeouts. Tushare permission evidence is endpoint-specific and only available when the configured cloud runtime performs requests. Missing financial values remain unavailable; they are never fabricated or substituted with zero. Quote verification requires provider-side session evidence plus a bounded backup comparison. Unverified quotes produce low-confidence, neutral results without position sizing.

WeChat reports retain complete narratives, paginate by sentence within UTF-8 byte limits, and fall back to a complete text attachment for an indivisible oversized sentence. System appendices are hidden only in the public copy.

Provider timestamps survive the Sina, Tencent and Tushare adapters. Pro quotes use the documented `rt_k` endpoint and explicitly request `trade_time`; its separate entitlement is not implied by a valid Token. Legacy Sina volumes remain in shares. Invalid endpoint names are not classified as permission failures. Independent feed checks reuse acquired quotes, distinguish wrappers sharing an upstream feed, reject cross-session supplements, and share a two-second network budget. Completed-session snapshots can be reused after hours only with exchange-close timestamp evidence; intraday staleness checks remain strict.

Both legacy and Jinja WeChat reports keep complete fields. Unverified results show one main notice and no entry/position block. Retrieved source titles, original publication dates and links are retained; historical research/earnings background is labelled separately. Agent sources are captured from tools used during analysis, not from later persistence-only searches. Manual `stocks-only` excludes market review; use `market-only` or `full` to test it, with `force_run` on a closed day. Manual integration runs can use real API credentials and production Webhooks; offline CI does neither.

Run the focused offline checks from the repository root:

```bash
python -m pytest tests/test_analysis_schedule_policy.py tests/test_analysis_data_integrity.py tests/test_wechat_complete_reports.py
python -m pytest tests/test_quote_provider_validation.py tests/test_report_source_provenance.py
python -m pytest tests/test_intraday_delivery_followups.py tests/test_premarket_quality_followups.py
python -m pytest tests/test_analysis_schedule_recovery.py tests/test_analysis_schedule_policy.py
python -m pytest tests/test_postclose_data_recovery.py
python -m pytest tests/test_fundamental_context.py tests/test_fundamental_timeout_guard.py tests/test_fundamental_adapter.py tests/test_fundamental_adapter_contracts.py tests/test_chip_distribution_manager.py tests/test_search_news_freshness.py tests/test_notification_sender.py
python scripts/generate_notification_actions_env_table.py --check
```

Tests simulate providers and HTTP responses; no live AI request, real Token, or real webhook is used. Long Chinese text and attachment tests provide reproducible report evidence without sending acceptance messages to production groups.

The GitHub-only recovery stays in the existing daily workflow: primary slots at 08:37/18:17 Beijing time, backups at 08:47/08:57 and 18:27/18:47 on weekdays. Backups preserve Monday/Tuesday-Friday news policies. Read-only run/step metadata plus the shared concurrency group prevent automatic replay once analysis or an operational alert has been attempted, including reruns and partial/uncertain deliveries. Setup failures before analysis may recover within the window. Incomplete GitHub API reads fail closed; ambiguous legacy titles require manual review.

CN index recovery reuses the stock quote decoders in one Tencent batch and one Sina batch, preserving explicit exchange symbols, original timestamps and actual amounts. Configured TickFlow remains first; the direct feeds and Yahoo precede the slower fallback providers. The 12-second shared/4-second per-provider budget and quarantine remain; direct HTTP uses 1-second connect/2-second read timeouts. Yahoo uses `5d`, with at most one `1mo` recovery when the prior valid bar is missing; only an entire frame ending on the same latest session can replace the first result. Missing prior close, change or actual turnover stays missing. Index history logs include valid row count, dates and missing fields.

Store listings, promotional market predictions and target-price Q&A are rejected before context admission, including after persisted-intelligence merging; legitimate business news about app metrics remains eligible. Empty or failed strict news dimensions try at most one alternate engine after all filters. Existing dimension coverage is preserved (up to three additional requests across six CN dimensions), with cancellation and provider timeouts unchanged. Valid primary results and analytical background do not cause unnecessary retries. Signed negative MA5 bias is described as downside/support risk, never as positive chasing or a confirmed safe entry; bilingual prompts and shared classic/Agent postprocessing agree while raw model text remains intact. Even verified indices cannot enable a directional review, high market score or position sizing while critical breadth/turnover fields are missing. Obtained but unverified sector rankings are identified explicitly. No new configuration, platform, credential or database migration is introduced.

Start deadlines are 09:00 and 19:17; scheduled jobs have a 30-minute timeout. The window is rechecked after setup. Expired runs send an operational WeChat alert through the existing sender, stay failed, and never force a stale weekend analysis. GitHub supplies the cron but no original planned date, so multi-cycle delays cannot be dated exactly. Business verification distinguishes accepted pages, partial failures, unconfirmed delivery and legitimate market closures; manual dispatch behavior is preserved. Hard cancellation can prevent final alerts. The independent diagnostics workflow remains read-only and does not equate green checks with client receipt. No new Secrets, Variables or runtime Config settings are required. All schedules still depend on GitHub, and only take effect on the default branch after PR review/merge. Roll back through a revert PR, or disable the daily workflow temporarily to stop all its slots.

Historical review text and prompts are not rewritten by the runner's current pre-market clock; current-session pre-market observations remain phase-aware. The stricter CN completeness gate requires directional breadth, limit counts and actual turnover; unknown flat counts stay unknown rather than becoming zero. Other markets retain their existing verified-index scoring paths. Recap tests use explicit market times so CI start hours cannot change their expected phase.


### PR 审核后的质量边界补充

未验证的个股会同时清除多策略买入信号、模型置信度、行动检查清单和建议型技术叙述；阶段行动块重建为等待验证，原始模型响应继续留在内部。两套报告渲染器、单股通知及已有结果 JSON 使用同一份处理结果，不靠模板隐藏冲突建议。

大盘统计保留原始交易日期、最早提供者时间和底层来源。来源缺少日期、多个交易日混合或缺少实时有效时间时，不能用请求接收时间补造。Tushare 日线只沿用返回的 trade_date，rt_k 显式请求 trade_time；新浪、东财和 TickFlow 同样保留原始证据。市场复盘在现有管理器内使用 12 秒共享、单源最多 4 秒的验证预算；传统统计调用保持原路径。两份独立来源统计必须同交易日且有效，家数差异不超过 max(2 家, 5%)，成交额差异不超过 3%，否则保持未验证。相同底层来源的不同包装器不能互相证明。统计元数据通过 statistics_verification 附加保存；指数验证不能替代统计验证，未验证的宽度/涨跌停维度也保持 50 分占位、available=false。

有日期列的财务表若只含未来或无效报告期，返回缺失，不回退首行；未来/未知公告日期也不能充当已披露事实。日期列优先级固定，另一列的较早日期不能掩盖未来报告期；聚合入口再次拒绝未来报告期。无日期字段的非财报表维持原有兼容行为。以上均不新增配置、平台、凭据或数据库迁移。

After PR review, unverified stock results also suppress strategy buy signals/confidence, model action checklists and advisory technical narratives. Phase decisions are rebuilt as wait-for-verification guidance; raw model responses remain internal. Both report renderers and existing result JSON use the same guarded result.

Market statistics retain their actual session, oldest provider timestamp and underlying feed. Receipt time never supplies missing evidence, and mixed/unknown sessions remain unverified. Tushare daily data retains returned trade_date; realtime rt_k explicitly requests trade_time. Sina, Eastmoney and TickFlow metadata follows the same rule. Market reviews cross-check aggregates inside the existing manager within a shared 12-second/per-source 4-second budget; ordinary callers retain the existing routing. Two independent, valid same-session feeds must agree within max(2, 5%) for counts and 3% for turnover. Wrappers of one upstream feed are not independent. Additive statistics_verification metadata survives report persistence. Verified indices cannot validate stale breadth/turnover, and unverified breadth/limit score dimensions stay neutral and unavailable.

Financial tables with explicit period columns but no eligible reported row return unavailable, never the original first row. Future/invalid announcement dates are excluded; secondary date columns cannot override an invalid authoritative period. The aggregation boundary also rejects future report periods. Non-financial tables without period columns retain their previous behavior. No new configuration or migration is introduced. Offline regressions in test_postclose_data_recovery.py cover these boundaries without real requests or production messages.

A 股复盘才启用统计交易日交叉验证；港、美、日、韩、台市场保留原有统计调用契约，不套用 A 股日历或预算。Only CN reviews enable statistical session cross-checking; HK/US/JP/KR/TW callers retain their existing statistics contract and do not inherit the CN calendar.

行情未验证时，系统上下文中的真实数据缺失说明仍保留；阶段动作不会沿用模型自由文本。已符合最终观望动作且通过结构校验的 Agent 事实审计链保留，与最终动作冲突的审计不作为公开结论。Runtime context data limitations survive quote downgrades; model-written phase instructions do not. Canonical Agent audit chains already ending in watch are retained, while conflicting/invalid audits cannot describe the public final action.

### 手动 full 实测后的修正

盘前/休市选择已完成日线时，保留同一交易日、已到收盘且价格/涨跌幅一致的备用快照中的 PE、PB、量比和换手率。每个字段携带实际来源、日期和提供者时间；缺少证据、集合竞价、收盘前快照或跨日数据不补入。日线本身仍不伪造实时时间戳，价格交叉验证不代表估值字段也经过双源验证。补充字段未采用的原因会在报告中披露。

AkShare 财务摘要明确标记年初至报告期末累计及 CNY；其他未证明的财报口径保持未知。微信与单股/完整报告共用结构化财务核验区，固定展示收入、归母/扣非净利、经营现金流、ROE、资产负债率、报告期、币种、来源及缺失原因，真实 0 与缺失分别显示。模型摘要不能替代该核验区。

新闻准入排除财经首页、栏目页、股票代码/主营业务百科、通用自动估值页面及公司检索中的泛市场早报。检索日期与原始发布时间/文章 URL 日期冲突时不纳入；搜索标签不能刷新旧文。普通和 Agent 在保存结果前共用事件证据检查：利好/负面事件必须有窗口内同日期公司来源及对应事件依据；主营业务介绍、未检索到风险与无来源催化不充当事件。技术/估值风险保留，检索限制单独标记核验截至时间；原始模型响应不改写。市场复盘文章标为观点，不能冒充新增事实催化。

Tushare 历史统计按已确认的 `trade_date` 获取全市场日线，不使用 `rt_k` 的股票通配符，也不重复远程查询已知交易日。达到单次 6000 行上限时至多追加一页，重复股票或仍达到分页上限时拒绝冒充完整统计。参考 [历史日线参数](https://tushare.pro/document/2?doc_id=27) 和 [实时日线参数](https://tushare.pro/document/2?doc_id=372)。共享 12 秒、单源 4 秒预算与独立来源核验不变；接口权限或网络故障仍可能使统计不可用。

大盘降级报告继续展示已验证指数的客观涨跌计数、待核验原始板块榜、统计来源尝试及后续核验清单。指数计数不代表个股市场宽度，各指数成交额不相加冒充全市场成交额；数据不足时仍不生成市场评分或具体仓位。新代码的离线通过不代表线上数据源已恢复，需另行授权实测。

降级报告保持原有六节顺序；无有效新闻时第五节明确说明空结果，核验清单放在第六节风险提示下，不新增第七节。集合竞价提醒仅用于当日盘前，盘中与盘后不沿用该提醒。Fallback reports retain six ordered sections, explicitly disclose empty news and keep verification checks inside section six; auction reminders appear only in the current pre-market session.

### 股票边界与结论一致性

企业微信完整版按股票标题硬分组，不把不同股票拼到一条消息。单股超预算时按完整句子续页，每个续页重复股票名称、代码和该股页码；报告总览只随首股发送。无法安全拆分的超长句仅将所属股票转为完整文本附件，其他股票继续发送。发送结果不确定时不改走附件重复发送；Markdown 4096 字节硬上限、默认 4000 字节预算及 text 2000 字节预算保持不变。

中性或冲突的资金信号不作为洗盘证据，也不单独把卖出结论软化为持有。靠近支撑的回调使用观望与待确认措辞。盘中 K 线显式标记为未完成：累计量不与昨日全天量或过去五日全天均量直接比较，不据此确认缩量、放量或主力意图；缺失的全天量比为 null，不是 0，不获得量能加分。接口实时量比作为另一种带来源的参考保留。普通和 Agent 的上下文、公开检查项及报告使用同一口径。

成交量缺失、非有限值、负值或历史样本不足时显示“量能数据不足”，不默认量能正常；真实零成交保留为零，也不作为缩量回调加分。Missing, non-finite, negative or insufficient volume observations are unavailable, rather than normal volume. Observed zero turnover remains zero and earns no shrink-volume confirmation.

持有/观望中的条件买入计划也执行价位关系和下行条件顺序校验。冲突时撤下该组具体买入/止损/目标及相关仓位计划，显示待复核提示，不补造新价格；原始点位保存在 price_sanity.raw_sniper_points，原始模型响应不改写。DecisionSignal 和分享图不得从原始响应恢复已撤下的价位。

监管警示/问询等线索需有合格日期和原始披露来源，才作为当前已确认事件；其他来源或时效未明的线索保留链接并统一标记待核验。风险列表、情绪摘要、核心结论和检查项同步处理，原始文字留在内部诊断字段。无日期的重大减值/商誉/造假等风险稿及公司百科不进入近期分析上下文。汇总三分类中的 hold 桶显示为“中性”，包含持有与观望，不把二者统称为观望；单股实际动作不因此改变。

Full WeChat reports use hard stock boundaries, repeat the stock identity on continuations, and attach only the affected stock when a sentence cannot fit. Uncertain delivery is never retried as an attachment. Existing UTF-8 budgets remain. Neutral/conflicting flow cannot establish a shakeout or independently soften a sell call. Partial-session cumulative volume is not a full-day comparison, contributes no daily-volume confirmation and keeps the missing ratio as null; provider-normalized volume ratios remain separate references. Both pipelines and renderers share this contract.

Conditional plans in hold/watch reports are checked too. Conflicting levels are withheld without invented replacements, raw points are retained for diagnostics, and downstream signals/images cannot restore them. Regulatory leads lacking eligible primary-disclosure/date evidence are consistently labelled pending across all public fields. Undated material financial risks and company primers do not become recent evidence. The existing three-way hold summary bucket is labelled Neutral; individual actions retain their own labels. No configuration, dependency or database migration is added.

After the manual full acceptance run, completed-session snapshots retain only same-session, closing-time supplements whose prices and changes agree. Each PE/PB/volume-ratio/turnover field keeps its own provenance; auction, undated and cross-session observations stay separate. Missing references are explained, and price verification does not imply double-checked valuations. The shared financial evidence block always exposes the structured core, period basis, currency, source and missing reasons; known cumulative AkShare statements are never described as a single quarter.

Admission rejects landing pages, business primers, generic automated valuations, company-search market roundups and conflicting original/index dates. Both pipelines check dated company-event support before persistence; search limitations and technical observations remain distinct from news events, while raw model responses survive. Market commentary is labelled explicitly. Tushare historical breadth requests use the confirmed trade date without realtime wildcards or another calendar request, recover at most one extra page and reject duplicate/truncated coverage. Existing time budgets and independent-source requirements stay intact. Fallback reports preserve verified index facts and unverified ranking references, explain source failures and list follow-up checks, without inventing full-market turnover, scores or allocations. No new configuration, dependency, credential or migration is needed; no additional live call is implied by offline validation.

### 自选股交易卡与每日荐股

`TRADING_MODE=true` 开启面向 1—2 周（约 5—10 个交易日）的中文交易推送模式。新闻、财报原始字段及来源仍供模型分析并保存在内部结果，推送聚焦结论、入场条件/区间、止损、止盈、持仓退出条件及行情时点。不再逐条发送新闻标题、来源链接、财务来源表、检查清单和接口降级日志。核验不足或点位冲突仍会用一句话说明，具体交易价格不得借此绕过原有数据质量护栏。

| 配置 | 默认值 | 作用 |
| --- | --- | --- |
| `TRADING_MODE` | 本地 false；本仓库 Actions true | 交易卡、每日候选发现及大盘摘要；关闭恢复原报告链路 |
| `DAILY_RECOMMENDATION_COUNT` | 5，范围 1—5 | 每次最多推送的合格候选数，不凑数 |
| `DAILY_RECOMMENDATION_PREFERRED_PRICE` | 10 | 同一基础质量门槛内，优先选择该价格以内的候选；不是硬上限 |
| `ANALYSIS_TRIGGER_MODE` | 本地 manual；Actions 自动填入 | 由既有 cron 身份解析结果提供，不根据调度延迟后的实际小时推断 |

前三项用户配置同步登记到系统配置 Schema，类型、默认值及数量/价格范围与运行时一致；复用现有报告帮助入口及配置文档。`ANALYSIS_TRIGGER_MODE` 是调度元数据，不作为 Web 设置项。

沿用 08:37 盘前与 18:17 盘后计划及兜底去重。自动任务仅盘前发现一批最多 5 只候选，盘后继续自选股复核，不新增第二批名单。手动 full/stocks-only 正常分析配置自选时，也运行一批候选；显式 `--stocks`、dry-run、经纪商实时持仓入口不扩展股票范围。market-only 只发送简短大盘。未知触发模式不发现候选。推荐不会自动写入 `STOCK_LIST`，同一股票同时属于自选与候选时只分析一次。

候选范围固定为沪深主板与创业板（含 300/301），排除科创板、北交所及 B 股。股票名称及显式状态中的 ST、退市风险、停牌标记被剔除，零成交、无效价格及关键字段缺失也不进入初筛。复用内置 balanced_alpha 的流动性、估值、活跃度、稳定性等基础过滤与因子计算，初筛至少 60 分，再优先 10 元内并按得分排序；不额外让 LLM 分析全市场。全市场初筛仅是候选发现，最终还需逐股行情、财报、技术面及内部新闻研判；不把快照分数冒充买入信号或成功概率。

发现阶段有 90 秒 caller-side 上限，快照过期/失败时继续自选股流程。初筛取最多 20 只，每个可识别行业最多两只。缺行业字段时按银行名称后缀识别银行，其余未知行业不猜测。用最多 3 个并发任务、18 秒以内的剩余时间读取腾讯日线，按已完成交易日的 5、10、20 日均线和乖离率调整排序。同等趋势下优先低价，历史不足时保留基础排序。首批深度分析 1 至 5 只，最多递补 4 只。递补须有空闲线程，且从批次预取开始计算的 20 分钟内还有完整单股超时预算。单股超时不再否决整批递补。首批不受这一递补期限限制，递补不扩大最终推送上限。候选失败与自选失败分开显示。单股计时和失败报告仍生效。为先完成复核再发布，交易模式采用批量分析后逐股消息发送，忽略 `SINGLE_STOCK_NOTIFY` 的即时发送方式；每股消息硬边界不变，单页也显示 1/1 页码，续页重复该股票身份。`REPORT_SUMMARY_ONLY` 不会删掉交易卡的买卖计划。

交易卡优先读取模型在 `dashboard.battle_plan.sniper_prices` 中提供的独立数值，字段与 `sniper_points` 对应，缺失值用 null。旧版文本保留兼容，优先提取明确的元价，T+1、ATR20 等不参与价格计算。数值与文本冲突或明确不设目标时，不使用该点位计算盈亏比。沪深候选还须在买卖各滑点 0.01 元的情景下满足盈亏比不低于 1，未计手续费。

交易模式下，沪深个股以最近 21 根已完成日线计算 20 日平均真实波幅（ATR20）和 20 日高低点。止损距离至少为 0.02 元且不低于半个 ATR20，止盈空间至少为 0.03 元且不低于一个 ATR20。收盘后当天日线尚未到齐时，允许使用截至上一交易日的完整历史，并将截止日传给模型。再早的历史不用于计算。历史不足时仅使用固定下限。这是本项目的过滤规则，未经收益回测。止损距离上限取入场价的 8% 与两倍有效 ATR20 中较小值。标准模型路径下，自选股点位冲突或超出范围时，若时间及重试预算允许则复核一次。仅做候选的股票使用 150 秒模型请求超时和 4608 个输出 token 上限，跳过额外点位纠错，仍保留报告完整性校验。缺项但行情已验证且其余点位无冲突时，保留观察判断和未确认项。完整沪深计划均列出未扣费盈亏比和买卖各滑点 0.01 元的压力情景。

收盘后 Tushare 市场统计使用当日已完成日线，保留原始日期和交叉校验。资金流主源不可用时，若有权限和预算，使用同一完整交易日的 Tushare moneyflow 大单及特大单买卖金额差作为补充，按万元换算为元。缺失时不推断资金方向。

推荐等级是项目定义的条件分级，不是收益概率：A 需行情核验、有效的买入/止损/目标关系、至少 1.5 的计划盈亏比、明确多头确认、买入/加仓信号、评分至少 70 及财务核心齐全；B 表示有效条件计划、盈亏比不低于 1，但仍等待触发或资料不够完整；未核验、点位冲突、卖出/减仓、明确非多头、退市风险警示等为 C，不作为推荐发布。完整性补全后仍有关键缺项的报告也不推荐。价格区间按较高买入、较低止损/目标计算保守盈亏比；盈亏比等于 1 的分币价格不再因浮点误差被判为小于 1。若不足 5 只，显示实际通过数量。

荐股卡展示等级、关键价位与条件、初筛指标、趋势量价和简要财务依据。AI 仍使用新闻，推送省略新闻列表、买入理由原文、链接及接口日志。超过优先价格的候选明确说明。自选股仍保留所有成功结果，失败单独列出。大盘推送最多三句完整短句，市场宽度缺失时仅展示已核验的上证指数、深证成指及创业板指涨跌幅和限制说明；详细大盘报告及 AI 上下文保留。中文交易卡为本模式的固定呈现，其他语言仍可关闭模式使用原多语言报告。

输出解析只额外兼容已观察到的一种明确扁平结构：六位 stock_code、合法 decision_type、字符串 core_conclusion 及对象 technical_analysis 同时出现。只映射已有字段，缺失评分维持中性、缺失点位不生成；原对象留在内部诊断，原始响应保留，多 JSON/含糊来源仍拒绝。完整性补全重试至少需要剩余 60 秒，请求超时不超过单股剩余预算并预留解析时间。可选代码装饰不再使同标题新闻被识别成两件事件。

**English:** The opt-in Chinese trading workflow reuses the existing screening factors and per-stock analysis. Automatic pre-market runs discover at most five main-board/ChiNext candidates, prefer prices at or below CNY 10, and keep post-market runs focused on the watchlist. No persistent watchlist edits occur. Discovery is bounded to 90 seconds, and stale/failed snapshots cannot produce recommendations. Explicit symbols, dry runs and broker holdings do not expand. Existing quote, financial and plan validation remains mandatory; A/B describe readiness, not return probabilities, and invalid C candidates are withheld without padding the list. News/provenance remains internal; cards show execution conditions, thesis, available financial facts and invalidation criteria. Market pushes are shortened without replacing saved reports. Traditional multilingual reports remain available with the mode disabled. User trading preferences are registered in the shared system configuration schema with type/range validation; trusted scheduler metadata is hidden from Web settings. No new dependency, secret or database migration is introduced. Formatting evidence is provided by deterministic synthetic reports and mocked sender tests, not production group screenshots.

#### 交易卡的时效与失败处理

- 盘前按北京时间使用最近已收盘交易日。荐股初筛使用本地交易所日历。收盘后 Tushare 当日行情或估值为空时，仅允许前一交易日数据用于提名，卡片标注初筛日。复核仍要求最新交易日的独立双源行情。显式指定日期时不自动回退。新浪每批最多并发读取三页，发现分页空洞或重复代码时拒绝该批数据。盘中实时快照要求当日日期。过期数据拒绝使用。仅新浪无日期快照可以提供待核候选，不补写日期，不展示未经核实的初筛指标。上榜须通过对应交易日的独立双源行情校验，待核候选还要求复核价与初筛价偏差不超过 1%。未取得筛选数据或候选行情全部未核实会提示本轮未完成，区别于筛选完成后无人入选。盘中技术指标要求同日且不超过 10 分钟的上游时间戳，收盘快照按交易所收盘时点核验。
- 风险标志可识别数值、字符串、全角名称和停牌状态。近窗口内公司退市或停牌线索独立阻止入选。经典分析路径的风险检索未完成时也不入选。没有有效点位组合时只解释缺项，不以参考价替代交易位。
- 单股可选补充查询为后续模型分析预留 90 秒，实际可用时间仍受历史行情、必需数据获取和总超时限制。不会为了凑满名额降低复核标准。
- 自动任务按发送批次和页号核对微信接口回执。少页或缺少整批完成记录会标为未确认。上一轮已启动后失败且未告警时，兜底任务仅告警，不重复向群内发送可能已送达的报告。接口接受不等于终端已读。
