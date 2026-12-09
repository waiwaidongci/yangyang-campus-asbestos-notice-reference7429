# 校园建筑的公开停用告示条目的操作演示

在工程根目录对新库运行 `python3 -m service --db state/demo.sqlite3 demo`。输出逐步列出结构化响应。使用 `python3 -m service actions` 获取其余操作，`locate-closure-notice` 是一个可单独调用的业务入口。按下表准备前置状态后，再执行该动作。

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1 | `open-evidence-shelf` | `clock` |
| 2 | `register-audience` | `epoch` |
| 3 | `stage-campus-public-notices` | `accepted`、`rejected` |
| 4 | `stage-campus-public-notices` | `replayed` |
| 5 | `publish-campus-notice-edition` | `generation` |
| 6 | `locate-closure-notice` | `decision`、`edition` |
| 7 | `open-campus-notice-file` | `turn`、`decision` |
| 8 | `prepare-evidence-copy` | `status` |
| 9 | `issue-evidence-copy` | `status` |
| 10 | `stage-campus-public-notices` | `accepted` |
| 11 | `locate-closure-notice` | `decision`、`generation` |
| 12 | `publish-campus-notice-edition` | `generation` |
| 13 | `read-current-evidence` | `changed`、`decision` |
| 14 | `issue-evidence-copy` | HTTP 410 |
| 15 | `refine-evidence-question` | `turn` |
| 16 | `revoke-audience` | `epoch` |
| 17 | `read-current-evidence` | HTTP 403 |

## 告示使用账与月末保留

在既有资料架状态上另做三个动作即可观察使用账：

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| A | `locate-closure-notice`，再 `record-notice-usage` | `status=counted`，`counted` 每份原文一条 |
| B | 用同一 `query` 与 `proof` 再 `record-notice-usage` | `status=already_counted`，`counted` 为空，不会抬高热度 |
| C | `settle-notice-retention` | `retained`（最多 12）、`withdrawn`、`since` |
| D | `inspect-notice-usage` | 按 `question` 列出所引告示，按 `document`/`digest` 汇总核实次数 |

发布更正版后再核实同一问句，只会给新版告示记一次；旧答复的使用记录保留在原修订上。
