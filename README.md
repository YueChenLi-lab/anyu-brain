# 安域智生大脑层

家庭陪伴和移动操作任务的大脑层。陪伴会话负责中文交互和确认，Planner 产出候选计划，Runtime 负责安全检查、派发、验证和有限恢复。默认在本机纯 Python Mock 家庭中运行。[架构与职责](docs/ARCHITECTURE.md) · [最终验收报告](docs/FINAL_REPORT.md)

## 安装与启动

在项目根目录使用 Python 3.12。本机验收版本为 Python 3.12.14。默认入口只使用标准库，SQLite 随 Python 提供，直接运行下列命令即可。

```powershell
python --version
python -B -X utf8 -m anyu_brain
```

默认演示用独立 Mock 家庭依次展示文字陪伴、模拟语音与视觉、确认后将玩具从客厅桌移到书房桌、一次路径阻塞恢复，以及取消、超时和急停后的停止。命令输出 JSONL，验收通过时退出 0。在 Linux 上可用 `python3`。需要保存输出时，指定本地目录。

```powershell
python -B -X utf8 -m anyu_brain --config config/interaction.json --out runs/p10-demo
python -B -X utf8 -m unittest discover -s tests -v
```

`--out` 写入 `demo.jsonl`、`interaction.jsonl` 和 `runtime.jsonl`。退出 1 表示演示结果与预期不符，退出 2 表示配置或输出失败。可在本地生成验收样例。演示结果（见原始本地档案） · Runtime 轨迹（见原始本地档案） · 全量测试日志（见原始本地档案）

## 配置与独立入口

| 用途 | 启动与配置 |
| --- | --- |
| 陪伴演示 | `python -B -X utf8 -m anyu_brain`。用 `--config config/interaction.json` 选择 Mock 交互参数 |
| Planner 单独验证 | `python -B -X utf8 -m anyu_brain.planner_demo`。默认使用确定性 Planner 和 Mock |
| 本地语义记忆 | 用 `python -B -m anyu_brain.memory_cli --db <本地文件> ...` 明确选定数据库 |
| 后端契约试跑 | `python -B -X utf8 -m anyu_brain.backend_demo --config config/ros2_backend.json`。设定文件默认 `mock` |
| 科研评测 | `python -B -m experiments.run --out runs/p09`。重建七组配对离线试验并写出数据和图 |

[交互配置与事件](docs/INTERACTION.md) · [SQLite 记忆与删除](docs/MEMORY.md) · [实验复现与复算](docs/EXPERIMENTS.md)

模型接入是显式选项。`.env.example` 列出需要导入进程的环境变量，程序不自动加载该文件。取得凭据及联网授权后，按模型文档设置 `ANYU_LLM_PROVIDER`、`ANYU_LLM_MODEL`、`ANYU_LLM_API_URL`、`ANYU_LLM_API_KEY` 和 `ANYU_LLM_TIMEOUT_S`，再设 `ANYU_LLM_ALLOW_NETWORK=1` 并显式选择 `--planner llm`。凭据存放在进程环境中。模型只生成结构化候选计划。[模型配置与校验规则](docs/PLANNER.md#可选模型接入)

## 可选本地 ROS Mock

| 入口 | 需要的隔离环境 | 命令 |
| --- | --- | --- |
| EmbodiedAgents 文本 recipe | 已配置的 ROS 2 Jazzy，固定 EmbodiedAgents 0.8.0、Sugarcoat 0.8.2 | `bash scripts/start_embodiedagents_mock.sh --check`，检查通过后用 `--mode assistant` 或 `--mode status` |
| P08 ROS 2 技能 Mock | Ubuntu 24.04 及 Jazzy，`rclpy 7.1.13`、`anyu_mock_interfaces 0.1.0` | `python3 -B -m anyu_brain.backend_demo --backend ros2_mock --check`。构建拟议接口后，以同一个 `--mock-id` 启动服务端和客户端 |

两条可选入口分别使用本机发现和域 77、78。EmbodiedAgents 文本 recipe 使用自己的内存 Mock。P08 的独立技能验收客户端在同一个 `RuntimeBackend` 契约上选择纯 Python 或 ROS Mock。Linux 构建和启动命令见对应步骤。本机实际通过离线桥接和报文替身，原生编译、DDS 往返和框架启动待验证。[框架启动步骤](docs/FRAMEWORK_INTEGRATION.md) · [ROS 2 Mock 构建与启动](docs/ROS2_INTEGRATION.md)

## 常见问题

| 现象 | 检查 |
| --- | --- |
| 找不到 `python` | 确认 Python 3.12 在 PATH 上。Windows 也可用已安装的 `py -3.12` 启动器 |
| 中文输出编码不一致 | 使用 `-X utf8`，以 UTF-8 读取生成文件 |
| 模型模式返回 `FORBIDDEN` | 默认网络开关为 0。用默认离线入口验证，获准后按模型文档配置 |
| 原生可选入口缺少 `agents` 或 `rclpy` | 核对固定 ROS overlay 和 Manifest。Windows 本机原生探测结果见最终报告 |
| `TIMEOUT`、`CANCEL_UNCONFIRMED` 或状态未知 | 查看 Runtime 轨迹与人工复核标记。该次任务停止后续派发 |
| `ESTOP_ACTIVE` | 查看急停来源。运行期间急停保持锁定。演示中的不同故障用独立 Mock 家庭 |

技能输入输出、六个 JSON 示例、错误码和状态语义以 P01 契约为准。队友可按契约实现底层能力，再用隔离 Mock 完成验收。真机联调需要单独确认，由现场人员负责。[技能契约和错误码](docs/SKILL_CONTRACT.md) · [接入与验收清单](docs/INTEGRATION_CHECKLIST.md) · [阶段开发日志](docs/DEVELOPMENT_LOG.md)

仓库提供源码、工程文档与复现所需的合成数据。运行日志和评测结果可按文档命令在本机生成。
