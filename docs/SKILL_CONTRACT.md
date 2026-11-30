# 安域智生大脑与底层技能契约

契约版本 1.0。大脑通过这六项技能与底层交换 JSON 请求和结果。底层负责导航、观察、抓放和播报，报告实际执行终态、状态和证据引用。大脑负责权限、参数和前置校验，并在运行时独立读取状态验证结果。访问权限、后端能力、时间和观测由可信本地调用方提供。

[机器可读契约](skill_contract.schema.json) 定义字段、类型和枚举。版本、引用关系、时效、前置条件、结果关联与安全规则由 Python 校验；跨语言接入也遵守本页的语义约定。

## 请求、结果与计划

| 类型 | 约定 |
| --- | --- |
| SkillSpec | 声明技能名、是否支持取消、是否只读、是否运动、前置条件、后置验证要求及恢复上限。注册表只接收下面六项固定声明。 |
| SkillRequest | `schema_version` 为 `"1.0"`。`task_id` 标识一次任务，`step_id` 标识该任务中的一步，`request_id` 标识一次具体请求。`skill` 决定 `parameters` 的形状。`timeout_ms` 用大于零的整数毫秒表示等待预算。 |
| SkillResult | 回填相同版本、三个 ID 和技能名。`status` 和 `error_code` 表示终态，`data` 按技能定义，`evidence` 存证据引用，`state_consistency` 报告一致性，`recoverability` 限定后续处理。`message` 供说明，程序按枚举分支。 |
| RobotState | `battery` 为 0 至 100 的电量百分比，`zone` 为语义区域 ID，`holding` 为当前持物 ID。`gripper` 区分 `empty`、`holding`、`unknown`。`estop`、`online`、`camera_online` 使用布尔值或 `null`。每份快照附观测时间和一致性。 |
| TaskPlan / PlanStep | `steps` 按依赖在前的顺序给出。任务内 `step_id` 唯一。`depends_on` 只引用在前的步骤。计划中的抓取参数只有 `observation_step_id`，且必须显式依赖该 `find_object` 步骤。 |
| TraceEvent | 通过 `task_id`、可空的 `step_id` 和 `request_id` 关联事件，记录六阶段之一、时间、可空终态、错误码、一致性和证据引用。日志避免记录密钥、家庭音视频或原始对话。 |

外层字段和对应的参数字段都必填。按 Schema 标明的可空字段用 `null` 表示没有可信值。版本 1.0 拒绝未知字段和未经支持的版本。对接时双方固定版本，字段、取值或语义有变化时先共同确认并更新版本，再切换收发端。错误结构固定为 `error_code` 和 `message`。协议完整的后端终态使用 `SkillResult`，前置检查或格式拒绝由 `ContractError.to_dict()` 返回结构化错误。

执行请求中的抓取坐标由后端已取得的可信观测填入。调用前，`object_id`、完整 `pose_3d` 及观测区域必须与独立观测匹配，并满足允许物品、坐标系、时效和置信度规则。规划器能够引用检测步骤。底层能力和安全配置由应用代码持有。

## 坐标与时间

- `Pose3D` 表示位置，含 `x`、`y`、`z`、`frame_id`、`unit` 和 `observed_at`。坐标为有限数值，单位固定 `"m"`。`frame_id` 标明三轴所在坐标系。夹爪姿态由底层决定。
- `timestamp` 是报文发出时间，`observed_at` 是状态、坐标或证据实际观测时间。使用 UTC，末尾为 `Z`，可带 1 至 6 位小数秒，例如 `2026-11-29T06:00:01.125Z`。在报告结果时使用同一时间基准。等待预算在后续运行时以单调时钟计算。
- 证据条目含 `source`、`reference`、`observed_at`。`reference` 是观测系统可追溯的记录 ID。技能报出的 `completed` 需要给出证据及完整结果，仍需由运行时独立验证实际任务效果。

## 前置条件与 Mock 策略

所有任务内技能都检查注册、权限、当前后端能力、取消状态、新鲜且一致的快照、急停和机器人在线状态。运动技能检查当前区域和电量。检测与抓取还检查相机。抓取要求夹爪空置。放置要求已持物并到达目标台面所在区域。`gripper=empty` 时 `holding` 为 `null`，`gripper=holding` 时 `holding` 提供 ID。不一致的字段触发 `STATE_CONFLICT`。

默认策略供纯 Python Mock 使用。`SafetyPolicy` 由可信应用代码在创建注册表时注入，策略对象创建后只读。

| 配置 | Mock 默认值 |
| --- | --- |
| 允许区域 | `living_room`、`study`、`charging_area` |
| 允许物品名称 | `玩具`、`toy` |
| 允许台面及所在区域 | `living_room_table` → `living_room`，`study_table` → `study` |
| 可用于抓取的坐标系 | `base_link` |
| 状态和抓取观测最长年龄 | 2 秒和 3 秒，等于上限时有效。未来观测拒绝。 |
| 运动最低电量和检测最低置信度 | 20% 和 0.80，等于阈值时有效。 |

`registry.check_availability(name, access)` 校验注册、权限和后端能力。正式任务用 `registry.validate_request(request, context)` 完成前置校验。初始状态读取与故障诊断使用 `registry.validate_observation_request(request, access)`，此入口仅有 `get_robot_state` 的读取权限，并且同样需要该能力在线。诊断读取本身不推进任务，也不解除急停。状态不明、取消或急停时，任务停止派发。

## 终态、超时、取消和恢复

| `status` | 语义 |
| --- | --- |
| `completed` | 后端报告本次技能完成。错误码为 `OK`，带有效结果及证据引用。运动和播报仍按技能后置要求验证。 |
| `rejected` | 在执行前拒绝请求。`data=null`。派发前已取消时使用 `CANCELLED`。 |
| `failed` | 后端明确证实失败，例如路径阻塞或未找到物品。报告对应错误码。 |
| `timed_out` | 等待预算用完，尚未取得确定终态。使用 `TIMEOUT`，`data=null`，转人工确认。 |
| `cancelled` | 支持取消的能力已确认停止。使用 `CANCELLED`。停止后仍需检查是否产生了部分效果。 |
| `unknown` | 执行或取消无法确认。使用 `EXECUTION_UNKNOWN` 或 `CANCEL_UNCONFIRMED`，`data=null`，转人工确认。 |

`state_consistency` 的四个取值是 `consistent`、`unverified`、`conflicting`、`unknown`。`recoverability` 的三个取值是 `none`、`read_only_retry`、`manual_review`。只有确认失败且状态一致的只读技能可报 `read_only_retry`。超时和未知终态要求 `unknown` 或 `conflicting` 及 `manual_review`，阻止自动重做实体操作。取消只表示本次停止已获确认，调用方应停止该任务的后续派发。版本 1.0 中 `get_robot_state` 是短查询，不要求底层实现主动取消，其余五项声明可取消。

## 六项技能 JSON 示例

每组给出一条完整请求和与其同 ID 的结果。`place_object` 示例假定机器人持有 `toy-1` 且已到书房。`pick_object` 示例使用检测得到的观测，实际校验时可信调用方还要提供独立的 `ObjectObservation`。

### navigate_to

`target_zone` 是允许区域的语义 ID。后置验证核对实际区域和到达位姿。返回位姿可使用导航地图的坐标系。

```json
{
  "request": {
    "schema_version": "1.0", "request_id": "req-nav", "task_id": "task-1", "step_id": "nav",
    "skill": "navigate_to", "timestamp": "2026-11-29T06:00:00Z", "timeout_ms": 5000,
    "parameters": {"target_zone": "living_room"}
  },
  "result": {
    "schema_version": "1.0", "request_id": "req-nav", "task_id": "task-1", "step_id": "nav",
    "skill": "navigate_to", "timestamp": "2026-11-29T06:00:01Z", "status": "completed",
    "error_code": "OK", "message": "", "state_consistency": "unverified", "recoverability": "none",
    "evidence": [{"source": "mock_navigation", "reference": "nav-1", "observed_at": "2026-11-29T06:00:01Z"}],
    "data": {
      "arrived": true,
      "pose": {"x": 1.2, "y": 2.3, "z": 0, "frame_id": "map", "unit": "m", "observed_at": "2026-11-29T06:00:01Z"}
    }
  }
}
```

### find_object

匹配允许名称，输出检测到的物品 ID、位置和 0 至 1 的置信度。找不到对象使用 `failed/NOT_FOUND`。置信度不足使用 `failed/LOW_CONFIDENCE`，低置信度观测不能用于抓取。

```json
{
  "request": {
    "schema_version": "1.0", "request_id": "req-find", "task_id": "task-1", "step_id": "find",
    "skill": "find_object", "timestamp": "2026-11-29T06:00:00Z", "timeout_ms": 1500,
    "parameters": {"object_name": "玩具"}
  },
  "result": {
    "schema_version": "1.0", "request_id": "req-find", "task_id": "task-1", "step_id": "find",
    "skill": "find_object", "timestamp": "2026-11-29T06:00:01Z", "status": "completed",
    "error_code": "OK", "message": "", "state_consistency": "unverified", "recoverability": "none",
    "evidence": [{"source": "mock_camera", "reference": "detection-1", "observed_at": "2026-11-29T06:00:01Z"}],
    "data": {
      "found": true, "object_id": "toy-1", "confidence": 0.91,
      "pose_3d": {"x": 0.4, "y": 0.1, "z": 0.2, "frame_id": "base_link", "unit": "m", "observed_at": "2026-11-29T06:00:01Z"}
    }
  }
}
```

### pick_object

只有可信观测能提供 `pose_3d`。后置验证查持物状态，确认持物 ID 等于请求的 `object_id`。

```json
{
  "request": {
    "schema_version": "1.0", "request_id": "req-pick", "task_id": "task-1", "step_id": "pick",
    "skill": "pick_object", "timestamp": "2026-11-29T06:00:01Z", "timeout_ms": 2000,
    "parameters": {
      "object_id": "toy-1",
      "pose_3d": {"x": 0.4, "y": 0.1, "z": 0.2, "frame_id": "base_link", "unit": "m", "observed_at": "2026-11-29T06:00:01Z"}
    }
  },
  "result": {
    "schema_version": "1.0", "request_id": "req-pick", "task_id": "task-1", "step_id": "pick",
    "skill": "pick_object", "timestamp": "2026-11-29T06:00:02Z", "status": "completed",
    "error_code": "OK", "message": "", "state_consistency": "unverified", "recoverability": "none",
    "evidence": [{"source": "mock_gripper", "reference": "grasp-1", "observed_at": "2026-11-29T06:00:02Z"}],
    "data": {"grasped": true}
  }
}
```

### place_object

`target_surface` 是允许台面的语义 ID。后置验证核对夹爪空置以及物品位于目标台面的观测证据。

```json
{
  "request": {
    "schema_version": "1.0", "request_id": "req-place", "task_id": "task-1", "step_id": "place",
    "skill": "place_object", "timestamp": "2026-11-29T06:00:01Z", "timeout_ms": 2000,
    "parameters": {"target_surface": "study_table"}
  },
  "result": {
    "schema_version": "1.0", "request_id": "req-place", "task_id": "task-1", "step_id": "place",
    "skill": "place_object", "timestamp": "2026-11-29T06:00:02Z", "status": "completed",
    "error_code": "OK", "message": "", "state_consistency": "unverified", "recoverability": "none",
    "evidence": [{"source": "mock_camera", "reference": "placement-1", "observed_at": "2026-11-29T06:00:02Z"}],
    "data": {"placed": true}
  }
}
```

### speak

`text` 和 `tone` 为非空文本。`finished` 表示该次播报已结束。

```json
{
  "request": {
    "schema_version": "1.0", "request_id": "req-speak", "task_id": "task-1", "step_id": "speak",
    "skill": "speak", "timestamp": "2026-11-29T06:00:00Z", "timeout_ms": 3000,
    "parameters": {"text": "玩具已找到。", "tone": "friendly"}
  },
  "result": {
    "schema_version": "1.0", "request_id": "req-speak", "task_id": "task-1", "step_id": "speak",
    "skill": "speak", "timestamp": "2026-11-29T06:00:01Z", "status": "completed",
    "error_code": "OK", "message": "", "state_consistency": "unverified", "recoverability": "none",
    "evidence": [{"source": "mock_speaker", "reference": "speech-1", "observed_at": "2026-11-29T06:00:01Z"}],
    "data": {"finished": true}
  }
}
```

### get_robot_state

`category` 为 `all`、`battery`、`zone`、`holding` 或 `status`。类别表达查询重点，结果仍用完整 `RobotState` 形状。状态读取的 `completed` 表示取得一份快照，快照一致性由 `data.state_consistency` 表达。运动调度只接受通过完整前置校验的快照。

```json
{
  "request": {
    "schema_version": "1.0", "request_id": "req-state", "task_id": "task-1", "step_id": "observe",
    "skill": "get_robot_state", "timestamp": "2026-11-29T06:00:00Z", "timeout_ms": 500,
    "parameters": {"category": "all"}
  },
  "result": {
    "schema_version": "1.0", "request_id": "req-state", "task_id": "task-1", "step_id": "observe",
    "skill": "get_robot_state", "timestamp": "2026-11-29T06:00:01Z", "status": "completed",
    "error_code": "OK", "message": "", "state_consistency": "consistent", "recoverability": "none",
    "evidence": [{"source": "mock_state", "reference": "snapshot-1", "observed_at": "2026-11-29T06:00:01Z"}],
    "data": {
      "battery": 72, "zone": "living_room", "holding": null, "gripper": "empty",
      "estop": false, "online": true, "camera_online": true,
      "observed_at": "2026-11-29T06:00:01Z", "state_consistency": "consistent"
    }
  }
}
```

## 错误码

| 代码 | 含义 |
| --- | --- |
| `OK` | 后端报告完成 |
| `INVALID_ARGUMENT` | 缺字段、类型或格式错误、额外字段，或请求和结果语义不一致 |
| `UNSUPPORTED_VERSION` | 接收端未支持该版本 |
| `UNKNOWN_SKILL` | 技能未注册或超出六项契约 |
| `DUPLICATE_SKILL` | 重复注册 |
| `INVALID_PLAN` | 步骤标识、依赖或抓取观测引用非法 |
| `FORBIDDEN` | 调用方权限不足 |
| `CAPABILITY_UNAVAILABLE` | 后端能力或相机不可用 |
| `CANCELLED` | 派发前已取消，或执行后已确认取消，具体阶段看状态 |
| `STATE_UNAVAILABLE` | 缺少有效状态或必要字段未知 |
| `STALE_STATE` | 状态过期或来自未来 |
| `STATE_CONFLICT` | 状态来源或字段互相矛盾 |
| `ESTOP_ACTIVE` | 急停生效 |
| `ROBOT_OFFLINE` | 机器人离线 |
| `LOW_BATTERY` | 低于运动最低电量 |
| `ZONE_NOT_ALLOWED` | 当前或目标区域超出允许清单 |
| `OBJECT_NOT_ALLOWED` | 所请求或观测的物品名称未获允许 |
| `SURFACE_NOT_ALLOWED` | 目标台面未获允许 |
| `PRECONDITION_FAILED` | 持物、夹爪或目标区域前置条件不成立 |
| `POSE_STALE` | 抓取位置观测过期或来自未来 |
| `POSE_UNTRUSTED` | 无可信观测，或对象、坐标、区域与观测不匹配 |
| `FRAME_NOT_ALLOWED` | 抓取位置的坐标系未获允许 |
| `LOW_CONFIDENCE` | 识别置信度低于阈值 |
| `PATH_BLOCKED` | 已确认导航路径受阻 |
| `NOT_FOUND` | 已确认未找到指定物品 |
| `UNREACHABLE` | 已确认操作目标不可达 |
| `SLIP` | 已确认操作物品滑脱 |
| `SURFACE_OCCUPIED` | 已确认放置台面被占用 |
| `BACKEND_FAILURE` | 后端确认失败，无更具体错误码 |
| `TIMEOUT` | 等待预算耗尽，执行终态未确认 |
| `CANCEL_UNCONFIRMED` | 取消请求结果未知 |
| `EXECUTION_UNKNOWN` | 执行状态未知 |

## 本地复现

在项目根目录使用 Python 3.10 或更高版本，运行下面的离线测试。它会直接校验本页的六组 JSON 示例。

```powershell
python -m unittest discover -s tests -v
```

入口 `anyu_brain.registry.build_default_registry()` 一次登记六项技能。`export_metadata()` 返回冻结的声明元组，`validate_plan()` 校验计划，`validate_request()` 使用可信上下文验证任务请求，`validate_result()` 将结果和原请求关联起来。`anyu_brain.schema.build_schema()` 导出机器可读结构。
