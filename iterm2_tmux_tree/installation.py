"""Read-only installation plans and reversible, private configuration checkpoints."""

from __future__ import annotations

import base64
import copy
from dataclasses import dataclass
import difflib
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
from typing import Any, Callable, Optional, Set


MAX_BACKUPS = 10
_TOKEN_PATTERN = re.compile(rb"[A-Za-z0-9_./-]+|[ \t\r\n]+|.", re.DOTALL)


def state_directory(home: Path) -> Path:
    """Return the per-home private state directory (honoring XDG_STATE_HOME for live home)."""
    if home.resolve() == Path.home().resolve():
        xdg_state = os.environ.get("XDG_STATE_HOME")
        base = Path(xdg_state) if xdg_state else home / ".local/state"
    else:
        base = home / ".local/state"
    return base / "iterm2-tmux-tree"


def _parent_route(path: Path) -> dict:
    """Freeze the physical parent, without restricting legitimate external profiles."""
    parent = path.parent.resolve()
    route = {"path": str(parent)}
    try:
        info = parent.stat()
    except FileNotFoundError:
        return route
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"Configuration parent is not a directory: {path}")
    route.update(device=info.st_dev, inode=info.st_ino)
    return route


def _check_parent_route(path: Path, expected: dict, phase: str) -> None:
    if (not isinstance(expected, dict) or not isinstance(expected.get("path"), str)
            or (("device" in expected) != ("inode" in expected))
            or ("device" in expected and (type(expected["device"]) is not int or type(expected["inode"]) is not int))):
        raise ValueError(f"Invalid checkpoint parent route: {path}")
    current = _parent_route(path)
    if current["path"] != expected["path"] or (
        "device" in expected and any(current.get(key) != expected[key] for key in ("device", "inode"))
    ):
        raise ValueError(f"Parent directory changed during {phase}: {path}")
    # New directories are allowed. Once this transaction observes them, keep their
    # identity too, so rollback cannot silently use a replacement directory.
    if "device" not in expected and "device" in current:
        expected.update(device=current["device"], inode=current["inode"])


def snapshot(path: Path) -> dict:
    """Capture a regular file, symlink, or absent path as a serializable snapshot."""
    if path.is_symlink():
        return {"kind": "link", "target": os.readlink(path)}
    if not path.exists():
        return {"kind": "absent"}
    if not path.is_file():
        raise ValueError(f"Expected a file or symlink: {path}")
    return file_value(path.read_bytes(), path.stat().st_mode & 0o777)


def file_value(content: bytes, mode: int = 0o600) -> dict:
    """Wrap raw bytes and permission bits into a file snapshot dictionary."""
    return {"kind": "file", "data": base64.b64encode(content).decode(), "mode": mode}


def fingerprint(value: dict) -> dict:
    """Return a SHA-256 fingerprint for a file snapshot or a shallow copy for links/absent."""
    if value["kind"] != "file":
        return dict(value)
    digest = hashlib.sha256(base64.b64decode(value["data"])).hexdigest()
    return {"kind": "file", "sha256": digest, "mode": value["mode"]}


def encode_before(before: dict, after: dict) -> dict:
    """Encode a prior snapshot as a reverse delta against the post-change file."""
    if before["kind"] != "file":
        return copy.deepcopy(before)
    before_bytes = base64.b64decode(before["data"])
    after_bytes = base64.b64decode(after["data"]) if after["kind"] == "file" else b""
    after_tokens = _TOKEN_PATTERN.findall(after_bytes)
    before_tokens = _TOKEN_PATTERN.findall(before_bytes)
    after_offsets = [0]
    for token in after_tokens:
        after_offsets.append(after_offsets[-1] + len(token))
    ops = []
    matcher = difflib.SequenceMatcher(None, after_tokens, before_tokens, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            start = after_offsets[i1]
            length = after_offsets[i2] - start
            if length > 0:
                ops.append({"copy": [start, length]})
        elif j2 > j1:
            chunk = b"".join(before_tokens[j1:j2])
            ops.append({"insert": base64.b64encode(chunk).decode()})
    return {"kind": "file", "mode": before["mode"], "delta": ops}


def decode_before(stored: dict, current: dict) -> dict:
    """Reconstruct the prior snapshot from a stored delta or legacy full-file entry."""
    if stored["kind"] != "file":
        return copy.deepcopy(stored)
    if "data" in stored:
        return {"kind": "file", "data": stored["data"], "mode": stored["mode"]}
    delta = stored.get("delta")
    if not isinstance(delta, list):
        raise ValueError("Invalid checkpoint delta")
    source = base64.b64decode(current["data"]) if current["kind"] == "file" else b""
    chunks = []
    for op in delta:
        if not isinstance(op, dict):
            raise ValueError("Invalid checkpoint operation")
        if "copy" in op:
            span = op["copy"]
            if (
                not isinstance(span, list)
                or len(span) != 2
                or type(span[0]) is not int
                or type(span[1]) is not int
            ):
                raise ValueError("Invalid checkpoint copy span")
            start, length = span
            if start < 0 or length < 0 or start + length > len(source):
                raise ValueError("Checkpoint copy span out of range")
            chunks.append(source[start : start + length])
        elif "insert" in op:
            if not isinstance(op["insert"], str):
                raise ValueError("Invalid checkpoint insert chunk")
            chunks.append(base64.b64decode(op["insert"], validate=True))
        else:
            raise ValueError("Unknown checkpoint operation")
    return file_value(b"".join(chunks), stored["mode"])


def _valid_stored_before(stored: dict, expected_fingerprint: dict) -> bool:
    if not isinstance(stored, dict) or stored.get("kind") != expected_fingerprint.get("kind"):
        return False
    if stored["kind"] != "file":
        return stored == expected_fingerprint
    if "data" in stored:
        try:
            return fingerprint(stored) == expected_fingerprint
        except (ValueError, KeyError, TypeError):
            return False
    if stored.get("mode") != expected_fingerprint.get("mode"):
        return False
    delta = stored.get("delta")
    if not isinstance(delta, list):
        return False
    for op in delta:
        if not isinstance(op, dict):
            return False
        if "copy" in op:
            span = op["copy"]
            if (
                not isinstance(span, list)
                or len(span) != 2
                or type(span[0]) is not int
                or type(span[1]) is not int
                or span[0] < 0
                or span[1] < 0
            ):
                return False
        elif "insert" in op:
            if not isinstance(op["insert"], str):
                return False
            try:
                base64.b64decode(op["insert"], validate=True)
            except ValueError:
                return False
        else:
            return False
    return True


def _prune_backups(
    root: Path, *, keep: int = MAX_BACKUPS, preserve: Optional[Set[Path]] = None
) -> None:
    if not root.is_dir():
        return
    protected = {path.resolve() for path in (preserve or ())}
    completed = []
    for child in root.iterdir():
        if not child.is_dir():
            continue
        receipt_path = child / "manifest.json"
        if not receipt_path.is_file():
            continue
        try:
            data = json.loads(receipt_path.read_text())
        except (OSError, ValueError):
            continue
        # Legacy agent-dev archives use some of the same status names. They are
        # immutable recovery inputs, not this engine's rolling delta checkpoints.
        if data.get("version") != 1 or "operation" not in data or "home" not in data:
            continue
        if data.get("status") not in ("applied", "rolled_back", "restored"):
            continue
        created_at = data.get("created_at")
        if type(created_at) is not int:
            created_at = child.stat().st_mtime_ns
        completed.append((created_at, child.name, child))
    completed.sort()
    excess = len(completed) - keep
    for _, _, child in completed:
        if excess <= 0:
            break
        if child.resolve() in protected:
            continue
        shutil.rmtree(child, ignore_errors=True)
        excess -= 1


def restore(path: Path, value: dict) -> None:
    """Replace the path itself, preserving symlinks and arbitrary binary file contents."""
    if value["kind"] == "absent":
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        if value["kind"] == "link":
            os.close(fd)
            os.unlink(temporary)
            Path(temporary).symlink_to(value["target"])
        else:
            with os.fdopen(fd, "wb") as stream:
                os.fchmod(stream.fileno(), value["mode"])
                stream.write(base64.b64decode(value["data"]))
        os.replace(temporary, path)
    finally:
        if os.path.lexists(temporary):
            os.unlink(temporary)


def save_json(path: Path, data: Any) -> None:
    """Atomically write a JSON object to ``path`` with mode 0600."""
    restore(path, file_value((json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode()))


@dataclass
class Change:
    """Represents a planned before/after transition for a single filesystem path."""

    path: Path
    before: dict
    after: dict


class Plan:
    """Components read pending values, so edits to one profile compose without writes."""

    def __init__(self, home: Path, *, state: Optional[Path] = None, preferences=None):
        self.home = home
        self.state = state or state_directory(home)
        self.preferences = preferences
        self.original = {}
        self.parent_routes = {}
        self.pending = {}
        self.preference_changes = {}
        self.preference_original = {}
        self.notes = []

    def current(self, path: Path) -> dict:
        """Return the pending snapshot for ``path``, reading and caching disk state once."""
        if path not in self.original:
            route = _parent_route(path)
            value = snapshot(path)
            _check_parent_route(path, route, "planning")
            self.parent_routes[path] = route
            self.original[path] = value
        return copy.deepcopy(self.pending.get(path, self.original[path]))

    def follow(self, path: Path) -> Path:
        """Resolve links against the pending plan, while observing original link targets."""
        path = Path(path).absolute()
        for _ in range(40):
            if path in self.pending and self.pending[path]["kind"] != "link":
                return path
            current = Path(path.anchor)
            parts = path.parts[1:]
            redirected = False
            for index, part in enumerate(parts):
                if part == "..":
                    current = current.parent
                    continue
                current /= part
                value = self.pending.get(current)
                if value is None and current.is_symlink():
                    value = self.current(current)
                if value is not None and value["kind"] == "link":
                    target = Path(value["target"])
                    if not target.is_absolute():
                        target = current.parent / target
                    path = target.joinpath(*parts[index + 1:]).absolute()
                    redirected = True
                    break
            if not redirected:
                return current
        raise ValueError(f"Symlink cycle in installation plan: {path}")

    def text(self, path: Path, default: Optional[str] = None) -> str:
        """Return UTF-8 text for ``path`` from the plan, or ``default`` if absent."""
        value = self.current(path)
        if value["kind"] == "absent" and default is not None:
            return default
        if value["kind"] != "file":
            raise ValueError(f"Expected a regular configuration file: {path}")
        return base64.b64decode(value["data"]).decode("utf-8")

    def json(self, path: Path, default=None):
        """Parse JSON from ``path`` in the plan, returning ``default`` if absent."""
        if self.current(path)["kind"] == "absent":
            return copy.deepcopy(default)
        return json.loads(self.text(path))

    def set(self, path: Path, value: dict) -> None:
        """Stage a desired snapshot for ``path`` without writing to disk."""
        self.current(path)
        self.pending[path] = copy.deepcopy(value)

    def write_text(self, path: Path, text: str) -> None:
        """Stage UTF-8 text for ``path`` while preserving its existing permission mode."""
        current = self.current(path)
        self.set(path, file_value(text.encode(), current.get("mode", 0o600)))

    def write_json(self, path: Path, data) -> None:
        """Stage pretty-printed JSON for ``path``."""
        self.write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")

    @property
    def changes(self):
        """Return all staged path updates whose target state differs from disk."""
        return [
            Change(path, self.original[path], value)
            for path, value in self.pending.items()
            if value != self.original[path]
        ]

    def current_preference(self, key: str) -> dict:
        """Read and cache the current value of an iTerm2 preference key."""
        if key not in self.preference_original:
            self.preference_original[key] = self.preferences.read(key)
        return copy.deepcopy(self.preference_original[key])

    def set_preference(self, key: str, value: dict) -> None:
        """Stage a preference update when ``value`` differs from the cached state."""
        before = self.current_preference(key)
        if before != value:
            self.preference_changes[key] = {"before": before, "after": value}

    def validate(self) -> None:
        """Verify that no observed files or preferences changed since planning began."""
        for path, before in self.original.items():
            _check_parent_route(path, self.parent_routes[path], "planning")
            if snapshot(path) != before:
                raise ValueError(f"Configuration changed during planning: {path}")
        for key, before in self.preference_original.items():
            if self.preferences.read(key) != before:
                raise ValueError(f"iTerm2 preference changed during planning: {key}")


def apply(
    plan: Plan,
    *,
    operation: str = "install",
    writer: Optional[Callable] = None,
    activate: Optional[Callable] = None,
    rollback_runtime: Optional[Callable] = None,
    preserve_backups: Optional[Set[Path]] = None,
):
    """Validate all targets, checkpoint once, then roll back the whole operation on failure."""
    write_fn = writer or restore
    changes = plan.changes
    repository = Path(__file__).resolve().parents[1]
    if plan.state.resolve() == repository or repository in plan.state.resolve().parents:
        raise ValueError("Installation state and backups must be outside the repository")
    plan.validate()
    if not changes and not plan.preference_changes:
        if activate and operation != "uninstall":
            activate()
        return None
    plan.state.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = plan.state / "install.lock"
    with lock_path.open("a") as lock:
        os.chmod(lock_path, 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)
        plan.validate()
        root = plan.state / "backups"
        root.mkdir(exist_ok=True, mode=0o700)
        backup = Path(tempfile.mkdtemp(prefix=time.strftime("%Y%m%d-%H%M%S-"), dir=root))
        entries = [
            {
                "path": str(c.path),
                "parent_route": copy.deepcopy(plan.parent_routes[c.path]),
                "before": encode_before(c.before, c.after),
                "before_fingerprint": fingerprint(c.before),
                "after": fingerprint(c.after),
            }
            for c in changes
        ]
        manifest = {
            "version": 1,
            "operation": operation,
            "status": "applying",
            "created_at": time.time_ns(),
            "home": str(plan.home),
            "state": str(plan.state),
            "entries": entries,
            "preferences": plan.preference_changes,
        }
        save_json(backup / "manifest.json", manifest)
        applied = []
        prefs_applied = []
        runtime_started = False
        try:
            for index, change in enumerate(changes):
                _check_parent_route(change.path, plan.parent_routes[change.path], "installation")
                if snapshot(change.path) != change.before:
                    raise ValueError(f"Configuration changed during installation: {change.path}")
                applied.append(change)
                write_fn(change.path, change.after)
                _check_parent_route(change.path, plan.parent_routes[change.path], "installation")
                entries[index]["parent_route"] = copy.deepcopy(plan.parent_routes[change.path])
            for key, entry in plan.preference_changes.items():
                if plan.preferences.read(key) != entry["before"]:
                    raise ValueError(f"iTerm2 preference changed during installation: {key}")
                prefs_applied.append(key)
                plan.preferences.write(key, entry["after"])
            if activate:
                runtime_started = True
                activate()
            manifest["status"] = "applied"
            save_json(backup / "manifest.json", manifest)
            _prune_backups(root, preserve={backup, *(preserve_backups or ())})
        except BaseException as error:
            failures = []
            for key in reversed(prefs_applied):
                entry = plan.preference_changes[key]
                try:
                    if plan.preferences.read(key) not in (entry["before"], entry["after"]):
                        raise ValueError("Preference changed after write")
                    plan.preferences.write(key, entry["before"])
                except Exception:
                    failures.append(key)
            for change in reversed(applied):
                try:
                    _check_parent_route(change.path, plan.parent_routes[change.path], "rollback")
                    if snapshot(change.path) not in (change.before, change.after):
                        raise ValueError("File changed after write")
                    write_fn(change.path, change.before)
                    _check_parent_route(change.path, plan.parent_routes[change.path], "rollback")
                except Exception:
                    failures.append(str(change.path))
            if runtime_started and rollback_runtime:
                try:
                    rollback_runtime()
                except Exception:
                    failures.append("runtime reload")
            manifest["status"] = "rollback_failed" if failures else "rolled_back"
            manifest["rollback_conflicts"] = failures
            manifest["failure"] = f"{type(error).__name__}: {error}"
            save_json(backup / "manifest.json", manifest)
            if not failures:
                _prune_backups(root, preserve={backup, *(preserve_backups or ())})
            if failures:
                raise RuntimeError(f"Rollback needs attention; checkpoint: {backup}") from error
            raise
        return backup


def restore_backup(
    backup: Path,
    *,
    state: Path,
    preferences=None,
    activate=None,
    rollback_runtime=None,
):
    """Restore a prior checkpoint after verifying target files and backup integrity."""
    manifest_path = backup / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    if manifest.get("version") != 1:
        raise ValueError("Unsupported checkpoint version")
    status = manifest.get("status")
    if status == "restored":
        detail = (
            f" (restored by {manifest['restored_by']})"
            if manifest.get("restored_by")
            else ""
        )
        raise ValueError(f"Checkpoint has already been restored{detail}")
    if status == "rolled_back":
        raise ValueError("Checkpoint was already rolled back")
    if status not in ("applied", "applying", "rollback_failed"):
        raise ValueError("Checkpoint cannot be restored")
    plan = Plan(Path(manifest["home"]), state=state, preferences=preferences)
    partial = manifest["status"] != "applied"
    for entry in manifest["entries"]:
        stored_before = entry["before"]
        if isinstance(stored_before, dict) and "data" in stored_before:
            try:
                matches = fingerprint(stored_before) == entry["before_fingerprint"]
            except (ValueError, KeyError, TypeError):
                matches = False
            if not matches:
                raise ValueError(f"Restore stopped: backup content changed: {entry['path']}")
        path = Path(entry["path"])
        route = copy.deepcopy(entry.get("parent_route"))
        if "parent_route" in entry:
            _check_parent_route(path, route, "restore")
        current = plan.current(path)
        if "parent_route" in entry:
            _check_parent_route(path, route, "restore")
        current_fp = fingerprint(current)
        if current_fp == entry["after"]:
            try:
                before_value = decode_before(stored_before, current)
            except (ValueError, KeyError, TypeError) as exc:
                raise ValueError(
                    f"Restore stopped: backup content changed: {entry['path']}"
                ) from exc
            if fingerprint(before_value) != entry["before_fingerprint"]:
                raise ValueError(f"Restore stopped: backup content changed: {entry['path']}")
            plan.set(path, before_value)
        elif partial and current_fp == entry["before_fingerprint"]:
            if not _valid_stored_before(stored_before, entry["before_fingerprint"]):
                raise ValueError(f"Restore stopped: backup content changed: {entry['path']}")
            plan.set(path, current)
        else:
            raise ValueError(f"Restore stopped: file changed since checkpoint: {path}")
    for key, entry in manifest.get("preferences", {}).items():
        if preferences is None:
            raise ValueError("Restoring this checkpoint requires access to iTerm2 preferences")
        allowed = [entry["after"]] + ([entry["before"]] if partial else [])
        if plan.current_preference(key) not in allowed:
            raise ValueError(f"Restore stopped: preference changed since checkpoint: {key}")
        plan.set_preference(key, entry["before"])
    result = apply(
        plan,
        operation="restore",
        activate=activate,
        rollback_runtime=rollback_runtime,
        preserve_backups={backup},
    )
    manifest["status"] = "restored"
    if result:
        manifest["restored_by"] = str(result)
    save_json(manifest_path, manifest)
    return result
