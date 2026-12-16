"""
网盘订阅助手插件
结合订阅功能，自动搜索网盘资源并同步缺失内容
"""
import copy
import datetime
from concurrent.futures import ThreadPoolExecutor
from threading import Event as ThreadEvent, Lock, RLock, Thread, local
from typing import Optional, Any, List, Dict, Tuple, Callable

import pytz
from app.api.endpoints.plugin import register_plugin_api
from app.core.config import settings
from app.core.event import Event, eventmanager
from app.log import logger
from app.plugins import _PluginBase
from app.schemas.types import ChainEventType, EventType, NotificationType
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from .core import (
    CloudDriveManager,
    CloudDriveProvider,
    CloudDriveRegistry,
    get_component,
    resolve_component,
)
from .core.api import (
    AccountApi,
    ConfigApi,
    CheckinApi,
    MoviePilotRegistration,
    HistoryApi,
    MediaLibraryApi,
    PageApi,
    QRCodeService,
    RuntimeApi,
    SearchApi,
    StrmProxyApi,
    StrmProxyServer,
    SyncApi,
)
from .core.hook import MessageRoutingHook, PluginEventHandler, SubscriptionSearchHook
from .core.services import (
    SubscriptionControlService,
    CheckinService,
    PlatformIntegrationService,
    SubscriptionScoringService,
    SyncExecutionService,
    SyncRuntimeService,
)
from .core.storage import CloudSubscribeDataStore
from .core.subscribe import AutoSubscribeService
from .drive.scanner import DriverRegistry
from .handlers import SearchHandler, SyncHandler, SubscribeHandler, WebhookHandler
from .search.scanner import SearchSourceRegistry
from .subscribe import (  # noqa: F401 - 导入即注册自动订阅渠道
    create_anilist_provider,
    create_bangumi_provider,
    create_douban_provider,
    create_maoyan_provider,
    create_mikan_provider,
    create_netflix_provider,
    create_tmdb_provider,
)
from .utils import configure_magnet_metadata_url
from .utils.cloudflare import (
    cf_solver_endpoint,
    cf_solver_key,
    close_cloudflare_solver,
    configure_cf_solver,
)
from .utils.file_parser import MediaFileParser
from .utils.http_client import build_proxy_url, validate_proxy_address

_COMPONENT_TYPES = (
    PageApi,
    AccountApi,
    SearchApi,
    ConfigApi,
    CheckinApi,
    SyncApi,
    RuntimeApi,
    MediaLibraryApi,
    StrmProxyApi,
    QRCodeService,
    HistoryApi,
    MessageRoutingHook,
    PluginEventHandler,
    MoviePilotRegistration,
    SyncRuntimeService,
    SyncExecutionService,
    SubscriptionScoringService,
    SubscriptionControlService,
    SubscriptionSearchHook,
    PlatformIntegrationService,
    CheckinService,
    AutoSubscribeService,
)


class CloudSubscribe(_PluginBase):
    """网盘订阅助手插件。"""

    # 插件名称
    plugin_name = "网盘订阅助手"
    # 插件描述
    plugin_desc = "整合网盘能力与多渠道资源搜索，自动查找并补充订阅缺失的影视内容。"
    # 插件图标
    plugin_icon = "https://raw.githubusercontent.com/odomu/MoviePilot-Plugins/main/icons/cloud.png"
    # 插件版本
    plugin_version = "1.7.24"
    # 插件作者
    plugin_author = "odomu"
    # 作者主页
    author_url = "https://github.com/odomu"
    # 插件配置项ID前缀
    plugin_config_prefix = "cloudsubscribe_"
    plugin_order = 21
    auth_level = 1

    # 私有变量
    _scheduler: Optional[BackgroundScheduler] = None
    _offline_scheduler: Optional[BackgroundScheduler] = None
    _offline_scheduler_lock: RLock = RLock()
    _scoped_scan_lock = Lock()
    _strm_naming_job_lock = Lock()
    _strm_naming_job = None
    _strm_naming_preview_config = None
    _offline_monitor_lock: RLock = RLock()
    # 配置属性
    _enabled: bool = False
    _show_sidebar_nav: bool = True
    _agent_enabled: bool = True
    _direct_transfer_enabled: bool = True
    _organize_after_transfer: bool = True
    _organize_subtitles: bool = True
    _subtitle_traditional_to_simplified: bool = False
    _anime_pack_preferred: bool = True
    _offline_timeout: int = 30
    _cron: str = "0 18-23 * * *"
    _auto_subscribe_enabled: bool = False
    _auto_subscribe_onlyonce: bool = False
    _auto_subscribe_cron: str = "0 8 * * *"
    _notify: bool = False
    _notification_type: NotificationType = NotificationType.Plugin
    _webhook_enabled: bool = False
    _webhook_url: str = ""
    _webhook_method: str = "POST"
    _webhook_timeout: int = 10
    _cloud_drive_key: str = "115"
    _resource_type_order: List[str] = ["115", "ed2k"]
    _magnet_metadata_url_template: str = "https://itorrents.org/torrent/{info_hash}.torrent"

    # 订阅过滤模式："exclude" 排除模式（处理除勾选外的全部订阅）/ "include" 指定模式（仅处理勾选的订阅）
    _subscribe_filter_mode: str = "exclude"
    _exclude_subscribes: List[int] = []
    _include_subscribes: List[int] = []
    # 搜索源优先级（按列表顺序），为空时使用已启用来源的默认顺序
    _search_source_order: List[str] = []
    _search_proxy: Any = ""
    _search_proxy_address: str = ""
    _search_proxy_username: str = ""
    _search_proxy_password: str = ""
    _search_cache_enabled: bool = True
    _search_cache_ttl_minutes: int = 30
    _search_concurrency: int = 2
    _search_source_timeout: int = 60
    _search_circuit_breaker_enabled: bool = True
    _search_circuit_breaker_threshold: int = 3
    _search_circuit_breaker_cooldown: int = 60
    _checkin_cron: str = "0 8 * * *"
    _checkin_auto_retry: bool = True
    _checkin_retry_count: int = 2

    # 是否屏蔽系统订阅（True=已屏蔽系统订阅，False=已恢复系统订阅）
    _block_system_subscribe: bool = False
    _takeover_new_subscribes: bool = False
    _platform_download_policy: str = "block"

    _transfer_task_batch_size: int = 50
    _cross_transfer_enabled: bool = False
    _cross_transfer_media_types: list = ["movie", "tv"]
    _cross_transfer_download_path: str = ""
    _cross_transfer_download_threads: int = 5
    _cross_transfer_max_concurrent: int = 2
    _subscription_concurrency: int = 2
    _batch_size: int = 20
    _batch_interval: float = 3
    _transfer_risk_cooldown: int = 1800
    _skip_other_season_dirs: bool = True
    _video_extensions: List[str] = [".mkv", ".mp4", ".avi", ".iso"]
    _subtitle_extensions: List[str] = [
        ".srt", ".ass", ".ssa", ".vtt", ".sub", ".sup", ".idx", ".smi", ".mks"
    ]

    # 洗版配置
    _upgrade_subscribe_ids: list = []
    _last_scored_ids_hash: str = ""  # 上次评分过的ids hash值，用于保存配置时防重复触发
    _self_heal_interval: int = 10
    _enable_cloud_upgrade: bool = False
    _enable_pt_upgrade: bool = False
    _upgrade_mode: str = "largest"
    _upgrade_size_threshold: int = 1024 ** 3  # 同评分洗版的最小文件差异（字节），默认 1GB
    _local_resource_path: str = ""
    _strm_generate_enabled: bool = True
    _strm_smart_naming_enabled: bool = False
    _nfo_scrape_enabled: bool = False
    _image_scrape_enabled: bool = False
    _strm_base_url: str = "http://172.17.0.1:9527"
    _strm_url_template: str = "{base_url}/d/{pickcode}?/{file_name}"
    _media_server_refresh_enabled: bool = False
    _media_servers: List[str] = []
    _media_server_path_mappings: str = ""
    _media_server_refresh_delay: int = 0
    _emby_mediainfo_enabled: bool = False
    _platform_media_sync_enabled: bool = False
    _strm_proxy_server: Optional[Any] = None
    _strm_proxy_status: Optional[Dict[str, Any]] = None
    _platform_delete_linkage_enabled: bool = True
    _platform_transfer_history_enabled: bool = False
    _timeout_enabled: bool = True
    _timeout_default_connect: float = 30
    _timeout_default_pool: float = 15
    _timeout_default_read: float = 60
    _timeout_default_write: float = 60
    _timeout_slow_connect: float = 30
    _timeout_slow_pool: float = 15
    _timeout_slow_read: float = 300
    _timeout_slow_write: float = 300
    # 屏蔽态时间段（block_system_subscribe=OFF 时生效）
    _block_start_time: str = "18:00"
    _block_end_time: str = "23:59"
    # 全局配置是否已应用（安装成功首次执行时才修改MP系统配置）
    _global_config_applied: bool = False

    # 运行时对象
    _cloud_drive_registry: Optional[CloudDriveRegistry] = None
    _cloud_drive: Optional[CloudDriveProvider] = None
    _drive_manager: Optional[CloudDriveManager] = None

    # 处理器
    _search_handler: Optional[SearchHandler] = None
    _subscribe_handler: Optional[SubscribeHandler] = None
    _sync_handler: Optional[SyncHandler] = None
    _webhook_handler: Optional[WebhookHandler] = None
    _subscribe_search_originals: Dict[str, Callable[..., Any]] = {}
    _subscribe_chain_originals: Dict[str, Callable[..., Any]] = {}
    _platform_search_originals: Dict[str, Callable[..., Any]] = {}
    _stop_event: Optional[ThreadEvent] = None
    _sync_running: bool = False
    _sync_status: str = "idle"
    _sync_task_text: str = "当前没有订阅处理任务"
    _sync_progress: int = 0
    _sync_context: Dict[str, Any] = {}
    _sync_run_started_at: float = 0
    _sync_last_finished_at: float = 0
    _sync_last_elapsed_ms: int = 0
    _sync_tasks: Dict[str, Dict[str, Any]] = {}
    _sync_tasks_lock: Optional[RLock] = None
    _runtime_revision: int = 0
    _history_revision: int = 0
    _runtime_revision_lock: Lock = Lock()
    _task_local: Optional[local] = None
    _pending_config: Optional[Dict[str, Any]] = None
    _applied_config: Dict[str, Any] = {}
    _pending_config_lock: RLock = RLock()
    _subscribe_search_queue_lock: Optional[RLock] = None
    _subscribe_search_pending: Dict[Optional[int], bool] = {}
    _subscribe_search_active: Dict[Optional[int], bool] = {}
    _subscribe_search_queue_shutdown: Optional[ThreadEvent] = None
    _subscribe_search_coordinator_running: bool = False
    _subscribe_search_queue_revision: int = 0
    _sync_operation_executor: Optional[ThreadPoolExecutor] = None

    @property
    def _p115_manager(self) -> Any:
        return self._drive_manager.get_client("115") if self._drive_manager else None

    @_p115_manager.setter
    def _p115_manager(self, value: Any) -> None:
        if self._drive_manager:
            self._drive_manager._clients["115"] = value

    def _get_data_store(self) -> CloudSubscribeDataStore:
        store = self.__dict__.get("_cloudsubscribe_data_store")
        if store is None:
            store = CloudSubscribeDataStore(self)
            self.__dict__["_cloudsubscribe_data_store"] = store
        return store

    def get_config(self, plugin_id: Optional[str] = None) -> Any:
        """读取配置，本插件固定使用独立库中的 plugin_config 单行记录。"""
        if plugin_id and plugin_id != self.__class__.__name__:
            return super().get_config(plugin_id=plugin_id)
        return self._get_data_store().load_config()

    def update_config(
            self, config: Dict[str, Any], plugin_id: Optional[str] = None
    ) -> Optional[bool]:
        """保存配置到独立库，不再写平台 plugininstance.config_data。"""
        if plugin_id and plugin_id != self.__class__.__name__:
            return super().update_config(config=config, plugin_id=plugin_id)
        self._get_data_store().save_config(config or {})
        return True

    def get_data(self, key: Optional[str] = None, plugin_id: Optional[str] = None) -> Any:
        """读取插件业务数据与可恢复运行状态，统一使用私有库。"""
        if key and CloudSubscribeDataStore.handles(key):
            return self._get_data_store().load(key)
        return None

    def save_data(
            self, key: str, value: Any, plugin_id: Optional[str] = None
    ) -> None:
        """保存插件数据到私有库，不再回退平台 PluginData。"""
        if CloudSubscribeDataStore.handles(key):
            self._get_data_store().save(key, value)
            return
        raise ValueError(f"未声明的数据键不能写入私有库：{key}")

    def _get_component(self, component_type):
        return get_component(self, component_type, "_plugin_components")

    def __getattr__(self, name):
        return resolve_component(self, _COMPONENT_TYPES, name, "_plugin_components")

    def get_state(self) -> bool:
        return self._get_component(MoviePilotRegistration).get_state()

    @staticmethod
    def get_render_mode() -> Tuple[str, str]:
        return MoviePilotRegistration.get_render_mode()

    def get_form(self) -> Tuple[Optional[List[dict]], Dict[str, Any]]:
        return self._get_component(MoviePilotRegistration).get_form()

    def get_page(self) -> Optional[List[dict]]:
        return self._get_component(MoviePilotRegistration).get_page()

    def get_api(self) -> List[Dict[str, Any]]:
        return self._get_component(MoviePilotRegistration).get_api()

    def get_command(self) -> List[Dict[str, Any]]:
        return self._get_component(MoviePilotRegistration).get_command()

    def get_service(self) -> List[Dict[str, Any]]:
        return self._get_component(MoviePilotRegistration).get_service()

    def get_dashboard_meta(self) -> List[Dict[str, str]]:
        return self._get_component(MoviePilotRegistration).get_dashboard_meta()

    def get_dashboard(self, key: str = "overview", **kwargs):
        return self._get_component(MoviePilotRegistration).get_dashboard(key, **kwargs)

    def get_sidebar_nav(self) -> List[Dict[str, Any]]:
        return self._get_component(MoviePilotRegistration).get_sidebar_nav()

    def get_actions(self) -> List[Dict[str, Any]]:
        return self._get_component(MoviePilotRegistration).get_actions()

    def get_agent_tools(self) -> List[type]:
        return self._get_component(MoviePilotRegistration).get_agent_tools()

    @eventmanager.register(EventType.SubscribeAdded)
    def on_subscribe_added(self, event: Event):
        return self._get_component(PluginEventHandler).on_subscribe_added(event)

    @eventmanager.register(EventType.SubscribeModified)
    def on_subscribe_modified(self, event: Event):
        return self._get_component(PluginEventHandler).on_subscribe_modified(event)

    @eventmanager.register(ChainEventType.ResourceDownload)
    def on_resource_download(self, event: Event):
        return self._get_component(PluginEventHandler).on_resource_download(event)

    if hasattr(EventType, "StorageChanged") and hasattr(ChainEventType, "StorageDeleting"):
        @eventmanager.register(ChainEventType.StorageDeleting)
        def on_storage_deleting(self, event: Event):
            """记录删除前的实际媒体身份，不修改网盘或本地文件。"""
            from .core.services.filemanager import receive
            receive(self, event.event_data, before=True)

        @eventmanager.register(EventType.StorageChanged)
        def on_storage_changed(self, event: Event):
            """只接收文件管理器确认成功的操作。"""
            from .core.services.filemanager import receive
            receive(self, event.event_data)

    @eventmanager.register(EventType.TransferComplete)
    def on_transfer_complete(self, event: Event):
        return self._get_component(PluginEventHandler).on_transfer_complete(event)

    @eventmanager.register(EventType.PluginAction)
    def on_plugin_action(self, event: Event):
        return self._get_component(PluginEventHandler).on_plugin_action(event)

    @eventmanager.register(EventType.MessageAction)
    def on_message_action(self, event: Event):
        return self._get_component(PluginEventHandler).on_message_action(event)

    @eventmanager.register(EventType.WebhookMessage)
    def on_media_server_webhook(self, event: Event):
        event_info = getattr(event, "event_data", None) if event else None
        event_name = str(getattr(event_info, "event", None) or (
            event_info.get("event") if isinstance(event_info, dict) else "") or "")
        channel = str(getattr(event_info, "channel", None) or (
            event_info.get("channel") if isinstance(event_info, dict) else "") or "")
        logger.info(
            f"收到平台媒体服务器 WebhookMessage 事件: channel={channel or '未知'}, event={event_name or '未知'}")
        return self._get_component(MediaLibraryApi).handle_platform_media_webhook(
            event_info
        )

    @staticmethod
    def _cron_is_valid(cron_expr: str) -> bool:
        """仅校验 cron 表达式是否合法,不再强制最小间隔"""
        cron_expr = (cron_expr or "").strip()
        if not cron_expr:
            return False
        try:
            tz = pytz.timezone(settings.TZ)
            CronTrigger.from_crontab(cron_expr, timezone=tz)
            return True
        except Exception:
            return False

    @staticmethod
    def _resolve_notification_type(value: Any) -> NotificationType:
        """将配置值解析为消息类型，无效值回退为插件消息。"""
        if isinstance(value, NotificationType):
            return value
        configured = str(value or NotificationType.Plugin.name).strip()
        if configured in NotificationType.__members__:
            return NotificationType[configured]
        for item in NotificationType:
            if item.value == configured:
                return item
        logger.warning(f"未知消息通知类型：{configured}，已回退为插件")
        return NotificationType.Plugin

    @staticmethod
    def _raise_file_limit(target: int = 65535) -> None:
        """把进程的软 nofile 上限抬到 target，避免容器内并发跨盘下载耗尽 socket 报 Errno 24。"""
        try:
            import resource

            soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
            if soft >= target:
                return
            new_soft = min(target, hard) if hard > 0 else target
            if new_soft > soft:
                resource.setrlimit(resource.RLIMIT_NOFILE, (new_soft, hard))
                logger.info(
                    f"已提升进程文件描述符上限：soft {soft} -> {new_soft}（hard={hard}）"
                )
        except Exception as error:
            logger.debug(f"调整文件描述符限制跳过（非 Linux 环境或无权限）：{error}")

    def init_plugin(self, config: dict = None):
        """宿主加载或重载插件时初始化完整运行环境。"""
        self._raise_file_limit()
        self._offline_monitor_lock = RLock()
        self._offline_scheduler_lock = RLock()
        # 初始化独立数据库并修复历史分组键。
        store = self._get_data_store()
        store.initialize()
        if not store.config_migrated():
            # 平台配置是升级前唯一在用的配置源，首次启动时整体迁入独立库并落标记。
            if config:
                store.save_config(dict(config))
            store.mark_config_migrated()
        stored_config = store.load_config()
        self._apply_plugin_config(stored_config, reset_runtime=True)

    def _apply_plugin_config(
            self, config: Optional[Dict[str, Any]], reset_runtime: bool = False
    ) -> None:
        """应用配置并重建相关服务；普通保存不重置同步任务状态。"""
        config = dict(config or {})
        original_config = dict(config)
        from .core.config import apply_local_media_defaults
        config = apply_local_media_defaults(config)
        # 丢弃已移除搜索渠道的历史配置，避免旧字段继续进入运行态或保存结果。
        removed_config_prefixes = ("but" + "ailing_",)
        config = {
            key: value
            for key, value in config.items()
            if not str(key).lower().startswith(removed_config_prefixes)
        }
        legacy_download_keys = (
            "block_platform_downloads", "takeover_platform_downloads"
        )
        if (
                "platform_download_policy" not in config
                and any(key in config for key in legacy_download_keys)
        ):
            config["platform_download_policy"] = (
                "cloud"
                if bool(config.get("takeover_platform_downloads", False))
                else "block"
                if bool(config.get("block_platform_downloads", True))
                else "allow"
            )
        for deprecated_key in (
                *legacy_download_keys, "unblock_start_time", "unblock_end_time"
        ):
            config.pop(deprecated_key, None)
        if "platform_download_policy" in config:
            policy = str(config.get("platform_download_policy") or "block").strip().lower()
            if policy not in {"allow", "block", "cloud"}:
                logger.warning(f"未知平台下载策略：{policy}，已回退为阻止平台下载")
                policy = "block"
            config["platform_download_policy"] = policy
        if config != original_config:
            # 宿主仅在真正失败时返回 False，None 表示库中已是该配置（无需更新）。
            if self.update_config(config) is False:
                logger.warning("订阅接管配置迁移持久化失败，本次运行仍使用迁移后配置")
            else:
                logger.info("插件配置已清理并迁移到当前格式")
        hot_keys = {
            "show_sidebar_nav",
            "agent_enabled",
            "direct_transfer_enabled",
            "notify",
            "notification_type",
            "webhook_enabled",
            "webhook_url",
            "webhook_method",
            "webhook_timeout",
            "media_server_refresh_enabled",
            "media_servers",
            "media_server_path_mappings",
            "media_server_refresh_delay",
            "emby_mediainfo_enabled",
            "platform_media_sync_enabled",
            "platform_delete_linkage_enabled",
            "scoped_strm_cleanup_enabled",
            "strm_filemanager_sync_enabled",
            "video_extensions",
            "subtitle_extensions",
        }
        changed_keys = set()
        if not reset_runtime and self._applied_config:
            changed_keys = {
                key for key in set(self._applied_config) | set(config)
                if self._applied_config.get(key) != config.get(key)
            }
            if not changed_keys:
                return
            if changed_keys <= hot_keys:
                self._show_sidebar_nav = bool(config.get("show_sidebar_nav", True))
                self._agent_enabled = bool(config.get("agent_enabled", True))
                self._direct_transfer_enabled = bool(
                    config.get("direct_transfer_enabled", True)
                )
                if "video_extensions" in changed_keys or "subtitle_extensions" in changed_keys:
                    video_exts, sub_exts = MediaFileParser.configure_extensions(
                        video_extensions=config.get("video_extensions"),
                        subtitle_extensions=config.get("subtitle_extensions"),
                    )
                    self._video_extensions = sorted(video_exts)
                    self._subtitle_extensions = sorted(sub_exts)
                self._apply_notification_config(config)
                self._get_component(MessageRoutingHook).install()
                self._applied_config = copy.deepcopy(config)
                from app.core.plugin import PluginManager
                PluginManager().clear_plugin_agent_tools_cache()
                logger.info("基础开关或扩展名/通知配置已热更新，网盘与搜索客户端保持运行")
                return
        self.stop_service(preserve_subscribe_queue=not reset_runtime)
        self._stop_event = ThreadEvent()
        if reset_runtime:
            self._sync_running = False
            self._sync_status = "idle"
            self._sync_task_text = "当前没有订阅处理任务"
            self._sync_progress = 0
            self._sync_context = {}
            self._sync_run_started_at = 0
            self._sync_last_finished_at = 0
            self._sync_last_elapsed_ms = 0
            self._sync_tasks_lock = RLock()
            self._task_local = local()
            self._sync_tasks = {}
            with self._runtime_revision_lock:
                self._runtime_revision = 0
                self._history_revision = 0
            with self._pending_config_lock:
                self._pending_config = None
            self._subscribe_search_queue_lock = RLock()
            self._subscribe_search_pending = {}
            self._subscribe_search_active = {}
            self._subscribe_search_recent = {}
            self._subscribe_search_queue_shutdown = ThreadEvent()
            self._subscribe_search_coordinator_running = False
            self._subscribe_search_queue_revision = 0
            self._sync_operation_executor = ThreadPoolExecutor(
                max_workers=1,
                thread_name_prefix="cloudsubscribe-sync-operation",
            )
            self._subscribe_search_originals = {}
            self._subscribe_chain_originals = {}
            self._platform_search_originals = {}
        else:
            if self._sync_tasks_lock is None:
                self._sync_tasks_lock = RLock()
            if self._task_local is None:
                self._task_local = local()
            if self._sync_operation_executor is None:
                self._sync_operation_executor = ThreadPoolExecutor(
                    max_workers=1,
                    thread_name_prefix="cloudsubscribe-sync-operation",
                )

        if config:
            for key, val in config.items():
                setattr(self, f"_{key}", val)
            self._apply_base_config(config)
            self._apply_notification_config(config)
            self._cloud_drive_key = str(config.get("cloud_drive", "115") or "115").strip().lower()
            self._apply_search_config(config)
            self._apply_sync_config(config)

        # 初始化客户端/handlers
        self._init_clients()
        self._init_handlers()
        if self._sync_handler:
            self._sync_handler.sync_platform_transfer_history()
        self._update_offline_monitor(
            len(self._sync_handler.get_pending_finalize_tasks())
            if self._sync_handler else 0
        )
        service_config_keys = {
            "enabled", "cron", "scheduled_subscribe_enabled", "auto_subscribe_enabled", "auto_subscribe_cron",
            "auto_subscribe_douban_enabled", "auto_subscribe_maoyan_enabled",
            "auto_subscribe_netflix_enabled", "auto_subscribe_mikan_enabled",
            "auto_subscribe_tmdb_enabled", "auto_subscribe_bangumi_enabled", "auto_subscribe_anilist_enabled",
            "checkin_cron", "checkin_auto_retry", "checkin_retry_count",
            "takeover_new_subscribes",
            "block_start_time", "block_end_time", "block_system_subscribe",
            "platform_download_policy", "block_platform_downloads",
            "takeover_platform_downloads",
            "p115_media_path", "quark_media_path", "cloud_drive",
            "scoped_strm_scan_enabled", "scoped_strm_scan_cron", "scoped_strm_scan_on_start",
            "strm_proxy_enabled", "strm_generate_enabled", "local_resource_path", "strm_base_url",
            "auto_inbox_enabled", "auto_inbox_interval_minutes", "auto_inbox_ai_naming",
            "auto_inbox_ai_prompt", "organize_after_transfer", "p115_transfer_path", "quark_transfer_path",
        }
        try:
            from .core.checkin_manager import get_checkin_definitions
            for defn in get_checkin_definitions().values():
                service_config_keys.add(f"{defn.key}_checkin_enabled")
                service_config_keys.add(f"{defn.key}_checkin_mode")
                if getattr(defn, "credential_keys", None):
                    service_config_keys.update(defn.credential_keys)
        except Exception as error:
            logger.debug(f"动态收集服务签到配置键异常: {error}")
        self._install_subscribe_search_takeover()
        self._get_component(MessageRoutingHook).install()

        action = "插件初始化" if reset_runtime else "插件配置已应用"
        self._applied_config = copy.deepcopy(config)
        from .utils.scan_lifecycle import StartupScanGate
        from .utils.scoped_reconcile import scan_policy
        if "_scoped_startup_gate" not in self.__dict__:
            self._scoped_startup_gate = StartupScanGate(
                datetime.datetime.now(tz=pytz.timezone(settings.TZ)),
                self._enabled and scan_policy(config)["scoped_strm_scan_on_start"] is True)
        else:
            self._scoped_startup_gate.scheduled(
                self._enabled and scan_policy(config)["scoped_strm_scan_on_start"] is True)
        self._sync_strm_proxy_server()
        # Local opt-in Emby front proxy (managed by the plugin lifecycle).
        try:
            from .core.api.emby_gateway import start_for
            self._emby_gateway_server = start_for(self)
        except Exception as error:
            self._emby_gateway_server = None
            logger.error(f"Emby gateway startup failed: {type(error).__name__}")
        # Schedule only after the new provider registry, config and listener are ready.
        if reset_runtime or changed_keys & service_config_keys:
            self._refresh_platform_services()
        from app.core.plugin import PluginManager
        PluginManager().clear_plugin_agent_tools_cache()
        logger.info(
            f"{action}：接管时段={self._block_start_time}~{self._block_end_time}, "
            f"平台下载策略={self._platform_download_policy}, "
            f"网盘洗版={'开启' if self._enable_cloud_upgrade else '关闭'}, "
            f"洗版模式={self._upgrade_mode}, "
            f"洗版范围={'指定订阅' if self._upgrade_subscribe_ids else '全部'}, "
            f"当前接管态={self._is_takeover_active()}")

        # 调度一次性任务。
        if self._auto_subscribe_onlyonce:
            self._scheduler = BackgroundScheduler(timezone=settings.TZ)
            logger.info("榜单自动订阅服务启动，立即运行一次")
            self._scheduler.add_job(
                func=self._run_auto_subscribe_once,
                trigger="date",
                run_date=(
                        datetime.datetime.now(tz=pytz.timezone(settings.TZ))
                        + datetime.timedelta(seconds=3)
                ),
            )
            self._auto_subscribe_onlyonce = False
            self._persist_config_values(auto_subscribe_onlyonce=False)
            if self._scheduler.get_jobs():
                self._scheduler.start()

    def _apply_notification_config(self, config: Dict[str, Any]) -> None:
        self._notify = bool(config.get("notify", False))
        self._notification_type = self._resolve_notification_type(
            config.get("notification_type")
        )
        from .utils.download_guard import enabled as hardened_downloads
        self._webhook_enabled = bool(config.get("webhook_enabled", False)) and not hardened_downloads()
        self._webhook_url = str(config.get("webhook_url", "") or "").strip()
        self._webhook_method = str(config.get("webhook_method", "POST") or "POST").upper()
        if self._webhook_method not in {"POST", "GET"}:
            self._webhook_method = "POST"
        self._webhook_timeout = max(
            1, min(int(config.get("webhook_timeout", 10) or 10), 120)
        )
        self._media_server_refresh_enabled = bool(
            config.get("media_server_refresh_enabled", False)
        )
        self._media_servers = list(config.get("media_servers", []) or [])
        self._media_server_path_mappings = str(
            config.get("media_server_path_mappings", "") or ""
        ).strip()
        self._media_server_refresh_delay = max(
            0, int(config.get("media_server_refresh_delay", 0) or 0)
        )
        self._emby_mediainfo_enabled = bool(
            config.get("emby_mediainfo_enabled", False)
        )
        self._platform_media_sync_enabled = bool(
            config.get("platform_media_sync_enabled", False)
        )
        from .utils.download_guard import enabled as hardened_downloads
        from .utils.account_strm import enabled as scoped_enabled
        self._platform_delete_linkage_enabled = (
            config.get("platform_delete_linkage_enabled", not scoped_enabled()) is True
            and (scoped_enabled() or not hardened_downloads())
        )
        if self._subscribe_handler:
            self._subscribe_handler._notify = self._notify
            self._subscribe_handler._notification_type = self._notification_type
        if self._sync_handler:
            self._sync_handler.update_notification_config(
                notify=self._notify,
                notification_type=self._notification_type,
                media_server_refresh_enabled=self._media_server_refresh_enabled,
                media_servers=self._media_servers,
                media_server_path_mappings=self._media_server_path_mappings,
                media_server_refresh_delay=self._media_server_refresh_delay,
                emby_mediainfo_enabled=self._emby_mediainfo_enabled,
            )
        self._webhook_handler = WebhookHandler(
            enabled=self._webhook_enabled,
            url=self._webhook_url,
            method=self._webhook_method,
            timeout=self._webhook_timeout,
        )

    def _apply_base_config(self, config: Dict[str, Any]) -> None:
        self._enabled = config.get("enabled", False)
        self._show_sidebar_nav = bool(config.get("show_sidebar_nav", True))
        self._agent_enabled = bool(config.get("agent_enabled", True))
        self._direct_transfer_enabled = bool(
            config.get("direct_transfer_enabled", True)
        )

        self._cron = (config.get("cron", self._cron) or "").strip()
        if self._cron and not self._cron_is_valid(self._cron):
            logger.warning(f"Cron 表达式无效：{self._cron}，已回退默认 0 18-23 * * *")
            self._cron = "0 18-23 * * *"

        self._auto_subscribe_enabled = bool(config.get("auto_subscribe_enabled", False))
        self._auto_subscribe_onlyonce = bool(config.get("auto_subscribe_onlyonce", False))
        self._auto_subscribe_cron = str(config.get("auto_subscribe_cron", "0 8 * * *") or "0 8 * * *").strip()

        self._subscribe_filter_mode = config.get("subscribe_filter_mode", "exclude") or "exclude"
        self._exclude_subscribes = config.get("exclude_subscribes", []) or []
        self._include_subscribes = config.get("include_subscribes", []) or []
        if self._subscribe_filter_mode == "include":
            logger.info(f"订阅过滤模式：指定模式，仅处理 {len(self._include_subscribes)} 个勾选订阅")

        self._checkin_cron = str(config.get("checkin_cron") or "0 8 * * *").strip()
        self._checkin_auto_retry = bool(config.get("checkin_auto_retry", True))
        self._checkin_retry_count = max(1, min(10, int(config.get("checkin_retry_count", 2) or 2)))

    def _apply_search_config(self, config: Dict[str, Any]) -> None:
        registered_sources = {d.id for d in SearchSourceRegistry.get_definitions()}
        raw_order = config.get("search_source_order", []) or []
        if isinstance(raw_order, str):
            raw_order = raw_order.split(",")
        self._search_source_order = list(dict.fromkeys(
            str(value).strip().lower()
            for value in raw_order
            if str(value).strip().lower() in registered_sources
        ))
        if self._search_source_order:
            logger.info(f"搜索资源优先级：{' > '.join(self._search_source_order)}")

        raw_search_proxy = str(config.get("search_proxy", "") or "").strip()
        self._search_proxy_username = str(config.get("search_proxy_username", "") or "").strip()
        self._search_proxy_password = str(config.get("search_proxy_password", "") or "")
        try:
            self._search_proxy_address = validate_proxy_address(raw_search_proxy)
            self._search_proxy = build_proxy_url(
                self._search_proxy_address,
                self._search_proxy_username,
                self._search_proxy_password,
            )
        except ValueError as error:
            logger.error(f"搜索渠道代理配置无效，本次使用直连：{error}")
            self._search_proxy_address = raw_search_proxy
            self._search_proxy = ""

        configured_cf_solver = str(config.get("cf_solver_url", "") or "").strip()
        configured_cf_solver_key = str(config.get("cf_solver_key", "") or "").strip()
        try:
            configure_cf_solver(configured_cf_solver, configured_cf_solver_key)
        except ValueError as error:
            logger.error(f"外部过盾服务地址无效，本次停用：{error}")
            configure_cf_solver("")
        if configured_cf_solver:
            logger.info(
                f"外部 Cloudflare 求解服务：{cf_solver_endpoint()}"
                f"（令牌={'已配置' if cf_solver_key() else '未配置'}）"
            )

        configured_resource_order = config.get("resource_type_order", ["115", "ed2k"])
        if not isinstance(configured_resource_order, list):
            configured_resource_order = [configured_resource_order]
        supported_resource_types = {d.id for d in DriverRegistry.get_definitions()} | {"ed2k", "magnet"}
        self._resource_type_order = list(dict.fromkeys(
            str(item).strip().lower()
            for item in configured_resource_order
            if str(item).strip().lower() in supported_resource_types
        ))
        # 目标网盘必须在优先级内：缺失则置顶，否则仍按旧网盘优先级取候选
        target_drive = str(config.get("cloud_drive", "") or "").strip().lower()
        if (
                target_drive
                and target_drive in supported_resource_types
                and target_drive not in self._resource_type_order
        ):
            self._resource_type_order.insert(0, target_drive)
        configured_metadata_url = str(config.get(
            "magnet_metadata_url_template",
            "https://itorrents.org/torrent/{info_hash}.torrent",
        ) or "").strip()
        self._magnet_metadata_url_template = configure_magnet_metadata_url(configured_metadata_url)
        if self._magnet_metadata_url_template != configured_metadata_url:
            logger.warning("Magnet元数据地址模板无效，已恢复默认iTorrents地址")

        self._search_cache_enabled = bool(config.get("search_cache_enabled", True))
        self._search_cache_ttl_minutes = max(1, min(int(config.get("search_cache_ttl_minutes", 30) or 30), 1440))
        self._search_concurrency = max(1, min(int(config.get("search_concurrency", 2) or 2), 5))
        self._search_source_timeout = max(5, min(int(config.get("search_source_timeout", 60) or 60), 120))
        self._search_circuit_breaker_enabled = bool(config.get("search_circuit_breaker_enabled", True))
        self._search_circuit_breaker_threshold = max(1, min(int(config.get("search_circuit_breaker_threshold", 3) or 3),
                                                            10))
        self._search_circuit_breaker_cooldown = max(10,
                                                    min(int(config.get("search_circuit_breaker_cooldown", 60) or 60),
                                                        600))

    def _apply_sync_config(self, config: Dict[str, Any]) -> None:
        self._transfer_task_batch_size = int(config.get("transfer_task_batch_size", 50) or 50)
        self._cross_transfer_enabled = bool(config.get("cross_transfer_enabled", False))
        raw_cross_types = config.get("cross_transfer_media_types", ["movie", "tv"])
        if isinstance(raw_cross_types, str):
            raw_cross_types = [value.strip().lower() for value in raw_cross_types.split(",")]
        self._cross_transfer_media_types = [
                                               value for value in (raw_cross_types or []) if value in {"movie", "tv"}
                                           ] or ["movie", "tv"]
        self._cross_transfer_download_path = str(config.get("cross_transfer_download_path", "") or "").strip()
        self._cross_transfer_download_threads = max(1,
                                                    min(int(config.get("cross_transfer_download_threads", 5) or 5), 10))
        self._cross_transfer_max_concurrent = max(1, min(int(config.get("cross_transfer_max_concurrent", 2) or 2), 10))

        self._subscription_concurrency = max(1, min(int(config.get("subscription_concurrency", 2) or 2), 5))
        self._batch_size = int(config.get("batch_size", 20) or 20)
        self._batch_interval = max(0, min(float(config.get("batch_interval", 3) or 0), 60))
        self._transfer_risk_cooldown = max(60, min(int(config.get("transfer_risk_cooldown", 1800) or 1800), 86400))
        self._skip_other_season_dirs = config.get("skip_other_season_dirs", True)
        configured_video_exts, configured_sub_exts = MediaFileParser.configure_extensions(
            video_extensions=config.get("video_extensions"),
            subtitle_extensions=config.get("subtitle_extensions"),
        )
        self._video_extensions = sorted(configured_video_exts)
        self._subtitle_extensions = sorted(configured_sub_exts)

        self._upgrade_subscribe_ids = config.get("upgrade_subscribe_ids", []) or []
        self._self_heal_interval = int(config.get("self_heal_interval", 10))
        self._enable_cloud_upgrade = bool(config.get("enable_cloud_upgrade", False))
        from .utils.download_guard import enabled as hardened_downloads
        self._enable_pt_upgrade = bool(config.get("enable_pt_upgrade", False)) and not hardened_downloads()
        self._upgrade_mode = str(config.get("upgrade_mode", "largest") or "largest").strip().lower()
        if self._upgrade_mode not in {"coexist", "replace", "largest", "smallest"}:
            self._upgrade_mode = "largest"
        raw_threshold_mb = config.get("upgrade_size_threshold", 1024)
        try:
            threshold_mb = float(raw_threshold_mb)
        except (TypeError, ValueError):
            threshold_mb = 1024.0
        self._upgrade_size_threshold = max(0, int(round(threshold_mb * 1024 ** 2)))
        self._local_resource_path = str(config.get("local_resource_path", "") or "").strip()

        self._organize_after_transfer = bool(config.get("organize_after_transfer", True))
        self._organize_subtitles = bool(config.get("organize_subtitles", True))
        self._subtitle_traditional_to_simplified = bool(config.get("subtitle_traditional_to_simplified", False))
        self._anime_pack_preferred = bool(config.get("anime_pack_preferred", True))
        self._offline_timeout = max(10, min(int(config.get("offline_timeout", 30) or 30), 1440))
        self._strm_generate_enabled = bool(config.get("strm_generate_enabled", True))
        self._strm_smart_naming_enabled = config.get("strm_smart_naming_enabled") is True
        self._nfo_scrape_enabled = bool(config.get("nfo_scrape_enabled", False))
        self._image_scrape_enabled = bool(config.get("image_scrape_enabled", False))
        self._strm_base_url = str(config.get("strm_base_url", "http://172.17.0.1:9527")).strip().rstrip("/")
        self._strm_url_template = str(config.get("strm_url_template", "{base_url}/d/{pickcode}?/{file_name}")).strip()

        self._timeout_enabled = bool(config.get("timeout_enabled", True))
        for key, default in (
                ("timeout_default_connect", 30),
                ("timeout_default_pool", 15),
                ("timeout_default_read", 60),
                ("timeout_default_write", 60),
                ("timeout_slow_connect", 30),
                ("timeout_slow_pool", 15),
                ("timeout_slow_read", 300),
                ("timeout_slow_write", 300),
        ):
            setattr(self, f"_{key}", max(0, float(config.get(key, default) or 0)))

        self._block_start_time = str(config.get("block_start_time", self._block_start_time) or self._block_start_time)
        self._block_end_time = str(config.get("block_end_time", self._block_end_time) or self._block_end_time)
        self._block_system_subscribe = bool(config.get("block_system_subscribe", False))
        self._takeover_new_subscribes = bool(config.get("takeover_new_subscribes", False))
        self._platform_download_policy = str(config.get("platform_download_policy", "block") or "block")

    def _p115_timeout_kwargs(self) -> Dict[str, Any]:
        """组装 p115client 的普通与慢操作超时参数，0 表示不限制。"""

        def timeout_values(prefix: str) -> Dict[str, float]:
            values = {}
            for name in ("connect", "pool", "read", "write"):
                value = float(getattr(self, f"_timeout_{prefix}_{name}", 0) or 0)
                if value > 0:
                    values[name] = value
            return values

        return {
            "timeout_enabled": self._timeout_enabled,
            "default_timeout": timeout_values("default"),
            "slow_timeout": timeout_values("slow"),
        }

    def _init_clients(self):
        """初始化驱动管理器与跨盘任务调度。"""
        self._cloud_drive = None
        self._cloud_drive_registry = CloudDriveRegistry()
        if self._search_proxy:
            logger.info("搜索渠道已启用统一请求代理")

        from .utils.account_strm import enabled as scoped_enabled, load_key
        self._scoped_strm_key = load_key(self.get_data_path()) if scoped_enabled() else None
        self._drive_manager = CloudDriveManager(self)
        self._drive_manager.initialize()
        self._cloud_drive_registry = self._drive_manager.registry
        self._cloud_drive = self._drive_manager.active_drive
        self._cross_transfer_manager = self._drive_manager.cross_transfer_manager

    def get_scoped_inbox_status(self) -> dict:
        current = self.__dict__.get("_scoped_inbox_runtime")
        if current:
            snapshot = copy.deepcopy(current)
            if snapshot.get("status") == "running" and snapshot.get("started_at"):
                import time
                snapshot["elapsed_ms"] = max(0, int((time.time() - snapshot["started_at"]) * 1000))
            return snapshot
        return self.get_data("scoped_inbox_last_run") or {"status": "never", "drives": {}}

    def run_scoped_inbox_scan(self) -> dict:
        """Discover stable files in the configured drive staging directories."""
        from .core.services.inbox import run_inbox
        return run_inbox(self)

    def api_strm_naming_status(self) -> dict:
        import time
        with self._strm_naming_job_lock:
            job = copy.deepcopy(self._strm_naming_job or {"status": "idle"})
        if job.get("status") == "running" and job.get("started_at"):
            job["elapsed_ms"] = max(0, int((time.time() - job["started_at"]) * 1000))
        return {"success": True, "data": job}

    def api_strm_naming_start(self, action: str = "preview") -> dict:
        """Authenticated, explicit inventory preview or local-only reconciliation."""
        if action not in {"preview", "apply"}:
            return {"success": False, "message": "未知整理操作"}
        from .utils.account_strm import enabled as scoped_enabled
        if not scoped_enabled() or not self._enabled or not self._strm_smart_naming_enabled:
            return {"success": False, "message": "请先保存并启用 STRM 智能命名"}
        with self._strm_naming_job_lock:
            old = self._strm_naming_job or {}
            if old.get("status") == "running":
                return {"success": False, "message": "存量整理任务正在运行"}
            if action == "apply" and (old.get("action") != "preview" or old.get("status") != "done"
                                      or self._strm_naming_preview_config is None
                                      or self._strm_naming_preview_config != self._applied_config
                                      or not any(v.get("naming") for v in old.get("result", {}).get("drives", {}).values())):
                return {"success": False, "message": "请先重新预览当前配置"}
            config = copy.deepcopy(self._applied_config)
            self._strm_naming_job = {"status": "running", "action": action}
            def run():
                try:
                    if config != self._applied_config:
                        result = {"status": "configuration_changed", "drives": {}}
                    else:
                        result = self.run_scoped_strm_scan(naming_mode=action, expected_config=config)
                except Exception as error:
                    logger.warning(f"STRM naming failed: {type(error).__name__}")
                    result = {"status": "failed", "drives": {}}
                with self._strm_naming_job_lock:
                    self._strm_naming_job = {"status": "done", "action": action, "result": result}
                    if action == "preview" and result.get("status") in {"complete", "partial"}:
                        self._strm_naming_preview_config = config
                    else:
                        self._strm_naming_preview_config = None
            Thread(target=run, name="cloudsubscribe-strm-naming", daemon=True).start()
            return {"success": True, "data": copy.deepcopy(self._strm_naming_job)}

    def run_scoped_startup_scan(self, progress_callback=None) -> dict:
        """Consume the startup ticket exactly once, even if services are rebuilt."""
        from .utils.scoped_reconcile import scan_policy
        gate = self.__dict__.get("_scoped_startup_gate")
        if not gate or not gate.claim(
                self._enabled and scan_policy(self._applied_config or {})["scoped_strm_scan_on_start"] is True):
            return {"status": "startup_skipped", "drives": {}}
        return self.run_scoped_strm_scan(progress_callback=progress_callback)

    def get_scoped_scan_status(self) -> dict:
        current = self.__dict__.get("_scoped_scan_runtime")
        if current:
            snapshot = copy.deepcopy(current)
            if snapshot.get("status") == "running" and snapshot.get("started_at"):
                import time
                snapshot["elapsed_ms"] = max(0, int((time.time() - snapshot["started_at"]) * 1000))
            return snapshot
        return self.get_data("scoped_strm_last_scan") or {"status": "never", "drives": {}}

    def run_scoped_strm_scan(self, naming_mode="normal", expected_config=None, progress_callback=None) -> dict:
        """Scan verified cloud roots and reconcile only local STRMs."""
        from .core.cloud import CloudDriveCapability
        import hmac
        import time
        from .utils.account_strm import enabled as scoped_enabled, DRIVE_NAMES, playback_origin, binding
        from .utils.scoped_scan import scan_account, scan_providers
        from .utils.scoped_reconcile import capture_cleanup_baseline, reconcile_local
        from .utils.scan_lifecycle import ScanLog, ScanProgress
        from .utils.smart_strm import Organizer
        from .core.services.strm_naming import Recognizer
        from .core.services.runtime import sync_lock
        from .core.api.media_view import save_names, episode_inventory
        from .utils.strm import StrmGenerator

        if not scoped_enabled() or not self._enabled:
            return {"status": "disabled", "drives": {}}
        stop_event = self._stop_event
        listener = getattr(self, "_strm_proxy_server", None)
        if stop_event is None or stop_event.is_set() or not listener or not listener.running:
            return {"status": "listener_unavailable", "drives": {}}
        if naming_mode not in {"normal", "preview", "apply"}:
            return {"status": "invalid", "drives": {}}
        if not sync_lock.acquire(blocking=False):
            return {"status": "busy", "drives": {}}
        if not self._scoped_scan_lock.acquire(blocking=False):
            sync_lock.release()
            return {"status": "busy", "drives": {}}
        results = {}
        started = time.time()
        archive = ScanLog(self.get_data_path(), naming_mode)
        tracker = ScanProgress(progress_callback, archive=archive)

        def status_drives():
            # Preview paths and naming examples belong only to the naming job.
            return {drive: {k: v for k, v in value.items() if k != "naming"}
                    for drive, value in results.items()}

        def publish(value, text, *, force=False, record=True, current_file=None):
            tracker.emit(value, text, force=force, record=record)
            snapshot = {
                "status": "running", "started_at": started,
                "elapsed_ms": int((time.time() - started) * 1000),
                "progress": value, "message": text, "drives": status_drives(),
                "events": tracker.events, "dropped": tracker.dropped, "current_file": current_file,
                **archive.status(),
            }
            if naming_mode == "normal":
                self._scoped_scan_runtime = snapshot
            else:
                with self._strm_naming_job_lock:
                    self._strm_naming_job.update(snapshot)

        def finish(result):
            tracker.emit(100, "STRM 扫描结束：" + result["status"], force=True)
            archive.close()
            result = dict(result, started_at=started, finished_at=time.time(),
                          elapsed_ms=int((time.time() - started) * 1000),
                          events=tracker.events, dropped=tracker.dropped, **archive.status())
            if naming_mode == "normal":
                public = dict(result, drives=status_drives())
                self._scoped_scan_runtime = copy.deepcopy(public)
                try:
                    self.save_data("scoped_strm_last_scan", public)
                except Exception as error:
                    logger.warning(f"STRM 扫描结果保存失败：{type(error).__name__}")
            return result

        try:
            publish(1, {"normal": "准备分盘扫描", "preview": "准备预览存量整理", "apply": "准备执行存量整理"}[naming_mode],
                    force=True)
            config = copy.deepcopy(self._applied_config or {})
            if expected_config is not None and config != expected_config:
                return finish({"status": "configuration_changed", "drives": {}})
            registry = self._cloud_drive_registry
            key = self._scoped_strm_key
            manager = self._drive_manager
            cleanup = naming_mode == "normal" and config.get("scoped_strm_cleanup_enabled") is True
            prune_moves = naming_mode == "apply" and config.get("scoped_strm_cleanup_enabled") is True
            smart = config.get("strm_smart_naming_enabled") is True
            if naming_mode != "normal" and not smart:
                return finish({"status": "disabled", "drives": {}})
            if naming_mode == "apply" and (
                    (self._sync_handler and self._sync_handler.get_pending_finalize_tasks())
                    or (self._cross_transfer_manager and self._cross_transfer_manager.list(active_only=True))):
                return finish({"status": "native_tasks_pending", "drives": {}})
            recognizer = Recognizer(self.chain) if smart else None
            if not config.get("strm_proxy_enabled") or not config.get("strm_generate_enabled", True):
                return finish({"status": "disabled", "drives": {}})
            port = int(config.get("strm_proxy_port", 0) or 0)
            origin = playback_origin(config.get("strm_base_url"), port)
            route = StrmGenerator.proxy_route_segment(config.get("strm_proxy_route", ""))
            local_root = config.get("local_resource_path") or ""
            if not local_root:
                return finish({"status": "missing_local_root", "drives": {}})
            extensions = config.get("video_extensions") or [".mkv", ".mp4", ".avi", ".iso"]
            if isinstance(extensions, str):
                extensions = [value.strip() for value in extensions.split(",")]
            roots = {"115": "p115_media_path", "quark": "quark_media_path"}
            providers = scan_providers(registry, DRIVE_NAMES)
            if not providers:
                return finish({"status": "no_drives", "drives": {}})
            for index, provider in enumerate(providers):
                drive = provider.key
                phase = 5 + int(85 * index / len(providers))
                publish(phase, f"{drive}：正在检查网盘账号及目录", force=True)
                if not provider.playback_binding:
                    results[drive] = {"status": "unverified_account"}
                    continue
                cloud_root = str(config.get(roots[drive]) or "").strip()
                if not cloud_root or cloud_root == "/":
                    results[drive] = {"status": "missing_explicit_media_root"}
                    continue

                def current(selected=provider, tag=provider.playback_binding):
                    try:
                        return (self._enabled and self._stop_event is stop_event
                                and not stop_event.is_set()
                                and self._strm_proxy_server is listener and listener.running
                                and self._cloud_drive_registry is registry
                                and self._scoped_strm_key == key
                                and registry.get(selected.key) is selected
                                and selected.playback_binding == tag
                                and self._applied_config == config)
                    except KeyError:
                        return False

                try:
                    names = {}
                    reader = provider.require(CloudDriveCapability.DIRECTORY_READ)
                    reference = provider.require(CloudDriveCapability.PLAYBACK_REFERENCE)
                    scan_started_ns = time.time_ns()
                    inventory = None
                    if naming_mode != "preview":
                        inventory = episode_inventory(self.get_data_path(), local_root, provider,
                                                      key, route, cloud_root, create=True,
                                                      extensions=extensions)
                        inventory.invalidate()

                    def on_scan_progress(summary):
                        results[drive] = dict(summary, status="running")
                        publish(phase, f"{drive}：已扫描 {summary['directories']} 个目录、"
                                f"{summary['files']} 个媒体；新增 {summary['created']}，"
                                f"保留 {summary['unchanged']}，读取失败 {summary['read_failed']}，"
                                f"冲突 {summary['conflicts']}", record=False)

                    def progress(done, total, path, partial):
                        results[drive] = dict(partial.summary(), status="running")
                        if naming_mode != "normal":
                            with self._strm_naming_job_lock:
                                self._strm_naming_job.update({"drive": drive, "phase": "naming",
                                                              "done": done, "total": total})
                        publish(phase + 1, f"{drive}：正在核对本地 STRM，{done}/{total}",
                                record=False, current_file="/".join(path))
                    if naming_mode != "normal":
                        with self._strm_naming_job_lock:
                            self._strm_naming_job.update({"drive": drive, "phase": "inventory", "done": 0, "total": 0})
                    organizer = Organizer(local_root, provider, key, route, recognize=recognizer,
                                          mode=naming_mode, cloud_root=cloud_root, progress=progress,
                                          file_event=tracker.file)
                    # Capture the eligible local files before the cloud scan,
                    # not after it. A missing/incomplete baseline disables cleanup.
                    if cleanup or prune_moves:
                        publish(phase, f"{drive}：记录清理前的本地 STRM", force=True)
                    cleanup_baseline = capture_cleanup_baseline(
                        root=local_root, provider=provider, key=key, origin=origin,
                        route=route, still_current=current,
                    ) if cleanup or prune_moves else None
                    publish(phase, f"{drive}：开始读取网盘目录", force=True)
                    result = scan_account(
                        reader=reader, reference=reference,
                        provider=provider, key=key, root=local_root, cloud_root=cloud_root,
                        origin=origin, route=route, extensions=extensions, still_current=current,
                        record_metadata=names.__setitem__, organizer=organizer, progress_callback=on_scan_progress,
                        cleanup_baseline=cleanup_baseline,
                    )
                    if naming_mode != "preview":
                        try:
                            save_names(self.get_data_path(), names)
                        except Exception as error:
                            logger.warning(f"STRM filename index update failed: {type(error).__name__}")
                    results[drive] = result.summary()
                    if inventory is not None and results[drive]["inventory_complete"] and current():
                        try:
                            inventory.save(organizer.inventory, complete=True, started_ns=scan_started_ns)
                            results[drive]["subscription_index"] = "ready"
                        except Exception as error:
                            results[drive]["subscription_index"] = "failed"
                            logger.warning(f"STRM 集数索引保存失败：{type(error).__name__}")
                    elif inventory is not None:
                        results[drive]["subscription_index"] = "scan_required"
                    if cleanup or (prune_moves and organizer.vacated_dirs):
                        publish(phase + 2, f"{drive}：比对本地 STRM 与本轮网盘清单", force=True)
                        report = {"status": "scan_incomplete", "quarantined": 0}
                        if result.cloud_complete and not (result.cancelled or result.limited or result.read_failed
                                                          or result.invalid) and current():
                            report = {"status": "native_tasks_pending", "quarantined": 0}
                            handler = self._sync_handler
                            cross = self._cross_transfer_manager
                            if (manager is not None and handler is not None
                                    and not handler.get_pending_finalize_tasks()
                                    and not (cross and cross.list(active_only=True))):
                                with manager._registration_lock:
                                    tag = provider.playback_binding

                                    def verify_account():
                                        try:
                                            account = provider.require(CloudDriveCapability.ACCOUNT)
                                            return (current() and self._drive_manager is manager
                                                    and manager.registry is registry
                                                    and hmac.compare_digest(binding(
                                                        key, drive, account.get_playback_account_id()), tag)
                                                    and current())
                                        except Exception:
                                            return False

                                    report = reconcile_local(
                                        reference=reference, provider=provider, key=key,
                                        root=local_root, cloud_root=cloud_root,
                                        root_identity=getattr(result, "_root_identity", None),
                                        inventory=getattr(result, "_cleanup_inventory", None),
                                        origin=origin, route=route,
                                        delete_confirmed=True, file_event=tracker.file,
                                        moved_dirs=organizer.vacated_dirs, directories_only=prune_moves,
                                        cleanup_baseline=cleanup_baseline, still_current=current,
                                        verify_account=verify_account)
                        results[drive]["cleanup"] = report
                        if report.get("deleted"):
                            publish(phase + 2, f"{drive}：已删除 {report['deleted']} 个失效 STRM", force=True)
                    if result.iso_legacy_removed:
                        publish(phase + 2, f"{drive}：已移除 {result.iso_legacy_removed} 个旧版 ISO 链接，"
                                "保留 .iso.strm", force=True)
                    publish(phase + 3, f"{drive}：已检查 {result.files} 个媒体，新增 {result.created}，"
                            f"更新 {result.updated}，保留 {result.unchanged}，冲突 {result.conflicts}，"
                            f"读取失败 {result.read_failed}", force=True, record=False)
                    # Detailed media paths are shown only in the administrator UI,
                    # not in routine diagnostic logs.
                    log_summary = {k: v for k, v in results[drive].items()
                                   if k not in {"naming", "conflict_details"}}
                    logger.info(f"分盘 STRM 扫描：{drive} {log_summary}")
                except Exception as error:
                    results[drive] = {"status": "failed", "error_type": type(error).__name__}
                    publish(phase + 3, f"{drive}：扫描失败（{type(error).__name__}）", force=True)
                    logger.warning(f"分盘 STRM 扫描失败：{drive} ({type(error).__name__})")
            complete = bool(results) and all(
                (value.get("complete") is True and value.get("cleanup", {}).get("status", "unchanged")
                 in {"unchanged", "quarantined", "deleted"} and
                 (naming_mode == "preview" or value.get("subscription_index") == "ready"))
                for value in results.values())
            # A completed normal scan should also recognize manually added episodes
            # in the active subscription account. Never run searches from this hook.
            if naming_mode == "normal":
                publish(92, "核对订阅完成情况", force=True)
            subscription_reconcile = "skipped"
            handler = self._sync_handler
            if naming_mode == "normal" and handler is not None and self._applied_config == config:
                active = getattr(getattr(handler, "_cloud_drive", None), "key", "")
                if results.get(active, {}).get("subscription_index") == "ready":
                    try:
                        if (not handler.get_pending_finalize_tasks()
                                and not (self._cross_transfer_manager and
                                         self._cross_transfer_manager.list(active_only=True))):
                            from app.db.subscribe_oper import SubscribeOper
                            subscription_reconcile = handler.guardian_check(SubscribeOper().list())
                    except Exception as error:
                        logger.warning(f"扫描后订阅核对失败：{type(error).__name__}")
                        subscription_reconcile = "failed"
            from .core.services.inbox import refresh_scanned_emby
            if naming_mode != "preview":
                publish(97, "检查是否需要刷新 Emby", force=True)
            refreshed = ("preview" if naming_mode == "preview" else
                         refresh_scanned_emby(self, any(value.get("created", 0) or value.get("updated", 0)
                                                       or (value.get("naming") or {}).get("renamed", 0)
                                                       or value.get("iso_legacy_removed", 0)
                                                       or value.get("cleanup", {}).get("directories_removed", 0)
                                                       or value.get("cleanup", {}).get("deleted", 0)
                                                       or value.get("cleanup", {}).get("quarantined", 0)
                                                       for value in results.values())))
            return finish({"status": "complete" if complete and any(value.get("complete") for value in results.values())
                           else "partial", "drives": results, "emby_refresh": refreshed,
                           "subscriptions_completed": subscription_reconcile})
        except Exception as error:
            logger.warning(f"分盘 STRM 扫描配置无效：{type(error).__name__}")
            return finish({"status": "failed", "drives": results, "error_type": type(error).__name__})
        finally:
            archive.close()
            self._scoped_scan_lock.release()
            try:
                self._apply_pending_config_if_idle()
            finally:
                sync_lock.release()

    def _sync_strm_proxy_server(self) -> None:
        """按配置启动/停止播放代理监听（端口 0 表示仅使用插件路由）。"""
        config = self._applied_config or {}
        target = 0
        if bool(config.get("strm_proxy_enabled", False)):
            try:
                target = max(0, min(int(config.get("strm_proxy_port", 0) or 0), 65535))
            except (TypeError, ValueError):
                target = 0
        server = getattr(self, "_strm_proxy_server", None)
        if server and server.running and server.port == target:
            server.rebind(self)
            self._strm_proxy_status = {"port": target, "running": True, "error": ""}
            return
        if server:
            server.stop()
            self._strm_proxy_server = None
        if not target:
            self._strm_proxy_status = {"port": 0, "running": False, "error": ""}
            return
        server = StrmProxyServer.acquire(self, target)
        self._strm_proxy_server = server
        running = bool(server and server.running)
        error = "" if running else (StrmProxyServer.last_error or f"端口 {target} 无法绑定")
        self._strm_proxy_status = {"port": target, "running": running, "error": error}
        if not running:
            logger.warning(
                f"STRM 播放代理未生效：端口 {target} 不可用（{error}）；"
                "配置已保存，STRM 仍按模板生成，但代理短链不会被处理"
            )

    def _stop_strm_proxy_server(self) -> None:
        """停止播放代理监听。"""
        server = getattr(self, "_strm_proxy_server", None)
        if server:
            server.stop()
            self._strm_proxy_server = None
        self._strm_proxy_status = {"port": 0, "running": False, "error": ""}

    def register_provider(self, key: str) -> bool:
        """根据网盘标识动态注册驱动。"""
        if self._drive_manager:
            return self._drive_manager.register_provider(key)
        return False

    def _init_subscribe_handler(self):
        self._subscribe_handler = SubscribeHandler(plugin=self)

    def _init_handlers(self):
        self._init_subscribe_handler()
        self._search_handler = SearchHandler(plugin=self)
        self._sync_handler = SyncHandler(plugin=self)

        self._webhook_handler = WebhookHandler(
            enabled=self._webhook_enabled,
            url=self._webhook_url,
            method=self._webhook_method,
            timeout=self._webhook_timeout,
        )

    def _on_file_finalized(
            self,
            transfer_details: List[Dict[str, Any]],
            total_count: int,
    ) -> None:
        """离线文件真正就绪后发送一次汇总 Webhook。"""
        if not self._webhook_handler:
            return
        self._webhook_handler.send_transfer_complete(
            transfer_details=transfer_details,
            total_count=total_count,
        )

    def _persist_config_values(self, **updates: Any) -> None:
        """基于当前完整配置更新少量运行时值，避免遗漏其他配置项。"""
        updates = {
            key: value
            for key, value in updates.items()
            if value is not None
        }
        if not updates:
            return
        config = copy.deepcopy(self.get_config() or self._applied_config or {})
        if all(config.get(key) == value for key, value in updates.items()):
            # 与库中配置一致时无需写库：宿主对“值未变化”的写入返回 None。
            self._applied_config = config
            return
        config.update(updates)
        try:
            # 宿主仅在真正失败时返回 False，None 表示值未变化、无需更新。
            if self.update_config(config) is False:
                logger.warning(f"插件运行时配置持久化失败：{', '.join(updates)}")
        except Exception as error:
            logger.warning(
                f"插件运行时配置持久化异常：{', '.join(updates)}：{error}"
            )
        self._applied_config = config

    def _run_auto_subscribe_once(self) -> None:
        try:
            self.run_auto_subscribe()
        except Exception as error:
            logger.error(f"榜单自动订阅立即执行失败：{error}")

    def stop_service(self, preserve_subscribe_queue: bool = False):
        """停止服务"""
        if self._stop_event:
            self._stop_event.set()
        gateway = getattr(self, "_emby_gateway_server", None)
        if gateway is not None:
            gateway.stop()
            self._emby_gateway_server = None
        self._stop_strm_proxy_server()
        if not preserve_subscribe_queue and self._subscribe_search_queue_lock is not None:
            self.cancel_pending_subscribe_searches(shutdown=True)
            executor = self._sync_operation_executor
            self._sync_operation_executor = None
            if executor:
                executor.shutdown(wait=False, cancel_futures=True)
        if self._sync_tasks_lock is not None:
            with self._sync_tasks_lock:
                for task in self._sync_tasks.values():
                    stop_event = task.get("stop_event")
                    if stop_event:
                        stop_event.set()
        self._restore_subscribe_search_takeover()
        try:
            components = self.__dict__.get("_plugin_components", {})
            message_hook = components.pop(MessageRoutingHook, None)
            if message_hook:
                message_hook.close()
        except Exception as error:
            logger.debug(f"恢复平台消息路由失败：{error}")
        try:
            components = self.__dict__.get("_plugin_components", {})
            search_api = components.get(SearchApi)
            if search_api:
                search_api.close()
        except Exception as error:
            logger.debug(f"关闭搜索测试连接失败：{error}")
        try:
            components = self.__dict__.get("_plugin_components", {})
            media_library_api = components.get(MediaLibraryApi)
            if media_library_api:
                media_library_api.close()
        except Exception as error:
            logger.debug(f"关闭媒体库 Webhook 同步调度器失败：{error}")
        try:
            if self._sync_handler:
                self._sync_handler.close()
        except Exception as error:
            logger.debug(f"关闭媒体服务器入库通知器失败：{error}")
        try:
            if self._search_handler:
                self._search_handler.close(release_cache=True)
        except Exception as error:
            logger.debug(f"关闭搜索客户端失败：{error}")
        try:
            if self._drive_manager:
                self._drive_manager.close()
                self._drive_manager = None
        except Exception as error:
            logger.debug(f"关闭网盘客户端失败：{error}")
        try:
            components = self.__dict__.get("_plugin_components", {})
            platform_service = components.pop(PlatformIntegrationService, None)
            if platform_service:
                platform_service.close()
        except Exception as error:
            logger.debug(f"关闭平台缓存失败：{error}")
        try:
            if self._scheduler:
                self._scheduler.remove_all_jobs()
                if self._scheduler.running:
                    # wait=True 会卡住热重载与优雅停机。
                    self._scheduler.shutdown(wait=False)
                self._scheduler = None
        except Exception:
            pass

        try:
            if self._offline_scheduler:
                self._offline_scheduler.remove_all_jobs()
                if self._offline_scheduler.running:
                    self._offline_scheduler.shutdown(wait=False)
                self._offline_scheduler = None
        except Exception:
            pass

        try:
            close_cloudflare_solver()
        except Exception as error:
            logger.debug(f"关闭反盾浏览器会话失败：{error}")

        try:
            store = self.__dict__.get("_cloudsubscribe_data_store")
            if store:
                store.close()
        except Exception as error:
            logger.debug(f"关闭插件独立数据库失败：{error}")

    @eventmanager.register(EventType.PluginReload)
    def reload_plugin_api(self, event: Event):
        """热重载完成后同步刷新本插件新增或变更的 API 路由。"""
        event_data = event.event_data if event else None
        if isinstance(event_data, dict) and event_data.get("plugin_id") == self.__class__.__name__:
            register_plugin_api(plugin_id=self.__class__.__name__)
