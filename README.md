# ChatGPT / Codex 本地会话清理工具

## NOTE: 该工具代码100%为AI生成，未经人工审查，请谨慎使用。

自用的本地网页小工具，用来查看并彻底清理 ChatGPT 桌面版（内部 bundle id 为
`com.openai.codex`）留在本机的会话记录、项目记录与孤儿残留。

只监听 `127.0.0.1`，不联网、不上传任何数据，也没有第三方依赖（仅用 Python 标准库）。

## 快速开始

Windows（PowerShell 或 CMD）：

```powershell
.\run.cmd
```

macOS：

```bash
./run.sh
```

也可以直接运行 `python -m chat_remover`（macOS 通常使用 `python3`）。Windows 启动脚本优先使用
`py -3`，未安装 Python Launcher 时使用 `python`，并启用 UTF-8 输出。

启动后会自动打开 `http://127.0.0.1:17777/`（端口被占用时自动递增）。按 `Ctrl+C` 停止服务。

要求：Windows 或 macOS + Python 3.9 及以上。

### 常用参数

| 参数 | 说明 |
| --- | --- |
| `--codex-home PATH` | 应用数据目录，默认 `~/.codex`（也可用环境变量 `CODEX_HOME`） |
| `--support-dir PATH` | 应用支持目录，按系统自动定位，见下文（也可用 `CODEX_SUPPORT_DIR`） |
| `--port N` | 起始端口，默认 `17777`，占用时自动递增 |
| `--no-browser` | 启动后不自动打开浏览器 |
| `--scan` | 只做只读扫描并把 JSON 快照打印到终端 |

### Windows 数据目录

- 会话数据默认读取 `%USERPROFILE%\.codex`，可用 `--codex-home` 或 `CODEX_HOME` 覆盖。
- 支持目录优先读取 `%APPDATA%\Codex`；不存在时，查找
  `%LOCALAPPDATA%\Packages\OpenAI.Codex_*\LocalCache\Roaming\Codex` 下已有的目录。
- macOS 支持目录仍为 `~/Library/Application Support/Codex`。
- 参数优先于环境变量，环境变量优先于自动定位。若提示找不到目录，可指定实际路径：

```powershell
.\run.cmd --codex-home "D:\Codex Data\.codex" --support-dir "D:\Codex Data\Codex"
```

如需先检查扫描结果而不启动网页：

```powershell
.\run.cmd --scan
```

Windows 运行中检测通过 Python 标准库调用系统原生进程枚举接口；检测到 `Codex.exe` / `ChatGPT.exe` 时阻止删除，
同名命令行进程也需先退出。进程检测失败时同样暂停删除，并在网页中显示原因。

## 功能

### 会话

- 列出 `~/.codex/state_5.sqlite` 中的所有会话：标题、项目、更新时间、本地体积、状态。
- 支持搜索、筛选、排序、勾选。
- 点开单个会话可以看到体积构成、延续段 ID、rollout 文件列表。
- 删除一个会话时，会清理它在本地各处的完整足迹：
  - `state_5.sqlite`：`threads` 及其子表（`thread_attachments`、`thread_dynamic_tools`、
    `guardian_review_feedback`、`thread_read_receipts`、`session_model_ids`、
    `thread_spawn_edges` 等）。
  - `thread_history_1.sqlite`：`thread_items`、`thread_turns`、`thread_realtime_items`、
    `thread_history_projection_state`（含该会话的全部延续段）。
  - `turn_metadata_1.sqlite`：对应的 `turns` 与 `facts`。
  - `goals_1.sqlite`、`queue_1.sqlite`：该会话的 goals / queued 记录。
  - `sqlite/codex.db`：`local` 主机下的目录条目、时间线、活动会话等。
  - 文件：`sessions/**/rollout-*`、`archived_sessions/*`、`plans/<thread_id>/`、
    `thread-writer-locks/<thread_id>.lock`、只被该会话引用的附件目录。
  - JSON：`session_index.jsonl` 条目、`storage-cache/*.json` 的 `threadBytes` 条目
    （并同步扣减 `totalBytes`）。

### 项目目录（按 cwd 整目录删除）

- 即使项目已从 ChatGPT 桌面端消失、或会话都成了“未归类”，只要本地还留有会话的 `cwd`
  或项目根目录，就会按目录列在「项目目录」页。
- 每个目录显示：完整路径、会话数、体积、关联的项目记录、孤立会话文件/过期目录条目数量，
  以及可展开的会话列表。
- 支持搜索、排序、勾选多个目录，一次**删除整个目录下的全部记录**：
  - 该目录下所有会话的完整本地足迹（跨库、rollout、plans、锁、附件、索引、缓存）；
  - 通过 `session_meta.cwd` 能归属到该目录的孤立会话文件、以及 `sqlite/codex.db` 中同 `cwd`
    的过期目录条目；
  - 可选（默认勾选）：删除“所有根路径都包含在所选目录中”的项目记录；仍有其他根路径的项目会保留。
- 在「项目」页每行、以及「孤儿残留 → 空项目」每一项上都有「删除该目录全部记录」按钮：
  会选中该项目的全部根目录并只删除该项目记录，适合一次清掉旧项目目录的所有聊天记录。

### 项目

- 列出 `state_5.projects` 中的项目、关联会话数（按 `project_id`）以及按根路径匹配到的会话数
  （按会话 `cwd`），空项目单独标记；每行提供「删除目录全部记录」按钮。
- 删除项目默认只删除项目记录、项目路径记录、幂等键，并把关联会话的 `project_id` 置空
  （会话保留）。
- 预览时可勾选“连同项目内的会话一起彻底删除”进行级联删除。
- 不会删除磁盘上的项目目录本身，只清理应用内的项目记录和关联。

### 孤儿残留

“孤儿”指不属于任何现存会话（也不是其延续段）的本地数据。工具会分组列出：

- 空项目（`state_5.projects` 中已无关联会话）
- 孤儿历史记录（`thread_history_1.sqlite` 中不存在于索引的 `thread_id`）
- 孤立 turn 元数据、孤立会话文件（`sessions/`、`archived_sessions/`）
- 未引用附件目录、孤立写入锁、孤立产物会话（`artifact-sessions`）
- 过期 `session_index.jsonl` / `storage-cache` 条目
- 过期本地目录条目（`sqlite/codex.db` 的 `local` 主机；云端 `chatgpt:*` 条目不算）
- 缺失 rollout 文件的会话（仅提示，不自动删除）

「空项目」组会完整显示所有项目及每个项目的全部根路径，并标出“按路径匹配 N 个会话”。
在预览中可勾选“同时删除这些空项目根目录下的全部会话”，把项目记录和这些目录下的会话一起清掉；
也可以直接点该项的「删除该目录全部记录」。

> rollout 文件名的格式是 `rollout-<时间>-<会话ID>[_<延续段ID>].jsonl[.zst]`。
> 延续段 ID 属于对应的现存会话，工具会把它并入该会话的体积与删除范围，不会单独误判为孤儿。

### 高级清理选项（默认关闭）

- 同时清理 `logs_2.sqlite` 中该会话的日志
- 同时清理 `memories_1.sqlite` 中该会话的记忆导出
- 同时清理 `artifact-sessions` 中该会话的产物登记及只被该会话引用的文档/载荷

## 安全说明

- **删除前必须完全退出 ChatGPT/Codex**（macOS 使用 ⌘Q；Windows 从应用菜单或系统托盘退出）。
  工具通过 Chromium `SingletonLock` 或系统进程检测判断应用是否
  仍在运行，运行中会拒绝执行删除，避免 SQLite WAL 冲突或删除后被应用重新写回。
- **删除不可恢复，不备份、不写入废纸篓**。每次删除前会强制展示精确的 dry-run 预览
  （每个数据库表的行数、每个文件/目录及大小），并要求勾选确认 + 手动输入 `DELETE`。
- 所有删除路径都会校验必须位于选定的会话数据目录或应用支持目录之内；
  越界路径会被拒绝。
- 不会删除 `~/.codex/worktrees`（可能含用户代码）、`visualizations/`、各类缓存。
- 服务只监听 `127.0.0.1`，并校验 `Host` 头与 JSON `Content-Type`，避免 DNS rebinding 与跨站请求。

## 测试

```shell
python -m unittest discover -s tests -v
```

测试全部在临时夹具目录中进行，不会读写真实数据。覆盖：孤儿/延续段识别、会话删除的跨库与文件清理、
项目解绑与级联删除、孤儿清理、幂等性、运行中拦截、路径越界校验、HTTP API 端到端流程，
以及 Windows 目录定位、盘符/UNC/扩展路径归一化、SQLite URI、进程查询和命令行扫描。

## 代码结构

```text
chat_remover/
  discover.py   只读扫描，构建线程/项目/孤儿模型与体积统计
  planner.py    生成精确的删除计划（dry-run 预览与实际执行共用同一份动作列表）
  executor.py   执行删除计划（按库事务 + 文件删除 + JSON 原子重写 + 事后校验）
  server.py     本地 HTTP 服务与 JSON API
  __main__.py   命令行入口
  web/          单页前端（原生 HTML/CSS/JS，无构建步骤）
tests/
  test_remover.py
```

## 说明

- 本工具支持 Windows / macOS 中采用 `.codex` SQLite、rollout 及 Codex 支持目录布局的数据；
  不适用于使用其他存储格式的 ChatGPT 客户端，也不会清理 WSL 内部的数据（需在 WSL 中单独指定路径运行）。
  应用升级导致表结构变化时，
  缺失的表/列会被安全跳过，预览里会反映实际能清理的内容。
- 未包含在同一次删除里的数据（例如日志、记忆、产物）仍可在预览的“高级清理选项”中勾选后一并清理。
