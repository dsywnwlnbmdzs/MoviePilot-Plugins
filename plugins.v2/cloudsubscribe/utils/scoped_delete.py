"""Explicit single-file Emby deletion for signed, account-bound STRM files."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import stat
import time
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

from ..core.cloud import CloudDriveCapability as Cap
from .account_strm import DRIVE_NAMES, binding, enabled, resolve_path, ScopeError
from .scoped_scan import safe_name


class DeleteRejected(RuntimeError):
    """No confirmed cloud mutation; do not guess or retry automatically."""


class DeleteIncomplete(RuntimeError):
    """Cloud deletion confirmed, but local cleanup needs review."""


ROOT_KEYS = {"115": "p115_media_path", "quark": "quark_media_path"}


def allowed(owner):
    return bool(enabled() and owner is not None and owner._enabled
                and owner._platform_media_sync_enabled
                and owner._platform_delete_linkage_enabled)


def same_file(fd, name, original, payload):
    try:
        current = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        try:
            st = os.fstat(current)
            return (stat.S_ISREG(st.st_mode) and st.st_dev == original.st_dev
                    and st.st_ino == original.st_ino and st.st_size <= 8192
                    and os.read(current, 8193) == payload)
        finally:
            os.close(current)
    except OSError:
        return False


def audit_delete(owner, digest, phase):
    """Private durable audit without raw identifiers, paths or credentials."""
    path = Path(owner.get_data_path()) / "scoped-delete.jsonl"
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077:
            raise DeleteRejected("Invalid deletion audit file")
        payload = (json.dumps({"time": int(time.time()), "target": digest, "phase": phase}) + "\n").encode("ascii")
        if os.write(fd, payload) != len(payload):
            raise OSError("Incomplete deletion audit write")
        os.fsync(fd)
    finally:
        os.close(fd)


def recycle_one(owner, root, strm_origin, route, path, expected_content):
    """Only called after the gateway authenticates a real administrator DELETE.

    Resolve the signed link and re-read the exact configured cloud directory.
    Never delete by title, stem alone, history, a webhook or a caller's file ID.
    The scan and account-registration locks exclude regeneration and rebind.
    """
    if not allowed(owner) or not owner._scoped_scan_lock.acquire(blocking=False):
        raise DeleteRejected("Deletion disabled or STRM scan in progress")
    fd = None
    confirmed = False
    audit = None
    try:
        manager = owner._drive_manager
        if manager is None:
            raise DeleteRejected("Drive manager unavailable")
        with manager._registration_lock:
            config = owner._applied_config
            stop = owner._stop_event
            registry = manager.registry
            key = owner._scoped_strm_key
            root, path = Path(root), Path(path)
            if (not config or stop is None or stop.is_set() or not root.is_absolute()
                    or root != Path(config.get("local_resource_path") or "")
                    or ".." in root.parts or not path.is_absolute() or ".." in path.parts
                    or path.suffix.lower() != ".strm"):
                raise DeleteRejected("Invalid STRM configuration or path")
            parts = path.relative_to(root).parts
            if len(parts) < 2 or not all(safe_name(part) for part in parts):
                raise DeleteRejected("Not a scoped STRM file")
            fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            for part in parts[:-1]:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = child
            media = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            try:
                original = os.fstat(media)
                if not stat.S_ISREG(original.st_mode) or original.st_size > 8192 or original.st_nlink != 1:
                    raise DeleteRejected("Not a regular STRM file")
                payload = os.read(media, 8193)
            finally:
                os.close(media)
            content = payload.decode("utf-8").strip()
            if content != expected_content or "\n" in content or "\r" in content:
                raise DeleteRejected("STRM changed since authorization")
            url = urlsplit(content)
            if (f"{url.scheme}://{url.netloc}" != strm_origin or url.username or url.password
                    or url.query or url.fragment):
                raise DeleteRejected("STRM origin mismatch")
            provider, playback_id = resolve_path(key, route, url.path, registry)
            drive = provider.key
            tag = provider.playback_binding
            if parts[0] != DRIVE_NAMES[drive]:
                raise DeleteRejected("STRM drive directory mismatch")
            cloud_root = PurePosixPath(str(config.get(ROOT_KEYS[drive]) or ""))
            if (not cloud_root.is_absolute() or cloud_root == PurePosixPath("/")
                    or not all(safe_name(part) for part in cloud_root.parts[1:])):
                raise DeleteRejected("No explicit cloud media root")
            parent = str(cloud_root.joinpath(*parts[1:-1]))
            account = provider.require(Cap.ACCOUNT)

            def still_current():
                return (allowed(owner) and owner._stop_event is stop and not stop.is_set()
                        and owner._applied_config is config and owner._drive_manager is manager
                        and owner._cloud_drive_registry is registry and manager.registry is registry
                        and registry.get(drive) is provider and owner._scoped_strm_key == key
                        and hmac.compare_digest(binding(key, drive, account.get_playback_account_id()), tag))

            if not still_current():
                raise DeleteRejected("Cloud account or configuration changed")
            reader = provider.require(Cap.DIRECTORY_READ)
            reference = provider.require(Cap.PLAYBACK_REFERENCE)
            identifier = {"115": "pickcode", "quark": "file_id"}[drive]
            if reference.proxy_identifier != identifier:
                raise DeleteRejected("Playback identifier mismatch")
            reader.refresh_directories()
            lookup = reader.resolve_directory(parent, create=False)
            if not lookup.checked or not lookup.directory_id:
                raise DeleteRejected("Cloud directory not confirmed")
            listing = reader.list_directory(lookup.directory_id)
            if not listing.checked:
                raise DeleteRejected("Cloud directory listing failed")
            matches = [item for item in listing.files if item.is_directory is False
                       and safe_name(item.name) and Path(item.name).stem + ".strm" == parts[-1]
                       and str(reference.reference_values(item).get(identifier) or "") == playback_id]
            if len(matches) != 1:
                raise DeleteRejected("Exact cloud file is missing or ambiguous")
            item = matches[0]
            file_id = str(item.id or "")
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", file_id) or file_id == "0":
                raise DeleteRejected("Invalid cloud file identifier")
            if not still_current() or not same_file(fd, parts[-1], original, payload):
                raise DeleteRejected("Account, configuration or STRM changed")
            audit = hashlib.sha256((content + "\0" + str(path)).encode("utf-8")).hexdigest()
            audit_delete(owner, audit, "prepared")
            if not still_current() or not same_file(fd, parts[-1], original, payload):
                raise DeleteRejected("Account or STRM changed before cloud mutation")
            # The 115 adapter moves to recycle bin; Quark's batch adapter waits
            # for its delete task to complete. No directory or permanent delete.
            deleted = provider.require(Cap.BATCH_FILE_MUTATION).delete_files([file_id])
            if deleted != {file_id}:
                raise DeleteRejected("Cloud recycle not confirmed; inspect before retrying")
            # An API success is insufficient: refresh the exact directory and
            # verify absence before removing local state or history.
            reader.refresh_directories()
            after_lookup = reader.resolve_directory(parent, create=False)
            if not after_lookup.checked or after_lookup.directory_id != lookup.directory_id:
                raise DeleteRejected("Post-delete directory could not be verified")
            after = reader.list_directory(after_lookup.directory_id)
            if not after.checked or any(str(entry.id) == file_id or (
                    not entry.is_directory and str(reference.reference_values(entry).get(identifier) or "") == playback_id
            ) for entry in after.files):
                raise DeleteRejected("Post-delete absence not confirmed")
            confirmed = True
            audit_delete(owner, audit, "cloud_confirmed")
            if not still_current() or not same_file(fd, parts[-1], original, payload):
                raise DeleteIncomplete("Cloud recycled; account or STRM changed, not removed")
            os.unlink(parts[-1], dir_fd=fd)
            os.fsync(fd)
            # Old records do not carry a trustworthy account binding. Only
            # newly bound records can be cleared, never a filename-only match.
            try:
                history_deleted = owner._sync_handler.remove_scoped_recycled_history(
                    drive, tag, file_id, parent, item.name) if owner._sync_handler else 0
            except Exception:
                history_deleted = None
            audit_delete(owner, audit, "complete" if history_deleted is not None else "history_review")
            return {"recycled": 1, "strm_deleted": 1, "history_deleted": history_deleted}
    except Exception as error:
        if audit:
            try:
                audit_delete(owner, audit, "needs_review")
            except Exception:
                pass
        if isinstance(error, DeleteIncomplete):
            raise
        if confirmed:
            raise DeleteIncomplete("Cloud recycled; local cleanup incomplete") from None
        if isinstance(error, DeleteRejected):
            raise
        raise DeleteRejected("Deletion could not be verified; inspect before retrying") from None
    finally:
        if fd is not None:
            os.close(fd)
        owner._scoped_scan_lock.release()


def history_matches(record, drive, tag, file_id, parent, name):
    return (record.get("scoped_target_drive") == drive
            and record.get("scoped_account_binding") == tag
            and str(record.get("file_id") or "") == file_id
            and record.get("cloud_dir") == parent and record.get("file_name") == name
            and record.get("status") == "成功" and not record.get("finalize_key"))
