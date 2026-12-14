# PCP 第三层：执行控制器

入口 `pcp_execution.service.execute` 接收当前工单、正式需求报告、方案候选、独立审核、审批和正式计划。启动及恢复前会重算规划并比对计划指纹；只有同版且可执行的计划才能启动。没有审批、草案仅可排序、或计划有改动时，不会调用任务。

执行器只接收模块 ID。控制器按依赖等待上游成功，记录已启动任务，并在启动前写入检查点。异常或中断导致结果未知时，不自动重跑。检查点限单进程、单写入者；校验和可检测损坏，不能防止本地整套旧快照被替换。

可为幂等文件任务传入独立的 `verify`。执行器自报成功后仍需验产物；恢复时会复核已成功的产物，重新执行明确失败或产物无效的任务，并使相关下游的旧结果失效。不要给带不可重复副作用的任务启用这种恢复模式。

- `python -B -m unittest discover -s tests -p test_execution.py -v` 验证门禁、依赖、失败和恢复。
- `python -B -m examples.execution_fixture demo` 生成离线演示输入；`python -B -m pcp_execution --help` 查看 CLI。CLI 使用假执行器，只演示控制流，不驱动 EDA。
- `pcp_execution.lamp` 是光敏夜灯的软件阈值示例：实际写入规格和检查结果，但只验证软件规则。它不选器件、不生成原理图，也不验证照度精度。
- 桌面工作台仍止于需求与规划。ALS-01、NL-01 的 EDA 执行、器件和引脚映射、布局布线及工程核验保留在隔离样板中，未接入通用产品流程。

## 嘉立创器件库只读查询（P0-1）

在已启动且版本匹配的嘉立创 EDA 专业版上运行。默认调用 PATH 中的 `lceda-pro`，也可以由本机管理员或用户把 `PCP_EDA_CLI` 指向可信的客户端可执行文件。查询不切换客户端模式，不启动或关闭已有服务。每次只创建一个不带工程路径的隐藏会话，最后按返回的会话 ID 关闭并核对状态。

```powershell
python -B -m pcp_execution.eda_library --keyword 1N4148
python -B -m pcp_execution.eda_library --lcsc-id C329455
python -B -m pcp_execution.eda_library --lcsc-id C85057 --mpn 1N4148 --manufacturer 星海 --package DO-35
```

- 在执行任务中用 `registry.register(library_tool())` 注册 `pcp_execution.eda_library.library_tool`，单独授予 `eda_library_read`。工具名为 `lookup_eda_component`。旧版核对任务及其回放权限保持不变。
- 输入为 `{"keyword":"1N4148"}` 或 `{"properties":{"lcsc_id":"C329455","package":"SOP-8"}}`。属性至少给完整料号 `mpn` 或立创编号 `lcsc_id`，可同时指定厂家 `manufacturer` 和供应商封装 `package`。完整 C 编号走精确查询。料号检索为空时再以关键词检索，所有属性均在本地逐项复核。
- `matched` 返回当前库记录、符号、封装及各子部件的符号引脚，退出码 0。引脚来自库几何信息，尚未与厂家手册或实物核对。工具没有审批和放行能力。
- `ambiguous` 返回多个候选，`no_match` 表示当前查询范围内无匹配。只展示前 20 条检索结果中的有效候选。超出范围时标记 `truncated`，无法确定唯一性、缺字段或详情不一致时返回 `incomplete`，可用候选 C 编号继续查。以上状态及 `session_failed` 均退出 1，参数错误退出 2。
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

沿用上节的审批输入，给 `pcp_execution.review` 或 `pcp_execution.agent --circuit` 加 `--dc parameters.json`。不使用动态器件复验时省略 `--cache` 和 `--evidence`。Python 入口为 `review(..., dc=参数对象)` 或 `CircuitTask(project, dc=参数对象)`。已有注册工具只接受 `calculate_circuit({"target":"current_design"})`，返回检查项的最小裕量、峰值供电电流、失败工况数和报告指纹。模型不能指定参数文件、计算结果或放行状态。参数指纹纳入任务恢复校验。

提供 `--dc` 时，审核在复核获批规划、读取引脚后按参数表计算，不取候选的文字公式、自报结果和状态。未提供时保留历史样板的审核和回放。两条路径都没有放行权。参数表由宿主独立提供，不能从模型回答直接复制。可运行示例见 `tests/test_dc.py` 中的 `fixture()` 和本机 `evidence/p0-4/synthetic-parameters.json`。

### 参数表 pcp.dc.v1

- `schema` 为 `pcp.dc.v1`，`design` 为 `pcp_requirements.order.fingerprint(设计对象)`。改名、换件、重排或改线后需重新核对并绑定。原始文件哈希另见审核报告。
- `sources` 按来源 ID 记录 `kind` 和非空的 `condition`。假设用 `assumption`，手册用 `datasheet`，还需 HTTPS 的 `url`、正整数 `page` 和文件 `sha256`。程序检查引用和格式，未自动核实原文数值或适用条件。器件引脚证据仍走 P0-3。
- `models` 按位号给出 `kind`、角色到物理脚号字符串的 `pins`、可选的独立悬空脚号数组 `nc`、完整 `params`。网络只从设计里的物理脚号取得。每个参数用三元组，例如 `"resistance":[220,"ohm","bench"]`。字段及单位见 `pcp_execution/dc.py` 的 `ROLES`、`UNITS`。电压相对于电源回线，电流用 A、功率用 W。变阻器的滑动端与 b 端同网，提供有效阻值。
- `cases` 为非空工况列表。每项填写唯一的 `id` 和来源 ID `source`，有比较器时必须给布尔值 `expect_high`。可用 `overrides` 按位号和参数名覆盖三元组，逐点给出供电、传感电阻、容差或压降组合。每个工况都从基础参数重新开始。
- 报告 `dc.inputs` 保留全部输入，`dc.rows` 记录节点电压、输入差值、驱动电平、各项裕量、功耗及问题。极性裕量按期望方向扣除失调上界，等于零或落入失调区间时不能判定状态。缺来源、错单位、旧版、浮空矩阵或不支持的拓扑返回 `unsupported`，接线冲突或工况越界列入 `errors`。保留已有器件错误，整板始终为 HOLD 或 REJECT。

### 计算边界

支持一个直流电源、电阻网络、直流开路电容、单个推挽比较级和一条带高侧限流电阻的 LED 支路。可选低侧 N 沟道 MOS 管，栅极直接驱动或经串阻加下拉。电阻网络用节点方程求解。栅极高电平按最小输出高电平和分压计算，驱动电流上界按满电源计算。每个工况均检查高低两态驱动及假设导通时的负载上界，不能将其视为当时实测电流。固定正向压降下，`on_A` 按给定导通电阻算，`limit_A` 按零导通电阻算。功耗和总电流按保守上界筛查。驱动不足时，导通电阻假设仍待验证。

未覆盖反馈、多电源、瞬态、迟滞、温漂、全部容差组合或连续边界证明。计算工况和目标来自宿主，本轮未自动从需求或手册提取。单测命令为 `python -B -m unittest discover -s tests -p test_dc.py -v`。本机 `evidence/p0-4/` 下的 `parameters.json` 对应 P0-3 的 `design.json`，`cli.json` 为该原始文件的实际审核报告。
