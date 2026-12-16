"""Execute the real UI options method without MP or provider network access."""
import ast
import builtins
import copy
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

ROOT = Path(__file__).resolve().parents[1]


class Cache(dict):
    def set(self, key, value):
        self[key] = value


def fixture(scoped=True, connected=True):
    source = ROOT / "plugins.v2/cloudsubscribe/core/api/page.py"
    tree = ast.parse(source.read_bytes(), filename=str(source))
    methods = [node for node in ast.walk(tree)
               if isinstance(node, ast.FunctionDef) and node.name == "api_vue_ui_options"]
    assert len(methods) == 1
    # Run the actual function body, not a duplicate implementation. Keep MP
    # database/network services out of this host-only regression.
    def import_fixture(name, globals=None, locals=None, fromlist=(), level=0):
        if level == 2 and name == "checkin_manager":
            return NS(get_checkin_schemas=lambda: {"groups": []})
        if level == 3 and name == "utils.account_strm":
            return NS(enabled=lambda: scoped)
        return builtins.__import__(name, globals, locals, fromlist, level)

    providers = [NS(key="115", name="115", supports=lambda _: True),
                 NS(key="quark", name="Quark", supports=lambda _: True)] if connected else []
    owner = NS(
        _cloud_drive_registry=NS(available=lambda: providers),
        _cloud_drive=providers[0] if providers else None,
        _cloud_drive_key="115",
        _cross_transfer_enabled=True,
        _cross_transfer_media_types={"tv"},
        _strm_variables=lambda: ["base_url", "scoped_path"],
        _strm_proxy_identifier=lambda: "pickcode",
        _strm_proxy_route=lambda: "d",
        _strm_proxy_short=lambda: True,
        _strm_proxy_port_missing=lambda: False,
        _strm_proxy_server_status=lambda: {"running": True},
        _strm_sample=lambda: "http://example.invalid/d/sample",
        _cached_account_info=lambda key, default: default,
    )
    context = {
        "__builtins__": dict(vars(builtins), __import__=import_fixture),
        "copy": copy,
        "scoped_enabled": lambda: scoped,
        "EventType": NS(StorageChanged=True),
        "ChainEventType": NS(StorageDeleting=True),
        "_UI_OPTIONS_CACHE": Cache(),
        "_display_catalog": lambda: {"sources": []},
        "UIConfig": NS(
            get_subscribe_options_grouped=lambda: [{"value": 1, "name": "Fixture"}],
            get_default_config=lambda: {"cloud_drive": "115"},
            normalize_config=lambda config: config,
            get_media_server_options=lambda: [],
        ),
        "DriverRegistry": NS(
            get_definitions=lambda: [],
            get_driver_schemas=lambda: [{"id": "115", "groups": []}],
        ),
        "CloudDriveCapability": NS(LOCAL_UPLOAD="upload", FILE_QUERY="query",
                                  DIRECTORY_READ="read", FILE_DOWNLOAD="download",
                                  ACCOUNT="account"),
        "StrmGenerator": NS(proxy_template=lambda identifier, route: "{base_url}/{scoped_path}"),
    }
    module = ast.Module(body=methods, type_ignores=[])
    exec(compile(module, str(source), "exec"), context)
    return owner, context["api_vue_ui_options"], context


class ConfigOptionsContractTests(unittest.TestCase):
    def test_cold_transfer_upgrade_manual_and_subscription_scopes(self):
        for scoped in (True, False):
            for scope in ("transfer", "upgrade", "manual", "subscriptions"):
                with self.subTest(scoped=scoped, scope=scope):
                    owner, options, _ = fixture(scoped)
                    result = options(owner, scope=scope)
                    self.assertTrue(result["success"])
                    data = result["data"]
                    self.assertIs(data["strm_smart_naming_supported"], scoped)
                    self.assertEqual(data["target_cloud_drive"], "115")
                    self.assertEqual(data["subscribes"][0]["value"], 1)
                    self.assertEqual([x["mode"] for x in data["transfer_cloud_drives"]],
                                     ["direct", "cross"])
                    self.assertEqual(data["strm_proxy_route"], "d")

    def test_base_and_drive_then_transfer(self):
        for scoped in (True, False):
            with self.subTest(scoped=scoped):
                owner, options, _ = fixture(scoped, connected=False)
                self.assertIs(options(owner, scope="base")["data"]["scoped_strm_enabled"], scoped)
                self.assertTrue(options(owner, scope="base")["data"]["filemanager_sync_supported"])
                self.assertEqual(options(owner, scope="drive")["data"]["driver_schemas"][0]["id"], "115")
                transfer = options(owner, scope="transfer")
                self.assertTrue(transfer["success"])
                self.assertEqual(transfer["data"]["transfer_cloud_drives"], [])
                self.assertIs(transfer["data"]["strm_smart_naming_supported"], scoped)

    def test_older_host_disables_filemanager_switch(self):
        owner, options, context = fixture()
        context["ChainEventType"] = NS()
        self.assertFalse(options(owner, scope="base")["data"]["filemanager_sync_supported"])

    def test_shared_scope_cache_and_refresh(self):
        owner, options, context = fixture()
        first = options(owner, scope="transfer")
        first["data"]["strm_variables"].append("mutation")
        cached = options(owner, scope="upgrade")
        self.assertNotIn("mutation", cached["data"]["strm_variables"])
        context["scoped_enabled"] = lambda: False
        self.assertTrue(options(owner, scope="manual")["data"]["strm_smart_naming_supported"])
        self.assertFalse(options(owner, scope="manual", refresh=True)["data"]["strm_smart_naming_supported"])

    def test_unknown_scope_is_explicit_failure(self):
        owner, options, _ = fixture()
        self.assertFalse(options(owner, scope="invalid")["success"])


if __name__ == "__main__":
    unittest.main()
