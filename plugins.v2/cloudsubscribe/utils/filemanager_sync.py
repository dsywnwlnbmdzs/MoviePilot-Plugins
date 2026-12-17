"""MP 文件管理变更的定向复核。事件只提供线索，播放身份始终来自当前网盘。"""
from __future__ import annotations

from collections import deque
from pathlib import PurePosixPath

from .account_strm import ScopeError, sign_path
from .scoped_inbox import root_path
from .scoped_scan import ScanResult, safe_name
from .smart_strm import Organizer, directory_fd


def selected(config, event):
    """仅接受已启用的原生 115 变更通知。"""
    return (config.get("strm_filemanager_sync_enabled") is True
            and config.get("strm_generate_enabled", True) and config.get("strm_proxy_enabled")
            and isinstance(event, dict) and event.get("provider") == "u115"
            and bool(event.get("storage")) and isinstance(event.get("items"), list)
            and bool(event["items"]))


def targets(event, cloud, extensions):
    """递归操作最后才改父目录，按最终目录复核已成功的子项。"""
    folders, files = {}, {}
    for row in event["items"]:
        if (not isinstance(row, dict) or row.get("storage") != event["storage"]
                or not safe_name(row.get("new_name")) or not row.get("fileid")):
            continue
        try:
            old = root_path(row.get("path"))
        except ValueError:
            continue
        if cloud not in old.parents:
            continue
        new = old.with_name(row["new_name"])
        if row.get("type") == "dir":
            folders[old] = (new, str(row["fileid"]))
        elif row.get("type") == "file" and new.suffix.lower() in extensions:
            files[str(row["fileid"])] = new
    # MP 每次递归请求至多改一个父目录。失败时子项仍位于原目录。
    if len(folders) > 1:
        raise ScopeError("Ambiguous rename roots")
    for old, (new, _) in folders.items():
        files = {fid: new / path.relative_to(old) if old in path.parents else path
                 for fid, path in files.items()}
    return dict(folders.values()), files


def discover(reader, folders, files, extensions, current):
    """同一父目录只列一次。目录改名仅遍历该子树，不接受残缺清单。"""
    reader.refresh_directories()
    queue = deque()
    parents = {p.parent for p in files.values() if not any(d in p.parents for d in folders)}
    for path in [*folders, *sorted(parents)]:
        if not current():
            raise ScopeError("Rename cancelled")
        lookup = reader.resolve_directory(str(path), create=False)
        if (not lookup.checked or not lookup.directory_id
                or (path in folders and str(lookup.directory_id) != folders[path])):
            raise ScopeError("Directory identity not confirmed")
        queue.append((path, str(lookup.directory_id), path in folders))
    seen, found, entries = set(), {}, 0
    while queue:
        path, directory_id, recursive = queue.popleft()
        if not current() or directory_id in seen or len(seen) >= 10000 or len(path.parts) > 65:
            raise ScopeError("Unsafe directory traversal")
        seen.add(directory_id)
        listing = reader.list_directory(directory_id)
        if not listing.checked:
            raise ScopeError("Incomplete directory")
        for item in listing.files:
            entries += 1
            if entries > 100000 or not item.id or not safe_name(item.name):
                raise ScopeError("Invalid directory listing")
            child, fid = path / item.name, str(item.id)
            if item.is_directory:
                if recursive:
                    queue.append((child, fid, True))
                continue
            if not recursive and fid not in files:
                continue
            if child.suffix.lower() not in extensions:
                continue
            if fid in found or (fid in files and files[fid] != child):
                raise ScopeError("Ambiguous or stale file identity")
            found[fid] = (child, item)
    if files.keys() - found.keys():
        raise ScopeError("Renamed file not confirmed")
    return found.values()


def reconcile(*, event, cloud, extensions, root, provider, reader, reference, key, route,
              origin, current, inventory, save_names, refresh, progress, cleanup=False):
    """按签名移动或补建 STRM，增量写入两份索引，保留整盘快照状态。"""
    cloud = root_path(cloud)
    allowed = {str(ext).strip().lower() for ext in extensions}
    folders, files = targets(event, cloud, allowed)
    if not folders and not files:
        return None
    if provider.key != "115" or reference.proxy_identifier != "pickcode":
        raise ScopeError("Unexpected provider")
    rows = discover(reader, folders, files, allowed, current)
    organizer = Organizer(root, provider, key, route, cloud_root=str(cloud),
                          preserve_source_name=True, file_event=progress.file)
    organizer.renamed_file_ids = set(files)
    for path, item in rows:
        identity = reference.reference_values(item).get("pickcode")
        value = origin + sign_path(key, route, provider.key, provider.playback_binding,
                                   str(identity or ""), iso=path.suffix.lower() == ".iso")
        organizer.add(path.parent.relative_to(cloud).parts, item, value)
    result, names = ScanResult(), {}
    if not organizer.entries or not current():
        return None
    organizer.finish(result, current, record_metadata=names.__setitem__, sync_paths=True)
    if not current():
        return None
    changed = bool(result.created or result.updated or result.iso_legacy_removed
                   or organizer.stats["renamed"])
    try:
        if organizer.inventory:
            save_names(names)
            progress.emit(90, f"媒体名称索引已更新 {len(names)} 条", force=True)
            inventory.save(organizer.inventory, complete=False)
            progress.emit(95, f"集数索引已更新 {len(organizer.inventory)} 条", force=True)
        if result.conflicts or result.invalid:
            inventory.invalidate()
        elif cleanup and organizer.vacated_dirs:
            from .scoped_reconcile import _prune_empty
            candidates = {p: organizer.directory_ids[p] for p in organizer.vacated_dirs
                          if p in organizer.directory_ids and not any(s.startswith(".") for s in p)}
            with directory_fd(root) as fd:
                _prune_empty(fd, candidates, current, progress.file, {"directories_removed": 0})
    except Exception:
        inventory.invalidate()
        raise
    finally:
        if current() and changed:
            progress.emit(98, "Emby " + refresh(True), force=True)
    return result


def deletion_target(event, cloud, extensions):
    """删除只接受媒体根目录下的单个文件或子目录，根目录本身不参与。"""
    if len(event["items"]) != 1:
        return None
    row = event["items"][0]
    if not isinstance(row, dict) or row.get("storage") != event["storage"] or not row.get("fileid"):
        return None
    path = root_path(row.get("path"))
    if cloud not in path.parents:
        return None
    if row.get("type") == "dir":
        return path, str(row["fileid"]), True
    if row.get("type") == "file" and path.suffix.lower() in extensions:
        return path, str(row["fileid"]), False
    return None


def capture_delete(target, reader, reference, extensions, current):
    """删除前只读取目标。用户手工改过名称的 STRM 也能通过签名身份关联。"""
    path, fid, folder = target
    folders, files = ({path: fid}, {}) if folder else ({}, {fid: path})
    items = discover(reader, folders, files, extensions, current)
    identities = {}
    for child, item in items:
        code = reference.reference_values(item).get("pickcode")
        if not code or str(code) in identities:
            raise ScopeError("Ambiguous cloud identity")
        identities[str(code)] = str(child)
    return identities


def confirm_deleted(reader, target):
    """仅在父目录可完整列出且原标识和名称都消失时认定删除。"""
    path, fid, _ = target
    reader.refresh_directories()
    parent = reader.resolve_directory(str(path.parent), create=False)
    if not parent.checked or not parent.directory_id:
        return False
    listing = reader.list_directory(str(parent.directory_id))
    return listing.checked and all(item.id and safe_name(item.name) and str(item.id) != fid
                                   and item.name != path.name for item in listing.files)


def remove_confirmed(*, inventory, identities, current, origin, progress, refresh, cleanup):
    """只移除签名、原路径、索引三者一致的本地指针。保留字幕、图片及 NFO。"""
    import os
    from contextlib import closing
    from .episode_inventory import digest
    from .scoped_reconcile import _read, _signed_id, _prune_empty

    organizer = Organizer(inventory.root, inventory.provider, inventory.key, inventory.route)
    organizer.renamed_file_ids = set()
    organizer.load()
    removed, skipped, folders = 0, 0, {}
    try:
        with closing(inventory._connection()) as db, db:
            inventory._schema(db)
            db.execute("BEGIN IMMEDIATE")
            for code, cloud_path in identities.items():
                if not current():
                    raise ScopeError("Deletion cancelled")
                url = origin + sign_path(inventory.key, inventory.route, "115",
                                         inventory.provider.playback_binding, code,
                                         iso=PurePosixPath(cloud_path).suffix.lower() == ".iso")
                paths = organizer.index.get(organizer.identity(url), [])
                ref = inventory._reference(url)
                row = db.execute("SELECT local_path,cloud_path FROM cs_episode_inventory "
                                 "WHERE scope=? AND ref=?", (inventory.scope, ref)).fetchone()
                if len(paths) != 1 or row != ("/".join(paths[0]), cloud_path):
                    skipped += 1
                    continue
                parts = paths[0]
                with directory_fd(inventory.root, parts[:-1]) as fd:
                    snap = _read(fd, parts[-1])
                    if (not snap or _signed_id(snap[1], inventory.key, origin, inventory.route, "115",
                                               inventory.provider.playback_binding) != code):
                        skipped += 1
                        continue
                    name_ref = digest(snap[1].decode().strip())
                    name_row = db.execute("SELECT cloud_path FROM names WHERE ref=?", (name_ref,)).fetchone()
                    if name_row != (cloud_path,) or not current() or _read(fd, parts[-1]) != snap:
                        skipped += 1
                        continue
                    os.unlink(parts[-1], dir_fd=fd)
                    removed += 1
                progress.file("deleted", parts)
                db.execute("DELETE FROM names WHERE ref=?", (name_ref,))
                db.execute("DELETE FROM cs_episode_alias WHERE scope=? AND ref=?", (inventory.scope, ref))
                db.execute("DELETE FROM cs_episode_inventory WHERE scope=? AND ref=?", (inventory.scope, ref))
                for depth in range(3, len(parts)):
                    parent = parts[:depth]
                    if parent in organizer.directory_ids and not any(p.startswith(".") for p in parent):
                        folders[parent] = organizer.directory_ids[parent]
            if skipped:
                db.execute("UPDATE cs_episode_snapshot SET complete=0 WHERE scope=?", (inventory.scope,))
        if removed:
            progress.emit(95, f"媒体名称索引、集数索引各移除 {removed} 条", force=True)
        if cleanup and folders:
            with directory_fd(inventory.root) as fd:
                _prune_empty(fd, folders, current, progress.file, {"directories_removed": 0})
    except Exception:
        inventory.invalidate()
        raise
    finally:
        if removed and current():
            progress.emit(98, "Emby " + refresh(True), force=True)
    return removed, skipped
