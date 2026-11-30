# 安域智生结构化 Planner

P04 提供 `DeterministicPlanner` 和 `LLMPlanner`，两者都实现 P03 的异步 `Planner.propose(state) -> TaskPlan`。它们先校验模型或规则产生的草稿，再转换为 P01 计划。所有技能派发、可信抓取位置组装、状态时效检查和独立结果验证均经 Runtime。[技能契约](SKILL_CONTRACT.md) · [Runtime](RUNTIME.md)

## 离线运行

从项目根目录用 Python 3.10 或更高版本运行。验收使用 Windows Python 3.12.14，本机解释器路径见开发日志。[开发日志](DEVELOPMENT_LOG.md)

```powershell
python -B -m anyu_brain.planner_demo
python -B -m anyu_brain.planner_demo --instruction "请前往书房"
python -B -m anyu_brain.planner_demo --instruction "你好"
python -B -m anyu_brain.planner_demo --instruction "把那个拿到书房桌"
python -B -m unittest discover -s tests -v
```

默认入口在 Mock 中执行六步玩具搬运，`model_calls` 为 0。导航和聊天示例退出码为 0。需澄清、拒绝或任务执行未完成时退出码为 1。聊天直接返回文字回复，运动技能数为 0。支持范围是简短问候、前往已知区域以及搬运已知物品到允许的桌面。语言范围外或指代不清的请求产生拒绝或澄清。

## 草稿、校验和任务计划

模型接收当前用户指令、按注册和权限筛选的技能 Schema、允许的区域和台面、语义物品目录和状态摘要。物品目录含引用、名称和区域提示。最新可信机器人快照提供当前位置、持物标志、电量、相机状态和观测时间。目录由调用方构造。Mock 场景使用固定语义目录。[提示词](../anyu_brain/planner_prompts.py) · [草稿 JSON Schema 1.0](planner.schema.json)

| 字段 | 约定 |
| --- | --- |
| `schema_version`、`task_id` | 草稿固定版本 1.0，任务 ID 由调用方给出。 |
| `disposition` | `plan` 或 `clarify`。聊天和本地拒绝由规则入口处理。 |
| `subgoals` | 结构化目标包含 ID、类型、目标区域或台面、可空的已知物品引用。 |
| `steps` | 包含步骤 ID、子目标 ID、已注册技能、参数、在前依赖和毫秒超时预算。 |
| `clarification` | 计划填 `null`。澄清使用预定义原因，并且子目标和步骤为空。 |

下面是“去书房”的合法模型草稿。

```json
{
  "schema_version": "1.0",
  "task_id": "example-nav",
  "disposition": "plan",
  "subgoals": [{"goal_id": "travel", "kind": "navigate", "target": "study", "object_ref": null}],
  "steps": [{
    "step_id": "nav-1",
    "goal_id": "travel",
    "skill": "navigate_to",
    "depends_on": [],
    "timeout_ms": 1000,
    "parameters": {"target_zone": "study"}
  }],
  "clarification": null
}
```

校验依序检查严格 JSON、任务 ID、版本、步数、未知字段、技能注册和权限、物品引用、目标许可以及引用与依赖。P01 拒绝自依赖、前向依赖和重复步骤。规则解析出的用户意图约束实际区域、物品和台面，草稿不能擅自改成另一条可执行任务。抓取在草稿中只含语义物品引用和检测步骤引用，最终 P01 抓取步骤只保留后者。播报使用固定完成文本，须位于计划最后一步。

`decide(state)` 返回 `plan`、`chat`、`clarify` 或 `rejected`。只有带计划的决定可以传给 Runtime。`propose(state)` 提供兼容 P03 的纯计划入口，调用方可通过 `latest_decision` 读取澄清或拒绝原因。默认允许最多 16 步、每轮生成最多 1 次修复、每任务最多 3 次模型调用和 1 次局部重规划。修复只附前次的结构化错误码，预算用尽时请求澄清。

## 局部重规划与历史

`Runtime.run(..., replan=planner.replan)` 在 P03 确认导航失败为 `PATH_BLOCKED` 时传入未验证的计划后缀、失败原因和新采集的可信状态。Planner 从当前计划识别已验证前缀，向模型提供完成步骤 ID 和当前状态摘要。模型返回未完成步骤及原有子目标定义。合并时保留前缀，禁止重用失败步骤 ID，禁止改变目标，合并后按完整计划重新校验。超时、取消未确认和未知执行状态继续沿用 Runtime 的停止策略。

每个任务创建一个 Planner 实例。`history` 在内存中保留任务 ID、阶段、草稿结果、失败原因、完成及新提议的步骤 ID 和累计调用计数。历史不保存原始指令、模型回复、密钥或坐标。

## 可选模型接入

`ModelProvider.complete(ModelPrompt)` 是供应商无关的异步接口。内置适配器使用 HTTP Chat Completions `v1` 报文，请求 JSON 对象并在本地验证草稿。`openai` 使用 `developer` 消息角色，`openai-compatible` 使用 `system`，兼容服务需要支持所选报文和 JSON 模式。这里不依赖厂商 SDK，具体模型及兼容服务的行为待授权后实测。[Chat Completions API 参考](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create)

配置项从进程环境读取。[环境变量模板](../.env.example)

| 变量 | 用法 |
| --- | --- |
| `ANYU_LLM_ALLOW_NETWORK` | 默认 `0`。收到联网授权后可显式设置 `1`。 |
| `ANYU_LLM_PROVIDER` | `openai` 或 `openai-compatible`，默认后者。 |
| `ANYU_LLM_MODEL` | 所选服务的明确模型名或版本。 |
| `ANYU_LLM_API_URL` | 完整 Chat Completions 端点。远端使用 HTTPS。 |
| `ANYU_LLM_API_KEY` | 进程环境中的合法密钥。 |
| `ANYU_LLM_TIMEOUT_S` | 请求等待秒数，默认 5。 |

获得授权且环境变量就位后，可以运行 `python -B -m anyu_brain.planner_demo --planner llm --instruction "前往书房"`。此命令只用真实模型做规划，技能执行环境仍为 Mock。API 会接收当前文本指令和有限语义上下文。缺少授权或密钥时，离线入口使用 DeterministicPlanner，显式指定联网入口时会报告配置错误。

本轮用模拟模型响应和模拟 HTTP 传输覆盖合法计划、异常报文及工具调用拒绝。真实模型 API、具体模型版本和供应商兼容性尚待验证。[中文输入样例](../tests/fixtures/planner_zh.json) · [自动化测试](../tests/test_planner.py)
