# 安域智生六阶段闭环 Runtime

P03 通过固定计划和离线 Mock 执行一次可追溯的家庭任务。计划使用 P01 的 `TaskPlan` 和 `PlanStep`。Planner 只收到状态副本并提出计划。Runtime 持有异步后端接口，负责校验、派发、验证和停止。[技能契约](SKILL_CONTRACT.md) · [Mock 环境](MOCK_ENVIRONMENT.md)

## 启动和结果

从项目根目录运行下列命令。使用 Python 3.10 或更高版本和标准库，实际验收在 Windows 的 Python 3.12.14 上执行。本机解释器路径见开发日志。[开发日志](DEVELOPMENT_LOG.md)

```powershell
python -B -m anyu_brain.runtime_demo
python -B -m anyu_brain.runtime_demo --scenario success --trace docs/examples/runtime_success.jsonl
python -B -m anyu_brain.runtime_demo --scenario not_found --trace docs/examples/runtime_not_found.jsonl
python -B -m anyu_brain.runtime_demo --scenario timeout --trace docs/examples/runtime_timeout.jsonl
python -B -m unittest discover -s tests -v
```

| 场景 | 终态 | 可检查结果 |
| --- | --- | --- |
| `success` | `completed / OK`，退出码 0 | 六步通过独立验证，玩具在书房桌，夹爪为空 |
| `not_found` | `failed / NOT_FOUND`，退出码 1 | 刷新状态后重试一次检测，预算用尽后停止 |
| `timeout` | `timed_out / TIMEOUT`，退出码 1 | 去书房的动作未获验证，输出人工确认要求，保留已验证步骤 |

成功轨迹（见原始本地档案） · 只读恢复轨迹（见原始本地档案） · 超时轨迹（见原始本地档案）

## 状态机

```mermaid
stateDiagram-v2
    [*] --> Observe
    Observe --> Plan: 初始状态可用
    Observe --> Preflight: 后续步骤或恢复后重试
    Plan --> Preflight: 有效计划
    Preflight --> Execute: 安全检查通过
    Execute --> Verify: 后端报告完成
    Verify --> Observe: 步骤验证通过且有后续步骤
    Preflight --> Recover: 步骤被拒绝或停止
    Execute --> Recover: 失败、取消或超时
    Verify --> Recover: 状态缺失或后置条件不符
    Recover --> Observe: 预算内重读或替换计划后缀
    Observe --> Terminal: 观测不可用或任务停止
    Plan --> Terminal: 计划无效或任务停止
    Verify --> Terminal: 全部步骤已验证
    Recover --> Terminal: 停止或要求人工确认
    Terminal --> [*]
```

| 阶段 | 行为 |
| --- | --- |
| Observe | 读取时效有效的一致状态及所需观测。发现急停、取消、状态冲突、缺失或过期即停止。 |
| Plan | 接收固定 Planner 产生的计划。校验任务 ID、步数上限、技能、参数、顺序依赖和抓取的检测引用。 |
| Preflight | 复用 P01 注册表和确定性安全规则，检查权限、设备能力、状态时效、目标许可、电量及技能前提。抓取位置来自已独立验证的检测步骤，并且须匹配当前后端观测。 |
| Execute | 异步派发单个请求，记录执行 ID、有效等待预算、反馈和取消确认。Runtime 独占后端的任务派发，串行化所有技能，底盘与机械臂不会并发。 |
| Verify | 另行读取状态和证据。验证导航区域和持物状态、检测对象与位置、抓取后的持物、放置后的空夹爪与物品实际台面，以及播报回执。证据必须在执行后获取。 |
| Recover | 根据错误码、技能副作用、状态一致性和预算决定刷新后重读、局部重规划、停止或人工确认。 |

## 时限、停止与恢复

默认计划最多 16 步，任务总时限 5 秒，共用 1 次恢复预算，取消确认最多等待 100 毫秒。任务时限和每次派发时限使用事件循环的单调时钟。有效派发预算取当前步骤预算和任务剩余预算的较小值。等待取消确认的有限收尾可能延伸到总时限之后，其间停止新派发。Mock 状态时效使用固定起点的模拟 UTC 时钟。

`Runtime.run(task_id, planner, cancel=event)` 接受调用方的 `asyncio.Event`。派发前已取消则直接停止。执行中只有后端明确确认本次执行已停止并且不会再产生效果时，才记为已确认取消。物理动作超时、未确认取消、执行状态未知或后置验证失败时阻止后续派发并要求人工确认。已收到的迟到结果也不会恢复旧任务。急停和人工确认锁在同一 Runtime 实例内保持。模拟场景复位属于独立的人工测试操作。

每个任务 ID 在一个 Runtime 实例内只接收一次。每次后端调用使用独立执行 ID。已派发且有副作用的步骤 ID 在该任务内禁止再次派发。确认失败、状态一致且后端允许重读的只读步骤可占用恢复预算，重试前刷新观测。可选 `replan` 规则只在导航确认为 `PATH_BLOCKED` 且状态一致时使用，规则只接收未验证的后缀。Runtime 保留已验证前缀，拒绝重新引入已派发的副作用步骤，并重新校验整个合并计划。

## 模块和轨迹

- `runtime.py` 维护阶段、任务边界和派发权。`runtime_backend.py` 定义异步后端契约，`mock_runtime_backend.py` 将 P02 后端接入该契约。
- `safety_guard.py` 接入 P01 前置校验。`verifier.py` 读取独立证据验证后置条件。`recovery_policy.py` 返回有限恢复决定。
- `trace_logger.py` 收集事件并导出 JSONL。每条记录包括阶段、任务与步骤 ID、执行 ID、错误码、结果一致性、单调耗时、参数字段摘要和必要状态。验证证据记录规范化来源、引用 SHA-256 和观测时间。调用方使用不含隐私的业务 ID。
- `TaskReport` 只将通过独立验证的步骤加入 `verified_steps`。候选计划、完整参数、播报原文、凭据、后端自由文本和原始图像均不写入运行轨迹。

当前仅验证独占的进程内 Mock 后端。Mock 的状态和证据来源可用于验证调度逻辑，真实后端仍须提供独立状态源、可靠的取消确认及硬件保护。
