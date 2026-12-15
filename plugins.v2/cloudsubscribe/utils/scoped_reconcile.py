"""Conservative local-only reconciliation of account-signed STRM files."""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import stat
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


def capture_cleanup_baseline(*, root, provider, key, origin, route, still_current,
                             max_entries=MAX_LOCAL_ENTRIES):
    """Record signed STRMs that already exist BEFORE cloud scanning.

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
        baseline = {}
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
            for name in files:
                if not still_current():
                    return None
                if not safe_name(name) or Path(name).suffix.lower() != '.strm':
                    continue
                snapshot = _read(fd, name)
                if snapshot is not None and _signed_id(snapshot[1], key, origin, route, drive, tag):
                    baseline[(relative, name)] = _snapshot_token(snapshot)
        return baseline if still_current() else None
    except (OSError, ValueError, TypeError):
        return None
    finally:
        if rootfd is not None:
            os.close(rootfd)


def _recheck_candidate_ids(reader, reference, root_identity, candidate_ids, still_current):
    """A renamed local directory is not a cloud path. Recheck the entire root."""
    queue = [(str(root_identity), 0)]
    seen = set()
    found = set()
    entries = 0
    while queue:
        if not still_current() or len(seen) >= 10000:
            return None
        directory_id, depth = queue.pop()
        if directory_id in seen or depth > 64:
            return None
        seen.add(directory_id)
        listing = reader.list_directory(directory_id)
        if not listing.checked:
            return None
        for item in listing.files:
            entries += 1
            if entries > MAX_LOCAL_ENTRIES or not still_current() or not safe_name(item.name):
                return None
            if item.is_directory:
                if not item.id:
                    return None
                queue.append((str(item.id), depth + 1))
                continue
            value = reference.reference_values(item).get(reference.proxy_identifier)
            if not value:
                return None
            if str(value) in candidate_ids:
                found.add(str(value))
            if found == candidate_ids:
                return found
    return found


def reconcile_local(*, reader, reference, provider, key, root, cloud_root, root_identity,
                    origin, route, live_urls, still_current, verify_account,
                    cleanup_baseline=None, scan_started_ns=None, delete_confirmed=False,
                    max_entries=MAX_LOCAL_ENTRIES, max_quarantine=MAX_QUARANTINE):
    """Recheck the full remote inventory, parent and account before local cleanup.

    Only explicit cleanup may unlink verified stale pointers. Default callers
    retain the original recoverable quarantine behavior. No cloud mutations.
    """
    report = {'status': 'unchanged', 'candidates': 0, 'deleted': 0, 'quarantined': 0, 'skipped': 0}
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
    rootfd = os.open(Path(root), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    candidates = []
    drive_name = DRIVE_NAMES[drive]
    try:
        try:
            fd = _directory(rootfd, (drive_name,))
        except FileNotFoundError:
            return report
        os.close(fd)
        entries = 0
        live = {_signed_id(str(url).encode("utf-8"), key, origin, route, drive, tag) for url in live_urls}
        if None in live:
            report['status'] = 'invalid_scope'
            return report
        for path, directories, files, fd in os.fwalk(drive_name, topdown=True, onerror=_raise_walk_error,
                                                     follow_symlinks=False, dir_fd=rootfd):
            if not still_current():
                report['status'] = 'cancelled'
                return report
            entries += len(directories) + len(files) + 1
            relative = Path(path).parts
            if entries > max_entries or len(relative) > 65:
                report['status'] = 'local_limit'
                return report
            directories[:] = [name for name in directories if safe_name(name)]
            for name in files:
                if not safe_name(name) or Path(name).suffix.lower() != '.strm':
                    continue
                if not delete_confirmed and len((name + '.removed').encode('utf-8')) > 255:
                    report['skipped'] += 1
                    continue
                before = cleanup_baseline.get((relative, name))
                snapshot = _read(fd, name) if before is not None else None
                if snapshot is None or _snapshot_token(snapshot) != before:
                    report['skipped'] += 1
                    continue
                playback_id = _signed_id(snapshot[1], key, origin, route, drive, tag)
                if not playback_id:
                    report['skipped'] += 1
                    continue
                if playback_id in live:
                    continue
                candidates.append((relative, name, snapshot, playback_id))
                report['candidates'] += 1
                if len(candidates) > max_quarantine:
                    report['status'] = 'cleanup_limit'
                    return report
        if not candidates:
            return report
        # All candidate parents must be checked in a new directory snapshot.
        reader.refresh_directories()
        lookup = reader.resolve_directory(str(source), create=False)
        if not lookup.checked or str(lookup.directory_id) != str(root_identity):
            report['status'] = 'cloud_unconfirmed'
            return report
        found = _recheck_candidate_ids(reader, reference, root_identity,
                                       {row[3] for row in candidates}, still_current)
        if found is None:
            report['status'] = 'cloud_unconfirmed'
            return report
        parents = {}
        ready = []
        for relative, name, snapshot, playback_id in candidates:
            if playback_id in found:
                report['skipped'] += 1
                continue
            if not still_current():
                report['status'] = 'cancelled'
                return report
            parent = str(source.joinpath(*relative[1:]))
            if parent not in parents:
                lookup = reader.resolve_directory(parent, create=False)
                if not lookup.checked:
                    report['status'] = 'cloud_unconfirmed'
                    return report
                if lookup.directory_id is None:
                    parents[parent] = (set(), set())
                else:
                    listing = reader.list_directory(lookup.directory_id)
                    if not listing.checked:
                        report['status'] = 'cloud_unconfirmed'
                        return report
                    stems, ids = set(), set()
                    for item in listing.files:
                        if not safe_name(item.name):
                            report['status'] = 'cloud_unconfirmed'
                            return report
                        if not item.is_directory:
                            stems.add(Path(item.name).stem.casefold())
                            value = reference.reference_values(item).get(reference.proxy_identifier)
                            if value:
                                ids.add(str(value))
                    parents[parent] = (stems, ids)
            stems, ids = parents[parent]
            if playback_id in ids or Path(name).stem.casefold() in stems:
                report['skipped'] += 1
                continue
            ready.append((relative, name, snapshot))
        if not ready:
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
                        # The complete remote recheck may take minutes. Re-open
                        # every component without symlinks and compare the
                        # pre-scan identity and bytes immediately before unlink.
                        if not still_current() or _read(src, name) != snapshot:
                            report['skipped'] += 1
                            continue
                        os.unlink(name, dir_fd=src)
                        report['deleted'] += 1
                        os.fsync(src)
                    finally:
                        os.close(src)
                except OSError:
                    report['status'] = 'local_error'
                    return report
            if report['deleted']:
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
