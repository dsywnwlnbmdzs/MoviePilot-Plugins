"""Bounded, add-only inbox discovery and verified same-drive moves."""
from __future__ import annotations

from pathlib import PurePosixPath
from dataclasses import dataclass
from contextlib import contextmanager
import re
import secrets
import unicodedata


class InboxRejected(ValueError):
    pass


def safe_name(value):
    return (isinstance(value, str) and bool(value.strip()) and value not in {".", ".."}
            and "/" not in value and "\\" not in value
            and not any(ord(c) < 32 or ord(c) == 127 for c in value)
            and len(value.encode("utf-8")) <= 255)


def safe_cloud_source(value):
    # A cloud source may exceed the local filesystem's UTF-8 byte limit.
    return (isinstance(value, str) and bool(value.strip()) and value not in {".", ".."}
            and "/" not in value and "\\" not in value
            and not any(ord(c) < 32 or ord(c) == 127 for c in value)
            and len(value.encode("utf-8")) <= 1024)


def root_path(value):
    if not isinstance(value, str) or not value.startswith("/"):
        raise InboxRejected("Explicit cloud directory required")
    parts = value.rstrip("/").split("/")[1:]
    if not parts or not all(safe_name(part) for part in parts):
        raise InboxRejected("Explicit non-root cloud directory required")
    return PurePosixPath("/", *parts)


def roots(inbox, media):
    inbox, media = root_path(inbox), root_path(media)
    a, b = PurePosixPath(str(inbox).casefold()), PurePosixPath(str(media).casefold())
    if a.is_relative_to(b) or b.is_relative_to(a):
        raise InboxRejected("Inbox and library must be disjoint")
    return inbox, media


def file_key(item):
    return (str(item.id), item.name, int(item.size or 0),
            str(item.sha1 or "").lower(), str(item.md5 or "").lower())


def entries(reader, path):
    lookup = reader.resolve_directory(str(path), create=False)
    if not lookup.checked:
        raise InboxRejected("Directory lookup incomplete")
    if lookup.directory_id is None:
        return None, ()
    listing = reader.list_directory(str(lookup.directory_id))
    if not listing.checked:
        raise InboxRejected("Directory listing incomplete")
    return str(lookup.directory_id), tuple(listing.files)


@dataclass(frozen=True)
class Candidate:
    parent: PurePosixPath
    item: object

    @property
    def fingerprint(self):
        return (str(self.parent), *file_key(self.item))


def discover(reader, inbox, extensions, *, current, max_entries=None, max_depth=16):
    reader.refresh_directories()
    directory_id, listing = entries(reader, inbox)
    if directory_id is None:
        raise InboxRejected("Inbox does not exist")
    result, visited, ids = [], {directory_id}, set()
    queue = [(inbox, listing, 0)]
    count = 0
    while queue:
        if not current():
            raise InboxRejected("Account changed")
        parent, listing, depth = queue.pop()
        for item in listing:
            count += 1
            if ((max_entries is not None and count > max_entries) or not item.id
                    or not (safe_name(item.name) if item.is_directory else safe_cloud_source(item.name))):
                raise InboxRejected("Unsafe or incomplete inbox listing")
            if item.is_directory:
                if depth >= max_depth or str(item.id) in visited:
                    raise InboxRejected("Directory recursion limit")
                child = parent / item.name
                cid, files = entries(reader, child)
                if cid != str(item.id) or cid in visited:
                    raise InboxRejected("Directory changed during discovery")
                visited.add(cid)
                queue.append((child, files, depth + 1))
            else:
                if str(item.id) in ids:
                    raise InboxRejected("Duplicate cloud file identity")
                ids.add(str(item.id))
                if int(item.size or 0) > 0 and PurePosixPath(item.name).suffix.lower() in extensions:
                    result.append(Candidate(parent, item))
    return result


def inbox_interval(value):
    """Normalize the supported whole-minute schedules, defaulting to five."""
    if type(value) is int and value in {5, 10, 15, 30, 60}:
        return value
    if isinstance(value, str) and value in {"5", "10", "15", "30", "60"}:
        return int(value)
    return 5


def inbox_cron(value):
    interval = inbox_interval(value)
    return "0 * * * *" if interval == 60 else f"*/{interval} * * * *"


STABLE_SECONDS = 300


def retry_delay(key, retryable):
    # Retry recognition on the next scheduled pass. Mutation failures keep the hour guard.
    return STABLE_SECONDS if key in retryable else 3600


def observe(candidates, previous, now, *, stable_seconds=STABLE_SECONDS, max_gap_seconds=1800, retryable=()):
    """Only unchanged files seen in two complete scans at least five minutes apart."""
    ready, state = [], {}
    for candidate in candidates:
        key = candidate.fingerprint
        first, last, attempted = previous.get(key, (now, now, -1e20))
        if now - last > max_gap_seconds or now < last:
            first, attempted = now, -1e20
        state[key] = (first, now, attempted)
        cooldown = retry_delay(key, retryable)
        if now - first >= stable_seconds and now - attempted >= cooldown:
            ready.append(candidate)
    ready.sort(key=lambda item: state[item.fingerprint][2])
    return ready, state


def title_key(value):
    return "".join(c for c in unicodedata.normalize("NFKC", str(value or "")).casefold() if c.isalnum())


def exact_title(parsed, titles):
    key = title_key(parsed)
    return len(key) >= 2 and key in {title_key(v) for v in titles if v}


def offline_clear(snapshot):
    # A failed or incomplete task listing is not proof the directory is idle.
    return (isinstance(snapshot, dict) and snapshot.get("refresh_ok") is True
            and isinstance(snapshot.get("tasks"), list)
            and all(isinstance(task, dict) and task.get("state") in {"completed", "failed"}
                    for task in snapshot["tasks"]))



def cleanup_empty_parents(reader, mutation, parent, inbox, current, *, max_depth=16):
    """Remove only confirmed-empty descendants, never the configured inbox root."""
    removed = []
    directory = PurePosixPath(parent)
    root = PurePosixPath(inbox)
    if not directory.is_relative_to(root) or directory == root:
        return removed
    depth = 0
    while directory != root and depth < max_depth:
        depth += 1
        if not current():
            break
        directory_id, children = entries(reader, directory)
        if directory_id is None:
            directory = directory.parent
            continue
        if children:
            break
        if not current():
            break
        try:
            deleted = mutation.delete_file(directory_id)
        except Exception:
            break
        if not deleted:
            break
        reader.refresh_directories()
        remaining_id, remaining = entries(reader, directory)
        if remaining_id is not None or remaining:
            break
        removed.append(str(directory))
        directory = directory.parent
    return removed


def same_content(a, b):
    sha = str(a.sha1 or "").lower()
    return (bool(re.fullmatch("[0-9a-f]{40}", sha)) and sha != "0" * 40
            and sha == str(b.sha1 or "").lower() and int(a.size or 0) > 0
            and int(a.size) == int(b.size or 0))


def inspect_target(root, parts, value, provider, key, route, item, lookup):
    """Reject occupied targets unless signed for this file or proven permanently deleted."""
    from .smart_strm import Organizer, directory_fd, present, read_local, same_signed_reference
    try:
        with directory_fd(root, parts[:-1]) as fd:
            if not present(fd, parts[-1]):
                return "new", None
            payload = read_local(fd, parts[-1])
    except FileNotFoundError:
        return "new", None
    except OSError:
        raise InboxRejected("Unsafe STRM target") from None
    if not payload:
        raise InboxRejected("Unsafe STRM target")
    organizer = Organizer(root, provider, key, route)
    old, new = organizer.identity(payload), organizer.identity(value)
    if not old or not new:
        raise InboxRejected("Unverified STRM")
    if old == new:
        if not same_signed_reference(payload, value.encode("utf-8")):
            raise InboxRejected("Incompatible STRM")
        organizer.load()
        if organizer.index[old] != [tuple(parts)]:
            raise InboxRejected("Multiple STRM references")
        return "reuse", payload
    status, other = lookup(old[2])
    if status == "live" and other is not None:
        if same_content(item, other):
            raise InboxRejected("Duplicate content")
        raise InboxRejected("STRM destination exists")
    if status != "deleted":
        raise InboxRejected("Unconfirmed STRM")
    return "stale", payload


@contextmanager
def repair_target(root, parts, mode, payload, current):
    """Stage a stale signed URL only after the cloud move is confirmed; never overwrite."""
    from .smart_strm import directory_fd, no_replace, present, read_local
    if mode == "new":
        yield
        return
    with directory_fd(root, parts[:-1]) as fd:
        name = parts[-1]
        if not current() or read_local(fd, name) != payload:
            raise InboxRejected("STRM changed")
        if mode == "reuse":
            yield
            return
        backup = ".inbox-" + secrets.token_hex(16) + ".removed"
        if mode != "stale" or not no_replace(fd, name, fd, backup):
            raise InboxRejected("STRM changed")
        try:
            if not current() or read_local(fd, backup) != payload:
                raise InboxRejected("STRM changed")
            yield
        finally:
            if not present(fd, name):
                no_replace(fd, backup, fd, name)


def move_verified(reader, mutation, candidate, inbox, media, target_dir, target_name, current, *, before_move=None):
    """Move one exact cloud identity; never delete or overwrite a named target."""
    target_dir = root_path(str(target_dir))
    if (not candidate.parent.is_relative_to(inbox) or not target_dir.is_relative_to(media)
            or target_dir.is_relative_to(inbox) or not safe_name(target_name)
            or PurePosixPath(target_name).suffix.lower() != PurePosixPath(candidate.item.name).suffix.lower()):
        raise InboxRejected("Unsafe target path")
    if not current():
        raise InboxRejected("Account changed")
    reader.refresh_directories()
    source_id, source = entries(reader, candidate.parent)
    matching = [f for f in source if not f.is_directory and file_key(f) == file_key(candidate.item)]
    if source_id is None or len(matching) != 1:
        raise InboxRejected("Source changed")
    item = matching[0]
    original, renamed = item.name.casefold(), target_name.casefold()
    # 115 may rename in the source before moving; Quark may move before renaming.
    if any(str(f.id) != str(item.id) and f.name.casefold() == renamed for f in source):
        raise InboxRejected("Source rename conflict")
    dest_id, dest = entries(reader, target_dir)
    occupied = [f for f in dest if f.name.casefold() in {original, renamed}]
    if occupied:
        if len(occupied) == 1 and not occupied[0].is_directory and same_content(item, occupied[0]):
            raise InboxRejected("Duplicate content")
        raise InboxRejected("Destination conflict")
    if dest_id is not None and dest_id == source_id:
        raise InboxRejected("Source and destination are identical")
    if not current():
        raise InboxRejected("Account changed")
    if before_move is not None:
        before_move(item)
    if not current():
        raise InboxRejected("Account changed")
    # Provider creates the explicit target directory and applies its normal move/rename.
    # A transport error can follow a successful remote move, so always verify by ID.
    try:
        mutation.move_file(item, str(target_dir), target_name)
    except Exception:
        pass
    if not current():
        raise InboxRejected("Account changed after move; review required")
    reader.refresh_directories()
    _, destination = entries(reader, target_dir)
    _, remaining = entries(reader, candidate.parent)
    confirmed = [f for f in destination if not f.is_directory and str(f.id) == str(item.id)
                 and f.name in {item.name, target_name} and file_key(f)[2:] == file_key(item)[2:]]
    if len(confirmed) != 1 or any(str(f.id) == str(item.id) for f in remaining):
        raise InboxRejected("Move not confirmed; review required")
    if sum(f.name.casefold() == confirmed[0].name.casefold() for f in destination) != 1:
        raise InboxRejected("Destination identity conflict")
    return confirmed[0]
