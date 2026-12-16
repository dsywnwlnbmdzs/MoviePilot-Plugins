"""接收 MP 文件管理器事件。删除前同步取证，成功后的本地处理复用插件串行队列。"""
from __future__ import annotations

import copy
from secrets import token_hex
from threading import Lock
from time import monotonic, time

from app.log import logger

from ..api.media_view import episode_inventory, save_names
from ..cloud import CloudDriveCapability
from ...drive.p115.native_open import storage_account
from ...utils.account_strm import binding, enabled, playback_origin, ScopeError
from ...utils.filemanager_sync import (capture_delete, confirm_deleted, deletion_target,
                                      reconcile, remove_confirmed, selected, targets)
from ...utils.scan_lifecycle import ScanLog, ScanProgress
from ...utils.scoped_inbox import root_path
from ...utils.strm import StrmGenerator
from .inbox import refresh_scanned_emby
from .runtime import sync_lock

_pending_lock = Lock()


def receive(owner, data, *, before=False):
    """先按路径分段过滤，目录外的事件不会访问网盘、索引或本地文件。"""
    config = owner._applied_config or {}
    if not (owner._enabled and enabled() and selected(config, data)):
        return
    try:
        if not config.get("p115_media_path") or config["p115_media_path"] == "/":
            return
        cloud = root_path(config["p115_media_path"])
        extensions = config.get("video_extensions") or [".mkv", ".mp4", ".avi", ".iso"]
        if isinstance(extensions, str):
            extensions = extensions.split(",")
        extensions = [ext.strip().lower() for ext in extensions]
        target = None
        if data.get("operation") == "delete":
            target = deletion_target(data, cloud, extensions)
            if not target:
                return
        elif before or data.get("operation") != "rename" or not any(targets(data, cloud, extensions)):
            return
        stop = owner._stop_event
        if stop is None or stop.is_set():
            return
        if before:
            _run(owner, data, config, stop, extensions, target, True)
        else:
            owner._sync_operation_executor.submit(_run, owner, copy.deepcopy(data), config,
                                                  stop, extensions, target, False)
    except Exception as error:
        logger.warning(f"【文件管理联动】跳过本次操作，配置或事件无效 {type(error).__name__}")


def _run(owner, data, config, stop, extensions, target, before):
    """保持与分盘扫描和暂存整理相同的锁顺序。"""
    try:
        if before:
            _process(owner, data, config, stop, extensions, target, True)
            return
        while not stop.is_set():
            if sync_lock.acquire(timeout=0.5):
                try:
                    with owner._scoped_scan_lock:
                        _logged(owner, data, config, stop, extensions, target)
                finally:
                    sync_lock.release()
                return
    except Exception as error:
        logger.warning(f"【文件管理联动】未完成，请检查账号、目录及索引后复核 STRM "
                       f"({type(error).__name__})")


def _logged(owner, data, config, stop, extensions, target):
    """在扫描锁内发布最新任务，失败和跳过也有可追溯的结果。"""
    started = time()
    mode = "delete" if target else "rename"
    title = "文件管理删除" if target else "文件管理改名"
    archive = ScanLog(owner.get_data_path(), mode)
    progress = ScanProgress(archive=archive)
    progress.emit(0, title + " · 115", force=True)
    snapshot = dict(mode=mode, started_at=started, status="running", drives={},
                    events=progress.events, **archive.status())
    owner._scoped_scan_runtime = snapshot
    try:
        status, summary = _process(owner, data, config, stop, extensions, target, False, progress) or (
            "partial", "任务中止或没有匹配的媒体")
    except Exception as error:
        status, summary = "failed", f"同步未完成，请复核账号、目录和索引（{type(error).__name__}）"
    progress.emit(100, summary, force=True)
    archive.close()
    finished = time()
    public = dict(snapshot, status=status, finished_at=finished, elapsed_ms=int((finished-started)*1000),
                  events=progress.events, dropped=progress.dropped, **archive.status())
    owner._scoped_scan_runtime = public
    log = logger.info if status == "complete" else logger.warning
    log(f"【文件管理联动】{title} · 115 · {summary}")
    try:
        owner.save_data("scoped_strm_last_scan", public)
    except Exception as error:
        logger.warning(f"【文件管理联动】保存状态失败 {type(error).__name__}")


def _process(owner, data, config, stop, extensions, target, before, progress=None):
    registry, key = owner._cloud_drive_registry, owner._scoped_strm_key
    provider = registry.get("115")
    tag = provider.playback_binding
    listener = owner._strm_proxy_server

    def current():
        return (owner._enabled and owner._stop_event is stop and not stop.is_set()
                and owner._applied_config is config and config.get("strm_filemanager_sync_enabled") is True
                and listener and listener.running and owner._strm_proxy_server is listener
                and key and owner._scoped_strm_key == key and owner._cloud_drive_registry is registry
                and registry.get("115") is provider and tag and provider.playback_binding == tag)

    if not current():
        raise ScopeError("Inactive configuration")
    identities = None
    if target and not before:
        ticket = data.get("observations", {}).get("CloudSubscribe")
        with _pending_lock:
            entry = owner.__dict__.get("_filemanager_pending", {}).pop(ticket, None)
        if (not entry or entry[0] < monotonic() or entry[1] is not config
                or entry[2:5] != (tag, data["storage"], target)):
            return "partial", "删除前未确认身份或配置已变更，保留本地 STRM"
        identities = entry[5]
    if binding(key, "115", storage_account(data["storage"])) != tag:
        logger.warning("【文件管理联动】MP 与插件的 115 账号不一致，已跳过")
        return "partial", "115 账号不一致，已跳过"
    reader = provider.require(CloudDriveCapability.DIRECTORY_READ)
    reference = provider.require(CloudDriveCapability.PLAYBACK_REFERENCE)
    if before:
        identities = capture_delete(target, reader, reference, extensions, current)
        if not current():
            return
        ticket = token_hex(16)
        with _pending_lock:
            pending = owner.__dict__.setdefault("_filemanager_pending", {})
            for expired in [k for k, v in pending.items() if v[0] < monotonic()]:
                pending.pop(expired)
            if len(pending) >= 128 or sum(len(v[5]) for v in pending.values()) + len(identities) > 100000:
                raise ScopeError("Too many pending deletions")
            pending[ticket] = (monotonic() + 900, config, tag, data["storage"], target, identities)
        data["observations"]["CloudSubscribe"] = ticket
        return
    if target and (not identities or not confirm_deleted(reader, target)):
        return "partial", "无匹配媒体或删除结果无法确认，保留本地 STRM"
    root, cloud = config.get("local_resource_path"), config["p115_media_path"]
    origin = playback_origin(config.get("strm_base_url"), int(config.get("strm_proxy_port") or 9527))
    route = StrmGenerator.proxy_route_segment(config.get("strm_proxy_route", ""))
    if not current():
        return
    directory = owner.get_data_path()
    inventory = episode_inventory(directory, root, provider, key, route, cloud, create=True, extensions=extensions)
    def refresh(changed):
        state = refresh_scanned_emby(owner, changed)
        message = {"requested": "已请求刷新", "disabled": "未启用刷新", "unchanged": "无需刷新",
                   "not_configured": "未配置服务器", "retry_pending": "请求失败，等待重试"}.get(state, "状态未知")
        logger.info(f"【文件管理联动】Emby {message}")
        return message

    common = dict(inventory=inventory, current=current, origin=origin, progress=progress,
                  refresh=refresh, cleanup=config.get("scoped_strm_cleanup_enabled") is True)
    if target:
        removed, skipped = remove_confirmed(identities=identities, **common)
        return ("partial" if skipped else "complete"), f"本地 STRM 删除 {removed}，跳过 {skipped}"
    result = reconcile(event=data, cloud=cloud, extensions=extensions, root=root,
                       provider=provider, reader=reader, reference=reference, key=key, route=route,
                       save_names=lambda names: save_names(directory, names), **common)
    if result is None:
        return None
    summary = (f"STRM 改名或更新 {result.updated}，新增 {result.created}，"
               f"保留 {result.unchanged}，冲突 {result.conflicts}，无效 {result.invalid}")
    return ("partial" if result.conflicts or result.invalid else "complete"), summary
