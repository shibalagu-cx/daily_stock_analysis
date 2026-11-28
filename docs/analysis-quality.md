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

按事件中的 **cron 身份** 判断检索策略；任务延迟至盘中、盘后甚至跨天，也不会改变该次检索策略。修改 cron 时须同步 `scripts/resolve_news_policy.py` 和测试；未知定时表达式会明确报错，避免默默选错模式。交易日检查、强制运行及 full / market-only / stocks-only 模式继续保留。实际新闻窗口沿用 `min(策略窗口, NEWS_MAX_AGE_DAYS)`。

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

## 企业微信长报告

`generate_wechat_dashboard` 和 `generate_single_stock_report` 保留完整业绩预期、新闻舆情、风险、催化、买入点、止损位、目标位及持仓建议，风险和催化列表也完整保留。传输按单只股票、章节、段落、换行或完整句子逐层分段，所有分页标记计入 UTF-8 字节预算。任一段失败会继续尝试其余段，最终返回失败状态。

单个不可分割句子超过预算时，企业微信无法同时满足完整句子和 4096 字节硬限制，自动上传完整 `stock-report.txt` UTF-8 附件；上传失败明确返回失败，不截断句子。Text 类型仍限制为 2000 字节预算。明确标记为“结构化数据附录 / Structured Data Appendix”的系统内容只从推送副本隐藏，内部原始报告和已解析结果继续保留。

本地、Docker、API 和桌面端均复用 Config 默认值和现有通知发送器；只有 Actions 通过 cron 自动覆盖新闻策略。无需更换 AI 模型或企业微信配置。

## Offline verification / English configuration notes

The configuration table above uses the exact environment keys for local, Docker and Actions deployments. Scheduled news retrieval is resolved from the event's cron identity: Monday pre-market uses 3 days / `short`, Tuesday–Friday pre-market uses 1 day / `ultra_short`, and post-market uses 3 days / `short`. Manual dispatch honors Variables. Existing Secrets and model routes are preserved.

Financial stages default to 20 seconds, fetches to 10 seconds, and one retry after failure. Financial core data survives optional endpoint timeouts. Tushare permission evidence is endpoint-specific and only available when the configured cloud runtime performs requests. Missing financial values remain unavailable; they are never fabricated or substituted with zero. Quote verification requires provider-side session evidence plus a bounded backup comparison. Unverified quotes produce low-confidence, neutral results without position sizing.

WeChat reports retain complete narratives, paginate by sentence within UTF-8 byte limits, and fall back to a complete text attachment for an indivisible oversized sentence. System appendices are hidden only in the public copy.

Run the focused offline checks from the repository root:

```bash
python -m pytest tests/test_analysis_schedule_policy.py tests/test_analysis_data_integrity.py tests/test_wechat_complete_reports.py
python -m pytest tests/test_fundamental_context.py tests/test_fundamental_timeout_guard.py tests/test_fundamental_adapter.py tests/test_fundamental_adapter_contracts.py tests/test_chip_distribution_manager.py tests/test_search_news_freshness.py tests/test_notification_sender.py
python scripts/generate_notification_actions_env_table.py --check
```

Tests simulate providers and HTTP responses; no live AI request, real Token, or real webhook is used. Long Chinese text and attachment tests provide reproducible report evidence without sending acceptance messages to production groups.
