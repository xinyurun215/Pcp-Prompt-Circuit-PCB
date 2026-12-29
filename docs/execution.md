# PCP 第三层：执行控制器

入口 `pcp_execution.service.execute` 接收当前工单、正式需求报告、方案候选、独立审核、审批和正式计划。启动及恢复前会重算规划并比对计划指纹；只有同版且可执行的计划才能启动。没有审批、草案仅可排序、或计划有改动时，不会调用任务。

执行器只接收模块 ID。控制器按依赖等待上游成功，记录已启动任务，并在启动前写入检查点。异常或中断导致结果未知时，不自动重跑。检查点限单进程、单写入者；校验和可检测损坏，不能防止本地整套旧快照被替换。

可为幂等文件任务传入独立的 `verify`。执行器自报成功后仍需验产物；恢复时会复核已成功的产物，重新执行明确失败或产物无效的任务，并使相关下游的旧结果失效。不要给带不可重复副作用的任务启用这种恢复模式。

- `python -B -m unittest discover -s tests -p test_execution.py -v` 验证门禁、依赖、失败和恢复。
- `python -B -m examples.execution_fixture demo` 生成离线演示输入；`python -B -m pcp_execution --help` 查看 CLI。CLI 使用假执行器，只演示控制流，不驱动 EDA。
- `pcp_execution.lamp` 是光敏夜灯的软件阈值示例：实际写入规格和检查结果，但只验证软件规则。它不选器件、不生成原理图，也不验证照度精度。
- 桌面工作台可从已批准规划发起设计候选生成。历史样板的工程写入、布局布线和核验仍在隔离目录，设计请求不读取样板。

## P1 工程约束

按全链路台账的 P1 核对长度约束。宿主根据资料整理[夜灯规则](../examples/lamp_constraints.json)。程序核对 P0-6 的设计文件、复审及验收摘要，检查每个引用的本地快照指纹和适用条件。程序不解析图纸语义，不能自行发现宿主漏列的规则。规则、快照和测量值均由可信宿主提供，结果始终保留 `release=false`。

在主仓根目录用本机证据复核，输出文件须为新文件。省略 `--trials` 可只生成约束和毫米上下限。

```powershell
$p1 = 'evidence/p1/constraints-20261220'
python -B -m pcp_execution.constraints --qualified evidence/p0/catalog-20261219/final --rules examples/lamp_constraints.json --evidence $p1 --trials "$p1/verified/synthetic.json" --out "$p1/replay.json"
python -B -m unittest discover -s tests -p test_constraints.py -v
```

- `sources` 记录资料类别、出处、章节、适用条件、文件名及 SHA-256（文件摘要）。`when` 逐项匹配 `profile` 中的工艺或机械条件，`part:位号` 匹配设计中的完整料号。设计或规则换版须重新绑定。缺证或条件不符标为 HOLD（待核）。
- 每条规则的 `id` 唯一，`metric` 标识待测量的量。硬约束 `min/max/eq` 分别为含边界的下限、上限和等值。支持 mm（毫米）、um（微米）和 mil（千分之一英寸）。同一量取区间交集，空集报 CONFLICT（冲突），列出相互矛盾的两条规则。READY（规则就绪）只表示已列规则可计算。
- `--trials` 接收 `constraints_sha256` 和 `candidates`，后者按候选名、测量名存放 `[数值, 单位]`。已知硬违规直接 REJECT（淘汰），缺硬指标待核。仅对满足硬约束且软指标齐全的候选，按 `minimize` 出现顺序依次优先取小值，同值按候选名排列。缺软指标的可行候选保留但不排名。规则未就绪时暂停排序。

夜灯按[嘉立创工艺表](https://jlcpcb.com/capabilities/pcb-capabilities)的双层、1 oz 普通走线档核对。板框和接口位置只约束本次提案。两个槽分别按 [GCT 第 1 页](https://gct.co/files/drawings/usb4105.pdf)的推荐布局核对中心到板边的距离。按 [TI 第 34 页](https://www.ti.com/lit/ds/symlink/tlv9022.pdf#page=34)检查未用电源或地线隔开的输入输出平行段，去耦路径只作排序。样例测量均为模拟值，未核验实际封装、地平面、布局或铜连接。完整反例和恢复可用 `python -B "$p1/verify.py" "$p1/recheck"` 在新目录复现。

### P1 真实模型交叉核对

以下命令使用 PCP 当前的 DeepSeek 客户端，发送工程资料并可能计费。仅在获准调用时执行。输入目录沿用上文的 `$p1`，输出须为新目录。

```powershell
$model = "$p1/model"
python -B -m pcp_execution.constraint_review --qualified evidence/p0/catalog-20261219/final --rules examples/lamp_constraints.json --evidence $p1 --trials "$model/trials.json" --packet "$model/packet-v2.json" --out "$model/new-run"
```

宿主在 `packet.json` 中提供 `metrics`（待核指标定义）、`materials`（绑定来源快照的文字摘录）和 `checks`（各自替换基准顶层字段的独立变体）。模型只接触两个只读提交工具，不能自批。

1. `extract_constraints` 只收到工艺、位号料号、指标定义和资料。宿主按指标、运算符、换算后的值及来源比对，保留缺项和多项。夜灯的 GCT 图纸转为标注文本和尺寸线坐标，板边和槽中心由宿主定位。摘录由宿主整理，文件指纹不能保证摘录语义或覆盖完整。
2. `verify_constraints` 收到原基准规则、匿名模拟测量和变体，独立判断硬可行性、缺测项、违规项、排名和受影响的规则。程序不发送参考答案，两个步骤分别计分。为完整记录分歧，首步数值不一致时仍做第二步。最终以 `02/evidence.json` 的 `result.match` 检查两步结构化字段是否一致。分歧保留 HOLD。模型的文字依据、待核项与补充意见留待审阅，一致不构成工程批准。

本机 `model/prepare.py` 和 `model/dimensions.py` 留存创建输入、补齐左右两侧尺寸标注的过程。复核既有模型回执不计费，使用 `python -B "$model/replay.py" run1 run2 run3 run4`。原始响应和用量在各轮的 `response.json`、`metrics.json`，复核过程重新生成请求并从回执核对提交参数及工具结果。

## P2 隔离工程精度验证

仅验证 PCP 自行指定的测试图形。两只 C25804 顶层电阻分别旋转 0° 和 90°，三段直线经两个通孔从顶层转到底层再回顶层。坐标、线宽与孔径单位均为 mil（千分之一英寸）。仓库中的 `pcp_execution.pcb_probe` 可离线复核，不启动编辑器。以下命令在主仓根目录运行。

```powershell
$p2 = 'evidence/p2/cli-20261221/source1'
python -B -m pcp_execution.pcb_probe fa8b6845125c3790 "$p2/disk.epcb2" "$p2/document.txt" "$p2/actual.json"
python -B -m unittest discover -s tests -p test_pcb_probe.py -v
```

嘉立创专业版 `4.1.128.eafc08c8` 的常规图元接口在此样本中返回了取整后的焊盘坐标和一处不同的孔径。报告 `getters` 保留缺失值和实际多出的值。精确复核采用重开后的 `getDocumentSource` 与 `readFileFromFileSystem`，后者读取同一文档的原生文件。两者共用磁盘内嵌的封装定义，按位号、封装引用、焊盘编号和局部偏移还原焊盘位置。两份结果均匹配写前图形才返回 `precise_native_readback=true`，始终保留 `release=false`。只覆盖该图形的器件、焊盘、直线和通孔，未校验其他图元、铜连通、丝印或可制造性。

本机证据在 `evidence/p2/cli-20261221/`。写前输入在 `write1/expected.json`，三次会话分别见 `write1/`、`reopen1/`、`source1/` 下的 `trace.jsonl` 和开关记录。工程快照为 `PCP-P2-IO-20261221/`，保留整个目录。对照结果见 `comparison.json`，从仓库根目录执行 `python -B -m evidence.p2.cli-20261221.verify` 可离线重放 9 个改错副本和恢复验证。一次性写入脚本仅作本机操作记录，未注册为模型工具。

## P5 后的板级约束提案

从主仓运行 `python -m pcp_execution.board_constraints`。该入口只读核对正式计划、原始提交和器件证据，并逐脚比对重开的原理图。输出是供工程师复核的 `pcp.board_proposal.v1`。程序在内存中用同一套 `BoardProfile`、布局搜索与寻路器试算，无须提供旧布局或示例板配置。候选始终为 HOLD，`release=false`。未取得工程写入权限。

### 模型提取与离线复核

先用 `board_intent` 读取工单。该命令会把工单原文发给本机已配置的 DeepSeek Flash，最多两次请求，输出目录须为新路径。以下示例使用已批准的四层工单。

```powershell
$order = "orders/p5-mcu-4l/v-bd2d4f590d058ccad3e8/order.json"
python -B -m pcp_execution.board_intent --order $order --out evidence/p5/new-intent
```

第一轮模型用注册工具标注约束字段、来源键和逐字引文。程序从引文读取数值、换算单位、检查孔位、覆盖和已知明确要求。第二轮同模型在新请求中核对原文与提案，只能返回已核来源和问题。存在冲突、漏项、无法支持的几何或复核问题时停止。读取 `intent.json` 的 `order_limits`、`pending` 和 `unquoted`。未引用文字可能含有插拔空间等定性要求，须结合原文复核。两次模型判断不保证语义完整。

在下方同一工单的试排命令追加 `--intent evidence/p5/new-intent`。程序离线重放该目录的请求、原始响应和工具证据，重新计算约束并核对工单身份。手改摘要不能替代原始证据。证据不匹配或待核时不生成配置。模型仅解释工单，不能审批或写工程。省略 `--intent` 保留原来的离线解析入口，不触发模型调用。

当前支持嘉立创、FR-4、矩形板框、双层或双内层地的四层板、板厚、1 oz 外铜、供电座沿指定边居中、左下原点下的同径圆形非金属化孔、USB 差分目标。尺寸引文可使用 mm、cm、µm、um 或 mil，同一引文须统一单位。未覆盖任意自由文本和任意孔型。见[调用与回放记录](../evidence/p5/intent-20261226/verified.json)和[结果图](../evidence/p5/intent-20261226/overview.png)。

### 历史工单试排与试布

四层本机复验命令如下。输出文件须为新路径，省略 `--try-route` 时只试排并检查 USB 引出。

```powershell
$p5 = "evidence/p5"
$circuit = "$p5/design-4l-20261226"
$plan = "orders/p5-mcu-4l/v-bd2d4f590d058ccad3e8/plan-76e8080e52294efeaa5602bd491daf69"
python -m pcp_execution.board_constraints --try-route `
  --run "$plan/run-fe1e032e682d491780a32629ec1bad32" `
  --parameters "$circuit/review-fe1e032e/parameters.json" `
  --reopen "$p5/schematic-4l-20261226-r1/reopen" `
  --schematic "$p5/schematic-4l-20261226-r1/PCP-MCU-4L-8f2a4a96e1a7-R1/sch/Schematic1/P1.esch2" `
  --library "$p5/pcb-4l-20261226/library.json" `
  --fab "evidence/p1/constraints-20261220/jlc.html" `
  --stack "$circuit/stack.json" --out "$p5/proposal-4l.json"
```

双层复验沿用上面的 `$p5`，不传差分叠层。

```powershell
$plan = "orders/p5-mcu-2l/v-31282389e4d35c3de993/plan-37ff245875ff428d8de4a4169f7f02c0"
$run = "$plan/run-usb-input-20261222-01"
python -m pcp_execution.board_constraints --try-route `
  --run $run --parameters "$run/parameters.json" `
  --reopen "$p5/schematic-2l-20261222/reopen" `
  --schematic "$p5/schematic-2l-20261222/PCP-MCU-2L-16eace427915/sch/Schematic1/P1.esch2" `
  --library "$p5/schematic-2l-20261222/library.json" `
  --fab "evidence/p1/constraints-20261220/jlc.html" --out "$p5/proposal-2l.json"
```

- `order_limits` 保留中文原文和来源。板框、层数及适用的 USB 差分目标必须明确。支持“板厚 1.6 mm”“外层铜厚 1 oz”等写法。明确指定的板厚、铜厚和安装孔参与板级配置指纹。差分叠层标称厚度必须与工单相符。板厂快照只支持普通 1 oz 双层或多层规则，其他铜厚及冲突项会阻止生成配置。成品厚度、板边及过孔工艺仍须核实。
- 两针电源座支持“左边缘居中放置两针 5 V 电源输入座”等四边居中指令，按旋转后的封装外框居中，退让 1 mm 是试排假设。USB 入口仅支持下边。未指定边时仍试排在下边。识别出位置要求却无法确定边和居中方式时转待核。
- 圆形非金属化安装孔需明确左下原点、X 向右、Y 向上。例如“以板框左下角为原点，向右为 X 正向、向上为 Y 正向。在 (33, 3) mm 和 (33, 21) mm 各开一个直径 2.2 mm 的非金属化安装孔。” `board.mounting_holes_mm` 存放横坐标、纵坐标、直径，单位为毫米。孔越界、相交、坐标系或描述不支持时转待核。固定器件和移动器件都检查孔距，双面走线、过孔及 USB 引出均避孔，净距见 `trial.routing.mounting_gaps`。只支持有限中文句式，未覆盖任意自然语言、紧固件空间或工程钻孔写入。见[冻结工单和合成焊盘对照](../evidence/p5/order-constraints-20261226/verified.json)。
- `sources` 沿用控制器审核的器件来源和参数。电源域先按模块归属，再按设计表中的物理脚号或电源名选择同网目标。多个同网脚无明确指向时优先选使用次数少的脚。固定位置是试排假设。接口在边缘，主控朝向依据接口距离或 USB 对齐，稳压器在板宽的 1/5、板高的 1/4 处。禁放区只为 USB 引出预留。外壳、插拔空间和机械定位仍待确认。
- 四针 SWD（串行调试）接口核对参考电源、地、数据和时钟，五针版另查复位。主控复位脚和复位网络仍须核对。无源晶体支持双脚，或两个振荡端加两个外壳地脚。振荡端可互换，两个地脚须分别接地，负载电容按实际网络选取邻近焊盘。
- 电阻、电容数值末尾可附空格和与器件记录一致的封装名。主控与稳压器共用的电容须接同一电源与地，且两端各有独立归属、容量更小的同网电容。满足条件时先安排本地电容，再建议共享电容靠近稳压输出，记录在 `trial.shared_storage`。条件不满足时停止提案。此规则只决定试排优先级，去耦和稳压稳定性仍需另核。见 [F030 接线及邻近关系复验](../evidence/p5/controller-adapt-20261227/f030.json)。
- `board.priority` 规定电源网内的引脚顺序。`trial.strategy` 按功能安排网络先后。首次试布若有失败引脚，保留晶振优先，按电容量从小到大再排电阻，只在失败引脚减少时选择新稿。分别检查 `trial.original` 或 `trial.retry`。试排先搜器件中心 ±4 mm，无可行位置才扩至 ±8 mm。
- 试布必须传 `--schematic`。程序按重开网表中的本地封装编号查找原理图内嵌定义，核对封装来源、焊盘号、层别和包围框。缺文件、封装不一致或第 12 层出现不支持的切孔时停止试布，原因见 `pending.locators`。仅试排可省略原理图，此时 `trial.locators_mm` 为 null，孔位未核。
- `footprint_locators_mil` 记录各器件的圆形定位孔局部坐标和半径，单位为密耳。`trial.locators_mm` 为旋转平移后的板上坐标及半径，单位为毫米。两面走线、过孔和 USB 引出均须避孔。`trial.routing.locator_gaps` 给出铜边到孔边的最小间距及试算阈值。未确认孔位与厂家图纸一致，未计实际铺铜或原生 DRC（设计规则检查）。
- USB 引出仍只支持当前封装几何和两层内地。输入需提供已有叠层参数及同目录的 `stackup.bin`。程序复查铜与介质厚度、重算平行段估值。线宽和间距来自已支持的引出条件，未自动求解任意阻抗、等长或制造公差。
- 退出码 0 只表示已生成配置。检查 `pending`、`trial.routing.failed` 和上游状态。当前依赖已有控制器参数、手册摘录和封装快照。[F030 新工单](../evidence/p5/unseen-f030-20261226/report.md)只跑到候选和审核，未整板试布。旧样板试布漏计定位孔，两板均有电源线穿孔。见[改前改后对照](../evidence/p5/locator-check-20261226/final/comparison.png)和[独立复算](../evidence/p5/locator-check-20261226/final/verified.json)。

## P5 双层布局候选

通用入口 `layout_agent.load_task` 读取已复核的原理图、冻结网表、约束来源及规则文件的 `board` 字段。无历史布局时只传 `library_path`（命令行参数 `--library`），不提供旧板检查工具。全部分区失败时可依照返回原因重试。板级参数见 [MCU 示例](../examples/mcu_board.json)。自定义测量名不得覆盖板宽、间距等固有指标。密集区域的丝印先按邻近位置试排，无空间时再沿其他外框边缘寻找空位，实际字形和可读性仍需在工程内确认。

本机 [对照图](../evidence/p5/cross-board-20261226/comparison.png) 的 A 版采用原有五组回路，B 版另加晶体另一端、两只负载电容和稳压器输入输出。两次由模型独立提分区，评分范围不同，应比较同一组焊盘直距和几何估值。两版均固定 J1、J2、J3，板框 40 × 30 mm，最小异网贴片焊盘间距约 0.200 mm。0.15 mm 来自前次离线试算。两版尚无实际线宽、线距或焊盘到走线间距测量值。

从仓库根目录可离线复查。第二次调用使用了 `deepseek-2` 中的原始记录以及 `deepseek-2-submit` 中的续跑提交。以下命令只重算本机证据和对照图。

```powershell
$e = 'evidence/p5/cross-board-20261226'
python -B -X utf8 "$e/verify_live.py" deepseek-1
python -B -X utf8 "$e/verify_live.py" deepseek-2-submit
python -B -X utf8 "$e/compare.py"
python -B -m unittest tests.test_board_chain tests.test_lamp_layout tests.test_layout_agent tests.test_lamp_routing tests.test_lamp_optimization tests.test_agent
```

写入须单独审批。布局审批核对工程、目标 `pcb`、候选编号、布局文件和网表的字节指纹。布线审批新增 `route_sha256`，取 `fingerprint(route)`。优化审批新增 `board_sha256`，取 `BoardProfile.digest`，移动器件还须明确 `move_ref`。回读按板级尺寸和内缩量核对底层铺铜外框，并按实际镀孔边缘检查过孔连通。下文夜灯记录及旧命令对应当时的代码与输入，原审批不能直接用于新入口。

## P5 四层控制板候选审核

在控制器参数的 `conditions` 中明确选择 `usb_clock="hsi48_crs"`，适用于由内部 48 MHz 时钟驱动、USB 帧同步、没有外部晶体、带双通道直通保护的全速设备。未选择时保留外部晶体流程。主控证据增加 `hsi48_Hz`、`usb_fs_Mbps`、`usb_min_V`、`usb_max_V`，保护器件 `usb_esd` 提供 `max_input_V` 与 `max_pF`。主控、USB-C 座和保护器件分别用 `dp`、`dm` 标明正负数据脚，按各自手册的物理脚号分配。审核检查每个方向的同极触点同网，允许保护通道两端分别命名，禁止断路和跨极性连接。按实际排针约定核对串口的供电和未接脚。

该检查仅验证接线和声明工况，固件、枚举和差分阻抗状态单独记录。四层板不可套用双层铜层检查。见[四层本机报告](../evidence/p5/design-4l-20261226/review.md)。复验控制器用 `python -B -m unittest discover -s tests -p test_controller.py`。

### 四层原理图独立验收

当整板 HOLD 仅剩后续集成和固件事项时，宿主可在用户明确批准原理图后调用 `schematic_io.schematic_only_plan`。本次将[审核报告](../evidence/p5/design-4l-20261226/review-fe1e032e/audit.json)中两条待办的完整指纹分别对应到 `pcb_stackup_layout`、`usb_device_fw` 和 `uart_fw`。宿主负责逐条判断待办归属，程序复核设计、审核、正式计划、器件证据、授权范围及待办清单。电路错误、缺证、待办变化和硬件模块归类都会阻止绘制。

`schematic_review.review_schematic_only` 重新生成并比对批准的绘图计划，检查重开后的原生网表和未接标记。结果写入 [R1 限定范围回读](../evidence/p5/schematic-4l-20261226-r1/reopen/schematic-only.json)。常规 `drawing_plan` 与 `freeze_export` 仍要求设计通过，独立回读不能代替 PCB 授权。首版仅用于记录网格警告，请使用 [R1 可编辑工程](../evidence/p5/schematic-4l-20261226-r1/PCP-MCU-4L-8f2a4a96e1a7-R1.zip)。

### 四层独立副本与共用布线流程

用户单独批准 [四层候选](../evidence/p5/pcb-4l-20261226/layout.json) 写入测试副本。布局、走线和铜连通共用 `Board.search`、`RoutingTask`、`routing_call`、`native` 和 `cam`。从[板级配置](../examples/mcu_usb_board.json)读取铜层数、固定件、引脚邻近顺序、禁放区、USB 通道和线宽。双层配置仍可选底层铺铜，多层配置目前只支持外层走线、通孔和所有内层同网参考平面。USB 逃线适用本例的封装、朝向与脚距。六层只验证了离线任务，未验证六层原生板。

层数与物理参数分别核对。编辑器修改铜层数后先重开，再由 `placement_io.physical_stack` 在新副本中写入展开后的物理叠层记录，绑定源文件指纹并经 `check_stack` 核对。光绘核验读取所有内层和通孔，逐层检查地铜是否割裂，按相邻参考面计算走线投影。见[工程报告](../evidence/p5/pcb-4l-20261226/report.md)。本机只读复核可在主仓运行以下命令。

```powershell
$env:PYTHONPATH = (Get-Location).Path + ";" + (Resolve-Path evidence/p5/schematic-4l-20261226-r1).Path
python -B -X utf8 evidence/p5/pcb-4l-20261226/audit.py
```

## P5 双层与四层电气对照

两板共用 `pcp_execution.integrity.assess`。双层保留外部晶体负载和底层回流筛查。四层从原生文件和重开记录读取两侧介质，走线分别投影至相邻地平面，过孔电阻按完整铜层和介质厚度计算。区分保护器件两侧的 USB 网络。仅对保护器件至主控间扣除焊盘的平行直线段按[差分微带近似式](https://www.ti.com/lit/ug/snla187/snla187.pdf#page=39)估算阻抗。

本机复核命令为 `python -B -X utf8 evidence/p5/integrity-4l-20261226/screen.py`。程序复算双层对照、重放四层独立副本核对并比较[存档结果](../evidence/p5/integrity-4l-20261226/verified.json)。四层复核使用原授权的几何记录和审核参数，未修改常规设计审批条件。详见[逐网对照与实测清单](../evidence/p5/integrity-4l-20261226/report.md)。

## P5 双层板电气筛查

`pcp_execution.integrity` 是只读命令，适用于当前单路稳压、外部晶体、底层参考地的双层控制器流程。按已核对的引脚角色识别电源、地和信号，不依赖 B 版网名。输入须有已通过的布线回读、可回放的 PCP 布线策略、控制器参数及原始器件证据。命令重新核对网表、审批、原生文件、光绘和器件来源，输入不一致时停止。仅输出新的本地报告，无模型或工程写入权限。

```powershell
$m = 'evidence/p5/schematic-2l-20261222'
$b = 'evidence/p5/b-20261226'
$c = 'evidence/p5/cross-board-20261226'
$p = 'orders/p5-mcu-2l/v-31282389e4d35c3de993/plan-37ff245875ff428d8de4a4169f7f02c0/run-usb-input-20261222-01'
python -B -X utf8 -m pcp_execution.integrity --qualified "$m/qualified" --schematic "$m/reopen" --rules "$c/comparison.json" --sources "$c" --placement "$b/placement" --routing "$b/route5" --parameters "$p/parameters.json" --plating-um 20 --out "evidence/p5/board-screen.json"
python -B -m unittest discover -s tests -p test_board_integrity.py
```

- SI（信号完整性）按实际铜层分开统计顶层无地铜投影区段和底层线长。另列异层交叉坐标、过孔到最近接地孔的直距。仅对顶层线宽给出完整参考地、无阻焊和邻线的 [Hammerstad–Jensen 微带线参考阻抗](https://qucs.sourceforge.net/tech/node75.html)，不据此判定整条网络的实测阻抗。晶体按设计负载容差和两个外接电容的容差反推允许的等效杂散范围。
- PI（电源完整性）按设计铜厚、线宽及长度计算走线电阻，过孔按薄壁圆筒计算。孔壁铜厚为显式假设。采用[铜电阻率及温度系数](https://nvlpubs.nist.gov/nistpubs/Legacy/circ/nbscircular31e4.pdf)，铜温按环境加 10 ℃ 试算。按[外层导线经验式](https://www.ti.com/lit/ug/tiducs7/tiducs7.pdf#page=9)估算温升 10 ℃ 时的载流量。各网全部支路及过孔按满载串加，仅用来筛查压降预算，未求解地平面扩散电阻、分流、接触电阻和动态响应。稳压器散热片所连顶层铜面积仅作热阻复核依据。
- `violations` 为声明工况下的限值冲突，`warnings` 为几何和预算提示，`pending` 为需仿真、板厂或实物补证的项目。电气筛查只返回 REJECT（退回）或 HOLD（待核），不改变既有几何验收。见本机 [B 版报告](../evidence/p5/integrity-20261226/report.md)。

## 夜灯原理图与自主布局

本次验证使用嘉立创专业版 `4.1.128.eafc08c8`。原理图和 PCB 分别经用户批准。主仓负责原理图独立比对、布局搜索、写入请求构造和布局回读核对。真实工程的会话操作与单次审批记录保存在本机证据中，不向模型注册写入接口。

1. `schematic_review.freeze` 核对设计、绘图计划、器件库依据和原理图规则检查。按物理脚号合并多单元符号，未接脚同时要求空网络和独立未接标记。重开网表原文件、冻结结果与截图在 `evidence/p0-7/lamp-20261221/reopen1/`。重开前后原始调用见上级 `trace.jsonl`。
2. `lamp_layout` 复验冻结输入、P1 快照、器件和封装标识。元件面左下为原点，毫米制。按本版 J1 的 4、3 号槽定位下边接口。仅允许接口外壳向下伸出，全部焊盘均须在板内。以完整封装包围盒筛重叠，对异网贴片焊盘按外接矩形计算保守净距。其他器件仅搜索顶层四个直角方向。
3. 五个模块按光敏与灯两端互换、参考区左右互换生成四套初始分区。依封装面积从大到小在分区附近采样，尝试同区同尺寸位置互换及移动、旋转。只保留降低成本的调整。记录初版、每次接受的动作、最终坐标、指标与权重。板型权重为本次试用值，未由试布线标定。
4. `placement_io.placement_call` 要求宿主提供同版审批、布局文件、网表、重新计算的布局和目标 PCB 编号。只构造调用。原生写入先检查工程、文档和空板，再创建板框、器件、焊盘网络及位号。重开后 `placement_review.review` 比对磁盘与当前文档的图元，核对板框、位号、角度、工程器件、封装来源与原理图物理脚网络。按实测保存网格 0.0001 mil 核对坐标。任何重开差异需先查明，禁止盲目重复写入。

**评分边界。** 去耦距离为 U1.8 至 C2.1 的直距。回路面积用 U1.8、C2.1、C2.2、U1.4 四个焊盘中心的包围矩形估算。预计总长为逐网曼哈顿最小生成树长度之和。按 2 mm 网格把需求均分到两种直角路径，以最小线宽加线距估算横纵方向峰值占用。逃线检查尝试从焊盘四向伸出 1 mm。可布通性评分为有出口的连接脚比例乘 100 再除以 1 加峰值占用，无概率含义。未模拟真实绕障、过孔、回流和遮光。实际线宽、线间距、焊盘到线间距、比较器输入输出隔离保持待测，P1 整板结果仍为 HOLD。

本机离线复验可使用下列命令。输出目录须已有证据，输出文件使用新文件名。回放不会启动编辑器。

```powershell
$p0 = 'evidence/p0/catalog-20261219'
$p2 = 'evidence/p2/layout-20261221'
python -B -m pcp_execution.lamp_layout --qualified "$p0/final" --dynamic "$p0/dynamic-review.json" --schematic evidence/p0-7/lamp-20261221/reopen1 --rules examples/lamp_constraints.json --sources evidence/p1/constraints-20261220 --library "$p2/library.json" --out "$p2/recomputed.json"
python -B -m unittest discover -s tests -p test_lamp_layout.py -v
$env:PYTHONPATH = (Get-Location).Path
python -B "$p2/replay.py"
```

本机 [四案对照](../evidence/p2/layout-20261221/report.html)、[方案 3 重开截图](../evidence/p2/layout-20261221/reopen2/native.png)、[核对及反例](../evidence/p2/layout-20261221/verified.json) 与 [原生规则检查](../evidence/p2/layout-20261221/reopen2/drc.json) 分别记录布局和工程状态。初次未同步的通道标识已通过同板原理图变更同步，未改变布局和逐脚网络。J1 封装内部 B1、B12 至定位孔区域净距按库几何估算约 0.145 mm，原生检查报两处间距违规。另核对[厂家推荐图第 1 页](../evidence/p1/constraints-20261220/usb4105.pdf)，外壳槽短边与库孔形尺寸存在差异。未修改库、屏蔽违规或批准生产。

## P2 由 PCP 调用 DeepSeek

`pcp_execution.layout_agent` 使用现有模型运行器与本机密钥。只向模型提供四个布局工具。首轮给出冻结逐脚网络、模块、封装包围盒、板框和限制，隐藏上次布局与排名。模型自行指定至少两套分区中心，`search_layouts` 调用 PCP 几何搜索。模型阅读指标后用 `refine_layout` 指定母稿、位号与步长。程序保留母稿，仅在成本下降时另建修订。

`inspect_pcb` 返回同网表、同封装的旧板检查摘要。定位孔间距与外壳槽宽分别判断，厂家推荐宽度来自已绑定的 GCT B4 图纸第 1 页，由宿主整理。程序从原生孔形读取两边尺寸并以短边为宽。模型通过 `submit_layout` 提交候选和检查结论，程序复算布局、核对成本、脚号、未连接项和四个槽宽。结构化字段不一致时反馈给模型，重复无进展时停止。自由文本仍需核查。候选提交保留 `release=false`。本次模型入口不操作 EDA，不复用旧布局审批。

下列命令先离线复核本机记录。最后一条发起新的计费模型调用，须在已授权范围内执行，输出目录须为新目录。

```powershell
$p0 = 'evidence/p0/catalog-20261219'
$live = 'evidence/p2/deepseek-20261221'
$env:PYTHONPATH = (Get-Location).Path
python -B "$live/verify.py" run1 run2
python -B -m unittest discover -s tests -p test_layout_agent.py -v
python -B -m pcp_execution.layout_agent --qualified "$p0/final" --dynamic "$p0/dynamic-review.json" --schematic evidence/p0-7/lamp-20261221/reopen1 --rules examples/lamp_constraints.json --sources evidence/p1/constraints-20261220 --baseline evidence/p2/layout-20261221 --out "$live/new-run"
```

每轮文件夹保存原始请求、响应、耗时、用量和工具证据。通过后重新计算整个调用序列，输出 `layout.json`。本机 [实跑报告](../evidence/p2/deepseek-20261221/report.html) 区分首轮错误、修订后的实跑、旧工程原生检查和新候选几何估计。第二次实跑的候选编号只在该次输出内有效。

## J1 封装与公差

`pcp_execution.usb4105` 适用于已经核对的 GCT USB4105-GF-A 和 [B4 图纸第 1 页](https://gct.co/files/drawings/usb4105.pdf#page=1)。按图纸给出的 ±0.05 mm 判断推荐布局尺寸，两个边界都包含在内。公差内偏差可继续。原生焊盘到孔的间距另算，不从间距下限扣减图纸公差。未连接项在布局阶段另列，不能据此宣称整板通过。

以靠板边的一对外壳槽中心为纵向基准。定位孔是多层圆形挖空，与外壳焊盘的椭圆槽分开核对。取定位孔圆心至矩形焊盘最近点的欧氏距离减去半径。当前版本两条原生间距记录以 10 mil 为单位，程序先与几何复算交叉验证，再换算限值。旧版的两处报警均在定位孔与 B1/B12 之间。调整外壳槽解决另一项尺寸不符。修正副本同步调整原理图和 PCB 中的内嵌定义，原库标识仅供追溯，不能依靠相同标识替代几何比对。从系统库重新同步可能覆盖副本修正。

本机 [核对报告](../evidence/p2/connector-20261221/report.html) 和 [修正副本原生截图](../evidence/p2/connector-20261221/reopen/native.png) 对应原程序方案 3。两次原生检查见 `control/drc.json`、`reopen/drc.json`。DeepSeek 实跑区分原版、仅改槽对照和最终副本。回放与单测均不修改工程。

```powershell
$env:PYTHONPATH = (Get-Location).Path
python -B -m unittest discover -s tests -p test_usb4105.py -v
python -B -m unittest discover -s tests -p test_layout_agent.py -v
```

## P2 同版工程验收

获批对象是第二次 DeepSeek 实跑的候选 1 和 J1 修正副本。先回放模型工具记录，核对候选文件、网表和封装修订。用 `usb4105.revised_footprint` 更新四个槽焊盘的外接矩形与完整封装边界，保留库快照。按候选原坐标和朝向重新评估。新记录包含父布局和修正几何的指纹。副本的工程编号独立，逐项比对原理图、PCB 网表与设计规则时仅允许工程编号变化。

在独立副本中由 PCP 通过官方 CLI 调整位置、角度和位号标注。保存并关闭后另开会话，`placement_review.review` 比对文档源码、磁盘与图元接口。核对内嵌 J1 几何，防止仅凭原封装编号接受旧尺寸。角度按 360° 取模，坐标按原生保存网格比对。未改原工程和系统库。

最终工程见本机 [压缩包](../evidence/p2/accept-20261221/PCP-Lamp-P2-DeepSeek-B4.zip)，解压时保留目录结构。独立核对结果见 [记录](../evidence/p2/accept-20261221/verified.json) 与 [原生检查](../evidence/p2/accept-20261221/reopen/drc.json)。51 项未连接与 37 条飞线留给 P3。该样板通过布局阶段验收，整板仍为 `release=false`。写入和会话记录仅保存在本机，桌面端尚未集成自动绘板。

## P3 自主分级布线

本版从 P2 的 `677a3b79adb9` 和冻结网表 `a4ac77fd3dc2` 出发。模型可调用 `route_board`（分级试布）、`rip_up`（拆线重布）、`submit_route`（提交候选）。`routing_agent.load_task` 复核 P0、P1 与 P2 输入，`lamp_routing` 用 0.05 mm 网格和 A*（启发式寻路）绕开焊盘、定位孔及异网铜，优先接 U1.8 到 C2.1，地线就近接底层地铜。比较器输入与输出禁止平行投影，保守地连有隔离的投影也排除。不调用内置自动布线。模型没有工程写权限。

**搜索与修订。** 本机记录根目录为 `evidence/p3/lamp-20261221/`。首轮 0.1 mm 网格无法接通 CC1 和 CC2。第二轮细化网格后可布通，仍有输入输出平行走线。第三轮加入方向限制，独立副本重开仍有 5 条 +5V 对定位孔的间距违规，最近 0.211 mm。原生线对孔下限约 0.30 mm，寻路器改用 0.32 mm 避让。保留原工程规则。前三轮原始响应在 `model/`、`model2/`、`model3/`。

在 `revision/` 中，取第三轮前两次工具调用的原始参数重算，由 DeepSeek 重新选稿。分级说明中的首稿理由仅描述初稿，实际顺序、换层代价和路径以结构化字段及回读为准。CC1、CC2 各自下拉，USB 数据脚独立未接，本板没有需控阻或等长的差分走线。U1 为比较器。六种局部顺序比较见 `model/02/evidence.json`。最终顺序先接 CC1、CC2，再接 +5V。

| 修正寻路器后的候选 | 未完成分支 | 非地过孔 / 总过孔 | 底层走线 | 总线长 |
| --- | ---: | ---: | ---: | ---: |
| 首稿 | 0 | 4 / 12 | 5.656 mm | 163.186 mm |
| 重布后 | 0 | 0 / 8 | 0 mm | 161.304 mm |

**工程验收。** 可信宿主通过 `routing_agent.replay_route` 复算轨迹，`routing_io.routing_call` 核对授权副本、原板指纹与回放结果。官方 CLI（命令行接口）在独立工程创建走线、过孔及底层地铜，保存关闭后另开会话。`route_review.review_copy` 比较磁盘、重开文档、逐脚网表和规则，按网络、层、线宽核对中心线并允许编辑器在支路处拆分等价线段。独立读取 Gerber（光绘）铜层、镀孔、槽孔和非镀孔，先按实际铜接触和孔壁合并连通区域，再对照冻结脚位标记网络。解析仅支持此次双层样板的公制导出子集，遇到未知指令停止。

- 终版 82 段顶层线，8 个 0.30 / 0.60 mm 接地过孔，底层地铜连成一片。最小线宽 0.25 mm，异网线距 0.20 mm，焊盘到异网线最小 0.189 mm，线到定位孔最小 0.607 mm。U1 输入输出平行投影 0，U1.8 至 C2.1 顶层去耦走线 2.141 mm。P1 的 12 条硬约束及 1 项软目标均有测量值。
- C2.2 与 U1.4 经各自地过孔接同一地平面。比较器输出、反馈、LED 驱动及 CC 线的中心线下方均有地铜。+5V、LIGHT_SENSE、V_REF 局部投影缺口位于 RV1、R2 的通孔焊盘避空区，位置与长度见 `good.copper.measurements.per_net`。光敏线长约 38.28 mm，后续可评估绕行。此处仅核对几何回流条件，尚未仿真或实测噪声、压降、载流、温升及光照响应。
- 断铜副本删除 LED_K 两段线，保持原理图和网表。重开后原生报 2 项未连接、1 条飞线。独立铜检查从 17 组变为 18 组，识别 D1.2 与 R4.1 分离。P1 尺寸约束仍可通过，连通检查独立拒绝该副本。

[通过版工程](../evidence/p3/lamp-20261221/revision/PCP-Lamp-P3-R1.zip) · [重开截图](../evidence/p3/lamp-20261221/revision/reopen/native.png) · [正反例记录](../evidence/p3/lamp-20261221/revision/verified.json)。本机离线复查可在仓库根目录运行以下命令。工程包解压时保留同级目录。未授权生产或下单。

```powershell
python -B -m unittest discover -s tests -p test_lamp_routing.py -v
$env:PYTHONPATH = (Get-Location).Path
python -B evidence/p3/lamp-20261221/revision/verify.py
```

## P4 布局布线联合优化

本机记录在 `evidence/p4/lamp-20261222/`。本版以通过 P3 的双层夜灯为基线，仅调整反馈电阻 R10 及相关顶层走线。固定板框、修正封装、其他器件、供电与接地路径、过孔和规则。模型没有写板权限。未使用嘉立创内置自动布局或布线。

1. `lamp_optimization.load_baseline` 复核 P3 文件、网表、规则、修正库及导出铜。由 `optimization_agent.OptimizationTask` 向 DeepSeek 提供局部重布、布局调整、扩搜和选择工具。先改变光敏网起点，可选联动比较器输出。原地旋转和平移后若总长未改善，再沿 U1.3 上方出口试算。每次调整 R10 都重布两个相连网络，保留其余铜。
2. 按板框、封装碰撞、焊盘与过孔间距、寻路失败及输入输出平行投影筛选。拒绝局部缺地长度、峰值拥塞、光敏线长或总长增加的试算。合格候选依次比较总长、光敏线长、局部拥塞、线段数，同分保留较早版本。这是本版的几何排序，未量化高阻反馈中点变长的电气代价。
3. 首轮 `model/` 选 R10 平移 1 mm，总长未变。保留首轮，复算前两步，将扩搜与新版决策写入 `expanded/`。含基线共 51 条试算记录，28 条进入排序，模型选第 19 号。R10 从 (8.5, 21) mm、90° 改为 (11, 26) mm、0°。仅重布 LIGHT_SENSE 和 FB_MID。实际工具参数及坐标见 `expanded/selected.json` 和 `write/args.json`。
4. 可信宿主以 `optimization_agent.replay` 重算，`optimization_io.optimization_call` 校验授权、源板、候选和独立副本。保存关闭后另开会话，`review_optimization` 核对移动范围、整板中心线、网表、底层回流、线距及实际铜连通。编辑器合并共线段后按 0.0001 mil 原生整数坐标比较。试算 78 段，重开 76 段。

| 同板指标 | P3 | P4 |
| --- | ---: | ---: |
| 光敏线 / 高阻反馈中间线（mm） | 38.282 / 2.000 | 27.455 / 8.475 |
| 光敏线相对焊盘中心欧氏最小生成树的长度差（mm） | 9.757 | 1.104 |
| 总线长（mm） | 161.304 | 156.952 |
| 全板 / 局部峰值拥塞估计 | 26.11% / 25.36% | 25.00% / 18.75% |
| 非地过孔 / 地过孔 | 0 / 8 | 0 / 8 |
| U1.8 到 C2.1 去耦路径（mm） | 2.141 | 2.141 |
| 光敏线下方缺地长度（mm） | 2.037 | 2.037 |
| 最小线宽 / 异网线距 / 焊盘到异网线距（mm） | 0.250 / 0.200 / 0.189 | 0.250 / 0.200 / 0.189 |

拥塞取 2 mm 方格内顶层线长乘线宽之和除以格面积的最大值，局部统计光敏、反馈中点和比较器输出三网。该估计不含焊盘。最小生成树用于对照绕行，共用分支会影响差值。独立导出核对确认底层铜几何相同，地平面仍为一片，比较器输入输出平行投影为 0。16 条原生规则一致，P1 无缺测或违反项。高阻中点走线增长 6.475 mm，须实测拾噪、漏电、标定及过渡区稳定性。

仅 [P4 正例](../evidence/p4/lamp-20261222/PCP-Lamp-P4-R1.zip) 用于后续评估。[重开截图](../evidence/p4/lamp-20261222/reopen/native.png) · [复核记录](../evidence/p4/lamp-20261222/verified.json)。`FAULT-P4-CUT` 删除光敏网 6 段线，独立检查定位 R1.2、R2.1、U1.3、R10.2 四脚分离。原生检查报 4 项未连接、3 条飞线。不得使用反例交付。

回滚时从 [P3 工程包](../evidence/p3/lamp-20261221/revision/PCP-Lamp-P3-R1.zip) 解压到独立目录，保留同级文件，按 `verified.json` 的 `rollback` 核对包和 PCB 完整指纹。已逐文件比对两个工程包。以下命令在主仓根目录离线复查，依赖本机证据，无模型请求或工程写入。

```powershell
python -B -m unittest discover -s tests -p test_lamp_optimization.py -v
python -B -m unittest discover -s tests -p test_lamp_routing.py -v
$env:PYTHONPATH = (Get-Location).Path
python -B evidence/p4/lamp-20261222/verify.py
```

## 自主电路设计候选（P0-5）

在 Windows 工作台提交并排序。独立复核请求返回的 `expected_leaves` 须通过 `review.check`，按本次报告编号保存为 `review-*.json`。仅有 checked 列表时仍可查看排序，不能自动取得执行权限。已有独立标注可放在该工单目录的 `current_review.json`。由可信宿主管理工单和审批，指纹不能验证签发人或识别整套旧快照。

1. 点「审阅规划」核对工单、需求、逐项验收、模块和依赖。桌面端重查资源与排序，将连接、资源和工程建议纳入对应模块描述，不额外推断数字接口。退回不签发许可。
2. 点「批准本版规划」只保存本版输入和正式计划。选择设计模型，点「生成候选」才发起设计请求。常规入口默认 `deepseek-flash`，另可选择 Codex。打开可信 `plan-*/order.json` 可重验并使用原审批。需求拆解和排序仍使用 DeepSeek。厂家交叉核对可能访问厂家网站。
3. 桌面和命令行默认不限设计轮数。模型提交有效候选后立即结束。桌面点「本轮后停止」会等当前请求和工具执行结束，保存记录，不再发起下一轮。等待期间当前请求仍可能消耗额度或提交候选。每次执行独立保存，无自动重试或模型切换。
4. 在仓库根目录运行以下命令，指定已批准目录和全新输出目录。需要限制轮数时可追加 `--budget 32` 等正整数。仅设置上限时向模型提供剩余轮数。Codex 单次设计请求超时为 15 分钟，登录检查仍为 20 秒。

```powershell
python -B -m pcp_execution.design --inputs <已批准的plan目录> --out <新目录>
```

命令行追加 `--model gpt-6.2-sol` 可选 Codex。桌面可用 `python -B order_window.py --codex <已批准的order.json>` 预选。Codex 每轮检查 ChatGPT 登录，在独立临时目录中以只读模式生成单次调用的名称和参数字符串。子进程排除 API 密钥，登录不符、额外工具活动、检测到模型回退或初始化失败时停止。保存 `prompt.txt`、原始助手文本 `reply-1.txt` 和结构化响应，不保存账号诊断日志。PCP 主机校验并执行工具，Codex 不直接执行。模型名记录为请求值。

执行前、每轮请求、调用工具及保存首稿时核对规划版本。模型只接收用户原文、已确认需求、批准模块及批次和当前运行的精简工具记录。它可选 `lookup_eda_component`、`crosscheck_component`，取得确定库记录后可选 `submit_design`。每轮最多执行一个函数。只提出重复查询时，前两次在下一轮带回首个重复项的原结果，不重复执行工具，连续第三次停止。新查询会重置计数。非法提交、版本漂移或预算耗尽时停止。没有任意脚本、审批、工程写入权限。

有工具记录后，模型输入中的 `design_progress` 按嘉立创编号汇总已匹配料号，列出必需模块与提交条件。`last_new_match_at` 是最近首次命中新编号的证据序号，从 1 开始，无匹配时为空。`without_new_match` 统计其后未新增编号的工具记录数。连续两条未新增时提示先找出必需缺项，材料齐备时提交。重复命中、候选线索和待执行建议均不增加匹配数。此提示不判定整板是否合格，不改变停止或提交规则。

DeepSeek 设计请求的网络超时为 900 秒。按钮「继续上次」查找当前计划和所选模型下最近有证据的真实运行，仅续跑未完成的任务。命令行可追加 `--resume <旧运行目录>`。复核计划、模型、摘要和证据指纹后，新目录保留旧工具结果，不再请求旧轮次，不加载其他首稿。旧结果为查询时的记录，未重新联网核实。新用量单独统计，`reused` 为继承证据数。续跑轮号从该数加一开始，显式指定的预算包括继承的证据数。全新对照仍点「生成候选」。

因 `TimeoutError`（超时）或 `ConnectionResetError`（连接重置）停止后续跑，会检查末次请求指纹、模型和历史。用原证据恢复重复查询结果，只带回符合只读工具参数格式的未执行建议。获得新的工具结果后，这批临时建议失效。

DeepSeek 保留原生工具调用。设计阶段同一回复提出多项只读查库或交叉核对时，按顺序执行第一项未查过的请求，去重后将其余建议以 `not_executed` 交给模型重新判断。未执行项不算证据，不自动补跑。含提交或未授权操作的混合批次不执行。Codex 的 `codex-status.json` 只记事件类型、模型标识、计数和退出状态。收到消息后若拦截，仍记录此次响应和可用的 Token 数据。

首次设计按批准计划的需求顺序分配 `Q1`、`Q2` 等短编号，模块引用与提交时的可选编号同步更新。工况和测试计划必须各自覆盖全部需求。同一行不能重复引用，跨行可复用。宿主只展开两组的 `requirement_ids`（需求编号），不猜测错号、补项或删重。引用父稿的修订沿用完整编号。

每轮目录保存请求、可安全记录的原始响应、工具证据和指标。使用短编号时，`submission.raw.json` 保留首次有效提交的参数原文，`design.json` 和工具证据使用展开后的完整编号。原本就是完整编号时，`design.json` 仍按原文保存。无效首答保存在响应里，不做人工补全。查看 `binding.json` 和 `summary.json` 确认版本、用量和停止原因。缺失用量为未知。退出码 0 表示已收到结构有效的候选，2 表示未完成。

候选包含工单 ID、器件及关联硬件模块、料号和封装、逐脚网络、设计依据、假设和待验事项。提交检查本轮库记录、脚号脚名、位号、硬件模块覆盖及跨器件网络存在性。厂家待核或冲突须留给独立审核，不证明电气正确或允许交付。离线测试用 `python -B -m unittest discover -s tests -p test_design.py -v`。

### 待审材料完整性（P0）

新首稿与接线修订沿用 `pcp.design.v1`，通过 `submit_design` 提交下列结构化材料。字段定义见 `pcp_execution/design.py` 的 `submission_schema`。旧版六字段候选仍能按原件审核，缺项逐条写入 `submission_issues`，不能据此宣布检查通过。

| 位置 | 必填内容与核对方式 |
| --- | --- |
| `parts[].role`、`pins[].direction` | 每个器件的电路作用和每个物理脚的方向。方向由设计者声明，电气正确性另审。 |
| `parts[].library.evidence` | 从 1 开始的工具证据序号，见 `design_progress.library_evidence`。核对同一库编号、厂家、料号、封装和物理脚号脚名。只读建议和多候选结果不能引用。 |
| `parts[].sources` | 每条含 `url`、`section`（页码字符串）和 `claim`。可引用同件交叉核对匹配的手册引脚页，或知识库独立核实的资料页。仅有目录摘要时填空数组，并用 `blockers` 指明对应位号和原因。 |
| `calculations` | 非空。每条含 `refs`、`condition`、`formula`、数值 `result`、`unit` 和 `basis`。标明数据依据或假设。独立审核不执行模型给出的公式，也不把自报数值作为复算结果。 |
| `states`、`bench` | 都是非空数组，分别以 `requirement_ids` 覆盖全部已确认需求，不能引用其他工单。工况填 `condition` 和 `expected`，实测计划填 `method` 和 `criterion`。计划本身不能证明已实测。 |
| `blockers` | 每条含 `refs` 和 `reason`，新稿按 `kind` 分开填 `manual`（只缺原厂手册）、`bench`（待实测）或 `design`（设计阻塞）。无阻塞时填空数组。计算与阻塞项只能引用本稿位号。 |

缺字段或引用无效时停止原提交，记录 `incomplete_submission` 和以 0 为起点的字段路径，例如 `parts.0.pins.1.direction`。保留原始响应，未生成候选。检查结果见当轮 `metrics.json` 和运行目录的 `summary.json`。桌面审核可查看旧稿缺项及设计阻塞项。完整性检查不证明计算、工况、引脚方向或来源声明符合实际。

## 独立审核与接线修订（P0-6）

点「审核候选」选择当前规划下的 `run-*/design.json`。若同目录有宿主提供的 `parameters.json`，桌面端会核实与原稿的绑定并复算。没有参数时保留接线审核，不能判为设计通过。选择「否」只在本地审核。选择「是」允许原模型根据审核结果最多新增两次请求，查库和提交分别计数，每版重新审核。只缺证据时不发起修订。命令行默认只审核。

```powershell
python -B -m pcp_execution.revision --inputs <已批准目录> --run <首稿运行目录> --out <新审核目录> --repairs 2
```

审核复查计划绑定、需求到模块及位号的映射、库记录、物理脚号脚名和网络。映射仅表示覆盖关系。夜灯识别直接灌电流、PNP 高边和 NMOS 低边驱动，按器件类型及接线推算阈值两侧极性。不能证明绝对照度、等号动作或连续边界。命令行可用 `--cache` 调用 P0-3 独立复核，`--dc` 对受支持的拓扑传入绑定首稿的 P0-4 参数。P0-4 直流修订只允许固定物料和数值下的接线调整，保留原始参数重新计算。控制器修订见下文。检查通过仍不授权工程写入。

每次审核另存 `review-NN.json`。修订请求含父稿和审核指纹、错误、待核位号及提交缺项。有直流结果时，另传失败工况的输入差值、裕量、驱动状态、试算假设及来源条件。桌面按钮只用本地记录。第 52 轮的 18 个工况来自命令行显式传入的 `--dc` 参数。

### 设计审核分级

只有核对正式计划、提交材料、历史器件库记录和直流工况的完整审核 `revision.audit` 可返回 `DESIGN_PASS`（设计通过）。它允许准备原理图评审，仍须单独批准写入。`HOLD` 表示缺证或尚有设计阻塞，`REJECT` 表示程序发现错误。裸电气试算 `review` 和模型计算工具不签发设计通过。报告的 `stages` 分列设计、工程和实物状态，后两项在此阶段始终为未验收、未实测，`release=false`。

| 依据 | 设计阶段处理 |
| --- | --- |
| `manual` | 独立复核的厂家记录。对无法分级或缺少相应计算模型的器件，保留原有严格核对和计算要求。 |
| `verified_pin_table` | 知识库原厂文档中的订货记录、物理脚表与本件库记录匹配。电气条件和待实测限值见直流报告。 |
| `library_rated` | 固定电阻、无极性电容须匹配库身份、封装和两个无极性引脚，标称值可识别，并通过各工况功耗或耐压核算。电阻标称值须与模型一致。工况中改变阻值的传感器不走此路径。直流开路模型不验证电容的滤波性能。 |
| `parameter_reference` | LED、N 沟道 MOS 管、两类比较器和 USB-C 受电端可采用经宿主核实的参数资料。光敏电阻还需逐工况阻值，电位器还需滑动端脚号与资料一致。每个工况实际采用的器件参数都要绑定同一器件，仍要核实库脚、网络与工作裕量。 |
| `pending` | 依据仍不足。未知器件、特殊器件及不支持的拓扑不会因名称或模型声明自动通过。 |

在宿主直流文件的 `sources` 中，可把已核实的第三方资料标为 `kind: "reference"`，填写 HTTPS 网址 `url`、正整数页码 `page`、文件摘要 `sha256`、条件 `condition` 和 `component`。后者精确包含 `manufacturer`、`mpn`、`package`、`lcsc_id`。同样绑定身份的 `datasheet` 也可用于参数核对。引用键由宿主参数三元组提供。程序检查引用格式、身份和已声明的供电范围，不自动鉴定外部资料真伪或复读原文数值。假设和模型自行填写的链接不能作为第三方资料直接通过。

报告的 `component_basis` 标明逐件依据，`manual_pending` 保留原厂证据缺口，`pending` 仅列仍缺器件依据的位号。仅缺手册且全部相关器件已有替代依据的条目、待实测条目进入 `deferred_checks`，实测计划保留在 `bench`。旧稿缺少分类时仅识别明确的单一缺手册说明，混合或不明原因继续列为 `design_blockers`。正确的极性报告本身不阻塞。反接、短路、错脚、额定值超限和证据冲突仍退回，缺少关键参数或不满足来源适用范围仍待核。

每次尝试保存 `revision-NN/parent.json` 和原始回执。模型每次只可选择一个动作。

- `submit_design` 另存有效修订并独立复审。原有物料、数值、位号及模块均须保留。仅改网络名、调整器件顺序或回到历史连接时，按物理脚的连接分组识别为 `no_progress`（无进展）并停止。
- `request_reselection` 报告固定物料和接线调整无法解决的阻塞。必须引用本稿的位号和当前 `errors` 中的有效序号（从 1 开始），给出理由和建议复验条件。以 `needs_reselection`（需重新选型）停止，详情见 `summary.json` 的 `reselection`。系统只核验引用范围，建议的工程判据须另行复算。该动作不会自动换件或生成新稿。
- `request_clarification` 仅用于确需用户澄清或改变要求的情况。以 `needs_clarification`（需澄清）停止，保留问题。预算耗尽或模型异常也会停止。

### 根据退回记录重新选型

命令行入口读取已批准计划、原始候选运行和包含 `needs_reselection` 的审核目录。默认仅离线复核。审核须有绑定父稿的直流参数与逐点结果。程序核对父稿链、原模型回复、工具证据和审核指纹，再按原工况重算。输出目录必须是新目录。

```powershell
python -B -m pcp_execution.reselection --inputs <已批准目录> --run <首稿目录> --audit <审核目录> --out <新目录>
```

`limits.json` 中的 `fixed_input_offset_ceiling_V` 是所有工况中按目标方向取符号、扣除已知偏置误差后的最小输入差。失调上界须严格低于此数，非正时仅降低失调不能保证通过。允许每档电源分别平移参考值时，对同档中需高输出的最小输入差下界与需低输出的最大输入差上界做差并除以二，最严的一组给出 `offset_ceiling_V` 和 `critical_cases`。这是原输入网络的采样必要条件，未改变标定值，也不证明连续边界。原栅压下界见 `original_min_gate_high_V`。

**显式追加 `--profiles <替代件参数文件>` 会连接已配置的独立嘉立创客户端并启动原模型，可能产生费用，默认不限轮数。** 只读查库、交叉核对和试算不授予工程写入权。桌面审核仍在报告选型阻塞时停止。

- 宿主按嘉立创编号提供参数对象。每项含 `component`（完整厂家、料号、封装和库编号）、`value`、`model`（同类直流模型、物理脚角色和带来源参数）、`sources`，可用 `overrides` 按原工况 ID 提供该件的参数覆盖。对应示例见本机 `evidence/p0/reselection-20261218/replay/synthetic-profiles.json`，只用于合成测试。模型无法填入宿主参数或改写原有来源。旧件的工况覆盖不会自动移给新件。
- 仅继承父稿中实际使用的匹配记录，按当前历史重编证据序号。模型重新查库，用 `evaluate_replacements` 一次提供所有被点名位号的完整器件对象。要求新证据、不同编号、相同模块分配，其他位号的物料、取值与逐脚接线冻结。缺参数返回 `missing_parameters`，计算有错误或不支持时不开放提交。可继续选择其他器件，或用 `stop_reselection` 记录阻塞。
- 最近一次试算通过后才开放整板提交。替代件必须与试算一致，整板仍须通过待审材料检查。保留 `parent.json`、`candidate/` 的请求、回执和原始提交，按新设计指纹重新绑定参数并独立生成 `review.json`。查看 `summary.json` 中的停止原因。试算通过不等于厂家证据或工程验收通过。

### 按退回意见调整局部电路

以下命令会请求原模型并计费，默认不限轮数。仅用于已批准的只读设计。起点与重新选型相同，须有绑定真实父稿、原始审核及直流工况的 `needs_reselection` 回执。输出目录必须是新目录。

```powershell
python -B -m pcp_execution.redesign --inputs <已批准目录> --run <首稿目录> --audit <审核目录> --out <新目录>
```

- 模型按退回位号所在模块及上游依赖改线，可调整电位器比例、增减已有同规格的固定电阻和电容。供电接口、范围外器件及有工况覆盖的传感元件不能作为增删模板。已有位号的物料、值和所属模块须保持一致。换件走上一节流程。
- `propose_redesign`（提交改案）每次相对同一父稿提交完整设计和调节值。模型只引用已核实的库序号，未核实的手册须标明。参数和工况由宿主绑定，调节值按假设记录。提交字段、库证或范围不合格时反馈 `INCOMPLETE`（未进入复审），保留在 `trace`。重复同一缺项或无实质进展会停止。
- 每份进入复审的改案单独保存为 `trial-*/`，含原提案、规范化设计、参数和复审报告。原始响应在 `trace/*/response.json`。复审有错时，模型可继续改案或用 `stop_redesign` 说明阻塞。无硬错误仍须检查待核项，`redesign_reviewed` 只表示已复审。
- 只有整板 `checks_passed` 为真且有唯一可测的比较器时，才从同一份设计字节独立生成错脚和交换输入两个副本，分别复审并重新读取原始内容验证恢复。隔离样例通过只验证程序。未提供 `--cache <证据缓存目录>` 时不启动动态器件复验。夜灯方向检查仍缺等号和标定证明，有限工况不能替代连续阈值验收。所有改案保持 `release=false`，不写工程。

### 器件知识库与设计级验收

以下为主仓根目录下的命令。第一条默认只读，显式加 `--fetch` 时按已批准候选中待核的嘉立创编号请求 JLCPCB 公开目录。第二条实际调用原模型并可能计费，另存修订。第三条仅在本地重新验收，输出目录须为新目录。

```powershell
python -B -m pcp_execution.catalog --inputs <批准目录> --run <候选运行目录> --dc <本稿参数>
python -B -m pcp_execution.evidence_revision --inputs <批准目录> --run <父稿运行目录> --dc <父稿参数> --out <新目录>
python -B -m pcp_execution.qualification --inputs <批准目录> --run <修订运行目录> --dc <修订参数> --tolerance 0.01 --trim-tolerance 0.10 --out <新目录>
```

- 目录快照保存在 `v2-evidence/catalog`。按编号、厂家、完整料号与封装复查，读取时重新验证页面哈希和属性表。模型只接收已查到同件的结构化资料。目录测试点与典型值不能作保证上限。目录变化与已有核实记录冲突时停止覆盖。复核来源在 `reviewed/`，`pdf` 校验原文件，`web_extract` 校验本地摘录，后者的摘要不代表整个网页。可引用已核实的资料页和经解析匹配的引脚页。TI 共用编号表同时校验订货行、系列、列出的型号、封装图和物理脚。USB-C 触点计数冲突必须另有核实记录。
- 补证修订可用 `--references` 附资料说明，用 `--lookup` 追加同一计划和模型的已核库回执。只有原始响应以长度截断时，才可用 `--resume <先前修订目录>` 恢复该路径的工具记录。DeepSeek 补证修订使用低推理强度及 98,304 词元输出上限，未设总轮数。模型自行提交完整电路。宿主通过 `bind_profiles` 按完整身份绑定参数，按原始接线复算。试验参数与独立来源均须留档。
- `qualification` 针对高侧固定电阻、接地光敏电阻、反相端独立电位器、开漏输出经无分支电阻串反馈到同相端的拓扑。用两种输出状态的保守边界、偏置和失调核对切换方向。每个工况声明 `illuminance_lx` 和 `direction`（`up` 或 `down`）。光敏来源提供 `r10_ohm` 及 `gamma` 区间。按各板一次标定检查全部端点，推导给定幂律下的静态裕量，再生成同源错脚与输入交换副本并核验恢复。设计审核、静态裕量、端点复算和反例须同时通过才有 `qualified=true`，始终 `release=false`。该路径不证明噪声、温漂或光反馈条件下的实际稳定性。
- 对早先仅因 `parts.N.sources` 失败的完整提交，验收入口会复验工单、原模型回执、历史工具证据、父稿和反馈绑定，重新调用提交校验。截断、错件、缺字段或页码仍无据的提交不能通过。原运行目录保持不变。

本机验收重放直接使用原模型运行目录。依赖本机知识库和同版审批记录。更改 `--out` 可另存结果。

```powershell
$evidence = "evidence/p0/catalog-20261219"
$inputs = "orders/lamp-24-25-20261218/plan-85133995b279433d9247fcd236a0eb34"
python -B -m pcp_execution.qualification --inputs $inputs --run "$evidence/run3/candidate" --dc "$evidence/qualification-parameters.json" --tolerance 0.01 --trim-tolerance 0.10 --out "$evidence/recheck-$([guid]::NewGuid().ToString('N'))"
```

## 微控制器最小系统审核

桌面「审核候选」和下列命令均可读取设计运行目录的 `parameters.json`。原有 `pcp.dc.v1` 仍走直流求解器。`pcp.controller.v1` 适用于单路电源输入、固定输出线性稳压器、外部无源晶体、低有效复位、启动下拉、UART（异步串口）和 SWD（串行调试）的单主控系统。输入可为双线电源或仅受电的 USB-C。暂不覆盖 USB 数据、开关稳压器或多电源时序。

```powershell
python -B -m pcp_execution.controller --inputs <正式计划目录> --run <设计运行目录> --out <新的取证目录>
python -B -m pcp_execution.revision --inputs <正式计划目录> --run <设计运行目录> --dc <参数文件> --out <新的审核目录>
```

第一条显式联网，按不同供应商编号分别取证。只有编号、厂家、料号和封装都匹配才保存目录快照。第二条默认只读审核。省略 `--dc` 时从运行目录读参数。桌面版把参数和同级 `controller-evidence` 目录放在 `design.json` 旁。参数必须由审核方独立提供，禁止将候选自身的网络或模型宣称的计算结果当作通过依据。

### 怎么接入另一块板

从取证生成的 `sources.json` 保留设计指纹、正式计划指纹和来源字典，增加以下内容并另存为 `parameters.json`。可运行的合成例子见 [fixture](../tests/test_controller.py)，本机样例见[双层审核参数](../orders/p5-mcu-2l/v-31282389e4d35c3de993/plan-37ff245875ff428d8de4a4169f7f02c0/run-6f06e17fb86f42f6b2a1b2efd19e8b33/parameters.json)。

- `models` 按位号列出 `code`（供应商编号）、`kind`（器件类型）及 `pins`（物理脚号到功能的完整映射）。按手册和接口约定分配 [ROLES](../pcp_execution/controller.py) 中的功能，未使用的脚写 `nc`。例如接口可以是 `{"code":"C123","kind":"uart","pins":{"1":"rx","2":"tx","3":"gnd"}}`。审核按端点分组核对实际网络，普通电阻、无极性电容、两脚晶体允许翻转。极性电容另核对正极。
- `sources` 按编号提供独立来源。目录快照按字节指纹复验并重新提取阻容额定值、晶体标称值或排针脚数。主控、稳压器、电源入口、有极性器件等需要宿主核对的资料，在来源中填 `reference`，指向同级证据目录中的 `<SHA-256>.json`。文件含完整 `component` 身份、`kind`、`pins`、`url`、`section` 和 `attributes`，数值字段及单位见 `FIELDS`。稳压器另填 `output_type`，电容另填 `technology`（ceramic 或 tantalum），钽电容填正极脚号 `positive`。如附原始手册，`document` 填同目录 `<SHA-256>.pdf` 的指纹。程序验证文件、引用和身份，手册内容由审核方摘录，尚不自动识别任意图纸。
- `conditions` 填输入范围、负载、热阻、环境温度、晶体杂散与允许负载偏差、时钟比、串口目标及允许误差、复位时间常数上限、各旁路电容标称值清单和假设。时钟按单级有效比值及 16 倍过采样整数分频筛查。USB 输入按直接挂在输入端的电容正公差合计筛查，超过 10 µF 留待核算有效电容和浪涌。[德州仪器的 USB-C 说明](https://www.ti.com/document-viewer/lit/html/SSZTB15/important_notice)介绍了兼容传统电源时的风险。此处未仿真瞬态。
- `integration_ids` 仅列出已经分配给整板集成、留待工程阶段验证的需求编号。只有正式计划中完全由集成模块承担的条目会单列，其他未覆盖需求继续阻塞。

明确接错或超限返回 REJECT（退回）。资料不全、输入不支持或存在未解决风险时保留 HOLD（待核）。DESIGN_PASS（设计级通过）仅覆盖声明工况及可支持的功能，实测项和工程项单列，始终 `release=false`。授权修订后，模型能收到实际失败项及计算结果，修订另存复核。默认不调用模型。

### 控制器逐脚去耦、稳压与热核对

下列检查由审核端提供的器件资料启用。没有这些字段的历史工单仍按原规则审核，不据此推断已经做过逐脚检查。参见 [F030 标称输入](../evidence/p5/controller-electrical-20261227/nominal.json)和[压力工况](../evidence/p5/controller-electrical-20261227/stress.json)。

- 在主控资料的 `attributes.pin_bypass_F` 中按物理电源脚列出所需陶瓷电容，例如 `{"5":[1e-8,1e-6]}`。在各电容的 `models` 条目中用 `local_to` 指明目标，如 `U1.5`。每个目标单独匹配，重复容量要有相应数量的器件。另查原有电源网总清单 `bypass_F`。试排将核对指定目标与实际网络、模块、引脚提示是否相符。物理距离仍须在板图中验证。
- 稳压器的 `min_input_F` 启用局部输入输出检查，输出沿用 `min_output_F`。输入和输出各筛选一颗符合指定技术类型的较大电容，分别检查标称值、容差下限及有效容量。电容资料的 `operating` 应有 `min_F` 以及适用的 `max_V`、`min_C`、`max_C`。输出电容和稳压器资料中的 `esr_ohm` 分别为实际与允许的 ESR（等效串联电阻）上下限。并联网络、缺证或工况超出资料覆盖时保留待核。典型曲线不能代替保证下限。此处只筛查必要条件，未验证环路相位裕量或负载瞬态。
- 稳压器压差参数可用 `dropout_at_A` 标明测试电流。负载超过该值时不报告压差余量。`ic_only_W` 与 `rating_C` 记录单器件耗散额定值及对应环境温度。超出该参考条件时须补证实际板的散热或降额能力。没有适用的最大结温可在提供单器件额定条件后将 `max_C` 置空。未知板级热阻用 `theta_C_W: null` 表达，结温显示待核，不套用其他参考板的额定值。

### 控制器自动修订与同工况复审

使用已批准计划下的候选和 `pcp.controller.v1` 参数。命令行示例如下，`$run` 为候选目录，`$plan` 为批准目录，`$out` 必须是新路径。只有明确授权修订时才指定正数预算。

```powershell
python -B -m pcp_execution.revision --inputs $plan --run $run --out $out --stress "$run/stress.json" --profiles $references --repairs 6
```

- 默认读取 `parameters.json`。可选 `--stress` 增加另一组工况，须绑定同一计划、候选及引脚模型。桌面「审核候选」读取候选目录下的 `stress.json`，授权后使用同目录的 `references/`。命令行用 `--profiles` 明确指定备选件资料目录。桌面限两次额外请求，复杂查库可用命令行设置预算。
- 备选件使用宿主核实的手册转录。文件名是内容 SHA-256（哈希值）加 `.json`，格式与 `controller-evidence` 中的手册条目相同。引用原文时同目录提供按摘要命名的 PDF。备选件须另有匹配的查库记录。缺少新件模型时整板计算不完整，仍待核，不能借用旧件参数。
- 原模型根据错误、单器件耗散负余量或压差测试电流不足选择修订。定位到的位号及关联局部电容可调整，在对应模块可增减无源件。未定位到位号的错误只允许改线。换稳压器须保持标称输出，局部电容按用途转绑物理脚。新增无源件用现有器件依据或宿主备选资料，按网络及缺项匹配。仅缺热阻、偏压容量等证据不调用模型。
- 每轮另存 `revision-NN/parent.json`、查库历史、原始响应、完整候选和审核参数。两组报告分别为 `review-NN.json` 和 `stress-review-NN.json`。沿用原工况，模型无权编辑审核参数。重复电路、可修订问题数未减少、需要澄清需求或预算耗尽时停止。复审仅覆盖受支持的单电源控制器，不能批准工程写入。
- [F030 实跑与失败项](../evidence/p5/auto-revision-20261227/report.md) · [同工况回放和反例](../evidence/p5/auto-revision-20261227/verified.json)

### USB-C 输入电容局部换料

仅在获准调用模型生成新候选时运行。适用于唯一待核项为输入电容上限、只有一颗直连陶瓷输入电容的受电板。原运行目录须有审核参数和证据。使用原模型和原器件记录，候选限定在现有物料中已核实耐压、容差和封装的陶瓷电容。没有可用选项时停止。不会更改原稿、原工况或其他器件。

```powershell
python -B -m pcp_execution.input_revision --inputs <正式计划目录> --run <父稿运行目录> --out <同一计划下的新运行目录>
```

原始响应、提交结果、父稿绑定、独立复审各自留档。根据 [USB Type-C 2.0 第 142 页](https://www.usb.org/sites/default/files/USB%20Type-C%20Spec%20R2.0%20-%20August%202019_0.pdf#page=142)，未进入受电连接状态时，以 10 µF 筛查端口直连电容。审核输出直连电容余量、按最高输入电压估计的直连电容充电电荷和稳压后电容总标称值。不能将这些量当作插入电流波形或合规结论。复核实际源、线缆、稳压启动和负载后，另按适用的 [USB-IF 测试说明](https://compliance.usb.org/index.asp?UpdateFile=Electrical)验证。物料生命周期和偏压下实际容量也须单独核查。

## 嘉立创器件库只读查询（P0-1）

普通命令行查询需已有匹配版本的嘉立创专业版服务。优先使用显式指定的 `PCP_EDA_CLI`，其次使用主仓同级的 `PCP-local-settings/eda-profile.txt` 内指定的可信独立运行目录，均未配置时使用 PATH 中的 `lceda-pro`。查询只创建无工程路径的隐藏会话，最后按会话 ID 关闭并核对状态。

独立目录配套使用已有的 `client/lceda-pro.exe`、重定向路径的启动文件和 `editor-profile`。从桌面端指定 `--eda-local <独立目录>` 可显式选择。在启动前检查重定向入口和日志目录可写性，失败不回落到安装版。只有桌面设计入口会按需启动独立服务；只在本次启动且无已有会话时从离线恢复到半离线，再查实际模式。不会切换或关闭既有服务。查询前复核半离线，系统库需联网。单次搜索或详情读取失败时，保留原因供下一轮改查；连续相同故障或连接、开关会话失败时停止。查询失败不产生器件证据，不以本地离线结果代替云端取证。

```powershell
python -B -m pcp_execution.eda_library --keyword 1N4148
python -B -m pcp_execution.eda_library --lcsc-id C329455
python -B -m pcp_execution.eda_library --lcsc-id C85057 --mpn 1N4148 --manufacturer 星海 --package DO-35
```

- 在执行任务中用 `registry.register(library_tool())` 注册 `pcp_execution.eda_library.library_tool`，单独授予 `eda_library_read`。工具名为 `lookup_eda_component`。旧版核对任务及其回放权限保持不变。
- 输入为 `{"keyword":"1N4148"}` 或 `{"properties":{"lcsc_id":"C329455","package":"SOP-8"}}`。属性至少给完整料号 `mpn` 或立创编号 `lcsc_id`，可同时指定厂家 `manufacturer` 和供应商封装 `package`。完整 C 编号走精确查询。料号检索为空时再以关键词检索，所有属性均在本地逐项复核。
- `matched` 返回当前库记录、符号、封装及各子部件的符号引脚，退出码 0。引脚来自库几何信息，尚未与厂家手册或实物核对。工具没有审批和放行能力。
- `ambiguous` 返回多个候选，`no_match` 表示当前查询范围内无匹配。普通检索检查前 20 条。按 C 编号只查到一条缺少库标识的记录时，使用该记录的完整料号复查最多 100 条，仍按原查询条件过滤，核对器件、符号、封装标识及逐脚详情。超出对应范围时标记 `truncated`，不据此认定唯一。无法确定唯一性、缺字段或详情不一致时返回 `incomplete`。以上状态及 `session_failed` 均退出 1，参数错误退出 2。
- 精确属性检索时，残缺记录只有在已知字段与筛选条件明确冲突时才排除。模糊关键词、无法排除的残缺记录和截断结果仍不能判定唯一。仅按 C 编号或带编号的组合查询只剩一条身份完整但库信息残缺的记录时，在同一空白会话内用返回的完整料号补查一次。按原始条件筛选，核对厂家、料号、编号、封装以及器件、符号和封装的唯一标识，再读取详情与引脚。无法确认同件时保留待核，见 `unconfirmed_supplier_record`。
- 设计运行按同一查询处理 `{"keyword":"c123"}`、`{"keyword":"C123"}` 和 `{"properties":{"lcsc_id":"C123"}}`。批次、历史和续跑共用此规则，保留原始参数与证据指纹。增加厂家、封装或料号条件时独立检索。复用旧的待核结果不会把它升级为已匹配。厂家手册交叉核对仍独立执行。
- `session_failed` 包含阶段和错误原因。仅遇到库冷启动 `DOCUMENT_NOT_READY` 时最多重试两次。若打开超时且未取得会话 ID，或关闭未确认，检查客户端会话列表，避免影响其他工程。
- 离线测试可用 `python -B -m unittest discover -s tests -p test_eda_library.py -v`。本机实测记录见 `evidence/p0-1/`，该目录按仓库约定不纳入 Git。

## 厂家手册与器件库交叉核对（P0-2）

用立创编号重新查询唯一库记录，然后核对预期厂家、完整订货号、封装及每个物理脚号。需要与 P0-1 相同的客户端环境和 V2 的 PyMuPDF 依赖。

```powershell
python -B -m pcp_execution.component_check --lcsc-id C81488 --manufacturer Nexperia --mpn "2N7002P,215" --package SOT-23-3 --cache evidence/p0-2 --offline
```

- 在可信宿主端从 `pcp_execution.component_check` 导入 `crosscheck_tool`，执行 `registry.register(crosscheck_tool("v2-evidence"))`。工具名为 `crosscheck_component`，模型仅可传入 `lcsc_id`、`manufacturer`、`mpn` 和 `package` 四个必填字段。任务需具备 `eda_library_read`、`discover`、`read`、`verify` 权限，联网还需 `fetch`。工具不会修改现有 V2 任务的权限。
- 默认缓存根目录为 `v2-evidence`。厂家 PDF 沿用 V2 的 `cache/`、来源限制、文件哈希和 24 小时有效期。安世带逗号和三位订货后缀的型号额外查询厂家 OPN 表，核对完整订货号、基础型号和封装，表格快照按 SHA-256 存入 `opn/`，有效期同为 24 小时。缺表不能靠截去后缀通过。离线模式 `offline=True` 或 `--offline` 仅禁止厂家取证联网，仍实查当前嘉立创库。过期后须重新取证。
- `matched` 表示本次四项均匹配，退出码 0。报告含库版本、器件及符号和封装标识、原始脚表、厂家网址、PDF 哈希、订货行与引脚页码、逐脚差异，以及适用时的 OPN 行和快照哈希。封装核对覆盖供应商封装名、关联封装名前缀及脚数，未验证焊盘几何或实物。
- `mismatch` 表示有冲突，`unverified` 表示资料缺失、查询失败、未支持或缩写无法确认，均退出 1。参数错误退出 2。工具按物理脚号比较，重复、缺脚、多脚和已知脚名互换均拦截。无法唯一解释的脚名保留待核。所有结果均为 `release=false`，不授予整板放行或写入权限。
- 本机验收使用 `evidence/p0-2/` 中的 V2 手册缓存和安世官网 OPN 表网页取证快照（`source=web_text`），另存原文行。Python 直连超时，自动下载与页面解析路径仅有模拟测试。缓存和索引由宿主管理，哈希核验无法防止整套本地证据被替换。
- 运行 `python -B -m unittest discover -s tests -p test_component_check.py -v` 可离线验证本模块。实际输出见 `evidence/p0-2/PCP-P0-2.json`、同名截图及各场景记录。回放中的换脚仅改动响应副本。

## 整板审核中的动态器件证据（P0-3）

在 `pcp.design.v1` 的器件对象上填写 `lcsc_id`、`manufacturer`、`mpn`、`package`，保留 `ref` 和各脚的 `number`、`name`、`net`。宿主指定可信缓存根目录并启用只读查询。审核端先重算获批规划，再从当前设计提取参数调用 `crosscheck_component`。每次实查嘉立创库，从缓存重新核对手册与适用的订货表，最后按物理脚号核对设计中的脚名。候选自报的来源和结论不参与判定。

下例假设输入文件在当前目录，嘉立创客户端已启动，厂家证据已由 P0-2 取得且有效。两次输出均须使用新文件名。

```powershell
$inputs = @('--order','order.json','--requirements','requirements.json',
    '--candidate','candidate.json','--current-review','current_review.json',
    '--approval','approval.json','--plan','plan.json','--design','design.json',
    '--cache','v2-evidence')
python -B -m pcp_execution.review @inputs --out first-review.json
python -B -m pcp_execution.review @inputs --evidence first-review.json --out replay-review.json
```

- 首次报告的 `component_evidence` 按位号保存取证时间、工单来源、正式规划、设计原始字节及器件指纹、完整单件核对结果和记录哈希。复验要求动态位号集合相同，逐件检查绑定和 24 小时时限，并用本次独立取证结果复算记录。设计文件重新排版也会改变绑定。换版后省略 `--evidence` 重新取证。哈希不能防御可信宿主和全部本地资料同时被替换。
- Python 入口 `review(..., cache=目录, evidence=上次报告["component_evidence"])` 接收记录映射。已有 `pcp_execution.agent --circuit` 可同时加 `--cache` 和 `--evidence` 指定复验来源，设计原文及证据指纹也纳入恢复校验。该 Agent 命令会调用模型，单独运行 `pcp_execution.review` 即可无模型复验。
- 未声明 `lcsc_id` 的器件沿用原静态表逻辑。声明后不回退到静态表。未启用缓存、资料缺失、查询失败时留待核对。证据冲突、错误脚名或封装、旧版和跨位号记录会触发 `REJECT`。单件匹配不代表网络和电气条件正确。整板只返回 `HOLD` 或 `REJECT`，退出码均为 1，输入或审批门禁失败为 2。
- 用 `python -B -m unittest discover -s tests -p test_component_evidence.py -v` 运行离线测试。本机实测见 `evidence/p0-3/`，原始取证与复验分别为 `fresh.json` 和 `recheck.json`。

## 通用直流计算（P0-4）

沿用上节的审批输入，给 `pcp_execution.review` 或 `pcp_execution.agent --circuit` 加 `--dc parameters.json`。不使用动态器件复验时省略 `--cache` 和 `--evidence`。Python 入口为 `review(..., dc=参数对象)` 或 `CircuitTask(project, dc=参数对象)`。注册工具 `calculate_circuit({"target":"current_design"})` 返回检查项的最小裕量、峰值供电电流、失败工况数、缺证工况和报告指纹。模型不能指定参数文件、计算结果或放行状态。参数指纹纳入任务恢复校验。

### 逐板标定与防闪烁预算

下列命令实际请求 DeepSeek 并计费。工单目录中须有唯一的 `requirements.json` 或 `requirements-*.json`。每次另存请求、原始响应、工具记录与用量，电路审核默认不限轮数。原稿与参数只读。

```powershell
python -B -m pcp_execution.agent --circuit --inputs <已批准目录> --design <设计文件> --dc <本稿参数文件> --out <审核目录>
```

- 直流审核返回 HOLD 且含电位器时，模型可调用 `screen_calibration`。模型给出相对偏差 `tolerance` 和依据 `basis`，仅作灵敏度假设。PCP 从比较器输入沿电阻网络找到固定电阻，排除工况覆盖阻值的器件、供电轨另一侧和输出负载。遍历各电阻独立的正负偏差组合，对每组求全部工况共用的调节区间。在区间中点固定一次，再独立复算该组全部工况。无可用区间时 `trimmed_failed` 为 `null`，不能按零错误处理。限单个空载电位器、两种输出目标、各工况共用原设定。超过 65,536 个组合与工况的乘积时返回不支持，不截断抽样。
- `screen_stability` 只读取刚才的试算。全部组合调节后均通过时，汇总共用区间、最差组合和最小极性裕量 M。假设对称迟滞全宽 H、输入端峰值扰动 N，避免扰动横跨两个阈值需要 H > 2N，保住两端动作需要 H/2 + N < M。因此必须有 N < M/2。该条件只用于估算剩余预算。未计入的偏置、漂移等误差会占用裕量，程序不据此推定电路已有迟滞或稳定无闪烁。
- 两项工具保留原审核状态和缺证项。`record_review` 只能记录上一工具的状态。工况、器件、实物证据和批准版本均不变。每步的 `evidence.json` 可通过 `pcp_execution.agent_runtime.restore` 按同版输入离线重算。

提供 `--dc` 时，审核在复核获批规划、读取引脚后按参数表计算，不取候选的文字公式、自报结果和状态。未提供时保留历史样板的审核和回放。两条路径都没有放行权。参数表由宿主独立提供，不能从模型回答直接复制。可运行示例见 `tests/test_dc.py` 中的 `fixture()` 和本机 `evidence/p0-4/synthetic-parameters.json`。

### 参数表 pcp.dc.v1

- `schema` 为 `pcp.dc.v1`，`design` 为 `pcp_requirements.order.fingerprint(设计对象)`。改名、换件、重排或改线后需重新核对并绑定。原始文件哈希另见审核报告。
- `sources` 按来源 ID 记录 `kind` 和非空的 `condition`。假设用 `assumption`，手册用 `datasheet`，还需 HTTPS 的 `url`、正整数 `page` 和文件 `sha256`。程序检查引用和格式，未自动核实原文数值或适用条件。器件引脚证据仍走 P0-3。
- `models` 按位号给出 `kind`、角色到物理脚号字符串的 `pins`、可选的独立悬空脚号数组 `nc`、完整 `params`。网络只从设计里的物理脚号取得。每个参数用三元组，例如 `"resistance":[220,"ohm","bench"]`。字段及单位见 `pcp_execution/dc.py` 的 `ROLES`、`UNITS`。电压相对于电源回线，电流用 A、功率用 W。变阻器的滑动端与 b 端同网，提供有效阻值。
- `cases` 为非空工况列表。每项填写唯一的 `id` 和来源 ID `source`，有比较器时必须给布尔值 `expect_high`。可用 `overrides` 按位号和参数名覆盖三元组，逐点给出供电、传感电阻、容差或压降组合。每个工况都从基础参数重新开始。
- 报告 `dc.inputs` 保留全部输入，`dc.rows` 记录节点电压、输入差值、驱动电平、各项裕量、功耗及问题。缺来源、错单位、旧版、浮空矩阵或不支持的拓扑返回 `unsupported`，接线冲突或工况越界列入 `errors`。保留已有器件错误，整板始终为 HOLD 或 REJECT。

### 比较器输入误差与供电条件

两类比较器均可在基础参数中填写 `input_bias_max`（每个工作输入脚的偏置电流绝对上界，单位 A），再按工况覆盖。它和 `offset_max` 各自引用的来源需声明 `supply_range_V`，以两个数给出闭区间，单位 V。不同适用条件应分开引用。程序按每个工况最终生效的电压和来源核对范围，不从条件文本推断数值。假设仍按假设记录。

- 按实际电阻网络求两个输入的电压响应，含输入间耦合和电位器滑动端的等效电阻。允许两脚电流方向独立变化。`bias_error_V` 是差分偏移上界，`input_error_V` 再加上失调上界。极性裕量和选型失调上限均预留偏置误差，落入总误差区间或恰在边界时输出不确定。共模范围按两脚各自的最坏偏移检查。节点标称电压、电源电流和功耗仍按输入空载计算。
- 缺偏置参数、缺适用电压范围或电压超范围时保留条件试算。审核报告的 `dc_pending` 按参数、来源和电压列出受影响的工况，计算工具与修订反馈的 `dc.pending` 同步返回。未补齐前不能通过独立审核或替代件筛选。只有缺证时不发起接线修订。旧参数仍能回放，不能据此证明低压性能、动态稳定性或标定结果。

### 计算边界

支持单电源、电阻网络、直流开路电容、一个工作中的比较通道和一条 LED 支路。限流电阻可以在 LED 之前或之后。推挽比较器可直驱低侧 N 沟道 MOS 管，或经串阻加下拉驱动。电阻网络用节点方程求解。每个工况都检查两态驱动及假设导通时的负载上界。固定正向压降下，`on_A` 按给定导通电阻算，`limit_A` 按零导通电阻算。驱动不足时，导通电阻假设仍待验证。

- `usb_c_sink`（USB-C 受电端）使用 `VBUS`、`GND`、`EH` 三组物理脚号数组和独立的 `CC1`、`CC2` 脚号。支持电源脚同网、地和屏蔽脚同网、两个配置脚各自经一只电阻接地。按外部配置脚电压不超过板上电源电压筛查下拉功耗，不计入板上供电电流，不模拟插入或协商。
- `potentiometer`（三端电位器）的 a、b 接两条电源轨，滑动端 wiper 接比较输入，允许并联滤波电容。无负载分压为 `Vb + (Va - Vb) × fraction`，`fraction` 从 b 端起算，范围 0 到 1，单位填 `"1"`。
- `dual_open_collector`（双路开集电极比较器）以物理脚号区分工作通道的 `IN+`、`IN-`、`OUT` 和备用通道的 `IN+2`、`IN-2`、`OUT2`。支持备用输入分接两条电源轨、输出独立悬空。工作输出经单只或并联电阻上拉并直接接低侧开关栅极。用合计漏电上界 `leakage_max`（A）替代推挽参数 `high_drop`，栅压下界按电源电压减漏电与等效上拉电阻的乘积计算。灌电流按满电源压降和等效阻值筛查，各支路分别核算电阻功耗。
- 该开集电极路径的 `command_high` 表示按输入差与已提供的输入误差上界推算的比较指令，`led_on` 表示模型可判定的灯状态。无法判定时填 `null`。某个高电平驱动判据不满足时，仍可单独判断低电平关断。无直流参数时，审核只基于接线条件推算方向，重名双通道的信号配对是假设。

离线复算示例见 `evidence/p0/dc-20261218/replay.py`。也可用上文 `pcp_execution.revision` 命令对第 52 轮原稿传入该目录的 `parameters.json`，省略 `--repairs`。参数只绑定该版设计，光敏曲线与校准值为试算条件。

未覆盖反馈、多电源、瞬态、迟滞、温漂、全部容差组合或连续边界证明。计算工况和目标来自宿主，本轮未自动从需求或手册提取。单测命令为 `python -B -m unittest discover -s tests -p test_dc.py -v`。本机 `evidence/p0-4/` 下的 `parameters.json` 对应 P0-3 的 `design.json`，`cli.json` 为该原始文件的实际审核报告。
