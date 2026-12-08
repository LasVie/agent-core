---
id: D-20261129-1937-tool-undo
title: 工具操作撤销清单设计方案
slug: tool-revert
status: in-development
stage: active
author: Song Haoran
author_email: song.haoran@h-partners.com
reviewers: [需求方]
created: 2026-11-29
updated: 2026-12-08
approved-date: 2026-11-30
domain: harness
modules: [harness]
tags: [revert, rollback, tool-effects, workspace, dependencies]
scope: DeepAgent 工具调用效果的记录、按轮展示与经人确认的撤销；不回退对话上下文
related: [D-20261113-1506-recoverable-harness]
type: D
files: []
---

# 工具操作撤销清单设计方案

## 1. 设计定位与阅读说明

本文是"可恢复 Harness"的第二版方案。第一版（`D-20261113-1506-recoverable-harness`，见 §11）把对话上下文、
工作区和外部效果一起退回到某个检查点；第二版不再动上下文，只撤销工具调用留下的效果，并把撤销结果告诉模型。

阅读顺序：§2 用一个例子说明要做什么；§4 是全部关键决策及其来源；§5 讲每个机制怎么工作；§8 是验收条件。
全文沿用同一个例子（§2.1），术语在 §2.4 定义一次。

## 2. 背景、目标与范围

### 2.1 背景与例子

第一版在 core 与 swarm 上已能运行，但"回退上下文"带来大量与宿主纠缠的工作：上下文要在下一轮开头写回、
core 的空状态写入要修、swarm 的聊天记录要按时间截断并同步它的历史游标、任务循环里的回退信号还没适配。
需求方提出更简单的思路：**对话一直往前走，只撤工具做过的事，每轮结束后把能撤的操作列成清单**，
由人或模型从清单里选，撤完把结果告诉模型。

贯穿全文的例子：会话 `s1` 第 3 轮，用户说"装 requests，然后生成报告"。智能体执行了 4 次工具调用，本轮结束后清单为：

```
第 3 轮 · 用户："装 requests，然后生成报告"              [撤销本轮全部]
 ☐ #7  bash  pip install requests      撤销：pip uninstall -y requests（自动生成）
 ☐ #8  bash  python gen.py             改了 12 个文件 ▸  撤销：删除 report.md，写回 data/a.csv …
 ☐ #9  bash  mkdir -p /tmp/cache       撤销：rm -r /tmp/cache（模型提供）
 ▨ #10 bash  git push origin main      不可撤销：对外操作
```

另有一个跨轮的文件：第 1 轮 #2 把 `hello.txt` 从 `hello` 改成 `world`，第 2 轮 #5 又改成 `world!!`。

### 2.2 目标与关键场景

| 场景 / 触发条件 | 当前行为（core develop） | 目标行为 / 可观察变化 |
| --- | --- | --- |
| 一轮结束 | 不支持 | 本轮每次工具调用成为清单中的一项，写明撤销方式；撤不了的灰显并写原因 |
| 人在空闲时勾选 #7、#8 并确认 | 不支持 | requests 被卸载，report.md 被删、data/a.csv 写回原内容；下一轮开头模型看到一条撤销说明 |
| 人只勾第 1 轮的 #2（hello.txt） | 不支持 | 确认框连带勾上 #5；确认后 hello.txt 变回 `hello` |
| #8 之后用户在编辑器里又改了 data/a.csv | 不支持 | 确认框标出"你之后改过此文件"，该文件默认不写回 |
| 模型调用 `revert_operations(op_ids=[7], reason="装错了包")` | 不支持 | 弹出确认；人同意才执行，结果作为工具返回值；人拒绝则返回拒绝 |
| 撤销 #7 之后反悔 | 不支持 | "撤销 #7"在清单里灰显，不能再撤；需要 requests 只能让智能体重新安装 |
| 智能体运行中 | 不支持 | 人发起撤销的入口不可用 |

### 2.3 本次范围与非目标

- 本次包含：DeepAgent 工具调用的效果记录；工作区文件、工作区内依赖环境、全局包、已声明的工作区外路径、
  后台进程、模型提供的撤销命令这六类撤销；按轮清单；人和模型发起的撤销及确认；撤销做完即为终态（不能再撤）；
  撤销说明写入上下文；CLI `/revert`；持久化与重启后可用。
- 本次不包含：对话上下文回退；远程服务、数据库、`git push` 等对外操作的撤销；子智能体内部装的全局包与
  未声明的工作区外写入；swarm 网页接入（§4.2 D-13，后续单独交付）；沙箱中的工作区。

### 2.4 术语

| 术语 | 含义 |
| --- | --- |
| 轮 | 一次用户输入到智能体给出最终回复，对应一次外层 `BEFORE_INVOKE`…`AFTER_INVOKE` |
| 操作 | 一次工具调用及它留下的全部效果；是清单的一项，编号 `#n` 在会话内递增 |
| 对象 | 操作改动的一个具体东西：工作区里的一个路径、一个依赖环境里的一个包、一个全局包、一个工作区外路径、一个后台进程 |
| 改动 | 一个对象在操作前后的两个状态，例如 `data/a.csv: 内容A → 内容B`、`requests: 无 → 2.32.3` |
| 撤销方式 | 让对象回到操作前状态的动作：写回 / 删除文件、装回 / 卸载包、执行模型给的撤销命令、写回外部路径、停止进程 |
| 撤销单 | 一次撤销请求经计算后的结果：要撤的操作（含连带项）、每个对象的动作、需要人决定的冲突 |
| 基线 | 最近一次扫描得到的工作区清单，下一次扫描以它为起点只读变化的文件 |

## 3. 设计约束、假设与待决问题

- 已确认约束与依赖：
  - 只用 core 与 harness 的已有扩展点：rail 的 `BEFORE_INVOKE / AFTER_INVOKE / ON_USER_MESSAGE / BEFORE_TOOL_CALL / AFTER_TOOL_CALL /
    ON_TOOL_EXCEPTION`（`deep_agent.py` 的 `_BRIDGE_EVENTS`、`_OUTER_ONLY_EVENTS` 已含这些事件）、
    `ConfirmInterruptRail`（`rails/interrupt/confirm_rail.py`）、`ToolCard.parallel_safe`（`core/foundation/tool/base.py`）、
    `check_injection`（`tools/shell/bash/_security.py`）。
  - 新 core 基线为上游 develop `530fb6ff`（2026-11-28），分支 `feature/tool-undo`。
  - 两处需改他人模块，沿用第一版已获同意的做法：`McpToolCard` 保留 MCP 服务器给的 `annotations`（core，
    `core/foundation/tool/mcp/`）；`PermissionInterruptRail` 增加只读属性暴露权限引擎（`rails/security/tool_security_rail.py`）。
- 关键假设：
  - 每次会写的调用前后各扫描一次，开销可接受。第一版在 agent-core 仓库（8.5k 文件、218 MB）上测得每次扫描约 170 ms；
    新版本扫描次数从"每步一次"变为"每次会写的调用两次"，由 V-13 实测核实，不满足时见 §9.1。
  - 模型能按提示在 shell 调用里给出撤销命令；第一版实测声明质量约 12–14/20，"不可逆"判断 6/6。
- 待决问题：
  - P-01 同一工作区多会话：沿用"一个目录同时只允许一个会话开撤销"（第一版的锁）。若需求方要放宽，需另定改动归属规则。
  - P-02 后台进程在调用结束后继续写的文件，被下一次扫描记为"外部改动"，不进任何操作的清单项（§9.2）。是否要按 PID
    归属，待实际使用后再议。
  - P-03 记录意图失败时的处理沿用第一版"拒绝本次调用"（§5.8），需求方未单独确认。

## 4. 总体方案与设计取舍

### 4.1 方案概览

`RevertRail` 挂在 DeepAgent 上，在每次会写的工具调用前后扫描工作区、读取包列表、备份声明的外部路径，
把这次调用的改动和撤销方式写成一条**操作记录**；一轮结束时把本轮记录整理成清单，通过事件推给宿主。
人（宿主界面、CLI）或模型（`revert_operations` 工具）选出要撤的操作，`RevertManager` 计算撤销单（连带项、冲突），
经人确认后从新到旧执行。执行撤销本身也被记录成一条新操作（列在清单里，灰显，不能再撤）；撤销说明在下一轮开头
（人发起）或作为工具结果（模型发起）进入上下文。

```mermaid
flowchart LR
    subgraph Agent[DeepAgent 一轮]
        T[工具调用] -->|前后| R[RevertRail]
    end
    R -->|操作记录| L[(操作记录库<br/>kv)]
    R -->|改之前/之后的内容| O[(内容仓库<br/>objects/)]
    R -->|轮结束: 清单事件| H[宿主 / CLI]
    H -->|勾选| M[RevertManager]
    MT[revert_operations 工具] -->|确认中断| H
    MT --> M
    M -->|撤销单 → 人确认| H
    M -->|从新到旧执行| X[撤销执行]
    X -->|写回文件/装卸包/命令| W[工作区与环境]
    X -->|新操作: 撤销 #n| L
    M -->|撤销说明| C[下一轮上下文 / 工具结果]
```

箭头表示数据流向；`RevertRail` 只记录，`RevertManager` 只在人确认后执行。

### 4.2 关键决策

决策均由需求方在 2026-11-29 的讨论中逐项确认（§10），默认项单独注明。

#### D-01 不管理对话上下文

- 选择与依据：上下文只追加，不回退、不删减；不使用 `core/session/vcs`。撤销对模型的影响只有一条追加的说明（D-10）。
- 代价与成立条件：模型仍"记得"被撤销的操作，靠说明知道它们已无效；需要真正抹掉一段对话时不适用本方案。
- 实现体现：§5.1 G-01；§5.7。
- 相关候选：R-01。

#### D-02 一次工具调用是清单的一项

- 选择与依据：#8 `python gen.py` 改了 12 个文件，算 1 项，展开可看文件；`npm install express` 装了 30 个包，算 1 项。撤就整项撤。
- 代价与成立条件：不能只撤一次调用的部分文件；需要时让模型另做修改。
- 实现体现：§5.5 `OperationRecord`。
- 相关候选：R-02。

#### D-03 文件改动靠调用前后扫描得到

- 选择与依据：不论是 `write_file`、`sed -i` 还是脚本写的，只要在工作区里，前后两次扫描的差就是这次调用的改动。
  改之前的内容在前一次扫描时已按内容存入仓库，所以总能写回。沿用第一版的清单格式与按内容寻址的仓库
  （同盘克隆，不能克隆时单文件 1 GB 上限）。
- 代价与成立条件：每次会写的调用多两次扫描（§3 假设）。
- 实现体现：§5.7.1。
- 相关候选：R-03。

#### D-04 撤销方式按对象种类决定，撤不了的灰显

- 选择与依据：

  | 对象 | 撤销方式 | 来源 |
  | --- | --- | --- |
  | 工作区路径 | 写回改前内容；改前不存在则删除；目录还在、只改了权限的，只恢复目录自身的权限 | 扫描（D-03） |
  | 工作区内依赖环境（`node_modules`、`.venv`、conda 环境） | 只装回或卸载这次调用改过的包，其他包不动；pnpm/yarn 按锁文件、conda 按修订号整体恢复 | 前后包列表的差 |
  | 全局包（npm/pnpm/yarn -g、pip 全局、brew、工作区外 conda 环境） | 卸载新增、装回删掉的或改版本的；一条命令用了几个管理器就分别处理；某个管理器的列表读不了时它不生成命令，写明哪个管理器、调用前还是调用后读不了 | 每个管理器的前后包列表 |
  | 已声明的工作区外路径 | 写回调用前备份；调用后读不回（超过大小上限、读不了）的不写回，灰显并写明原因 | `external_paths` 或文件工具的绝对路径 |
  | 调用启动的后台进程 | 按 PID 停止（核对启动时间） | 调用结果 |
  | 其他 shell 效果 | 在原调用的执行目录执行模型给的 `reverse_command`；目录不明或已不存在时不执行 | 模型在调用时提供；目录按 shell 的解析方式记录 |
  | 声明了撤销工具的调用（如创建定时任务） | 调用声明的撤销工具；声明了回执检查的，只有回执确认生效才算撤掉，"已提交、未确认"单独报告且可再撤 | 声明表；统一入口的工具按参数（如 cron 的 `action`）逐项声明 |

  属于对外命令名单（`git push`、`ssh`、`curl -X POST` 等）、被声明为不可逆、没有撤销方式的调用，
  进清单但灰显并写明原因。第一版的声明表、shell 声明参数、对外命令名单、包管理器逻辑与外部备份整体沿用。
- 代价与成立条件：包是重装而非还原，需要联网或镜像，被下架的版本装不回，brew 装回最新版（§9.2）。
- 实现体现：§5.7.1、§5.11。
- 相关候选：无新增候选，沿用第一版 D-4、D-6、D-7 的结论。

#### D-05 开启撤销时，会写的调用逐个执行

- 选择与依据：新 core 默认并行执行同一步的工具调用，`write_file`/`edit_file` 已标 `parallel_safe=False`，`bash` 未标。
  并行时扫描分不清改动属于哪条命令。开启撤销后把 bash、代码执行、非只读 MCP 工具、子智能体调用的卡片标为
  `parallel_safe=False`，只读工具照常并行。
- 代价与成立条件：同一步多条 bash 不再并行，变慢。
- 实现体现：§5.9。
- 相关候选：R-04。

#### D-06 同一对象从新到旧连带撤销

- 选择与依据：勾 #2 时，后面改过 `hello.txt` 且未撤销的 #5 自动加入撤销单并在确认框列出。执行时从新到旧，
  所以 hello.txt 先回到 `world`（撤 #5）再回到 `hello`（撤 #2）。
- 代价与成立条件：想保留 #5 的改动又撤 #2，本方案做不到。
- 实现体现：§5.11 连带算法。
- 相关候选：R-05、R-06。

#### D-07 人在智能体之后改过的文件，默认不写回

- 选择与依据：计划时把文件当前状态与"最后一个相关操作的改后状态"比较，不同就标"之后被修改过"，默认不勾；
  人勾上则覆盖为改前内容。
- 代价与成立条件：比较的是内容指纹，人把文件改回原样不会被标出（无害）。
- 实现体现：§5.11 冲突判定。
- 相关候选：R-07。

#### D-08 撤销是终态，不能再撤

- 选择与依据：需求方 2026-11-30 决定撤销做出去就不可撤回（推翻 2026-11-29 第三批"可以再撤"的选择）。
  执行撤销时仍做前后扫描，"撤销 #7"成为一条新操作，列出它改回的路径，但灰显"撤销不能再撤"。
  撤更早的操作时也不把它连带进来：它已把对象放回到更早操作留下的状态，连带它等于先重做再撤销。
- 代价与成立条件：撤错了只能让智能体或人把原来的操作再做一遍；执行前的撤销单是唯一的检查点。
- 实现体现：§5.7.3。
- 相关候选：R-08。

#### D-09 人只在空闲时撤；模型撤销一律要人确认

- 选择与依据：人发起的撤销只在会话没有正在运行的轮时接受，否则拒绝；模型调用 `revert_operations` 时用确认中断
  （同权限确认），人同意才执行。
- 代价与成立条件：人不能在一轮进行中撤；模型自我纠错要等人。
- 实现体现：§5.7.2、§5.7.4、§5.9。
- 相关候选：R-09、R-10。

#### D-10 撤销结果如何进入上下文（默认项）

- 选择与依据：人发起的撤销在下一轮追加一条用户消息（带来源标记），例如
  `[撤销] 第 3 轮的 #7 已撤销：pip uninstall -y requests 成功`；多次撤销累积成一条。模型发起的撤销把同样的说明作为工具结果返回。
  写入时机是 ReAct 为本轮加载上下文之后、本轮输入写入之前（内层 `ON_USER_MESSAGE`）；说明写进上下文并保存后才出队，失败时本轮中止、说明留待下一轮。
  （2026-12-08 修订：原为外层 `BEFORE_INVOKE`，见 §10。）
- 代价与成立条件：两轮之间的撤销，模型要到下一轮才知道。
- 实现体现：§5.7.2。
- 确认依据：讨论中以默认项提出，需求方未反对。

#### D-11 清单保留整个会话，可单选、可整轮

- 选择与依据：按轮倒序列出全部操作；可单选，也可"撤销本轮全部"。整轮撤销等于勾选该轮所有可撤项，再按 D-06 连带。
- 代价与成立条件：早期操作的备份一直保留，占用随会话增长（§5.11 存储）。
- 相关候选：R-11。

#### D-12 一个目录同时只有一个会话开撤销（默认项）

- 选择与依据：扫描不知道改动来自哪个会话；两个会话共用目录时，另一个会话的改动会算到本次调用上。沿用第一版的工作区锁。
  同一进程内的多个管理器共用这把锁（2026-12-08 修订，见 §10）：宿主可以给每个会话各建一个管理器。
- 确认依据：讨论中以默认项提出，需求方未反对；放宽见 P-01。

#### D-13 先在 core 单测与 CLI 上完成，再接 swarm

- 选择与依据：新 core 比 swarm 钉的 core 新约 200 个提交，直接接 swarm 要先处理接口差异。先用单测、真实包管理器测试和 CLI `/revert` 验证，
  稳定后把 swarm 换到上游最新 develop 再接网页。
- 实现体现：§6.1 I-08。

#### D-14 撤销留在 core，宿主只做接线（2026-12-08）

- 选择与依据：记录与撤销引擎只依赖 core 的存储、错误码和日志；效果表只认 core 自带的工具（BashTool、cron 工具及其删除回执、`tool_call`）；
  rail、模型工具和确认卡与 core 的其他 rail 同级，只对 DeepAgent 生效。放到宿主里，宿主反而要依赖 core 内部，core 的 CLI 也用不上。
  宿主负责开关、存储位置、界面语言、撤销命令的补充检查和界面；每轮开始前调 `attach`，热重载和重建 agent 由 core 处理。
- 确认依据：2026-12-08 会话，需求方同意按此调整。

### 4.3 替代方案与排除理由

| 候选 / 关联决策 | 候选目的与关键差异 | 拒绝或暂缓原因 | 重新评估条件 |
| --- | --- | --- | --- |
| R-01 / D-01 第一版：检查点 + 上下文与工作区整体回退 | 回到某一刻的完整状态 | 与宿主历史、任务循环纠缠多；需求方改为只撤工具效果 | 需要抹掉对话时；第一版保留在 `feature/recoverable-harness` |
| R-02 / D-02 每个对象一项，可只撤部分文件 | 更细 | 清单过长，撤一半让调用结果不完整（30 个依赖包撤一部分） | 出现"只撤生成文件中的几个"的普遍需求 |
| R-03 / D-03 只备份文件工具与声明路径 | 不扫描，最简单 | 模型常不声明，`sed -i`、脚本生成的文件撤不了 | 扫描开销在大工作区不可接受时，作为降级 |
| R-04 / D-05 保持并行，并行调用合成一项 | 不影响速度 | 粒度变粗，与 D-02 冲突 | 并行 bash 成为性能瓶颈时 |
| R-05 / D-06 允许单独撤，直接覆盖为改前内容 | 简单 | 结果与勾选不一致：#5 的改动无声消失 | 无 |
| R-06 / D-06 三方合并，只去掉该次改动 | 最精细 | 只适用于文本，合并失败要人处理，实现最复杂 | 文本编辑的撤销成为主要场景时 |
| R-07 / D-07 直接覆盖 / 改过就不许撤 | 一个最省事，一个最安全 | 前者会无声丢掉人的修改；后者人改一个字就撤不了 | 无 |
| R-08 / D-08 撤销可以再撤（重做） | 点错可挽回，复用同一套机制 | 需求方不需要；撤销链变长，连带关系更难看懂 | 需求方要求重做时 |
| R-09 / D-09 运行中也能撤 | 更及时 | 可能撤掉模型正在使用的东西；第一版在任务循环里正是这里出问题 | 宿主需要中途干预时 |
| R-10 / D-09 模型撤销不确认 / 文件类不确认 | 模型自我纠错更快 | 文件可能在人不知情时被改回 | 有可信的自动评估方时 |
| R-11 / D-11 只保留最近 N 轮或最近一轮 | 占用小、冲突少 | 早期错误撤不了 | 存储压力成为主要问题时 |

## 5. 详细设计

### 5.1 模块责任与关键不变量

新包 `openjiuwen/harness/revert/`，与第一版的 `recoverable/` 无代码依赖；第一版中可复用的模块复制过来并删去检查点相关部分。

| 模块 | 责任 | 来源 |
| --- | --- | --- |
| `manager.py` `RevertManager` | 对外入口：清单查询、撤销单计算、执行、事件；持有存储与工作区快照 | 新增 |
| `rail.py` `RevertRail` | 轮边界与工具调用前后的记录；把撤销说明写入上下文；把会写的工具标为不可并行 | 新增 |
| `tool.py` `RevertOperationsTool`、`RevertConfirmRail` | 模型的撤销工具与它的确认中断 | 新增 |
| `models.py` | 操作记录、改动、撤销单、结果、事件 | 新增 |
| `store.py` `RevertStore` | 上述记录在 kv 中的读写 | 新增 |
| `manifest.py`、`objects.py`、`workspace.py` | 工作区清单、按内容寻址的仓库、扫描与写回 | 第一版复制，删去检查点链 |
| `effects.py`、`dependencies.py`、`external.py`、`processes.py`、`lock.py` | 声明表与对外命令、包列表与撤销生成、外部路径备份、进程停止、工作区锁 | 第一版复制 |

关键不变量：

- G-01 上下文只追加：本模块只向上下文追加撤销说明，从不改写或删除已有消息。（V-02、V-09）
- G-02 不经人确认不执行：任何撤销动作只在人确认撤销单后执行；模型发起时确认由中断取得。（V-07、V-08）
- G-03 同一对象从新到旧：一个对象上的较早改动被撤销时，它之后的、未撤销的同对象改动都已先被撤销，
  或在确认框中被人明确跳过（仅限 D-07 的"之后被人修改过"）。（V-04）
- G-04 失败不扩散：某项撤销失败时，撤销单中与它共享对象的其余项不再执行，其他项照常执行，每项单独报告。（V-11）
- G-05 记录先于执行：会写的调用在执行前写下意图记录；无法记录时不执行该调用（P-03）。（V-12）

### 5.2 关键类与函数设计

#### 5.2.1 关键类

| 类名 / 所属模块 | 变更类型与可见范围 | 职责与边界 | 关系 |
| --- | --- | --- | --- |
| `harness.revert.RevertManager` | 新增；公开 | 宿主与 CLI 的唯一入口；不直接响应 rail 事件以外的工具调用 | 组合 `RevertStore`、`WorkspaceSnapshot`、`ObjectStore`、`DeclarationTable`；创建 `RevertRail` |
| `harness.revert.RevertRail` | 新增；公开（`RevertManager.rail()`；宿主注册用 `rails()`） | 记录与说明写入；不执行撤销 | 继承 `DeepAgentRail`；回调 `RevertManager` |
| `harness.revert.ListRevertibleOperationsTool` | 新增；内部（实施中新增，见 F） | 模型可见的清单工具 `list_revertible_operations` | 继承 `Tool` |
| `harness.revert.RevertOperationsTool` | 新增；内部 | 模型可见的撤销工具 `revert_operations`；只在人确认后调用 `RevertManager.apply_revert` | 继承 `Tool` |
| `harness.revert.RevertConfirmRail` | 新增；内部 | 拦截 `revert_operations`，以撤销单为内容发起确认中断 | 继承 `ConfirmInterruptRail` |

##### RevertManager

- 构造：`RevertManager(*, kv_store: BaseKVStore | None = None, storage_dir: str | Path | None = None, workspace_root: str | Path | None = None,
  dependency_dirs=..., build_output_dirs=..., file_size_cap: int | None = 1 << 30, use_clones: bool = True,
  declarations: dict[str, EffectDeclaration] | None = None, outward_commands=..., on_event: Callable[[RevertEvent], Any] | None = None,
  model_tool: bool = True, display_language: Callable[[], str] | None = None,
  command_check: Callable[[DeepAgent, str], str | None] | None = None)`。
  缺省 kv 为 `storage_dir/revert.db`（SQLite），`storage_dir` 缺省 `~/.openjiuwen/revert`，必须在工作区之外。
  `workspace_root` 用于宿主改的目录不是 agent 工作区的情况（CLI 改当前目录、swarm 改项目目录），沿用第一版语义。

| 关键方法签名 | 职责与调用条件 | 参数与返回值 | 异常与副作用 |
| --- | --- | --- | --- |
| `rails() -> list` | 注册到 DeepAgent 的全部 rail | `RevertRail`；`model_tool` 为真时再加 `RevertConfirmRail` | 无 |
| `rail() -> RevertRail` | 只取记录 rail | 同一实例 | 无 |
| `async attach(deep_agent: DeepAgent) -> None` | 宿主每轮开始前调用，代替自己注册 `rails()` | 已挂上的不重复；热重载丢掉的重挂；宿主重建 agent 时从旧 agent 卸下、挂到新 agent | 注册或卸载 rail；同一个管理器继续记录该会话 |
| `async list_rounds(session_id: str, *, limit: int \| None = None) -> list[RoundView]` | 任何时候 | 新轮在前；每轮含操作视图（可撤 / 灰显原因 / 已撤销 / 撤销项） | 无 |
| `async plan_revert(session_id: str, op_ids: list[int], *, initiator: Initiator = Initiator.HUMAN, reason: str = "") -> RevertPlan` | 人发起时会话须空闲；模型发起由工具在本轮内调用 | 返回含连带项、每对象动作、冲突的撤销单并保存 | 空闲检查失败、操作不存在或已撤销时抛 `BaseError` |
| `async apply_revert(approval: RevertApproval, *, round_number: int \| None = None) -> RevertResult` | 撤销单已由人确认 | `approval` 给出计划号与人对之后被改过的路径、单个动作的取舍（见 §5.3） | 先用同样的选择重算撤销单，签名不同则拒绝且不做改动；执行动作；写入撤销操作记录；人发起时登记待写入的说明 |
| `async decline_revert(plan_id: str) -> RevertPlan` | 人拒绝 | 返回作废后的撤销单 | 计划作废；不在等待确认时抛 `BaseError` |
| `release_session(session_id: str) -> bool`、`async delete_session(session_id: str) -> None` | 宿主切换或删除会话 | 同第一版 | 释放工作区锁 / 删除会话记录（内容仓库保留） |

##### RevertRail

| 回调 | 行为 |
| --- | --- |
| `init(agent)` | 给 bash、代码执行工具卡片加声明参数（`side_effect`、`reverse_command`、`external_paths`）；把会写的工具卡片标为 `parallel_safe=False`（D-05）；开启模型工具时注册 `list_revertible_operations`、`revert_operations` 两个工具（`exposure=DIRECT`）。`RevertConfirmRail` 不由它注册，随 `rails()` 交给宿主 |
| `before_invoke` | 认领工作区锁；轮号 +1；重新给工具加声明参数（工具可能被重载）；首轮在后台建立基线 |
| `on_user_message` | 把上下文里还没有的待写说明（按 id 判断）追加进本轮上下文，保存后出队（D-10）；失败则中止本轮，说明留在队列 |
| `before_tool_call` | 判定是否会写（§5.11 判定）；会写则：等待基线 → 扫描（把基线之后的变化记为外部改动并更新基线）→ 读包列表 → 备份声明的外部路径 → 写意图记录 |
| `after_tool_call` / `on_tool_exception` | 再扫描与读包列表，算出改动，生成撤销方式，写完成记录；工具失败也记录已发生的改动 |
| `after_invoke` | 保存基线；本轮操作整理为 `RoundView`，发 `ROUND_READY` 事件 |

#### 5.2.2 关键函数

| 函数 / 所属模块 | 签名 | 职责 | 约束 |
| --- | --- | --- | --- |
| `revert.planning.closure` | `closure(records: list[OperationRecord], selected: set[int]) -> list[OperationRecord]` | 计算连带项（§5.11） | 纯函数；结果按操作号降序 |
| `revert.planning.blockers` | `blockers(record: OperationRecord, has_object) -> list[str]` | 一个操作撤不了的原因（灰显） | 纯函数 |
| `RevertManager._build_plan`（内部） | — | 找出"之后被修改过"的路径（D-07）：撤销单里每个路径取最新相关操作的改后状态，与当前扫描或外部路径内容（`external.changed_since`）比较 | 只读 |
| `revert.workspace.changed_paths` | `changed_paths(before: Manifest, after: Manifest) -> dict[str, tuple[Entry \| None, Entry \| None]]` | 两份清单的差 | 纯函数 |
| `revert.dependencies.*` | 复用第一版 `list_packages`、`diff_packages`、`restore_environment`、`global_revert` | 包列表与撤销命令 | 同步函数，调用方放入线程 |

### 5.3 接口与消息契约

| 入口 / 消息 | 调用方 / 消费者 | 输入与成功结果 | 失败语义 |
| --- | --- | --- | --- |
| `RevertManager.list_rounds` | 宿主界面、CLI | `RoundView[]` | — |
| `RevertManager.plan_revert` → `apply_revert` | 宿主界面、CLI | 撤销单 → 人确认 → `RevertResult` | 会话正在运行、操作不存在、计划已过期时拒绝 |
| `list_revertible_operations(rounds: int = 5)` | 模型 | 最近几轮的操作，每项一行：可撤与撤销方式 / 灰显原因 / 已被谁撤销 | — |
| `revert_operations(op_ids: list[int], reason: str)` | 模型 | 中断请求确认；同意后返回撤销说明文本 | 人拒绝时返回拒绝说明，不执行；编号不存在或灰显时直接拒绝，不打扰人 |
| `RevertEvent(kind, session_id, round, detail, round_view, result)`，`kind` 为 `ROUND_READY` \| `REVERT_APPLIED` \| `REVERT_PARTIAL` \| `UNAVAILABLE` | `on_event` | 单向通知；`ROUND_READY` 附本轮 `RoundView`，撤销事件附 `RevertResult`；`STORAGE_LOW` 未实现 | 监听器异常只记日志 |

人发起时宿主展示撤销单；模型发起时，确认中断的 `message` 是撤销单的文字版，`metadata["revert_plan"]` 是完整的 `RevertPlan`，
`ui_options` 只有同意（`allow_once`）、拒绝（`reject`）两项。`RevertPlan` 的字段：

| 字段 | 含义 |
| --- | --- |
| `plan_id`、`initiator`、`reason` | 撤销单号；发起方；模型给的理由 |
| `selected` | 被选中的操作号 |
| `operations` | 要撤的操作，按操作号降序（`PlannedOperation`：`op_id`、`round`、`tool_name`、`args_summary`；`pulled_in` 表示连带进来；`actions`；`blockers` 为撤不了的部分及原因） |
| `operations[].actions` | 每个动作（`RevertAction`）：`action_id`（如 `"7:1"`）、`kind`（`stop` / `command` / `remove_env` / `restore_env` / `write` / `delete` / `external`）、`target`、`detail`；执行后填 `outcome` 与 `message` |
| `changed_after` | 之后被修改过的路径（默认不写回） |
| `signature` | 撤销单内容的摘要，执行前重算比较 |

`RevertApproval(plan_id: str, include_changed: list[str] = [], cancelled_actions: list[str] = [])`：人默认接受全部动作；
`include_changed` 列出 `changed_after` 中仍要覆盖的路径，`cancelled_actions` 列出不执行的动作号（任何动作都可取消，通常是命令）。
被取消的动作记 `CANCELLED`，被保留的路径记 `KEPT`，含这类动作的操作不算已撤销。未知字段直接报错，避免拼错字段名时人的取舍被静默忽略。

### 5.4 配置与能力控制

- 默认关闭；宿主构造 `RevertManager` 并注册 `rails()` 返回的全部 rail 即开启。只注册 `rail()` 时没有确认 rail，
  模型调用 `revert_operations` 一律返回"未经确认"，只剩人发起的撤销。
- CLI：`openjiuwen chat --revert` 或 `OPENJIUWEN_REVERT=1`（I-07，未实现）。
- `model_tool=False` 时不向模型暴露两个撤销工具，`rails()` 也只返回记录 rail，只保留人发起。
- 依赖目录名单、构建产物名单、对外命令名单、单文件上限、是否克隆可通过构造参数配置，缺省值同第一版；存储上限未实现（§5.11）。

### 5.5 数据模型与事实归属

| 数据 | 语义 | 权威位置 | 创建、更新与释放 |
| --- | --- | --- | --- |
| `OperationRecord` | 一次工具调用：`op_id`、`round`、`tool_name`、`args_summary`、类别、状态、`changes`、撤销方式、`revert_of`（若本身是撤销）、`initiator`、`reverted_by`。能否撤与原因不存，在 `OperationView` 中按 `planning.blockers` 计算 | kv `revert:<会话>:op:<12 位号>` | `before_tool_call` 写意图，`after_*` 写完成；被撤销时填 `reverted_by` |
| `Change` | 一个对象的改动：`kind`（`path` / `package` / `environment` / `global` / `external` / `process`）、`key`、`before`、`after` | 内嵌于 `OperationRecord` | 同上 |
| 文件内容 | 改前、改后的字节 | `objects/<工作区键>/<sha256 前两位>/<sha256>` | 扫描时写入；清理未实现（§5.11） |
| 基线清单 | 最近一次扫描结果 | kv `revert:workspace:<工作区键>:baseline` | 内存中每次扫描更新，每轮结束存入 kv |
| `RoundRecord`（清单视图为 `RoundView`） | 轮号、用户输入前 200 字、起止时间 | kv `revert:<会话>:round:<6 位号>` | `before_invoke` 创建，`after_invoke` 填结束时间 |
| `RevertPlan` / `RevertResult` | 撤销单与执行结果 | kv `revert:plan:<id>` | `plan_revert` 创建，`apply_revert`/`decline_revert` 更新 |
| 待写入的说明 | 人发起撤销后、下一轮之前的说明，id 为撤销单号 | kv `revert:<会话>:notes` | `apply_revert` 追加；下一轮 `on_user_message` 写进上下文并保存后移除 |

例子中 #8 的记录（节选）：

```json
{"op_id": 8, "round": 3, "tool_name": "bash", "args_summary": "python gen.py", "status": "succeeded",
 "changes": [
   {"kind": "path", "key": "report.md",  "before": null,               "after": ["f", "9f2c…", 2048]},
   {"kind": "path", "key": "data/a.csv", "before": ["f", "e489…", 160], "after": ["f", "71aa…", 412]}
 ],
 "revert_of": [], "reverted_by": null}
```

### 5.6 状态与生命周期

| 当前状态 | 输入 / 条件 | 下一状态 | 非法或重复操作 |
| --- | --- | --- | --- |
| 操作：意图 | 工具返回或抛错 | 已完成（可撤 / 灰显） | 进程在此状态中途退出：重启后记为"结果未知"，灰显 |
| 操作：已完成（可撤） | 某撤销单执行它成功 | 已撤销（`reverted_by` 指向撤销操作） | 已撤销的操作再次被选中：拒绝（"已被 #m 撤销"）；撤销记录本身也不能选（D-08） |
| 撤销单：已计划 | 人确认 / 拒绝 | 执行中 / 已作废 | 计划之后又有新操作改了相关对象：确认时重算，有变化则要求重新确认 |
| 撤销单：执行中 | 全部动作结束 | 完成 / 部分完成 | 进程中途退出：见 §5.8 |

### 5.7 正常执行流程

#### 5.7.1 记录一次会写的调用（#8）

1. `before_tool_call`：写意图记录；扫描工作区，只读大小、修改时间、inode 变了的文件，新内容存入仓库，扫描结果成为新的基线
   （调用之间别人造成的差异不单独记录，D-07 在计划时直接比较现状）。读依赖环境的指纹，变了才读完整列表；全局包命令先列全局包。备份声明的外部路径。
2. 工具执行。
3. `after_tool_call`：再扫描，前后两份清单的差就是 `changes`：`report.md` 新增、`data/a.csv` 修改。包列表若有差（#7），
   生成撤销命令；模型给了 `reverse_command`（#9）则记录；属于对外命令（#10）则标灰显。写完成记录，更新基线。

只读工具（读文件、搜索、联网查询）不扫描，不进清单。

#### 5.7.2 人撤销 #7、#8

1. 宿主调用 `plan_revert("s1", [7, 8])`：确认会话空闲；按 §5.11 计算连带项（例子中没有）；比较 `data/a.csv` 当前指纹与 #8 的改后指纹。
2. 宿主展示确认框；人确认后调用 `apply_revert`。
3. 在一次"撤销操作"的前后扫描之间，按操作号从大到小执行：#8 删除 `report.md`、写回 `data/a.csv`；#7 执行 `pip uninstall -y requests`
   并核对包列表回到改前状态。
4. 写入撤销操作（如 #11，`revert_of=[8, 7]`），在 #7、#8 上填 `reverted_by=11`；登记说明；发 `REVERT_APPLIED`。
5. 下一轮 `on_user_message` 把说明追加进上下文：
   `[撤销] 用户撤销了下列操作。写明“已…”的改动已经撤掉，之后不要再依赖它们；写明“已保留”“仍然有效”的部分还在：`，
   其后每个操作一行，如 `- 第 3 轮 #8 bash: python gen.py — 已撤销：已写回 data/a.csv（回到 #8 之前的内容）；已删除 report.md`，
   末行 `整体结果：全部完成。`

#### 5.7.3 撤销之后

#11 执行时同样被扫描，清单列出它改回的路径（`report.md`、`data/a.csv`），但灰显"撤销不能再撤"，直接选中会被拒绝。
之后再撤更早的、改过相同对象的操作时，#7、#8 已被撤销，#11 是撤销，都不连带；#11 把对象放回到了更早操作留下的状态，
所以这些路径也不会被标成"之后被改过"。

#### 5.7.4 模型撤销

1. 模型调用 `revert_operations(op_ids=[7], reason="装错了包")`。
2. `RevertConfirmRail` 在工具执行前调用 `plan_revert(..., initiator=MODEL)`，把撤销单放进确认中断交给人。
3. 人同意：工具调用 `apply_revert`，把说明作为工具结果返回；人拒绝：返回拒绝说明，不执行。
4. 撤销执行发生在本轮工具调用内部，该撤销操作计入本轮清单。

### 5.8 异常、中断与重试处理

- 记录意图失败（存储不可写、扫描出错）：拒绝本次工具调用并返回错误，保证没有未记录的写入（G-05，P-03）。
- 单项撤销失败（命令返回非 0、文件写不进去、包列表核对不一致）：该项记为失败；共享对象的其余项跳过；其他项继续；结果为"部分完成"，
  失败原因进说明（G-04）。
- 撤销留下了一部分：调用创建的目录里还有别的东西（保留，记"目录非空"）、之后被改过的路径按确认时的选择保留、
  被连带的操作在工作区外有撤不回的效果。该操作记"部分撤销"，结果为"部分完成"；确认单事先标出连带原因和撤不回的效果，
  说明逐项写出留下的部分。
- 调用后读不回外部路径（超过大小上限、读不了）：调用照常记录、照常列出，但灰显，原因写明调用新建或写过该路径、调用后状态没记录下来；
  不写回它，因为判断不了之后有没有人改过。
- 恢复目录权限：`chmod` 后读回权限，与改前一致才算撤掉；`chmod` 报错或读回不一致记失败，原因进结果和说明。
- 撤销工具的回执：返回 `False` 或回执说没撤掉记失败；回执说已提交、还没确认（例如定时任务删除只到了传输层）记"已提交、待确认"，
  该操作不算撤掉、可以再撤，结果为"部分完成"，说明写"效果可能还在"。
- 模型给的撤销命令找不到原目录（目录已删除，或记录没有目录）：不执行，记失败并写原因，防止在别的目录执行。
- 全局包列表读不了：该管理器不生成卸载或重装命令。只有这一种原因时操作灰显；同一条命令里还有别的管理器可撤时，
  操作照常可选，确认单和结果写明读不了的那一侧仍然有效。
- 撤销说明写不进上下文（创建或保存上下文失败）：本轮中止，说明留在队列，下一轮重试；已在上下文里的说明按 id 不重复追加。
- 执行中进程退出：每个操作的撤销完成后立即写回其状态，撤销单标"执行中"。重启后撤销单停在"执行中"、不能再执行，
  已完成的项保持已撤销，未完成的项仍可撤，由人重新计划；不自动重跑命令，避免重复执行。
- 确认后、执行前对象又被改动：`apply_revert` 重算撤销单，与确认时不一致则拒绝并要求重新确认。
- 撤销命令的安全检查：执行前经过 `check_injection` 与权限引擎；被拒绝则该项失败，原因写明。

### 5.9 并发与一致性

- 记录的归属依赖"同一时刻只有一个会写的调用在执行"（D-05）与"一个目录只有一个会话"（D-12）。
- 人发起的撤销只在会话没有正在运行的轮时接受（D-09）；模型发起的撤销运行在它自己的工具调用里，同样受 D-05 串行约束。
- 仍存在的窗口：调用执行期间，人在编辑器里改文件或后台进程写文件，会被算进这次调用的改动；
  调用之间的此类改动被记为外部改动（P-02、§9.2）。

### 5.10 持久化与恢复

记录、清单、撤销单、待写说明都在 kv（缺省 SQLite），文件内容在 `objects/`；进程重启后清单与撤销照常可用。
处于"意图"状态的记录在重启后改为"结果未知"。没有上下文需要恢复。

### 5.11 专项设计

**会写判定**：不记录的只有名单 `UNTRACKED_TOOLS`（读、搜索、计划、记忆写入、两个撤销工具）和服务器标了只读的 MCP 工具；
其余调用都扫描，包括声明为 `none` 的文件工具（`none` 表示工作区外没有效果，工作区内的改动靠扫描发现）。
bash 与代码执行按每次调用的 `side_effect` 声明判断能否撤；对外命令名单覆盖为不可逆但仍扫描（不可逆的命令也可能改工作区文件）。

**连带算法**：从选中集合出发，对每个被选中操作的每个对象，把操作号更大、未撤销、改了同一对象的操作加入集合，直到不再增加；
结果按操作号降序执行。对象键：工作区路径按路径；包按"环境 + 包名"；conda 环境的修订号按"环境 + 空包名"；全局包按"管理器 + 包名"；外部路径按绝对路径。
包按包名判断相关，所以撤销时也只动这次调用改过的包（D-04）；只能整体恢复的环境靠锁文件路径或修订号把同一环境的调用连起来。
目录与其下路径视为相关：删除目录的操作与改其下文件的操作互为同一对象。

**冲突判定（D-07）**：对撤销单中每个工作区路径，取"撤销单里对它的最新操作"的改后状态，与当前扫描结果比较；不同即"之后被修改过"。

**存储**（未实现，待办）：每条可撤或已撤操作引用的改前、改后内容都保留，直到会话删除或人清理。总量超过上限（缺省 100 GB）或磁盘剩余低于 20% 时
只发 `STORAGE_LOW`，不自动删除（沿用第一版 D-11）。提供 `prune(session_id, before_round)` 清理早期轮：
被清理轮的操作变为灰显"备份已清理"。目前内容只增不减，`STORAGE_LOW` 与 `prune` 都还没有。

**提示词**：bash 与代码执行的声明参数说明沿用第一版 v2 措辞；新增 `revert_operations` 工具描述，说明它需要人确认、只能撤清单中的操作号。

## 6. 影响面与实施设计

### 6.1 修改点与实施顺序

| 实施项 | 模块 / 文件 | 内容 | 前置 / 验证 |
| --- | --- | --- | --- |
| I-01 | `harness/revert/{models,store,manifest,objects,workspace,lock,rail,manager}.py` | 骨架：轮号、会写判定、调用前后扫描、操作记录、清单查询；会写工具标不可并行 | V-01、V-13 |
| I-02 | `harness/revert/{planning,manager}.py` | 文件撤销、连带、冲突判定、撤销记为新操作（终态）、说明写入上下文 | I-01；V-02–V-06 |
| I-03 | `harness/revert/effects.py`，bash / 代码执行卡片参数 | 声明参数、对外命令名单、模型撤销命令、安全检查 | I-01；V-10、V-11 |
| I-04 | `harness/revert/{dependencies,external,processes}.py` | 依赖环境、全局包、外部路径、后台进程 | I-02；V-14 |
| I-05 | `harness/revert/tool.py` | `revert_operations` 与确认中断 | I-02；V-07、V-08 |
| I-06 | `core/foundation/tool/mcp/` 与 `rails/security/tool_security_rail.py` | `McpToolCard.annotations`；权限引擎只读属性（他人模块，需相应检视人确认） | I-03 |
| I-07 | `harness/cli/` | `--revert`、每轮结束打印清单、`/revert`、`/revert <号…>`、`/revert round <n>` | I-05；V-15 |
| I-08 | jiuwenswarm | 换到上游最新 develop，接网页清单与确认框 | I-07；单独设计修订 |

每个实施项按仓库约定拆成 feat / test / docs 三个提交，推送到 `feature/tool-undo`。

### 6.2 文档同步

- spec：新增 `specs/harness/S_20_tool-undo.md`（随 I-01 起草，逐项补充契约与不变量）。
- 模块约定：`openjiuwen/harness/AGENTS.md` 模块地图与 spec 表加入 `revert/`。
- 实施归档：`features/F_<时间>_tool-revert.md`，逐实施项续写。
- 其他入口：`harness/cli/README.md` 的 `/revert` 用法。

## 7. 兼容与迁移

新增可选模块，默认关闭，不改变未开启时的任何行为。开启后唯一的行为差异是会写的工具不再并行（D-05）。
第一版的数据与本版不互通，两版位于不同分支，无需迁移。

## 8. 验证设计与通过条件

| 验证 ID | 场景 | 操作或入口 | 通过条件 | 层级 |
| --- | --- | --- | --- | --- |
| V-01 | 第 3 轮 4 次调用 | 脚本化模型跑一轮 | 清单 4 项；#8 列出 12 个文件；#10 灰显"对外操作"；只读调用不在清单中 | 单测 |
| V-02 | 撤 #8 | `plan_revert` + `apply_revert` | report.md 被删、a.csv 字节与改前一致；下一轮上下文末尾多一条撤销说明，此前消息不变 | 单测 |
| V-03 | 脚本 / `sed -i` 改文件 | bash 调用后撤销 | 改动被识别并写回 | 单测 |
| V-04 | 只勾 #2 | `plan_revert([2])` | 撤销单含 #5；执行后 hello.txt 为 `hello` | 单测 |
| V-05 | #8 后人改了 a.csv | `plan_revert([8])` | a.csv 在 `changed_after` 中、默认不写回；勾上后被覆盖 | 单测 |
| V-06 | 撤销是终态 | 选 #11；再撤一个更早的同对象操作 | #11 被拒绝（撤销不能再撤）；更早操作的撤销单不含 #11，路径不标"之后被改过" | 单测 |
| V-07 | 模型撤销，人同意 | 脚本化模型调用 `revert_operations` | 出现确认中断；同意后执行，工具结果含说明 | 单测 |
| V-08 | 模型撤销，人拒绝 | 同上，拒绝 | 不执行任何动作；工具结果为拒绝 | 单测 |
| V-09 | 运行中人发起撤销 | 轮进行中调用 `plan_revert` | 被拒绝；上下文无变化 | 单测 |
| V-10 | 模型给撤销命令 #9 | 撤 #9 | 命令经安全检查后执行；`rm -rf /` 这类被拒绝 | 单测 |
| V-11 | 撤销单中一项失败 | 让 #9 的命令返回非 0 | #9 失败；与 #9 共享对象的项跳过；其余完成；结果"部分完成" | 单测 |
| V-12 | 意图写不进存储 | 注入存储故障 | 该工具调用不执行，返回错误 | 单测 |
| V-13 | 扫描开销 | agent-core 仓库为工作区，连续 20 次 bash | 记录每次扫描耗时；中位数与第一版同量级（约 200 ms 内） | 系统测试 |
| V-14 | 真实包管理器 | `REVERT_REAL_PACKAGES=1` 下 pip/uv/npm/pnpm/yarn/conda/brew | 撤销后包列表与改前一致（brew 版本限制除外） | 系统测试 |
| V-15 | CLI | `openjiuwen chat --revert`，真实模型 | 每轮结束打印清单；`/revert 7` 弹确认并执行；下一轮模型知道 | 手动 |
| V-16 | 重启 | 新进程、同 kv | 清单与撤销照常；"意图"记录显示"结果未知" | 单测 |

所有单测用脚本化模型（`tests/unit_tests/fixtures/mock_llm`）与临时目录；变异检查方式沿用第一版（把关键判断换成空操作，对应测试应失败）。

## 9. 设计风险与已知限制

### 9.1 设计风险

| 风险 / 触发条件 | 影响 | 应对 | 核实方式 |
| --- | --- | --- | --- |
| 大工作区下每次会写的调用两次扫描太慢 | 每条 bash 多出可感知的延迟 | 调用后的扫描结果直接作为下一次调用前的基线，调用之间没人动文件时下一次前扫描只需 stat | V-13 |
| 模型不给或给错撤销命令 | 该项灰显或撤销失败 | 沿用第一版 v2 提示措辞；撤销前安全检查；失败单独报告 | 真实模型评测（第一版评测脚本） |
| 串行化后多条 bash 明显变慢 | 体验下降 | 只对会写的工具串行；只读工具不受影响 | 真实使用反馈 |

### 9.2 已知设计限制

- 撤销粒度是一次工具调用，不能只撤其中部分文件。
- 包是重装而非还原：需要联网或镜像，被下架的版本装不回，brew 装回当时最新版。
- 只撤某个包的升级时不检查其他包的依赖：之后装的包如果要求升级后的版本，撤销后它可能无法使用。
- 不处理：对外操作、子智能体装的全局包、未声明的工作区外写入、沙箱中的工作区；这些在清单中灰显或不出现。
- 调用执行期间别人对工作区的改动会算进这次调用；后台进程在调用结束后写的文件不属于任何清单项（P-02）。
- 文件的修改时间、属主、扩展属性不恢复；权限位恢复。设备文件、管道、socket 不记录。
- 撤销不能再撤；撤错了只能把原来的操作再做一遍。

## 10. 按日期记录的评审与设计修订

| 日期 | 评审人 / 确认方 | 评审或修订主题 | 结论 | 修改与依据 |
| --- | --- | --- | --- | --- |
| 2026-11-29 | 需求方（会话讨论） | 第二版思路：不回退上下文，只撤工具效果；按轮清单；人或模型触发；结果写入上下文；新基线 | 确认 | 形成 D-01、D-04、D-10、D-13 |
| 2026-11-29 | 需求方（会话讨论） | 第一批选择：命令改的文件、撤销冲突、模型撤销确认、core 基线 | 均选推荐项 | D-03、D-06、D-09（模型部分）、§3 基线 |
| 2026-11-29 | 需求方（会话讨论） | 第二批：清单范围、人改过的文件、撤不了的显示、测试入口 | 均选推荐项 | D-11、D-07、D-04（灰显）、D-13 |
| 2026-11-29 | 需求方（会话讨论） | 第三批：一项的粒度、并行调用、重做、人撤销时机 | 均选推荐项 | D-02、D-05、D-08、D-09（人部分） |
| 2026-11-29 | 需求方（会话讨论） | 整体方案复述 | 同意并要求写成设计文档 | 本文初稿；D-10、D-12 为讨论中提出的默认项 |
| 2026-11-30 | 需求方（会话讨论） | 设计初稿评审（含 P-01–P-03 与 §5.8 的默认处理） | 批准，开始开发 | status 改为 in-development，移入 designs/active |
| 2026-11-30 | 需求方（会话讨论） | 撤销能否再撤 | 改为不能再撤，推翻第三批的重做选择 | D-08、R-08、§5.7.3、V-06、V-14 |
| 2026-12-07 | 需求方（会话讨论） | 命名 | undo 改名为 revert（与 git revert 同义：任选操作反转、新记一条、历史不改写）；中文"撤销"与文档编号不变 | 全文标识符；对照表见 F_20261130_0350_tool-undo |
| 2026-12-07 | 外部检视（codex）与自查 | 接口段落与实现不一致 | 按实现修正：确认参数 `include_changed` / `cancelled_actions`、注册 `rails()`、工具参数 `op_ids` / `reason`、`apply_revert` / `decline_revert` 签名、事件种类、撤销单字段、数据位置、会写判定、崩溃后状态；CLI、存储上限、清理标为未实现 | §2 场景表、§5.2–§5.8、§5.11 |
| 2026-12-08 | 需求方（缺陷报告） | 撤销一次包升级卸载了之后独立安装的包 | D-04 原写"按改前的包列表重装 / 卸载"，与 §5.11 按包名判断相关矛盾：连带只看包名，执行却恢复整份列表。改为只装回或卸载这次调用改过的包；pnpm/yarn、conda 仍整体恢复，靠锁文件或修订号连带 | D-04、§5.11、§9.2；`B_20261208_0123_package-revert-removes-later-install` |
| 2026-12-08 | 需求方（缺陷报告） | 撤销结果把留下的部分算作完成；撤销说明在送达前出队 | 目录因非空保留、被连带操作的外部效果撤不回时，该操作记部分撤销、撤销单部分完成；确认单标出连带原因与撤不回的效果。说明的写入点从 `BEFORE_INVOKE` 改到 ReAct 加载上下文之后，写进并保存后才出队，按 id 去重 | D-10、§5.2.1、§5.7.2、§5.8、数据表；`B_20261208_0220_revert-result-counts-kept-parts-done`、`B_20261208_0221_revert-note-lost-before-delivery` |
| 2026-12-08 | 需求方（缺陷报告） | 工作区外文件调用后读不回时操作从清单消失；只改目录权限时撤销什么都不做却报告成功 | 调用后读不回的外部路径照常记录、灰显并写原因，不写回；只改了权限的目录新增恢复权限的动作，读回一致才算撤掉 | D-04、§5.8；`B_20261208_0910_outside-file-unread-after-call-unlisted`、`B_20261208_0911_directory-permission-revert-does-nothing` |
| 2026-12-08 | 需求方（缺陷报告） | 定时任务删除未成功或未确认仍报全部完成；cron 统一入口创建的任务不可撤；模型给的撤销命令丢了原目录；全局包列表读不了时操作消失、一条命令两个管理器只撤第一个 | 撤销工具按回执判断，区分失败、已提交待确认、已确认；统一 cron 工具按 action 声明；撤销命令在原调用目录执行，目录不明或已删除时不执行；每个管理器分别列表与生成命令，读不了的写明管理器和阶段、不猜命令，其余管理器照常撤 | D-04、§5.8；`B_20261208_1017_cron-delete-unconfirmed-reported-done`、`B_20261208_1018_unified-cron-add-not-revertible`、`B_20261208_1019_reverse-command-loses-directory`、`B_20261208_1020_global-list-failure-and-second-manager` |
| 2026-12-08 | 需求方（会话讨论） | 撤销放在 core 还是 swarm；自动权限模式下撤销命令不经 deny 规则复查 | 撤销留在 core（D-14）；新增 `attach`，热重载与重建 agent 由 core 处理；同一进程内的管理器共用工作区锁（D-12）；新增 `command_check`，宿主可补充撤销命令的检查，WorkSwarm 用它检查自动权限模式包住的 deny 规则 | D-12、D-14、§5.2.1；`B_20261208_1611_reverse-command-skips-wrapped-permission-rules` |

## 11. 参考与交接

- 第一版设计：`D-20261113-1506-recoverable-harness`，位于 LasVie/agent-core 分支 `feature/recoverable-harness` 的
  `.agents/agent-docs/designs/active/D-20261113-1506-recoverable-harness/design.md`；可复用模块的契约见同分支 `specs/harness/S_20_recoverable-harness.md`。
- 开发交接：范围见 §2.3；决策 D-01–D-14；待决 P-01–P-03（均不阻塞 I-01–I-05）；验收 V-01–V-16。
- 关联实施归档：尚无。
