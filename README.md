# PCP 样板车间 · 需求层

本目录只实现从用户目标与补充材料到经过校验的需求树。当前版本止于需求树与就绪判定，不包含任务排序或 EDA 工程执行。Python 3.10+，仅用标准库。

## 使用入口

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

## 输出契约与信任边界

- 用户原话与补充材料组成带版本指纹的 `work_order`；所有来源通过稳定来源键和 Unicode 字符范围 `[start,end)` 引用原文。完整引文只能证明文本存在，语义能否支持要求由独立语义校验裁定。
- `root_id` 与 `nodes[].parent_id` 构成一棵树；分组标签仅用于阅读，不表达要求。节点 ID 根据工单 ID 与受控节点键生成，调整分组名称或节点顺序不改变 ID。重新提议时要沿用对应节点的键，当前没有跨版本自动语义匹配。
- 叶子区分 `hard` 和 `preference`，验收项以 `given / when / then` 记录前提、动作和可观察结果。`explicit` 表示明示，`inferred` 表示待确认推导，后者在输出标明 `pending_confirmation`。对于会影响功能或验收的未知条件，输出 `classification=unknown` 的澄清条目；硬性推导必须关联一个待确认的问题。有冲突时记录相关叶子及原话来源，调用者通过请求补充信息解决冲突，系统不自行选边。
- `structure.py` 独立校验根、父子关系、重复、环、不可达、叶子来源、验收结构、问题/冲突链接等。结构齐全只说明报告可读；同一句真实引文可能被错误用来支持一个额外要求。
- `review.py` 按工单版本，把候选叶子和未决项与独立标注比对，检测漏项、添加、矛盾漏报、错误的优先级、验收结论或来源。当前采用可信审核员写出的规范表达进行保守比较，不能识别任意等义改写。审核标注由调用者在提议接口之外提供，且必须绑定同一版输入。`handoff.ready` 只在有明示硬要求、结构和语义皆通过、且没有阻塞问题时成立。
- `Producer.propose(order)` 为可注入接口。附带的 `OfflineFixture` 读取本地预制提议，生产模块不按示例或关键字分支。示例工单、手工审核标签和预制提议分别在 `examples/cases.json`、`examples/review_labels.json` 和 `examples/proposals.py`。审核标签不从候选树生成。尚未接入真实模型，没有验证自动理解任意自然语言、生成澄清问题或自动识别语义矛盾的质量。

运行示例后，从 `results/summary.json` 读取逐案例结论。每个案例目录也会生成原始输出、退出码、候选树和审核标注。
