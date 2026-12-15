import os
import time
from pathlib import Path
from types import SimpleNamespace as NS

from isolated_package import load_module

account = load_module('utils.account_strm')
reconcile = load_module('utils.scoped_reconcile')
scan = load_module('utils.scoped_scan')
KEY = b'x' * 32
ORIGIN = 'http://moviepilot:9527'


def provider(drive='115', uid='100'):
    return NS(key=drive, playback_binding=account.binding(KEY, drive, uid))


def write(root, relative, file_id, p=None):
    p = p or provider()
    path = root / account.DRIVE_NAMES[p.key] / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    url = ORIGIN + account.sign_path(KEY, 'd', p.key, p.playback_binding, file_id)
    path.write_text(url)
    return path, url


class Reader:
    def __init__(self, parents=None, root_id='root'):
        self.parents = parents or {}
        self.root_id = root_id
        self.refreshed = False
        self.listed = []

    def refresh_directories(self):
        self.refreshed = True

    def resolve_directory(self, path, create=False):
        assert create is False
        if path == '/media':
            return NS(checked=True, directory_id=self.root_id)
        if path not in self.parents:
            return NS(checked=True, directory_id=None)
        return NS(checked=self.parents[path] is not None, directory_id=path)

    def list_directory(self, directory_id):
        self.listed.append(directory_id)
        files = self.parents.get(directory_id, [])
        if files is None:
            return NS(checked=False, files=[])
        if directory_id == 'root':
            files = list(files) + [NS(name=k.split('/')[-1], id=k, is_directory=True)
                                   for k in self.parents if k.startswith('/media/')]
        return NS(checked=True, files=files)


def baseline(root, p=None, **kwargs):
    args = dict(root=root, provider=p or provider(), key=KEY, origin=ORIGIN,
                route='d', still_current=lambda: True)
    args.update(kwargs)
    return reconcile.capture_cleanup_baseline(**args)


def run(root, reader=None, p=None, **kwargs):
    p = p or provider()
    ref = NS(proxy_identifier='pickcode' if p.key == '115' else 'file_id')
    ref.reference_values = lambda item: {ref.proxy_identifier: item.id}
    reader = reader or Reader()
    before = kwargs.pop('cleanup_baseline') if 'cleanup_baseline' in kwargs else baseline(root, p)
    # Feed the real scanner a synthetic cloud tree. Collect identifiers but
    # skip local writes so these tests isolate the cleanup phase.
    source = NS(add=lambda *a: None, finish=lambda *a, **kw: None)
    for url in kwargs.pop('live_urls', ()):
        fid = reconcile._signed_id(url.encode(), KEY, ORIGIN, 'd', p.key, p.playback_binding)
        reader.parents.setdefault('root', []).append(NS(name='live.mkv', id=fid, is_directory=False))
    result = scan.scan_account(reader=reader, reference=ref, provider=p, key=KEY, root=root,
        cloud_root='/media', origin=ORIGIN, route='d', extensions=['.iso', '.mkv', '.mp4'],
        still_current=kwargs.get('still_current', lambda: True), organizer=source,
        cleanup_baseline=before)
    args = dict(reference=ref, provider=p, key=KEY, root=root, cloud_root='/media',
                root_identity='root', origin=ORIGIN, route='d', cleanup_baseline=before,
                inventory=getattr(result, '_cleanup_inventory', None),
                still_current=lambda: True, verify_account=lambda: True)
    args.update(kwargs)
    return reconcile.reconcile_local(**args)


def test_removed_directory_only_and_recoverable(tmp_path):
    dead, url = write(tmp_path, '电视剧/国漫/E01.strm', 'deleted')
    live, live_url = write(tmp_path, '动漫/Series/E01.strm', 'live')
    other, _ = write(tmp_path, '电视剧/国漫/E01.strm', 'other', provider('quark'))
    nfo = dead.with_suffix('.nfo'); nfo.write_text('metadata')
    report = run(tmp_path, live_urls={live_url})
    assert report['quarantined'] == 1 and not dead.exists()
    assert live.exists() and other.exists() and nfo.exists()
    backups = list((tmp_path / '.cloudsubscribe-quarantine').rglob('*.removed'))
    assert len(backups) == 1 and backups[0].read_text() == url
    assert run(tmp_path, live_urls={live_url})['quarantined'] == 0


def test_uncertain_cloud_never_changes_local(tmp_path):
    for reader in (Reader({'/media/TV': None}), Reader(root_id='changed')):
        dead, _ = write(tmp_path, 'TV/E01.strm', 'deleted')
        assert run(tmp_path, reader=reader)['status'] == 'cloud_unconfirmed'
        assert dead.exists()


def test_live_file_in_single_inventory(tmp_path):
    dead, _ = write(tmp_path, 'TV/E01.strm', 'deleted')
    reader = Reader({'/media/TV': [NS(name='Renamed.mkv', id='deleted', is_directory=False)]})
    assert run(tmp_path, reader=reader)['quarantined'] == 0
    assert dead.exists()
    reader = Reader({'/media/TV': [NS(name='E01.mp4', id='other', is_directory=False)]})
    assert run(tmp_path, reader=reader)['quarantined'] == 0
    assert dead.exists()


def test_unverified_and_foreign_signatures(tmp_path):
    dead, _ = write(tmp_path, 'TV/E01.strm', 'deleted')
    foreign, _ = write(tmp_path, 'TV/E02.strm', 'other', provider(uid='200'))
    unsigned = dead.with_name('unsigned.strm'); unsigned.write_text('http://example.invalid')
    forged = dead.with_name('forged.strm'); forged.write_text(dead.read_text()[:-1] + ('1' if dead.read_text()[-1] != '1' else '2'))
    assert run(tmp_path, verify_account=lambda: False)['status'] == 'account_unverified'
    assert run(tmp_path)['quarantined'] == 1
    assert foreign.exists() and unsigned.exists() and forged.exists()


def test_new_file_and_symlink_preserved(tmp_path):
    old, _ = write(tmp_path, 'TV/Old.strm', 'old')
    before = baseline(tmp_path)
    assert before
    fresh, _ = write(tmp_path, 'TV/E01.strm', 'new')
    # Simulate timestamps that do not establish creation order, independent
    # of host kernel tick, mount type or scheduling.
    os.utime(fresh, ns=(1, 1))
    outside = tmp_path / 'outside.strm'; outside.write_text(fresh.read_text())
    link = fresh.with_name('link.strm'); link.symlink_to(outside)
    (fresh.parent / 'external').symlink_to(tmp_path, target_is_directory=True)
    report = run(tmp_path, cleanup_baseline=before,
                 scan_started_ns=time.time_ns() + 10**9)
    assert report['quarantined'] == 1 and not old.exists()
    assert fresh.exists() and link.is_symlink() and outside.exists()


def test_recreated_and_modified_files_preserved(tmp_path):
    a, _ = write(tmp_path, 'TV/A.strm', 'a')
    b, _ = write(tmp_path, 'TV/B.strm', 'b')
    c, _ = write(tmp_path, 'TV/C.strm', 'c')
    before = baseline(tmp_path)
    # Change bytes and replace another file at the same path before cleanup.
    write(tmp_path, 'TV/A.strm', 'different')
    replacement, _ = write(tmp_path, 'TV/Replacement.strm', 'b')
    os.replace(replacement, b)
    report = run(tmp_path, cleanup_baseline=before)
    assert report['quarantined'] == 1 and not c.exists()
    assert a.exists() and b.exists()


def test_missing_or_incomplete_baseline_never_quarantines(tmp_path):
    dead, _ = write(tmp_path, 'TV/Old.strm', 'dead')
    assert baseline(tmp_path, max_entries=0) is None
    assert baseline(tmp_path, still_current=lambda: False) is None
    assert run(tmp_path, cleanup_baseline=None)['status'] == 'baseline_unavailable'
    assert dead.exists()
    assert run(tmp_path, cleanup_baseline={})['quarantined'] == 0
    assert dead.exists()


def test_large_batch_cancel_and_changed_snapshot(tmp_path):
    a, _ = write(tmp_path, 'TV/A.strm', 'a')
    b, _ = write(tmp_path, 'TV/B.strm', 'b')
    assert run(tmp_path, max_quarantine=1)['status'] == 'cleanup_limit'
    assert a.exists() and b.exists()
    assert run(tmp_path, still_current=lambda: False)['quarantined'] == 0
    class ChangingReader(Reader):
        def refresh_directories(self):
            a.write_text('different')
    report = run(tmp_path, reader=ChangingReader())
    assert report['quarantined'] == 1 and a.read_text() == 'different' and not b.exists()


def test_schedule_saved_settings_override_legacy():
    env = {'CS_STRM_SCAN_CRON': '0 */6 * * *', 'CS_STRM_SCAN_ON_START': '1'}
    defaults = reconcile.scan_defaults(env)
    assert defaults['scoped_strm_scan_enabled'] and defaults['scoped_strm_scan_on_start']
    assert not defaults['scoped_strm_cleanup_enabled']
    policy = reconcile.scan_policy({'scoped_strm_scan_enabled': False,
                                    'scoped_strm_scan_on_start': False}, env)
    assert not policy['scoped_strm_scan_enabled'] and not policy['scoped_strm_scan_on_start']


def test_iso_signed_alias_kept_and_removed_safely(tmp_path):
    p = provider()
    live, _ = write(tmp_path, '电影/Live.iso.strm', 'live', p)
    live.write_text(ORIGIN + account.sign_path(KEY, 'd', p.key, p.playback_binding, 'live', iso=True))
    dead, _ = write(tmp_path, '电影/Dead.iso.strm', 'dead', p)
    dead.write_text(ORIGIN + account.sign_path(KEY, 'd', p.key, p.playback_binding, 'dead', iso=True))
    canonical = ORIGIN + account.sign_path(KEY, 'd', p.key, p.playback_binding, 'live')
    report = run(tmp_path, live_urls={canonical})
    assert report['quarantined'] == 1 and live.exists() and not dead.exists()


def test_smart_named_local_directory_not_used_as_cloud_identity(tmp_path):
    live, _ = write(tmp_path, '电影/中文 English (2026)/E01.strm', 'live')
    reader = Reader({'root': [NS(name='Original', id='other-folder', is_directory=True)],
                     'other-folder': [NS(name='Original.mkv', id='live', is_directory=False)]})
    report = run(tmp_path, reader=reader)
    assert report['quarantined'] == 0 and live.exists()


def test_incomplete_inventory_never_quarantines(tmp_path):
    dead, _ = write(tmp_path, '电影/Dead.strm', 'dead')
    class Incomplete(Reader):
        def list_directory(self, directory_id):
            return NS(checked=False, files=[])
    report = run(tmp_path, reader=Incomplete())
    assert report['status'] == 'cloud_unconfirmed' and dead.exists()


def test_delete_confirmed_stale_only(tmp_path):
    stale, _ = write(tmp_path, 'stale.strm', 'stale')
    missing, _ = write(tmp_path, 'Gone/old.iso.strm', 'gone')
    alive, live_url = write(tmp_path, 'TV/live.strm', 'current')
    foreign, _ = write(tmp_path, 'else.strm', 'other', provider(uid='200'))
    sub = stale.with_suffix('.srt')
    sub.write_text('keep')
    manual = stale.with_name('manual.strm')
    manual.write_text('custom')
    report = run(tmp_path, delete_confirmed=True, live_urls=iter([live_url]))
    assert report['status'] == 'deleted' and report['deleted'] == 2
    assert not stale.exists() and not missing.exists()
    assert all(p.exists() for p in (alive, foreign, sub, manual))
    assert not (tmp_path / '.cloudsubscribe-quarantine').exists()


def test_delete_refuses_missing_identity_and_changed_snapshot(tmp_path):
    stale, _ = write(tmp_path, 'old.strm', 'previous')
    for opts in (dict(cleanup_baseline=None), dict(verify_account=lambda: False),
                 dict(reader=Reader(root_id='different')), dict(still_current=lambda: False),
                 dict(live_urls={'unsigned'}), dict(max_quarantine=0)):
        assert run(tmp_path, delete_confirmed=True, **opts)['deleted'] == 0 and stale.exists()
    class Changed(Reader):
        def refresh_directories(self):
            stale.write_text('replacement')
    assert run(tmp_path, reader=Changed(), delete_confirmed=True)['deleted'] == 0
    assert stale.read_text() == 'replacement'


def test_delete_does_not_remove_reappeared_or_unverified_files(tmp_path):
    old, _ = write(tmp_path, 'old.strm', 'abc')
    moved = Reader({'root': [NS(name='new.iso', id='abc', is_directory=False)]})
    assert not run(tmp_path, reader=moved, delete_confirmed=True)['deleted']
    class Offline(Reader):
        def list_directory(self, directory_id):
            return NS(checked=False, files=[])
    assert not run(tmp_path, reader=Offline(), delete_confirmed=True)['deleted']
    assert old.exists()


def test_cleanup_uses_exactly_one_walk_with_live_moved_and_deleted_items(tmp_path):
    events = []
    stale, _ = write(tmp_path, '电影/title.strm', 'xyz')
    moved, _ = write(tmp_path, '旧位置/old.strm', 'moved')
    hidden, _ = write(tmp_path, '旧位置/changed.strm', 'ext')
    reader = Reader({'root': [NS(name='新位置', id='dir', is_directory=True)],
                     'dir': [NS(name='new.iso', id='moved', is_directory=False),
                             NS(name='extension.bin', id='ext', is_directory=False)]})
    result = run(tmp_path, reader=reader, delete_confirmed=True,
                 file_event=lambda kind, parts: events.append((kind, parts)))
    assert result['deleted'] == 1 and not stale.exists()
    assert moved.exists() and hidden.exists()
    assert reader.listed == ['root', 'dir']
    assert events == [('deleted', ('Drive-115', '电影', 'title.strm'))]


def test_uncertain_file_identity_does_not_authorize_deletion(tmp_path):
    old, _ = write(tmp_path, 'old.strm', 'abc')
    reader = Reader({'root': [NS(name='unknown.bin', id=None, is_directory=False)]})
    report = run(tmp_path, reader=reader, delete_confirmed=True)
    assert report['status'] == 'cloud_unconfirmed' and old.exists()
    assert reader.listed == ['root']


def test_delete_stale_strm_prunes_nested_directories_bottom_up(tmp_path):
    stale, _ = write(tmp_path, '电视剧/动漫/遮天/Season 1/E01.strm', 'gone')
    category = tmp_path / 'Drive-115/电视剧'
    reader, events = Reader(), []
    report = run(tmp_path, reader=reader, delete_confirmed=True,
                 file_event=lambda kind, path: events.append((kind, path[-1])))
    assert report['deleted'] == 1 and report['directories_removed'] == 3
    assert events == [('deleted', 'E01.strm'), ('directory_removed', 'Season 1'),
                      ('directory_removed', '遮天'), ('directory_removed', '动漫')]
    assert not stale.exists() and not (category / '动漫').exists() and category.is_dir()
    assert reader.listed == ['root']


def test_old_empty_directories_only_and_live_cloud_directory(tmp_path):
    root = tmp_path / 'Drive-115'
    old = root / '电影/历史遗留/空目录'
    current = root / '电影/仍在网盘'
    hidden = root / '电影/.cache/未使用'
    other = tmp_path / 'Drive-Quark/电影/未连接'
    for folder in (old, current, hidden, other):
        folder.mkdir(parents=True)
    reader = Reader({'root': [NS(name='电影', id='film', is_directory=True)],
                     'film': [NS(name='仍在网盘', id='present', is_directory=True)]})
    report = run(tmp_path, reader=reader, delete_confirmed=True)
    assert report['status'] == 'deleted' and report['deleted'] == 0
    assert report['directories_removed'] == 2 and not old.parent.exists()
    assert current.exists() and hidden.exists() and other.exists()
    assert reader.listed == ['root', 'film', 'present']
    assert run(tmp_path, reader=reader, delete_confirmed=True)['directories_removed'] == 0


def test_directory_prune_preserves_unrelated_files_and_symlinks(tmp_path):
    root = tmp_path / 'Drive-115/电影'
    for name in ('movie.nfo', 'cover.jpg', 'subtitle.srt', '.hidden', 'manual.strm'):
        folder = root / name
        folder.mkdir(parents=True)
        (folder / name).write_text('keep')
        write(tmp_path, f'电影/{name}/old.strm', 'old')
    outside = tmp_path / 'external/child'
    outside.mkdir(parents=True)
    (root / 'link').symlink_to(outside.parent, target_is_directory=True)
    report = run(tmp_path, delete_confirmed=True)
    assert report['deleted'] == 5 and report['directories_removed'] == 0
    assert outside.exists() and (root / 'link').is_symlink()
    assert all((folder / folder.name).read_text() == 'keep'
               for folder in root.iterdir() if not folder.is_symlink())


def test_directory_prune_requires_verified_unchanged_snapshot(tmp_path):
    folder = tmp_path / 'Drive-115/电视剧/old'
    folder.mkdir(parents=True)
    for opts in (dict(verify_account=lambda: False), dict(still_current=lambda: False),
                 dict(reader=Reader({'/media/TV': None})), dict(cleanup_baseline=None)):
        assert run(tmp_path, delete_confirmed=True, **opts)['directories_removed'] == 0
        assert folder.exists()
    before = baseline(tmp_path)
    folder.rename(folder.with_name('renamed'))
    folder.mkdir()
    assert run(tmp_path, cleanup_baseline=before, delete_confirmed=True)['directories_removed'] == 0
    assert folder.exists() and folder.with_name('renamed').exists()


def test_naming_prunes_only_directories_vacated_by_this_job(tmp_path):
    stale, _ = write(tmp_path, '电影/别的作品/old.strm', 'old')
    empty = tmp_path / 'Drive-115/电影/历史遗留'
    moved = tmp_path / 'Drive-115/电影/已迁移'
    empty.mkdir()
    moved.mkdir()
    report = run(tmp_path, delete_confirmed=True, directories_only=True,
                 moved_dirs={('Drive-115', '电影', '已迁移')})
    assert report['directories_removed'] == 1 and report['deleted'] == 0
    assert not moved.exists() and stale.exists() and empty.exists()
