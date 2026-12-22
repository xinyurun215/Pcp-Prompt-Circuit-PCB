# PCP 样板车间 · 从自然语言需求到电路设计

PCP（Prompt Circuit PCB）是一个面向电路板设计的 Windows 工作台。你用自然语言描述目标，PCP 整理需求、标出待确认的问题，并按模块依赖生成计划。计划获批后，模型可以查询嘉立创器件库、选择器件、提交逐脚接线方案。PCP 再根据资料核对引脚、复算电路并检查工程约束。

## 当前进展

以 USB 5 V 供电的光敏夜灯为例，无论光线变亮还是变暗，环境照度不高于 24 lx（勒克斯）时灯应稳定亮，不低于 25 lx 时应稳定灭。两者之间允许亮或灭，照度稳定时不得反复闪烁。

| 阶段 | 已验证的范围 |
| --- | --- |
| [P0 自主电路设计](docs/execution.md#器件知识库与设计级验收) | DeepSeek 修订的夜灯方案含 16 个器件、58 个物理引脚。在声明的工况和误差假设下通过设计审核，错脚和比较器输入对调均被拦截。实物表现待测。 |
| [P1 工程约束](docs/execution.md#p1-工程约束) | 根据器件手册、板厂规则和机械提案整理出 12 条硬约束、1 项软目标。硬约束用于淘汰违规方案，软目标用于比较可行方案。 |
| [P1 真实模型核对](docs/execution.md#p1-真实模型交叉核对) | DeepSeek 前三次实跑均有分歧。改进工具说明并补齐图纸尺寸线后，第四次的 13 条约束、7 组模拟候选判定、排序和 5 组对照检查均与程序复算一致。 |

**双层夜灯已通过 [P4 布局布线联合优化验收](docs/execution.md#p4-布局布线联合优化)。** PCP 调用 DeepSeek 比较局部重布和调整 R10 的方案，在 [P3](docs/execution.md#p3-自主分级布线) 独立副本上将光敏线从 38.282 mm 缩至 27.455 mm，总线长减少 4.353 mm。保存重开后原生规则检查与飞线均为 0，独立铜层核对和断铜反例通过。高阻反馈中间线增长 6.475 mm，噪声与漏电影响待实测。未生产放行。

[研发进度与验收记录](agent.md) · [夜灯约束示例](examples/lamp_constraints.json) · [执行层说明](docs/execution.md)

## 快速开始

建议用 Python 3.11 或更高版本，在仓库根目录安装依赖并运行 P1 离线测试。测试无需模型密钥或嘉立创客户端。

```powershell
python -m pip install -r requirements-agent.txt
python -B -m unittest discover -s tests -p test_constraints.py -v
```

测试覆盖单位换算、边界值、冲突和缺证、候选排序，以及模型提交与程序结果的比对。真实工单、资料快照和模型回执保存在本机，未随仓库发布。执行层文档中引用这些文件的复跑命令需要对应的本地资料。

## Windows 需求与排序工作台

用安装了 Tk 和 pywin32 的 Python 3.10+ 运行 `python -B manual_deepseek.py` 或双击 `PCP.cmd`。
首次用 `python -B manual_deepseek.py --gui` 在当前 Windows 用户下保存加密密钥。
工作台优先读取进程变量 `PCP_DEEPSEEK_TEST_KEY`，否则读取仓库同级 PCP-local-settings 中的密文。
启动、保存及打开工单不联网。点击提交后会向 DeepSeek 发送工单及相关候选，每次最多四次请求，
涵盖需求生成、同模型单独复核、规划及按需局部补全。提交并排序只生成草案。
具备独立复核标注后可点「审阅规划」，人工批准后选择设计模型，再点「生成候选」。默认使用 DeepSeek，也可选通过 ChatGPT 登录的 Codex。设计阶段默认不限轮数，可手动停止，命令行可用 `--budget` 设置上限。真实设计需要嘉立创专业版，模型调用可能产生费用。详见[设计入口与验收范围](docs/execution.md#自主电路设计候选p0-5)。
桌面端在保存需求报告前核对全部需求。复核完整、无发现且无待答问题时，`handoff.ready` 表示可交给规划层。
排序草案绑定该版需求报告。旧报告不会自动放行，正式执行仍需当前独立审核标注和方案许可。
本机工单与报告保存在 orders 中，工作台可打开旧目录的 order.json。
纯本地验证可运行 `python -B verify_key.py` 和 `python -B verify_window.py`，界面截图另需 Pillow。

[模型接入](docs/model-adapter.md) · [依赖排序](docs/planning.md)

## 只读设计审核与器件取证

在仓库根目录执行。依赖清单见 [requirements-agent.txt](requirements-agent.txt)。真实调用使用本机 Windows 工作台的 DeepSeek 加密配置，每轮只允许一次工具调用，按模型实际用量计费。结果保存在忽略目录 `v2-evidence/`。

```powershell
python -B -X utf8 verify_agent.py
python -B -X utf8 verify_v2.py
python -B -X utf8 negative_v2.py
```

以上命令只使用离线样例。以下命令分别对指定器件执行厂家 PDF 预检和真实取证、离线复核本地记录。

```powershell
python -B -X utf8 run_v2.py --part 2N7002P Nexperia SOT23 --preflight
python -B -X utf8 audit_v2.py
```

- `--case pending` 对两颗 Nexperia 和两颗 ST 器件开启预检，通过订货号与封装检查后才请求模型。该选项会重新检查四颗器件。只有一份目标资料时可用 `--part`。
- `documented` 表示已从手册提取并复核引脚。带候选时返回 `pin_match` 或 `pin_mismatch`。未核实资料保留为待查，所有结果均不授权生产。手册解析限受支持的厂家及表格版式。缓存有效期 24 小时。
- `python -m pcp_execution.agent --help` 查看已审批规划与候选的本地引脚表核对及夜灯电路计算入口。`examples/agent_pins.json` 仅用于演示，特意包含错误的 U2 脚位。测试中的审批为离线模拟，不提供实际放行权限。
- `verify_live.py --inputs <输入目录> --design <原候选> --run <V1记录目录>` 重放历史 U2 验收。V2 的 `audit_v2.py` 支持 `--evidence <运行和缓存目录> --design <原候选>`，校验记录时需保留原候选与有效缓存。

## 需求层

`pcp_requirements` 模块将用户目标和补充材料转换为经过校验的需求树，判断是否可以交给规划层。该模块可单独运行，仅依赖 Python 标准库。

### 离线示例与命令行入口

从本目录运行下列命令，可重现 11 个离线用例。脚本为每个用例调用公开 CLI，并保存原始 stdout、stderr、退出码、候选提议、独立语义标注和最终需求树。

```sh
python3 -B -m unittest discover -s tests -v
python3 -B run_examples.py --out results
```

运行上述示例后，也可以直接调用用户入口。以下提议与标注文件由示例命令生成；工单 ID、原话和补充材料需与两个文件的输入指纹相符。输出路径应该不存在。

```sh
python3 -B -m pcp_requirements --order-id hold \
  --goal '按住按钮时灯亮，松开按钮时灯灭。' \
  --supplement 'visibility=如果可行，希望从正面能看见指示灯。' \
  --proposal results/clear_hold/proposal.json \
  --review results/clear_hold/review.json \
  --out hold-requirements.json
```

`--goal-file` 可代替 `--goal` 传入 UTF-8 段落（保留原始换行）；可重复提供 `--supplement ID=文本`。没有 `--review` 时仍输出结构有效的树，语义状态为 `unreviewed`，暂不交接。退出码 `0` 表示需求就绪，`1` 表示需补充信息、处理冲突、补做语义审查或修正语义，`2` 表示结构/版本/文件无效。正确报告“有冲突”可以通过语义校验，但据信息充足度仍不可交接。

### 需求报告与校验范围

- 用户原话与补充材料组成带版本指纹的 `work_order`；所有来源通过稳定来源键和 Unicode 字符范围 `[start,end)` 引用原文。完整引文只能证明文本存在，语义能否支持要求由独立语义校验裁定。
- `root_id` 与 `nodes[].parent_id` 构成一棵树；分组标签仅用于阅读，不表达要求。节点 ID 根据工单 ID 与受控节点键生成，调整分组名称或节点顺序不改变 ID。同版需求按完整来源证据及独立核实的行为唯一匹配，审核方可用 alternatives 提供完整等价表述。
- 叶子区分 `hard` 和 `preference`，验收项以 `given / when / then` 记录前提、动作和可观察结果。`explicit` 表示明示，`inferred` 表示待确认推导，后者在输出标明 `pending_confirmation`。对于会影响功能或验收的未知条件，输出 `classification=unknown` 的澄清条目；硬性推导必须关联一个待确认的问题。有冲突时记录相关叶子及原话来源，调用者通过请求补充信息解决冲突，系统不自行选边。
- `structure.py` 独立校验根、父子关系、重复、环、不可达、叶子来源、验收结构、问题/冲突链接等。结构齐全只说明报告可读；同一句真实引文可能被错误用来支持一个额外要求。
- `review.py` 按工单版本，把候选叶子和未决项与独立标注比对，检测漏项、添加、矛盾漏报、错误的优先级、验收结论或来源。当前采用可信审核员写出的规范表达进行保守比较，不能识别任意等义改写。审核标注由调用者在提议接口之外提供，且必须绑定同一版输入。`handoff.ready` 只在有明示硬要求、结构和语义皆通过、且没有阻塞问题时成立。
- `Producer.propose(order)` 为可注入接口。`OfflineFixture` 读取本地预制提议。示例工单、手工审核标签和预制提议分别在 `examples/cases.json`、`examples/review_labels.json` 和 `examples/proposals.py`。审核标签独立于候选树。

运行示例后，从 `results/summary.json` 读取逐案例结论。每个案例目录也会生成原始输出、退出码、候选树和审核标注。

### 用本机 Codex 运行需求层

```powershell
python -X utf8 -B -m pcp_requirements --order-id my-board --goal-file goal.txt --codex-sol --evidence my-board-evidence --out my-board-requirements.json
```

`--codex-sol` 固定请求 `gpt-6.2-sol` 和 `high` 推理强度。生成端只收到工单原文和已确认补充。语义审核先在独立会话从原文提取条件，再在另一会话进行原文与候选的双向核对。审核覆盖或引用支持有缺口、模型调用失败、存在待澄清问题时，`handoff.ready` 为 `false`。审核发现的具体问题在 `validation.semantic.findings` 中读取。

`--proposal candidate.json --codex-audit` 可向真实审核入口注入候选树，用来单独测试门禁。实时调用要求提供一个新 `--evidence` 目录，保存阶段输入、原始输出、耗时、可获得的用量及最终工单结果。离线回归使用 `--proposal` 与 `--review`。
