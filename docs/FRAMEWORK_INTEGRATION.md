# 安域智生 EmbodiedAgents 文本集成

P05 把 EmbodiedAgents 的文本触发组件接到 P04 Planner 和 P03 Runtime。默认 recipe 提供只读的 Mock 状态查询。显式选择助手模式后，同一 Runtime 还可处理聊天、澄清和搬运。每个启动实例拥有一个 Runtime 和一个进程内 Mock。[Runtime](RUNTIME.md) · [Planner](PLANNER.md)

## 版本与接口证据

当前项目目录没有 P00 的定版记录。本轮依据 EMOS v0.8.0 官方配套表选定下列版本，并用 ROS 2 Jazzy 发布状态页交叉核对。目标环境为已经装配好的 Ubuntu 24.04 和 ROS 2 Jazzy。[官方配套表](https://github.com/automatika-robotics/emos/releases/tag/v0.8.0) · [Jazzy 发布状态](https://repo.ros2.org/status_page/ros_jazzy_default.html?q=GRAY)

| 包 | Manifest 固定版本 | Jazzy Noble 发布版本 |
| --- | --- | --- |
| `automatika_embodied_agents` | `0.8.0` | `0.8.0-1noble` |
| `automatika_ros_sugar` | `0.8.2` | `0.8.2-1noble` |

启动检查通过 ament 索引读取当前 overlay 的 `package.xml` 并核对版本。锁定粒度是上述 ROS 包发布版本。源码 commit 映射待核实。[依赖锁](../anyu_brain/embodiedagents.lock.json)

- `agents.components.component_base.Component` 和 `agents.ros.Topic` 接收 `String` 输入。将该输入设为 `trigger`，框架在文本到达时调用 `_execution_step()`，通过 `trig_callbacks` 取数据。[EmbodiedAgents 0.8.0 自定义组件](https://agents.automatikarobotics.com/development/custom_component.html)
- `agents.ros.component_action` 注册无参数的 `get_robot_state`。方法按 `ActionReturnType` 返回布尔值和结构化 JSON 文本。文本入口与只读动作都经 Runtime 的安全检查和独立验证。[EmbodiedAgents 0.8.0 组件动作](https://agents.automatikarobotics.com/development/component_actions.html)
- `publishers_dict` 将结果发到固定反馈主题。`Launcher.add_pkg()` 以进程内方式启动单个组件，ROS 回调共享一个 asyncio 事件循环和任务状态。[Sugarcoat 0.8.2 组件指南](https://sugarcoat.automatikarobotics.com/development/custom_component.html)

项目订阅 `/anyu/p05/text` 并发布 `/anyu/p05/feedback`，消息类型均为 `std_msgs/msg/String`。输入为自然语言文本，输出为包含 `kind`、`status`、`error_code`、`state` 和 Runtime 结果的 JSON。状态字段仅在 `read-state` 步骤验证通过后返回。底层技能的请求和结果保持 P01 格式。

领域上下文来自同一 Mock 的台面位置和 P03 新采集的机器人状态。助手模式默认由 P04 确定性规划器生成方案。可选模型只向 P04 提供候选计划，计划校验、技能派发、反馈和恢复继续使用项目 Runtime。配方只装配文本组件和只读动作。模型请求不携带 ROS 工具清单，Cortex 的工具发现与执行器不在此配方的组件图中。

## 已验证的离线路径

在项目根目录使用 Python 运行。

```powershell
python -B -m anyu_brain.framework_demo
python -B -m unittest discover -s tests -v
```

离线桥接演示实际覆盖只读状态、聊天、澄清、六步搬运和一次路径阻塞恢复。正常与恢复场景均把 `toy-1` 放在书房桌，全部使用确定性 Planner。框架接口替身还验证文本触发、组件动作声明、结构化反馈以及版本错误拦截。P04 原有 `python -B -m anyu_brain.planner_demo` 仍可独立运行。离线实测输出（见原始本地档案） · [集成测试](../tests/test_embodiedagents_integration.py)

## 原生 recipe 启动与待验证项

在已经激活的 Jazzy 工作空间中，从项目根目录启动。

```bash
bash scripts/start_embodiedagents_mock.sh --check
bash scripts/start_embodiedagents_mock.sh --mode status
```

启动前固定 ROS 域 77、Fast DDS 和本机发现。测试终端使用同一域和发现设置，并清空额外发现端点。此入口只用于隔离的 Mock 环境。[Jazzy rcl 发现参数实现](https://api.nav2.org/jazzy/html/discovery__options_8c_source.html)

```bash
export ROS_DOMAIN_ID=77 RMW_IMPLEMENTATION=rmw_fastrtps_cpp ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST SKIP_DEFAULT_XML=1
unset ROS_LOCALHOST_ONLY ROS_STATIC_PEERS ROS_DISCOVERY_SERVER ROS_SUPER_CLIENT ROS2_EASY_MODE
unset FASTDDS_DEFAULT_PROFILES_FILE FASTRTPS_DEFAULT_PROFILES_FILE FASTDDS_ENVIRONMENT_FILE
unset FASTDDS_BUILTIN_TRANSPORTS RMW_FASTRTPS_USE_QOS_FROM_XML
ros2 lifecycle get /anyu_interaction
ros2 topic echo /anyu/p05/feedback
```

组件进入 `active` 后，在另一终端使用相同环境设置发送查询。期望是一条 `kind=state`、`status=completed`、`verified_steps=["read-state"]` 且含 P01 状态字段的反馈。ROS 发布和订阅命令用法参见官方示例。[EMOS 0.8.0 Quick Start](https://emos.automatikarobotics.com/getting-started/quickstart.html)

```bash
ros2 topic pub --once /anyu/p05/text std_msgs/msg/String "{data: '查询状态'}"
```

停止只读 recipe 后，`--mode assistant` 启用 P06 陪伴会话。发送“你好”“把那个拿到书房桌”及“请把客厅桌上的玩具拿到书房桌”。收到搬运确认提示后另发一条“确认”。订阅端按 `kind == "task_feedback"` 区分进度和会话应答。用新的 `--mode assistant --scenario path_blocked` 实例验证一次受控恢复。已经获准联网且配置合法凭据时，可加 `--planner llm` 使用 P04 Provider，执行后端仍为 Mock。[启动脚本](../scripts/start_embodiedagents_mock.sh) · [P06 陪伴交互](INTERACTION.md)

原生集成测试会启动上述配方、等待组件激活、发送固定文本并校验反馈。只在已准备好的隔离 Jazzy 环境显式启用。

```bash
ANYU_RUN_EMBODIEDAGENTS_LIVE=1 python3 -B -m unittest discover -s tests -p test_embodiedagents_integration.py -v
```

## 本机阻塞证据

Windows 的 Codex Python 3.12.14 查询不到 `agents`、`ros_sugar`、`rclpy`、`std_msgs` 或 `colcon_core`，PATH 中无 `ros2`、Docker 或 Podman。实际执行 `python -B -m anyu_brain.embodiedagents_recipe --check`，退出码为 2。

```text
EmbodiedAgents recipe: ModuleNotFoundError: No module named 'agents'
```

尝试以 `wsl.exe --list --verbose` 查找已有 Linux 环境，返回如下错误。无法据此判断系统是否存在已配置的 Linux 发行版。

```text
拒绝访问。
错误代码: Wsl/E_ACCESSDENIED
```

工作区 shell 请求 GitHub 树接口返回“不知道这样的主机”。公开版本化开发文档和发布表可读，源码 commit 映射仍待核实。原生 recipe、生命周期激活、ROS 文本往返和框架服务注册的实际运行状态均为 **NOT RUN**。本轮已验证离线桥接和框架接口替身，真实模型 API 为 **NOT RUN**。
