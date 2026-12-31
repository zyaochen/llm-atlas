# LLM-80｜系统｜深度学习框架内核：动态计算图、Stride 内存模型与原生后端桥接

> 🎯 **一句话结论**：调用高层框架训练百亿参数模型只需几十行脚本，但决定框架能否正确求导、吃满硬件带宽与避免显存失控的，全部藏在五层底座的设计取舍里。把自动微分收口到后序逆拓扑遍历与可微算子伴随对偶，把多维张量抽象为五元组零拷贝视图与 26 符号后端接口，再通过 `compact` 不变量隔离跨步视图与扁平原生内核，就能用极少的复杂度看透 PyTorch 与 Tinygrad 等生产系统的演进主线。

使用方式：算法与框架工程师先读第 1–2 章建立动态计算图、扇出梯度归约与数值梯度检验直觉；底层张量与系统开发者精读第 3–4 章，掌握 Stride 视图、4D 分块打包、CPU SIMD 与 CUDA 共享内存分块的真实坑点；全栈排查训练显存与吞吐异常时直接查第 5 章五层调用账本与第 6 章框架对比及缺陷核对清单。

## 导读：先给结论

- **五层解耦架构（第 1 章）**：深度学习框架从上到下分为模型与训练循环、动态计算图、可微算子、Stride 视图层和原生硬件后端；把前向计算压到数组层、把反向构造留在张量层，才能同时保住运行效率与高阶求导能力。
- **伴随对偶与数值稳定（第 2 章）**：一切线性形状变换的前反向满足严格的转置对偶（如广播与求和、拼接与拆分）；对数指数和必须先减去最大值防止 FP32 在 88.72 附近溢出，对数 Softmax 的反向须对梯度做行求和，并用中心差分数值梯度检验把关。
- **零拷贝视图与 26 符号后端接口（第 3 章）**：张量视图只维护形状、元素步长、偏移、设备句柄与一维缓冲五个字段；把跨步逻辑收敛进 `compact`、`ewise_setitem`、`scalar_setitem` 三个原语后，其余二十余个原生算子只需扫描一维连续内存，后端代码量直降八成。
- **原生 CPU 与 CUDA 内核瓶颈（第 4 章）**：CPU 靠 256 字节对齐与 `i-k-j` 循环序激活 8 路向量乘加；CUDA 共享内存矩阵乘必须把 `threadIdx.x` 映射到列实现合并访存、补齐非方阵越界零填充，并用 `[TILE][TILE+1]` 消除 32 路 Bank Conflict。
- **单步训练全栈账本（第 5 章）**：以典型四层残差网络为例，可训练参数 FP32 仅占 443.4 KB，但加上梯度、优化器一二阶矩、中间激活和临时连续副本后，单步峰值显存达到参数本身的 10 倍以上，反向计算量达到前向的 2 倍。
- **工业框架的三条路线（第 6 章）**：极简内核靠 `compact` 换清晰，PyTorch 2.x 靠 `TensorIterator`、流感知显存池与 TorchInductor 换通用高性能，Tinygrad 靠 `ShapeTracker` 与编译器原语降级换极简融合；三者在跨步处理、显存分配与融合策略上做出截然不同的工程权衡。

📎 与系列其他文档的分工：AI 编译器与 Triton、TileLang、CuTe DSL 算子生态见 [LLM-77｜系统｜AI 编译器与算子生态：Triton、TileLang、CuTe DSL 与 FlashInfer 取舍](./77-ai-compilers-kernels.md)；GPU 微架构与 CUDA 线程层级基础见 [LLM-16｜系统｜GPU 优化深入浅出：从一条 CUDA 指令到万卡集群](./16-gpu-optimization.md)；低精度训练数值稳定性见 [LLM-54｜系统｜低精度训练的数值稳定性：从 FlashAttention 一次舍入偏差说起](./54-low-precision-training.md)；从零训练小模型的算法实战见 [LLM-30｜地基｜动手实验：从零训练一个小模型](./30-train-small-model.md)。本篇聚焦深度学习框架本身的内核构造、内存模型与原生桥接机制。

## 第 1 章 五层内核栈与动态计算图引擎

在日常开发中，调用一次 `loss.backward()` 就像按下黑盒开关。把这颗黑盒拆开，任何现代深度学习框架都可以清晰划分为五层职责边界。

![五层框架栈把用户模型与硬件内核彻底解耦](assets/80-dl-framework-internals/fig-01.svg)

L5 面向建模人员，提供参数自动发现、权重初始化、优化器与数据批加载；L4 管理有向无环计算图（DAG）与自动微分调度；L3 定义每个数学算子与形状变换的前向求值及反向伴随规则；L2 屏蔽底层硬件差异，把多维张量映射为带步长（stride）与偏移（offset）的一维存储视图；L1 通过 CMake 与 `pybind11` 把 C++ 与 CUDA 原生内核暴露给 Python 解释器。

### 1.1 节点与算子的双面接口设计

构建动态计算图只需两组核心抽象：表示数据的节点类 `Value`（用户面扩展为 `Tensor` 与多输出 `TensorTuple`）和表示运算的抽象基类 `Op`（区分单输出 `TensorOp` 与多输出 `TensorTupleOp`）。

每个 `Value` 节点只保存四个关键字段：产生它的算子引用 `op`、上游输入节点列表 `inputs`、已经求值落盘的底层数组 `cached_data`，以及是否需要追踪梯度的布尔标记 `requires_grad`。叶子节点满足 `op is None` 且 `inputs` 为空；中间节点通过 `Tensor.__new__` 直接装配内部状态，绕开外部叶子构造里的数组拷贝路径，避免前向每步触发多余内存复制。

`Op` 类最核心的架构分离体现在两个方法的层级划分上：

- **`compute(*args)` 运行在计算图之下**：输入与输出全部是解包后的底层多维数组，不创建任何图节点，专注调用 L2 与 L1 完成数值计算。
- **`gradient(out_grad, node)` 运行在计算图之上**：输入上游传回的梯度张量 `out_grad` 与当前前向节点 `node`，返回的必须是高层 `Tensor` 运算结果。

正是这一条分离规则，决定了框架天然支持**高阶求导**（Double Backward）：由于反向传播构造出来的 `.grad` 本身也是挂载在计算图里的普通 `Tensor`（例如计算二阶海森向量积或梯度惩罚项时），对 `x.grad.sum()` 再次调用 `backward()` 即可直接沿着反向构建的新子图继续求二阶导数。

### 1.2 即时执行、延迟执行与防内存泄漏断图

动态图存在即时执行（Eager）与延迟执行（Lazy）两种求值模式：

- **Eager 模式**：每构造一个中间节点，立即调用 `realize_cached_data()` 算出真实数组，调试直观，报错栈直接落在对应的 Python 代码行上。
- **Lazy 模式**：构图阶段只往 DAG 里挂接节点，`cached_data` 保持为空，直到用户读取 `.numpy()`、触发同步点或执行 `backward()` 时，才按依赖递归求值并记忆化缓存结果。延迟模式为图级死代码消除、常量折叠与算子融合留出了编译窗口。

无论哪种模式，图节点缓存都有一个隐蔽陷阱：推理评估或优化器更新权重时，如果所有运算都保留对上游输入节点的引用，前向图会跨迭代步骤无限串联，最终把内存与显存全部吃光。生产级框架靠两条防线切断历史：

1. **推理期 `requires_grad` 传递与剥离**：新节点的梯度标记由上游决定，即 `any(x.requires_grad for x in inputs)`。在 Eager 模式下，一旦结果不需要梯度，求值后直接返回孤立节点（`op=None`、`inputs=[]`，仅共享 `cached_data`），立刻释放上游整条引用链；这等价于 PyTorch 里 `torch.no_grad()` 上下文的底层效果。
2. **原地更新 `.data` 断图**：读取 `t.data` 返回共享底层缓冲但不带图关系的只读视图；向 `p.data` 赋值时先核对数据类型一致，再直接替换 `p.cached_data`，让优化器单步更新权重与 BatchNorm 滑动均值方差统计彻底脱离计算图。工程中可维护一个全局实例计数器（初始化递增、析构递减），作为单元测试检测循环引用与图泄漏的探针。

### 1.3 后序逆拓扑排序与扇出梯度累积

多变量链式法则要求：只有当一个节点的**全部**下游消费者都算完偏导并传回梯度后，该节点才能汇总总梯度并继续向上游派发。在一般 DAG 中，只要某个变量被多个算子同时引用（例如残差连接 `y = f(x) + x` 或多项式 $`L = x \cdot w + x^2`$），就会形成扇出（Fan-out）汇聚。

![反向传播按后序逆拓扑累积扇出节点的全部梯度](assets/80-dl-framework-internals/fig-02.svg)

框架用后序深度优先搜索（DFS）一次解决依赖次序问题：从标量损失节点出发沿 `node.inputs` 递归回溯，当一个节点的所有前驱都访问完毕并入栈后，才把该节点自身追加进序列。这样得到的拓扑序保证所有输入严格位于输出之前；将其反转得到逆拓扑序，就保证了反向扫描时每个节点的所有下游消费者必然已经处理完成。

核心反向调度逻辑非常紧凑：

```python
def compute_gradient_of_variables(output_tensor, out_grad):
    node_to_grads = {output_tensor: [out_grad]}
    for node in reversed(find_topo_sort([output_tensor])):
        grad = sum_node_list(node_to_grads[node])
        node.grad = grad
        if node.op is None:
            continue
        in_grads = node.op.gradient_as_tuple(grad, node)
        for inp, g in zip(node.inputs, in_grads):
            node_to_grads.setdefault(inp, []).append(g)
```

实现里有两处极易踩坑的细节：第一，字典按键对象身份索引节点，不能按张量数值相等哈希；第二，`sum_node_list` 必须用 `functools.reduce(operator.add, grads)` 而不能调用 Python 内置 `sum(grads)`——因为内置 `sum` 默认从整型 0 开始累加，会给每个张量凭空多造一个 `AddScalar(0)` 图节点，遇到多输出 `TensorTuple` 甚至直接抛出类型异常。用 `reduce` 对单元素列表零拷贝直返，对 $`k`$ 路扇出恰好执行 $`k-1`$ 次张量加法。

以图 2 中的 $`L = x \cdot w + x^2`$（取值 $`x = 2, w = 3`$）手算验算：逆拓扑序列为 `[v5, v4, v3, v2, v1]`。播种 $`\bar v_5 = 1.0`$ 后，加法节点把 1.0 分发给 `v3` 和 `v4`；平方节点把 $`2x = 4.0`$ 推入 `v1` 梯度列表；乘法节点把 $`w = 3.0`$ 推入 `v1`、把 $`x = 2.0`$ 推入 `v2`；最终 `v1` 汇总 `[4.0, 3.0]` 得 7.0，与解析偏导 $`\partial L / \partial x = w + 2x = 7.0`$ 丝毫不差。

与工业级 PyTorch Autograd 相比，极简教学实现存在三点结构差异：一是每个中间节点都会保存 `.grad` 并覆盖写入，而 PyTorch 默认只在叶子参数上执行 `+=` 累加、非叶子节点反传完毕立即释放；二是 PyTorch 默认叶子 `requires_grad=False` 并提供精细的 saved-tensor 生命周期回收钩子，避免反向未结束前整张前向激活图长期常驻显存。

## 第 2 章 可微算子、伴随对偶与数值梯度检验

搭好计算图调度器后，框架的数学正确性完全落在 L3 每个算子的反向向量雅可比积（VJP）推导上。记上游传回的梯度为 $`g = \bar y = \partial L / \partial y`$。

### 2.1 逐元素、矩阵乘与线性形状变换的伴随对偶

常用算子的反向推导遵循统一的线性代数伴随原则。对于矩阵乘法 $`C = A B`$（其中 $`A \in \mathbb{R}^{m \times n}`$、$`B \in \mathbb{R}^{n \times p}`$），按分量展开即可直接读出两项矩阵乘梯度：

```math
\bar A = \bar C B^{\top}, \qquad \bar B = A^{\top} \bar C
```

前向一次 GEMM 必然伴随着反向两次等规模 GEMM，这也是深度神经网络训练阶段矩阵计算量近似等于前向 3 倍（前向 1 份加反向对输入与对权重各 1 份）的数学来源。面对批量广播矩阵乘（如 `(B, m, n) @ (n, p)`），反向求出带批量维的梯度后，必须沿多余前导轴求和归并，才能还原到原始权重形状；若遇到同秩 size-1 广播（如 `(1, m, n) @ (B, n, p)`），还需显式识别长度为 1 的扩张轴，否则形状对齐会直接失败。

所有纯形状变换（重塑、广播、转置、拼接、切分）本质上都是线性映射 $`y = M x`$，因此它们的反向算子严格等于对应的转置算子 $`\bar x = M^{\top} \bar y`$，成对构成完美的伴随对偶关系：

![形状变换与常用算子在前反向间构成精确的伴随对偶](assets/80-dl-framework-internals/fig-03.svg)

- **广播与求和互为伴随**：把标量复制扩张成长度为 $`n`$ 的向量，对应矩阵为全一列向量 $`\mathbf{1}_n`$，其转置 $`\mathbf{1}_n^{\top}`$ 正是沿该轴求和；反向地，求和算子的伴随是先在被消去轴补回尺寸 1，再沿该轴广播回原形状。
- **置换与逆置换互为伴随**：维度转置对应正交置换矩阵，前向按轴序重排，反向按逆置换还原，全程零数据拷贝。
- **卷积与转置卷积**：在 NHWC 布局下，把输入做零填充后通过 6D `as_strided` 构造 `(N, H_out, W_out, K, K, C_in)` 视图，整理连续即可退化为一次标准 2D 矩阵乘；输入梯度伴随则由步长插零膨胀（Dilate）、卷积核空间翻转加通道交换以及补边卷积三步组合而成，膨胀与去膨胀本身同样互为伴随。

### 2.2 数值稳定性：LogSumExp 溢出与 LogSoftmax 典型误区

交叉熵损失是训练期最容易触发 `NaN` 的位置。在 FP32 表示中，最大有限浮点数约为 $`3.40 \times 10^{38}`$，其自然对数仅约 88.72。一旦分类头输出 logits 达到 `[100, 101, 99]`，朴素计算 $`\ln \sum_j e^{z_j}`$ 立即上溢为 `inf`，反向传播随即算出 `inf / inf = NaN`。

标准解法是引入最大值平移（max-shift），令 $`m = \max_j z_j`$：

```math
\mathrm{LogSumExp}(z) = m + \ln \sum_{j} e^{z_j - m}
```

平移后每一项满足 $`z_j - m \le 0`$ 且至少有一项等于 0，因此每个指数项严格落在 $`(0, 1]`$ 区间内，指数和至少为 1，从根源上同时杜绝了指数上溢与对数取零两类异常。其反向梯度简洁直观，等于把上游标量梯度广播后逐元素乘以归一化 Softmax 概率分布。

另一个高频隐蔽错误发生在 `LogSoftmax` 的反向推导里。记 $`y_i = z_i - \ln \sum_k e^{z_k}`$、$`p_j = \mathrm{softmax}(z)_j`$，其雅可比矩阵元素为 $`\partial y_i / \partial z_j = \delta_{ij} - p_j`$。代入 VJP 定义展开可得：

```math
\bar z_j = \sum_{i} \bar y_i (\delta_{ij} - p_j) = \bar y_j - \left(\sum_{i} \bar y_i\right) p_j
```

不少初学者容易把括号里的行和 $`\sum_i \bar y_i`$ 误写成逐元素乘法 `out_grad * softmax(z)`。构造一个两元素反例即可当场证伪：取 $`z = [0, 0]`$（对应 $`p = [0.5, 0.5]`$）、上游梯度 $`\bar y = [1, 0]`$。因为 `LogSoftmax` 对输入整体加常数平移不变，正确梯度分量之和必须恒等于零，即 $`\bar z = [0.5, -0.5]`$；而错误的逐元素实现会算出 `[0.5, 0]`，在训练分类模型时静默破坏非目标类别的反向抑制信号。

### 2.3 中心差分数值梯度检验与步长权衡

单靠肉眼推导伴随公式很难防住索引、广播与行和疏漏，每个自定义可微算子都必须通过中心差分数值梯度检验（`gradient_check`）：

```math
\frac{\partial f}{\partial x_i} \approx \frac{f(x + \epsilon e_i) - f(x - \epsilon e_i)}{2\epsilon}
```

前向差分截断误差为 $`O(\epsilon)`$，中心差分将其压低到 $`O(\epsilon^2)`$，同时有限精度相减会引入 $`O(\epsilon_{\text{mach}} / \epsilon)`$ 的舍入相消误差。平衡两项误差可得理论最优步长 $`\epsilon^* \sim \epsilon_{\text{mach}}^{1/3}`$。在 FP32 下（机器精度 $`\epsilon_{\text{mach}} \approx 1.19 \times 10^{-7}`$），理论最优点约为 $`4.9 \times 10^{-3}`$，工程测试通常取 `1e-3` 到 `1e-4` 并设容差 `1e-3`；若盲目把步长设成 `1e-7`，分子有效位会被舍入噪声彻底吞没，反而误报正常算子。拿上述错误的 `LogSoftmax` 跑一遍 `gradient_check`，最大误差高达 0.5，第一时间即可抓出缺陷。

## 第 3 章 NDArray、零拷贝 Stride 视图与后端调度

L2 是整套框架的枢纽：向上承接所有数学算子的数组运算，向下把 NumPy 参考基线、原生 C++ CPU 与 CUDA GPU 统一收进同一套极简接口。

### 3.1 26 符号后端接口与零分支调度

借助 Python 的属性委托机制，设备代理类只需极短代码即可把方法调用直接转发给对应的原生动态库模块（`ndarray_backend_cpu.so` 或 `ndarray_backend_cuda.so`），让 `NDArray` 主体完全不写 `if device == "cuda"` 分支。

整套跨设备公共接口精炼到只有 **26 个可调用符号**（1 个一维内存容器 `Array` 加 25 个核心原语，CPU 后端额外暴露 1 个分块矩阵乘符号 `matmul_tiled`）。最核心的设计切分在于把这 26 个原语分成两阵营：

- **理解多维步长的 3+1 原语**：只有 `compact`、`ewise_setitem`、`scalar_setitem` 以及主机桥接 `to_numpy` 需要接收 `(shape, strides, offset)` 并遍历跨步内存。
- **假设一维紧凑的 20+ 原语**：所有逐元素加减乘除、标量运算、比较、激活、矩阵乘、尾维规约与填充初始化，一律假定输入张量在底层一维缓冲中严丝合缝连续排列。

![compact 不变量把二十余个跨步内核压缩到只剩三个](assets/80-dl-framework-internals/fig-04.svg)

这套 `compact` 不变量带来极高的工程杠杆：原生 C++ 与 CUDA 里十六个逐元素和标量内核全部退化为三行扁平循环，天然满足顺序预取与 GPU 合并访存，后端代码量削减约 80%。它的代价同样明确：每次对广播视图（例如 Linear 层的偏置项扩成 `(B, out_features)`）或转置矩阵执行运算前，都要先物化一份连续副本，把原本零开销的广播退化成了 $`O(B \cdot D)`$ 的显存分配与搬运。

### 3.2 零拷贝视图五元组与常见切片陷阱

每个 `NDArray` 实例只维护五个属性：逻辑形状 `_shape`、各维元素步长 `_strides`、起始元素偏移 `_offset`、设备对象 `_device` 与底层一维句柄 `_handle`。位置 $`(i_0, i_1, \dots, i_{d-1})`$ 对应的物理下标由线性公式给出：

```math
\text{index}(i_0, \dots, i_{d-1}) = \text{offset} + \sum_{k=0}^{d-1} i_k \cdot \text{stride}_k
```

基于这个五元组，维度置换（重排形状与步长）、零拷贝广播（把 size-1 轴的步长置为 0）、视图重塑（紧凑张量重算步长）和正步长切片都能在 $`O(1)`$ 时间内零拷贝完成。但视图层稍不留神就会埋下静默读错数据的重伤缺陷，工程实现必须逐条加断言严守：

1. **广播秩校验缺失**：如果底层广播要求输入与目标维度秩相等，对 1D 偏置 `(D,)` 直接广播到 `(B, D)` 而未先 `reshape((1, D))`，一旦 `B == D` 就会静默构造出形状二维、步长一维的损坏视图，直到后续整理内存时触发越界或段错误。
2. **负索引归一化遗漏**：处理切片 `a[-2:, :]` 时，起点必须写成 `start = shape[dim] + start`；若漏加原始负偏移，切片区间立即翻转崩溃。
3. **链式切片丢弃前序偏移**：对已有偏移的视图再次切片（如 `b = a[2:, :]; c = b[1:, :]`），新偏移必须在 `self._offset` 基础上累加，若硬编码从 0 起算，第二次切片会静默读回矩阵开头。
4. **规约负轴未归一化**：高层算子高频传入 `axis=-1`，若在把目标轴置换到末维前漏掉 `if axis < 0: axis += ndim`，生成的置换列表会多出一个维度直接报越界。

### 3.3 4D 分块打包与尾维规约技巧

为了让极简原生后端也能跑出接近硬件上限的吞吐，L2 视图层还承担了两项巧妙的数据布局预处理：

- **基于 `as_strided` 的 4D 块打包**：当矩阵尺寸 $`m, n, p`$ 都是 CPU 分块宽度 $`t = 8`$ 的整数倍时，不需要在 C++ 里写复杂的跨步索引，直接用视图把 $`(m, n)`$ 矩阵切成四维张量 $`(m/t, n/t, t, t)`$。以 $`16 \times 24`$ 连续矩阵为例，块坐标 $`(I, J, i, j)`$ 对应原坐标 $`(8I + i, 8J + j)`$，展开物理下标 $`(8I + i)\cdot 24 + (8J + j) = 192 I + 8 J + 24 i + j`$，步长元组正是 `(n * t, t, n, 1)`。随后调一次 `.compact()`，每个 $`8 \times 8`$ 子块（64 个 FP32 共 256 字节）在内存里严格连续排布，直接喂给 SIMD 分块内核，算完再用 `permute((0, 2, 1, 3)).compact().reshape((m, p))` 拼回二维。
- **尾维规约折叠**：C++ 与 CUDA 的 `reduce_sum`、`reduce_max` 无需支持任意维度轴号；视图层在规约前用 `permute` 把目标轴换到最后一维并整理连续，底层内核只需按 `reduce_size = view.shape[-1]` 连续扫过相邻元素即可，同时兼顾了代码极简与缓存行友好。

## 第 4 章 原生 CPU 与 CUDA 后端及关键内核审计

跨过 `pybind11` 桥接进入 L1 原生代码后，性能与正确性由缓存行对齐、向量化循环序、GPU 合并访存、共享内存 Bank Conflict 与并行规约五个硬件约束决定。

### 4.1 CPU 侧：256 字节对齐、跨步迭代与 SIMD 循环序

原生 CPU 后端用 `posix_memalign(&ptr, 256, size * 4)` 替代普通 `malloc`。256 字节对齐同时踩中三条硬件边界：AVX2 向量寄存器宽度（32 字节）、CPU 缓存行宽度（64 字节）以及一个 $`8 \times 8`$ FP32 分块的精确体积（$`64 \times 4 = 256`$ 字节），确保每个分块起点都不会跨缓存行撕裂。配合 C++ `__restrict__` 消除指针别名与 `__builtin_assume_aligned(ptr, 32)` 提示，编译器在 `-O2 -march=native` 下可直接生成对齐的 256 位向量指令，省去首尾标量剥离循环。

在分块矩阵乘的内核里，两行循环顺序就能造成 2 到 3 倍的性能鸿沟：

- **低效的 `i-j-k` 顺序**：内层沿 `k` 维遍历矩阵 `B` 时，每次访问 `b[k * 8 + j]` 都要跳过 8 个浮点数（32 字节），编译器只能退化为非连续加载加标量点积水平规约。
- **高效的 `i-k-j` 顺序**：把 `k` 提至中层、`j` 放到最内层后，`a[i * 8 + k]` 只需一次标量广播，随即对连续排布的 `b[k * 8 + 0..7]` 与 `out[i * 8 + 0..7]` 发射一条纯连续 8 路向量融合乘加指令（`vfmadd231ps`），彻底吃满向量流水线。

跨步迭代方面，CPU 端通常维护一个里程表式坐标数组，从末维逢 `shape[i]` 进位实现通用遍历；若在每一步都重新对坐标与步长求内积，开销为 $`O(d)`$，改为进位时增量加 `strides[i]`、归零时减去 `(shape[i] - 1) * strides[i]`，即可降为均摊 $`O(1)`$。

### 4.2 CUDA 侧：显存生命周期与无状态跨步反算

GPU 端内存句柄用 RAII 封装 `cudaMalloc` 与 `cudaFree`，并通过 `py::return_value_policy::take_ownership` 把对象所有权交给 Python 垃圾回收；数据回传主机时先 `cudaMemcpy` 到主机缓冲，再用 `py::capsule` 附带自定义释放器移交 NumPy，避免多余的主机到主机拷贝。

传递多维形状与步长时，GPU 内核无法直接解引用主机侧 `std::vector`，需把上限 8 维的整型数组封装为定长 POD 结构体按值传入内核参数缓冲（走常量内存广播），免去为元信息额外申请显存。因为 GPU 成千上万个线程独立并发、无法共享有状态迭代器，跨步 `CompactKernel` 采用无状态取模反算：

```cpp
size_t idx = gid, offset = 0;
for (int i = shape.size - 1; i >= 0; --i) {
    offset += (idx % shape.data[i]) * strides.data[i];
    idx /= shape.data[i];
}
if (gid < size) out[gid] = a[offset];
```

### 4.3 共享内存 GEMM 三大缺陷、Bank Conflict 与并行树归约

在共享内存分块矩阵乘中，每个线程块协作把 $`\text{TILE} \times \text{TILE}`$ 的子块从 HBM 搬入 `__shared__`，随后在片上反复读取 TILE 次累加到寄存器，把全局显存流量压缩 TILE 倍；主循环每一步必须放置两次 `__syncthreads()`，第一次保证本轮加载全部落位再开始计算，第二次保证本轮乘加全部读完再允许下一轮覆写。

![朴素分块、修复合并访存与寄存器分块决定 CUDA GEMM 吞吐](assets/80-dl-framework-internals/fig-05.svg)

对照图 5，手工编写共享内存 GEMM 最容易同时踩中三大缺陷：

1. **行列越界保护不全**：加载 `A` 子块时只判断列界而漏掉 `row < M`，或加载 `B` 子块时漏掉 `col < P`；一旦矩阵维度无法整除 `TILE`，边界块就会越界读取触发 `cudaErrorIllegalAddress`。正确写法必须对行列双向校验，越界位置统一填 `0.0f`。
2. **分块过小导致半 Warp 空转**：若把 `TILE` 设为 4，每个线程块仅有 16 个线程，不足 NVIDIA GPU 最小 32 线程 Warp 调度粒度，一半硬件通道永久空置，且算术强度低至约 1 FLOP/Byte。生产基线至少应从 `TILE = 16`（256 线程即 8 个 Warp）或 32 起步。
3. **`threadIdx.x` 映射行号撕裂合并访存**：Warp 内相邻线程按 `threadIdx.x` 递增；若用 `threadIdx.x` 做行号，相邻线程访问 `out[row * P + col]` 间隔 `P` 个浮点数，把单次 128 字节合并事务撕裂成多达 32 次分散请求。必须把 `threadIdx.x` 映射列、`threadIdx.y` 映射行，并且**同步对调主机启动时的 `grid_x` 与 `grid_y`**，防止非方阵矩阵出现列截断。

共享内存由 32 个 4 字节 Bank 交错构成。当线程按列读取 `tile[0..31][tx]` 且步长为 32 时，32 个线程全部撞向同一个 Bank，产生 32 路 Bank Conflict、片上延迟放大 32 倍。只需在声明时加一列填充 `__shared__ float tile[TILE][TILE + 1]`，花费约 3% 共享内存空间即可把同列相邻行错开一个 Bank，零算力开销消除冲突。同时需权衡寄存器微块大小与 SM 占用率（Occupancy）：微块过大耗尽寄存器文件会压低活跃 Warp 数量，反而不利于隐藏 HBM 延迟。

另一处高频性能短板在规约内核：若简单采用「1 个输出元素配 1 个线程」做串行循环，面对全局求和（输出长度 1、输入千万元素）时整张 GPU 只有一个线程在干活，算力闲置超过 99.99%。生产实现必须升级为两级并行规约：块内先用共享内存做 $`O(\log_2 B)`$ 树形折叠，最后 32 个线程用无同步的 Warp Shuffle 指令（`__shfl_down_sync`）经 5 步完成最终收口，把延迟复杂度从 $`O(N)`$ 压降到 $`O(N / P + \log P)`$。

## 第 5 章 单步训练五层调用链与显存、算力账本

把前四章串起来，追踪一次完整的残差网络单步训练（以 4 层 MLP 残差结构为例：输入维度 784、隐层维度 100、3 个隐层宽度 50 的残差块、10 分类输出、批大小 `B = 100`、FP32 精度、Adam 优化器），就能看清每一字节显存和每一次浮点运算的真实去向。

### 5.1 五层调用穿透路径

1. **数据采样**：DataLoader 产出形状 `(100, 784)` 的特征批次与 `(100,)` 标签，通过 `from_numpy` 拷入设备一维数组。
2. **前向传播**：Stem 线性层调用矩阵乘（因 100 无法整除分块宽度 8，自动退回普通实现；改为 128 才触发 `as_strided` 4D 分块打包），偏置经广播加 `compact` 累加；BatchNorm 先将特征轴置换到末维并整理连续后求均值方差，再通过 `.data` 断图更新滑动统计量；残差连接 `fn(x) + x` 在计算图中造出扇出节点；最后 `SoftmaxLoss` 走 max-shift 的 `LogSumExp` 算出标量交叉熵。
3. **反向传播**：`loss.backward()` 沿逆拓扑顺序依次触发每个矩阵乘的两组「转置加连续整理加矩阵乘」、广播对应的求与归约，以及残差扇出处的梯度累加。
4. **参数更新与释放**：Adam 读取 `p.grad.data` 计算一阶矩 $`m_t`$ 与二阶矩 $`v_t`$，把更新后的张量赋给 `p.data` 切断跨步计算图，随后执行 `reset_grad()` 解除图引用，等待垃圾回收释放本步中间激活。

### 5.2 单步显存与 FLOPs 精算账本

按上述网络结构逐层核算 FP32 下的静态与动态账本：

| 账本科目 | 计算展开 | 规模与占比 | 工程含义 |
|---|---|---|---|
| 可训练参数 | Stem 78,500 + 3 残差块 31,350 + Head 1,010 | 110,860 参数，FP32 占 **443.4 KB** | Stem 首层占参数总量 **70.8%** |
| 梯度与优化器状态 | 梯度 `g` + Adam 一阶矩 `m` + 二阶矩 `v`（3× 参数） | **1.33 MB**（含参数静态常驻 **1.77 MB**） | 静态常驻已经是裸权重的 4 倍 |
| 峰值动态激活与图缓存 | 输入 314 KB + Stem 80 KB + 残差块激活 1.4 MB + 中间梯度与 `compact` 临时副本 | **4–6 MB**（随批大小线性增长） | 单步总峰值达到裸权重的 **10 倍以上** |
| 单步矩阵乘 FLOPs | 前向 Stem 15.68M + 残差块 6.00M + Head 0.20M = 21.88M；反向 ≈ 2× | **65.6 MFLOPs**（前向 21.88M + 反向 43.76M） | 反向计算占 2/3，Stem 占总算力 **71.7%** |

这份微型账本直接揭示了大模型训练优化的底层规律：批大小一放大，中间激活与非连续副本迅速超过参数与优化器成为显存主角，这正是激活检查点（Activation Checkpointing）、算子融合消除临时缓冲以及混合精度训练诞生的直接动因。

## 第 6 章 生产框架对比、架构权衡与缺陷核对清单

把极简教学内核放进真实工业坐标系中，与 PyTorch 2.x 及编译器优先框架 Tinygrad 对照，能看清每项设计背后的真实代价。

![极简框架、PyTorch 与 Tinygrad 选了三条不同的复杂度换性能路线](assets/80-dl-framework-internals/fig-06.svg)

### 6.1 三条技术路线的实质分水岭

- **跨步处理**：极简内核靠 `compact` 把非连续视图统统变成物理拷贝，换取 26 符号极简后端；PyTorch 投入数万行模板打造 `TensorIterator`，在运行时合并相邻连续轴、直接识别零步长广播并做向量化特化，做到零拷贝高吞吐；Tinygrad 则把层叠的 `reshape`、`permute`、`pad` 与 `slice` 全部交给 `ShapeTracker` 折叠成纯索引数学表达式，编译期直接融进生成的 GPU 内核。
- **显存分配**：每次张量构造直接调 `cudaMalloc` 与 `cudaFree` 会隐式触发全设备流同步，把 GPU 流水线彻底打断；PyTorch 的 `CUDACachingAllocator` 维护按流隔离的显存块池，Tinygrad 则在延迟图上做静态生命周期分析与缓冲复用，两者的核心目的都是把昂贵的系统分配移出训练热循环。
- **算子融合与编译**：逐算子 Eager 发射让每个中间结果都往返一次 HBM；PyTorch 2.x 通过 TorchDynamo 捕获 FX 图、AOTAutograd 联合编译前反向、TorchInductor 生成融合 Triton 与 C++ 内核；Tinygrad 走得更彻底，把全部计算规约到约 25 个最小原语，由编译器统一规划融合内核。

### 6.2 自研与审计框架内核的八项核对清单

1. **构建产物隔离**：确认版本库已忽略原生编译 `.so` 动态库，防止跨平台二进制提前抢占导入路径。
2. **默认设备一致性**：校验无参构造张量时默认设备与当前激活后端严格一致，避免混用参考基线与原生设备。
3. **视图与切片边界单测**：针对负起始索引（如 `a[-2:]`）、链式二级切片（`a[1:][1:]`）、负轴规约（`axis=-1`）与异秩广播编写强制回归用例。
4. **数值梯度全覆盖**：所有新算子（尤其含对数、指数、归约与激活函数的算子）必须以 FP32 步长 `1e-4` 通过中心差分 `gradient_check`（误差低于 `1e-3`）。
5. **归一化层广播与断图核查**：确认 BatchNorm 与 LayerNorm 的一维仿射参数广播前显式对齐秩，且滑动均值方差通过 `.data` 断图不挂入计算图。
6. **CUDA 非方阵与越界审计**：使用 `compute-sanitizer` 跑非 2 的幂、非方阵尺寸（如 `(13, 17) @ (17, 19)`）验证共享内存加载零越界与 `grid_x` 与 `grid_y` 映射正确。
7. **数据洗牌与通道布局校验**：确认 DataLoader 在每次 `__iter__` 而非仅在 `__init__` 重排随机索引，图像增强与 NCHW/NHWC 布局转换顺序严密对应。
8. **图泄漏探针检查**：连续执行 10 步训练与 10 步评估推理后，检查存活节点计数保持平稳，确认 `eval()` 路径与优化器步进均无跨步图累积。

> 🔑 **全文小结**：深度学习框架看似庞杂，本质上由五道紧咬的工程齿轮组成——逆拓扑自动微分保证梯度无遗漏，伴随对偶与数值检验守住数学正确性，Stride 视图与 `compact` 不变量划分抽象边界，对齐向量化与无冲突分块决定硬件上限，缓存池与算子融合收口生产性能。看穿这五层齿轮的耦合与取舍，再去读 PyTorch、Triton 或编译器源码，每一行代码背后的动机都会变得清清楚楚。

## 参考文献

1. Paszke, A. et al. PyTorch: An Imperative Style, High-Performance Deep Learning Library. NeurIPS (2019). [https://arxiv.org/abs/1912.01703](https://arxiv.org/abs/1912.01703)
2. Ansel, J. et al. PyTorch 2: Faster Machine Learning Through Dynamic Python Bytecode Transformation and Graph Compilation. ASPLOS (2024). [https://pytorch.org/assets/pytorch2-2.pdf](https://pytorch.org/assets/pytorch2-2.pdf)
3. Baydin, A. G. et al. Automatic Differentiation in Machine Learning: a Survey. JMLR (2018). [https://arxiv.org/abs/1502.05767](https://arxiv.org/abs/1502.05767)
4. Chen, T. & Kolter, Z. Deep Learning Systems: Algorithms and Implementation (CMU 10-414/714). [https://dlsyscourse.org/](https://dlsyscourse.org/)
5. NVIDIA Corporation. CUDA C++ Programming Guide & Best Practices Guide. [https://docs.nvidia.com/cuda/cuda-c-programming-guide/](https://docs.nvidia.com/cuda/cuda-c-programming-guide/)
6. tinygrad Project. ShapeTracker and UOp Compiler Architecture. [https://github.com/tinygrad/tinygrad](https://github.com/tinygrad/tinygrad)

---

上一篇：[LLM-79｜工程｜Context Engineering：长运行 Agent 的上下文预算、压缩与持久状态机](./79-context-engineering.md) · [目录](./README.md) · 下一篇：[LLM-81｜地基｜Scaling Laws 工程决策：从幂律、Critical Batch Size 到算力与推理联合最优](./81-scaling-laws-engineering.md)
