# 本地期权风险研究

`atlaspm.strategies.options.option_risk.review_chain` 复用现有 `OptionHistory` 合约与报价读取器，计算逐合约的 IV、Delta、Gamma、Theta、Vega、Rho 和给定价格/波动率冲击下的长仓损益。欧式使用 Black–Scholes–Merton；美式使用有界 CRR 树，仅适用于有明确证据确认估值至到期窗口内无现金股息的场景。

输出是数值研究诊断，不是可执行价格、行权指令、概率预测或经认证的历史回测结果。原有训练、回测、经纪商发送与实盘权限标志继续为 `false`。没有修改期权筛选、OMS 或实盘权限。

## 本地入口

输入 CSV 沿用[期权历史回放](OPTION_HISTORY_REPLAY.md)的三份文件。所有文件和输出必须位于当前工作目录的 `local_data/`。输入读取有大小限制，报告记录输入哈希；输出使用独占创建，不覆盖已有文件。

```sh
python -m atlaspm.strategies.options.option_risk \
  --contracts local_data/options/contracts.csv \
  --quotes local_data/options/quotes.csv \
  --settlements local_data/options/settlements.csv \
  --request local_data/options/risk_request.json \
  --output local_data/options/risk_report.json
```

`risk_request.json` 示例（日期、合约和证据必须换成自己实际审阅的输入）：

```json
{
  "contract_ids": ["ABC-20250102-P-100"],
  "as_of": "2024-01-02T21:00:00Z",
  "spot": 100,
  "spot_available_at": "2024-01-02T21:00:00Z",
  "rate": 0.05,
  "dividend": 0,
  "max_age_seconds": 300,
  "spot_shock": -0.1,
  "volatility_shock": 0.1,
  "american_steps": 256,
  "american_dividend_evidence": {
    "underlying": "ABC",
    "as_of": "2024-01-02T20:00:00Z",
    "coverage_start": "2024-01-02T20:00:00Z",
    "coverage_end": "2025-01-02T21:00:00Z",
    "cash_dividends": [],
    "reviewed": true,
    "source_ref": "operator-reviewed:issuer-dividend-record"
  }
}
```

`cash_dividends: []` 表示操作者审阅后确认给定覆盖窗口内没有现金股息，不是省略未知数据的简写。证据必须匹配标的，在估值时已经可用且不超过七天，并覆盖至合约到期。软件验证字段和时间一致性，不独立证明公司未来不会派息；新增股息信息会使该场景失效。实际股息记录的格式为 `{"ex_at":"2024-06-01T13:30:00Z","amount_per_share":1.0}`。窗口内存在这种记录时，本版本返回不可用，不把它转换为连续股息率。

美国股票和 ETF 的美式期权可能在到期前行权；现金股息会改变行权经济性，不能仅用连续收益率替代已知除息安排。[Cboe：股息与提前行权](https://www.cboe.com/insights/posts/dont-get-stuck-paying-the-dividend-on-your-short-trade)

## 数值约定与计算上限

- 年份采用实际秒数除以 `365 × 86400`，利率为明确输入的连续复利场景。美式窗口不使用连续股息率，必须为零。利率不是从报价推断的真实融资成本。
- CRR 取 `u=exp(σ√dt)`、`d=1/u`、`p=(exp(r dt)-d)/(u-d)`；从到期收益倒推，每个节点比较即刻行权价值与贴现继续持有价值。禁止把越界风险中性概率截断至 0 或 1。[Cboe Clear 方法说明，6.2.1 节](https://cdn.cboe.com/euroccp/resources/EuroCCP-Margin-Model-Desc-EQD.pdf)
- 步数只允许 64、128、256、512，默认 256。价格为相邻 `N` 与 `N+1` 树的均值以缓解奇偶振荡。每次只保留一层，内存为 O(N)，节点计算为 O(N²)。单次链最多 128 张合约，其中美式最多八张；美式期限为一分钟至五年。
- 基础安装可用 Python 标量执行相同的树递推；安装 `native` 或其他包含 NumPy 的 extra 后自动使用数组加速。两条路径使用相同的数值与权限约束，基础安装不会因缺少 NumPy 而跳过定价或把不可用结果当作价格。
- IV 分别反解 bid、mid、ask，使用 40 次有界二分，最高波动率为 5。下界由树的概率可行性确定，不外推。低于内在价值、超过模型价格上界或平坦的立即行权价格区域不会生成 IV。三种报价的 IV 均有效才继续提供 Greeks。
- Delta/Gamma 使用对称标的价格差分；价格扰动随树网格设置。Vega/Rho 使用对称波动率/利率差分，Theta 使用剩余期限缩短的单侧差分。报告记录实际扰动大小。Vega/Rho 单位分别为一个波动率百分点、一个利率百分点；Theta 为一个日历日；合约 Greeks 乘实际合约乘数。
- `tree_adjacent_price_gap` 是两个树分辨率的价格差，不是严格误差上界。Greeks 是有限扰动敏感度，行权边界附近可能不光滑；该版本不声称所有参数域均已达到精确微分或生产校准精度。
- `early_exercise_now_in_model` 仅反映树在当前节点的比较，不表示真实账户应该行权；`early_exercise_premium_estimate` 为树价减欧式参考价的非负部分，存在离散误差。

底层 `american_price`、`american` 和 `american_implied_volatility` 可用于显式无现金股息场景实验；它们不会验证市场数据来源。生产研究的带日期证据校验位于 `review_chain`。

## 统一入口与中央研究证据

同一有界文件读取器 `review_files` 也供 `system research` 的既有 `local_specialists` 路由使用。把以下请求保存为 `local_data/options/system_request.json`，执行 `python -m atlaspm.cli system research --config local_data/atlaspm.toml --file local_data/options/system_request.json`。外层 `as_of` 必须与内部风险请求完全一致；`rights_reviewed` 表示操作者已确认本地留存和研究使用权限，不能替代授权证明。

```json
{
  "route": "local_specialists",
  "as_of": "2024-01-02T21:00:00Z",
  "tasks": [{
    "route": "option_chain",
    "params": {
      "contracts": "local_data/options/contracts.csv",
      "quotes": "local_data/options/quotes.csv",
      "settlements": "local_data/options/settlements.csv",
      "request": "local_data/options/risk_request.json",
      "rights_reviewed": true
    }
  }]
}
```

已有事件研究绑定支持 `position_risk`、`options_flow` → `option_chain`。显式证券关联中，股票/ETF 的 `provider_id` 必须等于链的标的；期权的 `provider_id` 必须等于具体 `contract_id`。成功建模的合约通过原 `specialist_decision_receipt` / `joint_specialist_review` 生成 `options` 类描述性研究契约并进入同一中央决策函数。不可用合约不增加覆盖率；缺少或冲突的证券关联会被阻止。数值 Greeks/IV 不是收益预测，中央结果仍为 `NO_TRADE`、`numeric_count=0`，不增加机会池、订单、训练或实盘权限；没有独立 AI 调用。

## 不可用状态

| 状态 | 原因 |
|---|---|
| `AMERICAN_DIVIDEND_EVIDENCE_REQUIRED` | 未提供经操作者审阅的股息证据 |
| `AMERICAN_DIVIDEND_EVIDENCE_STALE_OR_INCOMPLETE` | 证据来自未来、过期或覆盖不到期 |
| `AMERICAN_DISCRETE_CASH_DIVIDENDS_NOT_MODELED` | 窗口内有现金股息；本版本尚未实现离散除息模型 |
| `AMERICAN_CONTINUOUS_DIVIDEND_PROXY_NOT_SUPPORTED` | 试图把非零连续股息率用于本版美式模型 |
| `OUTSIDE_MODELED_TRADABLE_WINDOW` | 超过最后交易时刻、已到期或超出期限范围 |
| `FRESH_QUOTE_REQUIRED` / `TWO_SIDED_QUOTE_REQUIRED` | 缺少及时可用的双边价格与数量 |
| `IV_NOT_IDENTIFIED_IN_MODEL_BOUNDS` | 无法在有界模型内识别 IV，含立即行权平坦区 |
| `AMERICAN_NUMERICAL_BOUNDARY_UNAVAILABLE` | 概率可行性或 Greeks 扰动触及边界 |
| `STRESS_OUTSIDE_MODEL_BOUNDS` | 指定冲击超出模型范围 |

身份冲突、错误类型、重复除息日期、非法股息金额和超过计算预算直接报错。当前仍未包含离散现金股息美式定价、波动率曲面拟合、调整后复杂交付合约、借券成本、税费、交易所行权截止规则、真实提前行权/指派或经纪商保证金。不能据此声明完整美股期权研究和执行系统已完成。

## 验证

`tests/quant/test_option_risk.py` 用无股息美式看涨与独立欧式解析价格及 Greeks 比较；验证美式看跌提前行权溢价、深度价内立即行权的精确价值/敏感度、正负利率 IV 回算、临近到期和计算预算、股息证据时点/身份/现金安排，以及本地命令输出和权限边界。已有期权历史回放和保护性看跌策略继续使用原实现。
