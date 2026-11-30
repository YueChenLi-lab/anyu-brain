# 大脑层架构

每个会话只使用一个负责技能派发的 Runtime。上游模型提交结构化候选计划，P01 校验和 P03 独立门控在应用层执行。候选计划只能引用已登记的语义技能。

```mermaid
flowchart LR
    CLI["本地离线入口"] --> Interaction["陪伴会话 / 意图 / 确认"]
    Framework["EmbodiedAgents 文本 recipe（可选）"] --> Interaction
    Interaction -->|"闲聊与澄清"| Reply["用户反馈"]
    Modality["文字 / ASR 摘要 / 视觉摘要"] --> Interaction
    Interaction -->|"确认后的需求"| Planner["确定性 Planner / LLM Planner"]
    Interaction -->|"只读查询、取消"| Runtime["P03 六阶段 Runtime"]
    Provider["可选模型 Provider"] -->|"候选 JSON"| Planner
    Planner -->|"结构化 TaskPlan"| Runtime
    Memory["本地 SQLite 语义记忆（显式启用）"] -->|"历史查询与搜索提示"| Interaction
    Runtime -->|"任务完成报告与验证证据"| Interaction
    Interaction -->|"提交已验证放置"| Memory
    Runtime --> Gate["P01 Registry / Preflight"]
    Gate --> Port["RuntimeBackend"]
    Port --> Mock["纯 Python Mock"]
    Port --> ROS["隔离 ROS 2 Mock adapter（P08 验收）"]
    ROS --> MockServer["拟议 Action / Service Mock server"]
    Mock -->|"独立状态与证据"| Runtime
    MockServer -->|"独立 Observe 回读"| Runtime
    Runtime -->|"状态、进度、终态"| Reply
    Runtime -->|"脱敏 JSONL"| Trace["轨迹与评测"]
    Exercise["P08 独立技能验收入口"] --> Planner
```

Runtime 按 Observe → Plan → Preflight → Execute → Verify → Recover 运行。Recover 只在适用错误码和预算内调整计划或重读。意图不清、许可不足、状态不一致、过期、急停或取消进入相应终态。超时和未确认停止要求人工复核。[状态机与验证细节](RUNTIME.md)

| 模块 | 职责及交接边界 |
| --- | --- |
| `contracts / schema / registry / safety` | 六技能、状态和任务报文。负责版本、标识、错误、坐标和 Mock 策略 |
| `runtime_backend / safety_guard / runtime` | 后端异步契约、前置条件与资源互斥。由 Runtime 绑定执行 ID 和取消信号 |
| `verifier / recovery_policy / trace_logger` | 使用独立观测验证后置条件，依据错误码限量恢复，记录脱敏轨迹 |
| `planner / plan_validator / planner_prompts / model_provider` | 确定性和模型候选计划、结构化校验及 Provider 隔离。物理坐标来自可信观测 |
| `interaction / interaction_events / interaction_adapters / interaction_bridge` | 中文意图和多模态摘要、用户确认、取消与任务反馈 |
| `mock / mock_runtime_backend / mock_scenarios` | 镜像 P01 契约的内存家庭、可重复故障和异步适配 |
| `ros2_protocol / ros2_backend / ros2_native / ros2_mock_endpoint` | Mock Action/Service 编解码、相关性、连接状态和取消确认。原生依赖在可选入口加载 |
| `embodiedagents_recipe / ros_environment` | 固定版本文本 recipe、只读状态工具和本机 ROS 环境设置。P05 及 P08 共用隔离设置 |
| `memory / planning_memory` | SQLite 语义事实、维护和本地检索。历史位置用于提示，验证完成的位置才由任务写入 |
| `experiments` | 配对任务、受控基线和消融、环境真值、原始数据和复算。仅接受本进程 Mock |

核心契约只依赖 Python 标准库。P08 的替换位置是 `RuntimeBackend.observe()`、`execute()`、`cancel()`。P05 原生交互入口和 P08 ROS Mock 验收入口使用各自的本地 Mock 配方。队友把已有接口映射到统一契约，保持独立状态来源、时钟、取消确认和权限边界。[技能输入输出](SKILL_CONTRACT.md) · [拟议 ROS 映射](ROS2_INTEGRATION.md) · [架构决策](DECISIONS.md)
