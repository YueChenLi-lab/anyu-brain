# P08 ROS 2 Mock 接口交接

以下接口为安域智生 P08 联调提案。工作区缺少队友确认的发行版、接口类型和节点名称。拟议测试环境是 Ubuntu 24.04、ROS 2 Jazzy 和 `rclpy 7.1.13`，接口包版本为 `anyu_mock_interfaces 0.1.0`。本机已通过纯 Python 及 ROS 报文替身验证。原生 ROS 编译与 DDS 往返待在已配置的 Jazzy 环境验证。[rclpy 7.1.13 发布](https://github.com/ros2/rclpy/releases/tag/7.1.13) · [拟议接口包](../ros2/anyu_mock_interfaces/package.xml)

## 执行入口与配置

P08 在应用启动时选择 `RuntimeBackend` 实现。 `mock` 为纯 Python 默认值，`ros2_mock` 使用同一个 Planner、Runtime、Skill Registry 和独立验证逻辑。后端由启动参数或本地配置选择。配置只接受这两个选项。原生入口采用 ROS 域 78、Fast DDS、本地发现、私有 Mock 会话命名空间和固定端点。只编排内存 Mock，系统没有实机可选后端。ROS 类型只在加载原生入口时导入。[默认配置](../config/ros2_backend.json) · [后端切换入口](../anyu_brain/backend_demo.py) · [Jazzy 发现配置](https://github.com/ros2/ros2_documentation/blob/jazzy/source/Tutorials/Advanced/Improved-Dynamic-Discovery.rst)

每次本地运行的 `mock_id` 使用 32 位小写十六进制字符串。命名空间为 `/anyu_p08_mock/run_<mock_id>`。客户端和服务器校验会话 ID。原生启动清除外部 DDS 发现节点和配置文件变量，拒绝意外的 RMW 实现，并禁用 ROS 全局参数和重映射。现场系统部署需要另行确认网络和操作授权。

## 拟议端点和技能

| 相对端点 | ROS 接口 | 用途 |
| --- | --- | --- |
| `run_skill` | `anyu_mock_interfaces/action/RunSkill` | 导航、检测、抓取、放置、播报。共享一个独占技能槽 |
| `query_state` | `anyu_mock_interfaces/srv/QueryState` | 执行 P01 状态查询，短调用，占用同一技能槽 |
| `observe` | `anyu_mock_interfaces/srv/Observe` | 只读的初始、前置和独立验证快照。运行过程中可读取诊断状态 |

Action 目标和 `QueryState` 请求以 `mock_id`、`execution_id` 携带有界 `request_json`，结果回显前两项并返回 `result_json`。ROS 类型限制载荷为 16384 字符，适配器同时检查 UTF-8 字节上限。JSON 必须符合 P01 `schema_version=1.0`，禁止未知字段、重复键和非有限数值。`execution_id` 等于 P01 `request_id`，结果再检查 `task_id`、`step_id`、技能名、时间和错误码。ROS Action UUID 每次派发唯一，用于绑定原生反馈、终态和取消。接口文件和 JSON 示例可直接用于双方编解码测试。[RunSkill](../ros2/anyu_mock_interfaces/action/RunSkill.action) · [QueryState](../ros2/anyu_mock_interfaces/srv/QueryState.srv) · [Observe](../ros2/anyu_mock_interfaces/srv/Observe.srv) · [P01 报文和示例](SKILL_CONTRACT.md)

| P01 技能 | 参数 → 结果数据 | 独占资源与 Verify 证据 |
| --- | --- | --- |
| `navigate_to` | `target_zone` → `arrived`、`pose` | 底盘和移动空间。验证实际语义区域及持物一致性。到达坐标由结果提供，需按 P01 校验 |
| `find_object` | `object_name` → `found`、`object_id`、`pose_3d`、`confidence` | 摄像头观测。独立读回同一对象、置信度、坐标、区域和时间 |
| `pick_object` | `object_id`、`pose_3d` → `grasped` | 机械臂、夹爪和底盘静止区域。持物 ID 及夹爪由独立状态验证，坐标取自本次验证过的检测 |
| `place_object` | `target_surface` → `placed` | 机械臂、夹爪和底盘静止区域。验证空夹爪、目标台面上的准确物品及所在区域 |
| `speak` | `text`、`tone` → `finished` | 播报资源。Mock 以独立回读的完成记录验证 |
| `get_robot_state` | `category` → 完整 `RobotState` | 只读状态源。对照独立快照检查字段一致性 |

P08 Runtime 串行调度，Mock 服务端也串行接受技能并拒绝重复执行 ID。团队联调时需逐项确认资源占用和释放时点，尤其是操作过程中底盘静止、停止确认以及放置证据。

## 坐标、时钟和状态

语义区域和桌面沿用 `living_room`、`study`、`charging_area`、`living_room_table` 和 `study_table`。导航结果的 Mock 位置在 `map`，抓取检测在 `base_link`。`Pose3D` 包含有限的 `x/y/z`、`frame_id`、固定单位 `m` 和 `observed_at`。夹爪姿态由底层决定。P01 允许清单和 Preflight 继续检查坐标、对象身份和位姿时效。

`RobotState` 包含 `battery`（百分比）、`zone`、`holding`、`gripper`、`estop`、`online`、`camera_online`、`observed_at`、`state_consistency`。`category` 可取 `all`、`battery`、`zone`、`holding`、`status`，各类别均返回完整快照。未知值沿用 P01 `null`、`unknown` 和一致性枚举，由 Preflight 拒绝不满足动作条件的快照。

`Observe` 回显 `mock_id`、`call_id`、`task_id` 和 `execution_id`，并返回 `sent_at` 与 `snapshot_json`。初始和前置读取的 `execution_id` 为空字符串。快照包含 `clock_at`、`state`、`available_skills`、`evidence`、`object_observation`、`object_surfaces`、`speech_finished`。本次 Verify 带执行 ID，只接受最近一次同任务、同执行 ID 且确实执行完成后的独立读数。证据包含来源、参考 ID、观测时间。服务可用性与服务器声明的能力取交集。

所有时间戳采用以 `Z` 结尾的 RFC 3339 UTC 字符串。`sent_at` 来自本机墙钟，`clock_at` 和 P01 时间字段使用 Mock 虚拟时钟。适配器检查传输快照的相关性、2 秒墙钟有效期、600 毫秒读取上限和虚拟时钟回退。超限或无法读取时交付未知状态。P01 检查 Mock 状态最大时效 2 秒、检测位姿 3 秒和运动电量 20%，这些数值用于本轮仿真。

## 反馈、结果和取消

| 条件 | P01 或 Runtime 行为 |
| --- | --- |
| `Observe` 服务缺失、快照断连或报文失效 | `STATE_UNAVAILABLE`，拒绝后续派发 |
| 快照标记冲突或 P01 状态观测过期 | `STATE_CONFLICT` 或 `STALE_STATE`。已经发出的有副作用动作未通过 Verify 时，停止并要求人工复核 |
| 尚未提交且 Action 或状态技能不可用，或 ROS 明确拒绝目标 | `rejected/CAPABILITY_UNAVAILABLE`。Action 拒绝响应只证明未接收，具体错误使用 P01 结果传回 |
| 同一 Action UUID、会话 ID 和执行 ID 的 `running` 反馈 | 在轨迹记为 `accepted`。缺失进度时仍可等待可信终态及独立 Verify |
| `SUCCEEDED` 与合规的 `completed/OK` | 进入独立 Verify |
| `ABORTED` 与合规的 P01 失败、拒绝、超时或未知结果 | 保留 P01 错误码，例如 `PATH_BLOCKED`、`NOT_FOUND`、`LOW_CONFIDENCE`、`SLIP`、`SURFACE_OCCUPIED` |
| 派发后终态丢失、配对失败或 ROS 与 P01 状态矛盾 | `unknown/EXECUTION_UNKNOWN` 或 Runtime `timed_out/TIMEOUT`，停止自动调度 |
| 匹配 UUID 的取消回执、`CANCELED` 终态及同一执行的 `cancelled/CANCELLED` 与 `stopped=true` | 才确认取消。Mock 保证该调用此后无副作用 |
| 取消被拒绝、仅处于 `CANCELING`、在宽限期内未收到停止终态，或收到完成终态 | `unknown/CANCEL_UNCONFIRMED`，停止后续派发并要求人工复核。已提交的 Mock 目标可能仍产生本次效果 |

超时即使收到取消确认也保留 `timed_out/TIMEOUT`。`query_state` 是非取消型只读 Service。RPC 等待结束和取消停止属于独立事件。实现参照固定版本 ActionClient/ActionServer、Jazzy 的目标状态和取消返回码。[7.1.13 ActionClient](https://github.com/ros2/rclpy/blob/7.1.13/rclpy/rclpy/action/client.py) · [7.1.13 ActionServer](https://github.com/ros2/rclpy/blob/7.1.13/rclpy/rclpy/action/server.py) · [Jazzy GoalStatus](https://github.com/ros2/rcl_interfaces/blob/jazzy/action_msgs/msg/GoalStatus.msg) · [Jazzy CancelGoal](https://github.com/ros2/rcl_interfaces/blob/jazzy/action_msgs/srv/CancelGoal.srv)

## 验收命令

项目根目录的默认离线入口验证状态查询和六步搬运。

```powershell
python -B -m anyu_brain.backend_demo --config config/ros2_backend.json
python -B -m unittest discover -s tests -p test_ros2_backend.py -v
```

在已配好 colcon、ROSIDL、Fast DDS 和 `rclpy 7.1.13` 的 Ubuntu 24.04 Jazzy 主机，从相同项目根目录构建工作区本地 overlay。构建命令待在目标主机运行。[Jazzy 接口生成教程](https://github.com/ros2/ros2_documentation/blob/jazzy/source/Tutorials/Intermediate/Creating-an-Action.rst)

```bash
source /opt/ros/jazzy/setup.bash
colcon --log-base .ros2-p08/log build --base-paths ros2 \
  --build-base .ros2-p08/build --install-base .ros2-p08/install \
  --packages-select anyu_mock_interfaces
source .ros2-p08/install/setup.bash
ros2 interface show anyu_mock_interfaces/action/RunSkill
ros2 interface show anyu_mock_interfaces/srv/QueryState
ros2 interface show anyu_mock_interfaces/srv/Observe
python3 -B -m anyu_brain.backend_demo --backend ros2_mock --check
ANYU_RUN_ROS2_MOCK=1 python3 -B -m unittest discover -s tests -p test_ros2_backend.py -v
```

原生测试在隔离域自动启动 Mock 服务端和客户端。手动跨进程复验时，在两个终端分别加载上述 overlay。由第一个终端生成会话 ID 并启动服务端。

```bash
MOCK_ID="$(python3 -c 'from uuid import uuid4; print(uuid4().hex)')"
printf '%s\n' "$MOCK_ID"
python3 -B -m anyu_brain.ros2_mock_server --mock-id "$MOCK_ID"
```

第二个终端读取第一个终端显示的会话 ID，再启动同一验收用例。

```bash
read -r MOCK_ID
python3 -B -m anyu_brain.backend_demo --backend ros2_mock --mock-id "$MOCK_ID"
```

Mock 服务端 `--fault` 支持 `missing_observe`、`goal_rejected`、`no_feedback`、`timeout`、`confirm_cancel`、`cancel_unconfirmed`、`conflicting_state` 和 `stale_state`。原生故障测试覆盖上述场景，其中取消场景会在目标接收后发出取消。Windows 实际通过 11 个 P08 离线契约测试并跳过 2 个 P08 原生测试。客户端检查和服务端启动均因 `ModuleNotFoundError: No module named 'rclpy'` 退出 2，WSL 探测返回 `Wsl/E_ACCESSDENIED`。原生 ROSIDL 构建或 DDS 往返仍待复验。[开发日志](DEVELOPMENT_LOG.md) · [共享用例和故障测试](../tests/test_ros2_backend.py)

## 真机联调前双方确认

- 队友确认 ROS 2 发行版、RMW、接口包版本和实际 Action/Service 名称，明确由谁提供语义区域、台面到地图的映射。
- 对齐 `map`、`odom`、`base_link`、视觉帧、时间同步和 TF 转换时点。确认定位、抓取、放置与夹持的独立证据来源、更新频率、超时和可信阈值。
- 确认目标去重与重启后执行 ID 规则，底盘和机械臂互斥，以及取消确认、急停锁定和人工复核责任。收到取消回执后的机械停稳判定及停止时限由底层团队提供。
- 首先用固定版本和隔离仿真完成上述往返及每种故障测试。实机联调需现场操作员与硬件保护就绪，并获得单独授权。
