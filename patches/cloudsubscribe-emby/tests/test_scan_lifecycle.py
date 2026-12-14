from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from isolated_package import load_module

m = load_module('utils.scan_lifecycle')
NOW = datetime(2026, 12, 14, tzinfo=timezone.utc)


def test_refresh_does_not_extend_or_rearm():
    gate = m.StartupScanGate(NOW, True)
    assert gate.scheduled(True) == NOW + timedelta(seconds=20)
    assert gate.scheduled(True) == NOW + timedelta(seconds=20)
    assert gate.claim(True)
    assert not gate.scheduled(True)
    assert not gate.claim(True)


def test_disable_never_rearms_during_save():
    gate = m.StartupScanGate(NOW, True)
    assert gate.scheduled(False) is None
    assert gate.scheduled(True) is None
    assert not gate.claim(True)
    assert m.StartupScanGate(NOW, False).scheduled(True) is None


def test_only_one_claim_across_threads():
    gate = m.StartupScanGate(NOW, True)
    with ThreadPoolExecutor(max_workers=8) as ex:
        assert sum(ex.map(lambda _: gate.claim(True), range(32))) == 1


def test_progress_throttled_and_callback_failure_isolated():
    now = [0]
    events = []
    progress = m.ScanProgress(lambda **kw: events.append(kw), clock=lambda: now[0])
    progress.emit(5, 'start', force=True)
    progress.emit(5, 'ignored')
    now[0] = 1
    progress.emit(5, 'actual counts')
    progress.emit(50, 'finish drive', force=True)
    assert [v['text'] for v in events] == ['start', 'actual counts', 'finish drive']
    def bad(**kw):
        raise RuntimeError('callback broken')
    m.ScanProgress(bad).emit(5, 'safe', force=True)
