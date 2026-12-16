"""One startup scan per plugin instance and bounded, non-sensitive progress."""
from datetime import timedelta
import json
import os
from pathlib import Path
import re
import stat
from uuid import uuid4
from threading import Lock
from time import monotonic, time


class StartupScanGate:
    def __init__(self, now, enabled):
        self._lock = Lock()
        self._deadline = now + timedelta(seconds=20) if enabled else None

    def scheduled(self, enabled):
        with self._lock:
            if not enabled:
                self._deadline = None
            return self._deadline

    def claim(self, enabled):
        with self._lock:
            allowed = bool(enabled and self._deadline is not None)
            self._deadline = None
            return allowed


class ScanProgress:
    """Percentage tracks drive-level stages; counts reflect actual scan work."""
    def __init__(self, callback=None, clock=monotonic, archive=None):
        self.callback = callback
        self.clock = clock
        self.last = float('-inf')
        self.events = ()
        self.dropped = 0
        self.archive = archive

    def _append(self, entry):
        self.dropped += int(len(self.events) == 150)
        event = {"at": time(), **entry}
        self.events = (*self.events[-149:], event)
        if self.archive is not None:
            self.archive.append(event)

    def file(self, kind, parts, target=None, reason=None):
        """Admin UI only. Accept relative path components, never playback URLs."""
        def display(path):
            text = "/".join(path)
            return text if len(text) <= 768 else text[:96] + "/…/" + text[-660:]
        entry = {"kind": kind, "text": display(parts)}
        if target and target != parts:
            entry["target"] = display(target)
        if reason:
            entry["reason"] = reason
        self._append(entry)

    def emit(self, value, text, *, force=False, record=True):
        now = self.clock()
        if not force and now - self.last < 1:
            return
        self.last = now
        # Immutable snapshots let status readers copy a running job without a lock.
        if record and (not self.events or self.events[-1]["text"] != text):
            self._append({"text": text})
        if self.callback:
            try:
                self.callback(value=value, text=text)
            except Exception:
                # A broken dashboard must never interrupt the scan.
                pass



# Keep the UI tail bounded, but archive every emitted event separately.
LOG_RETENTION_SECONDS = 30 * 86400
LOG_PAGE_SIZE = 300
_LOG_ID = re.compile(r"([0-9]{10})-(normal|preview|apply|inbox|rename|delete)-[0-9a-f]{32}")
_MODES = {"scan": {"normal", "rename", "delete"}, "naming": {"preview", "apply"}, "inbox": {"inbox"}}


def _log_dir(data_path):
    return Path(data_path) / "strm-task-logs"


def _log_id(value):
    return _LOG_ID.fullmatch(value) if isinstance(value, str) else None


def _safe_entries(root):
    for path in root.glob("*.jsonl"):
        match = _log_id(path.stem)
        if match is None:
            continue
        try:
            info = path.lstat()
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode):
            yield path, match, info


def _prune_logs(root, now):
    for path, _, info in _safe_entries(root):
        if info.st_mtime < now - LOG_RETENTION_SECONDS:
            try:
                path.unlink()
            except OSError:
                pass


class ScanLog:
    """One private append-only JSONL file per task, independent of the UI tail.

    Write failures are visible in status but never interrupt reconciliation.
    All contents come from ScanProgress's existing sanitized event contract.
    """
    def __init__(self, data_path, mode, now=None):
        self.id = None
        self.error = False
        self._stream = None
        try:
            now = time() if now is None else now
            root = _log_dir(data_path)
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            if root.is_symlink() or not any(mode in modes for modes in _MODES.values()):
                raise OSError("invalid archive directory or mode")
            _prune_logs(root, now)
            name = f"{int(now):010d}-{mode}-{uuid4().hex}"
            fd = os.open(root / (name + ".jsonl"),
                         os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            self.id = name
            self._stream = os.fdopen(fd, "wb", buffering=0)
        except (OSError, TypeError, ValueError):
            self.error = True

    def append(self, entry):
        if self._stream is None:
            return
        try:
            record = (json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
            if self._stream.write(record) != len(record):
                raise OSError("short archive write")
        except (OSError, ValueError, UnicodeError):
            self.error = True
            self.close()

    def close(self):
        stream, self._stream = self._stream, None
        if stream is not None:
            try:
                stream.close()
            except OSError:
                self.error = True

    def status(self):
        return {"log_id": self.id, "log_error": self.error}


def _archive_mode(path, mode):
    """1.7.21 把文件管理任务存为 normal，只按首行识别，不修改文件。"""
    if mode != "normal":
        return mode
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return mode
            first = json.loads(stream.readline(1024))
        if isinstance(first, dict):
            if first.get("text") == "MP 文件管理 · 改名":
                return "rename"
            if first.get("text") == "MP 文件管理 · 删除":
                return "delete"
    except (OSError, ValueError, RecursionError):
        pass
    return mode


def log_history(data_path, scope, now=None):
    if scope not in _MODES:
        raise ValueError("invalid log scope")
    now = time() if now is None else now
    root = _log_dir(data_path)
    if root.is_symlink():
        raise ValueError("invalid archive directory")
    records = [
        {"id": path.stem, "mode": _archive_mode(path, match.group(2)), "started_at": int(match.group(1)),
         "updated_at": info.st_mtime}
        for path, match, info in _safe_entries(root)
        if match.group(2) in _MODES[scope] and info.st_mtime >= now - LOG_RETENTION_SECONDS
    ]
    return sorted(records, key=lambda item: (item["started_at"], item["updated_at"], item["id"]),
                  reverse=True)


def log_page(data_path, scope, log_id, cursor=0, now=None):
    """Read a bounded page by byte position; no re-traversal of cloud or local media."""
    match = _log_id(log_id)
    if (scope not in _MODES or match is None or match.group(2) not in _MODES[scope]
            or not isinstance(cursor, int) or cursor < 0):
        raise ValueError("invalid log request")
    now = time() if now is None else now
    root = _log_dir(data_path)
    if root.is_symlink():
        raise ValueError("invalid archive directory")
    fd = os.open(root / (log_id + ".jsonl"), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mtime < now - LOG_RETENTION_SECONDS:
            raise ValueError("archive unavailable")
        if cursor > info.st_size:
            raise ValueError("invalid log cursor")
        if cursor:
            stream.seek(cursor - 1)
            if stream.read(1) != b"\n":
                raise ValueError("invalid log cursor")
        stream.seek(cursor)
        entries = []
        next_cursor = cursor
        # Limit individual reads as well as the page size, including malformed files.
        while len(entries) < LOG_PAGE_SIZE:
            line = stream.readline(65537)
            if not line:
                break
            if len(line) > 65536:
                raise ValueError("invalid archive record")
            if not line.endswith(b"\n"):
                # A concurrent writer may not have completed this record yet.
                break
            entries.append(json.loads(line))
            next_cursor = stream.tell()
        return {"events": entries, "next_cursor": next_cursor,
                "more": len(entries) == LOG_PAGE_SIZE and next_cursor < info.st_size}


class InboxProgress:
    """Independent live/archived status for scheduled or manually started intake."""
    def __init__(self, owner, counts):
        self.owner, self.counts = owner, counts
        self.started = time()
        self.archive = ScanLog(owner.get_data_path(), "inbox")
        self.tracker = ScanProgress(archive=self.archive)
        self.message("开始整理网盘转存目录")

    def _snapshot(self, status="running"):
        from copy import deepcopy
        return dict(status=status, started_at=self.started,
                    elapsed_ms=max(0, int((time() - self.started) * 1000)),
                    drives=deepcopy(self.counts), events=self.tracker.events,
                    dropped=self.tracker.dropped, **self.archive.status())

    def message(self, text):
        self.tracker.emit(0, text, force=True)
        self.owner._scoped_inbox_runtime = self._snapshot()

    def file(self, kind, parts, target=None, reason=None):
        self.tracker.file(kind, parts, target, reason)
        self.owner._scoped_inbox_runtime = self._snapshot()

    def finish(self, result):
        self.tracker.emit(100, "转存目录整理结束：" + result["status"], force=True)
        self.archive.close()
        final = dict(self._snapshot(result["status"]), **{k: v for k, v in result.items() if k != "drives"},
                     finished_at=time())
        self.owner._scoped_inbox_runtime = final
        try:
            self.owner.save_data("scoped_inbox_last_run", final)
        except Exception:
            pass
        return final
