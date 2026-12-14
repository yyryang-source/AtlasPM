# AtlasPM Production V1.0 开发清单和验收矩阵

基线为 [8d672ac](https://github.com/yyryang-source/AtlasPM/commit/8d672ac3e00fc51c38101886249782d28dcb29ae)。仅在 `integration/production-v1` 集成。本文覆盖旧版 TODO 和合并前报告之后的增量。所有行在独立验收前保持未完成。先完成 P0 的数据、账本、权限和恢复，再做 P1 的决策与运行集成，最后做 P2 性能及实际验收。并行开发不改变依赖。

| 模块和顺序 | 可复用实现 | 还需验证或实现的软件范围 | 最低验收证据及外部条件 |
|---|---|---|---|
| 01 P0 数据 | data/api_gateway、unified、HF、market_db、sqlite_recovery、lake_recovery、execution/ibkr_market_data | 按源区分协议、凭证、权限和认证。Tick/L2 实时重连、丢包补数，跨源版本、公司行动、PIT 证券身份、历史成分、原始归档全局配额 | 跨交易日真实授权数据对账。Bloomberg、评级和机构交付需供应商规格、许可、凭证。配置标志不能证明权限 |
| 02 P1 研究 | research/intelligence、event_queue、alpha_sources、各专家 | 将宏观周期、盈利预测、利率曲线、偏斜、行业轮动和跨资产证据接入持仓与事件调度，复查来源、失效及置信度 | 过期、无证据、提示注入、修订及事件重放，独立覆盖真实数据 |
| 03 P1 AI | data/api_gateway、research/unified_alpha_ai、local_disclosure_ai | 多模型并发、成本路由、冲突处理与缓存隔离，GPU 调度和硬预算，外部文本、凭证与用途限制 | 无越权传输，超时降级，无直接下单权限。各模型服务和八卡机器实测 |
| 04 P1 训练 | reviewed_training、training_*、Atlas 模型 | 各模型准入矩阵、时序净化、样本外比较、模型版本、分布式训练、中断续训、漂移和定期重训 | 已审数据、无泄漏、回载一致、失败不能晋升。生产模型须独立审批 |
| 05 P1 回测 | reviewed_backtest、continuous_simulation、engine/replay_* | 经签署区间内的动态成分、公司行动、借券、保证金、期权行权指派、债息、执行成本、分钟和逐笔回放、比较报告 | 现金与头寸守恒，逐日复算，不能跨用训练授权。需价格、公司行动与借券历史 |
| 06 P1 决策 | autonomous_decision、framework/autonomous_cycle、trained_cycle | 持仓复审、机会去重、收益扣费、风险预算、有效期、退出条件、对冲与执行环境绑定 | 决策到减仓和退出，证据过期禁止增加风险，历史和运行路径一致 |
| 07 P1 组合 | engine/optimizer、allocation、hedging、risk | 统一多策略、动态资金及保证金、资产和行业敞口、流动性、相关性、对冲与持仓限制 | 约束失效及极端情形，全部六类优化结果经独立否决，账户规则对账 |
| 08 P0 风险 | risk/ibkr_*、execution/institutional_gate、oms_controls | 动态限额版本、连续风控、损失与 Greeks、现金与 DV01、What-If、紧急降杠杆单独授权 | 失联、过期、未决订单、风险服务故障默认阻止增险。紧急停机不产生盲目平仓 |
| 09 P0 订单 | execution/ibkr_paper_orders、paper_order_journal、broker_reconcile、order_algorithms | 发送前中后崩溃恢复、修改、撤单竞争、成交幂等、经纪商订单身份、父子及 OCA、多腿、空头、债券和分批执行 | 真实 IBKR 协议与已授权 Paper 对账。分离 OFFLINE/BACKTEST/SYNTHETIC_PAPER/IBKR_PAPER/LIVE，默认禁止实盘 |
| 10 P1 持仓 | execution/institutional_ledger、paper_oms、strategies | 多空成本、实时对账、动态止损止盈、事件与时间退出、保证金、期权展期和指派、债券到期、公司行动与结算 | 空仓建仓到清仓、现金结算、异常处置，追踪每笔调整申请 |
| 11 P1 归因 | monitoring/performance、training_paper_feedback、training_continuous | 研究至退出证据串联、模型与行业归因、样本成熟和重训调度、候选回滚 | 未成熟样本不入训，候选不能自动晋升，交易与成本归因守恒 |
| 12 P0 运行 | framework/system_runtime、orchestrator、event_queue | 长驻运行、工作隔离、资源与任务超时、人工控制、恢复、调度积压及性能采集 | 注入崩溃、断网、队列压力，至少五个完整交易日真实验收 |
| 13 P1 控制台 | rebalance_workbench、monitoring、commands/runtime_cli | 统一服务、资源、模型和订单视图、状态与数据新鲜度、审批、成本、审计与操作授权 | 无泄密、无越权、暂停恢复不会授权交易。实测多角色和凭证隔离 |
| 14 P0 部署 | uv.lock、verify_release、verify_locked_install、verify_wheel | 容器、服务升级回滚、健康探测、备份与隔离恢复、迁移、访问控制、签名、TLS、依赖和密钥扫描 | 干净安装、制品摘要、灾备、拒绝过期或篡改审批，生产机演练 |
| P2 综合验收 | 现有 1650 项全量及 36 项离线基线 | 提高测试门槛、重跑 CI，采集 CPU/RSS/GPU/延迟/成本等证据，冻结精确构建 | API 和数据、模型、Paper、五日运行、独立安全审查及所有者签署分别记录。不得代签或自动启用 LIVE |

## 恢复开发

先核对 `git status -sb`、`git log -1`、远端 main 与工作分支。阅读本文、生产报告和最新实测记录。每次变更执行相关单元、集成、异常、安全和性能检查，再做完整验收。早期报告中 #123 的 Draft 状态只反映当时的历史快照，已于 8d672ac 合并。
