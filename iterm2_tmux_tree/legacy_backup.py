"""Restore agent-dev checkpoints without importing or consuming the old project.

Legacy checkpoints store files, symlinks and sometimes the original agy directory.
This adapter validates every entry before writing, preserves those saved originals,
and creates a private inverse checkpoint in the same legacy format for recovery.
"""

from __future__ import annotations

from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import time
from typing import Optional


ROOT = Path(__file__).resolve().parents[1]


def fingerprint(path: Path):
    """Use the original agent-dev format; never traverse a symlink."""
    if path.is_symlink():
        return {"kind": "link", "target": os.readlink(path)}
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    if stat.S_ISDIR(info.st_mode):
        return {"kind": "directory", "entries": {
            child.name: fingerprint(child) for child in sorted(path.iterdir())
        }}
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Unsupported special file in legacy checkpoint: {path}")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return {"kind": "file", "sha256": digest.hexdigest(), "mode": stat.S_IMODE(info.st_mode)}


def _valid_fingerprint(value) -> bool:
    if value is None:
        return True
    if not isinstance(value, dict):
        return False
    kind = value.get("kind")
    if kind == "link":
        return set(value) == {"kind", "target"} and isinstance(value["target"], str) and "\0" not in value["target"]
    if kind == "file":
        return (set(value) == {"kind", "sha256", "mode"}
                and isinstance(value["sha256"], str)
                and re.fullmatch(r"[0-9a-f]{64}", value["sha256"]) is not None
                and type(value["mode"]) is int and 0 <= value["mode"] <= 0o7777)
    if kind == "directory":
        entries = value.get("entries")
        return (set(value) == {"kind", "entries"} and isinstance(entries, dict)
                and all(isinstance(name, str) and name not in ("", ".", "..")
                        and Path(name).name == name and "\0" not in name
                        and _valid_fingerprint(child) for name, child in entries.items()))
    return False


def is_legacy_backup(backup: Path) -> bool:
    """Recognize the saved-path schema, including inverse checkpoints from this adapter."""
    data = json.loads((Path(backup) / "manifest.json").read_text())
    return (isinstance(data, dict) and data.get("version") == 1
            and isinstance(data.get("entries"), list)
            and ("legacy_restore" in data or
                 bool(data["entries"]) and all(isinstance(e, dict) and "saved" in e for e in data["entries"])))


def _target(raw: str, home: Path) -> Path:
    if not isinstance(raw, str) or "\0" in raw:
        raise ValueError("Invalid legacy target path")
    logical = Path(raw)
    if not logical.is_absolute() or ".." in logical.parts or logical == logical.parent:
        raise ValueError(f"Legacy target must be an unambiguous absolute path: {raw}")
    # Resolve parents, but not the managed leaf symlink itself.
    path = logical.parent.resolve() / logical.name
    if path == home or home not in path.parents:
        raise ValueError(f"Legacy target is outside the selected home: {raw}")
    return path


@dataclass
class _Entry:
    logical: str
    path: Path
    saved: Path
    desired: object
    current: object


def _validate(backup: Path, home: Path):
    manifest_path = backup / "manifest.json"
    if manifest_path.is_symlink():
        raise ValueError("Legacy manifest must be a regular file")
    raw = manifest_path.read_bytes()
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get("version") != 1:
        raise ValueError("Unsupported legacy checkpoint version")
    own = data.get("legacy_restore")
    partial = isinstance(own, dict) and data.get("status") in ("applying", "rollback_failed")
    if data.get("status") != "installed" and not partial:
        raise ValueError("Legacy checkpoint is not an installed or recoverable restore checkpoint")
    if isinstance(own, dict) and Path(own.get("home", "")).resolve() != home:
        raise ValueError("Legacy restore checkpoint belongs to a different home")
    records = data.get("entries")
    if not isinstance(records, list):
        raise ValueError("Invalid legacy checkpoint entries")
    entries = []
    used_saved = set()
    for record in records:
        if not isinstance(record, dict) or record.get("status") != "installed":
            raise ValueError("Legacy checkpoint contains an incomplete entry")
        name = record.get("saved")
        if not isinstance(name, str) or name in ("", ".", "..") or Path(name).name != name or "\0" in name:
            raise ValueError("Legacy saved path must be a single file name")
        if name in used_saved:
            raise ValueError("Legacy checkpoint reuses a saved path")
        used_saved.add(name)
        if not _valid_fingerprint(record.get("before")) or not _valid_fingerprint(record.get("after")):
            raise ValueError("Invalid legacy fingerprint")
        if "before" not in record or "after" not in record:
            raise ValueError("Legacy checkpoint is missing a fingerprint")
        path = _target(record.get("path"), home)
        if path == backup or backup in path.parents or path in backup.parents:
            raise ValueError("Legacy targets must not overlap the checkpoint directory")
        if any(path == previous.path or path in previous.path.parents or previous.path in path.parents for previous in entries):
            raise ValueError("Legacy checkpoint contains overlapping targets")
        saved = backup / name
        if fingerprint(saved) != record["before"]:
            raise ValueError(f"Restore stopped: backup content changed or missing for {path}")
        entries.append(_Entry(record["path"], path, saved, record["before"], fingerprint(path)))
    # A repeat of a completed restore is harmless, but still validates the originals.
    if all(entry.current == entry.desired for entry in entries):
        return raw, []
    for entry, record in zip(entries, records):
        allowed = (record["after"], record["before"]) if partial else (record["after"],)
        if entry.current not in allowed:
            raise ValueError(f"Restore stopped: target changed since installation: {entry.path}")
    return raw, [entry for entry in entries if entry.current != entry.desired]


def _copy(source: Path, target: Path) -> None:
    if source.is_symlink():
        target.symlink_to(os.readlink(source))
    elif source.is_dir():
        shutil.copytree(source, target, symlinks=True)
    elif source.is_file():
        shutil.copy2(source, target, follow_symlinks=False)


def _remove(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def _save_manifest(path: Path, data: dict) -> None:
    fd, temporary = tempfile.mkstemp(prefix="manifest-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _replace(entry: _Entry, workspace: Path) -> None:
    """Keep the old target beside its replacement until the whole restore succeeds."""
    if fingerprint(entry.path) != entry.current:
        raise ValueError(f"Target changed during restore: {entry.path}")
    if entry.current is not None:
        os.replace(entry.path, workspace / "current")
    if entry.desired is not None:
        os.replace(workspace / "desired", entry.path)


def _check_location(entry: _Entry, workspace: Optional[Path], home: Path) -> None:
    """Revalidate logical parents before preparation, rollback or workspace cleanup."""
    if _target(entry.logical, home) != entry.path:
        raise ValueError(f"Target parent changed during restore: {entry.logical}")
    if workspace is not None and (workspace.is_symlink() or workspace.parent.resolve() != entry.path.parent):
        raise ValueError(f"Recovery workspace parent changed: {workspace}")


def restore_legacy(backup: Path, *, home: Path, state: Path, dry_run: bool = False) -> Optional[Path]:
    """Restore an old checkpoint and return an inverse checkpoint, or None for no writes.

    The source checkpoint is never modified or consumed. All paths are constrained to
    the selected home, with leaf symlinks treated as opaque resources. A dry-run only
    validates. Runtime reload is deliberately left to the caller.
    """
    backup = Path(backup).resolve()
    home = Path(home).resolve()
    state = Path(state).resolve()
    if state == ROOT or ROOT in state.parents:
        raise ValueError("Legacy recovery data must be outside the repository")
    journal_root = state / "legacy-restores"
    if backup == journal_root or backup in journal_root.parents:
        raise ValueError("Recovery data must not be written inside the source checkpoint")
    raw, entries = _validate(backup, home)
    if any(entry.path == state or state in entry.path.parents or entry.path in state.parents for entry in entries):
        raise ValueError("Recovery state and restore targets must not overlap")
    if dry_run or not entries:
        return None
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = state / "install.lock"
    if lock_path.is_symlink() or (lock_path.exists() and not lock_path.is_file()):
        raise ValueError("Legacy restore lock must be a regular file")
    with lock_path.open("a") as lock:
        lock_path.chmod(0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)
        checked_raw, checked_entries = _validate(backup, home)
        if raw != checked_raw or entries != checked_entries:
            raise ValueError("Legacy checkpoint or targets changed during planning")
        journal_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        inverse = Path(tempfile.mkdtemp(prefix=time.strftime("%Y%m%d-%H%M%S-"), dir=journal_root))
        receipt = {"version": 1, "status": "preparing", "legacy_restore": {"home": str(home), "source": str(backup)},
                   "entries": [{"path": str(entry.path), "saved": f"before-{index:02d}",
                                "before": entry.current, "after": entry.desired, "status": "installed"}
                               for index, entry in enumerate(entries)]}
        receipt_path = inverse / "manifest.json"
        _save_manifest(receipt_path, receipt)
        workspaces = []
        attempted = []
        try:
            # Copy/verify both directions before replacing any target. Copies are private.
            for index, entry in enumerate(entries):
                _check_location(entry, None, home)
                saved_current = inverse / receipt["entries"][index]["saved"]
                _copy(entry.path, saved_current)
                if fingerprint(saved_current) != entry.current:
                    raise ValueError(f"Target changed while checkpointing: {entry.path}")
                _check_location(entry, None, home)
                entry.path.parent.mkdir(parents=True, exist_ok=True)
                _check_location(entry, None, home)
                workspace = Path(tempfile.mkdtemp(prefix=".tmux-tree-legacy-", dir=entry.path.parent))
                workspaces.append(workspace)
                _check_location(entry, workspace, home)
                _copy(entry.saved, workspace / "desired")
                _check_location(entry, workspace, home)
                if fingerprint(workspace / "desired") != entry.desired:
                    raise ValueError(f"Legacy saved content changed while copying: {entry.path}")
            final_raw, final_entries = _validate(backup, home)
            if final_raw != raw or final_entries != entries:
                raise ValueError("Legacy checkpoint or targets changed during preparation")
            receipt["status"] = "applying"
            _save_manifest(receipt_path, receipt)
            for entry, workspace in zip(entries, workspaces):
                _check_location(entry, workspace, home)
                attempted.append((entry, workspace))
                _replace(entry, workspace)
            receipt["status"] = "installed"
            _save_manifest(receipt_path, receipt)
        except BaseException as error:
            failures = []
            for entry, workspace in reversed(attempted):
                try:
                    _check_location(entry, workspace, home)
                    current = fingerprint(entry.path)
                    held = workspace / "current"
                    if current == entry.current and fingerprint(held) is None:
                        continue
                    if current not in (None, entry.desired) or fingerprint(held) != entry.current:
                        raise ValueError("Target changed after replacement")
                    _remove(entry.path)
                    if entry.current is not None:
                        os.replace(held, entry.path)
                except Exception:
                    failures.append(str(entry.path))
            # Preparation may fail before any replacement was attempted. Those
            # workspaces also need their original parents before safe cleanup.
            for entry, workspace in zip(entries, workspaces):
                try:
                    _check_location(entry, workspace, home)
                except (OSError, RuntimeError, ValueError):
                    failures.append(str(entry.path))
            failures = list(dict.fromkeys(failures))
            receipt["status"] = "rollback_failed" if failures else "rolled_back"
            receipt["rollback_conflicts"] = failures
            receipt["failure"] = f"{type(error).__name__}: {error}"
            if failures:
                receipt["recovery_workspaces"] = [str(path) for path in workspaces]
            _save_manifest(receipt_path, receipt)
            if failures:
                raise RuntimeError(f"Legacy restore rollback needs attention; checkpoint: {inverse}") from error
            raise RuntimeError(f"Legacy restore failed and was rolled back; checkpoint: {inverse}") from error
        finally:
            if receipt["status"] != "rollback_failed":
                def check_cleanup(entry, workspace):
                    try:
                        _check_location(entry, workspace, home)
                    except (OSError, RuntimeError, ValueError) as error:
                        receipt["status"] = "rollback_failed"
                        receipt["rollback_conflicts"] = [str(entry.path)]
                        receipt["recovery_workspaces"] = [str(path) for path in workspaces]
                        receipt["failure"] = f"{type(error).__name__}: {error}"
                        _save_manifest(receipt_path, receipt)
                        raise RuntimeError(f"Legacy restore cleanup needs attention; checkpoint: {inverse}") from error

                # Verify every workspace before deleting any, then recheck at each
                # deletion boundary in case another parent changed meanwhile.
                for entry, workspace in zip(entries, workspaces):
                    check_cleanup(entry, workspace)
                for entry, workspace in zip(entries, workspaces):
                    check_cleanup(entry, workspace)
                    shutil.rmtree(workspace, ignore_errors=True)
        return inverse
