# llm-atlas

「LLM 系列」飞书长文的 Markdown 版。全系列 74 篇，分四层加一卷索引：地基 15（原理与数学）、系统 27（训练、推理与部署）、工程 22（Agent、RAG、评测、安全）、场景 8（具体业务实践），索引卷 2（论文清单、效率全景图）。

正文在 [`book/`](book/README.md)，从总览 LLM-00 读起：第二节是全部文档的清单，标题可直接点开；各篇末尾有上一篇、目录、下一篇的链接。近期新增七篇前沿工程长文：

- [LLM-76｜系统｜LLM 网关与推理控制面：多模型路由、Prompt 缓存亲和与配额限流](book/76-llm-gateway-control-plane.md)
- [LLM-77｜系统｜AI 编译器与算子生态：Triton、TileLang、CuTe DSL 与 FlashInfer 取舍](book/77-ai-compilers-kernels.md)
- [LLM-78｜地基｜预训练与中训语料数据工程：清洗、去重、配比与长上下文退火](book/78-pretrain-midtrain-data.md)
- [LLM-79｜工程｜Context Engineering：长运行 Agent 的上下文预算、压缩与持久状态机](book/79-context-engineering.md)
- [LLM-80｜系统｜深度学习框架内核：动态计算图、Stride 内存模型与原生后端桥接](book/80-dl-framework-internals.md)
- [LLM-81｜地基｜Scaling Laws 工程决策：从幂律、Critical Batch Size 到算力与推理联合最优](book/81-scaling-laws-engineering.md)
- [LLM-82｜地基｜多模态编码与统一生成：从对比对齐、动态分辨率到离散自回归](book/82-multimodal-encoding-unified-gen.md)

在线阅读：<https://zyaochen.github.io/llm-atlas/>，带侧边目录、全文搜索和公式渲染。它由 `mkdocs.yml` 从 `book/` 生成，推送到 main 后自动发布；本地预览：`pip install -r docs-site/requirements.txt && mkdocs serve`。

## 目录结构

| 路径 | 内容 |
|---|---|
| `book/README.md` | LLM-00 总览：系列地图、文档清单、进展 |
| `book/NN-slug.md` | 第 NN 篇正文，文件名里的编号与标题里的 `LLM-NN` 一致 |
| `book/assets/NN-slug/fig-KK.{jpg,svg}` | 第 NN 篇的配图，按正文出现顺序编号 |
| `mkdocs.yml`、`docs-site/` | 在线阅读版的配置、构建钩子和锁定的依赖 |

## 和飞书原文的差别

- **编号有空缺**：第 49、60–63、66、72、74 篇是内部或未公开条目，没有收录，编号保留不动，所以文件名不连续。
- **配图**：早期画板导出为 JPEG（裁掉白边，宽度不超过 1600 px），新篇直接输出矢量 SVG。图的替代文本取自画板标题。
- **附件没有收录**：LLM-04 原文附带的书籍 PDF 不在仓库里。LLM-04、LLM-09 是两本书的精读笔记，书的内容以原书为准。
- **公式**：行内公式写成 GitHub 的 `` $`...`$ ``，独立公式用 ```` ```math ```` 代码块，GitHub 和在线版都能渲染。
- **统计数字以原文为准**：总览里的篇数、字数、图数写于不同时间，个别地方前后不一（例如系列地图说 64 篇、配图标题说 58 篇），这里照原文保留，没有改。

## 在线版的构建期处理

源文件不改，只在构建时调整，代码在 `docs-site/hooks.py`，单测 `python3 -m unittest discover -s docs-site`。这份 hooks.py 和其他系列仓库共用：

- 把 GitHub 写法的行内公式转成 KaTeX，给紧跟段落的列表和表格补空行。
- 侧边栏按标题里的层级分组，组名和顺序写在 `mkdocs.yml` 的 `extra.nav_stages`（目前只有本仓库用）。
- Material 自带的 lunr 在给 TokenSet 状态生成键时，标签和子节点 id 之间没有分隔符，索引大了以后会合并两个不同的状态，三个字以上的中文查询会报错、搜不到结果。构建后给搜索 worker 补上分隔符；Material 升级后这段代码找不到时构建直接失败。

## 许可

[MIT](LICENSE)。正文里引用的论文、技术报告和书籍，版权归原作者。
