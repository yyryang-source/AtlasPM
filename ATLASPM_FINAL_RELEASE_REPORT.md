# AtlasPM 全系统开发与发布验收报告

2026-12-13 更新。此次交付为 **0.7.0 研究预览版**。全系统正式发布条件尚未满足，PR 保持 Draft，未合并主分支、创建正式标签或打开交易权限。

## 交付和版本

- [GitHub PR #123](https://github.com/yyryang-source/AtlasPM/pull/123) 使用集中分支 `integration/final-system-release`。
- 本轮软件与测试基线为 [53849f43b601238e9b51b8268644d0d9bc76bb8f](https://github.com/yyryang-source/AtlasPM/commit/53849f43b601238e9b51b8268644d0d9bc76bb8f)。
- 远端 main 为 `645d01d185de65ac015868dccef2e256ac53aaf4`，初始审查基线为 `c289a468dee44a930ccf1ed8876a20a41f673012`。已复核 main、PR #122 对应分支 `107b723cc11da5496acbce18ae3d480af9c26861` 及 `feature/p0-risk-monitoring` 的 `1aec67e` 均在本分支历史中。#94、#95 已合并，#117–122 的相关实现和 main 的 #124、#125 更新已纳入。历史 squash 分支没有重复整批合并。
- 预览 wheel 为 `atlaspm-0.7.0-py3-none-any.whl`，本地构建 SHA-256 为 `f71c5f4086fb54a28e3d92cf49cdd0c6eaa4890965640fef640550ee833ffa89`。锁定构建工具和源时间后连续两次输出逐字节一致。未向 PyPI 或 GitHub Releases 发布。

## 验收结论

| 状态 | 结果 | 判据 |
| --- | --- | --- |
| SOFTWARE_COMPLETE | **否** | 仍有跨资产执行、公司行动等核心软件缺口 |
| OFFLINE_VALIDATED | 已实现范围通过 | 仅限下表固定版本和确定性样例 |
| API_CONFIGURATION_REQUIRED | 是 | 未代填真实凭证、用户账户、数据许可 |
| LIVE_DATA_CERTIFICATION_REQUIRED | 是 | 本地签名和哈希不证明来源真实性、时点或商业使用权 |
| MODEL_VALIDATION_REQUIRED | 是 | 实际计算与回载已通过，生产模型及效果未经批准 |
| PAPER_TRADING_VALIDATION_REQUIRED | 是 | 仍需真实 IBKR Paper 授权环境中的完整验收 |
| LIVE_TRADING_DISABLED | 是 | 未启用或执行实盘交易 |

## 业务链路与新增能力

### 从零持仓到学习反馈

`system offline` 在独立临时 registry 上运行两个不重叠的合成年度窗口，真实拟合 Ridge，保存、回载模型并生成预测。中央研究决策将候选送入既有组合优化器，独立风险门审核后由同一 OMS 模拟成交。空仓样例中两只股票各买入 120 股，后续经过卖出、结算、归因与到期预测误差核对。最终持仓和应收款为零。部分成交、拒单或风控否决不能生成完成反馈。重复输入不重复写入成熟结果，也不自动提升模型等级。此链使用合成价格，无法据此推断真实收益。

既有离线验收另覆盖事件去重、多模型响应契约、多资产部分成交续跑、撤单和未知状态暂停、风险退出、期权行权应收与结算、国债票息和本金，以及重启结果一致性。

### 数据、研究与模型

- [Tick、L2 与流动性](docs/MICROSTRUCTURE_DATA.md) 复用 market_db 和统一 Gateway。按存储权限接收受限本地交付，保留来源及接收时间、游标和字节摘要。序列缺口后等新快照，逐档检查新鲜度。先预览再按摘要显式提交，有效的证券身份和本地 AI 权限是必要条件。已有中央 inbox 在推理前、候选写入前及缓存命中返回前复核，断线、更新、身份撤回、权限失效及过期都会挡住旧证据。
- [行业研究](docs/INDUSTRY_RESEARCH.md) 使用有时间戳的分类、价格可用性和证券身份。计算 5、21、63 个交易日强弱、两段行业排名变化、集中度和行业中性动量。结果经原有专家路由提交描述性证据。没有把价格上涨当作资金净流入。
- [基本面](docs/FUNDAMENTAL_RESEARCH.md) 支持原始与修订财报的时点选择、累计季度拆分、年度及 TTM 财务和估值指标。证据不足的可比口径保持不可用。披露任务增加租约、过期接管和旧工作进程写入保护。
- [经审阅训练](docs/REVIEWED_TRAINING.md) 通过现有 SQLite 或 Parquet 因子、身份和可用时间证明生成面板。独立签名绑定数据、配置、六类证据、代码和依赖，训练前及持久化时均检查撤销和过期。保留真实身份格式，训练与推理仅在各自批准范围内执行。
- [经审阅现金回测](docs/REVIEWED_BACKTEST.md) 可从严格交易日历的 5 分钟 HF 数据构造回测面板。逐月重算因子，核对开盘价、收盘价、成交股数、完整分钟和历史身份，保留源价格口径未认证状态。下一交易日开盘只使用前一已完成交易日的成交量限制。回测独立审批，不能沿用训练授权。离线样例贯穿 Parquet、审批、模拟买卖、结算和撤销证据检查。

### 组合、风险与执行

- [股票建仓](docs/NEW_EQUITY_ENTRY.md) 要求独立的合成证券身份和标记价格。按先卖后买生成交易计划，卖出应收不计入可用资金。新建仓篮子中的每笔股票买入，包括已有持仓加仓，均按实际费用、当前可执行报价、单股、行业、现金储备、杠杆和压力损失投影复核。未成交不得产生库存。
- [原 OMS](docs/quant/PAPER_OMS.md) 支持带保护的市价、限价、止损、止损限价、TWAP、先验成交分布 VWAP 和已有多头的 BRACKET_EXIT 模拟。处理逐笔报价、部分成交、重复事件、只减量修改、成交和结算分离。已有多头期权、明确未占用且不计抵押信用的国债可受限平仓。国债卖出仍限开账日。
- [被动限价成交概率](docs/PASSIVE_FILL_RESEARCH.md) 对同身份、场所、方向、报价位置、数量和期限的已提交订单计算完整成交比例。部分成交、零成交和拒单保留在分母中。至少 100 个训练样本和 50 个后续验证样本，报告 Wilson 95% 区间和 Brier 分数。样本不足、失准或时间重叠时不提供概率。与经审计 OMS 报告只读关联，不改变撮合结果。
- [期权](docs/quant/OPTION_RISK_RESEARCH.md) 加入有界美式 CRR 树、隐含波动率及 Greeks，支持标量与 NumPy 路径。期权链结果进入统一描述性研究。Black–Litterman 观点带有日期、到期和证据摘要，沿用已有组合限额与风险否决。
- [工作站](docs/WORKSTATION_RUNTIME.md) 统一配置、诊断、数据同步、训练、回测、模拟、监控、人工暂停和恢复。采用单进程锁、有界队列、心跳、独立退避、数据库及日志预算。依赖由 [uv.lock 方案](docs/DEPENDENCIES.md) 和原生九组合矩阵验证。

## 验证证据

| 项目 | 实测值与范围 |
| --- | --- |
| 本地全量 | macOS ARM64、Python 3.13.17，固定提交 Git archive，锁定全依赖安装。1,650/1,650 项通过，0 失败、0 错误、0 跳过。单元与集成测试 99.767 秒，连同源码审计及离线演练总计 156.915 秒 |
| 源码及依赖 | 323 个源码模块和 221 个测试文件。源码审计、重复函数筛查、架构检查、Ruff、差异空白检查、93 包依赖锁检查通过 |
| 集成演练 | `OFFLINE_FIXTURE_PASS`，36/36 项通过。墙钟 0.954 秒，CPU 0.916 秒。整套测试进程的峰值 RSS 为 510,459,904 字节 |
| 基础安装 | 同一提交的独立无 extras 环境运行 1,642 项，1,226 通过，416 个可选测试跳过，0 失败或错误。可选依赖影响用例发现数量，未将跳过计成通过 |
| 安装包 | 在 checkout 外全新安装通过。setup、doctor、offline、合成 train、合成 backtest、合成 paper 和 status 均正常，未启动常驻服务 |
| 人工控制 | 在独立安装环境启动实际监控进程。第二实例被拒绝，takeover 使首个进程暂停并阻止 Paper。stop 后 recover 不重放订单、不自动恢复。显式 resume 后重新运行两个周期，status 返回 COMPLETED |
| 定时运行 | 提交 `2882c49` 与软件基线的 src 和依赖完全相同。180 个定时周期全部执行，12/12 项通过，墙钟 207.216 秒，CPU 26.592 秒，峰值 RSS 53,379,072 字节，Python 跟踪峰值 10,153,825 字节，临时状态 795,111 字节 |
| 故障恢复 | 实际终止持锁子进程后重新获取运行锁，恢复遗留事件和部分订单。180 条新事件、180 条收件记录、180 个确定性决定、360 次重复拒绝，0 次网络调用。尚未完成多日实测 |
| 加速运行 | `53849f4` 的 600 轮虚拟调度时间测试通过 12/12 项。实际墙钟 248.300 秒，CPU 239.258 秒，进程峰值 RSS 77,185,024 字节，临时状态 2,215,055 字节。600 条新事件、600 个确定性决定、1,200 次重复拒绝，队列无遗留，未接入外部网络 |
| 回测面板 | 两只合成股票、21 个交易日、3,276 条五分钟记录汇总成 42 条日观测。三次准备的中位耗时 0.631 秒，CPU 中位 0.607 秒，独立跟踪一轮峰值 16,943,673 字节，测试进程峰值 RSS 184,057,856 字节 |
| 美式期权数值优化 | 在标量与 NumPy 各 48 个合成案例中，优化前后价格和继续持有价值均一致。每轮 8 对 512 步计算，五轮取中位。NumPy 从 66.87 降至 21.13 毫秒，标量从 457.71 降至 217.31 毫秒 |

早期提交 `9d2e2de` 的完整验收发现成交概率测试模块在隔离发现模式下无法导入，已在 `53849f4` 修正。该模块的 15 项用例在两种导入方式下均通过，随后完整重跑。所有性能数值来自本机合成场景，不能推断真实行情吞吐、生产可用率或投资表现。

### GitHub 检查

提交 [`53849f4`](https://github.com/yyryang-source/AtlasPM/commit/53849f43b601238e9b51b8268644d0d9bc76bb8f) 的 10 个 PR 工作流全部通过，共 51 个作业。另有 3 个 push 工作流通过，分别计数。

| GitHub Actions | 通过作业 |
| --- | --- |
| [AI research synthetic](https://github.com/yyryang-source/AtlasPM/actions/runs/49097241594) | 8/8 |
| [Historical replay](https://github.com/yyryang-source/AtlasPM/actions/runs/49097241586) | 4/4 |
| [Locked cross-platform installation](https://github.com/yyryang-source/AtlasPM/actions/runs/49097241635) | 9/9 |
| [Python checks](https://github.com/yyryang-source/AtlasPM/actions/runs/49097241622) | 15/15 |
| [Selection research checks](https://github.com/yyryang-source/AtlasPM/actions/runs/49097241596) | 2/2 |
| [Stock 5m Parquet lake checks](https://github.com/yyryang-source/AtlasPM/actions/runs/49097241602) | 2/2 |
| [Unified Portfolio Engine research-only](https://github.com/yyryang-source/AtlasPM/actions/runs/49097241678) | 4/4 |
| [Unified data reader checks](https://github.com/yyryang-source/AtlasPM/actions/runs/49097241603) | 2/2 |
| [Workstation runtime acceptance](https://github.com/yyryang-source/AtlasPM/actions/runs/49097241593) | 3/3 |
| [factor-db](https://github.com/yyryang-source/AtlasPM/actions/runs/49097241597) | 2/2 |

两项完整依赖验证各自运行同一套测试，不能把重复的用例相加。

- [Linux Python 3.12 CPU](https://github.com/yyryang-source/AtlasPM/actions/runs/49097241622/job/151026962119) 通过 1,650/1,650 项，零跳过。测试 135.176 秒，完整验收 142.904 秒。
- [Windows Python 3.14](https://github.com/yyryang-source/AtlasPM/actions/runs/49097241594/job/151026962375) 通过 1,650/1,650 项，零跳过。测试 226.187 秒，完整验收 233.779 秒。

## 阻塞与仍需开发的功能

| 范围 | 当前边界 |
| --- | --- |
| 真实交易接口 | 当前发送仅限人工明确确认、满足要求的 DU Paper 美元现金股票整股 DAY 限价单。仍缺完整的多资产实盘发送、修改、恢复和独立安全认证。实盘权限关闭 |
| 订单与持仓 | 股票新建仓为合成现金路径。仍需空头、一般期权组合、经纪商三单联动 bracket、跨日变动面额债券核算及真实被动排队验证 |
| 数据与专业研究 | Tick/L2 为授权留存交付，实时采集和断线后完整在线补数未认证。行业资金流、宏观周期、离散现金股息期权估值和部分专有源适配仍缺。未知供应商交付协议需合法规格及相应开发 |
| 正式历史回放 | 当前支持固定股票池、无公司行动和退市事件的已审阅区间。尚需拆股、分红、退市事件、训练产物策略和带保证金多资产在同一正式准入下的完整回放 |
| 模型与资源 | 外部审阅路径限支持的表格模型。仍需更多模型的生产准入、硬 OS/GPU 配额、原始归档全局容量管理和多日无人值守验收 |
| 必须在授权环境完成 | 数据许可、API 登录、历史证券身份与可用时间、供应商交付完整性、本地模型实测、投资效果及 IBKR Paper round trip 均未由本轮证明 |

上述软件缺口仍需工程实现，不能仅靠填写密钥解决。没有给出所有 P0/P1 均已排除的结论。

## 安装、初始化和离线验收

在该分支仓库根目录使用 Python 3.13。macOS 运行 LightGBM 需要 libomp。各平台与 Python 版本支持范围见 [依赖说明](docs/DEPENDENCIES.md)。建议使用独立工作目录，避免覆盖已有虚拟环境。

```sh
python3.13 -m pip install uv==0.13.12
uv lock --check
uv sync --locked --all-extras --no-dev --no-editable --python 3.13
uv pip check
uv run --no-sync atlaspm system setup
uv run --no-sync atlaspm system doctor --output local_data/configuration_status.json
uv run --no-sync atlaspm system offline
uv run --no-sync atlaspm system train --synthetic
uv run --no-sync atlaspm system backtest --synthetic
uv run --no-sync atlaspm system paper --synthetic
uv run --no-sync atlaspm system status
```

Windows 将首行的解释器换为 `py -3.13`，其余 uv 命令相同。初始化生成本地 TOML 和数据库，保留既有设置。检查依赖、运行状态和本地文件时不需要提供真实账户。

## API 配置清单

在无凭证的独立安装环境中运行了 `system doctor`。9 个依赖探测全部通过，数据库完整性通过。清单包含 28 个服务或交付入口，在线连接验证为 0 项。本地交付附有 `ATLASPM_CONFIGURATION_STATUS.json`，它记录默认安装状态，不读取用户账户。

将 [.env.example](.env.example) 中实际使用项放在受保护的本地环境中，保持其余数据源关闭。详细交付格式、许可、订阅、网络和本地模型设置见 [API_CONFIGURATION.md](docs/API_CONFIGURATION.md)。诊断输出只反映已配置状态。不得将 `.env`、受许可的源文件、凭证、账户信息或审批密钥加入版本控制。

| 服务 | 接入前需准备 |
| --- | --- |
| SEC、Fed、财政部 | SEC 联系标识 `ATLASPM_SEC_USER_AGENT`、获准的发行人及源开关 |
| FRED / ALFRED | `FRED_API_KEY`、序列及逐项研究和本地 AI 使用范围 |
| IBKR | 独占 Paper 会话、可信 TLS、行情订阅和数据线预算，分别审核留存及 AI 权限 |
| Massive、Unusual Whales、信用评级、Bloomberg 与机构报告 | 对应订阅、Token、交付文件和用途许可，逐源见 API 配置表 |
| 本地历史库 | 原始数据路径、来源和时间证明、证券身份、公司行动及退市范围 |
| 本地 AI | 模型安装、审核的模型名和股票范围、批量及处理权限。显式启用本地推理 |
| 独立审批 | 训练使用 ATLASPM_DATA 系列身份与密钥，回测使用 ATLASPM_BACKTEST 系列。申请人与审核人须分离 |

### 取得授权后的只读同步与数据核验

```sh
uv run --no-sync atlaspm system doctor --env-file .env --output local_data/configuration_status.json
uv run --no-sync atlaspm system data-sync --env-file .env --allow-network --output local_data/data_sync_report.json
uv run --no-sync atlaspm market-db hf-5m-certify-v5 --start-month 2020-01 --end-month 2020-01 --identity-csv local_data/review/identities.csv --actions-csv local_data/review/actions.csv --scan
uv run --no-sync python -m atlaspm.data.unified_pipeline factor-preflight --start-month 2020-01 --end-month 2020-01
```

证券、文件、日期和申请编号均为示例参数。核验命令提供证据，仍须独立审核来源、数据质量和使用范围，不能自动认证真实历史数据。

### 训练和回测

按[训练说明](docs/REVIEWED_TRAINING.md)及[回测说明](docs/REVIEWED_BACKTEST.md)分别准备请求和六类证据。第二条研究请求使用 `backtest_panel`，需要前述预检的精确摘要和独立的未复权价格说明。

```sh
uv run --no-sync python -m atlaspm.research.reviewed_export --source sqlite --start 2020-01-02 --end 2020-01-31 --symbols AAA BBB --features ret_1d mom_5d --availability-csv local_data/review/availability.csv --output local_data/review/panel.json
uv run --no-sync atlaspm system research --file local_data/review/export.json
uv run --no-sync python -m atlaspm.research.reviewed_training request --dataset local_data/review/panel.json --config local_data/review/config.json --evidence local_data/review/evidence.json --requester research-operator
uv run --no-sync python -m atlaspm.research.reviewed_backtest request --dataset local_data/review/replay.json --config local_data/review/replay-config.json --evidence local_data/review/replay-evidence.json --requester research-operator
```

只有审核人通过对应作用域的 `review-template`、`sign-review` 和 `record-review` 流程并登记有效签名后，才能执行以下命令。

```sh
uv run --no-sync atlaspm system train --request-id TRAINING_REQUEST_ID --registry local_data/research_registry.sqlite3
uv run --no-sync atlaspm system backtest --request-id BACKTEST_REQUEST_ID --registry local_data/research_registry.sqlite3
```

### 模拟、监控和恢复

`system paper --synthetic` 运行本地模拟。以下 Paper 命令要求独占会话及已审阅的行情计划，仅执行只读监控，不会发出订单。持续监控默认只处理本地队列。经授权后在 monitor 命令上增加相应的 `--allow-network` 和 `--allow-local-ai` 开关。

```sh
uv run --no-sync atlaspm system paper --file local_data/reviewed-market-plan.json --allow-network --dedicated-session --cycles 1 --interval 65
uv run --no-sync atlaspm system monitor
uv run --no-sync atlaspm system status
uv run --no-sync atlaspm system takeover
uv run --no-sync atlaspm system stop
uv run --no-sync atlaspm system recover
uv run --no-sync atlaspm system resume
```

在另一终端执行状态查询和控制命令。仅在完成核对后恢复。真实 IBKR Paper 验收及实盘开放不包含在离线命令中。

## 全部变更文件

相对 main `645d01d` 共 170 个文件，其中 A 表示新增 83 个，M 表示修改 87 个。

```text
A	.env.example
M	.github/workflows/ai-research.yml
M	.github/workflows/ci.yml
M	.github/workflows/factor-db.yml
A	.github/workflows/locked-install.yml
A	.github/workflows/runtime-release.yml
A	ATLASPM_FINAL_RELEASE_REPORT.md
M	README.md
M	SECURITY.md
A	docs/API_CONFIGURATION.md
M	docs/ARCHITECTURE.md
M	docs/CODE_LAYOUT.md
A	docs/DEPENDENCIES.md
A	docs/FUNDAMENTAL_RESEARCH.md
A	docs/INDUSTRY_RESEARCH.md
A	docs/MICROSTRUCTURE_DATA.md
A	docs/NEW_EQUITY_ENTRY.md
A	docs/PASSIVE_FILL_RESEARCH.md
M	docs/README.md
A	docs/REVIEWED_BACKTEST.md
A	docs/REVIEWED_TRAINING.md
M	docs/RUNTIME_OPERATIONS.md
A	docs/WORKSTATION_RUNTIME.md
A	docs/quant/OPTION_RISK_RESEARCH.md
M	docs/quant/PAPER_OMS.md
A	examples/atlaspm.toml
A	examples/paper_execution_events.json
A	examples/paper_execution_plan.json
M	examples/paper_oms_events.json
M	pyproject.toml
M	scripts/maintenance/audit_source.py
A	scripts/maintenance/verify_locked_install.py
M	scripts/maintenance/verify_release.py
A	scripts/maintenance/verify_runtime.py
M	scripts/maintenance/verify_wheel.py
M	src/atlaspm/cli.py
A	src/atlaspm/commands/runtime_cli.py
M	src/atlaspm/data/api_gateway.py
A	src/atlaspm/data/disclosure_documents.py
M	src/atlaspm/data/historical.py
M	src/atlaspm/data/infrastructure.py
A	src/atlaspm/data/lake_recovery.py
M	src/atlaspm/data/market_db.py
A	src/atlaspm/data/microstructure.py
M	src/atlaspm/data/sec_fundamental_history.py
A	src/atlaspm/data/sec_latest_filings.py
M	src/atlaspm/data/sqlite_recovery.py
M	src/atlaspm/data/unified.py
M	src/atlaspm/engine/allocation.py
M	src/atlaspm/engine/autonomous_decision.py
M	src/atlaspm/engine/mean_variance.py
M	src/atlaspm/engine/replay.py
M	src/atlaspm/engine/replay_allocation.py
M	src/atlaspm/engine/replay_performance.py
M	src/atlaspm/engine/unified.py
A	src/atlaspm/execution/equity_entry.py
M	src/atlaspm/execution/ibkr_market_data.py
M	src/atlaspm/execution/institutional_batch.py
M	src/atlaspm/execution/institutional_gate.py
M	src/atlaspm/execution/institutional_ledger.py
A	src/atlaspm/execution/order_algorithms.py
M	src/atlaspm/execution/paper_oms.py
M	src/atlaspm/framework/architecture.py
M	src/atlaspm/framework/autonomous_cycle.py
A	src/atlaspm/framework/configuration.py
M	src/atlaspm/framework/orchestrator.py
A	src/atlaspm/framework/system_runtime.py
A	src/atlaspm/framework/trained_cycle.py
A	src/atlaspm/research/alpha_fundamentals.py
A	src/atlaspm/research/alpha_inbox.py
A	src/atlaspm/research/alpha_scan.py
A	src/atlaspm/research/alpha_scheduler.py
A	src/atlaspm/research/alpha_sources.py
A	src/atlaspm/research/alpha_technical.py
A	src/atlaspm/research/alpha_universe.py
M	src/atlaspm/research/data_admission.py
A	src/atlaspm/research/disclosure_jobs.py
A	src/atlaspm/research/disclosure_monitor.py
A	src/atlaspm/research/industry_research.py
M	src/atlaspm/research/intelligence.py
A	src/atlaspm/research/liquidity_research.py
A	src/atlaspm/research/liquidity_submission.py
A	src/atlaspm/research/local_disclosure_ai.py
A	src/atlaspm/research/passive_fill.py
A	src/atlaspm/research/reviewed_backtest.py
A	src/atlaspm/research/reviewed_export.py
A	src/atlaspm/research/reviewed_training.py
M	src/atlaspm/research/stock_walkforward.py
M	src/atlaspm/research/training_acceptance.py
M	src/atlaspm/research/training_artifacts.py
M	src/atlaspm/research/training_dataset.py
M	src/atlaspm/research/training_engine.py
M	src/atlaspm/research/training_registry.py
A	src/atlaspm/research/unified_alpha_ai.py
M	src/atlaspm/strategies/options/option_risk.py
A	src/atlaspm/testing_fixtures/__init__.py
A	src/atlaspm/testing_fixtures/institutional_batch_ledger.json
A	src/atlaspm/testing_fixtures/institutional_batch_plan.json
A	src/atlaspm/testing_fixtures/paper_oms_events.json
A	src/atlaspm/testing_fixtures/unified_portfolio_synthetic.json
M	tests/data/test_factor_v3.py
M	tests/data/test_hf_stock5m_audit.py
M	tests/data/test_hf_stock5m_certification_v5.py
M	tests/data/test_hf_stock5m_identity_v56.py
M	tests/data/test_hf_stock5m_reconcile.py
M	tests/data/test_hf_stock5m_session_v4.py
A	tests/data/test_lake_recovery.py
A	tests/data/test_microstructure.py
M	tests/data/test_sqlite_recovery.py
M	tests/interfaces/test_cli_families.py
A	tests/interfaces/test_dependency_lock.py
M	tests/interfaces/test_foundation.py
M	tests/interfaces/test_modular_cli.py
A	tests/interfaces/test_packaged_fixtures.py
A	tests/interfaces/test_runtime_acceptance.py
A	tests/interfaces/test_runtime_system.py
M	tests/interfaces/test_standard_quant_workflow.py
A	tests/interfaces/test_system_routes.py
M	tests/quant/test_atlas_fusionnet.py
M	tests/quant/test_atlas_regimenet_ablations.py
M	tests/quant/test_atlas_risknet.py
M	tests/quant/test_ibkr_margin_stress.py
M	tests/quant/test_institutional_rebalance.py
M	tests/quant/test_mean_variance.py
M	tests/quant/test_ml_lightgbm.py
M	tests/quant/test_ml_model_tournament.py
M	tests/quant/test_ml_model_tournament_cli.py
A	tests/quant/test_multiasset_exits.py
A	tests/quant/test_new_equity_entry.py
M	tests/quant/test_oms_controls.py
M	tests/quant/test_option_risk.py
A	tests/quant/test_order_algorithms.py
M	tests/research/test_continuous_orchestrator.py
A	tests/research/test_fundamental_research.py
A	tests/research/test_industry_research.py
M	tests/research/test_institutional_research.py
A	tests/research/test_liquidity_submission.py
A	tests/research/test_passive_fill.py
M	tests/research/test_real_dataset_v6.py
A	tests/research/test_reviewed_backtest.py
M	tests/research/test_training_artifacts.py
M	tests/research/test_training_continuous.py
M	tests/research/test_training_engine.py
A	tests/research/test_training_integrated_cycle.py
M	tests/research/test_training_models.py
A	tests/research/test_training_reviewed_admission.py
A	tests/research/test_training_reviewed_export.py
M	tests/research/test_training_risk_overlay.py
M	tests/research/test_training_stream_panel.py
M	tests/selection/test_ai_stock_ranker.py
M	tests/selection/test_ai_stock_ranker_v2.py
M	tests/selection/test_consensus_20_screener.py
M	tests/selection/test_us_market_pipeline.py
M	tests/selection/test_us_market_quality.py
A	tests/test_alpha_inbox.py
A	tests/test_alpha_integration.py
A	tests/test_black_litterman.py
A	tests/test_covariance_kernel_characterization.py
A	tests/test_disclosure_documents.py
A	tests/test_disclosure_monitor.py
A	tests/test_disclosure_recovery.py
M	tests/test_historical_replay_allocation.py
M	tests/test_historical_replay_execution_risk.py
M	tests/test_historical_replay_performance.py
A	tests/test_numeric_hotpath_characterization.py
M	tests/test_research_jobs.py
A	tests/test_source_audit_characterization.py
A	tests/test_training_rank_efficiency.py
A	tests/test_unified_alpha.py
A	uv.lock
```
