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


def test_scan_log_is_bounded_throttled_and_snapshot_safe():
    p = m.ScanProgress(clock=lambda: 0)
    p.emit(1, 'start')
    first = p.events
    p.emit(1, 'too frequent')
    p.emit(1, 'start', force=True)
    assert len(p.events) == 1
    for i in range(160):
        p.emit(5, str(i), force=True)
    assert len(p.events) == 150 and p.dropped == 11
    assert first[0]['text'] == 'start' and p.events[0]['text'] == '10'
    assert p.events[-1]['text'] == '159' and p.events[-1]['at'] > 0


def test_file_events_are_bounded_and_separate_from_dashboard_counts():
    dashboard = []
    p = m.ScanProgress(lambda **item: dashboard.append(item))
    p.emit(10, 'aggregate', record=False)
    for i in range(151):
        p.file('found', ('Drive-115', '电影', f'{i}.mkv'))
    p.file('plan_move', ('Drive-115', '原名.strm'), ('Drive-115', '新名.strm'))
    assert len(p.events) == 150 and p.dropped == 2
    assert p.events[-1]['text'] == 'Drive-115/原名.strm'
    assert p.events[-1]['target'] == 'Drive-115/新名.strm'
    assert dashboard == [{'value': 10, 'text': 'aggregate'}]


def test_full_log_survives_tail_limit_and_is_readable_after_close(tmp_path):
    log = m.ScanLog(tmp_path, 'preview')
    progress = m.ScanProgress(archive=log)
    for i in range(750):
        progress.file('found', ('Drive-115', '电影', f'{i}.mkv'))
    progress.file('plan_move', ('Drive-115', '原名.strm'), ('Drive-115', '新名.strm'))
    progress.emit(100, '完成', force=True)
    log.close()
    assert not log.error and len(progress.events) == 150 and progress.dropped == 602
    assert m.log_history(tmp_path, 'scan') == []
    history = m.log_history(tmp_path, 'naming')
    assert history[0]['id'] == log.id and history[0]['mode'] == 'preview'
    cursor, entries = 0, []
    while True:
        page = m.log_page(tmp_path, 'naming', log.id, cursor)
        entries.extend(page['events'])
        if not page['more']:
            break
        assert page['next_cursor'] > cursor
        cursor = page['next_cursor']
    assert len(entries) == 752
    assert entries[0]['text'].endswith('/0.mkv')
    assert entries[-2]['target'] == 'Drive-115/新名.strm'
    assert entries[-1]['text'] == '完成'


def test_log_archive_separate_modes_expiration_and_path_validation(tmp_path):
    import os
    from unittest import TestCase
    first = m.ScanLog(tmp_path, 'normal')
    first.append({'at': 1, 'text': 'first'})
    first.close()
    old = tmp_path / 'strm-task-logs' / (first.id + '.jsonl')
    expired = m.time() - m.LOG_RETENTION_SECONDS - 1
    os.utime(old, (expired, expired))
    second = m.ScanLog(tmp_path, 'apply')
    second.append({'at': 2, 'text': 'second'})
    second.close()
    assert not old.exists()
    assert m.log_history(tmp_path, 'scan') == []
    assert m.log_history(tmp_path, 'naming')[0]['id'] == second.id
    for scope, name, cursor in [('scan', second.id, 0), ('naming', '../x', 0),
                                ('naming', second.id, 1), ('naming', second.id, -1)]:
        with TestCase().assertRaises(ValueError):
            m.log_page(tmp_path, scope, name, cursor)


def test_archive_failure_never_stops_progress(tmp_path):
    (tmp_path / 'strm-task-logs').write_text('not a directory')
    log = m.ScanLog(tmp_path, 'normal')
    progress = m.ScanProgress(archive=log)
    progress.file('created', ('Drive-115', 'movie.strm'))
    assert log.error and progress.events[-1]['kind'] == 'created'
    log.close()
