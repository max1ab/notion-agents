import hashlib
import os
import signal
import subprocess
import tomllib
from pathlib import Path


def project_path(project):
    if project.get("error"):
        raise ValueError(project["error"])
    path = Path(project["path"]).expanduser()
    if not path.is_absolute():
        raise ValueError("项目目录必须是绝对路径")
    try:
        if path.is_dir():
            return path.resolve()
    except (OSError, RuntimeError) as error:
        raise ValueError(f"无法读取项目目录：{path}") from error
    raise ValueError(f"项目目录不存在：{path}")


def provider(root, project=None):
    if project is not None and (mode := project.get("workspace_provider")) is not None:
        if mode not in ("direct", "worktree"):
            raise ValueError("项目配置的 workspace_provider 必须为 direct 或 worktree")
        return mode
    config = root / ".notion-agent.toml"
    try:
        data = tomllib.loads(config.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        if config.is_symlink():
            raise ValueError(f"项目配置 {config.name} 指向不存在的文件") from error
        return "direct"
    except (OSError, ValueError) as error:
        raise ValueError(f"无法读取项目配置 {config.name}：{error}") from error
    settings = data.get("workspace", {})
    if not isinstance(settings, dict) or settings.get("provider", "direct") not in ("direct", "worktree"):
        raise ValueError(".notion-agent.toml 的 workspace.provider 必须为 direct 或 worktree")
    return settings.get("provider", "direct")


def plan(project, state_dir, page_id, *, mode=None):
    """Resolve the execution directory without creating it or changing Git state."""
    root = project_path(project)
    if mode is None:
        mode = provider(root, project)
    elif mode not in ("direct", "worktree"):
        raise ValueError("工作区模式必须为 direct 或 worktree")
    result = {"project_root": str(root), "workspace": str(root), "workspace_provider": mode}
    if mode == "worktree":
        key = hashlib.sha256(page_id.replace("-", "").lower().encode()).hexdigest()[:24]
        result.update(workspace=str(state_dir / "worktrees" / key), workspace_branch=f"notion-agent/{key}")
    return result


def recorded_root(run):
    if "project_root" in run:
        return Path(run["project_root"])
    # Existing records ran directly in the configured directory.
    return Path(run.get("workspace") or run["project_settings"]["path"]).resolve()


def same_workspace(run, planned):
    directory = Path(run.get("workspace") or run["project_settings"]["path"])
    if "project_root" not in run:
        directory = directory.resolve()
    return recorded_root(run) == Path(planned["project_root"]) and directory == Path(planned["workspace"])


def _git(root, env, *args, failure):
    argv = ["git", "-c", "core.hooksPath=/dev/null", "-C", str(root), *args]
    try:
        process = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, text=True, errors="surrogateescape", start_new_session=True)
    except FileNotFoundError as error:
        raise ValueError("启用 worktree 的项目需要本机 PATH 中的 Git") from error
    with process:
        try:
            output, _ = process.communicate(timeout=60)
        except subprocess.TimeoutExpired as error:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
            raise ValueError(f"{failure}（Git 超时）") from error
    if process.returncode:
        raise ValueError(failure)
    return output


def _registered_worktree(root, directory, env):
    listing = _git(root, env, "worktree", "list", "--porcelain", "-z", failure="无法读取 Git worktree 列表")
    for block in listing.split("\0\0"):
        first, _, rest = block.partition("\0")
        if first.startswith("worktree ") and Path(first.removeprefix("worktree ")) == directory:
            return rest.split("\0")
    return None


_UNSET = object()


def _git_env(env=None):
    # Inherited Git variables can redirect even an explicit -C to another repository.
    source = os.environ if env is None else env
    return {key: value for key, value in source.items() if not key.startswith("GIT_")}


def _safe_resolve(path: Path) -> Path:
    try:
        return path.resolve()
    except (OSError, RuntimeError):
        return path


def execution_directory(target) -> Path:
    if isinstance(target, (str, os.PathLike)):
        return Path(target)
    return Path(target.get("workspace") or target["project_settings"]["path"])


def same_directory(first: Path, second: Path) -> bool:
    first = _safe_resolve(first)
    second = _safe_resolve(second)
    if first == second:
        return True
    try:
        return first.samefile(second)
    except OSError:
        return False


def _worktree_settings(run, env):
    root = recorded_root(run)
    directory = Path(run["workspace"])
    if directory.resolve() != directory:
        raise ValueError("worktree 路径经过符号链接，请核对原目录")
    git_env = _git_env(env)
    failure = "启用 worktree 的项目需要将本机目录配置为 Git 仓库根目录"
    top = _git(root, git_env, "rev-parse", "--show-toplevel", failure=failure)
    if Path(top.removesuffix("\n")).resolve() != root:
        raise ValueError(failure)
    return root, directory, git_env


def _verify_worktree(root, directory, branch, registration, env):
    failure = "原 worktree 已不存在或目录、仓库、分支发生变化，请先核对原工作区"
    if (not directory.is_dir() or not (directory / ".git").is_file()
            or registration is None or f"branch refs/heads/{branch}" not in registration):
        raise ValueError(failure)
    for_path = ("rev-parse", "--path-format=absolute", "--git-common-dir")
    project_git = _git(root, env, *for_path, failure=failure)
    worktree_git = _git(directory, env, *for_path, failure=failure)
    if Path(project_git.removesuffix("\n")).resolve() != Path(worktree_git.removesuffix("\n")).resolve():
        raise ValueError(failure)


def verify_worktree(run, env):
    root, directory, env = _worktree_settings(run, env)
    _verify_worktree(root, directory, run["workspace_branch"], _registered_worktree(root, directory, env), env)


def prepare(run, env):
    """Materialize a locally recorded plan after the Notion claim has been confirmed."""
    root, directory, env = _worktree_settings(run, env)
    branch = run["workspace_branch"]
    registration = _registered_worktree(root, directory, env)
    if run.get("workspace_ready"):
        _verify_worktree(root, directory, branch, registration, env)
        return {}
    if registration is not None or directory.exists():
        raise ValueError("预定 worktree 路径已有目录或 Git 注册记录，请人工核对后重试")
    base = _git(root, env, "rev-parse", "--verify", "HEAD^{commit}", failure="启用 worktree 的项目需要至少一个 Git 提交").strip()
    directory.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    _git(root, env, "worktree", "add", "-b", branch, "--", str(directory), base,
         failure=f"创建 Git worktree 失败，请核对保留的目录及分支 {branch}")
    return {"workspace_base": base, "workspace_ready": True}


def git_toplevel(directory: Path, env=None) -> Path | None:
    try:
        if not directory.is_dir():
            return None
        top = _git(directory, _git_env(env), "rev-parse", "--show-toplevel", failure="无法确定 Git 工作区")
    except (OSError, ValueError):
        return None
    raw = top.removesuffix("\n")
    return _safe_resolve(Path(raw)) if raw else None


def worktree_root(target, env=None) -> Path | None:
    directory = execution_directory(target)
    # Preparation can briefly create an empty directory before Git installs its
    # metadata. No agent runs there until prepare() validates and succeeds.
    if (isinstance(target, dict) and target.get("workspace_branch")
            and target.get("workspace_preparing") and not target.get("workspace_ready")):
        project_root = recorded_root(target)
        project_top = git_toplevel(project_root, env)
        if project_top is not None and same_directory(project_top, project_root):
            return _safe_resolve(directory)
    try:
        exists = directory.exists() or directory.is_symlink()
    except OSError:
        exists = False
    if exists:
        return git_toplevel(directory, env)
    # A newly planned built-in worktree does not exist yet before claim/prepare; once created,
    # its Git worktree root will be the worktree directory itself.
    if isinstance(target, dict) and target.get("workspace_branch") and not target.get("workspace_ready"):
        project_root = recorded_root(target)
        project_top = git_toplevel(project_root, env)
        if project_top is not None and same_directory(project_top, project_root):
            return _safe_resolve(directory)
    return None


def overlaps(first: Path, second: Path):
    first = _safe_resolve(first)
    second = _safe_resolve(second)
    if first.is_relative_to(second) or second.is_relative_to(first):
        return True
    # Different spellings can refer to the same directory on case-insensitive volumes.
    for directory, other in ((first, second), (second, first)):
        for ancestor in (other, *other.parents):
            try:
                if directory.samefile(ancestor):
                    return True
            except OSError:
                continue
    return False


def conflicts(first, second, *, env=None, first_root=_UNSET, second_root=_UNSET) -> bool:
    first_dir = execution_directory(first)
    second_dir = execution_directory(second)
    if first_root is _UNSET:
        first_root = worktree_root(first, env)
    if first_root is not None:
        if second_root is _UNSET:
            second_root = worktree_root(second, env)
        if second_root is not None:
            return same_directory(first_root, second_root)
    return overlaps(first_dir, second_dir)
