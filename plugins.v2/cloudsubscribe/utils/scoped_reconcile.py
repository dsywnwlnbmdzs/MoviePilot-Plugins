"""Conservative local-only reconciliation of account-signed STRM files."""
from __future__ import annotations

import errno
import hashlib
import hmac
import os
import secrets
import stat
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

from .account_strm import DRIVE_NAMES, ScopeError, parse_path, sign_path
from .scoped_scan import safe_name

MAX_LOCAL_ENTRIES = 100000
MAX_QUARANTINE = 500


def _fingerprint(st):
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_nlink)


def _read(fd, name):
    try:
        child = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    except FileNotFoundError:
        return None
    except OSError:
        return None
    try:
        st = os.fstat(child)
        if not stat.S_ISREG(st.st_mode) or st.st_size > 8192 or st.st_nlink != 1:
            return None
        data = os.read(child, 8193)
        if _fingerprint(st) != _fingerprint(os.fstat(child)):
            return None
        return _fingerprint(st), data
    finally:
        os.close(child)


def _signed_id(payload, key, origin, route, drive, tag):
    try:
        content = payload.decode('utf-8').strip()
        if '\n' in content or '\r' in content:
            return None
        url = urlsplit(content)
        if (f'{url.scheme}://{url.netloc}' != origin or url.username or url.password
                or url.query or url.fragment):
            return None
        actual_drive, actual_tag, playback_id, _ = parse_path(route, url.path)
        if actual_drive != drive or actual_tag != tag:
            return None
        expected = sign_path(key, route, drive, tag, playback_id, iso=url.path.endswith(".iso"))
        return playback_id if hmac.compare_digest(expected, url.path) else None
    except (ScopeError, UnicodeError, ValueError, TypeError):
        return None


def _directory(fd, parts, create=False):
    child = os.dup(fd)
    try:
        for part in parts:
            if not safe_name(part):
                raise ScopeError('Invalid local directory')
            if create:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=child)
                except FileExistsError:
                    pass
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=child)
            os.close(child)
            child = nxt
        return child
    except BaseException:
        os.close(child)
        raise


def _raise_walk_error(error):
    raise error


def _snapshot_token(snapshot):
    return snapshot[0], hashlib.sha256(snapshot[1]).digest()


@dataclass
class CleanupBaseline:
    files: dict = field(default_factory=dict)
    directories: dict = field(default_factory=dict)

    def __bool__(self):
        return bool(self.files or self.directories)


def capture_cleanup_baseline(*, root, provider, key, origin, route, still_current,
                             max_entries=MAX_LOCAL_ENTRIES):
    """Record signed STRMs and directory identities before cloud scanning.

    The filesystem's mtime/ctime can lag the wall clock or have coarse precision.
    Absence from this bounded snapshot, any changed fingerprint or content,
    and incomplete enumeration all fail closed. No cloud calls or local writes.
    """
    drive, tag = provider.key, provider.playback_binding
    if drive not in DRIVE_NAMES or not Path(root).is_absolute() or not still_current():
        return None
    rootfd = None
    try:
        rootfd = os.open(Path(root), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        drive_name = DRIVE_NAMES[drive]
        try:
            fd = _directory(rootfd, (drive_name,))
        except FileNotFoundError:
            return {}
        os.close(fd)
        baseline = CleanupBaseline()
        entries = 0
        for path, directories, files, fd in os.fwalk(
                drive_name, topdown=True, onerror=_raise_walk_error,
                follow_symlinks=False, dir_fd=rootfd):
            if not still_current():
                return None
            entries += len(directories) + len(files) + 1
            relative = Path(path).parts
            if entries > max_entries or len(relative) > 65:
                return None
            directories[:] = [name for name in directories if safe_name(name)]
            # Never prune the drive root, first-level categories or hidden trees.
            if len(relative) >= 3 and not any(part.startswith('.') for part in relative):
                st = os.fstat(fd)
                baseline.directories[relative] = (st.st_dev, st.st_ino)
            for name in files:
                if not still_current():
                    return None
                if not safe_name(name) or Path(name).suffix.lower() != '.strm':
                    continue
                snapshot = _read(fd, name)
                playback_id = _signed_id(snapshot[1], key, origin, route, drive, tag) if snapshot else None
                if playback_id:
                    baseline.files[(relative, name)] = (_snapshot_token(snapshot), playback_id)
        return baseline if still_current() else None
    except (OSError, ValueError, TypeError):
        return None
    finally:
        if rootfd is not None:
            os.close(rootfd)


def _prune_empty(rootfd, candidates, still_current, file_event, report):
    """Only remove pre-existing, unchanged directories that are empty at rmdir."""
    for parts, identity in sorted(candidates.items(), key=lambda pair: -len(pair[0])):
        if not still_current():
            report['status'] = 'cancelled'
            return
        try:
            parent = _directory(rootfd, parts[:-1])
            try:
                st = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
                if not stat.S_ISDIR(st.st_mode) or (st.st_dev, st.st_ino) != identity:
                    continue
                # The kernel checks for new children atomically. No recursive
                # removal, including for subtitles, artwork or hidden files.
                os.rmdir(parts[-1], dir_fd=parent)
                report['directories_removed'] += 1
                if file_event:
                    file_event('directory_removed', parts)
            finally:
                os.close(parent)
        except OSError as exc:
            if exc.errno not in (errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST,
                                 errno.ENOTDIR, errno.ELOOP, errno.EBUSY):
                report['status'] = 'local_error'
                return


def reconcile_local(*, reference, provider, key, root, cloud_root, root_identity,
                    origin, route, still_current, verify_account, inventory=None,
                    cleanup_baseline=None, scan_started_ns=None, delete_confirmed=False, file_event=None,
                    moved_dirs=(), directories_only=False,
                    max_entries=MAX_LOCAL_ENTRIES, max_quarantine=MAX_QUARANTINE):
    """Process only unmatched baseline entries; never list a remote directory."""
    report = {'status': 'unchanged', 'candidates': 0, 'deleted': 0, 'quarantined': 0,
              'directories_removed': 0, 'skipped': 0}
    drive, tag = provider.key, provider.playback_binding
    source = PurePosixPath(cloud_root)
    if (drive not in DRIVE_NAMES or not root_identity or not Path(root).is_absolute()
            or reference.proxy_identifier != {'115': 'pickcode', 'quark': 'file_id'}.get(drive)
            or not source.is_absolute()
            or source == PurePosixPath('/') or not all(safe_name(p) for p in source.parts[1:])):
        report['status'] = 'invalid_scope'
        return report
    if not still_current() or not verify_account():
        report['status'] = 'account_unverified'
        return report
    # The legacy scan_started_ns argument is accepted for compatibility only.
    # A clock comparison alone never establishes that a STRM predates the scan.
    if cleanup_baseline is None:
        report['status'] = 'baseline_unavailable'
        return report
    if not cleanup_baseline:
        return report
    if (inventory is None or not inventory.complete or not inventory.verified
            or inventory.scope != (drive, tag, str(source), str(root_identity))):
        report['status'] = 'cloud_unconfirmed'
        return report
    if len(cleanup_baseline.files) + len(cleanup_baseline.directories) > max_entries:
        report['status'] = 'local_limit'
        return report
    rootfd = os.open(Path(root), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    drive_name = DRIVE_NAMES[drive]
    ready = []
    try:
        # A normalized title can legitimately replace a still-present raw
        # cloud directory. Only prune such a path after a verified move.
        folders = {}
        if delete_confirmed is True:
            for parts, identity in cleanup_baseline.directories.items():
                if (len(parts) < 3 or parts[0] != drive_name
                        or any(not safe_name(p) or p.startswith('.') for p in parts)):
                    continue
                if parts in moved_dirs or (not directories_only and parts[1:] not in inventory.directories):
                    folders[parts] = identity
        unmatched = {} if directories_only else inventory.remaining
        for playback_id, paths in unmatched.items():
            for (relative, name), before in paths.items():
                if not still_current():
                    report['status'] = 'cancelled'
                    return report
                if (not relative or relative[0] != drive_name or not safe_name(name)
                        or not name.lower().endswith('.strm')
                        or cleanup_baseline.files.get((relative, name)) != (before, playback_id)
                        or (relative[1:], Path(name).stem.casefold()) in inventory.stems
                        or (not delete_confirmed and len((name + '.removed').encode('utf-8')) > 255)):
                    report['skipped'] += 1
                    continue
                try:
                    fd = _directory(rootfd, relative)
                except FileNotFoundError:
                    report['skipped'] += 1
                    continue
                try:
                    snapshot = _read(fd, name)
                finally:
                    os.close(fd)
                if (snapshot is None or _snapshot_token(snapshot) != before
                        or _signed_id(snapshot[1], key, origin, route, drive, tag) != playback_id):
                    report['skipped'] += 1
                    continue
                report['candidates'] += 1
                if report['candidates'] > max_quarantine:
                    report['status'] = 'cleanup_limit'
                    return report
                ready.append((relative, name, snapshot))
        if not ready and not folders:
            return report
        if not still_current() or not verify_account():
            report['status'] = 'account_unverified'
            return report
        if delete_confirmed is True:
            for relative, name, snapshot in ready:
                if not still_current():
                    report['status'] = 'cancelled'
                    return report
                try:
                    src = _directory(rootfd, relative)
                    try:
                        # The local file may have changed during the scan. Re-open
                        # every component without symlinks and compare the
                        # pre-scan identity and bytes immediately before unlink.
                        if not still_current() or _read(src, name) != snapshot:
                            report['skipped'] += 1
                            continue
                        os.unlink(name, dir_fd=src)
                        report['deleted'] += 1
                        if file_event:
                            file_event("deleted", (*relative, name))
                        os.fsync(src)
                    finally:
                        os.close(src)
                except OSError:
                    report['status'] = 'local_error'
                    return report
            _prune_empty(rootfd, folders, still_current, file_event, report)
            if report['status'] == 'unchanged' and (report['deleted'] or report['directories_removed']):
                report['status'] = 'deleted'
            return report
        # A new random private batch directory makes the rename non-overwriting.
        qfd = _directory(rootfd, ('.cloudsubscribe-quarantine', drive_name), create=True)
        try:
            batch = secrets.token_hex(16)
            os.mkdir(batch, mode=0o700, dir_fd=qfd)
            batchfd = _directory(qfd, (batch,))
            try:
                for relative, name, snapshot in ready:
                    if not still_current():
                        report['status'] = 'cancelled'
                        break
                    src = None
                    dest = None
                    try:
                        src = _directory(rootfd, relative)
                        dest = _directory(batchfd, relative[1:], create=True)
                        if _read(src, name) != snapshot or not still_current():
                            report['skipped'] += 1
                            continue
                        # The private, fresh destination contains no media files.
                        os.rename(name, name + '.removed', src_dir_fd=src, dst_dir_fd=dest)
                        report['quarantined'] += 1
                        os.fsync(src)
                        os.fsync(dest)
                    except OSError:
                        report['status'] = 'local_error'
                        break
                    finally:
                        if src is not None:
                            os.close(src)
                        if dest is not None:
                            os.close(dest)
            finally:
                os.close(batchfd)
        finally:
            os.close(qfd)
        if report['status'] == 'unchanged' and report['quarantined']:
            report['status'] = 'quarantined'
        return report
    except Exception:
        report['status'] = 'recheck_failed'
        return report
    finally:
        os.close(rootfd)


def scan_defaults(environ=None):
    """Keep existing deployments' schedules until saved plugin settings override them."""
    env = os.environ if environ is None else environ
    cron = str(env.get('CS_STRM_SCAN_CRON', '')).strip()
    return {'scoped_strm_scan_enabled': bool(cron),
            'scoped_strm_scan_cron': cron or '0 */6 * * *',
            'scoped_strm_scan_on_start': env.get('CS_STRM_SCAN_ON_START') == '1',
            'scoped_strm_cleanup_enabled': False}


def scan_policy(config, environ=None):
    values = scan_defaults(environ)
    for name in values:
        if name in config:
            values[name] = config[name]
    return values
