"""Bounded STRM reconciliation; only identical signed references may change origin."""
from __future__ import annotations

import ctypes
import os
import secrets
import stat
from dataclasses import dataclass, asdict, field
from pathlib import Path, PurePosixPath

from urllib.parse import urlsplit

from .account_strm import account_root, sign_path, ScopeError, parse_path, playback_origin


@dataclass
class ScanResult:
    created: int = 0
    unchanged: int = 0
    updated: int = 0
    iso_legacy_removed: int = 0
    cloud_complete: bool = False
    conflicts: int = 0
    invalid: int = 0
    read_failed: int = 0
    directories: int = 0
    files: int = 0
    entries: int = 0
    limited: bool = False
    cancelled: bool = False
    naming: dict | None = None
    inventory_complete: bool = False
    inventory_count: int = 0
    indexed_conflicts: int = 0
    conflict_details: list[dict] = field(default_factory=list)

    def summary(self):
        result = asdict(self)
        result["complete"] = not (self.read_failed or self.invalid or self.conflicts or self.limited or self.cancelled)
        return result


def scan_providers(registry, supported):
    """Select connected providers before announcing phases or reading directories."""
    if registry is None:
        return []
    available = {provider.key: provider for provider in registry.available()}
    return [available[key] for key in supported if key in available]


def safe_name(value):
    return (isinstance(value, str) and bool(value.strip()) and value not in {".", ".."}
            and "/" not in value and "\\" not in value and not any(ord(c) < 32 or ord(c) == 127 for c in value)
            and len(value.encode("utf-8")) <= 255)


def same_signed_reference(old, new):
    """Permit the same signed reference to change origin or add its ISO alias."""
    try:
        before, after = (urlsplit(value.decode("utf-8").strip()) for value in (old, new))
        for value in (before, after):
            if (value.scheme not in {"http", "https"} or not value.hostname
                    or value.username is not None or value.password is not None
                    or value.query or value.fragment):
                return False
            playback_origin(f"{value.scheme}://{value.netloc}")
        route = after.path.split("/")[1]
        same = parse_path(route, before.path) == parse_path(route, after.path)
        return same and (before.path == after.path or after.path == before.path + ".iso")
    except (ValueError, IndexError, UnicodeError, TypeError):
        return False


def _existing(fd, name, payload, *, update_origin=False):
    try:
        existing = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    except FileNotFoundError:
        return None
    except OSError:
        return "conflicts"
    try:
        st = os.fstat(existing)
        if not stat.S_ISREG(st.st_mode) or st.st_size > 8192:
            return "conflicts"
        old = os.read(existing, 8193)
        if old == payload:
            return "unchanged"
        if update_origin and st.st_nlink == 1 and same_signed_reference(old, payload):
            return "origin_changed"
        return "conflicts"
    finally:
        os.close(existing)


def _rename_noreplace(fd, old, new):
    """Atomic Linux rename; never replace an existing destination."""
    try:
        rename = ctypes.CDLL(None, use_errno=True).renameat2
    except AttributeError:
        return False
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    # RENAME_NOREPLACE. If unavailable on this filesystem, fail closed.
    return rename(fd, os.fsencode(old), fd, os.fsencode(new), 1) == 0


def write_new(root, directories, name, content, *, update_origin=False, legacy_name=None):
    """Create or reconcile a STRM, migrating only a matching signed ISO."""
    if not all(safe_name(part) for part in (*directories, name)) or (
            legacy_name is not None and (not safe_name(legacy_name)
                or not legacy_name.endswith(".strm") or name != legacy_name[:-5] + ".iso.strm"
                or not update_origin)):
        raise ScopeError("Invalid local media path")
    payload = content.encode("utf-8")
    if len(payload) > 8192:
        raise ScopeError("STRM content too long")
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    temp = None
    try:
        for part in directories:
            try:
                os.mkdir(part, mode=0o755, dir_fd=fd)
            except FileExistsError:
                pass
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        existing = _existing(fd, name, payload, update_origin=update_origin)
        # The provider has identified this item as ISO and generated the
        # expected signed reference. Compare the complete account/file/MAC
        # before moving an old .strm. The scanner is serialized and the
        # media server mounts this tree read-only. Never replace a target.
        migrated = False
        if legacy_name is not None and _existing(
                fd, legacy_name, payload, update_origin=True) in ("unchanged", "origin_changed"):
            if existing is not None or not _rename_noreplace(fd, legacy_name, name):
                return "conflicts"
            migrated = True
            existing = _existing(fd, name, payload, update_origin=True)
            if existing not in ("unchanged", "origin_changed"):
                return "conflicts"
        if existing not in (None, "origin_changed"):
            return "updated" if migrated and existing == "unchanged" else existing
        temp = ".strm-scan-" + secrets.token_hex(16)
        new = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=fd)
        with os.fdopen(new, "wb") as output:
            output.write(payload)
            output.flush()
            os.fsync(output.fileno())
        if existing == "origin_changed":
            # The scanner is serialized and Emby mounts STRM read-only.
            # Re-read before replacing; refuse changed/mismatched/symlink targets.
            verified = _existing(fd, name, payload, update_origin=True)
            if verified != "origin_changed":
                return verified or "conflicts"
            os.replace(temp, name, src_dir_fd=fd, dst_dir_fd=fd)
            temp = None
            return "updated"
        try:
            os.link(temp, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
        except FileExistsError:
            return _existing(fd, name, payload) or "conflicts"
        return "created"
    finally:
        if temp:
            try:
                os.unlink(temp, dir_fd=fd)
            except FileNotFoundError:
                pass
        os.close(fd)


class CleanupInventory:
    """Match the pre-scan signed local pointers during the sole cloud traversal.

    Never serialize this private per-run state into the public scan report.
    """
    def __init__(self, baseline, provider, source, root_id):
        self.scope = (provider.key, provider.playback_binding, str(source), str(root_id))
        self.remaining = {}
        self.stems = set()
        self.directories = set()
        self.complete = False
        self.verified = True
        for path, (token, playback_id) in baseline.files.items():
            self.remaining.setdefault(playback_id, {})[path] = token

    def observe(self, relative, name, playback_id):
        if not playback_id:
            self.verified = False
            return
        # Protect moved items, renamed items and all aliases even if local
        # reconciliation subsequently encounters a conflict.
        self.remaining.pop(str(playback_id), None)
        self.stems.add((relative, Path(name).stem.casefold()))


def scan_account(*, reader, reference, provider, key, root, cloud_root, origin, route,
                 extensions, still_current, max_entries=100000, max_directories=10000, max_depth=64,
                 record_name=None, record_metadata=None, organizer=None, progress_callback=None,
                 cleanup_baseline=None):
    result = ScanResult()

    def report():
        if progress_callback:
            try:
                progress_callback(result.summary())
            except Exception:
                pass
    root = Path(root)
    account = account_root(root, provider.key, provider.playback_binding)
    account_parts = account.relative_to(root).parts
    source = PurePosixPath(cloud_root)
    if not source.is_absolute() or source == PurePosixPath("/") or any(not safe_name(part) for part in source.parts[1:]):
        raise ScopeError("Configure an explicit non-root cloud media directory")
    allowed = {str(ext).lower() for ext in extensions if str(ext).startswith(".")}
    if not allowed or reference.proxy_identifier not in {"pickcode", "file_id"}:
        raise ScopeError("Invalid playback reference or extension list")
    if not root.is_dir() or root.is_symlink():
        raise ScopeError("Local STRM mount is not available")
    if not still_current():
        result.cancelled = True
        return result
    try:
        reader.refresh_directories()
        lookup = reader.resolve_directory(str(source), create=False)
        if not lookup.checked or lookup.directory_id is None:
            result.read_failed += 1
            return result
    except Exception:
        result.read_failed += 1
        return result
    result._root_identity = str(lookup.directory_id)
    inventory = (CleanupInventory(cleanup_baseline, provider, source, result._root_identity)
                 if cleanup_baseline else None)
    queue = [(str(lookup.directory_id), ())]
    seen = set()
    while queue:
        if not still_current():
            result.cancelled = True
            break
        if result.directories >= max_directories or result.entries >= max_entries:
            result.limited = True
            break
        directory_id, relative = queue.pop()
        if directory_id in seen or len(relative) > max_depth:
            result.invalid += 1
            continue
        seen.add(directory_id)
        if inventory is not None:
            inventory.directories.add(relative)
        result.directories += 1
        report()
        try:
            listing = reader.list_directory(directory_id)
            if not listing.checked:
                result.read_failed += 1
                continue
        except Exception:
            result.read_failed += 1
            continue
        for item in listing.files:
            if not still_current():
                result.cancelled = True
                return result
            if result.entries >= max_entries:
                result.limited = True
                return result
            result.entries += 1
            if result.entries % 50 == 0:
                report()
            if not safe_name(item.name):
                result.invalid += 1
                continue
            if item.is_directory:
                if not item.id or len(relative) >= max_depth:
                    result.invalid += 1
                else:
                    queue.append((str(item.id), (*relative, item.name)))
                continue
            suffix = Path(item.name).suffix.lower()
            if suffix not in allowed and inventory is None:
                continue
            try:
                playback_id = reference.reference_values(item).get(reference.proxy_identifier)
            except Exception:
                # Unidentified non-media must only inhibit cleanup, not live writes.
                if inventory is not None:
                    inventory.verified = False
                if suffix in allowed:
                    result.invalid += 1
                continue
            if inventory is not None:
                inventory.observe(relative, item.name, playback_id)
            if suffix not in allowed:
                continue
            result.files += 1
            try:
                iso = suffix == ".iso"
                path = sign_path(key, route, provider.key, provider.playback_binding,
                                 str(playback_id or ""), iso=iso)
                # Follow Infuse's documented optical-disc naming convention.
                legacy_name = Path(item.name).stem + ".strm"
                output_name = Path(item.name).stem + ".iso.strm" if iso else legacy_name
                value = origin + path
                if organizer is not None:
                    organizer.add(relative, item, value)
                    continue
                outcome = write_new(root, (*account_parts, *relative), output_name, value,
                                    update_origin=True, legacy_name=legacy_name if iso else None)
                setattr(result, outcome, getattr(result, outcome) + 1)
                if outcome in {"created", "unchanged", "updated"}:
                    if record_name is not None:
                        record_name(value, item.name)
                    if record_metadata is not None:
                        record_metadata(value, (item.name, getattr(item, "size", None)))
            except (OSError, ScopeError, ValueError, TypeError, UnicodeError):
                result.invalid += 1
    # Batch organization must not act on an incomplete cloud listing.
    if organizer is not None and result.summary()["complete"]:
        if not still_current():
            result.cancelled = True
        else:
            # Local naming collisions do not invalidate a verified remote listing.
            result.cloud_complete = True
            if inventory is not None and inventory.verified:
                inventory.complete = True
                result._cleanup_inventory = inventory
            organizer.finish(result, still_current, record_metadata, record_name, sync_paths=True)
    report()
    return result
