# PCP (Prompt Circuit PCB)

面向 PCB 设计的 Agent 执行框架：模型做决策，程序做几何计算、校验和回读。

<img alt="Python: 3.11+" src="https://img.shields.io/badge/Python-3.11%2B-3776AB"> <img alt="平台: Windows" src="https://img.shields.io/badge/%E5%B9%B3%E5%8F%B0-Windows-0078D4"> <img alt="EDA: 嘉立创EDA专业版" src="https://img.shields.io/badge/EDA-%E5%98%89%E7%AB%8B%E5%88%9BEDA%E4%B8%93%E4%B8%9A%E7%89%88-0A66FF"> <img alt="模型: DeepSeek" src="https://img.shields.io/badge/%E6%A8%A1%E5%9E%8B-DeepSeek-4D6BFE"> <img alt="赛道: AI Agent" src="https://img.shields.io/badge/%E8%B5%9B%E9%81%93-AI%20Agent-8A2BE2"> <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/License-MIT-green"></a>

## 目录
[当前成果](#当前成果) · [P6 跨模型盲测](#p6-跨模型盲测) · [架构](#架构) · [快速开始](#快速开始) · [模块](#模块) · [文档](#文档) · [路线图](#路线图)

## 当前成果

**P5 双层与四层控制板**　两块 STM32F072CBT6 样板在嘉立创 EDA（电子设计自动化）专业版中保存重开后，原生设计规则检查均为 0 项违规、0 条飞线，独立铜连通核对通过。四层板走线限于顶层和底层，两内层均为地平面。USB 通信、实际阻抗和温升仍待实测。详见[双层与四层电气对照](docs/execution.md#p5-双层与四层电气对照)。

**P4 双层光敏夜灯**　USB 5 V 供电，16 个器件、58 个物理引脚。

| 指标 | 结果 |
| :-- | :-- |
| 保存重开后原生规则检查、飞线 | 0、0 |
| 联合优化后总线长 | 161.304 → 156.952 mm |
| 光敏线长 | 38.282 → 27.455 mm |
| 代价 | 高阻反馈中间线增长 6.475 mm，影响待实测 |

## P6 跨模型盲测

2026 年 12 月 28 日结束，测试基线为 [`6000798`](https://github.com/xinyurun215/Pcp-Prompt-Circuit-PCB/commit/6000798637e32498900c57731993c9572162a956)。三款模型的双路采样电路在两组中均通过独立复算。另两题要求从相同网表和机械约束出发，自行确定全部器件位置、走线和过孔。

**两道四层板题中，只有 Astra 直接设计的两份终稿通过了整板离线几何检查。** 表中分子为连通且无异网短接的网络数，分母为应连网络总数。整板还须满足间距、板界、布局等规则。

| 模型 | 数字扩展板 · 直接设计 | 数字扩展板 · 接入 PCP | 模拟调理板 · 直接设计 | 模拟调理板 · 接入 PCP |
| :-- | --: | --: | --: | --: |
| DeepSeek Flash | 17/58 | 48/58 | 13/42 | 40/42 |
| GPT-6.2 Sol（低推理） | 0/58，未交付布线 | 51/58（补测） | 40/42，电源对地短接 | 39/42（补测） |
| GPT-6.3 Astra（中等推理） | **58/58** | 47/58 | **42/42** | 39/42 |

- **Sol 的预算差异**　重连消耗了请求次数，剩余次数提示未同步。两题接入 PCP 后均未在原预算内提交布局。各追加一次请求提交已有布局后才完成试布，补测成绩单列，不能据此比较同预算表现。
- **重布会引入新开路**　接入 PCP 的六份采用稿均无短接，但均有开路。例如 Astra 数字板重布修复了首稿全部 14 个开路网络，又断开了另外 11 个。现有对照无法单独量化布局和寻路各自的影响。

两道布线题使用合成网表，假设两个内层为完整地平面。仅做离线几何核验，未写入嘉立创工程或实测。详见[逐题研发记录](agent.md#p6-盲测记录)。

## 架构

PCP 分为需求、规划和执行三层。模型通过注册工具选择器件、划分布局区域、安排布线顺序。程序负责搜索坐标和路径、复核候选，并在获得单独授权后写入工程。

```mermaid
flowchart TB
  A["需求层 · 工单拆解与语义复核"] --> B["规划层 · 模块依赖与执行顺序"]
  subgraph execution["执行层"]
    C["查库、选料与接线"] --> D{"独立审核器件与电路"}
    D -->|获准修订| C
    D -->|缺少证据| E["待核"]
    D -->|另行批准写入| F["原理图写入与网表回读"]
    F --> G["板级约束与布局搜索"]
    G -->|获批写入并回读布局| H["分级布线与重布"]
    H -->|获批写入副本| I["保存重开、原生规则检查与铜连通核对"]
    I -->|可选| J["局部布局布线优化"]
    J -->|获批写入新副本| I
    I --> K["信号与电源完整性筛查"]
  end
  B -->|人工批准计划| C
```

- **审批绑定版本。** 模型不能执行任意脚本或自行批准写入。需求或设计变更后，旧审批失效。
- **各阶段单独验收。** 图中展示模块间的交接，完整流程仍需分阶段运行。控制器修订后按原工况复审，局部联合优化已在双层夜灯上验证，电气筛查覆盖 P5 双层和四层样板。
- **P6 离线对照。** 两道布线题从给定网表、封装和机械约束开始。直接组自行生成几何，工具组调用 PCP 布局与布线工具。两组使用同一套独立几何检查，均未进入工程写入与回读阶段。

## 快速开始

```powershell
git clone https://github.com/xinyurun215/Pcp-Prompt-Circuit-PCB.git
cd Pcp-Prompt-Circuit-PCB
python -m pip install -r requirements-agent.txt
python -B -m unittest discover -s tests -p test_constraints.py -v
```

离线测试不需要模型密钥，也不需要嘉立创客户端。

三个离线案例：

| 案例 | 命令 | 预期 |
| :-- | :-- | :-- |
| 需求把关 | `python -B run_examples.py --out results` | 生成 `results/summary.json`，问题需求被拦下 |
| 工程约束 | `python -B -m unittest discover -s tests -p test_constraints.py -v` | 9 项通过 |
| 自研布线 | `python -B -m unittest discover -s tests -p test_lamp_routing.py -v` | 8 项通过 |

## 模块

| 目录 | 职责 |
| :-- | :-- |
| `pcp_requirements/` | 需求结构化与语义复核 |
| `pcp_planning/` | 模块依赖与排序 |
| `pcp_execution/` | 器件库、审核、布局、布线、回读 |
| `tests/` | 离线测试 |
| `examples/` | 示例输入 |

## 文档

| 文档 | 内容 |
| :-- | :-- |
| [使用指南](docs/guide.md) | 工作台、命令行与进展详情 |
| [执行层](docs/execution.md) | 各阶段方法与边界 |
| [模型接入](docs/model-adapter.md) | 接入方式 |
| [依赖排序](docs/planning.md) | 规划规则 |
| [研发记录](agent.md) | 验收流水 |

## 路线图

- [x] 需求、规划、电路设计与审核
- [x] 布局与分级布线（夜灯样板）
- [x] 布局布线联合优化（夜灯样板）
- [x] P5 双层、四层控制板工程筛查
- [x] P6 首轮跨模型盲测与结果记录
- [ ] 保护关键网络和焊盘出口，减少重布新增的开路
- [x] 恢复布局任务时扣除失败请求并预留提交机会（Sol 两题宿主离线回放，末轮为模拟提交）
- [x] [用短编号降低需求引用开销](docs/execution.md)（双路采样单题复测，设计阶段补交由 2 次降至 0 次）
- [ ] 扩展内层信号布线，验证六层板工程

> [!IMPORTANT]
> 以上结论限于所列样板和测试条件，尚无实物验证或生产放行。原始模型回执、工程包和 `evidence/` 下的验收文件保存在本机，未随仓库发布。

## 许可证

本项目以 [MIT License](LICENSE) 开源。

#嘉立创EDA AI生态热身赛
