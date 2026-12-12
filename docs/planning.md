# 第二层 · 方案与依赖规划

## 设计

需求树保留第一层的结构、来源与用户意图。第二层另建模块依赖图，边从前置模块指向使用它的模块。模块可属于硬件、固件或整机集成，使用需求叶子的稳定 ID 建立可追溯关系。

入口读取当前工单 JSON、由可信需求流程输出的 `pcp.requirements.v1` 报告和 `pcp.plan-candidate.v1` 方案候选。复用第一层工单构造、JSON 规范指纹、结构校验与命令行约定。仅消费具备现有放行证据的需求报告，所有已确认的叶子（含明示偏好）均须覆盖。候选同时绑定工单 ID、来源 SHA-256 与完整需求报告的 SHA-256。需求报告仍以第一层可信交接为前提；哈希用于版本绑定。

候选须声明模块 ID、类别、用途、关联需求、提供接口及其约定、所需接口的提供模块、显式依赖的依据和确认状态，以及可观察的模块验收 `given / when / then`。所需接口全部属于前置条件，必须绑定到已声明的供方接口，并有对应显式依赖。待确认关系阻塞。模块 ID 跨候选能否沿用由候选作者决定。

输出包含版本、模块、带依据的前置边、自底向上的实施批次和阻塞项。按模块 ID 排列同批模块，使用 DAG 中最早可到达的批次。同一批代表候选中没有排序约束。有阻塞时不给出可实施批次。报告只描述方案与顺序；电气、机械、时序及验收方法的实际可行性仍需工程核查。

## 实施计划

1. 新建 `pcp_planning` service 和 CLI，先校验需求交接与双重版本绑定。
2. 校验候选字段、需求覆盖、模块及接口引用、重复、待确认依赖和循环。生成稳定批次与阻塞报告。
3. 用独立编写并复核的非官方双路光电计数板夹具走两层 CLI。运行现有需求测试与规划正反例，保留真实输出。

## 运行与数据契约

```sh
python3 -B -m pcp_planning \
  --work-order work-order.json \
  --requirements requirements.json \
  --current-review review.json \
  --approval approval.json \
  --candidate candidate.json \
  --out plan.json
```

当前工单 JSON 使用 `pcp_requirements.order.work_order` 已有格式。可信需求报告来自 `python3 -B -m pcp_requirements`，由调用者独立于方案候选提供。候选顶层为 `schema`（`pcp.plan-candidate.v1`）、`order_id`、`source_sha256`、`requirements_sha256` 和非空 `modules` 数组。可用 `pcp_planning.service.version_binding(order, requirements)` 生成前三项版本字段。完整报告指纹使用第一层的 `fingerprint`，JSON 对象字段顺序及格式化空白不影响指纹，数组及其顺序计入版本。

每个模块使用以下字段。

| 字段 | 格式 |
| --- | --- |
| `id`、`kind`、`description` | 工单内唯一模块 ID、 `hardware` / `firmware` / `integration` / `inverter`、模块描述 |
| `requirement_ids` | 非空的已确认需求叶子 ID 数组。多个模块可承担同一需求 |
| `provides` | `{id, contract}` 对象数组；接口 ID 在提供模块内唯一，`contract` 描述约定 |
| `requires` | `{provider, interface}` 对象数组；必须精确指向已有的模块和接口 |
| `dependencies` | `{module, status, basis}` 对象数组；`module` 是前置模块，状态为 `confirmed` 或 `unresolved`，依据不能为空。每个所需接口的提供者须有对应依赖 |
| `acceptance` | 非空的 `{given, when, then}` 对象数组 |

没有接口或依赖时相应字段使用空数组。以 JSON 输出 `pcp.plan.v1`。模块行保留原关联需求和验收条件，`edges[].prerequisite` 先于 `edges[].dependent`。全局与模块阻塞均在 `blockers`，相关模块通过 `module_id` 或循环路径标识。退出码 `0` 表示通过本层执行门禁，`1` 表示报告有阻塞项，`2` 表示文件或 JSON 错误。输出文件须为新文件。

## 排序与执行门禁

| 结果 | sortable | executable 和 ready | 批次 | 退出码 |
| --- | --- | --- | --- | --- |
| 工单、历史放行报告、候选版本或依赖图无效 | false | false | 两个数组均空 | 1 |
| 可排序的草案 | true | false | 仅 draft_batches 有值 | 1 |
| 通过本层门禁 | true | true | 仅 batches 有值 | 0 |

下游仅在退出码 0 且 `executable` 为 true 时消费 `batches`。旧调用缺少审核输入时，最多得到草案。所有判定只对本次传入的快照有效，使用前应以届时有效的输入重验。

**独立输入。** 调用方从可信工单与审核流程获取当前工单、需求报告、`--current-review`（第一层的 `pcp.review.v1`）及 `--approval`。候选提供方只给出 `--candidate`。规划器复用第一层 `review.check` 将报告叶子、来源、验收项和未决项与当前标注重新比对。独立评审人确认本次方案及其描述、依赖、接口和验收后提供以下格式的当前许可。

```json
{
  "schema": "pcp.plan-approval.v1",
  "status": "approved",
  "requirements_sha256": "<当前需求报告指纹>",
  "review_sha256": "<当前独立审核标注指纹>",
  "candidate_sha256": "<已审方案候选指纹>"
}
```

三个指纹均按第一层 `fingerprint` 对对应 JSON 整体计算。仅由独立审核方在核对原件后签发许可。撤回时停止提供许可或提供非 approved 状态。换版后重做需求审核、绑定新报告、复核方案并更新许可。哈希用于核对内容。调用方负责身份、来源和新鲜度，离线程序无法发现整套历史文件一起回放或调用方伪造许可。

**数字接口。** 所有被消费的接口均需在 `provides` 与 `requires` 的对应项增加 `signal`（逻辑信号键）及 `active_level`（`high` 或 `low`）。每条连接的两端必须一致。反相适配用独立 `kind=inverter` 模块显式声明，一进一出、相同信号、相反有效电平，两侧分别核对。其他类型接口、未知极性和只有文字描述的接口仅供草案分析。电压、时序及实际硬件仍需工程验证。

**验收预期。** 每个模块的 `acceptance` 条目增加 `requirement_id`，指向该模块承担的需求。逐条比较对应叶子经独立审核的 `given`、`when`、`then`，每个关联叶子的全部预期须与该模块的检查项逐一匹配。此范围采用严格相等，未关联文本、遗漏、额外断言及等义改写都保留在草案中。独立许可也不能让极性矛盾或验收反向通过。

## 复跑离线板级样例

```sh
python3 -B -m unittest discover -s tests -v
python3 -B -m examples.planning_demo --fixture-dir /path/to/reference-fixture --out /path/to/new-results
```

交付包的 `reference-fixture/` 含现有冻结工单的原话、需求提议、独立审核标注及其人工引文表。示例会分别用有审核和无审核的输入走第一层 CLI，再以明确编写的模块方案走第二层 CLI。逐案例保留实际命令、退出码、原始 stdout/stderr、候选 JSON 和规划报告。该板级示例引用全部 100 条冻结需求，接口和模块验收保留自然语言，预期为六批草案。其余九例在结构或需求交接阶段阻塞。
