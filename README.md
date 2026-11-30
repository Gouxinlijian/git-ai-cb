# git-ai-cb

独立、可下载安装的 **CodeBuddy AI 编码补录钩子**。

它不改造 [git-ai](https://github.com/git-ai-project/git-ai) 原版代码，与其**完全隔离**。作用只有一个：
**当 CodeBuddy 产生文件编辑时，把编辑事件转成 git-ai 能识别的 checkpoint，喂给 git-ai，
使 `git-ai stats` 能把这些编辑统计为 AI 行数。**

## 核心思路

本工具用 git-ai 的通用 **`agent-v1`** preset 接入，不依赖 CodeBuddy 专用 preset。
默认 Agent 名称为 `codebuddy`；模型名取自 CodeBuddy hook 输入的 `model` 字段
（如 `custom-local:deepseek-v4-pro` → `deepseek-v4-pro`），统计中显示为
`codebuddy::deepseek-v4-pro`。

如需自定义名称，在 CodeBuddy 进程可继承的环境中设置 `GIT_AI_CB_AGENT_NAME`
并重启 CodeBuddy。未设置或值为空时使用默认名称。此设置仅影响后续补录，
已有提交中的 `claude` 记录不会改名。

## 归因范围

- `PreToolUse`：为当前文件提交编辑前快照，不以 Agent 名称记录这份快照。
- `PostToolUse`：逐个补录工作区的未提交改动，包括已跟踪改动和未跟踪新文件。
- `Stop`：每轮会话结束时补录工作区改动，即使本轮未调用文件编辑工具。
  没有触发 CodeBuddy 事件的提交不在此范围内。
- 模型名：`Stop` 事件通常不带 `model`，会复用最近一次编辑事件记录的模型。
- 上限：单次最多补录 20 个文件（`GIT_AI_CB_MAX_FILES` 可调），超过 3MB 的文件跳过。

## 数据流

```
CodeBuddy 事件（PreToolUse / PostToolUse / Stop）
    │  hook.py
    ▼
解析 stdin，构造 agent-v1 数据
    │
    ▼
git-ai checkpoint agent-v1 --hook-input stdin
    │  （写入 git-ai 自己的 working_logs/<base_commit>/checkpoints.jsonl）
    ▼
git 提交 → git-ai 的 post-commit hook 把 working_log 转成 git note（refs/notes/ai）
    │
    ▼
git-ai stats / git-ai log / git-ai blame 显示 AI 行数
```

## 目录结构

```
git-ai-cb/
├── git-ai-cb        # 主命令（安装后为 ~/.local/bin/git-ai-cb）
├── hook.py          # 核心逻辑（解析 stdin、转换并调用 git-ai checkpoint）——install 后 CodeBuddy 直接调用它
├── hook.sh          # Git Bash 薄封装入口（可选：手动调用时用）
├── install.sh       # 安装（Unix / Linux / macOS / Git Bash）
├── install.ps1      # 安装（Windows PowerShell，自动定位 bash）
├── uninstall.sh     # 卸载：移除本工具的 hook 条目
├── update.sh        # 更新：拉最新后重新安装
├── status.sh        # 状态：查看版本、是否已安装、python 依赖
├── VERSION          # 版本号（如 0.2.0）
└── README.md
```

## 版本

版本号定义在仓库根目录的 `VERSION` 文件（当前 `0.2.3`）。
`hook.py` 会读取该文件作为 `__version__`，主命令及各脚本也会读取它用于展示。
升级时只需修改 `VERSION`。

## 安装（唯一一步用命令，跨平台）

### Windows（PowerShell / PowerShell Core）

```powershell
irm https://raw.githubusercontent.com/Gouxinlijian/git-ai-cb/main/install.ps1 | iex
```

`install.ps1` 会自动定位 Git Bash 的 `bash.exe`（多路径 + 从 git 逆向推导 + 注册表兜底），
无需手动把 bash 加进 PATH。

### Linux / macOS / Git Bash

```bash
curl -fsSL https://raw.githubusercontent.com/Gouxinlijian/git-ai-cb/main/install.sh | bash
```

脚本会：
1. 把 `hook.py` 等文件下载到 `~/.git-ai-cb/`；
2. 把主命令 `git-ai-cb` 安装到 `~/.local/bin/`；
3. 将 hook 注册进 `~/.codebuddy/settings.json`。

> 若 `~/.local/bin` 不在 PATH 中，请先执行：
> `echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.bashrc` 并重开终端。

> 前置依赖：git-ai 已安装且 `git-ai` 命令在 PATH 中。若 git-ai 未安装，
> hook 会静默不生效（不阻塞 CodeBuddy）。

重启 CodeBuddy 后生效。

## 日常命令（安装后，无需再 curl）

Git Bash、Linux、macOS 与 Windows PowerShell / cmd 下均可直接调用：

```bash
git-ai-cb -v                 # 查看版本
git-ai-cb status            # 查看安装状态（版本 / python / 落盘 / 是否注册）
git-ai-cb install           # 重新安装（幂等）
git-ai-cb update            # 更新到最新
git-ai-cb uninstall         # 卸载
git-ai-cb help              # 帮助
```

> Windows 下：安装会同时写入 `~/.local/bin/git-ai-cb`（bash 脚本，供 Git Bash 用）
> 和 `~/.local/bin/git-ai-cb.cmd`（CMD 包装，供 PowerShell / cmd 用），确保两种 shell 都能识别。

## 卸载

```bash
git-ai-cb uninstall
```

卸载只移除本工具注册的 hook 条目；如想彻底清理，可再删除 `~/.git-ai-cb/` 目录
和 `~/.local/bin/git-ai-cb`。

## 工作原理

1. CodeBuddy 触发文件编辑类工具（`Edit` / `Write` / `NotebookEdit` / `MultiEdit`）时，
   hook 收到 stdin JSON（含 `cwd`、`session_id`、`tool_name`、`tool_input.file_path`、`model` 等）。
2. `hook.py` 解析后：
   - 处理**文件编辑类**工具和 `Stop`，忽略 `Bash`/`Read`/`Grep`/`Glob` 等工具事件；
   - 定位 `.git` 目录（优先用被编辑文件路径），若不在 git 仓库则忽略；
   - `PreToolUse` 只为当前文件提交编辑前快照；`PostToolUse` 和 `Stop` 按工作区改动范围
     逐文件发送 `agent_name`、`model`、`conversation_id` 和文件路径。
3. git-ai 记录 checkpoint，并在提交后将归因写入 git note。

## 验证

安装并完成一次 CodeBuddy 编辑、`git commit` 后，运行：

```bash
git-ai stats HEAD --json
```

检查 `tool_model_breakdown` 是否包含 `codebuddy::<模型>`，或设置的自定义名称。

## 前置依赖

- `bash`（Windows 用 Git Bash）
- `python`（或 `python3`），用于 JSON 解析与记录写入
- 支持 `agent-v1` 的 `git-ai`（如 v1.7.6），且命令在 PATH 中

## 调试

设置环境变量后，hook 会输出调试日志到 `~/.git-ai-cb-debug.log`：

```bash
export GIT_AI_CB_DEBUG=1
```

## 说明

- 本工具只对 **CodeBuddy** 有效（通过 CodeBuddy 的 `settings.json` hook 机制注入），
  其他 AI 工具继续使用 git-ai 原版，不受任何影响。
- 本工具**不写 git-ai 的任何私有文件**，只调用 git-ai 公开的 `checkpoint` 命令，
  由 git-ai 自己负责 working_log 与 git note 的写入与归档，互不干扰、可随 git-ai 升级平滑兼容。
- 工作区补录也会扫描手动改动和手动新建的文件。补录范围不等于实际作者或最终 AI 占比；
  已有快照、未触发 Hook 或文件超限都可能影响结果。
