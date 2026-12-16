"""Dependency-free pre-build checks for the unified CloudSubscribe candidate."""
import inspect
import json
import re
import runpy
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins.v2/cloudsubscribe"
PATCH_TESTS = ROOT / "patches/cloudsubscribe-emby/tests"
sys.path.insert(0, str(PATCH_TESTS))


class UnifiedContracts(unittest.TestCase):
    def test_version_metadata(self):
        package = json.loads((ROOT / "package.v2.json").read_text(encoding="utf-8"))
        expected = package["CloudSubscribe"]["version"]
        source = (PLUGIN / "__init__.py").read_text(encoding="utf-8")
        match = re.search(r'^\s*plugin_version\s*=\s*"([^"]+)"', source, re.M)
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), expected)
        self.assertEqual(expected, "1.7.24")

    @unittest.skipUnless(sys.version_info >= (3, 14), "full syntax check runs inside Python 3.14 candidate")
    def test_runtime_python_syntax(self):
        for path in PLUGIN.rglob("*.py"):
            compile(path.read_bytes(), str(path), "exec")

    def test_frontend_options_and_routes_are_connected(self):
        frontend = ROOT / "frontend/cloudsubscribe/src"
        config = (frontend / "components/Config.vue").read_text(encoding="utf-8")
        fields = (frontend / "config/fields/transfer.js").read_text(encoding="utf-8")
        api = (frontend / "api/config.js").read_text(encoding="utf-8")
        page = (PLUGIN / "core/api/page.py").read_text(encoding="utf-8")
        registration = (PLUGIN / "core/api/registration.py").read_text(encoding="utf-8")
        self.assertIn('options.strm_smart_naming_supported = data.strm_smart_naming_supported === true', config)
        self.assertIn('options.scopedStrmEnabled = data.scoped_strm_enabled === true', config)
        for field in ("strm_filemanager_sync_enabled", "strm_smart_naming_enabled", "strm_naming_panel", "scoped_strm_scan_enabled",
                      "scoped_strm_scan_on_start", "scoped_strm_cleanup_enabled",
                      "scoped_strm_run_action", "scoped_strm_status_action"):
            self.assertIn('key: "' + field + '"', fields)
        for flag in ("strm_smart_naming_supported", "scoped_strm_enabled"):
            self.assertIn('"' + flag + '": scoped_enabled()', page)
        for route in ("strm/naming/start", "strm/naming/status", "strm/scan", "strm/status", "inbox/run"):
            self.assertIn(route, api)
            self.assertIn('"/' + route + '"', registration)

    def test_inbox_custom_prompt_config_wiring(self):
        cfg = (PLUGIN / "core/config.py").read_text(encoding="utf-8")
        inbox = (PLUGIN / "core/services/inbox.py").read_text(encoding="utf-8")
        naming = (PLUGIN / "core/services/inbox_naming.py").read_text(encoding="utf-8")
        fields = (ROOT / "frontend/cloudsubscribe/src/config/fields/transfer.js").read_text(encoding="utf-8")
        self.assertIn('"auto_inbox_ai_prompt": DEFAULT_INBOX_PROMPT', cfg)
        self.assertIn('normalize_inbox_prompt(target.get("auto_inbox_ai_prompt"))', cfg)
        self.assertIn('InboxNamer(config.get("auto_inbox_ai_prompt"))', inbox)
        self.assertIn('system = inbox_system_prompt(prompt)', naming)
        self.assertIn('self._request(source, tags, notes, self.prompt)', naming)
        self.assertIn('def identify(self, source)', naming)
        self.assertIn('namer.identify(name)', inbox)
        self.assertIn('media_target(owner, handler, candidate, subscriptions, namer)', inbox)
        # Check actual ordering, not a comment that may be reworded.
        identity_call = inbox.index('identity = namer.identify(name)')
        verify_call = inbox.index('info = recognize_media(owner.chain, meta=ai_meta, mtype=ai_type, cache=True)')
        reject_call = inbox.index('raise NamingRejected("ai_identity_tmdb_unverified")')
        self.assertLess(identity_call, verify_call)
        self.assertLess(verify_call, reject_call)

        self.assertIn('key: "auto_inbox_ai_prompt"', fields)
        self.assertNotIn('auto_inbox_ai_naming', fields)
        self.assertIn('type: "prompt-dialog"', fields)
        self.assertIn('target["auto_inbox_ai_naming"] = True', cfg)
        self.assertNotIn('config.get("auto_inbox_ai_naming")', inbox)
        section = (ROOT / "frontend/cloudsubscribe/src/components/config/ConfigSection.vue").read_text(encoding="utf-8")
        self.assertIn("openPromptDialog(field)", section)
        self.assertIn('props.config[field.key] = String(promptDraft.value || "").trim()', section)

    def test_inbox_log_polling_is_read_only_and_live(self):
        hook = (ROOT / "frontend/cloudsubscribe/src/composables/useStrmScan.js").read_text(encoding="utf-8")
        panel = (ROOT / "frontend/cloudsubscribe/src/components/config/StrmScanPanel.vue").read_text(encoding="utf-8")
        api = (ROOT / "frontend/cloudsubscribe/src/api/config.js").read_text(encoding="utf-8")
        self.assertIn("function monitorInbox()", hook)
        self.assertIn("setInterval(poll, 2000)", hook)
        self.assertIn("read(statusAction)", hook)
        self.assertIn("action === statusAction", hook)
        self.assertIn('request("inbox_status")', panel)
        self.assertIn('client.get("inbox/status"', api)
        monitor = hook.split("function monitorInbox()", 1)[1].split("function start(action)", 1)[0]
        self.assertNotIn("read(task)", monitor)
    def test_naming_preview_never_enables_cleanup(self):
        source = (PLUGIN / "__init__.py").read_text(encoding="utf-8")
        self.assertIn('cleanup = naming_mode == "normal" and config.get("scoped_strm_cleanup_enabled") is True', source)
        self.assertIn('organizer=organizer, progress_callback=on_scan_progress', source)


def load_function_tests():
    suite = unittest.TestSuite()
    for name in ("test_scan_lifecycle.py", "test_subscription_schedule.py", "test_scoped_reconcile.py", "test_bt_inbox_naming.py"):
        scope = runpy.run_path(str(PATCH_TESTS / name))
        for label, func in sorted(scope.items()):
            if not label.startswith("test_") or not inspect.isfunction(func):
                continue
            params = tuple(inspect.signature(func).parameters)
            if params == ():
                test = func
            elif params == ("tmp_path",):
                def test(fn=func):
                    with tempfile.TemporaryDirectory() as directory:
                        fn(Path(directory))
            else:
                raise RuntimeError("Unexpected fixture contract: " + label)
            suite.addTest(unittest.FunctionTestCase(test, description=label))
    return suite


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(UnifiedContracts)
    suite.addTests(load_function_tests())
    routing = runpy.run_path(str(ROOT / "tests/test_cloud_routing.py"))
    suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(routing["CloudRoutingTest"]))
    inventory = runpy.run_path(str(ROOT / "tests/test_episode_inventory.py"))
    suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(inventory["EpisodeInventoryTest"]))
    config_options = runpy.run_path(str(ROOT / "tests/test_config_options_contract.py"))
    suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(config_options["ConfigOptionsContractTests"]))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        raise SystemExit(1)
    print("CLOUDSUBSCRIBE_UNIFIED_REGRESSION=OK")
