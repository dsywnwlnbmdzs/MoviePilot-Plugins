"""Opt-in inbox intake for the verified 115/Quark account roots."""
from __future__ import annotations

from copy import deepcopy
import ipaddress
from math import ceil
import re
import time
from urllib.parse import urlsplit
from pathlib import Path, PurePosixPath

from app.core.metainfo import MetaInfo
from app.db import SessionFactory
from app.db.subscribe_oper import SubscribeOper
from app.log import logger
from app.schemas.types import MediaType

from .runtime import sync_lock
from ..cloud import CloudDriveCapability
from ..media import recognize_media, tmdb_id_of
from ..api.media_view import save_names, episode_inventory
from ...utils.account_strm import DRIVE_NAMES, account_root, enabled, sign_path, playback_origin
from ...utils.smart_strm import write_managed, output_name
from .strm_naming import english_title
from .inbox_naming import InboxNamer
from ...utils.bt_naming import NamingRejected
from ...utils.scan_lifecycle import InboxProgress
from ...utils.smart_strm import MediaName
from ...utils.scoped_inbox import (InboxRejected, discover, exact_title, move_verified, title_key,
                                  observe, offline_clear, roots, root_path, safe_name, inbox_interval,
                                  cleanup_empty_parents, retry_delay, STABLE_SECONDS, inspect_target, repair_target)
from ...utils.strm import StrmGenerator


def positive(value):
    try:
        value = int(value or 0)
        return value if value > 0 else None
    except (TypeError, ValueError):
        return None


class IdentityMismatch(NamingRejected):
    def __init__(self, code, supplied, canonical):
        super().__init__(code)
        def display(value):
            text = str(value or "未知")
            if any(c in text for c in "/\\?&=#") or not text.isprintable():
                return "无法显示"
            return text[:96]
        self.comparison = f"AI「{display(supplied)}」，TMDB「{display(canonical)}」"


def verified_titles(info):
    """MP projects TMDB alternative titles and localized translations into names."""
    names = [getattr(info, key, None) for key in ("title", "original_title", "en_title")]
    raw = getattr(info, "tmdb_info", None) or {}
    for aliases in (getattr(info, "names", None), raw.get("names") if isinstance(raw, dict) else None):
        if isinstance(aliases, (tuple, list, set)):
            names.extend(v for v in aliases if isinstance(v, str))
    return names


def verified_movie_year(info, year, source, identity):
    """Allow an adjacent release year only with independent title and dated release evidence."""
    canonical = str(getattr(info, "year", "") or "").strip()
    if not (re.fullmatch(r"[0-9]{4}", canonical) and re.fullmatch(r"[0-9]{4}", year)
            and abs(int(canonical) - int(year)) == 1):
        return False
    if not re.search(r"(?<![0-9])" + year + r"(?![0-9pPiI])", source):
        return False
    original = getattr(info, "original_title", None)
    if not original or not exact_title(identity["original_title"], [original]):
        return False
    # A number alone can also be a resolution or release number.
    stem = title_key(PurePosixPath(source).stem)
    if title_key(original) not in stem:
        return False
    if title_key(original).isdigit() and not (
            exact_title(identity["title"], [info.title]) and title_key(info.title) in stem
            and not title_key(info.title).isdigit()):
        return False
    releases = getattr(info, "release_dates", None) or []
    dates = [v.get("date") for v in releases if isinstance(v, dict)]
    raw = getattr(info, "tmdb_info", None)
    details = raw.get("release_dates") if isinstance(raw, dict) else None
    if isinstance(details, dict):
        for region in details.get("results") or []:
            if isinstance(region, dict):
                dates.extend(v.get("release_date") for v in region.get("release_dates") or [] if isinstance(v, dict))
    return any(re.match(year + r"-[01][0-9]-[0-3][0-9](?:T|$)", str(date)) for date in dates)


def media_target(owner, handler, candidate, subscriptions, identity, series_cache):
    """Recognize through MP, never invent a media identity or episode."""
    name = candidate.item.name
    tmdb_match = re.search(r"(?i)(?:\{|\[)tmdb(?:id)?[-:= ]+(\d+)(?:\}|\])", name)
    explicit_id = int(tmdb_match.group(1)) if tmdb_match else None
    ai_type = MediaType.TV if identity["media_type"] in {"tv", "anime"} else MediaType.MOVIE
    ai_season, ai_episode = identity["season"], identity["episode"]
    if ai_type == MediaType.TV and (ai_season is None or ai_episode is None):
        raise NamingRejected("ai_episode_unverified")
    if ai_type == MediaType.MOVIE and (ai_season is not None or ai_episode is not None):
        raise NamingRejected("ai_movie_has_episode")
    # MP v3 reads and updates the native source/ID pair during recognition.
    # Parse only the extracted title so numeric release prefixes cannot supply episodes.
    ai_meta = MetaInfo(identity["title"])
    ai_meta.type = ai_type
    ai_meta.cn_name = identity["title"]
    ai_meta.en_name = identity["original_title"]
    ai_meta.year = identity["year"]
    ai_meta.begin_season = ai_meta.end_season = ai_season
    ai_meta.begin_episode = ai_meta.end_episode = ai_episode
    series_key = (identity["title"], identity["original_title"], identity["year"],
                  identity["media_type"], ai_season, explicit_id)
    if ai_type == MediaType.TV and series_key in series_cache:
        info = deepcopy(series_cache[series_key])
    else:
        info = recognize_media(owner.chain, meta=ai_meta, mtype=ai_type, cache=True)
    if not info or not tmdb_id_of(info) or info.type != ai_type:
        raise NamingRejected("ai_identity_tmdb_unverified")
    if explicit_id and tmdb_id_of(info) != explicit_id:
        raise NamingRejected("ai_identity_id_mismatch")
    names = verified_titles(info)
    supplied = (identity["title"], identity["original_title"])
    if not any(exact_title(value, names) and title_key(value) in title_key(PurePosixPath(name).stem)
               for value in supplied):
        raise IdentityMismatch("ai_identity_title_mismatch", identity["original_title"],
                               getattr(info, "original_title", None) or info.title)
    canonical_year = str(getattr(info, "year", "") or "").strip()
    year = identity["year"]
    if year != canonical_year and not (ai_type == MediaType.MOVIE
                                      and verified_movie_year(info, year, name, identity)):
        raise IdentityMismatch("ai_identity_year_mismatch", year, canonical_year)
    meta, episode, season = ai_meta, ai_episode, ai_season
    if info.type == MediaType.TV:
        if not episode or positive(getattr(meta, "end_episode", None)) not in (None, episode):
            return None
        # Never infer a season in a multi-season series.
        if season is None:
            available = getattr(info, "seasons", None)
            known = {positive(v) for v in available} - {None} if isinstance(available, dict) else set()
            if known != {1} and positive(getattr(info, "number_of_seasons", None)) != 1:
                return None
            season = 1
        if positive(getattr(meta, "end_season", None)) not in (None, season):
            return None
    elif episode or season:
        return None
    if ai_type == MediaType.TV and series_key not in series_cache:
        try:
            series_cache[series_key] = deepcopy(info)
        except Exception:
            pass  # Non-copyable MP objects are verified separately.
    matches = [sub for sub in subscriptions
               if tmdb_id_of(sub) == tmdb_id_of(info) and sub.type == info.type.value
               and (info.type != MediaType.TV or positive(sub.season) == season)]
    if len(matches) > 1:
        return None
    matched = matches[0] if matches else None
    if not matched and not explicit_id and not year and info.type == MediaType.MOVIE:
        # Film remakes with identical titles require year, explicit ID or a subscription.
        return None
    target = matched or handler.build_transient_media_target({
        "tmdb_id": tmdb_id_of(info), "title": info.title, "year": info.year,
        "media_type": "tv" if info.type == MediaType.TV else "movie",
        "season": season,
    }, episodes={episode} if episode else None)
    return info, target, matched, season, episode


def signed_reference(provider, reference, item, key, route, origin):
    if reference.proxy_identifier not in {"pickcode", "file_id"}:
        raise InboxRejected("Unsupported playback identifier")
    values = reference.reference_values(item)
    return origin + sign_path(key, route, provider.key, provider.playback_binding,
                              str(values.get(reference.proxy_identifier) or ""),
                              iso=PurePosixPath(item.name).suffix.lower() == ".iso")


def request_emby_refresh(host, token):
    """Use only the configured private Emby origin, never log its API key."""
    if not host.startswith(("http://", "https://")):
        host = "http://" + host
    try:
        parsed = urlsplit(host)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username or parsed.password or parsed.query or parsed.fragment
                or parsed.path not in {"", "/"} or not token):
            return False
        if parsed.hostname != "emby":
            address = ipaddress.IPv4Address(parsed.hostname)
            allowed = (ipaddress.ip_network("10.0.0.0/8"), ipaddress.ip_network("172.16.0.0/12"),
                       ipaddress.ip_network("192.168.0.0/16"))
            if not any(address in network for network in allowed):
                return False
        import httpx
        with httpx.Client(trust_env=False, follow_redirects=False, timeout=15.0) as client:
            response = client.post(host + "/emby/Library/Refresh", headers={"X-Emby-Token": token})
        return 200 <= response.status_code < 300
    except Exception:
        return False


def refresh_scanned_emby(owner, changed):
    """Request the configured Emby API once per changed batch; retry a failed request."""
    config = owner._applied_config or {}
    if not config.get("media_server_refresh_enabled"):
        return "disabled"
    if not (changed or getattr(owner, "_scoped_refresh_pending", False)):
        return "unchanged"
    owner._scoped_refresh_pending = True
    try:
        from ...handlers.notification.media_server import MediaServerHelper
        names = config.get("media_servers") or []
        if not isinstance(names, (tuple, list)) or not names:
            return "not_configured"
        services = MediaServerHelper().get_services(name_filters=list(names)) or {}
        emby = [s for name, s in services.items() if name in names and s.type == "emby"]
        if not emby:
            return "not_configured"
        results = []
        for service in emby:
            try:
                settings = service.config.config or {}
                host = str(settings.get("host") or getattr(service.instance, "_host", "") or "").strip().rstrip("/")
                token = str(settings.get("apikey") or getattr(service.instance, "_apikey", "") or "").strip()
                results.append(request_emby_refresh(host, token))
            except Exception:
                results.append(False)
        owner._scoped_refresh_pending = not all(results)
        return "requested" if all(results) else "retry_pending"
    except Exception as error:
        logger.warning(f"STRM media refresh failed: {type(error).__name__}")
        return "retry_pending"


# Space out provider mutations even when directory and media checks are cached.
MOVE_INTERVAL = 0.25


def native_pending(owner, handler):
    return bool(getattr(owner, "_sync_running", False)
                or getattr(owner, "_subscribe_search_pending", None)
                or getattr(owner, "_subscribe_search_active", None)
                or handler.get_pending_finalize_tasks()
                or (owner._cross_transfer_manager and owner._cross_transfer_manager.list(active_only=True)))


def run_inbox(owner):
    """Use the existing recognition, naming and provider adapters without changing the active drive."""
    config = owner._applied_config or {}
    if (not enabled() or not owner._enabled or config.get("auto_inbox_enabled") is not True
            or not config.get("organize_after_transfer") or not config.get("strm_generate_enabled")):
        return {"status": "disabled"}
    if not sync_lock.acquire(blocking=False):
        return {"status": "busy"}
    run_started = time.monotonic()
    scan_locked = False
    progress = None
    counts = {}
    created = 0
    refresh_needed = False
    notifications = []
    completed_targets = set()
    try:
        namer = InboxNamer(config.get("auto_inbox_ai_prompt"))
        scan_locked = owner._scoped_scan_lock.acquire(blocking=False)
        if not scan_locked:
            return {"status": "busy"}
        progress = InboxProgress(owner, counts)
        manager = owner._drive_manager
        handler = owner._sync_handler
        stop = owner._stop_event
        listener = owner._strm_proxy_server
        if not manager or not handler or stop is None or stop.is_set() or not listener or not listener.running:
            return progress.finish({"status": "unavailable", "drives": counts})
        # Do not compete with the native postprocessor or any active cross-disk transfer.
        if native_pending(owner, handler):
            return progress.finish({"status": "native_tasks_pending", "drives": counts})
        registry = manager.registry
        key = owner._scoped_strm_key
        local = Path(config.get("local_resource_path") or "")
        if not local.is_absolute() or ".." in local.parts or not local.is_dir() or local.is_symlink():
            return progress.finish({"status": "local_root_unavailable", "drives": counts})
        if not config.get("strm_proxy_enabled"):
            return progress.finish({"status": "listener_unavailable", "drives": counts})
        port = int(config.get("strm_proxy_port") or 0)
        origin = playback_origin(config.get("strm_base_url"), port)
        route = StrmGenerator.proxy_route_segment(config.get("strm_proxy_route", ""))
        extensions = config.get("video_extensions") or [".mkv", ".mp4", ".avi", ".iso"]
        if isinstance(extensions, str):
            extensions = extensions.split(",")
        extensions = {str(v).strip().lower() for v in extensions if str(v).strip().startswith(".")}
        # Observations are discarded on account, directory or configuration changes.
        state_key = (id(stop), id(registry), id(config))
        saved = getattr(owner, "_inbox_observations", None)
        observations = saved[1] if saved and saved[0] == state_key else {}
        owner._inbox_observations = (state_key, observations)
        with SessionFactory() as db:
            subscriptions = list(SubscribeOper(db=db).list("N,R") or [])
        for drive, prefix in (("115", "p115"), ("quark", "quark")):
            stats = counts[drive] = {"discovered": 0, "stable": 0, "moved": 0,
                                     "strm_created": 0, "strm_updated": 0, "review": 0,
                                     "unrecognized": 0, "ai_named": 0, "ai_deferred": 0, "waiting_stable": 0,
                                     "empty_dirs_removed": 0, "status": "running"}
            try:
                provider = registry.get(drive)
            except KeyError:
                stats["status"] = "not_connected"
                continue
            def current():
                try:
                    return (owner._enabled and owner._applied_config is config
                            and owner._stop_event is stop and not stop.is_set()
                            and owner._drive_manager is manager and manager.registry is registry
                            and registry.get(drive) is provider and bool(provider.playback_binding)
                            and owner._scoped_strm_key == key and owner._strm_proxy_server is listener
                            and listener.running)
                except KeyError:
                    return False
            try:
                inbox, media = roots(config.get(prefix + "_transfer_path"), config.get(prefix + "_media_path"))
                with manager._registration_lock:
                    if not current():
                        raise InboxRejected("Account changed")
                    reader = provider.require(CloudDriveCapability.DIRECTORY_READ)
                    mutation = provider.require(CloudDriveCapability.FILE_MUTATION)
                    reference = provider.require(CloudDriveCapability.PLAYBACK_REFERENCE)
                    if provider.supports(CloudDriveCapability.OFFLINE_TASKS):
                        offline = provider.require(CloudDriveCapability.OFFLINE_TASKS)
                        if not offline_clear(offline.get_offline_task_list_snapshot(force=True)):
                            observations.pop(drive, None)
                            stats["status"] = "offline_tasks_pending"
                            continue
                    candidates = discover(reader, inbox, extensions, current=current)
                stats["discovered"] = len(candidates)
                progress.message(f"{drive}：发现 {len(candidates)} 个媒体")
                scope = (provider.playback_binding, str(inbox), str(media), namer.prompt)
                old = observations.get(drive)
                interval = inbox_interval(config.get("auto_inbox_interval_minutes"))
                if not old or len(old) != 5 or old[0] != scope:
                    old = (scope, {}, set(), {}, {})
                retryable = old[2]
                now = time.monotonic()
                ready, observed = observe(candidates, old[1], now, retryable=retryable,
                                          max_gap_seconds=max(1800, interval * 120 + 60))
                retryable.intersection_update(observed)
                cache = {fp: value for fp, value in old[3].items() if fp in observed}
                failures = {fp: reason for fp, reason in old[4].items() if fp in observed}
                observations[drive] = (scope, observed, retryable, cache, failures)
                ready_keys = {c.fingerprint for c in ready}
                stats.update(queued=len(ready), ai_requests=0, ai_cache_hits=0, ai_retries=0, batches=0)
                stats["cooldown"] = 0
                stats["stable"] = sum(now - first >= STABLE_SECONDS for first, _, _ in observed.values())
                stats["waiting_stable"] = len(candidates) - stats["stable"]
                def source_parts(candidate):
                    return (DRIVE_NAMES[drive], "转存目录", *candidate.parent.relative_to(inbox).parts,
                            candidate.item.name)
                for candidate in candidates:
                    progress.file("found", source_parts(candidate))
                    if candidate.fingerprint not in ready_keys:
                        fp = candidate.fingerprint
                        first, _, attempted = observed[fp]
                        delay = retry_delay(fp, retryable)
                        if now - first < STABLE_SECONDS:
                            reason = "等待文件稳定，需两次扫描间隔至少 5 分钟"
                        else:
                            stats["cooldown"] += 1
                            remaining = ceil(delay - (now - attempted))
                            reason = f"冷却剩余约 {remaining} 秒，到期后随下一轮扫描重试"
                            if fp in failures:
                                reason = f"上次失败：{failures[fp]}；{reason}"
                        progress.file("waiting_stable", source_parts(candidate), reason=reason)
                series_cache = {}
                next_move = 0.0

                def available():
                    return current() and not native_pending(owner, handler)

                def batches():
                    # Yield one batch at a time so the previous batch has finished moving
                    # before spending tokens on more files. Never rescan the inbox here.
                    for selected in namer.batches(ready):
                        if not available():
                            return
                        if stats["batches"] and provider.supports(CloudDriveCapability.OFFLINE_TASKS):
                            with manager._registration_lock:
                                if not current() or not offline_clear(offline.get_offline_task_list_snapshot(force=True)):
                                    observations.pop(drive, None)
                                    progress.message(f"{drive}：离线任务状态变化，暂停整理")
                                    return
                        stats["batches"] += 1
                        progress.message(f"{drive}：第 {stats['batches']} 批，{len(selected)} 个文件，"
                                         f"剩余 {stats['queued']} 个（含本批）")
                        decisions = namer.prepare(selected, cache, available, stats,
                                                  lambda msg: progress.message(f"{drive}：{msg}"))
                        for candidate in selected:
                            yield candidate, decisions.get(candidate.fingerprint, "ai_unavailable")

                for candidate, identity in batches():
                    source = source_parts(candidate)
                    fp = candidate.fingerprint
                    previous = observed[fp]
                    if not available():
                        break
                    stats["queued"] -= 1
                    try:
                        # Anchor recognition retries to the scheduled pass, not the end of AI latency.
                        observed[fp] = (previous[0], previous[1], run_started)
                        stage = "身份核验"
                        retryable.add(fp)
                        progress.file("recognizing", source)
                        if isinstance(identity, str):
                            raise NamingRejected(identity)
                        identified = media_target(owner, handler, candidate, subscriptions, identity, series_cache)
                        if not identified:
                            cache.pop(fp, None)
                            stats["unrecognized"] += 1
                            failures[fp] = "媒体身份或订阅未匹配"
                            progress.file("deferred", source, reason=failures[fp] + "，下轮重试")
                            continue
                        stage = "生成目录和命名"
                        info, target, matched, season, episode = identified
                        from ...utils.cloud_routing import settings as cloud_route_settings
                        drive_routing = cloud_route_settings(config.get, drive)
                        route_kwargs = {}
                        if drive_routing is not None or isinstance(getattr(handler, "_cloud_routing", None), dict):
                            # The inbox scans both accounts, not necessarily the active subscription drive.
                            route_kwargs["routing_override"] = (drive_routing, reader, str(media))
                        target_dir, target_name = handler._platform_target(
                            str(media), target, info, candidate.item.name, season, episode, **route_kwargs)
                        target_dir = root_path(target_dir)
                        team = str(getattr(MetaInfo(candidate.item.name), "resource_team", "") or "")
                        # Retain a verified alternative edition title when it is present in the file
                        # and the canonical English title is not (e.g. a re-cut).
                        original = english_title(info)
                        alternate = identity["original_title"]
                        stem = title_key(PurePosixPath(candidate.item.name).stem)
                        if (info.type == MediaType.MOVIE and original and title_key(original) not in stem
                                and title_key(alternate) in stem and exact_title(alternate, verified_titles(info))
                                and re.search(r"[A-Za-z]", alternate) and alternate.isascii()):
                            original = next(v for v in verified_titles(info)
                                            if v and title_key(v) == title_key(alternate))
                        target_name, decision = namer.name(candidate.item.name, info, season, episode, team, identity, english=original)
                        cache[fp] = identity
                        stats["ai_named"] += int(decision == "ai_named")
                        genre = getattr(info, "genre_ids", None) or ()
                        known = MediaName(str(info.title), original, str(info.year),
                                          "tv" if episode else "movie", season, (episode,) if episode else (),
                                          any(str(x) == "16" for x in genre), (), team, str(tmdb_id_of(info)))
                        selected_recognizer = lambda _relative, _name, value=known: value
                        progress.file("ai_named" if decision == "ai_named" else "normalized",
                                      source, (DRIVE_NAMES[drive], *target_dir.relative_to(media).parts, target_name),
                                      reason=decision)
                        if not target_dir.is_relative_to(media) or not safe_name(target_name):
                            raise InboxRejected("Invalid platform target")
                        stage = "检查 STRM 目标"
                        account = account_root(local, drive, provider.playback_binding)
                        relative = target_dir.relative_to(media).parts
                        strm_path = account.joinpath(*relative, output_name(target_name))
                        parts = strm_path.relative_to(local).parts
                        expected = signed_reference(provider, reference, candidate.item, key, route, origin)

                        def lookup(code):
                            if drive == "115" and reference.proxy_identifier == "pickcode":
                                try:
                                    query = provider.require(CloudDriveCapability.FILE_QUERY)
                                    return query.inspect_pickcode(code)
                                except Exception:
                                    pass
                            return "unknown", None

                        def check_target(item):
                            nonlocal mode, payload
                            if signed_reference(provider, reference, item, key, route, origin) != expected:
                                raise InboxRejected("Source changed")
                            mode, payload = inspect_target(local, parts, expected, provider, key, route, item, lookup)

                        mode, payload = "new", None
                        delay = next_move - time.monotonic()
                        if delay > 0:
                            stop.wait(delay)
                        with manager._registration_lock:
                            if not available():
                                observed[fp] = previous
                                stats["queued"] += 1
                                break
                            next_move = time.monotonic() + MOVE_INTERVAL
                            stage = "网盘移库"
                            retryable.discard(fp)
                            observed[fp] = (previous[0], previous[1], time.monotonic())
                            moved = move_verified(reader, mutation, candidate, inbox, media,
                                                 target_dir, target_name, current, before_move=check_target)
                            cache.pop(fp, None)
                            failures.pop(fp, None)
                            stage = "写入 STRM"
                            stats["moved"] += 1
                            value = signed_reference(provider, reference, moved, key, route, origin)
                            name_observations = {}
                            inventory_rows = []
                            if mode != "new" and (moved.name != target_name or value != expected):
                                raise InboxRejected("Playback changed")
                            with repair_target(local, parts, mode, payload, current):
                                strm_path, outcome = write_managed(local, provider, key, route,
                                    relative, moved, value, current=current, recognize=selected_recognizer,
                                    cloud_root=str(media), record_metadata=name_observations.__setitem__,
                                    record_inventory=inventory_rows.append, preserve_source_name=True)
                                if mode == "stale" and outcome == "created":
                                    outcome = "updated"
                        progress.file("moved", source, (DRIVE_NAMES[drive], *relative, moved.name))
                        try:
                            removed_dirs = cleanup_empty_parents(
                                reader, mutation, candidate.parent, inbox, current
                            )
                            stats["empty_dirs_removed"] += len(removed_dirs)
                            for removed_dir in removed_dirs:
                                relative_removed = PurePosixPath(removed_dir).relative_to(inbox).parts
                                progress.file("directory_removed",
                                              (DRIVE_NAMES[drive], "转存目录", *relative_removed))
                        except Exception as cleanup_error:
                            logger.warning(
                                f"Empty inbox directory cleanup deferred: {drive} ({type(cleanup_error).__name__})"
                            )
                        if not strm_path or outcome not in {"created", "updated", "unchanged"}:
                            raise InboxRejected("STRM conflict after confirmed move")
                        progress.file(outcome, tuple(strm_path.relative_to(local).parts))
                        if mode != "new":
                            progress.message(f"{drive}：" + ("已核验并复用原 STRM" if mode == "reuse"
                                                            else "已重建失效 STRM，原件已隔离"))
                        if outcome in {"created", "updated"} or mode == "reuse":
                            stats["strm_created"] += int(outcome == "created")
                            stats["strm_updated"] += int(outcome == "updated")
                            created += 1
                            if config.get("media_server_refresh_enabled"):
                                notifications.append((strm_path, info, moved.name))
                        try:
                            save_names(owner.get_data_path(), name_observations)
                            episode_inventory(owner.get_data_path(), local, provider, key, route,
                                              str(media), create=True).save(inventory_rows)
                        except Exception:
                            stats["review"] += 1
                            progress.file("deferred", source, reason="index_update_failed")
                            try:
                                episode_inventory(owner.get_data_path(), local, provider, key, route,
                                                  str(media), create=True).invalidate()
                            except Exception:
                                pass  # Normal reconciliation rebuilds both indexes.
                        if moved.name != target_name:
                            stats["review"] += 1
                            progress.file("deferred", source, reason="rename_not_confirmed")
                        if matched and moved.name == target_name and current():
                            start = positive(getattr(matched, "start_episode", None)) or 1
                            total = positive(getattr(matched, "total_episode", None))
                            completion = (matched.id, episode or 1)
                            if completion not in completed_targets and (info.type == MediaType.MOVIE or (episode and total and start <= episode <= total)):
                                owner._subscribe_handler.check_and_finish_subscribe(
                                    matched, info, [episode or 1])
                                completed_targets.add(completion)
                    except NamingRejected as error:
                        cache.pop(fp, None)
                        retryable.add(fp)
                        stats["review"] += 1
                        stats["ai_deferred"] += 1
                        reason = {
                            "unverified_title": "缺少已核验的片名、原名或年份",
                            "ai_identity_id_mismatch": "文件标注的 TMDB ID 与识别结果不一致",
                            "invalid_ai_identity": "AI 返回缺项、重复编号或身份不完整",
                            "ai_episode_unverified": "AI 季集与文件名不符或未确认",
                            "ai_source_mismatch": "AI 片名与原文件不符",
                            "unsupported_ai_evidence": "AI 技术参数与文件不符",
                            "ai_identity_tmdb_unverified": "TMDB 未确认影片身份或类型",
                            "ai_identity_year_mismatch": "文件名、AI 或 TMDB 年份不一致",
                            "ai_identity_title_mismatch": "TMDB 片名不一致",
                            "ai_identity_unavailable": "AI 身份提取失败",
                            "ai_unavailable": "AI 服务暂不可用",
                        }.get(str(error), str(error))
                        if isinstance(error, IdentityMismatch):
                            reason += "，" + error.comparison
                        failures[fp] = reason
                        progress.file("deferred", source, reason=reason + "，下轮重试")
                    except Exception as error:
                        stats["review"] += 1
                        detail = {
                            "STRM destination exists": "同名 STRM 指向其他有效文件，保留双方",
                            "Duplicate content": "不同文件的 SHA1 和大小相同，保留双方，请检查重复副本",
                            "Unverified STRM": "STRM 签名、账号或路径无法核验，未覆盖",
                            "Unsafe STRM target": "STRM 目标不是可安全读取的普通文件",
                            "Incompatible STRM": "STRM 播放格式不一致",
                            "Unconfirmed STRM": "同名 STRM 指向其他文件，无法确认是否失效，未覆盖",
                            "Multiple STRM references": "同一文件已有多条 STRM，请复核",
                            "STRM changed": "STRM 已变化，停止写入",
                            "Playback changed": "移库后名称或播放标识变化，原 STRM 已保留",
                            "STRM conflict after confirmed move": "网盘移库已完成，STRM 写入冲突，请复核索引",
                            "Source changed": "网盘源文件已变化",
                            "Source rename conflict": "转存目录存在同名文件",
                            "Destination conflict": "网盘目标已有同名文件",
                            "Destination identity conflict": "网盘目标文件身份冲突",
                            "Move not confirmed; review required": "网盘未确认移动结果",
                            "Directory lookup incomplete": "无法确认网盘目录",
                            "Directory listing incomplete": "网盘文件列表不完整",
                            "Invalid platform target": "目标路径或文件名不合法",
                            "Unsafe target path": "网盘目标路径不安全",
                        }.get(str(error)) if isinstance(error, InboxRejected) else None
                        failures[fp] = f"{stage}：{detail or type(error).__name__}"
                        progress.file("deferred", source, reason=failures[fp])
                        logger.warning(f"Inbox item deferred: {drive} ({type(error).__name__})")
                interrupted = stats["queued"] and not available()
                if stats["queued"]:
                    reason = "优先处理订阅或跨盘任务" if interrupted and current() else "本轮暂停"
                    progress.message(f"{drive}：{reason}，剩余 {stats['queued']} 个文件留待下轮")
                review = stats["review"] + stats["unrecognized"]
                waiting = stats["waiting_stable"] + stats["cooldown"] + stats["queued"]
                stats["status"] = "review" if review else "partial" if waiting else "complete"
                progress.message(f"{drive}：AI 请求 {stats['ai_requests']} 次，其中拆批重试 {stats['ai_retries']} 次，"
                                 f"复用 {stats['ai_cache_hits']} 个文件")
                progress.message(f"{drive}：整理结束，等待稳定 {stats['waiting_stable']}，冷却 {stats['cooldown']}，"
                                 f"排队 {stats['queued']}，移库 {stats['moved']}，"
                                 f"清理空目录 {stats['empty_dirs_removed']}，待检查 {review}")
                if interrupted:
                    break
            except Exception as error:
                observations.pop(drive, None)
                stats["status"] = "review"
                progress.message(f"{drive}：目录整理待检查 ({type(error).__name__})")
                logger.warning(f"Inbox scan deferred: {drive} ({type(error).__name__})")
        # Queue all successful paths together through the native delayed batch notifier.
        for path, media_info, filename in notifications:
            if owner._applied_config is not config or stop.is_set():
                break
            try:
                if not handler._media_server_notifier.notify(path=path, mediainfo=media_info, file_name=filename):
                    refresh_needed = True
            except Exception:
                refresh_needed = True
        refresh = refresh_scanned_emby(owner, refresh_needed)
        if refresh == "unchanged" and created and config.get("media_server_refresh_enabled"):
            refresh = "targeted_notification_queued"
        progress.message("Emby 通知：" + refresh)
        logger.info(f"Inbox scan summary: {counts}; refresh={refresh}")
        status = "partial" if any(v.get("status") not in {"complete", "not_connected"} for v in counts.values()) else "complete"
        return progress.finish({"status": status, "drives": counts, "emby_refresh": refresh})
    except Exception as error:
        logger.warning(f"Inbox scan failed: {type(error).__name__}")
        result = {"status": "failed", "drives": counts, "error_type": type(error).__name__}
        return progress.finish(result) if progress else result
    finally:
        if progress:
            progress.archive.close()
        if scan_locked:
            owner._scoped_scan_lock.release()
        sync_lock.release()
