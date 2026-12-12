# 需求层模型适配器

新增 `python -m pcp_requirements.chat`。沿用 `Producer.propose(order)` 和 `assess`。
现有离线入口、审核器、规划和执行控制保持原样。每次调用只向本地操作者指定的一个
完整 HTTPS 地址发送一次非流式请求。固定合同提示和工单是全部消息，审核留在本地。
密钥从指定环境变量读取。直接 HTTPS 连接使用系统信任链，不跟随重定向，不重试、不回退。

响应必须是单个正常结束的 assistant 文本候选。严格解析封装和候选两层 JSON，
不补齐错版指纹、不接受模型自评。原报告保持原样，终端仅出现脱敏的状态、版本、
模型标识、耗时和已返回的 token 计数。用户指定的报告包含业务内容，按敏感文件保管。

先测配置缺失、超时、429、重定向、超长或截断、空响应、重复键、拒答、密钥回显、
旧工单、候选自审、语义反转、无审核和已存在输出。正例要求两套本地配置独立调用，
消息内容相同，审核不外发，结果与离线门禁一致。传输失败不生成可放行报告。

## Windows PowerShell

在已打补丁的仓库根目录运行，使用 Python 3.10+ 标准库和 Windows Python 启动器。
独立于 Codex、MCP 及其权限设置。若没有 `py` 启动器，请将 `py -3` 替换为本机 Python 3 的命令。

**离线核对**。将随附的验收包解压到一个目录，其中有 `frozen` 和 `compare.ps1`。
以下指令只校验输入、帮助和测试，不发送工单。

```powershell
$bundle = Read-Host '验收包解压目录的完整路径'
py -3 -B -m pcp_requirements.chat --help
py -3 -B -m unittest discover -s tests -v
& (Join-Path $bundle 'compare.ps1')
```

**真实调用前**。核对所选服务的接口、数据留存、地域、费用及输出长度限制。
两次测试会将同一工单全部材料分别发给两端，可能分别收费。即使格式错误、超时、
未通过审核也可能产生费用。冻结工单有 100 条需求，较短的输出上限可能导致截断。
请按本机安全管理方式为当前进程配置环境变量 `PCP_A_KEY`、`PCP_B_KEY`，
不要把密钥贴到对话、命令参数、脚本、URL 或仓库。使用本地可信配置，核实域名和路径。
命令只传入变量名。请勿把密钥管理器的输出记入终端日志。

以下片段询问完整 URL 和模型 ID，输入时以各厂商自己的服务说明为准。
末行明确启动两次独立调用。脚本会在每次请求前校验冻结原文与审核文件的 SHA-256，
报告及摘要保存在临时目录的新子目录。只有两次均有可比结果才列出对照。

```powershell
$env:PCP_A_URL = Read-Host 'A 完整 HTTPS Chat Completions 地址'
$env:PCP_A_MODEL = Read-Host 'A 模型 ID'
$env:PCP_B_URL = Read-Host 'B 完整 HTTPS Chat Completions 地址'
$env:PCP_B_MODEL = Read-Host 'B 模型 ID'
& (Join-Path $bundle 'compare.ps1') -SendOrders
```

如需单独运行，以下命令只发给 A。需要测试 B 时更换地址、模型和密钥变量名。
请勿与前面的双跑重复操作，除非确实需要额外调用。若 PowerShell 限制脚本，可直接使用下列 CLI。

```powershell
$flags = @('--order-id','pcp-stress-100-frozen',
  '--goal-file',(Join-Path $bundle 'frozen\goal.txt'),
  '--review',(Join-Path $bundle 'frozen\review.json'),
  '--endpoint',$env:PCP_A_URL,'--model',$env:PCP_A_MODEL,
  '--key-env','PCP_A_KEY','--timeout','120',
  '--out',(Join-Path $env:TEMP ("pcp-" + [guid]::NewGuid().ToString("N") + ".json")))
py -3 -B -m pcp_requirements.chat @flags
$LASTEXITCODE
```

## 配置和比较

- `--endpoint` 是带路径的完整 HTTPS URL，不附加任何后缀。用 ASCII 域名及已编码的路径和查询，
  不含用户信息、密钥、片段。直接使用系统 TLS 信任链，不自动使用 HTTP 代理。
  `--model` 由服务提供方确定。鉴权为 `Authorization: Bearer <环境变量值>`。
- `--timeout` 是每次阻塞套接字操作的秒数，默认 60，须为正有限数。它不限制累计耗时。
  单次 POST 发送 model、固定 system 消息、唯一的工单 user 消息和 stream=false。
  UTF-8 原文保留换行。另可重复传 `--supplement ID=TEXT`，补充内容也将外发。
  审核标签和预制提议均不进消息。真实服务可能只兼容其中一部分。
- 仅接受 HTTP 200、最多 8 MiB UTF-8 JSON、单个 choices 项、finish_reason 为 stop、
  assistant 的 content 为完整的单个 JSON 对象。拒绝工具调用、拒答、空内容、代码围栏和重复键。
  不支持流式、SDK 专有鉴权或响应格式。超时、限流、重定向、截断等错误返回脱敏错误码，
  不自动重试，也不会跨厂商补跑。
- `--review` 指向同版独立审核。缺少审核只能保留未放行结果。候选使用原始
  `pcp.proposal.v1` 合同，原口径严格核对叶子键、分类、优先级、原文位置、
  规范表述、验收预期和问题。不同键名或等义改写也可能失败。不要向生成端提供
  冻结参考答案来提高通过率。双跑属于两个主动测试，第二次与第一次成败无关。
- 对齐工单 ID、来源、审核及提示指纹后，对比 structure、semantic、ready 及 findings 数。
  结构失败时语义未运行，不能把零个语义发现当成满分。读取报告中的 validation 与 handoff
  追查差异。脚本没有引入新的打分规则。用量只记录服务返回的非负整数计数，不推算缺项，
  不跨厂商折算价格。elapsed_ms 是本机观测到的 HTTPS 请求耗时，含连接、接收，不含本地评审。
- 退出码 0 表示需求交接通过，1 表示语义未通过、审核缺失或需求未决，2 表示配置、文件、
  HTTP、解析、结构或审核格式错误。传输、解析失败等在 stderr 输出 JSON，未生成可交接报告。
  成功解析的候选进入原审核流程，结果写入新的 `--out` 文件，摘要在 stdout。
  报告保存工单、规范化需求及发现，须注意保密。无需记录 HTTP 原文或启用调试日志。
- 其他协议的接入只需实现 `pcp_requirements.producer.Producer` 约定的
  `propose(order: dict) -> dict`，将厂商响应严格转为工单版本绑定的候选。
  调用 `assess(order, producer, annotation)`，独立审核只给 assess。不得让生成器写审核、
  改来源、替换指纹或决定 ready。为新协议单独测试其错误、隐私和零重试边界。
