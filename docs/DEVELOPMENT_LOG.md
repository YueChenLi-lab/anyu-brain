# 开发日志

## 2026-11-29 P01 统一技能契约

复查了项目根目录、初始审计和阶段模板。开始 P01 前，目录内有设计资料和审计记录。未发现 Git 工作树、AGENTS.md、README、项目源码、依赖清单或已有测试。

完成六项技能及通用报文的 Python 类型、注册和查找、只读元数据、JSON Schema、能力和权限检查、确定性前置规则及结果校验。抓取计划使用检测步骤引用，执行请求在匹配到独立的新鲜观测后才能通过前置校验。交接文档含六组完整 JSON 和错误码表。[技能契约](SKILL_CONTRACT.md)

在 Windows 使用 Codex 随附的 Python 3.12.14 实际执行如下命令。

```powershell
$AnyuPython = 'python'
& $AnyuPython -B -m unittest discover -s tests -v
```

结果为 **PASS**，27 个单元测试通过，退出码 0。覆盖六项注册和请求、格式及非法技能、权限及能力、状态和坐标时效、置信度、急停及取消、结果状态及证据、计划依赖、Schema 与六组文档示例。

结果限于离线契约校验。当前环境仅验证了 Python 3.12.14，未运行其他 Python 版本、独立 JSON Schema 校验器、Mock 后端、框架、ROS 2 或实机测试。

## 2026-11-29 P02 纯 Python Mock 家庭环境

复查 P01 代码、契约、测试和阶段记录。目录仍无 Git 工作树、AGENTS.md 或依赖清单。改动前 27 个 P01 测试全部通过。沿用版本 1.0 的六项技能和前置校验，增加默认 Mock 后端、固定模拟时钟、家庭状态、12 个故障场景、诊断查询、显式场景重置、事件记录和搬运演示。[Mock 环境与场景](MOCK_ENVIRONMENT.md)

在 Windows 使用上节列出的 Codex 随附 Python 3.12.14 执行如下命令。

```powershell
& $AnyuPython -B -m anyu_brain.mock_demo --scenario success --event-log docs/examples/mock_success.jsonl
& $AnyuPython -B -m anyu_brain.mock_demo --scenario timeout --event-log docs/examples/mock_timeout.jsonl
& $AnyuPython -B -m unittest discover -s tests -v
```

- 成功 CLI 退出码 0，七次调用全部完成，`toy-1` 到达书房桌，夹爪为空。[成功日志](examples/mock_success.jsonl)
- 超时 CLI 按预期退出 1，最后状态为 `timed_out / TIMEOUT`，输出人工确认标记。场景停在客厅并保持持物，流程结束于前往书房这一步。[超时日志](examples/mock_timeout.jsonl)
- **PASS**，共 41 个单元测试通过，退出码 0。新增 14 项覆盖全部故障场景、可重复日志、急停取消和未知状态后的派发阻断、过期读数、可信观测、状态提交、并发重复 ID 及 CLI 实际退出码。

本阶段验证范围是 Python 3.12.14 的离线 Mock 状态和模拟时间。框架、ROS 2、实机动力学与硬件保护仍待相应阶段验证。

## 2026-11-29 P03 六阶段闭环 Runtime

复查 P01/P02 契约、Mock 与阶段记录。目录仍无 Git 工作树、AGENTS.md 或依赖清单。改动前 41 个测试通过。完成六阶段状态机、固定 Planner、单任务异步派发、独立后置验证、有限恢复及脱敏 JSONL 轨迹。沿用 P01 报文，P02 Mock 提供独立检测观测和明确的只读失败恢复标记。[Runtime 文档和状态机](RUNTIME.md)

在 Windows 使用本日志开头记录的 Codex 随附 Python 3.12.14，运行以下命令。

```powershell
& $AnyuPython -B -m unittest discover -s tests -v
& $AnyuPython -B -m anyu_brain.runtime_demo
& $AnyuPython -B -m anyu_brain.runtime_demo --scenario success --trace docs/examples/runtime_success.jsonl
& $AnyuPython -B -m anyu_brain.runtime_demo --scenario not_found --trace docs/examples/runtime_not_found.jsonl
& $AnyuPython -B -m anyu_brain.runtime_demo --scenario timeout --trace docs/examples/runtime_timeout.jsonl
```

- **PASS**，59 个测试通过，退出码 0。18 个 P03 测试覆盖正常六步、非法派发、伪成功、缺证据、有限恢复、局部重规划、超时、取消确认与未确认、外部协程取消、急停、过期状态、资源互斥、重复执行防护和轨迹脱敏。
- 默认 CLI 与明确选择 `success` 的 CLI 均退出 0，六步通过验证，玩具在书房桌，夹爪为空。成功轨迹（见原始本地档案）
- `not_found` 退出 1，一次只读重试后以 `NOT_FOUND` 结束，只有到客厅一步通过验证。只读恢复轨迹（见原始本地档案）
- `timeout` 退出 1，以 `TIMEOUT` 结束，保留三个已验证步骤，明确请求人工确认。超时的动作以及后续放置和播报均未计入完成。超时轨迹（见原始本地档案）

实际验证覆盖离线 Mock 和可阻塞的异步测试替身。真实后端的取消停止保证、独立传感器证据、设备状态时效及硬件保护仍待后续阶段和实机授权后核验。

## 2026-11-29 P04 可插拔模型 Planner

复查 P01 Schema、注册表、P03 Planner 接口、恢复入口及阶段记录。改动前 59 个测试全部通过。完成确定性中文 Planner、模型 Provider 接口、可选 HTTP 适配器、严格草稿 Schema、意图约束、错误码修复、局部重规划和任务历史。P01 TaskPlan 和 P03 派发接口继续复用。[Planner 文档](PLANNER.md)

使用本日志开头的 Codex 随附 Python 3.12.14，在 Windows 执行以下命令。

```powershell
$env:ANYU_LLM_ALLOW_NETWORK = '0'
& $AnyuPython -B -m unittest discover -s tests -v
& $AnyuPython -B -m anyu_brain.planner_demo
& $AnyuPython -B -m anyu_brain.planner_demo --instruction "请前往书房"
& $AnyuPython -B -m anyu_brain.planner_demo --instruction "你好"
& $AnyuPython -B -m anyu_brain.planner_demo --instruction "把那个拿到书房桌"
& $AnyuPython -B -m anyu_brain.planner_demo --scenario path_blocked
& $AnyuPython -B -m anyu_brain.planner_demo --planner llm
```

- **PASS**，76 个测试全部通过，退出码 0。17 个 P04 测试覆盖 12 条中文输入、合法及异常模拟模型回复、已注册技能筛选、权限、未知物品、伪造坐标、错误依赖、预算和前缀保护，以及模拟 HTTP 报文和网络门控。
- 默认搬运退出 0，六步经 Runtime 验证。导航退出 0，一步通过验证。聊天退出 0，零步派发。指代不清请求退出 1，返回澄清。路径阻塞场景经一次局部重规划后退出 0，六步通过验证。上述离线 CLI 模型调用次数均为 0。
- 禁用联网时明确选择 `llm`，退出 1 并返回 `FORBIDDEN`。模型规划链路和 HTTP 传输通过本地替身验证。真实 API 验收为 **NOT RUN**，具体供应商与模型版本的兼容性待授权后核验。[HTTP API 参考](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create)

中文规划范围为简短聊天、显式导航和已知物品搬运。测试结果覆盖离线 Mock。模型候选计划仍受 Runtime 前置校验和独立后置验证。

## 2026-11-30 P05 EmbodiedAgents 文本适配

复查 P01 至 P04、阶段记录和现有环境。改动前 76 个测试通过。本地缺 P00 定版记录，因此按 EMOS v0.8.0 官方配套固定 EmbodiedAgents 0.8.0 和 Sugarcoat 0.8.2。完成只读状态动作、交互桥接、可选原生 recipe、启动脚本、版本检查和集成测试。[官方配套版本](https://github.com/automatika-robotics/emos/releases/tag/v0.8.0) · [框架集成文档](FRAMEWORK_INTEGRATION.md)

Windows 使用本日志开头的 Codex 随附 Python 3.12.14 执行以下命令。

```powershell
& $AnyuPython -B -m anyu_brain.framework_demo
& $AnyuPython -B -m unittest discover -s tests -v
& $AnyuPython -B -m anyu_brain.embodiedagents_recipe --check
wsl.exe --list --verbose
```

- 离线演示退出 0。状态步骤通过独立验证，聊天和澄清产生文本反馈，普通搬运与一次路径阻塞恢复均完成六步。实际输出（见原始本地档案）
- 测试退出 0，收集 85 个，84 个通过，原生框架测试跳过 1 个。新增 8 个已执行测试覆盖只读权限、文本到 Runtime、模型拒绝、状态保留、受控恢复、并发拒绝、框架替身和版本检查。
- 原生检查退出 2，原始错误为 `ModuleNotFoundError: No module named 'agents'`。当前 Python 无 ROS 2 依赖。尝试定位 WSL 环境得到 `Wsl/E_ACCESSDENIED`。工作区 shell 请求 GitHub 树接口得到“不知道这样的主机”。本机的 EmbodiedAgents 进程、ROS 文本往返、真实模型 API 以及不可变源码 commit 映射仍未验证。[阻塞证据和待验证命令](FRAMEWORK_INTEGRATION.md)

## 2026-11-30 P06 多模态陪伴交互

复查 P05 框架适配、P04 Provider、P03 取消和验证入口。基线收集 85 个测试，84 个通过，1 个原生框架测试跳过。P06 增加类型化事件、中文陪伴会话、搬运二次确认、语义视觉刷新、模拟语音和脱敏审计。P05 助手配方继续使用固定版本接口，接入后台事件循环和过程反馈。[陪伴交互](INTERACTION.md)

使用本日志开头的 Codex 随附 Python 3.12.14 在 Windows 执行。

```powershell
& $AnyuPython -B -m anyu_brain.interaction_demo --config config/interaction.json --audit docs/examples/interaction_audit.jsonl
& $AnyuPython -B -m unittest discover -s tests -v
& $AnyuPython -B -m anyu_brain.embodiedagents_recipe --check --mode assistant
```

- 演示退出 0。覆盖闲聊、状态、房间、模拟语音、拒绝过期观测后刷新、澄清、确认搬运和中途取消。搬运任务独立验证六步，玩具位于书房桌。取消任务只验证首个导航，玩具留在客厅桌。模型调用为 0。实际审计（见原始本地档案）
- 全量测试退出 0，收集 100 个，99 个通过，原生集成测试跳过 1 个。新增 15 个测试包含执行中取消、低置信及矛盾观测、确认过期与重放、P05 回调和远程 Provider 的最小数据范围。
- 原生检查退出 2，原始错误为 `ModuleNotFoundError: No module named 'agents'`。真实设备、真实模型 API 和 Jazzy 原生消息往返未验证。[原生复验条件](FRAMEWORK_INTEGRATION.md)

## 2026-11-30 P07 家庭语义长期记忆

复查 P06 交互与 P04 Planner、P03 放置验证。工作区没有 Git 仓库和适用的 `AGENTS.md`。基线收集 100 个测试，99 个通过，1 个原生框架测试跳过。P07 完成 SQLite schema 0→1、三类结构化事实、版本与修订、检索、纠错、失效、删除、导出和本地命令行。现有 Runtime 增加内部验证放置证据，保留原公开终态字段。[记忆文档](MEMORY.md)

Windows 使用本日志开头的 Codex 随附 Python 3.12.14，SQLite 3.53.1。

```powershell
& $AnyuPython -B -m unittest discover -s tests -p test_memory.py -v
& $AnyuPython -B -m unittest discover -s tests
& $AnyuPython -B -m anyu_brain.embodiedagents_recipe --check --mode assistant
```

- 13 个 P07 测试通过。全量测试退出 0，收集 113 个，112 个通过，原生框架集成跳过 1 个。独立临时数据库验证了历史查询无执行计划、事务回滚以及放置完成后若任务仍超时则不提交位置。
- 用同一个临时数据库跨进程验证 `memory_cli` 的填充、查询、Mock 搬运、纠错、偏好同意、删除、清理和导出。前两条历史查询指向客厅桌，Mock 任务六步验证完成并保存位置后指向书房桌。导出含来源和双时钟字段。未同意的偏好写入退出 1 并返回 `FORBIDDEN`。删除后重开数据库并核对导出，事实及修订均已删除。[模拟数据](examples/memory_mock.json)
- 本机原生框架检查退出 2，原始错误为 `ModuleNotFoundError: No module named 'agents'`。未运行原生配方、真实传感器、实机或真实模型 API。[框架集成](FRAMEWORK_INTEGRATION.md)

## 2026-11-30 P08 ROS 2 Mock 适配与接口交接

复查 P01 Skill Registry、P03 RuntimeBackend 和独立验证入口、P05 固定 Jazzy 配套说明。工作区未找到队友确认的 ROS 2 发行版和接口文件。基线收集 113 项，112 项通过，原生集成跳过 1 项。实现拟议 Action 与两个 Service、只连接本地 Mock 的适配层、专用 Mock server、启动切换和共享验收用例。Planner、Runtime 与验证器源码保持原有入口。[接口交接](ROS2_INTEGRATION.md)

使用本日志开头的 Codex 随附 Python 3.12.14，在 Windows 运行。

```powershell
& $AnyuPython -B -m anyu_brain.backend_demo --config config/ros2_backend.json
& $AnyuPython -B -m unittest discover -s tests -p test_ros2_backend.py -v
& $AnyuPython -B -m unittest discover -s tests
& $AnyuPython -B -m anyu_brain.backend_demo --backend ros2_mock --check
& $AnyuPython -B -m anyu_brain.ros2_mock_server --mock-id 0123456789abcdef0123456789abcdef
wsl.exe --list --verbose
```

- 离线演示退出 0，查询验证一步、搬运验证六步，玩具在书房桌。报文替身用同一用例得到相同结果。P08 专项 11 项通过、2 项原生测试跳过。故障覆盖端点缺失、目标拒绝、反馈缺失、超时、两种取消终态、冲突、过期和相关性错误。另验证了本地停止等待 Service 时注销待收请求，Future 不参与远程停止判定。
- 全量测试退出 0，126 项中 123 项通过，跳过 P05 原生框架测试 1 项和 P08 原生 ROS 测试 2 项。
- 本机静态核对接口文件分段、包 Manifest、配置默认值和 ROS 依赖延迟导入通过。客户端检查及服务端启动均退出 2，原始错误为 `ModuleNotFoundError: No module named 'rclpy'`。WSL 检查退出 1，返回 `Wsl/E_ACCESSDENIED`。原生 ROSIDL 构建和 DDS 往返待在拟议 Jazzy 环境复验，当前结果全部来自 Mock 和报文替身。

## 2026-11-30 P09 对照与消融实验

复查 P01 技能契约、P03 Preflight 和 Runtime、P04 Planner、P07 记忆和 P02 Mock 故障。基线 126 项，123 项通过，原生集成跳过 3 项。P09 增加独立试验入口、三类基线和三个消融、语义故障匹配、按环境真值评分及从逐次日志复算的图表。使用现有 Mock 的受控故障选择入口，原有故障行为通过回归。[评测文档](EXPERIMENTS.md)

Windows 使用本日志开头的 Codex 随附 Python 3.12.14。`$P09Rebuild` 指本地临时复算目录。

```powershell
& $AnyuPython -B -m experiments.run --out experiments/results/p09
& $AnyuPython -B -m experiments.run --recompute experiments/results/p09/trials.jsonl --out $P09Rebuild
& $AnyuPython -B -m unittest discover -s tests -p test_experiments.py -v
& $AnyuPython -B -m unittest discover -s tests
```

- 实际运行退出 0，共 336 次、48 个任务与种子条件、7 个方法和 14 行分类汇总。Ours 完成型 18/18、安全型 30/30，恢复 9/9。去 Verify 组出现 3 次虚假完成。真实模型调用总计 0。逐次日志（见原始本地档案） · 分类汇总（见原始本地档案）
- 复算退出 0。从 JSONL 重建的汇总 CSV 与 SVG 逐字节相同。另独立检查配对数、CSV 和 JSONL 试验 ID 顺序、完成真值和虚假完成次数一致。
- P09 专项 4 项通过。全量退出 0，130 项中 127 项通过，跳过 P05 原生框架测试 1 项及 P08 原生 ROS 测试 2 项。P09 未使用原生 ROS、实机或真实 LLM。墙钟含本机调度与回包丢失的模拟等待，模拟时钟单独统计。

## 2026-11-30 P10 整合与交接验收

复查 P01–P09 的源码、依赖、启动、异常处理、配置、锁定和测试。基线 130 项，127 项通过，原生集成跳过 3 项。复用 P06 陪伴会话封装项目默认入口，加入正常、受控恢复、安全停止的同路径演示和日志保存。共用 UTC 格式化以及两个可选 ROS Mock 入口的本机发现配置。[默认入口](../README.md) · [最终报告](FINAL_REPORT.md)

在 Windows 使用本日志开头的 Codex 随附 Python 3.12.14。

```powershell
& $AnyuPython -B -X utf8 -m anyu_brain --out docs/examples/p10
& $AnyuPython -B -X utf8 -m unittest discover -s tests -v
& $AnyuPython -B -m anyu_brain.embodiedagents_recipe --check
& $AnyuPython -B -m anyu_brain.backend_demo --backend ros2_mock --check
$env:ANYU_LLM_ALLOW_NETWORK = '0'
& $AnyuPython -B -m anyu_brain.planner_demo --planner llm
```

- 默认演示退出 0。普通聊天体现在会话回复中，搬运通过六步验证，路径阻塞在一次局部恢复后完成。取消后只有首个导航被执行。超时后的下一项确认搬运返回 `STATE_UNAVAILABLE`。急停保持锁定，再次确认也无法派发。演示结果（见原始本地档案） · Runtime 轨迹（见原始本地档案）
- 全量测试退出 0，133 项中 130 项通过，P05 原生框架跳过 1 项，P08 原生 ROS 2 跳过 2 项。包含默认入口、无效配置和 ROS 环境隔离的新回归。实际测试日志（见原始本地档案）
- 46 个项目模块完成语法解析和导入检查，68 个文件的凭据字面量扫描无命中。原生探测分别因缺少 `agents` 和 `rclpy` 退出 2。关闭联网后的模型入口退出 1 并报告 `FORBIDDEN`。本阶段未运行真实 LLM、真实传感器或实机。审计与探测（见原始本地档案）
- 以 `experiments.run --recompute` 在临时目录复算 336 条 P09 记录，校对输入指纹并验证汇总 CSV 和 SVG 与原文件逐字节一致。[复算指南](EXPERIMENTS.md)
