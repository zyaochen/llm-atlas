# LLM-73｜系统｜MiniMax-M4 架构与系统全解剖：从 MSA2 与功耗墙到多教师蒸馏

> 🎯 **这篇文档解决什么问题**：2026 年 12 月发布的 MiniMax-M4（2.74T 总参数、66B 激活参数、1M 上下文、原生多模态）把「算力受限下的全栈模型-系统协同」推到了一条与主流大集群路线不同的轨道：注意力块长直接按 NVMe SSD 4 KiB 物理页设计，推理把持续预填充当作 TDP 功耗墙问题而不是峰值算力问题来调优，后训练把 28 个跨集群 RL 专家通过多教师在线蒸馏收束成单模型。本文以技术报告 arXiv:2612.11484 及同期开源的 MSA2、MFlashKV 代码库为一手依据，拆解四条主线：为什么这套模型几何倒逼出四层软硬协同；MSA2 与 MFlashKV 如何把百万上下文的 KV 放进 SSD 而不牺牲解码延迟；AFD 分离、功耗墙调优与 Fast MegaEngine 在异构芯片上怎样算账；多模态 MoE 均衡、10 步 Muon、全链路 FP4 QAT 与 28 专家 MOPD/Forge V2.0 如何跑通。
>
> **阅读地图**：做推理引擎与 KV 存储的读第 2、3、4 章；做大规模多模态预训练与低精度优化的读第 1、5 章；做后训练算法与 Agent RL 平台的读第 6、7 章；想横向判断与 DeepSeek-V4、Kimi K3、Evolving Infra 的工程差异与开源现状的直接看第 8 章与诚实清单。文中性能数字均标注作者实测口径，截至 2026-12-12，MiniMax-M4 仅开放技术报告与 MSA2/MFlashKV 内核仓库，模型权重尚未发布，vLLM、SGLang、llama.cpp 上游亦无合并的模型实现，本文不编造任何未验证的部署命令。

## 导读 · 先给结论

- **架构改动由硬件约束倒推，每层设计都为下一层消掉瓶颈**。面对异构加速器 HBM 容量偏小、单卡算力偏弱和多集群算力分散三道约束，MiniMax-M4 把注意力 KV 压到每 token 17.0 KiB、按 4 KiB NVMe 页对齐、用功耗感知调优对抗持续预填充降频，再把 RL 拆到多集群训练 28 个专家后收束，四层环环相扣[[1]](https://arxiv.org/abs/2612.11484)。
- **MSA2 用 128:1 共享 KV 与无旋转 Value，让 16-token 块刚好等于 4 KiB SSD 页**。128 个查询头共享 1 个 KV 头，256 维压缩向量中 64 维做 RoPE、192 维直接作无旋转 Value，避开 DeepSeek-V4 VO-RoPE 在 BF16/FP8 下的逆旋转舍入误差；每块 16 个 token 在 FP8 下占 4,096 字节，与 NVMe 页 1:1 对齐实现零读放大，SM100 内核较 MSA 在 FP8 解码提速 8.00×、BF16 前向提速 3.98×[[1]](https://arxiv.org/abs/2612.11484)[[2]](https://github.com/MiniMax-AI/MSA)。
- **MFlashKV 让加速器直接驱动 NVMe I/O 队列，靠 2 层前瞻盖住 SSD 延迟**。Linux 内核模块 `mflashkv_target.ko` 接管控制器并导出队列，CUDA warp 或昇腾 950 AIV 通过 `submit_batches` / `finish_batches` 两阶段流式 API 直接发起 4 KiB 块读取，零 CPU 介入、无常驻轮询核；在匹配全 HBM 单请求 TPOT 的同时靠更高并发拉高吞吐，每 GB KV 存储成本降低约 99.4%[[1]](https://arxiv.org/abs/2612.11484)[[3]](https://github.com/MiniMax-AI/MFlashKV)。
- **在国产异构超节点与高密度 GPU 上，瓶颈先撞在 AFD 通信拐点与 TDP 功耗墙**。Attention-FFN 分离（AFD）下 EP16 落在 FP4 SwiGLU 算术强度与 INT8 combine 通信的交点；持续预填充阶段算子未到算力屋顶便先触发降频，单纯限频会倒退 60%–150%，而减少片外访存的能耗导向调优把多层预填充延迟拉低约 6%，其中超一半收益来自下游算子的频率恢复[[1]](https://arxiv.org/abs/2612.11484)。
- **多模态 MoE 必须把文本与视觉的负载均衡拆开处理**。文本 token 维持偏置路由加有界带符号计数；视觉 token 改用块级 Expert-Choice 路由，在不破坏文本因果掩码、不污染文本负载统计的前提下消掉图像空间热点；优化器升级为 10 步 Newton-Schulz Muon（将低至 $`10^{-5}`$ 的归一化奇异值拉近 1），从 1M 中训起即贯通 1D 块 FP4 QAT 直到 RL 结束[[1]](https://arxiv.org/abs/2612.11484)。
- **后训练用「先扩后收」绕开单集群同步墙，MOPD 靠降动量与阶段式视野扩张压低 6 倍以上算力**。28 个领域专家经 CISPO 与联合分位数推理 token + 轮次惩罚（总 token 少约 20% 且通过率更高）独立收敛后，经多教师在线策略蒸馏（MOPD）合回单模型；把 Muon 动量从 $`\beta = 0.95`$ 降到 $`0.80`$ 将 100 步噪声漂移压到 $`0.464\times`$，阶段式视野扩张仅用 40% 预算即追平或超过专家，对比全长直接蒸馏需要超过 2.5 倍预算[[1]](https://arxiv.org/abs/2612.11484)。
- **Forge V2.0 把万亿模型 RL 的切换开销压进十秒级**。EPD 分离配 5–10 秒原地 P/D 热切换、占全量 1%–10% 的 Delta 专家热切换（3T 模型切换小于 10 秒）、Fast MegaEngine 半异步长尾通道（P90 过期度降 37%、P99 降 68%）与 DSpark 锚点重放（EAL 稳在 4.4–4.6），外层由 AFlow 提供零侵入 OpenAI/Anthropic 协议网关[[1]](https://arxiv.org/abs/2612.11484)。

📎 与系列其他文档的分工：长上下文注意力基础（MHA/GQA/MLA、DSA、CSA/HCA）见 [LLM-31｜地基｜长上下文与注意力：从 MHA 到稀疏与线性注意力](./31-attention-long-context.md)；MoE 路由与专家并行基础见 [LLM-33｜地基｜MoE 混合专家：路由、负载均衡、训练与推理](./33-moe.md)；KV Cache 外置分层与复用总览见 [LLM-70｜系统｜KV Cache 装不进显存：分层、复用、压缩与外置系统的工程账](./70-kv-cache-offload.md)；Agent 负载下的 PD 分离与 Evolving Infra 见 [LLM-71｜系统｜当 Agent 流量吃掉推理：PD 分离的三件套与 8 种方案的分野](./71-agent-pd-disagg.md)；异步 RL 训练系统总览见 [LLM-55｜系统｜RL 训练系统：rollout 与训练分离、异步与 Agent 环境](./55-rl-systems.md)；工业技术报告索引见 [LLM-15｜索引｜LLM 必读论文清单与速查卡](./15-papers.md)。本篇只解剖 MiniMax-M4 引入的新架构与系统机制。

## 第 1 章 · 模型几何与系统协同总账：算力受限如何倒逼四层重设计

传统旗舰模型演进默认有一池同构、HBM 宽裕的顶配 GPU，算法团队先定参数量和注意力结构，基础设施团队再想办法塞进集群。MiniMax-M4 的出发点恰好相反：可用算力分散在多型号加速器（包含昇腾 950DT 这类 HBM 容量与带宽只有 NVIDIA GB300 的 0.50×、FP4 峰值算力只有 0.13× 的国产超节点）以及多个地理分散的训练集群上。要把总参数推到 2.74T、上下文拉到 1M 且维持原生多模态与长程 Agent 能力，每一层模型几何都必须替下一层系统减负。

![2.74T/66B 架构靠四层软硬协同突破显存、功耗与集群墙](assets/73-minimax-m4-arch-systems/fig-01.svg)

### 1.1 核心模型几何：2.74T 总参、66B 激活与 631M 原生视觉前端

MiniMax-M4 的主干是一个 68 层原生多模态 MoE Transformer，关键参数如下：

| 维度 | MiniMax-M4 配置 | 系统与显存含义 |
|---|---|---|
| 参数规模 | 2.74T 总参数 / 66B 激活参数 | 约 41.5× 稀疏度，FP4 路由权重把单步读取字节压至 BF16 的 1/4 |
| 层结构 | 68 层（前 4 层 Dense + 后 64 层 MoE） | 浅层稠密稳住表征，深层靠 384 路由专家扩容 |
| 隐藏与 FFN 维度 | $`h = 7168`$，专家中间维 $`f = 5120`$ | 对齐张量核块大小，支撑 AFD 下 EP16 屋顶线 |
| 专家配置 | 384 个路由专家（Top-4）+ 1 个共享专家 | 每 token 激活 4+1 个 FFN，兼顾通用路径与容量 |
| 归一化与稳定项 | 零中心 RMSNorm + QK-Norm（带权重衰减） | 压制 1M 长文与低精度训练中的注意力 logit 漂移 |
| 注意力机制 | MSA2（$`H_q=128, H_{kv}=1, d_h=256, d_R=64`$） | 每 token FP8 KV 仅 17.0 KiB，16-token 块 = 4 KiB |
| 视觉编码器 | 631M 参数 ViT-H（32 层，3D RoPE 26+26+26+2=80 维） | $`2\times 14\times 14`$ 时空切块 + $`2\times 2`$ 空间合并，图像压缩 4×、视频压缩 8×，最大压缩帧数 $`F_{\max}=4`$ |
| 上下文与训练预算 | 预训练 24K → 中训 192K → 1M（预训练 20% 算力）→ SFT → RL（预训练 21% 算力） | 中训与 RL 合计投入超过预训练 40% 的算力 |

与纯文本基座外挂视觉适配器的路线不同，MiniMax-M4 把 631M ViT-H 作为端到端原生多模态组件纳入预训练、中训与多模态 RL。3D RoPE 把 80 维旋转通道按 $`26 + 26 + 26 + 2`$ 分别分配给时间、高度、宽度与余量维度，使静态图像与多帧视频共用同一套时空位置编码。

### 1.2 三道硬件硬约束如何锁定全栈架构

从图 1 可以看到右侧标红的四项设计约束直接对应四层工程选择：

1. **HBM 容量与带宽墙**：2.74T 模型的权重即便压到 FP4 也要占用可观显存，若 1M 上下文的 KV Cache 继续留在 HBM，高并发长程 Agent 立刻触发显存墙。因此注意力不能只在算法上「稀疏」，必须把每块 KV 精确压成 4 KiB，以便直接落在 NVMe SSD 物理页上。
2. **TDP 功耗墙**：当算子被高度融合、低精度单元拉满后，持续预填充阶段还没摸到算力屋顶就先撞到芯片 TDP 封顶触发动态降频。单看微基准优化高功耗 GEMM，反而会让同一条流水线上的后续算子集体降频。
3. **跨集群同步墙**：长程 Agent RL 需要海量沙箱 rollout，但单一大集群既难扩容也怕整群故障。把 RL 拆成 28 个领域专家在不同集群异步推进，再用在线蒸馏统一收束，是用算法结构绕开物理互联瓶颈。

> 🧭 **回到主线**：硬件约束决定了 MiniMax-M4 必须先解决百万上下文的 KV 体积与块对齐问题——下一章拆解 MSA2 怎样把 128 个查询头压缩成每块 4 KiB 的稀疏 KV，并靠双层前瞻为 SSD 卸载腾出隐藏窗口。

## 第 2 章 · MSA2 稀疏注意力：128:1 共享 KV、无旋转 Value 与 4 KiB 块对齐

长上下文稀疏注意力在 2025–2026 年迅速分化：DeepSeek-V3.2 引入 DSA，DeepSeek-V4 演进为 CSA/HCA（带 VO-RoPE），MiniMax-M1 用闪电线性注意力。到了 MiniMax-M4，团队推出 **MSA2（MiniMax Sparse Attention 2）**，核心目标很具体：把单 token KV 体积压到足够小、把稀疏选择粒度对齐到 4 KiB 存储页、同时把索引计算和 KV 读取藏进前两层的计算中[[1]](https://arxiv.org/abs/2612.11484)[[2]](https://github.com/MiniMax-AI/MSA)。

![MSA2 相对 MSA 全线提速，FP8 解码吞吐达到 8.00 倍](assets/73-minimax-m4-arch-systems/fig-02.svg)

### 2.1 Shared-KV 128:1 与无旋转 Value：省下 4 倍 KV 且避开逆旋转误差

MSA2 在每一层配置 $`H_q = 128`$ 个查询头，但全部共享 **1 个 KV 头**（$`H_{kv} = 1`$），单 token 仅缓存一个 256 维压缩向量 $`c_j \in \mathbb{R}^{256}`$。这个向量内部切成两段：

- 前 64 维 $`c_j^R \in \mathbb{R}^{64}`$ 施加 RoPE 旋转位置编码，与查询的旋转分量做位置敏感匹配；
- 后 192 维 $`c_j^N \in \mathbb{R}^{192}`$ 不施加旋转（NoPE），既拼接进 Key 参与内容匹配，又**直接作为 Value 使用**（$`v_j = c_j^N \in \mathbb{R}^{192}`$）。

这步「无旋转 Value」设计直接针对一个隐蔽的数值痛点：在 DeepSeek-V4 这类对 Value 也施加旋转（VO-RoPE）的方案里，聚合输出后需要再做一次逆旋转还原，在 BF16 尤其是 FP8 精度下会引入额外的逆旋转舍入误差；同时，MSA2 把完整 Key 维度保持在 $`d_k = 256`$、Value 维度取其无旋转切片 $`d_v = 192`$，既省掉单独存 V 的空间，也消除了逆旋转的精度损失与额外算子开销。

按 68 层、每 token 256 维、FP8（1 字节/元素）算总账：

```math
\text{KV}_{\text{token}} = 68 \times 256 \times 1\text{ B} = 17{,}408\text{ B} \approx 17.0\text{ KiB/token}
```

这个体积是前代 MSA 的 $`1/4`$。更重要的是，按单个注意力层看，一个 16-token 块（$`B_k = 16`$）在 FP8 下的物理大小恰好是：

```math
\text{BlockSize} = 16 \times 256 \times 1\text{ B} = 4{,}096\text{ B} = 4\text{ KiB}
```

4 KiB 正是标准 NVMe SSD 的最小物理页大小。过去把 KV 块写进 SSD 时，若块大小是 64 token 或多头展开的几百 KB，随机读取要么浪费 PCIe 带宽（读放大），要么跨页拆分导致 IOPS 翻倍；MSA2 把 16-token 块长写死在模型架构里，让一次稀疏块选中直接对应一次 1:1 的 4 KiB SSD 页读取。

### 2.2 压缩多头索引器与 32-bit 打包 TopK

在 1M（$`1{,}048{,}576`$）上下文长度下，每层共有 $`65{,}536`$ 个 16-token 块，MSA2 每次固定选出 $`k = 128`$ 个块（共 2,048 个 token）参与稀疏注意力。如果索引器本身很重，就会反客为主拖慢推理。MSA2 用三项技巧把索引开销压到极低：

1. **4:1 学习型 softmax 池化压缩**：索引器拥有 $`H_I = 16`$ 个头、单头维度 $`d_I = 128`$，先把每 4 个连续 token 的索引 Key 经可学习权重做 softmax 池化压缩为 1 个代表向量，使待打分长度先缩 4 倍。
2. **无 `exp` 块最大分打分**：块得分直接取块内子向量点积的最大值，省去指数运算与归一化，进一步用块级 FP4 量化索引器的 Q/K 降低计算与访存。
3. **32-bit 键打包 TopK**：1M 上下文恰好有 $`2^{16} = 65{,}536`$ 个块，块编号刚好装进 16-bit 无符号整数；索引得分先做保序映射转成 16-bit 可比较编码，与 16-bit 块号拼成一个 32-bit 整型键，让 GPU 上单次 32-bit 排序/直方图 TopK 直接完成筛选。

另外，因为每个查询 token 实际参与 softmax 的历史 token 数量恒定为 $`128 \times 16 = 2{,}048`$，不随总上下文从 24K 涨到 1M 而扩散，所以外推长度使用 YaRN 时**不需要再乘注意力温度缩放系数**。

### 2.3 双层前瞻（2-Layer Lookahead）与 SM100 内核实测

常规稀疏注意力在同一层内「先算索引 → 再选块 → 再读 KV → 再算注意力」，串行依赖让预取无从下手。MSA2 引入 **$`m = 2`$ 双层前瞻**：第 $`n`$ 层的索引器不读取第 $`n`$ 层的隐状态，而是直接读取往前两层的 pre-MoE 隐状态经第 $`n`$ 层归一化后的表示 $`\text{RMSNorm}_n(x'_{n-2})`$。

这一改动把第 $`n`$ 层的「块打分 + TopK + SSD/跨卡 KV 预取」整整提前了两个 Transformer 层的计算时间（约数毫秒级重叠窗口）。在训练反向传播中，MSA2 改用 **Q-outer 反向内核**，将 KV 侧的全局原子累加流量压缩到：

```math
\frac{d_k}{d_k + d_v} = \frac{256}{256 + 192} = \frac{256}{448} \approx 57.1\%
```

在前向和推理路径上，MSA2 还引入 **投机在线 softmax（Speculative Online softmax）**（约带来 10% 加速）。图 2 总结了论文 §3.1.2 与 `MiniMax-AI/MSA` 仓库披露的 SM100 内核吞吐（作者口径，以 MSA 为 1.00× 基线）：BF16 前向 **3.98×**、BF16 反向 **1.54×**、FP8 prefill **4.48×**、FP8 decode **8.00×**。

> 🧭 **回到主线**：MSA2 把单块 KV 精确锁成 4 KiB 并提前 2 层给出块号，但若仍走操作系统文件系统和 CPU 线程去读 SSD，延迟抖动立刻会打穿 2 层前瞻窗口——下一章看 MFlashKV 如何把控制面彻底交到加速器自己手里。

## 第 3 章 · MFlashKV：加速器直驱的 4 KiB NVMe SSD KV 存储

在 [LLM-70](./70-kv-cache-offload.md) 里我们梳理过 LMCache、HiCache、Mooncake 等分层卸载系统，它们大多围绕「GPU HBM ↔ host DRAM ↔ RDMA/分布式缓存 ↔ SSD」展开，I/O 调度仍绕不开主机 CPU 线程或文件系统的页缓存。MiniMax-M4 同期以 MIT 协议开源的 **MFlashKV** 选了一条更彻底的底层路径：直接把 NVMe SSD 的 I/O 队列对暴露给 GPU warp 或昇腾 AIV，让加速器核函数在原生流上读写 4 KiB 裸块[[1]](https://arxiv.org/abs/2612.11484)[[3]](https://github.com/MiniMax-AI/MFlashKV)。

![MFlashKV 让加速器直接驱动 NVMe 队列，切掉 CPU 路径与读放大](assets/73-minimax-m4-arch-systems/fig-03.svg)

### 3.1 接管控制器与双后端传输路径

MFlashKV 的核心由主机侧内核模块与加速器侧发起端两部分构成：

- **Target 端（`mflashkv_target.ko`）**：在 SSD 所在宿主机上卸载原生 `nvme` 驱动、独占接管指定 NVMe 控制器（不格式化介质，停止后可恢复），创建多组 I/O 队列对并导出队列内存、数据中转槽位与门铃（doorbell）地址，控制接口暴露于 `/dev/mflashkv_target`。
- **NVIDIA CUDA 发起端（`mflashkv::cuda`，SM90+）**：支持两种物理链路——本地 SSD 模式由 GPU warp 直接写 NVMe 提交队列（SQ）并敲响门铃，`finish` 阶段读完成队列（CQ）快照后通过 **Hopper TMA** 把中转槽加载进共享内存，再用 16 个 warp 分散写入请求缓冲区；远程 SSD 模式经由 **DOCA GPUNetIO + RoCEv2 RC 队列对** 访问远端 SSD 宿主机。
- **昇腾 950 AIV 发起端（`mflashkv::ascend`）**：由 AIV 矢量核直接驱动专用 **UDMA** 队列，读写同一宿主机上 CPU URMA 端点导出的内存段。

### 3.2 `submit_batches` / `finish_batches` 两阶段流式 API

在多轮长对话或 Agent 解码场景里，传统异步卸载常启一个常驻 GPU 轮询核或 CPU I/O 线程池，既占 SM 又引入不可控尾延迟。MFlashKV 把每个 NVMe 队列对抽象为一条 `IoLink`，每个批次用 `IoBatch`（含请求列表、设备侧计数与逐请求状态）描述，暴露两个非阻塞流操作：

1. **`submit_batches`**：在加速器原生计算流上读取设备侧请求计数，发出第一波 NVMe 读/写请求并立即返回，**没有常驻轮询核，也没有逐 I/O 的 CPU 介入**。由于计数和请求列表都在设备内存中，应用可以直接复用同一个 CUDA Graph 重放不同请求量。
2. **`finish_batches`**：等待第一波完成，接着发出并排空剩余波次；一旦该核在流上结束，下游 MSA2 注意力核就能安全消费返回到 HBM 的 4 KiB KV 块。

把这两步卡进 MSA2 的双层前瞻节拍里，数据流严丝合缝：

| 执行时刻 | 主干计算流（Attention + MoE） | MFlashKV 流（提前 2 层） |
|---|---|---|
| 第 $`n-2`$ 层末尾 | 产出 pre-MoE 隐状态 $`x'_{n-2}`$ | 第 $`n`$ 层索引器打分并选出 128 个 4 KiB 块号 |
| 第 $`n-1`$ 层执行中 | 执行第 $`n-1`$ 层注意力与 MoE | 调用 `submit_batches` 发起第 $`n`$ 层 SSD 块读请求 |
| 第 $`n`$ 层开始前 | 准备进入第 $`n`$ 层稀疏注意力 | 调用 `finish_batches` 排空并在 HBM 就位 128 块 KV |

单请求每层只需读取 $`128 \times 4\text{ KiB} = 512\text{ KiB}`$，全部 68 层合计 $`34\text{ MiB}`$；得益于 4 KiB 零读放大与 2 层计算窗口掩盖，论文报告 MFlashKV 在维持与全 HBM 方案同等 TPOT 的前提下，靠卸掉 HBM 压力换取更高并发吞吐，同时把每 GB KV 存储硬件成本压低约 **99.4%**。

> 🧭 **回到主线**：MFlashKV 解决了 1M 上下文「装不下」的问题，但把 2.74T 模型部署到异构超节点和高密度 GPU 集群时，吞吐和延迟还会撞上另外两堵墙：MoE 并行拐点与芯片 TDP 功耗墙——下一章算清这两笔账。

## 第 4 章 · 异构推理、AFD 与功耗墙编程：当 Roofline 不再由峰值算力决定

过去做推理优化，大家习惯把 Roofline 简化成「HBM 带宽屋顶 + 峰值算力屋顶」。MiniMax-M4 报告 §3.3 给出的生产实测打破了这个惯性：在昇腾 950DT 这类异构超节点上要靠 Attention-FFN 分离（AFD）与精准 EP 配比卡进算力通信交点；在持续预填充负载上，芯片先撞上的不是理论算力上限，而是 **TDP 功耗墙引发的跨算子频率拖累**[[1]](https://arxiv.org/abs/2612.11484)。

![AFD 下 EP16 落在算力与通信交点，EP8 读权重翻倍而 EP32 撞通信墙](assets/73-minimax-m4-arch-systems/fig-04.svg)

### 4.1 异构超节点实测与 AFD EP16 拐点推导

在评估的国产超节点配置中，昇腾 950DT 单芯片 HBM 容量与带宽约为 NVIDIA GB300 的 **0.50×**，FP4 峰值算力约为 **0.13×**。靠 MSA2 极小 KV、独立索引器设备（延迟降低 **10%**、吞吐损失 **<2%**）以及 QK/O 投影 GEMM 与 RMSNorm/RoPE/FP8 量化/reduce-scatter 融合（延迟降低 **8%**），MiniMax-M4 在 100 tps/user 的在线延迟目标下跑出 **1,589 tps/chip** 的解码吞吐（作者自报服务配置口径）。

支撑这一吞吐的核心拆分策略是 **AFD（Attention-FFN Disaggregation，注意力与前馈分离）**——把 Attention 实例与 MoE FFN 实例拆到不同节点组，使 FFN 侧可以汇聚更大有效批次。报告对 FP4 SwiGLU 专家给出了显式算术强度公式：

```math
I_{\text{FFN}}(n_e) = \frac{6 h f \, n_e}{3 \beta_4 h f + c \, n_e}
```

其中 $`h=7168, f=5120`$ 为隐藏与专家中间维，$`n_e`$ 为单专家平均分到的 token 数，$`\beta_4`$ 为 FP4 每参数字节数（含块缩放元数据），$`c`$ 为每 token 激活读写开销；对应的 AFD 最佳有效每专家批次满足 $`n_e^{\text{AFD}} \approx \frac{b R_A}{12 g}`$（由单卡并发、注意力通信比与硬件算力决定）。结合跨微批共享专家融合与 **INT8 combine** 通信压缩，384 个路由专家的 EP 并行度呈现清晰的倒 U 型拐点（图 4）：

- **EP8（每卡 48 专家）**：单卡常驻专家过多，每步读取的权重字节数约是 EP16 的 2 倍，HBM 带宽提前吃满；
- **EP16（每卡 24 专家，最优）**：权重读量与 INT8 combine 通信量刚好落进 FP4 算力屋顶的甜点区；
- **EP32（每卡 12 专家）**：每专家分到的有效 token 数过小，还没爬到计算屋顶就先撞上 combine 通信延迟墙。

### 4.2 功耗墙编程：为什么「更快的单算子」可能拖慢整层推理

这一节是 MiniMax-M4 对 GPU 系统工程最有启发性的一笔账。在持续预填充（sustained prefill）等满载长稳态场景下，加速器长期紧贴 TDP 功耗上限运行。动态功耗与单次操作能耗随核心频率 $`f`$ 呈超线性关系：

```math
P_{\text{dyn}} \propto f^{\kappa} \quad (\kappa > 2), \qquad E_{\text{op}} \propto f^{\kappa - 1}
```

当一个高算力密度、高片外访存的投影 GEMM 算子把瞬时功耗顶到 TDP 上限时，硬件电源管理会拉低工作频率；由于芯片频率与热/功耗滑窗状态在时间上是共享的，**这个高功耗算子留下的降频尾巴会直接砸在紧随其后的 MSA2 注意力和 MoE 算子上**。

论文做了两组极具说服力的对照实验：

1. **隔离验证溢出效应**：把上游高功耗投影替换成功耗受限占位符后，下游未改动的 MSA2 与 MoE 算子性能自动回升约 **10%**；
2. **反例证伪朴素限频**：如果试图靠人为限制频率或把高功耗算子串行化来省电，端到端吞吐不但没有受益，反而直接退化 **60%–150%**。

真正有效的做法不是「压慢算子」，而是**以能耗为中心做算子调优**：优先减少不必要的片外 HBM 流量与冗余数据搬运，把每次有效浮点运算对应的能耗降下来，自然释放功率裕度。这套能耗导向调优让多层 prefill 端到端延迟下降约 **6%**，且超过一半的加速并非来自被改写算子本身，而是来自下游算子的频率恢复。同时，为了避免热态/频态漂移污染微基准对比，报告强制采用 **ABBA 交替端到端基准协议**（在稳态热环境下交错测量 A、B、B、A 两个变体）。

### 4.3 Fast MegaEngine：136 个常驻 Megakernel 与零 NCCL 通信

在低延迟小批次解码与 RL 长尾 rollout 场景下，常规框架每层切出十几个小核加 NCCL 集合通信，主机发射延迟与同步栅栏会把时间账切成碎片。MiniMax-M4 打造的 **Fast MegaEngine** 在 8 路张量并行（TP8）下把整条解码前向压缩到极致：

- **每层 2 个常驻 Megakernel**：68 层全步仅发射 **136 个核**（承担前瞻索引的 Rank0 卡为 **137 个核**），并借助依赖核提前发射（early dependent kernel launch）把发射间隙压到近乎为零；
- **Peer-Mapped GPU Arena 替代 NCCL**：卡间交换不走 NCCL、不做全局 grid barrier、不回 host 同步，直接向对端映射的 GPU 显存区写入 **16 字节带 epoch 标签的记录**，由接收方自旋读取即进入下一阶段；
- **索引计算零暴露**：Rank0 在其余卡执行第 $`n`$ 层主体计算时，顺带算出第 $`n+1`$ 层的稀疏索引结果。

> 🧭 **回到主线**：推理侧靠 MSA2、MFlashKV、AFD 与功耗墙协同跑通了 2.74T/1M 的在线服务，但模型本身要在 1M 多模态与低精度下稳定收敛、且训练与推理精度口径不撕裂，还要看训练侧的架构与优化器设计——下一章进入多模态 MoE、10 步 Muon 与全链路 QAT。

## 第 5 章 · 多模态 MoE 均衡、10 步 Muon 与全链路低精度训练

把 2.74T 参数、384 路由专家、631M ViT-H 视觉前端和 1M 上下文塞进同一条训练流水线，三个老问题会同时爆发：图像 patch 扎堆挤爆少数专家、Muon 在部分早晚层奇异值衰减导致更新幅值掉档、以及训练用 BF16 推理换 FP4 带来的长程 RL 精度失配。MiniMax-M4 在报告 §2.2–§2.4 及 §4–§5 中对架构、优化器和量化策略逐一给出定向解法[[1]](https://arxiv.org/abs/2612.11484)。

![模态分离路由加全链路低精度，把 1M 中训到 RL 的训练推理口径拉齐](assets/73-minimax-m4-arch-systems/fig-05.svg)

### 5.1 模态分离 MoE 负载均衡：视觉走块级 Expert-Choice，文本保因果偏置

在统一多模态 MoE 里，如果让文本 token 和视觉 patch 共用一套 Token-Choice 路由加偏置均衡，会出现严重的互害：一张高清图片里大面积相似背景 patch 会把路由集中打向少数几个专家，触发强烈的空间热点；而为了拉平视觉负载调大的专家偏置，又会反向扭曲文本 token 的路由分布。反之，若直接给文本也上 Expert-Choice，又会因跨位置竞争破坏自回归因果性。

MiniMax-M4 采取**模态分离负载均衡**：

- **文本 token**：保留无辅助损失的偏置路由（bias routing），搭配有界带符号不均衡计数器（bounded signed imbalance counter）平滑调整路由偏置，严格保持因果性；
- **视觉 token**：改用**块级 Expert-Choice（block-wise Expert-Choice）**路由——在每个视觉块 $`B`$ 内由每个专家反选得分最高的视觉 token，单专家容量上限按块大小设为：

```math
c_B = \min\left(\left\lceil \frac{k |B|}{E} \right\rceil,\; |B|\right)
```

这样一来，单张或单组图像内的空间冗余被天然均摊到全部 $`E = 384`$ 个专家上，既没有跨模态的负载统计污染，也不会引入文本侧未来信息泄露。

### 5.2 10 步 Newton-Schulz Muon：把低至 1e-5 的奇异值拉回 1

Muon 优化器通过 Newton-Schulz 迭代近似梯度动量矩阵的符号函数 $`\texttt{msign}(X)`$，但在 2.74T 深层模型上，作者发现即便在 TF32 下运行 10 步 Polar Express 迭代，少数极早期和极晚期层的实际更新 RMS 依然远低于目标值 0.2——根因在于这些层的动量矩阵里存在大量极小归一化奇异值，常规迭代系数无法把它们有效推近 1。

报告附录 C 给出一套定制的 **10 步 Newton-Schulz 系数表**，每步按五次多项式推进：

```math
X_k = a_k X_{k-1} + b_k (X_{k-1} X_{k-1}^{\top}) X_{k-1} + c_k (X_{k-1} X_{k-1}^{\top})^2 X_{k-1}
```

这套系数将低至 $`10^{-5}`$ 的归一化奇异值也映射接近 1，使所有 Muon 参数层的实测更新 RMS 稳定在约 **0.2**。工程切分上遵循结构对齐原则：QKV 投影按注意力头切开分别正交化，SwiGLU 的 FC1 拆成 gate 与 up 两块分别正交化；ViT 编码器、词嵌入（embedding）与 LM-Head 继续保留 **AdamW**。

### 5.3 从 1M 中训贯通 RL 的 QAT、草稿接力与训练基础设施

为了消除「BF16 训练 + FP4 推理」在长程 RL 阶段引发的策略概率漂移（train-inference mismatch），MiniMax-M4 从 **1M 上下文 mid-training** 开始就开启感知量化训练（QAT），并一路贯通至 SFT 与全部 RL 阶段：

- **分模块精度配方**：384 个路由专家采用 **1D 块缩放 FP4（不加 Hadamard 旋转）**；注意力与共享专家采用 **FP8**；MSA2 索引器的 Q/K 采用 **块 FP4**；反向传播使用反量化后的操作数在 **BF16** 下完成梯度计算，兼顾效率与数值稳态。
- **投机解码草稿接力**：预训练阶段挂接 **1 层 MTP** 头；进入 1M 中训后切换为 **5 层稠密 DSpark** 草稿头并贯穿至 RL，草稿梯度截断不回传主干，既避免干扰主模型表征，又在上线前就备好高接受率投机解码器。
- **大规模多模态训练基础设施（§3.2）**：
  - **UltraEP**：异步副本同步叠加 DMA 梯度归约，隐藏 384 专家的跨节点通信；
  - **三级 ViT 负载均衡**：依次做数据并行（DP）预分配 → 图像级最长处理时间优先（LPT）排程 → 动态虚拟 ViT-CP（上下文并行），消除多分辨率图文混排长尾；
  - **MagiSparse CP + KL 反向预取**：适配 MSA2 的稀疏上下文并行，在反向计算时提前预取 KL 块；
  - **MGraph + LLM 根因 Agent + `/dev/shm` 异步检查点**：全 rank 依赖图分析器结合 LLM Agent 自动定位卡死与慢节点，配合内存盘异步落盘减少中断损失。

> 🧭 **回到主线**：底座能力与 1M 低精度训练推理口径对齐之后，真正拉开复杂编程、科学计算与真实电脑操控差距的是投入 21% 预训练算力的后训练阶段——下一章看 MiniMax-M4 如何用 28 个专家与多教师在线蒸馏突破单集群 RL 上限。

## 第 6 章 · 先扩后收的后训练：MSynth、28 专家 RL 与多教师在线蒸馏（MOPD）

多领域 Agent RL 有一个公认的工程死结：把代码、芯片设计、金融建模、GUI 操控、科学研究全部塞进同一个巨型集群联合训练，不仅不同任务的沙箱耗时相差百倍、奖励尺度互相打架，而且跨地域多集群也无法跑同步梯度聚合。MiniMax-M4 的答案是 **Scale-Out-Then-Scale-In（先扩后收）**：先把算力摊开到多个集群，联合领域专家并行练出 **28 个领域 RL 专家**，再通过 **MOPD（Multi-Teacher On-Policy Distillation，多教师在线策略蒸馏）** 收束回单一旗舰模型[[1]](https://arxiv.org/abs/2612.11484)。

![先扩后收后训练：28 个领域专家经 MOPD 阶段式扩张收束为单模型](assets/73-minimax-m4-arch-systems/fig-06.svg)

### 6.1 MSynth + Mill：把可验证 Agent 任务流水线化

高质量可验证环境是 Agent RL 的燃料瓶颈。MiniMax-M4 把每个任务抽象为 Harbor 标准的 **`(Query, World, Verifier)` 三元组**（问题、可执行世界状态、可自动判分的验证器）：

- **MSynth** 提供 1 条标准合成流水线与 3 条定向补短板流水线，覆盖代码仓库、终端运维、桌面 GUI、金融表格、模拟电路与科学计算等 7 大以上领域；
- **Mill** 在沙箱隔离下运行 **Author → Solver → Reviewer** 三角色精炼闭环：Author 出题并写验证器，Solver 独立求解暴露歧义或捷径，Reviewer 审查任务与验证脚本，把假阳性（作弊也能过测）与假阴性（正确解被判错）压到极低水平。

### 6.2 28 专家并行 RL：FP4 CISPO 与联合分位数推理预算控制

在 28 个领域专家的独立 RL 训练中，算法主干沿用自研的 **CISPO**（截断重要性采样权重），并针对 FP4 RL 做了两项关键数值加固：

1. **高精度主权重与随机舍入**：在 FP4 rollout 与低精度训练间保留高精度 SFT 主权重并引入随机舍入，防止小梯度在量化网格上归零；
2. **调大 AdamW $`\varepsilon`$ 抑制 LM-Head 漂移**：在大词表输出头处，大量未被采样到的 token 仍会积累微小的 softmax 残差梯度，常规极小 $`\varepsilon`$ 会把这些残差噪声放大成词表漂移；调大 LM-Head 的 AdamW $`\varepsilon`$ 有效阻尼了这一漂移。

在推理效率控制上，单纯按绝对长度罚分往往把难题也压成浅思考。MiniMax-M4 设计了**联合分位数相对推理 token + 轮次惩罚**（joint quantile-relative reasoning-token + turn penalty）：在同一组采样内按分位数相对比较消耗的推理 token 数与交互轮次，惩罚多余空转而不伤害深度求解。结果表明，该机制在**减少约 20% 总输出 token** 的同时实现了**更高的任务通过率**，并训练出可平滑切换的 5 档推理预算（`low` / `medium` / `high` / `xhigh` / `max`）。在 Code++、OSWorld V2.1 与 Frontier Finance 上，从 `low` 调到 `max` 分别换回 **+18.3 / +10.6 / +7.4** 分，对应输出 token 增长 **1.5× / 1.9× / 5.7×**（作者实测口径）。

### 6.3 MOPD：采样对数概率差、Muon 降动量到 0.80 与阶段式视野扩张

怎么把 28 个专家的能力无损合进 1 个 2.74T 模型？常规做法有两个坑：离线 SFT 蒸馏遇到长程多轮交互会产生严重分布偏移；传统在线蒸馏如果要求 28 个教师实时 rollout 并回传全词表 logits，计算与显存成本立刻爆炸。

MOPD 给出三项极干净的工程与数学突破：

1. **只传采样 token 对数概率差**：由学生模型自己与环境交互产出轨迹，再把轨迹送给对应领域教师做一次**批处理 prefill**，仅计算实际采样 token 上的 $`\log \pi_{\text{teacher}} - \log \pi_{\text{student}}`$，裁切后直接作为优势信号喂进 CISPO 目标——既无需教师解码 rollout，也无需传递全词表分布。
2. **Muon 动量从 $`\beta = 0.95`$ 降到 $`0.80`$**：这是论文 §6.3 最值得细读的理论洞察。在线蒸馏的梯度信号本身就比纯稀疏奖励 RL 稠密得多，高动量 $`\beta = 0.95`$ 反倒会拉长过时噪声的记忆尾巴。在 Nesterov 动量形式下，将 $`\beta`$ 从 0.95 降至 0.80，当前步梯度的线性权重 $`1 - \beta^2`$ 提升到 **36%**，对应方差能量占比达 **74%**，100 步累积噪声漂移压到原值的 **$`0.464\times`$**，实测将蒸馏对数概率差距从 **-0.060 收窄到 -0.048**。
3. **阶段式视野扩张（Staged Horizon Expansion）**：长程 Agent 轨迹动辄数万 token、几十轮交互，从第一步就按全长做在线蒸馏，大部分算力浪费在重复生成早早就跑偏的后半段。MOPD 先在短前缀视野上蒸馏，仅耗费 **10%–15%** 的 GPU 时就能收窄 **≥80%** 的策略差距，随后逐级拉长视野；全流程在 **40%** 算力预算内即追平甚至超过单领域专家，而直接做全长在线蒸馏需要超过 **2.5×** 的算力预算（省超 6 倍算力）。

> 🧭 **回到主线**：28 个专家轮流充当教师、百万上下文多模态长尾轨迹并行 rollout，没有一套专门面向万亿 MoE 的弹性 RL 引擎根本跑不起来——下一章看 Forge V2.0 与 AFlow 怎样把这套后训练算法变成工程现实。

## 第 7 章 · Forge V2.0 与 AFlow：面向万亿多模态 RL 的弹性底座

在 [LLM-55](./55-rl-systems.md) 里，我们已经分析过第一代解耦式 RL 系统（如 verl、AReaL、初代 Forge）如何拆开 rollout 与训练。到了 2.74T 参数、原生多模态、28 个教师频繁切换的规模下，静态划分 P/D 配比、整模型重加载专家权重、以及超长尾 Agent 轨迹的过期度都会把集群利用率打穿。报告 §6.4 披露的 **Forge V2.0** 连同外部代理网关 **AFlow** 针对这四个瓶颈逐一重写[[1]](https://arxiv.org/abs/2612.11484)。

![Forge V2.0 解耦训练、推理与环境，用秒级热切换压平万亿 RL 气泡](assets/73-minimax-m4-arch-systems/fig-07.svg)

### 7.1 EPD 原地秒级热切换与预测式调度

多模态 Agent RL 的单步负载在「图像编码（E）→ 长上下文预填充（P）→ 深度思考解码（D）」之间剧烈摆动。Forge V2.0 把推理池细分为 **EPD 分离**（含多模态共享 ViT 编码器，为多模态 RL 带来 **+4.6%** 吞吐提升），并实现三项调度优化：

- **5–10 秒原地 P/D 热切换**：节点无需重启进程即可在 5–10 秒内切换 prefill 与 decode 角色，动态吸收多轮交互中 P/D 负载比的瞬时反转；
- **预测式 rollout 调度**：依据当前批次的在途轨迹进度预测未来几步的 P/D 需求曲线，吞吐比固定配比高 **+51%**，比事后响应式调度高 **+13%**；
- **Fast MegaEngine 半异步长尾通道**：把极少数耗时最长的拖尾 Agent 轨迹剥离到低延迟 Fast MegaEngine 专用通道优先跑完，将策略过期度（staleness）的 **P90 压低 37%、P99 压低 68%**。

### 7.2 3T 模型的秒级 Delta 专家热切换与 7 秒容错恢复

在 MOPD 阶段，推理集群需要高频在 28 个领域教师模型之间切换以计算批处理 prefill 对数概率。如果每次切换都从存储重拉一份 2.74T 完整权重，集群时间几乎全花在加载上。

Forge V2.0 抓住一个关键结构事实：**全部 28 个领域专家均从同一份基础 SFT 检查点演化而来**，它们相对基座的权重增量高度稀疏且紧凑。通过 Checkpoint Service 实现 **Delta 专家热切换**：仅传输和覆盖差异增量（体积只有全量权重的 **1%–10%**），让接近 3T 规模的模型专家切换耗时压到 **<10 秒**。同样借助 HBM 常驻状态设计，单节点故障后的训练恢复耗时也被压到约 **7 秒**。

### 7.3 Tree-MSA、rollout 驱动 EPLB 与 DSpark 锚点重放

进入训练与解码微观优化层面，Forge V2.0 补齐了三块拼图：

- **Tree-MSA 与主路径优先打包**：对同一 prompt 分叉出的多条 rollout 轨迹构建共享前缀树，避免重复计算公共上下文的稀疏注意力，同时按主路径优先打包压平批内填充气泡；
- **rollout 驱动的专家负载均衡（EPLB）**：用真实 rollout 阶段统计到的热点专家分布实时指导专家副本重排，实测带来 **训练 +15%、解码 +18%、预填充 +6%** 的全链路收益；
- **DSpark rollout 锚点重放（RAR）**：如果在线 RL 期间投机解码草稿模型 DSpark 停滞不更新，策略分布漂移会导致期望接受长度（EAL）从 **4.42 掉到 4.23**，拖慢整群 rollout 速度；通过锚点重放持续校准 DSpark，将 EAL 稳在 **4.4–4.6**；
- **AFlow 零侵入协议网关**：对外暴露标准 OpenAI 与 Anthropic 兼容接口，把真实世界的编程脚手架、浏览器与桌面 Agent 工具链直接接入 RL 采集闭环，无需为每个外部 Agent 改写 SDK。

> 🧭 **回到主线**：拆完四层架构、推理、训练与 RL 底座后，最后一步是把 MiniMax-M4 放回 2026 年末的工业全景里对照坐标，分清哪些已经开源可直接复用、哪些受限于未发权重尚待验证。

## 第 8 章 · 与业界同期方案对照及开源落地边界

把 MiniMax-M4 与同期公开的旗舰模型和系统论文并排对照，能清楚看出 2026 年末大模型系统的三条分化趋势：注意力进一步向硬件页大小靠拢、KV 卸载走向加速器直连、后训练全面进入「多专家并行 RL + 在线蒸馏收束」。

![对比 2026 四条万亿级系统路线，MiniMax-M4 的差异在 SSD 直连与功耗协同](assets/73-minimax-m4-arch-systems/fig-08.svg)

### 8.1 四个核心工程维度的横向落点

1. **稀疏注意力与 KV 存储**：DeepSeek-V4 用 CSA/HCA 把百万上下文单 token 算力和 KV 压进 HBM 边界内；Evolving Infra 站在服务层，不改模型权重，靠对称引擎（6.2 秒换 phase）+ 共享 L2 池 + branch count 目录拯救 Agent 前缀缓存；MiniMax-M4 则选择模型-存储联合设计——把 MSA2 块大小钉死在 4 KiB，再配 MFlashKV 把 SSD 直接接进加速器执行流。三者并不互斥，对于超长上下文高并发多租户场景，MFlashKV 的零 CPU NVMe 思路甚至可以作为外置分层存储的新一代后端底座。
2. **推理拆分粒度**：EPD（编码-预填充-解码）+ AFD（注意力-FFN 分离，EP16）把多模态、长上下文和超多专家的异构计算特征拆到物理边界，配合 5–10 秒原地 P/D 热切换，兼顾了异构芯片利用率与突发流量弹性。
3. **功耗墙成为显式优化维度**：在 FP4/FP8 把算子推向硬件热设计功耗上限的 2026 年，MiniMax-M4 首次在旗舰技术报告里系统量化了「跨算子功耗-频率溢出」和「能耗导向访存缩减 + ABBA 交替评测」，这对所有运行在 Blackwell、Rubin 及国产高密超节点上的推理团队都有直接迁移价值。
4. **开源可复用资产清单（截至 2026-12-12）**：
   - **已开源可直接研究/复用**：`MiniMax-AI/MFlashKV`（MIT 协议，CUDA SM90+ 本地/RoCEv2 与昇腾 950 AIV UDMA 代码 + 设计文档）、`MiniMax-AI/MSA`（MIT 协议，SM100 稀疏注意力与 CuTe-DSL/CUDA 内核，以及社区维护的 `nv_dev` MSA2 分支）、技术报告全文 `arXiv:2612.11484`[[1]](https://arxiv.org/abs/2612.11484)[[2]](https://github.com/MiniMax-AI/MSA)[[3]](https://github.com/MiniMax-AI/MFlashKV)。
   - **尚未开源**：MiniMax-M4 模型权重文件（官方仓库 `MiniMax-AI/MiniMax-M4` 注明“We will release the weights soon”[[4]](https://github.com/MiniMax-AI/MiniMax-M4)）；Forge V2.0、Fast MegaEngine、MSynth/Mill 与 AFlow 完整代码未开源；上游 vLLM、SGLang、llama.cpp 截至 2026-12-12 尚未合入 MiniMax-M4 / MSA2 模型支持 PR。

### 8.2 诚实清单：边界、自报口径与原报告坦承的局限

- **权重未发前的验证边界**：本文全部架构与系统参数均核自 `arXiv:2612.11484` 及 `MiniMax-AI/MSA`、`MiniMax-AI/MFlashKV` 官方仓库源码与文档，尚未在开源权重上做第三方端到端复现；等待权重发布与上游引擎合入后，才具备可复现的自部署压测命令与实测吞吐。
- **作者自报口径与基准不可直接横比**：MSA2 内核加速比（3.98× / 1.54× / 4.48× / 8.00×）、昇腾 950DT 吞吐（1,589 tps/chip）、功耗调优收益（约 6%）、Forge V2.0 各项加速比均来自论文作者自报配置；表 2 跨模型能力评测包含内部评测、第三方服务商与公开榜单混合口径，不同模型的 harness 与思考预算并不完全对齐，不应把跨厂商分数当成同口径排位。
- **报告第 7 节坦承的 7 项现存局限**：① 预训练在垂类领域仍有覆盖缺口；② 中训数据规模仍偏小且数据流水线分阶段评估不全；③ 编程能力相对闭源前沿旗舰仍有明显差距（例如表 2 中 SWE-Marathon v1.2 为 44.0，而闭源旗舰达 72.5–73.3）；④ 推理预算分配与 Agent 执行可靠性仍待加强（偶尔出现产出物与自述不一致）；⑤ 真实桌面端计算机操控（尤其 Windows）仍存在与人类争夺输入和窗口焦点、常规任务比人慢的实用瓶颈；⑥ 代码驱动 3D 与视频在生物真实感与复杂物理动力学上仍不成熟；⑦ **多教师冲突问题**：在 MOPD 合并阶段，不同领域教师存在行为冲突，最终合并模型并非在每个领域都追平单领域最强专家的分数与 token 效率。

> 🔑 **全文小结**：MiniMax-M4 的核心价值不只是一张 2.74T 参数的新模型卡，而是一份「在异构算力、HBM 容量、TDP 功耗墙和多集群边界同时收紧时，如何自顶向下重写整套模型与系统」的完整工程样本。MSA2 的 4 KiB 块对齐、MFlashKV 的加速器直驱 NVMe、AFD EP16 与能耗导向调优、模态分离 Expert-Choice、10 步 Muon、以及 MOPD 降动量与阶段式视野扩张，每一项都可拆解迁移到下一代长上下文与 Agent RL 系统之中。

## 修订记录

| 日期 | 版本 | 变更说明 |
|---|---|---|
| 2026-12-12 | v1.0 | 初版成稿：基于 arXiv:2612.11484 及 MiniMax-AI/MSA、MFlashKV 一手源码系统拆解 MiniMax-M4 架构、存储、功耗、训练与后训练体系，配 8 张架构与数据图。 |

## 参考文献

1. MiniMax Team. MiniMax-M4: Scaling Model Intelligence Under Compute Constraints. arXiv:2612.11484 (2026-12) [https://arxiv.org/abs/2612.11484](https://arxiv.org/abs/2612.11484)
2. MiniMax-AI. MSA: MiniMax Sparse Attention & MSA2 Kernels for NVIDIA SM100. GitHub (2026) [https://github.com/MiniMax-AI/MSA](https://github.com/MiniMax-AI/MSA)
3. MiniMax-AI. MFlashKV: Accelerator-Driven 4 KiB Block NVMe KV Cache Storage Engine. GitHub (2026) [https://github.com/MiniMax-AI/MFlashKV](https://github.com/MiniMax-AI/MFlashKV)
4. MiniMax-AI. MiniMax-M4 Official Repository & Technical Report. GitHub (2026) [https://github.com/MiniMax-AI/MiniMax-M4](https://github.com/MiniMax-AI/MiniMax-M4)
5. DeepSeek-AI. DeepSeek-V4 Technical Report. arXiv:2606.19348 (2026) [https://arxiv.org/abs/2606.19348](https://arxiv.org/abs/2606.19348)
6. Kang, Han, Stoica, Krishna, Mao et al. Evolving Infra: Agent-Adaptive LLM Serving at Scale. arXiv:2611.12304 (2026) [https://arxiv.org/abs/2611.12304](https://arxiv.org/abs/2611.12304)

---

上一篇：[LLM-71｜系统｜当 Agent 流量吃掉推理：PD 分离的三件套与 8 种方案的分野](./71-agent-pd-disagg.md) · [目录](./README.md)
