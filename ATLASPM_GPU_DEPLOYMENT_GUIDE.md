# GPU 训练环境部署与验收

该环境用于单台 Linux 主机上的时序训练、折内分布式推理和 CPU 回载校验。CPU 使用 Gloo，GPU 使用 NCCL，每个进程对应一张可见 GPU。当前已验证本机双进程 Gloo。未在 B300、CUDA 或 NVIDIA 容器运行时上执行，未确认 GPU 容量、吞吐、散热、驱动兼容性或多日稳定性。此流程不申请券商权限、不连接账户、不发布镜像。

## 准备并复核构建输入

1. 在专用 Linux 构建机上配置 Docker 与 [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/docker-specialized.html)，用 `nvidia-smi -L` 核对独占设备。把训练与交易、风险和推理服务分配到独立资源。八卡验证时需把八卡全部保留给测试。
2. 在授权环境中预置已审查的 NVIDIA 镜像，要求镜像包含 Python 3.12 至 3.14、venv 和 pip。将 `GPU_BASE` 设为已批准的 `nvcr.io/nvidia/pytorch@sha256:…` 或 `nvcr.io/nvidia/cuda@sha256:…` 完整引用。镜像标签和未经审核的第三方镜像不受理。核对驱动与该镜像、设备和 CUDA 构建兼容性。在基础镜像来源系统保留签名或供应商验签凭据。
3. 准备只含目标 Linux 架构和 Python ABI 的本地 wheel 目录。包含冻结提交的 AtlasPM wheel、NumPy、支持目标 GPU 且带 NCCL 的 PyTorch 以及每项传递依赖，每个发行包只选一个 wheel。按所选模型增加 ML 依赖。仓库的 Linux 和 Windows `uv.lock` 使用 CPU PyTorch，不能直接作为 CUDA 安装锁。构建者应从经过审核的源取得文件，记录来源 URL、上游哈希、许可证、兼容矩阵和漏洞审核结果。不要将包含令牌的源地址写入清单。
4. 在受信打包机的 wheel 目录执行 `LC_ALL=C sha256sum -- *.whl > SHA256SUMS`。独立审核者核对所有 wheel 与上游或内部构建证据后，另行分发该文件的 SHA-256 及对应基础镜像摘要。将批准的清单摘要填入 `GPU_WHEEL_MANIFEST_SHA256`，将目录路径填入 `GPU_WHEELHOUSE`。不能从待安装目录现场取一个未经审核的摘要充当批准。哈希只能验证字节一致性。

## 从仓库根目录构建和验证

以下命令仅对指定的本地 GPU 环境执行，示例单卡分配器预算为 8,192 MiB。构建机 Docker 上下文应指向可信本机，阻断外部构建器和出站下载。首次运行先验证输入，确认输出为 `INPUT_HASHES_VERIFIED` 后再构建。

```sh
set -eu
umask 077
mkdir -p local_data
set -- --base-image "${GPU_BASE:?}" --manifest-sha256 "${GPU_WHEEL_MANIFEST_SHA256:?}" \
  --wheelhouse "${GPU_WHEELHOUSE:?}" --devices 0,1,2,3,4,5,6,7 \
  --cuda-memory-mib 8192 --expect-device B300
python3 scripts/maintenance/deploy_gpu_training.py "$@" --verify-inputs-only
python3 scripts/maintenance/deploy_gpu_training.py "$@" > local_data/gpu-verification.json
```

构建脚本把清单内的普通 wheel 文件单独复制并重算哈希。它校验本地镜像 RepoDigests，生成独立虚拟环境，使用 [pip 哈希校验](https://pip.pypa.io/en/stable/topics/secure-installs/) 并关闭索引、依赖下载和源码构建，执行 `pip check`。运行实例按镜像 ID 固定，禁用提权、网络和可写根文件系统，使用非 root 用户、2 GiB 共享内存、4 GiB 临时空间、16 CPU 和 48 GiB 容器内存上限。仅在临时目录生成合成数据，无宿主数据库挂载。容器结束即移除，构建的本地镜像保留供审核。

只有输出 `ISOLATED_GPU_FIXTURE_PASS` 且内层 `SYNTHETIC_DISTRIBUTED_VERIFIED`、设备及任务数量匹配、每个进程均有采样、回载和断点检查通过，才通过此次合成验收。保存镜像 ID、构建配方摘要、基础镜像摘要、依赖清单和每项 wheel 证据。遇到 `BLOCKED` 或非零退出码须保留之前的可用环境，检查失败阶段，重新审核变更后再试。脚本不修改服务指向，不更新镜像标签。回滚时使用上一份已核对的镜像 ID、配置与数据快照，并重新检查训练授权是否有效。

## 在已获准的环境中单独复核

```sh
python -m atlaspm.research.training_distributed --device cpu --workers 2 --model gru
CUDA_VISIBLE_DEVICES=0,1,2,3,4,5,6,7 python -m atlaspm.research.training_distributed \
  --device cuda --workers 8 --cuda-memory-mib 8192 --expect-device B300 --timeout-seconds 600 --model transformer
```

每轮用 48 个合成观测日、65 个证券、2 个特征、8 日序列、64 行全局批次和 3 个 epoch。重用同一折重启训练，要求预测完全一致，再把已保存的权重回载至 CPU，比对首个测试日的 65 个预测，容差 `rtol=1e-4, atol=1e-7`。校验函数使用临时数据库，退出后清理。实际审阅数据的训练入口见[模型训练指南](ATLASPM_MODEL_TRAINING_GUIDE.md)。

| 字段 | 范围与方法 |
|---|---|
| `wall_seconds` 与 `training_rows_per_second` | 首次训练函数的单调时钟墙时，含折准备、进程启动、拟合、推理和写库，吞吐分子为训练行数乘 epoch 数。不含复跑和独立模型回载。 |
| `ranks[].elapsed_seconds` | 各进程拟合和分片推理耗时，包含权重同步、断点和末次设备同步。 |
| `device_utilization_percent`、`device_memory_used_mib` | 每进程按物理设备 UUID 调用 nvidia-smi，首次采样后每次间隔约 0.5 秒，报告样本数、最近秩 P50、P95、P99 及最大值。采样包括设备上其他进程，短任务不足以推断长期分布。 |
| `peak_allocated_bytes` | PyTorch 分配峰值，区别于设备总显存使用。缺失设备采样会使独立 GPU 验证失败。 |

[PyTorch DDP](https://docs.pytorch.org/docs/main/generated/torch.nn.parallel.DistributedDataParallel.html) 负责梯度同步。把本批次每个进程的样本数纳入权重，尾批无法整除时不重复计数。每张 GPU 在共享的 `local_data` 上使用非阻塞设备锁。不同容器的私有目录不能提供跨容器互斥，需由调度器独占分配设备。[分配器预算](https://docs.pytorch.org/docs/stable/generated/torch.cuda.memory.set_per_process_memory_fraction.html) 仅约束 PyTorch 缓存分配器，不覆盖 NCCL、驱动和其他进程。生产集群调度、硬隔离与多节点伸缩仍需独立实现或接入。GPU 训练通过也不会开启生产模型或交易权限。
