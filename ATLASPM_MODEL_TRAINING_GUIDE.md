# 模型训练与独立复核

## 当前范围

`atlaspm system train --request-id` 接受独立审阅的数据集、证据、代码、依赖与训练配置。新增 LSTM、GRU、Transformer 以及表格和时序模型间的成熟样本加权、漂移检查和候选比较。训练和模型回载只用于已审核范围。训练结果不能为实盘、Paper、正式回测或生产策略提供授权。

| 使用场景 | 可选项与限制 |
|---|---|
| 已审阅表格训练 | `ridge`、`historical_mean`、`elastic_net`、`random_forest`、`lightgbm`、`xgboost`、`catboost`、`mlp`。可选 `model_parameters` 只接受 [白名单及数值范围](src/atlaspm/research/training_models.py)。 |
| 已审阅时序训练 | `lstm`、`gru`、`transformer` 可与表格模型共用同一组可比较样本。支持 CPU、本机 Gloo 和单机多 GPU NCCL。每个折每个时序模型单独启动进程组。 |
| 成熟样本与候选比较 | `ensemble`、`monitoring` 根据已成熟且覆盖完整的历史日期块计算误差和漂移。冠军仅代表待复核候选，禁止自动晋升。 |
| 其他训练路径 | Atlas RiskNet、FusionNet、RegimeNet、自主候选搜索和排序研究已有专用入口。它们尚未完整接入上述签名训练与分布式管道。生产部署审批、生产模型切换回滚、真实成交反馈驱动的定时重训仍未完成全部集成。 |

## 数据审阅、训练和回载

1. 使用[已审阅训练流程](docs/REVIEWED_TRAINING.md)从 SQLite 或 HF 因子及证券身份、实际可用时间凭证导出面板。数据、训练配置、证据和注册表所在目录均应受本地访问控制。面板上限 32 MiB，最多 5,000 个观测日、500,000 行、每日期 10,000 个证券及 128 个特征。直接导入外部数据分区仍受限制。
2. 独立检查六项证据，即训练使用权、时点可得性、证券身份、公司行动、退市处理和数据质量。审核者应核对历史成分与缺失或退市样本、修订、特征来源、标签定义及最终留出期。时间顺序和内容摘要无法发现所有语义泄漏或幸存者偏差。不要把合成记录归为外部数据。
3. 用下列样例调整 `local_data/review/config.json`，在提交审阅前确定超参数、资源和评估规则。该例用两个本机 CPU 进程。按[GPU 指南](ATLASPM_GPU_DEPLOYMENT_GUIDE.md)另行验收后，可在提交前将 `device` 设为 `cuda`，`workers` 改为可见卡数，`cuda_memory_mib` 改为每卡已核准的正数。变更均需新审核。

```json
{
  "horizon": 5,
  "entry_lag_sessions": 1,
  "minimum_train_sessions": 60,
  "test_sessions": 20,
  "embargo_sessions": 2,
  "models": ["historical_mean", "ridge", "gru"],
  "ridge_alpha": 1.0,
  "seed": 42,
  "sequence_length": 12,
  "sequence_epochs": 8,
  "batch_size": 64,
  "device": "cpu",
  "parallelism": {"workers": 2, "cuda_memory_mib": 0, "timeout_seconds": 600},
  "array_budget_mib": 256,
  "ensemble": {"reference_model": "historical_mean", "window_dates": 30, "minimum_dates": 10},
  "monitoring": {"baseline": "historical_mean", "window_dates": 30, "minimum_dates": 10, "drift_ratio": 1.5}
}
```

先运行申请命令。申请人必须与审核人不同。按[签名及撤销步骤](docs/REVIEWED_TRAINING.md#operator-workflow)核对请求后，由独立审核人签名并登记。切勿在命令行参数或提交文件中提供密钥。

```sh
umask 077
python -m atlaspm.research.reviewed_training request \
  --dataset local_data/review/panel.json --config local_data/review/config.json \
  --evidence local_data/review/evidence.json --requester research-operator
```

在登记完成后把 `REQUEST_ID` 设为确切申请摘要。只有状态为 `ACTIVE_REVIEWED_TRAINING_ONLY` 才可继续。训练输出包含 `research_run_id`、`training_config`、`metrics`、各折 `model_artifact_ids` 和 `test_start`。选择同一折的一项基础模型 ID 及其测试日期，分别填入 `ARTIFACT_ID` 和 `SESSION_DATE`。自适应集成的动态权重记录在 `ensemble_weight_history` 中，不会生成伪造的单模型 ID。

```sh
set -eu
python -m atlaspm.research.reviewed_training status "${REQUEST_ID:?}"
atlaspm system train --request-id "$REQUEST_ID" > local_data/review/training-report.json
python -m atlaspm.research.reviewed_training predict "$REQUEST_ID" \
  --artifact-id "${ARTIFACT_ID:?}" --session-date "${SESSION_DATE:?}"
```

默认注册表为 `local_data/research_registry.sqlite3`。自定义路径时，对审阅模块在子命令前传 `--registry`，对 `system train` 则在操作名后传入相同参数。训练完成后核对时间范围、可用标签、缺失路径、样本外 MAE / RMSE / IC、漂移诊断及模型回载结果。样本不足、数据缺失或独立留出期表现不合格时不准晋升。仅凭这些输出无法确立生产资格。

## 标签与重启

- `entry_lag_sessions=1` 采用下一观测日收盘价入场，并在之后第 `horizon` 个观测日结束标签。每折只使用测试前已成熟、满足隔离期的样本来拟合和标准化。特征按截止时点排序，每个证券的时序窗口要求连续存在。正式评价还需独立冻结、未用于选型的留出数据。
- 时序长度为 2–252 个观测日，每折训练 1–200 个 epoch。全局批次最大 8,192 行，至少为进程数。并行进程数为 1–8，超时时间为每折每模型 10–86,400 秒。CPU 显存预算必须为零。CUDA 强制显式并行配置，显存预算不能高于设备可用量。内存数组预算不等于进程总内存上限。
- 已审阅时序训练在注册表旁保存同名 `.sequence.sqlite3` 文件。请求、数据、参数、依赖、平台、代码或存储位置改变会隔开旧断点。只有主进程组中的 0 号进程写入 epoch。恢复模型、优化器、随机数和采样器状态时检查完整性，单个 epoch 中断时从上一个已提交边界重新计算。训练控制进程退出会关闭管道，通知工作进程退出。硬中断可能留下含私有数字数组的 `local_data/atlaspm-ranks-*`，在确认任务已经停止后按数据保留策略处理。
- 复跑同一签名请求可复用已完成的折和模型。撤销、过期、篡改或依赖变更均阻止复用。训练进程会在每折、并行运行期间和发布前复查授权。模型回载要求与原请求一致且窗口严格连续。审核根密钥只供可信控制端使用，子进程只继承最小环境变量集合。同一 OS 账户之间仍需外部隔离。
- GPU 和 CPU 计算可能存在浮点差异，不能用 CPU 时长推估八卡性能。未通过认证的生产服务和实盘权限均保持关闭。

## 本地复验

```sh
OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 python -m unittest discover -s tests -p 'test_training*.py'
python -m atlaspm.research.training_distributed --device cpu --workers 2 --model gru
```

本机 Apple M2、macOS arm64、Python 3.13.17、PyTorch 2.15.0，训练相关用例 206 项通过，未跳过，耗时 32.306 秒。含非整除批次、空尾分片、单进程数值对照、epoch 续训、非有限标签拒绝、签名撤销、证据变更、窗口错序、镜像输入校验等。CPU 验证使用 1,300 行训练样本、1,170 行折外样本，3 个 epoch。每种模型独立执行一次，计时口径见 [GPU 指南](ATLASPM_GPU_DEPLOYMENT_GUIDE.md)。

| 双进程 Gloo | 首次训练及推理墙时 | 折复用 | CPU 权重回载对照 |
|---|---:|---:|---:|
| GRU | 2.073 秒 | 1 折 | 65 行 |
| LSTM | 1.625 秒 | 1 折 | 65 行 |
| Transformer | 1.618 秒 | 1 折 | 65 行 |

本机请求八张 B300 时返回 `PARALLEL_CUDA_TOPOLOGY_UNAVAILABLE` 和退出码 2。Docker、GPU 部署、真实行情与训练数据、生产模型评估均未在本次本地验证中通过认证。
