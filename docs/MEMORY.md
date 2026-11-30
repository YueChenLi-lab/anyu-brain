# P07 家庭语义长期记忆

记忆库使用 Python 3.12 标准库 SQLite。显式选定数据库路径后启用，每个 Mock 家庭使用独立文件。本机已验证 Python 3.12.14 和 SQLite 3.53.1。[存储模块](../anyu_brain/memory.py) · [数据库定义](../anyu_brain/memory_schema.sql)

## 离线演示

在项目根目录运行。示例库包含三条 Mock 地点映射和两条玩具历史观测。每行命令启动新的进程并打开同一数据库。

```powershell
New-Item -ItemType Directory -Path data -Force | Out-Null
$db = 'data/memory-demo.sqlite3'
python -B -m anyu_brain.memory_cli --db $db seed docs/examples/memory_mock.json
python -B -m anyu_brain.memory_cli --db $db query '刚才桌上的玩具'
python -B -m anyu_brain.memory_cli --db $db query '我平时把玩具放哪'
python -B -m anyu_brain.memory_cli --db $db mock-transfer
python -B -m anyu_brain.memory_cli --db $db query '刚才桌上的玩具'
```

使用新数据库时，前两次查询应指向客厅桌。演示程序给 Mock 搬运发送请求和独立确认，六步通过验证后应返回 `memory_status: saved`。下一次历史查询指向书房桌，答复仍要求现场确认。模拟物品和地点可以用样例 JSON 查看。[Mock 数据](examples/memory_mock.json)

纯 Python 项目可注入 `CompanionSession(MockBackend(), memory=MemoryStore(path))`。固定版本 EmbodiedAgents recipe 的助手模式提供 `--memory-db`。原生入口等待已配置的 Jazzy 环境验证，当前 Windows 环境中的 `agents` 模块缺失。[原生运行条件](FRAMEWORK_INTEGRATION.md)

## 事实、修订与可见性

| 类型 | 保存内容 | 来源 | Mock 保留期 |
| --- | --- | --- | --- |
| `place` | 允许区域或桌面 ID、所属区域、底层语义映射引用 | `map_config` | 365 天 |
| `location` | 允许物品 ID、允许区域、可选桌面 | `sensor_observation`、`user_statement` 或 `verified_task` | 30 天 |
| `preference` | 两类非敏感偏好的枚举选项 | `user_statement`，需显式同意 | 180 天 |

每条事实有 `source`、`observed_at`、`confidence`、`valid_until`、`updated_at`、`version` 和 `visibility`。时间统一为 UTC RFC 3339。事实默认 `local`，仅供本机管理。标记 `planner` 的有效位置才可参与本地 Planner 的历史检索。偏好固定为 `local`，目前支持 `reply_length` 的 `brief`、`standard`，以及 `speech_tone` 的 `neutral`、`friendly`、`gentle`。偏好写入需要布尔同意，普通会话不会提取或保存偏好。

重复位置观测按物品、来源、标准化观测时刻和语义位置去重。地点和偏好按类型与语义 ID 去重，更新要求 `expected_version` 与当前版本一致。位置纠错将判断记录为用户陈述。修订记录保留事实 ID、版本、操作、来源、来源引用及修订时间，供追溯来源变化。数据库在事务中从 `user_version=0` 初始化到 1，未知版本会拒绝打开。后续版本从已知版本逐次迁移。

## 搜索和执行边界

- “刚才桌上的玩具”使用最近 10 分钟的合格历史观测，要求能确定对应的桌面。“我平时把玩具放哪”按有记录的 UTC 日期计数，至少需要两个日期以及唯一最常出现的位置。时间窗口均为 Mock 值。
- Planner 检索只读事实，返回历史答案、澄清或候选搜索区域。在最近记录的 2 分钟内出现不同区域或不相容的桌面观测时，会要求澄清。较新的已验证搬运可以解释此前的位置变化。低置信度、过期和失效事实退出搜索。
- “玩具在哪”仍优先走 P06 现场视觉接口。适配器返回并通过检查的语义摘要可进入位置历史。直接输入的话题事件、语音、原始影像和家庭人员特征不会自动保存。记忆与地图引用留在本地，云端 Planner 接收项目既有的必要语义摘要。
- 历史线索只在查询应答和规划澄清中使用。搬运需要实时观测、用户确认和 Runtime 现有校验。抓取依赖同一任务中已通过独立验证的 `find_object` 及其合格姿态。地点映射和历史位置均无物理控制坐标。[交互](INTERACTION.md) · [Runtime](RUNTIME.md)

## 已验证的任务写入

Runtime 只在独立放置验证通过后形成结构化位置证据，并在任务完成且状态一致时交付。每个物品保留任务中的最后一次已验证放置。随后再次抓起的物品移出本次待提交集合。

本地 SQLite 将整批位置和修订在一个事务内提交，重复提交同一任务步骤会去重。`source_ref` 由任务 ID 和步骤 ID 组成，可关联 Runtime 轨迹。`observed_at` 是交互进程收到验证完成证据的 UTC 时刻，`evidence_at` 保留 Mock 后端的独立验证时刻，避免模拟时钟重置干扰跨进程排序。失败、取消、超时或未知状态没有任务完成位置写入，即使此前的放置步骤已经验证。SQLite 写入失败时，任务原终态保留，应答会返回 `memory_status: unavailable`。

## 纠错、删除与导出

先导出查看事实 ID 和版本。下面的 `4 1` 是首次填充示例库中一条位置事实的 ID 和版本。

```powershell
python -B -m anyu_brain.memory_cli --db $db export
python -B -m anyu_brain.memory_cli --db $db correct-location 4 1 living_room --surface living_room_table
python -B -m anyu_brain.memory_cli --db $db preference reply_length brief --consent
python -B -m anyu_brain.memory_cli --db $db delete 4
python -B -m anyu_brain.memory_cli --db $db export --output data/memory-export.json
python -B -m anyu_brain.memory_cli --db $db purge
```

代码可用 `MemoryStore.invalidate(id, expected_version)` 停用事实，并保留修改来源。到期行自动退出普通查询，`purge` 将它们从本库删除。保留期可用 `Retention` 或单条更短的 `valid_until` 配置。用户删除会连带删除修订，已经删除的 ID 可再次查询导出以核实。SQLite 启用了 `secure_delete`，外部导出和备份由用户分别管理。本机数据库和导出文件的访问权限由所在目录控制。

## 验收

```powershell
python -B -m unittest discover -s tests -p test_memory.py -v
python -B -m unittest discover -s tests
```

13 项 P07 测试各用临时独立数据库，验证持久化、版本、冲突、过期、纠错、删除、事务回滚、历史 Planner 上下文及抓取安全。全量测试 112 项通过，1 项原生 EmbodiedAgents 集成测试跳过。[测试代码](../tests/test_memory.py) · [开发日志](DEVELOPMENT_LOG.md)
