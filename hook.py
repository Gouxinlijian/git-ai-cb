#!/usr/bin/env python3
"""git-ai-cb: 把 CodeBuddy 的编辑事件「喂」给 git-ai，使 `git-ai stats` 能统计到。

使用 git-ai 的通用 `agent-v1` checkpoint，直接传入 Agent 名称和模型名。
名称默认是 codebuddy，可通过 GIT_AI_CB_AGENT_NAME 覆盖。

输入：stdin 传入 CodeBuddy hook 的 JSON。
输出：无（失败时静默，保证不阻塞 CodeBuddy 工具调用）。

归因范围：PreToolUse 补录当前文件，PostToolUse 和 Stop 补录工作区改动。
"""
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime
from uuid import uuid4

# 版本号：优先读取同目录的 VERSION 文件，缺失时回退到内置默认值。
__version__ = "0.2.3"
try:
    _version_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "VERSION")
    if os.path.isfile(_version_file):
        with open(_version_file, "r", encoding="utf-8") as _f:
            _v = _f.read().strip()
            if _v:
                __version__ = _v
except Exception:
    pass

# CodeBuddy 中「文件编辑类」工具名（大小写不敏感）。
# 其余工具（Bash/Read/Grep/Glob/task 等）一律不记录，避免噪声。
FILE_EDIT_TOOLS = {
    "write",
    "edit",
    "multiedit",
    "notebookedit",
    "replace_in_file",
    "write_to_file",
}

DEFAULT_AGENT_NAME = "codebuddy"

# 一次补录最多处理多少个改动文件（防止大仓库拖慢 CodeBuddy 工具调用）。
# 可用环境变量 GIT_AI_CB_MAX_FILES 覆盖。
MAX_CHECKPOINT_FILES = 20

# git-ai 单文件上限为 3MB，超过的文件直接跳过，避免必然失败的调用。
MAX_CHECKPOINT_FILE_SIZE = 3 * 1024 * 1024


def _log(msg: str) -> None:
    """调试日志，默认关闭。可用环境变量 GIT_AI_CB_DEBUG=1 打开。"""
    if os.environ.get("GIT_AI_CB_DEBUG") == "1":
        try:
            path = os.path.join(os.path.expanduser("~"), ".git-ai-cb-debug.log")
            with open(path, "a", encoding="utf-8") as f:
                f.write("[%s] %s\n" % (datetime.now().isoformat(), msg))
        except Exception:
            pass


def read_stdin() -> dict:
    raw = sys.stdin.buffer.read()
    if not raw:
        return {}
    try:
        raw = raw.decode("utf-8-sig")
    except Exception:
        raw = raw.decode("latin-1", errors="ignore")
    # 兼容部分渠道额外包裹的 BOM 字符。
    raw = raw.lstrip("\ufeff")
    raw = raw.strip()
    if raw.startswith("```"):
        raw = raw.strip("`")
        if raw.startswith("json"):
            raw = raw[4:]
        raw = raw.strip()
    try:
        return json.loads(raw)
    except Exception as e:
        _log("stdin JSON 解析失败: %s, raw=%r" % (e, raw[:200]))
        return {}


def get_first(data: dict, *keys, default=None):
    for k in keys:
        v = data.get(k)
        if v is not None and v != "":
            return v
    return default


def locate_git_binary():
    """定位 git 可执行文件：优先 PATH，其次常见的 Program Files 路径。"""
    git = shutil.which("git")
    if git:
        return git
    candidates = [
        r"C:\Program Files\Git\cmd\git.exe",
        r"C:\Program Files\Git\bin\git.exe",
        r"C:\Program Files (x86)\Git\cmd\git.exe",
        "/usr/bin/git",
        "/usr/local/bin/git",
    ]
    for c in candidates:
        if os.path.isfile(c):
            return c
    return "git"


def cmd_git_ai():
    """返回调用 git-ai 的命令行形式。

    注意：必须用不带 `.EXE` 后缀的小写命令名 `git-ai`，而不是完整路径
    （如 `C:\\...\\git-ai.EXE`）。git-ai 是个 git proxy，当 argv[0] 以大写
    `.EXE` 结尾时，它会误判为 git 转发，导致 `checkpoint` 被当作 git 子命令
    报 `git: 'checkpoint' is not a git command`。用裸命令名让 shell 解析即可。
    """
    if shutil.which("git-ai"):
        return "git-ai"
    return None


def find_git_dir(start: str) -> str:
    """向上查找 .git 目录（支持普通仓库与 worktree 的 .git 文件）。"""
    cur = os.path.abspath(start or ".")
    if os.path.isfile(cur):
        cur = os.path.dirname(cur)
    for _ in range(50):
        p = os.path.join(cur, ".git")
        if os.path.isdir(p):
            return p
        if os.path.isfile(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    line = f.readline().strip()
                if line.startswith("gitdir:"):
                    gd = line[len("gitdir:"):].strip()
                    if os.path.isdir(gd):
                        return gd
            except Exception:
                pass
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return ""


def normalize_model(model: str) -> str:
    """从 CodeBuddy 的 model 字段提取真实模型名。

    CodeBuddy 形如 "custom-local:deepseek-v4-pro"，git-ai 只关心冒号后的真实模型。
    若没有冒号则原样返回。
    """
    if not model:
        return "unknown"
    model = str(model).strip()
    if model == "":
        return "unknown"
    # "custom-local:deepseek-v4-pro" -> "deepseek-v4-pro"
    if ":" in model:
        return model.rsplit(":", 1)[-1].strip() or "unknown"
    return model


def _git_paths(workdir: str, *args):
    """执行 git 并返回 NUL 分隔的路径列表；执行失败返回 None。"""
    try:
        proc = subprocess.run(
            [locate_git_binary()] + list(args),
            cwd=workdir,
            capture_output=True,
            timeout=10,
        )
    except Exception as e:
        _log("git %s 执行失败: %s" % (" ".join(args), e))
        return None
    if proc.returncode != 0:
        return None
    return [p for p in proc.stdout.decode("utf-8", "ignore").split("\0") if p]


def list_workspace_changes(workdir: str) -> list:
    """列出工作区全部未提交改动文件（已跟踪改动 + 未跟踪新文件）的绝对路径。

    返回列表，由调用方逐个补录。
    """
    tracked = _git_paths(workdir, "diff", "--name-only", "-z", "HEAD")
    if tracked is None:
        # 仓库还没有 HEAD（首次提交前），退化为「工作区 + 暂存区」。
        tracked = (_git_paths(workdir, "diff", "--name-only", "-z") or []) + (
            _git_paths(workdir, "diff", "--cached", "--name-only", "-z") or []
        )
    untracked = _git_paths(workdir, "ls-files", "--others", "--exclude-standard", "-z") or []

    files = []
    for rel in tracked + untracked:
        full = os.path.abspath(os.path.join(workdir, rel.replace("/", os.sep)))
        try:
            if not os.path.isfile(full):
                continue  # 已删除的文件不需要补录
            if os.path.getsize(full) > MAX_CHECKPOINT_FILE_SIZE:
                continue  # 超过 git-ai 上限，必然失败
        except OSError:
            continue
        files.append(full)
    return files


def max_checkpoint_files() -> int:
    try:
        v = int(os.environ.get("GIT_AI_CB_MAX_FILES", ""))
        if v > 0:
            return v
    except Exception:
        pass
    return MAX_CHECKPOINT_FILES


def state_path() -> str:
    return os.path.join(os.path.expanduser("~"), ".git-ai-cb-state.json")


def load_state() -> dict:
    try:
        with open(state_path(), "r", encoding="utf-8") as f:
            s = json.load(f)
        return s if isinstance(s, dict) else {}
    except Exception:
        return {}


def save_state(workdir: str, model: str) -> None:
    """记住最近一次补录的仓库与模型，供 Stop 事件兜底使用。"""
    try:
        with open(state_path(), "w", encoding="utf-8") as f:
            json.dump({"workdir": workdir, "model": model}, f, ensure_ascii=False)
    except Exception as e:
        _log("写状态文件失败: %s" % e)


def main() -> None:
    data = read_stdin()
    if not data:
        return

    event = str(get_first(data, "hook_event_name", "hookEventName", default="PostToolUse"))
    tool = get_first(data, "tool_name", "toolName", default="")
    is_edit = isinstance(tool, str) and tool != "" and tool.lower() in FILE_EDIT_TOOLS
    # Stop：本轮 AI 结束，最后再做一次全量补录，覆盖「纯手动改动」场景。
    is_stop = event.lower() in ("stop", "sessionend")
    if not is_edit and not is_stop:
        return

    state = load_state()
    cwd = get_first(data, "cwd", "workingDirectory") or os.getcwd()
    ti = data.get("tool_input") or {}
    file_path = ""
    if isinstance(ti, dict):
        file_path = ti.get("file_path") or ti.get("filePath") or ti.get("path") or ""

    # 定位 git 目录：CodeBuddy IDE 传的 cwd 可能是 IDE 安装目录，
    # 优先用「被编辑文件」的路径定位 .git，找不到再回退到 cwd；
    # Stop 事件没有文件路径，cwd 也找不到时用上次记录的仓库。
    git_dir = ""
    for base in ([file_path] if file_path else []) + [cwd]:
        gd = find_git_dir(base)
        if gd:
            git_dir = gd
            break
    if not git_dir and is_stop:
        gd = find_git_dir(state.get("workdir", "") or "")
        if gd:
            git_dir = gd
    if not git_dir:
        _log("未找到 .git 目录: cwd=%s file=%s" % (cwd, file_path))
        return

    git_ai = cmd_git_ai()
    if not git_ai:
        _log("未找到 git-ai 可执行文件")
        return

    workdir = os.path.dirname(git_dir) or cwd
    raw_model = get_first(data, "model", default="")
    if not raw_model and is_stop:
        raw_model = state.get("model", "")
    model = normalize_model(raw_model)
    agent_name = os.environ.get("GIT_AI_CB_AGENT_NAME", "").strip() or DEFAULT_AGENT_NAME
    session_id = str(get_first(data, "session_id", "sessionId", default="")).strip() or uuid4().hex
    is_pre_edit = event == "PreToolUse"

    # 补录目标：
    #   PreToolUse  —— 只为当前文件记录编辑前快照；
    #   PostToolUse —— 当前文件 + 工作区全部改动；
    #   Stop        —— 工作区全部改动。
    targets = []
    seen = set()
    if file_path:
        cur = file_path if os.path.isabs(file_path) else os.path.join(workdir, file_path)
        cur = os.path.abspath(cur)
        targets.append(cur)
        seen.add(os.path.normcase(cur))
    if is_stop or event.lower() == "posttooluse":
        for f in list_workspace_changes(workdir):
            key = os.path.normcase(f)
            if key not in seen:
                seen.add(key)
                targets.append(f)

    limit = max_checkpoint_files()
    if len(targets) > limit:
        _log("改动文件 %d 个，超过上限 %d，仅补录前 %d 个" % (len(targets), limit, limit))
        targets = targets[:limit]

    ok = 0
    for target in targets:
        if is_pre_edit:
            payload = {
                "type": "human",
                "repo_working_dir": workdir,
                "will_edit_filepaths": [target],
            }
        else:
            payload = {
                "type": "ai_agent",
                "repo_working_dir": workdir,
                "edited_filepaths": [target],
                "agent_name": agent_name,
                "model": model,
                "conversation_id": session_id,
            }
        try:
            proc = subprocess.run(
                [git_ai, "checkpoint", "agent-v1", "--hook-input", "stdin"],
                input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                cwd=workdir,
                capture_output=True,
                timeout=15,
            )
        except FileNotFoundError:
            _log("git-ai 执行失败（找不到文件）: %s" % git_ai)
            return
        except subprocess.TimeoutExpired:
            _log("git-ai checkpoint 超时: %s" % target)
            continue
        except Exception as e:
            _log("git-ai checkpoint 异常: %s" % e)
            continue

        if proc.returncode != 0:
            _log(
                "git-ai checkpoint 返回 %s (file=%s)\n  stdout=%s\n  stderr=%s"
                % (proc.returncode, target,
                   proc.stdout.decode("utf-8", "ignore")[:300],
                   proc.stderr.decode("utf-8", "ignore")[:300])
            )
            continue
        ok += 1

    if ok:
        save_state(workdir, model)
    _log("已提交 checkpoint: event=%s model=%s files=%d/%d" % (event, model, ok, len(targets)))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        try:
            with open(os.path.join(os.path.expanduser("~"), ".git-ai-cb-debug.log"), "a", encoding="utf-8") as _ef:
                _ef.write("[%s] hook 异常: %s\n" % (datetime.now().isoformat(), e))
        except Exception:
            pass
