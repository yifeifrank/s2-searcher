"""Small, deterministic input identities and completion manifests.

These check accidental reuse and byte changes; they are not an isolation boundary
or evidence of scientific correctness.
"""
from __future__ import annotations

import hashlib
import json
import os
from contextlib import contextmanager
from copy import deepcopy
from functools import lru_cache
from pathlib import Path
from typing import Any


LEGACY_INPUT_VERSION = "research-input-v1"
INPUT_VERSION = "research-input-v2"
LEGACY_COMPLETION_VERSION = "research-completion-v1"
COMPLETION_VERSION = "research-completion-v2"


@contextmanager
def batch_directory_lock(root: Path):
    """Prevent two controllers from writing the same task/output namespace."""
    handle = (root / ".launcher.lock").open("a+b")
    try:
        if os.name == "nt":
            import msvcrt
            if handle.tell() == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        raise ValueError("Another launcher owns this tasks directory") from exc
    try:
        yield
    finally:
        # Closing also releases the OS lock after interruption or process exit.
        handle.close()


def _read_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


@lru_cache(maxsize=4096)
def _digest(path: Path, _signature: tuple[int, ...]) -> str:
    return _read_digest(path)


def _file_signature(path: Path) -> tuple[int, ...]:
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def sha256(path: Path) -> str:
    path = path.resolve()
    signature = _file_signature(path)
    # Windows may expose file creation time as st_ctime rather than a change time.
    result = _read_digest(path) if os.name == "nt" else _digest(path, signature)
    if _file_signature(path) != signature:
        raise ValueError(f"Input changed while hashing: {path}")
    return result


def resolve_input(value: str, framework_root: Path) -> Path:
    path = Path(value).expanduser()
    path = (path if path.is_absolute() else framework_root / path).resolve()
    if not path.exists():
        raise ValueError(f"Required input is missing: {path}")
    return path


def source_identity(path: Path, task_root: Path) -> dict[str, Any]:
    if path == task_root or path in task_root.parents:
        raise ValueError(f"Source collection contains the task workspace: {path}")
    if path.is_file():
        return {"path": str(path), "sha256": sha256(path)}
    if not path.is_dir():
        raise ValueError(f"Unsupported input: {path}")
    files: dict[str, str] = {}
    for child in sorted(path.rglob("*")):
        if child.is_symlink() and child.is_dir():
            raise ValueError(f"List directory symlinks as explicit source roots: {child}")
        if child.is_file():
            files[child.relative_to(path).as_posix()] = sha256(child)
    return {"path": str(path), "files": files}


def stable_contract(contract: dict[str, Any]) -> dict[str, Any]:
    stable = deepcopy(contract)
    # Retry manifests may change row positions without changing the task.
    stable.get("metadata", {}).pop("manifest_index", None)
    return stable


def prepare_identity(
    contract: dict[str, Any], decision: dict[str, Any], framework_root: Path,
    task_root: Path, execution: dict[str, Any] | None = None, *, version: str = INPUT_VERSION,
) -> tuple[dict[str, Any], dict[str, Any]]:
    if version not in (LEGACY_INPUT_VERSION, INPUT_VERSION):
        raise ValueError(f"Unknown input identity version: {version!r}")
    resolved = deepcopy(contract)
    inputs: dict[str, Any] = {}
    for field in ("instructions_path", "codebook_path", "output_schema_path"):
        path = resolve_input(str(resolved.get(field, "")), framework_root)
        if not path.is_file():
            raise ValueError(f"{field} must name a file: {path}")
        resolved[field] = str(path)
        inputs[field] = {"path": str(path), "sha256": sha256(path)}
    documents = []
    for raw in resolved.get("input", {}).get("documents", []):
        path = resolve_input(str(raw), framework_root)
        inputs.setdefault("documents", []).append(source_identity(path, task_root))
        documents.append(str(path))
    resolved.setdefault("input", {})["documents"] = documents
    controls = {}
    if version == LEGACY_INPUT_VERSION:
        for pattern in ("*.py", "tools/*.py", "schemas/*.json", "prompts/**/*.md",
                        ".agents/skills/**/SKILL.md", ".claude/skills/**/SKILL.md"):
            for path in sorted(framework_root.glob(pattern)):
                controls[path.relative_to(framework_root).as_posix()] = sha256(path)
        selected = ("AGENTS.md", "CLAUDE.md", "task_instruction.md", "framework.json",
                    ".codex/config.toml", ".claude/settings.json")
    else:
        runtime = (execution or {}).get("runtime", "codex")
        selected = ["CLAUDE.md" if runtime == "claude" else "AGENTS.md", "task_instruction.md",
                    "prompts/workflows/execution_options.md"]
        if decision.get("workflow_prompt"):
            selected.append(decision["workflow_prompt"])
        if decision.get("coder_mode") == "api":
            selected.append("prompts/coder/api_coder.md")
    for relative in selected:
        path = framework_root / relative
        if path.is_file():
            controls[relative] = sha256(path)
    identity = {"version": version, "contract": stable_contract(resolved),
                "route": decision, "inputs": inputs, "controls": controls,
                "execution": execution or {}}
    return resolved, identity


def completion_files(task_root: Path, *, legacy: bool = False) -> dict[str, str]:
    files = {}
    paths = task_root.rglob("*") if legacy else (
        task_root / relative for relative in (
            "task_contract.json", "route_decision.json", "input_identity.json",
            "research_report.md", "output/final_report.json", "archived_search_snippets.json",
        )
    )
    for path in sorted(paths):
        if path.name == "completion_manifest.json" or not path.is_file():
            continue
        if not path.resolve().is_relative_to(task_root.resolve()):
            raise ValueError(f"Task artifact escapes its workspace: {path}")
        files[path.relative_to(task_root).as_posix()] = sha256(path)
    return files


def seal_completion(task_root: Path) -> None:
    record = {"version": COMPLETION_VERSION, "review_status": "unreviewed",
              "scope": "input contract and deliverables; provenance is audited separately",
              "files": completion_files(task_root)}
    with (task_root / "completion_manifest.json").open("x", encoding="utf-8") as handle:
        json.dump(record, handle, indent=2, ensure_ascii=False)
        handle.write("\n")


def verify_completion(task_root: Path) -> None:
    path = task_root / "completion_manifest.json"
    if not path.is_file():
        raise ValueError("Completed output has no launcher completion manifest; use a fresh task directory")
    record = json.loads(path.read_text(encoding="utf-8"))
    version = record.get("version") if isinstance(record, dict) else None
    if version not in (LEGACY_COMPLETION_VERSION, COMPLETION_VERSION):
        raise ValueError("Unknown completion manifest version")
    if record.get("files") != completion_files(task_root, legacy=version == LEGACY_COMPLETION_VERSION):
        raise ValueError("Completed task bytes differ from the completion manifest")
