"""One startup scan per plugin instance and bounded, non-sensitive progress."""
from datetime import timedelta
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
    def __init__(self, callback=None, clock=monotonic):
        self.callback = callback
        self.clock = clock
        self.last = float('-inf')
        self.events = ()
        self.dropped = 0

    def _append(self, entry):
        self.dropped += int(len(self.events) == 150)
        self.events = (*self.events[-149:], {"at": time(), **entry})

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
