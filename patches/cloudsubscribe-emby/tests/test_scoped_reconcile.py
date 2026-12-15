import os
import time
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from isolated_package import load_module

account = load_module('utils.account_strm')
reconcile = load_module('utils.scoped_reconcile')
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
        return NS(checked=True, files=self.parents.get(directory_id, []))


def run(root, reader=None, p=None, **kwargs):
    p = p or provider()
    ref = NS(proxy_identifier='pickcode' if p.key == '115' else 'file_id')
    ref.reference_values = lambda item: {ref.proxy_identifier: item.id}
    args = dict(reader=reader or Reader(), reference=ref, provider=p, key=KEY,
                root=root, cloud_root='/media', root_identity='root', origin=ORIGIN,
                route='d', live_urls=set(), scan_started_ns=time.time_ns(),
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


@pytest.mark.parametrize('reader', [Reader({'/media/TV': None}), Reader(root_id='changed')])
def test_uncertain_cloud_never_changes_local(tmp_path, reader):
    dead, _ = write(tmp_path, 'TV/E01.strm', 'deleted')
    assert run(tmp_path, reader=reader)['status'] == 'cloud_unconfirmed'
    assert dead.exists()


def test_live_file_appears_in_recheck(tmp_path):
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
    before = time.time_ns()
    fresh, _ = write(tmp_path, 'TV/E01.strm', 'new')
    outside = tmp_path / 'outside.strm'; outside.write_text(fresh.read_text())
    link = fresh.with_name('link.strm'); link.symlink_to(outside)
    (fresh.parent / 'external').symlink_to(tmp_path, target_is_directory=True)
    assert run(tmp_path, scan_started_ns=before)['quarantined'] == 0
    assert fresh.exists() and link.is_symlink() and outside.exists()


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


def test_second_root_inventory_failure_never_quarantines(tmp_path):
    dead, _ = write(tmp_path, '电影/Dead.strm', 'dead')
    class Incomplete(Reader):
        def list_directory(self, directory_id):
            return NS(checked=False, files=[])
    report = run(tmp_path, reader=Incomplete())
    assert report['status'] == 'cloud_unconfirmed' and dead.exists()
