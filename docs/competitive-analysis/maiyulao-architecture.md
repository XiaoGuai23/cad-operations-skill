# Maiyulao CAD 架构审查

**优先借鉴三项设计。** 查询结果能追溯到图元和文件快照，工程量给出可信程度与缺失原因，文件写回先暂存、回读、核对再发布。尺寸异常和配准结果可供审图人员定位问题，自动验收仍需对照独立的几何与标注真值。

## 版本与证据

主要依据为 [v11.3.1 源码](https://github.com/daugf2527/maiyulao-cad/tree/0c55ded89f69f20978193671eb2115bf30c89e97)，对应提交 `0c55ded8`。[Cargo.lock](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/Cargo.lock#L5-L8) 锁定 acadrust 0.6.9 的 `26fd980a`，本次也审查了该依赖的解码分支。**版本号不足以复现**。同样标为 11.3.1 的 [main 快照](https://github.com/daugf2527/maiyulao-cad/blob/fc87f720aae3eaeac2642d1aadd377cc69169f0a/rust/cadpeek_rs/Cargo.toml#L23-L28) 已将 [DWG 读取预估系数](https://github.com/daugf2527/maiyulao-cad/blob/fc87f720aae3eaeac2642d1aadd377cc69169f0a/rust/cadpeek_rs/src/memory_budget.rs#L287-L296) 从 40 改至 12，[编辑响应](https://github.com/daugf2527/maiyulao-cad/blob/fc87f720aae3eaeac2642d1aadd377cc69169f0a/rust/cadpeek_rs/src/drawing/transaction.rs#L148-L156) 也改为按批次报告关联更新。下文按发布版记录。

- **本次实查**包括读取样本文件头、比对两个源码快照、核对 Windows 发布程序的 MCP 列表响应。绘图样本实测及失败记录见[统一基准](benchmark-plan.md)。
- **上游测试**均指仓库中的输入与断言。本章未编译或重跑上游测试集。阈值、用例断言与单次耗时都不能直接证明生产图的精度或 Rust 相对 Python 的提速。

## 1. Rust CAD Core 与模块分工

[Rust 工作区](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/Cargo.toml#L1-L76) 把文件编解码交给锁定的 acadrust，`cad-kernel` 提供变换、块展开、曲线和单位，`cad-plugin-api` 定义命令与扩展契约，`cad-enablers`、`cad-standards`、`cad-sidecar` 分担对象解释、标准检查和可选外部能力。主库通过 [一次性注册](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/lib.rs#L49-L83) 接入天正对象、标题栏、钢筋私用字符等专业规则。

| CadDocument 的处理路径 | 使用场景 | 保留的关键语义 |
|---|---|---|
| [文档直接遍历](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/inspect_engine.rs#L181-L217) | inspect、尺寸提取 | 布局、文字样式、块定义和标注定义点 |
| [NormalizedScene](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/scene_ir.rs#L2216-L2260) | query、measure、audit 的空间部分 | 世界坐标、实例路径、裁剪、遮挡、索引和缺失原因 |
| [RichSceneIR](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/rich_ir/mod.rs#L680-L719) | 栅格、矢量、瓦片输出 | 样式、绘制顺序、视口、文字与图像 |
| [两份文档分别提取特征](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/topology.rs#L2669-L2716) | diff | 原生实体类型、块内容、图层、文字、几何与句柄 |

**选择 Rust 的工程依据**可以从交付形态推断。同一内核能编译成原生程序和 Python 扩展，常驻进程可共享只读文档与索引，几何和批处理能用 Rayon 并发。代价包括原生构建矩阵、锁定 Git 依赖、几何库兼容补丁及多套场景语义的一致性测试。Cargo 默认功能是 Python，含 [PyO3 abi3](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/Cargo.toml#L84-L108) 和 [释放 GIL 的调用](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/pyo3_bindings.rs#L21-L44)。[Windows 发布任务](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/.github/workflows/release.yml#L81-L94) 关闭默认功能并单独启用 CLI。独立读图可脱离 Python 和桌面 CAD，外部插件属于可选路径。

## 2. DWG Parser 与版本边界

[入口](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/doc_loader.rs#L385-L449) 按扩展名进入 `DwgReader::from_file_with_options`，启用容错、设置默认 512 MiB 解压预算，调用 `read_with_stats`。[最多 256 KiB 的头部探测](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/doc_loader.rs#L100-L114) 辅助记录版本与天正标记。解码器另读 6 字节签名并选择格式分支。

| 文件头 | 锁定依赖中的实际处理 | 15 张公开样图中各版本数量（按左列顺序） |
|---|---|---|
| AC1006、AC1009 | [旧格式分支](https://github.com/hakanaktt/acadrust/blob/26fd980ae07da51ed6032bfbb777b04b4358e8e7/src/io/dwg/dwg_reader.rs#L1347-L1394) 读全文件并进入 R12 解码。AC1006 按 AC1009 表达 | 0、0 |
| AC1012、AC1014、AC1015 | [线性段定位表](https://github.com/hakanaktt/acadrust/blob/26fd980ae07da51ed6032bfbb777b04b4358e8e7/src/io/dwg/dwg_reader.rs#L2089-L2103) | 0、1、1 |
| AC1018、AC1024、AC1027、AC1032 | [版本映射](https://github.com/hakanaktt/acadrust/blob/26fd980ae07da51ed6032bfbb777b04b4358e8e7/src/io/dwg/dwg_version.rs#L158-L173) 为 AC18 或 AC24，文件头共用 [AC18 页表和段表](https://github.com/hakanaktt/acadrust/blob/26fd980ae07da51ed6032bfbb777b04b4358e8e7/src/io/dwg/dwg_reader.rs#L2339-L2388) | 1、3、1、3 |
| AC1021 | 单独解码 [AC21 元数据、页表和段表](https://github.com/hakanaktt/acadrust/blob/26fd980ae07da51ed6032bfbb777b04b4358e8e7/src/io/dwg/dwg_reader.rs#L2622-L2736) | 5 |

产品[提示的支持范围](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/error_classify.rs#L17-L23) 为 AC1009 至 AC1032，上表为离散版本。底库还接受[若干 AD 前缀](https://github.com/hakanaktt/acadrust/blob/26fd980ae07da51ed6032bfbb777b04b4358e8e7/src/io/dwg/dwg_version.rs#L158-L173)，但产品头部探测只记录 AC10 前缀。AC1006 有[依赖层读取测试](https://github.com/hakanaktt/acadrust/blob/26fd980ae07da51ed6032bfbb777b04b4358e8e7/tests/dwg_ac1006_read.rs#L73-L89)，产品级读写兼容待验证。计数时对 [public_dwgs 目录](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/tests/test_public_15_dwg_gate.py#L49-L84) 中的文件逐个读取前六字节，排除目录外单独的合成 DWG。此计数只说明样本覆盖范围。

自 R13 起依次读取类、[头变量](https://github.com/hakanaktt/acadrust/blob/26fd980ae07da51ed6032bfbb777b04b4358e8e7/src/io/dwg/dwg_reader.rs#L1511-L1577)、[句柄映射和对象段](https://github.com/hakanaktt/acadrust/blob/26fd980ae07da51ed6032bfbb777b04b4358e8e7/src/io/dwg/dwg_reader.rs#L1653-L1772)，再还原实体与所属对象。发生跳过记录或恢复错误时，[RecoverOutcome](https://github.com/hakanaktt/acadrust/blob/26fd980ae07da51ed6032bfbb777b04b4358e8e7/src/io/recover.rs#L19-L43) 先判有无可用数据，有则保守修复，缺失则拒绝。上层仍记录跳过、恢复、未知实体、无效坐标等 [ProbeInfo](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/doc_loader.rs#L540-L566)。应分别统计文件打开率、对象保留率和可用工程量比例。

## 3. DXF Parser 与实体保留

[文本预检](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/doc_loader.rs#L276-L383) 逐组码检查文件大小、线型元素、OLE 和关联对象计数，并标记 GEODATA。二进制签名在 512 MiB 文件大小检查之前返回，不能把这项限制套用到全部 DXF。两路随后都经过工作集预算和[容错读取](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/doc_loader.rs#L450-L484)。

底库按[哨兵字符串](https://github.com/hakanaktt/acadrust/blob/26fd980ae07da51ed6032bfbb777b04b4358e8e7/src/io/dxf/reader.rs#L97-L145) 选文本或二进制读取器，按 [HEADER、TABLES、BLOCKS、ENTITIES、OBJECTS 等段](https://github.com/hakanaktt/acadrust/blob/26fd980ae07da51ed6032bfbb777b04b4358e8e7/src/io/dxf/reader.rs#L309-L368) 分派。实体按组码 0 的类型分别解析 [LINE、SPLINE、DIMENSION、INSERT 等](https://github.com/hakanaktt/acadrust/blob/26fd980ae07da51ed6032bfbb777b04b4358e8e7/src/io/dxf/reader/section_reader.rs#L4109-L4239)。[未知实体](https://github.com/hakanaktt/acadrust/blob/26fd980ae07da51ed6032bfbb777b04b4358e8e7/src/io/dxf/reader/section_reader.rs#L11981-L12036) 可保留公共属性和原始组码。这类记录的可见性、可量测性和回写保真度仍须分别核验。

### DWG 与 DXF 的大文件处理

| 环节 | 发布版默认行为 | 对评测的影响 |
|---|---|---|
| 读取 | [预留估算](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/memory_budget.rs#L281-L300) 约为文件大小乘 40（DWG）或 16（DXF）再加 16 MiB。[默认工作集预算](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/memory_budget.rs#L203-L236) 2048 MiB，压力下尝试淘汰空闲缓存后重试 | 估算值有别于峰值内存。按默认公式推算，51 MiB 的 DWG 在解码前就需预留 2056 MiB，超过默认预算。Linux 还受可用内存和地址空间影响 |
| 复用 | [文档](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/doc_loader.rs#L574-L596) 192 MiB、[场景](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/scene_ir.rs#L44-L48) 128 MiB，两级 LRU [各最多 8 项](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/cache_version.rs#L45-L101)。[场景键](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/scene_ir.rs#L2743-L2814) 含路径、布局、旋转和外参策略，复用时检查依赖 | 区分新进程首读、同进程复查、源文件及外参变化。Windows 的 [FileVersion](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/cache_version.rs#L30-L36) 检查仍需[流式计算全文件摘要](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/cache_version.rs#L104-L142) |
| 目录批处理 | [目录索引](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/batch_frames.rs#L3070-L3176) 用 1 至 4 个工作线程分窗口处理，单个文件达到 10 MiB 后通过进程内互斥锁串行处理大文件。结果逐行写入检索文件 | 这是文件间分批调度。单图主入口仍构建完整文档，未调用底库另有的 [mmap](https://github.com/hakanaktt/acadrust/blob/26fd980ae07da51ed6032bfbb777b04b4358e8e7/src/io/dwg/dwg_reader.rs#L907-L941) 或 [分片读取入口](https://github.com/hakanaktt/acadrust/blob/26fd980ae07da51ed6032bfbb777b04b4358e8e7/src/io/dwg/dwg_reader.rs#L1218-L1264) |

## 4. Geometry Engine 与块展开

**复杂曲线。** [含凸度的多段线](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/crates/cad-kernel/src/curves.rs#L1116-L1176) 先按弧段处理。[圆与椭圆](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/scene_ir.rs#L920-L946) 保留投影参数、离散点和度量，完整椭圆用两轴向量行列式绝对值乘 π 算面积。[弧长](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/scene_ir/arc_metric.rs#L42-L88) 对圆用半径乘转角绝对值，椭圆用分段高斯积分。这样非均匀缩放后的圆仍可按椭圆计量。

[SPLINE](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/crates/cad-kernel/src/curves.rs#L614-L650) 有控制点时读取节点向量和权重，只有拟合点时按边界条件拟合。周期曲线有专门处理。代码保留参数区间，便于追溯采样段。[次数上限 16，点数预算 131072](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/crates/cad-kernel/src/curves.rs#L34-L37)，[异常节点或非正权重](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/crates/cad-kernel/src/curves.rs#L744-L767) 会返回原因。[场景转换](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/scene_ir.rs#L3554-L3619) 可改走 XY 投影、记录度量退化或略过失败段。曲线离散化、求交、闭环修补的精度需分别验证。

**嵌套图块。** 从块名解析定义，沿父级变换组合[基点、法向、缩放、旋转和阵列偏移](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/crates/cad-kernel/src/transform.rs#L140-L205)，块内 0 层按父层继承。每个阵列单元通过[句柄和行列号](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/crates/cad-kernel/src/expander.rs#L256-L303) 区分。同一块定义多次放置时，只凭叶图元句柄会合并不同实例。

- [祖先栈](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/crates/cad-kernel/src/expander.rs#L107-L138) 检查循环与深度，最多展开 64 层。MINSERT 的行、列[各限 200](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/crates/cad-kernel/src/expander.rs#L21-L24)，[场景](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/scene_ir.rs#L4787-L4836) 记录截断、循环和外参缺失。单图预计展开超过[默认 200 万项](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/doc_loader.rs#L116-L126)时拒绝读取。
- 外部参照另设[默认深度 4](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/fidelity_ext.rs#L61-L67)，查找路径默认[限宿主目录及其子目录](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/fidelity_ext.rs#L206-L227)。跨目录测试须保留相同的授权范围与引用树。

## 5. Renderer 与字体处理

[栅格入口](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/render.rs#L3216-L3308) 准备布局及用户坐标系（UCS）方向，确定视窗，按每像素 12 字节估算画布内存，执行范围和亚像素剔除，再由 tiny-skia 绘制。图层、CTB 打印样式、裁剪、填充和文字进入图形场景。[矢量 PDF](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/pdf_export.rs#L19-L42) 通过 krilla 输出，[SVG](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/svg_labels.rs#L507-L542) 共用图形场景构建器。[瓦片](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/tiles.rs#L2734-L2838) 用 R 树筛选任务并行输出，单批最多 4096 张。遇天正对象、未知实体、不支持的底图或无法读取的 CTB 时，需检查 `fallback_reason`、`degraded_reasons` 和实际图面。代理对象可能仅显示[替代图形](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/rich_ir/normalize.rs#L3795-L3874)。

[三维导出](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/bin/cadpeek_rs.rs#L3937-L3956) 可将已有几何转换为 GLB。该[独立输出路径](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/rich_ir/explode_bridge.rs#L891-L936) 统计顶点与三角形，缺少可导出对象时报错，直接写目标文件。后文所述的 CAD 文档暂存回读流程仅适用于对应写入接口。

### 中文、SHX 和大字体

| 检查层 | 实现与边界 |
|---|---|
| 字节到文字 | [DXF 头](https://github.com/hakanaktt/acadrust/blob/26fd980ae07da51ed6032bfbb777b04b4358e8e7/src/io/dxf/reader/section_reader.rs#L1741-L1783) 从 AC1021 起采用 UTF-8，旧版读取代码页。[文档解码环境](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/decode_ctx.rs#L126-L160) 仅在匹配 CJK 代码页、解码无错且得到相应字符时尝试修复特定乱码，并处理 [MIF、Unicode 和百分号转义](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/decode_ctx.rs#L537-L575) |
| 字体文件 | [inspect](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/inspect_engine.rs#L2509-L2539) 检查文字样式中的主字体和大字体，收集 `missing_shx_fonts`。解码可使用[图纸目录附近的 SHX](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/shx_font.rs#L1227-L1281)，渲染可另指定字体目录，测试需记录两侧的实际字体来源 |
| 绘制字形 | [BigFont](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/shx_font.rs#L239-L288) 尝试多种编码映射。[栅格绘制](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/render.rs#L2270-L2334) 优先尝试 SHX 笔画，再走常规字体。[字体候选](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/render.rs#L482-L557) 包括显式路径、环境、系统 CJK 字体及拉丁字体。嵌入 CJK 子集是可选构建功能 |

**验收建议。** [缺字扫描](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/render.rs#L83-L118) 按选中字体查字形编号，实际绘制还可能走 SHX。应分别校验原文、解码文本、缺字体清单和局部渲染图。即使每个字符都能显示，代码页误判仍可能产生错误文字。

## 6. Inspect 如何提取图纸结构

[布局选择](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/geometry_core.rs#L453-L615) 优先依据 `$TILEMODE` 及活动图纸空间，空布局有回退。[计量与尺寸审查](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/geometry_core.rs#L617-L659) 在自动模式下优先选择有可见实体的 Model。跨命令复核时固定布局与旋转选项，记录最终布局及选择原因。

`inspect` 同时保留[原始文字线索和去重拼接结果](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/inspect_engine.rs#L1716-L1752)，提取[行、标题栏、表格和设计说明](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/inspect_engine.rs#L2032-L2085)，汇总[无效坐标、代理、三维实体、字体和块的异常](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/inspect_engine.rs#L2585-L2641)。[三维实体占比过高](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/inspect_engine.rs#L2425-L2435)或[未能提取 OLE、天正及代理对象等情况](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/inspect_engine.rs#L2485-L2506)会触发 `needs_oda_fallback` 提示。该标记提示需要外部复核，不能证明已完成外部转换。

标题栏提取结果适合作为样图特征候选。还需用多张独立样图验证字段稳定性，才能据此归纳项目规范。

[CLI 摘要](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/bin/cadpeek_rs.rs#L288-L307) 的 `max_texts` 默认 80，`--full` 仍需单独请求 `--include-entities` 才含实体行。[可选响应预算](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/inspect_engine.rs#L2962-L3002) 以每个 token 约 4 字节估算，逐步裁剪并提供取回提示。中文响应的实际 token 数须另测。

## 7. Query 如何定位实体

[构建场景时批量建立](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/scene_ir.rs#L5776-L5818) 实体包围盒、块实例和文字点三类空间索引，采用 [rstar 的 R 树](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/scene_ir.rs#L33-L34)。[单布局实体查询](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/scene_ir.rs#L6432-L6525) 对有窗口的请求先取包围盒相交候选，再按遮挡、图层、类型、块路径、文本或正则筛选。无窗口时遍历全部实体。包围盒相交只说明可能命中，例如查询圆心附近一个小框，圆周可以完全在框外。

[分页](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/scene_ir.rs#L6527-L6584) 以锚点、句柄、实例路径和子编号等稳定排序。当请求只覆盖靠前的少量结果时，先筛出所需序列，再局部排序。仍需统计总命中数，`limit` 无法消除首读、建索引和候选遍历成本。跨页应校验 `snapshot_version`，沿 `next_offset` 取回剩余记录，并区分分页截断和块展开截断。

[按来源查询](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/scene_ir/source.rs#L809-L874) 时，可用十六进制句柄列出实例，再用完整 `source_ref` 复查。[标识](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/scene_ir/source.rs#L25-L46) 包含版本、布局、UCS 角度、来源文档、嵌套实例路径、实体类型、句柄与子编号的摘要。来源已变或同一标识对应多项时拒绝精确定位。

## 8. Measure 的工程量口径

1. [长度规则](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/scene_ir/length.rs#L34-L64) 默认跳过遮挡、非打印层、尺寸、文字、填充等。显式选层会影响非打印层规则。三维实体可贡献投影线长，不能从此推导体积或实体建模能力。
2. [块统计](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/measure_search.rs#L245-L296) 按实例归组并区分动态块。[`--only` 模式](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/measure_search.rs#L304-L354) 可只求块或长度，后者限 Model。[同一个窗口](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/scene_ir.rs#L949-L978) 对长度可裁剪取段，对[闭合轮廓](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/scene_ir.rs#L11094-L11128) 则检查是否包含，和 `query` 的相交口径不同。
3. 面积路径将开放边[按交点切分](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/scene_ir.rs#L7228-L7279)、[提取平面环](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/scene_ir.rs#L8371-L8438)，再用 [i_overlay 的奇偶规则](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/scene_ir.rs#L10691-L10711) 及[分区叠加](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/scene_ir.rs#L11695-L11724)处理孔洞与重叠。`gap_tol` 可选，启用后应报告实际修补数量。[混合曲线面诊断](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/bin/cadpeek_rs.rs#L426-L444) 不会直接改写工程量。
4. [汇总](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/measure_search.rs#L438-L500) 单列毛面积、净面积与填充面积。换算平方米需结合显式单位、比例、图头单位、文字提示和尺寸样本。多比例或单位不明时检查 `area_m2_unavailable_reason`。缺环可能遗漏内孔并高估净面积，故[关键面积输入退化](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/scene_ir.rs#L11889-L11936) 时清空净面积及其下界，只保留可解释的毛面积下界。空值不可当零。

## 9. Audit 如何判断标注异常

**标注审查的比较对象是尺寸实体自己的测量结果和显示文字。** 这能发现一类人工改数。若零件轮廓已移动而尺寸定义点未随动，显示值仍可能和旧定义点自洽。

1. [递归取尺寸](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/topology.rs#L658-L784) 检查可见性、布局、图层及文字中点是否在选框内。线性、对齐等标注按测量方向计算块的有效缩放。该路径对每处阵列仅遍历前 256 个单元，更大阵列可能漏查。
2. [effective_dim](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/dimensions_scale.rs#L190-L296) 从 `Dimension::measurement()` 起算，线性值考虑块缩放和 DIMLFAC，角度以度为单位。显示文字依次考虑显式改写、尺寸匿名块中的文字和含 DIMPOST 的格式化结果。含 `<>` 的显示模板不算显式改写。
3. [收集待核对值](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/topology.rs#L783-L814) 时，输出字段 `measured_cad` 来自已应用显示比例的 `shown_numeric`。显示数值与测量值之比先保留两位小数，再与 [有效比例簇](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/topology.rs#L819-L865) 比较。[异常分类](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/topology.rs#L908-L973) 只处理显式改写，跳过标准注记与动态约束，范围说明另列。比值距 1 不超过 0.02 或距有效比例相对差不超过 2.5% 时过滤低等级记录。其余数值不符报高等级，无法得到有效数值比的普通手写文字报中等级。

[inspect 的几何绑定](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/dimensions_scale.rs#L776-L863) 用 R 树寻找定义点附近的点和线段，每端最多保留两个不同句柄。这条线索可辅助独立重测，不能证明被标对象唯一。机械公差验收应单独确定测量对象、方向、基准、单位和图纸约定，不能直接沿用上述比值阈值。

[面积声明审查](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/topology.rs#L1202-L1294) 在模型空间优先选择包住文字的最小候选环，否则查附近轮廓。相对差在 5% 内判匹配，至 20% 判接近，超过判不符。单位未知、没找到闭环单独标记，最多检查 100 条。[健康检查](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/health_annotate.rs#L87-L263) 还覆盖缺外参、缺字体、零长度等。[`--domain` 默认选 core](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/bin/cadpeek_rs.rs#L1050-L1067)，可显式选择专业规则或附加标准文件。

## 10. Diff 如何配准与识别变化

[两版各自读取](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/topology.rs#L3209-L3269) 并按布局提取可见实体，默认按新版尺度估计容差。坐标系归一化和两版配准是两个开关。只有启用 `--auto-align` 才估计旧版到新版的二维相似变换。

- **配准。** 先找两侧都唯一的文字或块名，特征不足时加入唯一的类型与图层组合。[确定性 RANSAC](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/topology.rs#L1810-L1959) 最多取 48 个地标供两两拟合，用全部对应点评分，要求内点至少两个且达到 30%，再作最小二乘细化。失败时可按[包围盒中心与等比缩放](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/topology.rs#L1992-L2056) 回退，否则报告地标不足。`bbox_fallback` 的内点数和残差均填 0，不能将零残差解释为可靠配准。
- **匹配。** [第一轮](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/topology.rs#L3274-L3300) 用量化签名缩小候选，对有专门几何表示的对象继续核验，[线段可逆向比对](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/topology.rs#L1494-L1515)。[第二轮](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/topology.rs#L3334-L3400) 用 R 树找附近同类实体，按包围盒中心距离、图层与文字差异等排序，逐个占用尚未匹配的对象。这是贪心匹配，重复符号密集时可能配错。修改说明优先报文字，其次图层、几何，单条说明无法列全复合改动。
- **表达变化。** [第三轮](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/topology.rs#L3402-L3453) 核对同层直线段集合，完整对应的直线与直边多段线炸开或合并单列 `representation_only_changes`。未匹配项分别计新增与删除。远距离移位可能因此被计为一删一增。
- **输出。** [变更明细与红线](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/topology.rs#L3570-L3676) 分开限量，普通变更明细最多 500 条，表达变化另限 500 条，叠在新版 PDF 或 JPEG 上的云线最多 400 处。验收必须看 `total_changes`、`changes_truncated`、`revclouds_truncated` 及未解析曲线数。

## 11. Annotate 的生成、修改与原图保护

| 模式 | 能做什么 | 必须单独核对的限制 |
|---|---|---|
| [新建](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/drawing/mod.rs#L45-L81) | 按 [二维 JSON](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/drawing/schema.rs#L3-L118) 描述线、圆弧、样条、文字、填充、块和 X/Y 尺寸等，创建 DWG 或 DXF | [创建 AC1027 文档](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/drawing/document.rs#L7-L32)，模型与块定义合计最多 5 万个对象，还限制图层、块和视口数。[不接受嵌套插入](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/drawing/entities.rs#L136-L155)。该接口未提供参数化特征树或 STEP 输出 |
| [编辑](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/drawing/transaction.rs#L21-L82) | 按源快照和句柄一次解析 1 至 1024 个[平移、复制、旋转、等比缩放或删除操作](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/drawing/transforms.rs#L10-L49)，在工作副本应用 | 仅同格式、新路径，拒绝外参或不完整来源。[对象检查](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/drawing/transforms.rs#L124-L207) 限未锁定的顶层 Model 独立实体，带属性、阵列、动态块等受限。[发布版返回](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/drawing/transaction.rs#L106-L133) `associations_updated=false` |
| [审阅批注](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/health_annotate.rs#L1112-L1159) | 复制原文档，在目标布局添加云线、文字及可选审图提示 | 禁止覆盖原图，允许替换其他既有目标。旧版图加非 ASCII 批注可能触发[版本升级](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/health_annotate.rs#L1281-L1350)。严格无损与显式允许有损 DWG 互斥 |

[统一发布过程](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/writeback/mod.rs#L74-L164) 在目标目录临时写入，刷新并同步，再用同一读取器回读。出现恢复、跳过、无效实体或专门校验失败时中止。编辑还核对[设置、变更对象和源内容版本](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/drawing/transaction.rs#L106-L127)。新建与编辑采用禁止覆盖的发布方式。普通批注另受[保真度检查](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/writeback/mod.rs#L42-L72) 约束，`--strict-lossless` 拒绝检测到的退化。

**借鉴建议。** 所有交付均使用新路径并保留源摘要、操作清单和独立回读证据。同库回读可能重复同一种解释偏差。临时文件发布也无法代替完整历史归档和跨版本回滚。

## 12. MCP Server 的工具发现与调用

[原生 stdio 服务器](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/mcp_stdio.rs#L450-L519) 处理 JSON-RPC 2.0，支持初始化、探活、工具列表及调用。[命令规格表](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/crates/cad-plugin-api/src/command_spec.rs#L1689-L1726) 生成发现清单。本次核对 Windows 发布程序的 `initialize` 和 `tools/list` 响应，服务器报告 `11.3.1-pure-rust-acadrust-0.6.9`。

| 暴露配置 | 实测工具数 | 增量 |
|---|---:|---|
| 默认、core | 各 7 | cad_inspect、cad_query、cad_measure、cad_render、cad_audit、cad_diff、cad_annotate |
| aec | 10 | core 加轴网、交叉核对、叠图核对 |
| mcad | 8 | core 加 cad_pmi |
| full | 17 | core 加 10 个兼容入口 |
| extended | 21 | core 加兼容入口及两类专业工具 |

[CLI 帮助](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/bin/cadpeek_rs.rs#L1202-L1216) 写有 15 个兼容工具，实测 `full` 比默认清单多 10 个。[工具名检查](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/mcp_stdio.rs#L562-L607) 及[实际分派](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/mcp_stdio.rs#L719-L747) 还接受未列出的 `cad_match_symbol`。发现清单控制模型看到什么，调用权限仍需单独判断。

[工作线程](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/mcp_stdio.rs#L383-L393) 默认 2 至 4 个，支持[取消排队请求](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/mcp_stdio/runtime.rs#L279-L318)。[成功结果](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/mcp_stdio/output.rs#L96-L155) 可含 JSON 文本和图片，业务错误有 `isError` 与错误码。[审图默认上限](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/mcp_stdio.rs#L43-L49) 为 150 条尺寸异常，返回[原总数与截断标记](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/mcp_stdio.rs#L2341-L2361)。对 CAD Operations 最有价值的是按任务精简初始工具列表、按需取明细、让调用者识别缺失结果，同时保留现有兼容入口。

## 13. CLI 执行与错误处理

[clap 解析参数](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/bin/cadpeek_rs.rs#L2569-L2613)，按子命令分派，`doctor` 输出运行能力，`schema` 提供命令结构，`mcp` 进入常驻服务。部分操作如 [diff 和批注](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/command_dispatch.rs#L208-L297) 共用分派函数。CLI 与 MCP 仍有各自的输出裁剪和默认值，需要逐字段核对。[JSON 错误](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/bin/cadpeek_rs.rs#L4985-L5032) 包含错误码、消息与提示，调用端还要判断退出码以及成功结果里的退化标记。

目录模式下 `inspect` 可[生成检索目录](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/bin/cadpeek_rs.rs#L2684-L2715)，`--save-context` 可持久化项目上下文。只读评测应隔离这些输出，分别测试单文件查询和目录索引。

## 上游测试提供的正例与反例

下表记录上游用例的预期结果，供选择独立复测样本。公开 DWG 的[回归快照](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/tests/test_public_15_dwg_gate.py#L1-L7) 主要发现行为变化。跨版本二进制 DWG [合成测试](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/tests/test_synthetic_binary_dwg.py#L57-L74) 缺 ODAFileConverter 或 xvfb-run 时会跳过，这一测试样本生成依赖与发布程序的日常读图依赖应分别记录。

| 对应基准 | 上游输入与断言 | 仍需补测 |
|---|---|---|
| T01、T02 | [分页拼接](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/tests/cli_query_paging_regex.rs#L172-L245) 应与全量顺序一致。[683 个汉字](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/tests/cli_query_paging_regex.rs#L324-L347) 编成 2049 字节正则时应拒绝 | 大图首读、复查、失败后内存和缺外参时的实体保留率 |
| T03 | [符号解码](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/lib_tests.rs#L229-L252) 区分钢筋专用字体与普通字体，在 ANSI_936 下保留无法解码的百分号代码并计数。[渲染测试](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/tests/cli_render_determinism.rs#L123-L161) 比较重复输出字节 | 实际字体授权环境下的字形、基线、行宽和偏移 |
| T04 | [嵌套展开](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/lib_tests.rs#L36-L53) 每层四个子块，深五层应读入，深十二层应触发预算拒绝 | 非零基点、镜像、非均匀缩放、超过 256 个单元的尺寸覆盖率 |
| T05 | [有理四分之一圆](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/crates/cad-kernel/src/curves.rs#L1484-L1513) 长度与 π/2 差小于 10⁻⁶，中间权重置零须报错 | 裁剪、远离原点及多段样条的累计误差 |
| T06 | [内外环](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/tests/cli_area_conservation.rs#L375-L413) 断言整体净面积 490000、局部窗口 20000。[缺口 0.2](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/topology.rs#L3941-L3963) 在容差 0.5 与 0.1 下分别缝合与保留 | 大缺口、重叠孔、重复边及混合单位误判 |
| T07 | [定义长 845 改写为 950](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/topology.rs#L4522-L4568) 须报异常，范围说明另列。另有 [CLI 与 MCP 裁剪校验](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/tests/cli_mcp_parity.rs#L452-L501) | 增加只移动轮廓、定义点仍在旧位置的失关联反例 |
| T08 | [刚性旋转与统一缩放](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/topology.rs#L4175-L4226) 后断言两处修改，容差扩大至 300 后只剩一处。[四条直线替换矩形多段线](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/tests/cli_annotate_diff.rs#L410-L447) 只计表达变化 | 重复地标、单一方向的点、图框变化和明细超限 |
| T09、T12 | [发布中断测试](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/health_annotate.rs#L1677-L1724) 注入部分写入、无效内容、回读差异、取消和源文件变化，均要求原目标保持不变 | 异构读取器核对代理、自定义数据、关联尺寸和外参有效性 |

T10 可用二维 JSON 创建作为几何输出对照，另行考核参数变化及设计约束。T11 在本版本公开命令中未见 STEP 实体生成入口。[SAT、SAB 与 GLB 测试](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/rich_ir/explode_bridge.rs#L1112-L1157) 只支持已有实体提取和网格输出的判断，不能据此判定 STEP 生成通过。
