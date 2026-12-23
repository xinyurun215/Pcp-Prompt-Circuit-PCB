# PCP (Prompt Circuit PCB)

面向 PCB 设计的 Agent 执行框架：模型做决策，程序做几何计算、校验和回读。

<img alt="Python: 3.11+" src="https://img.shields.io/badge/Python-3.11%2B-3776AB"> <img alt="平台: Windows" src="https://img.shields.io/badge/%E5%B9%B3%E5%8F%B0-Windows-0078D4"> <img alt="EDA: 嘉立创EDA专业版" src="https://img.shields.io/badge/EDA-%E5%98%89%E7%AB%8B%E5%88%9BEDA%E4%B8%93%E4%B8%9A%E7%89%88-0A66FF"> <img alt="模型: DeepSeek" src="https://img.shields.io/badge/%E6%A8%A1%E5%9E%8B-DeepSeek-4D6BFE"> <img alt="赛道: AI Agent" src="https://img.shields.io/badge/%E8%B5%9B%E9%81%93-AI%20Agent-8A2BE2"> <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/License-MIT-green"></a>

## 目录
[当前成果](#当前成果) · [架构](#架构) · [快速开始](#快速开始) · [模块](#模块) · [文档](#文档) · [路线图](#路线图)

## 当前成果

USB 5 V 供电的双层光敏夜灯样板（16 个器件、58 个物理引脚）：

| 指标 | 结果 |
| :-- | :-- |
| 保存重开后原生规则检查、飞线 | 0、0 |
| 联合优化后总线长 | 161.304 → 156.952 mm |
| 光敏线长 | 38.282 → 27.455 mm |
| 代价 | 高阻反馈中间线增长 6.475 mm，影响待实测 |

## 架构

```mermaid
flowchart LR
  A[自然语言需求] --> B[需求树与规划] --> C{人工批准}
  C --> D[选料与接线] --> E{独立审核} --> F[原理图回读] --> G[布局] --> H[布线] --> I{铜连通核对}
  E -- 退回 --> D
```

设计原则：

- **模型只调用注册工具**，不能执行任意脚本，也不能自己批准写入。
- **结论要有回读证据**，保存重开后再核对。
- **版本绑定**，需求或设计改动后旧审批失效。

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
- [ ] 多层板验证
- [ ] 更多板型与模型对照评测

> [!IMPORTANT]
> 目前只在一块双层夜灯样板上验收。实物未打样实测。真实模型回执和工程文件保存在本机，尚未随仓库发布。换板通用性和多层板尚未验证。

## 许可证

本项目以 [MIT License](LICENSE) 开源。

#嘉立创EDA AI生态热身赛
