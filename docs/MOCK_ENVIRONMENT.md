# 安域智生纯 Python Mock 家庭环境

P02 提供离线家庭状态和六项技能模拟。请求、结果、错误码沿用 [P01 技能契约](SKILL_CONTRACT.md)。命令行输出、快照和事件标记为 `mode=mock`，技能报文的证据来源标记为 `mock`。模拟结果只反映该测试场景的状态变化，真实机器人能力须另行验证。

## 启动和复现

从项目根目录使用 Python 3.10 或更高版本。代码只使用标准库，本轮实际验证版本为 Python 3.12.14。可用开发日志中的本机 Python 路径执行同样的命令。[开发日志](DEVELOPMENT_LOG.md)

```powershell
python -B -m anyu_brain.mock_demo
python -B -m anyu_brain.mock_demo --scenario success --event-log docs/examples/mock_success.jsonl
python -B -m anyu_brain.mock_demo --scenario timeout --event-log docs/examples/mock_timeout.jsonl
python -B -m unittest discover -s tests -v
```

默认路线从充电区读状态，进入客厅，检测并抓取 `toy-1`，前往书房，将玩具放到 `study_table`，最后完成模拟播报。成功总共报告七次调用，覆盖六项技能，最终夹爪为空。CLI 在第一条非 `completed` 结果处停止，并输出实际终态、最后一条 P01 结果和快照。成功退出码为 0，故障演示退出码为 1。

`--event-log` 将本次事件写成 UTF-8 JSONL。每条对应一个已记录的 P01 请求，用 `event_id` 与技能结果的 `evidence.reference` 关联。`dispatched=false` 表示在模拟派发前拒绝。`matched_fault` 表示命中的场景规则。事件记录区域和持物前后值，用来复查失败是否产生状态变化。[成功日志](examples/mock_success.jsonl) · [超时日志](examples/mock_timeout.jsonl)

## 家庭状态

| 初始项 | Mock 配置 |
| --- | --- |
| 可用区域 | 充电区 `charging_area`、客厅 `living_room`、书房 `study` |
| 台面 | 客厅桌 `living_room_table`、书房桌 `study_table` |
| 演示物品 | `toy-1`（名称 `玩具`）和 `toy-2`（名称 `toy`）是轻质玩具的场景记录。普通场景从客厅桌开始，台面占用场景将 `toy-2` 预置于书房桌。 |
| 机器人 | 起点为充电区，模拟电量 72%，相机在线，夹爪为空，急停关闭 |
| 模拟时钟 | 固定起点 `2026-11-29T06:00:00.000Z`。普通派发推进 100 毫秒，超时推进请求预算，前置拒绝不推进时钟。 |

导航成功后才更新区域，并返回 `map` 下的米制位置。检测只读取当前区域内未持有的物品。它保存一条独立的 `base_link` 观测，供抓取校验对象 ID 和位置。导航成功、检测失败和抓取结果都会使上次观测失效。抓取成功时物品从台面移入夹爪，合法放置成功后才移入目标台面并清空持物。已占用的台面拒绝放置并保留持物。播报只生成完成报文和事件。

## 固定故障场景

下列场景由可信测试调用方在初始化时选定。配置按步骤 ID 和技能匹配，并且使用固定输入，可复现同样的请求、结果、快照和事件。[场景配置](../anyu_brain/mock_scenarios.py)

| `--scenario` | 触发步骤 | 预期结果 |
| --- | --- | --- |
| `path_blocked` | `to-living-room` | `failed / PATH_BLOCKED` |
| `not_found` | `find` | `failed / NOT_FOUND` |
| `low_confidence` | `find` | `failed / LOW_CONFIDENCE`，模拟置信度 0.4 |
| `grasp_failure` | `pick` | `failed / SLIP`，玩具留在客厅桌 |
| `surface_occupied` | `place` | `failed / SURFACE_OCCUPIED`，夹爪保持持物 |
| `timeout` | `to-study` | `timed_out / TIMEOUT`，人工确认 |
| `cancelled` | `to-study` | `cancelled / CANCELLED` |
| `cancel_unconfirmed` | `to-study` | `unknown / CANCEL_UNCONFIRMED`，人工确认 |
| `camera_offline` | `find` | `rejected / CAPABILITY_UNAVAILABLE` |
| `stale_state` | `to-living-room` | `rejected / STALE_STATE`，冻结状态采样时间 |
| `low_battery` | `to-living-room` | `rejected / LOW_BATTERY`，模拟电量 10% |
| `estop` | `to-living-room` | `rejected / ESTOP_ACTIVE` |

急停、取消和待人工确认会锁定当前 Mock 实例的任务派发。诊断状态读取仍可用，且保留停止标记或过期时间。超时与取消未确认返回空结果数据，状态标为未知，恢复方式为人工确认。本轮将超时注入在模拟状态提交前，因此调试快照保留上次提交的区域和持物值。调用方仍须确认本次动作结果。

## Python 调用边界

- `MockBackend(scenario="success")` 建立独立场景。用 `backend.timestamp` 为请求填入模拟 UTC 时间。任务内的六项技能通过 `execute(request)` 调用，均接受 P01 的形状、权限、状态和前置校验。
- `observe_state(request)` 只接受 `get_robot_state`，用于初始读数或停止后的诊断。`snapshot()` 和 `events()` 返回调试数据副本。快照中物品的台面为 `null` 时，按夹爪持物记录确认位置。快照中的 `object_observation` 支持 P03 独立核对检测结果。
- 形状无效、时钟超前或同一场景重复使用 `request_id` 时，抛出可序列化的 `ContractError`。已形成完整技能报文的前置拒绝返回 `rejected`，带同一请求 ID 和明确错误码。
- `reset()` 由测试人员显式调用，重新建立相同场景的初始状态、时钟和空日志。它开始一次新的模拟运行，原运行中已停止的请求不会被继续执行。
