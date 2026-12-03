from pathlib import Path
import re


WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def sanitize_project_dirname(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "-", name.strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned or cleaned in (".", ".."):
        raise ValueError(f"项目名称无法转换为有效目录名：{name!r}")
    if cleaned.split(".", 1)[0].upper() in WINDOWS_RESERVED:
        cleaned = "_" + cleaned
    return cleaned


def project_dir_for_name(projects_root: Path, name: str) -> Path:
    root = Path(projects_root).expanduser().resolve()
    if not Path(projects_root).expanduser().is_absolute():
        raise ValueError("projects_root 必须是绝对路径")
    folder = sanitize_project_dirname(name)
    target = (root / folder).resolve()
    if target.parent != root:
        raise ValueError(f"项目目录越出根目录：{target}")
    return target


def ensure_project_dir(path: Path, *, projects_root: Path | None = None, allow_create: bool = False) -> Path:
    raw = Path(path).expanduser()
    if not raw.is_absolute():
        raise ValueError("项目目录必须是绝对路径")
    resolved = raw.resolve()
    if resolved.exists() and not resolved.is_dir():
        raise ValueError(f"项目路径不是目录：{raw}")
    if not resolved.is_dir():
        if not allow_create:
            raise ValueError(f"项目目录不存在：{raw}")
        if projects_root is not None:
            root = Path(projects_root).expanduser().resolve()
            if resolved == root or not resolved.is_relative_to(root):
                raise ValueError(f"自动创建的项目目录必须位于 {root} 下：{raw}")
        resolved.mkdir(parents=True, exist_ok=True)
    return resolved


def validate(project, kind):
    if project.get("error"):
        raise ValueError(project["error"])
    path = Path(project["path"]).expanduser()
    if not path.is_absolute():
        raise ValueError("项目目录必须是绝对路径")
    if not path.is_dir():
        raise ValueError(f"项目目录不存在：{path}")


def prepare(project, kind, run_dir, run_id):
    validate(project, kind)
    return {"workspace": str(Path(project["path"]).expanduser().resolve())}


def overlaps(first: Path, second: Path):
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
