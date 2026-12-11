# AtlasPM 全系统开发与发布验收报告

更新日期：2026-12-04。本文按要求使用最终报告文件名，但当前仍是开发候选的证据记录，**不声明 SOFTWARE_COMPLETE**。

## 交付位置与版本边界

- 集中分支：`integration/final-system-release`。
- Draft PR：[AtlasPM #123](https://github.com/yyryang-source/AtlasPM/pull/123)。尚未由本任务合并 main、发布正式标签或开启实盘。
- 最近已确认全部 8 个现有 PR workflows 成功的软件提交：`04c1e308a9e367bd9c8e4dfbc63649eb4a508e48`。
- 初始 main 基线：`c289a468dee44a930ccf1ed8876a20a41f673012`。2026-12-04 再次读取远端，main 已更新至 `645d01d185de65ac015868dccef2e256ac53aaf4`，包含 PR #124、#125；需要纳入最终候选并重新验证。
- 已整合 PR #122 的实际最新分支，以及相关数据恢复、源码审计、数值热路径、协方差和排序效率分支；没有批量合入旧分支中被 squash 后重复的历史实现。
- 包版本仍为研究预览 `0.7.0`；正式全系统发布条件尚未满足，未将开发候选伪装成稳定发行版。

## 验收状态

| 状态 | 当前结论 |
| --- | --- |
| SOFTWARE_COMPLETE | **否**。仍有下文列明的核心软件缺口，不能说只差 API Key |
| OFFLINE_VALIDATED | 已实现范围通过离线测试与实际数值演练；不覆盖尚未实现的业务 |
| API_CONFIGURATION_REQUIRED | 是。未在本任务配置真实付费凭证、账户授权或数据许可 |
| LIVE_DATA_CERTIFICATION_REQUIRED | 是。签名准入软件可用，不代表外部数据已取得独立认证 |
| MODEL_VALIDATION_REQUIRED | 是。拟合、保存、回载和样本外评价可运行；未批准生产策略 |
| PAPER_TRADING_VALIDATION_REQUIRED | 是。本地 synthetic OMS 验证与真实 IBKR Paper 验收分开 |
| LIVE_TRADING_DISABLED | 是。没有授权或执行任何实盘交易 |

## 已实现的主要增量

1. **统一工作站入口**：`system setup/doctor/data-sync/research/train/backtest/paper/monitor/offline/status/stop/takeover/recover/resume` 调用现有模块。TOML 与受限本地环境文件、OS 单进程锁、心跳、日志轮转、队列/数据库预算、独立退避和中断恢复已接入。
2. **披露与唯一研究中心**：SEC/Fed 披露任务使用有期限的独占 lease 与所有者 fencing；崩溃后重试保留幂等性。Alpha inbox 有容量限制、每作用域租约、过期重评和严格结果契约；多来源研究进入同一个最终证据决策中心。
3. **实际训练闭环**：在明确的 synthetic 数据上执行真实 purged Ridge 拟合，保存并回载数值 artifact，经统一研究/决策、组合、独立风控、已有 OMS、退出、结算、归因，生成成熟预测误差与研究任务。测试响应与真实本地 LLM 推理认证分开。
4. **经审阅训练**：真实 `conid:` / `ISIN:` 身份保留到标签、训练和推理；精确数据、配置、六类证据、代码和依赖摘要绑定独立审批。过期、撤销、篡改和自我审批均拒绝；沿用原 registry，不自动晋升生产模型。
5. **现有因子库到训练面板**：从既有 SQLite/Parquet Gateway 分批投影因子，连接历史身份与实际 availability receipt，输出有限大小的面板和血缘 sidecar。源缺失、身份冲突、未来数据、公司行动未处理或读取中变更时拒绝。
6. **基本面研究**：按时点选择有效原始/修订财报，处理累计季度、年度与 TTM；计算财务、现金流和估值指标，支持有证据的行业比较与历史分位。价格、股数、债务、现金或可比口径不足时明确不可用。数值报告实际进入现有 inbox。
7. **Black–Litterman**：在已有 allocator 加入带日期、到期和证据摘要的观点后验；输入缺失时不编造观点。默认组合比较报告不可用原因，显式请求无效输入仍报错。已有约束和独立风控继续生效。
8. **执行策略**：原 OMS 支持 quote-driven LIMIT、受保护 MARKET、STOP、STOP_LIMIT、TWAP、先验 profile VWAP 和已有多仓的 BRACKET_EXIT。分批数量、实际观察流量、盘口容量、费用、冲击、行情时效和价格边界均校验；子单在记账前接受投影风险否决。
9. **订单恢复边界**：重复 quote/event 不创造流动性或回退风险价格；修改仅允许减少数量或收紧价格；未知结果暂停；成交、应收、现金、持仓和审计继续由原 OMS 统一管理。
10. **安装与运行验证**：synthetic 资源打入 wheel；在仓库之外的干净非 editable 环境实际运行统一初始化、训练、回测与 Paper 演练；三平台 paced runtime 与进程死亡恢复 CI 已成功。

## 实际通过的业务链路

```text
确定性来源 → 数据/证据验证 → 专业研究 → 实际数值训练与 artifact 回载
→ 单一研究决策契约 → 投资机会/统一组合 → 独立风险审查
→ 原 OMS 模拟订单与部分成交 → 持仓/动态退出 → 结算与归因
→ 成熟预测误差 → 研究任务与审批候选
```

离线集成检查也覆盖期权到期/实物交割应收、国债票息/本金、取消恢复、未知结果暂停、重启结果一致和多资产现金对账。它们是明确标记的 fixture；没有将这些结果作为真实市场收益或在线服务认证。

经审阅真实数据训练路径则为：已有因子库 → 实际 availability/identity 证据 → 有界面板 → 独立签名 → 现有数值训练/注册 → 已审阅区间内的样本外 artifact 推理。该路径不自动进入实时模型馈送或 broker 执行。

## 测试与性能证据

| 验证 | 实际结果与范围 |
| --- | --- |
| 最近完整本地验收 | 1,471 tests，1,471 passed，0 failures/errors/skips；测试 42.901 秒，含源码审计与集成总计 46.711 秒 |
| 集成演练 | 31 项检查通过，`OFFLINE_FIXTURE_PASS`；wall 0.820 秒、CPU 0.807 秒 |
| 进程内存 | 完整测试进程生命周期峰值 RSS 493,846,528 字节；不是集成子流程单独的峰值 |
| 订单策略回归 | 最新 21 项新增策略测试 + 原 OMS 14 项通过，包括投影风险 veto 与重复旧 quote 不回退风险价格 |
| paced runtime | 实际 60 轮、64.388 秒 wall、5.030 秒 CPU；峰值 RSS 42,336,256 字节；Python traced peak 8,654,566 字节；临时磁盘 345,561 字节 |
| runtime 业务 | 60 个事件、60 条 inbox、60 个确定性决策、120 次重复拒绝；12 个检查通过，包含真实 child 进程强制终止及锁重获 |
| 安装 | 干净 wheel 在 checkout 外执行 setup/doctor/offline/train/backtest/paper；已通过本地和三平台 CI 的相应被测提交 |
| GitHub CI | `04c1e30…` 的 8 个 workflows 全成功；新增代码与新依赖锁需以新的提交重新确认 |

CI 证据：[Python checks](https://github.com/yyryang-source/AtlasPM/actions/runs/47278686885)、
[AI research](https://github.com/yyryang-source/AtlasPM/actions/runs/47278686930)、
[Historical replay](https://github.com/yyryang-source/AtlasPM/actions/runs/47278687010)、
[三平台 workstation](https://github.com/yyryang-source/AtlasPM/actions/runs/47278687009)。
工作流数、matrix job 数和测试函数数不同；没有把重复运行累加成“独立测试数量”。

一分钟 paced 检查不是多日 soak；synthetic 时延与内存不能推导真实 provider 吞吐、GPU 占用或实盘服务等级。早期 LightGBM 缺失 libomp 及序列推理线程问题已修复，没有把当时失败的结果计为通过。

## 尚未完成的核心软件与外部验收

| 范围 | 实际缺口 / 边界 |
| --- | --- |
| 完整实盘接口 | 现发送器只允许经过人工确认的 DU Paper、USD 股票整股 DAY 限价单。未实现可审阅授权后使用的完整多资产 live 发送、修改及安全认证路径 |
| 跨资产统一 OMS | 当前 basket 对股票主要限既有多仓加减，期权主要为买入保护性 put，国债主要为既有 CUSIP 增持。新股票开仓、short、期权主动平仓、债券卖出尚未形成统一生产路径 |
| 完整 bracket / 成交概率 | BRACKET_EXIT 不是三单 parent-entry broker bracket；填单概率未校准而返回不可用；新策略不是实际 IBKR algo 路由 |
| Tick / L2 | 现 Gateway 没有完整 tick/depth/L2 序列、订单簿重建与历史恢复链。已有 IBKR L1 和 1m/5m/15m/1h/1d 读取，不等于 L2 |
| 研究覆盖 | 行业强弱/轮动/资金流及完整市场状态研究仍有受阻路由。所有模型名称和所有资产风险尚不能一概宣称完整支持 |
| 正式多资产回测 | 独立现金股票 review 路径正在补齐；事件区间、期权/债券/保证金的完整真实数据正式准入与统一回放仍须扩展 |
| 外部数据交付 | 已实现的授权文件导入可按契约使用；未知专有 wire、直接评级/指数/部分债券 API 不能仅靠填 key 接通。需合法规格及对应软件集成 |
| 资源与长期运行 | 当前资源预算为调用间协作检查；没有硬 OS/GPU 配额、全体 raw archive 自动容量管理或多日无人值守证明 |
| 真实环境 | API 授权、历史数据许可与独立认证、本地模型安装、真实账户验证、模型效果和 Paper round trip 均未由本任务获得或代为批准 |

上述包含真实软件工作，不仅是用户配置工作。因此当前不满足“剩余人工工作仅限授权与部署”的最终验收标准。保留 Draft PR 并继续开发；不通过删测试、解除准入或虚构数据来消除缺口。

## 一次性安装与运行命令

在本分支 checkout 根目录使用 Python 3.13。macOS/Linux：

```sh
python3.13 -m venv .venv
.venv/bin/python -m pip install -e ".[portfolio,calendar,lake,research-io,research-ml,research-deep,institutional-pdf]"
.venv/bin/python -m atlaspm.cli system setup
.venv/bin/python -m atlaspm.cli system doctor --env-file .env --output local_data/configuration_status.json
.venv/bin/python -m atlaspm.cli system offline
.venv/bin/python -m atlaspm.cli system train --synthetic
.venv/bin/python -m atlaspm.cli system backtest --synthetic
.venv/bin/python -m atlaspm.cli system paper --synthetic
.venv/bin/python -m atlaspm.cli system status
```

Windows 将第一行改为 `py -3.13 -m venv .venv`，后续解释器改为 `.\.venv\Scripts\python.exe`。先将 `.env.example` 复制为本地 `.env`；不需要真实服务时可省略 `--env-file .env`。macOS 的 LightGBM 运行还需要系统 OpenMP runtime；依赖与平台锁定以专门安装说明为准。

配置源后只读同步、认证证据生成与经审批训练：

```sh
atlaspm system data-sync --env-file .env --allow-network --output local_data/data_sync_report.json
atlaspm market-db hf-5m-certify-v5 --start-month 2020-01 --end-month 2020-01 --identity-csv local_data/review/identities.csv --actions-csv local_data/review/actions.csv --scan
python -m atlaspm.research.reviewed_export --source sqlite --start 2020-01-02 --end 2020-01-31 --symbols AAA BBB --features ret_1d mom_5d --availability-csv local_data/review/availability.csv --output local_data/review/panel.json
python -m atlaspm.research.reviewed_training request --dataset local_data/review/panel.json --config local_data/review/config.json --evidence local_data/review/evidence.json --requester research-operator
atlaspm system train --request-id REVIEWED_REQUEST_ID --registry local_data/research_registry.sqlite3
```

上述证券、日期、文件和 request ID 是必须替换为实际已审阅输入的参数，不是自动获准的样本。request 与 train 之间必须执行独立 reviewer 的 template/sign/record 流程，详见 [REVIEWED_TRAINING.md](docs/REVIEWED_TRAINING.md)。V5 evidence report 本身不等于训练授权。

持续监控与停止：

```sh
atlaspm system monitor --env-file .env --allow-network --allow-local-ai
atlaspm system status
atlaspm system stop
atlaspm system recover
atlaspm system resume
```

只读真实 Paper 监控使用 `system paper --file local_data/reviewed-market-plan.json --allow-network --dedicated-session --cycles 1 --interval 65`；它不发送订单。API 清单、免费公共源/订阅源区分、权限、账户和本地 AI 配置见 [API_CONFIGURATION.md](docs/API_CONFIGURATION.md)。

## 变更文件清单

最终候选提交与最新 main 合并、CI 完成后，按 `git diff --name-status origin/main HEAD` 更新本节。当前提交之后的在途代码不计入已通过 CI 的软件范围。
