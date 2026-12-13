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
