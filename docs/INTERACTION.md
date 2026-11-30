# P06 家庭陪伴交互

陪伴入口使用纯 Python、确定性中文规则和家庭 Mock。`CompanionSession` 持有一个 P05 交互桥接和一个 P03 Runtime。会话负责澄清、确认和反馈，Runtime 负责所有技能派发和独立验证。下文阈值、观测和任务结果均用于 Mock 演示。[Runtime](RUNTIME.md)

## 离线运行

在项目根目录用 Python 3.12 运行。

```powershell
python -B -m anyu_brain.interaction_demo --config config/interaction.json
python -B -m unittest discover -s tests -p test_interaction.py -v
```

演示依次运行文字聊天、状态和房间查询、模拟语音、旧观测拒绝和刷新、指代澄清、确认搬运及执行中取消。带 `--audit runs/interaction.jsonl` 时写入脱敏的 JSONL。成功搬运独立验证六步。在取消演示中，任务于首个导航步骤验证后收到取消，玩具留在客厅桌。P06 原始审计样例（见原始本地档案）

P10 默认入口 `python -B -X utf8 -m anyu_brain` 复用该模块，增加受控恢复、超时和急停的验收用例。使用 `--out` 指定新的输出目录可保存完整轨迹。[P10 演示与日志](../README.md#安装与启动)

| 输入 | 会话行为 |
| --- | --- |
| 你好、陪我聊聊、我有点累 | 本地文字回复，零运动步骤 |
| 查询状态、介绍当前状态、你在哪个房间 | 通过 Runtime 查询 Mock 状态，反馈位置或电量 |
| 玩具在哪 | 查询最近可信观测。观测不足时刷新一次，仍不足则澄清 |
| 把那个拿到书房桌 | 请求明确物品名称 |
| 请把客厅桌上的玩具拿到书房桌 | 核对允许的演示物品、目标桌面和来源观测，回复待确认 |
| 确认、确认搬运、可以执行 | 在同一会话和确认有效期内复核来源，通过 Planner 提交计划 |
| 取消、停一下、停止任务 | 清除待确认请求，或向活动 Runtime 任务发送取消信号 |

发送确认后会话即消耗本次确认。其他有效文字或最终 ASR 轮次会结束等待确认，再处理新输入。重复事件被拒绝。取消回执 `accepted` 表示已提交请求。任务是否取消、是否需要人工确认，以 Runtime 终态为准。

## 事件和适配接口

`InteractionEvent` 统一携带 `event_id`、`session_id`、`timestamp`、`kind` 和 `payload`。事件 ID 在会话内唯一。交互时钟使用 UTC RFC 3339、以 `Z` 结尾。视觉观测使用自己的 `observed_at`，确认事件的时间必须落在当前待确认的有效窗口内。Mock 演示使用固定交互时钟。技能证据仍使用 P01/P02 契约的后端时钟。[事件类型](../anyu_brain/interaction_events.py) · [技能契约](SKILL_CONTRACT.md)

| `kind` | 方向 | `payload` |
| --- | --- | --- |
| `text` | 输入 | 最多 512 字符的指令 |
| `asr` | 输入 | `text`、`confidence`、`is_final`。中间结果被忽略，低可信最终结果会触发澄清 |
| `vision` | 输入 | 最多 32 条观测，每条包含 `object_name`、`confidence`、`observed_at`、`frame_id`、`zone` |
| `cancel` | 输入 | `task_id`。`null` 指当前会话，提供 ID 时须匹配活动任务 |
| `task_feedback` | 输出 | `task_id`、`phase`、`step_id`、`status`、`error_code`。阶段含 Preflight、Execute、Verify、Recover 和 Terminal |

发送模拟识别事件时，将 `timestamp` 换成当前 UTC 时间。默认会话 ID 为 `companion`。

```json
{
  "event_id": "asr-1",
  "session_id": "companion",
  "timestamp": "2026-11-30T03:00:00Z",
  "kind": "asr",
  "payload": {"text": "你好", "confidence": 0.95, "is_final": true}
}
```

本地 ASR 实现 `transcribe(sample_ref)`，`handle_audio()` 传入本地引用。也可直接输入 ASR 摘要。TTS 实现 `speak(text)`，接收 ASR 轮次产生的回复文本。视觉实现 `refresh(object_name)`，返回语义观测批次。用 `CompanionSession(asr=..., tts=..., vision=...)` 注入适配器。`ReplayASR` 和 `ReplayVision` 可回放预置事件，`MockTTS` 只记录模拟播报次数及字符数。[适配接口](../anyu_brain/interaction_adapters.py)

视觉观测需使用允许物品、房间及坐标系。会话拒绝未来时间、过期、低置信度和房间冲突的观测。物品查询与搬运预检会在必要时刷新一次，无法消除不确定性时请求澄清。该接口只提供房间语义，不含抓取坐标。物理位置证据仍在已有技能执行和验证链路中生成。

## 已固定的 EmbodiedAgents recipe

在已配置 EmbodiedAgents 0.8.0、Sugarcoat 0.8.2 和 ROS 2 Jazzy 的隔离环境使用已有启动脚本。默认 recipe 是只读状态探针。[框架版本与环境核验](FRAMEWORK_INTEGRATION.md)

```bash
bash scripts/start_embodiedagents_mock.sh --mode assistant --interaction-config config/interaction.json
```

助手模式复用 `/anyu/p05/text` 的 `std_msgs/msg/String`。消息内容可以是纯文字或事件 JSON。`/anyu/p05/feedback` 发布进度事件和最终会话应答。订阅端可按 `kind == "task_feedback"` 区分进度，最终应答仍为 P05 的 `InteractionFeedback`。事件在后台循环交给会话处理，文字或结构化取消可在任务运行时送达。框架公开动作仍为 `get_robot_state`。

当前 Windows 环境执行 `python -B -m anyu_brain.embodiedagents_recipe --check --mode assistant` 退出 2，报 `ModuleNotFoundError: No module named 'agents'`。离线会话、P05 回调替身、模拟 ASR/TTS、语义视觉和 Mock 取消已验证。原生 ROS 2 消息往返、真实麦克风、扬声器、相机和真实模型 API 待验证。

## 配置和数据边界

自带配置将 ASR 和视觉置信度阈值设为 0.8，观测有效期设为 3 秒，确认有效期设为 30 秒，适配器等待时限设为 2 秒。视觉坐标系默认是 `base_link` 和 `camera_link`，可搬运物品为 `toy-1` 和 `toy-2`。这些值是 Mock 演示参数，Runtime 另行执行既有安全策略。[交互配置](../config/interaction.json)

文本与 ASR 原文在本地做意图分类。只有获准启用 P04 远程 Planner 后，已确认搬运才会向 Provider 提供标准化意图、选定物品语义引用、允许技能和必要状态摘要。事件格式只接收文字与语义字段。连续家庭音频、原始影像、面部信息及生物识别数据不进入 Provider 或审计记录。P06 不做身份识别、监控或画像。陪伴审计仅记录事件类型、结果类型、阶段、状态、错误码和模拟播报状态。[规划器联网条件](PLANNER.md) · 脱敏审计样例（见原始本地档案）

启用 P07 本地记忆后，会话可回答“刚才桌上的玩具”“我平时把玩具放哪”。当物品当前观测不可用时，可信历史可提供搜索提示。搬运仍经过现场观测、确认和 Runtime 验证。[家庭语义记忆](MEMORY.md)
