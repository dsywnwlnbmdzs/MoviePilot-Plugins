"""Offline tests for the native MP authorization bridge (no live credentials)."""
import importlib.util
import sys
import unittest
from pathlib import Path


source = Path(__file__).resolve().parent / "native_open.py"
if not source.exists():
    source = (Path(__file__).resolve().parents[1] /
              "plugins.v2/cloudsubscribe/drive/p115/native_open.py")
spec = importlib.util.spec_from_file_location("native_open_under_test", source)
bridge = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = bridge
spec.loader.exec_module(bridge)


class FakeStorage:
    base_url = "https://proapi.115.com"

    def __init__(self):
        self.access_token = "synthetic-token-A"
        self.account = "42"
        self.calls = []
        self.flags = "1"
        self.concurrent = "0"
        self.expiry = 2000
        self.change_token = False
        self.override = None
        self.fail = False

    def _request_api(self, method, path, result_key, **kwargs):
        self.calls.append((method, path, result_key, kwargs))
        if self.fail:
            raise RuntimeError("synthetic-token-must-not-be-returned")
        if path == "/open/user/info":
            return {"user_id": int(self.account)}
        if self.change_token:
            self.access_token = "synthetic-token-B"
        if self.override is not None:
            return self.override
        pickcode = kwargs["data"]["pick_code"]
        return {"99": {"pick_code": pickcode, "url": {"url":
            f"https://media.115cdn.net/video?u={self.account}&f={self.flags}&c={self.concurrent}&t={self.expiry}"}}}


class NativeOpenTests(unittest.TestCase):
    def setUp(self):
        self.store = FakeStorage()
        self.now = 1000
        self.bridge = bridge.NativeOpenPlayback(lambda ref: self.store, lambda: self.now)

    def resolve(self, account="42", pickcode="abc123", ua="Player/1", **kwargs):
        return self.bridge.resolve("storage-1", account, pickcode, ua, **kwargs)

    def count(self, path):
        return sum(call[1] == path for call in self.store.calls)

    def test_file_manager_verifies_exact_storage_without_requesting_playback(self):
        from unittest.mock import patch
        with patch.object(bridge, "_native_storage", return_value=self.store) as lookup:
            self.assertEqual(bridge.storage_account("storage-2"), "42")
            lookup.assert_called_once_with("storage-2")
            self.assertEqual([call[1] for call in self.store.calls], ["/open/user/info"])
            self.store.account = "0"
            with self.assertRaises(bridge.NativeOpenError):
                bridge.storage_account("storage-2")

    def test_native_calls_and_no_credential_in_return(self):
        url, headers = self.resolve()
        self.assertEqual(headers, {"User-Agent": "Player/1"})
        self.assertNotIn(self.store.access_token, url)
        self.assertEqual([call[1] for call in self.store.calls], ["/open/user/info", "/open/ufile/downurl"])
        for _, _, result_key, kw in self.store.calls:
            self.assertEqual(result_key, "data")
            self.assertEqual(kw["headers"]["Authorization"], "Bearer synthetic-token-A")
            self.assertEqual(kw["headers"]["User-Agent"], "Player/1")
            self.assertFalse(kw["allow_redirects"])

    def test_cache_by_file_user_agent_and_expiry(self):
        self.resolve()
        self.resolve()
        self.assertEqual(self.count("/open/ufile/downurl"), 1)
        self.resolve(ua="Player/2")
        self.resolve(pickcode="another")
        self.assertEqual(self.count("/open/ufile/downurl"), 3)
        self.now += 61
        self.resolve()
        self.assertEqual(self.count("/open/ufile/downurl"), 4)

    def test_account_mismatch_fails_before_download(self):
        with self.assertRaisesRegex(bridge.NativeOpenError, "同一个"):
            self.resolve(account="43")
        self.assertEqual(self.count("/open/ufile/downurl"), 0)

    def test_token_rotation_revalidates_and_never_reuses_link(self):
        self.resolve()
        self.store.access_token = "synthetic-token-B"
        self.resolve()
        self.assertEqual(self.count("/open/user/info"), 2)
        self.assertEqual(self.count("/open/ufile/downurl"), 2)

    def test_token_change_mid_request_rejected(self):
        self.store.change_token = True
        with self.assertRaisesRegex(bridge.NativeOpenError, "授权已变更"):
            self.resolve()
        self.assertFalse(self.bridge._links)

    def test_missing_token_stops_without_request(self):
        self.store.access_token = None
        with self.assertRaises(bridge.NativeOpenError):
            self.resolve()
        self.assertFalse(self.store.calls)

    def test_finite_concurrency_not_cached(self):
        self.store.concurrent = "1"
        self.resolve()
        self.resolve()
        self.assertEqual(self.count("/open/ufile/downurl"), 2)

    def test_cache_bypass_for_relay_or_refresh(self):
        self.resolve()
        self.resolve(allow_cache=False)
        self.resolve(allow_cache=False)
        self.assertEqual(self.count("/open/ufile/downurl"), 3)

    def test_short_expiry_not_cached(self):
        self.store.expiry = 1010
        self.resolve()
        self.resolve()
        self.assertEqual(self.count("/open/ufile/downurl"), 2)

    def test_cookie_required_link_is_rejected(self):
        self.store.flags = "3"
        with self.assertRaises(bridge.NativeOpenError):
            self.resolve()
        self.assertFalse(self.bridge._links)

    def test_bad_url_or_identity_is_rejected(self):
        for url in ("http://media.115cdn.net/a?f=0", "https://user:pass@media.115cdn.net/a?f=0",
                    "https://media.115cdn.net/a?u=43&f=1", "https://media.115cdn.net/a?f=0&f=1"):
            with self.subTest(url=url):
                self.store.override = {"99": {"pick_code": "abc123", "url": {"url": url}}}
                with self.assertRaises(bridge.NativeOpenError):
                    self.resolve(allow_cache=False)

    def test_wrong_file_rejected(self):
        self.store.override = {"99": {"pick_code": "wrong", "url": {"url": "https://media.115cdn.net/a"}}}
        with self.assertRaisesRegex(bridge.NativeOpenError, "文件身份"):
            self.resolve()

    def test_unsafe_user_agent_rejected(self):
        with self.assertRaises(bridge.NativeOpenError):
            self.resolve(ua="bad\nheader")
        self.assertFalse(self.store.calls)

    def test_upstream_exception_sanitized(self):
        self.store.fail = True
        with self.assertRaises(bridge.NativeOpenError) as error:
            self.resolve()
        self.assertNotIn("synthetic-token", str(error.exception))

    def test_cookie_account(self):
        self.assertEqual(bridge.cookie_account("UID=42_A1_x; CID=synthetic"), "42")
        for value in ("CID=x", "UID=abc_A1", "UID=0_A1", "UID=42_A1;UID=43_A1"):
            with self.subTest(value=value), self.assertRaises(bridge.NativeOpenError):
                bridge.cookie_account(value)

    def test_unapproved_api_origin_stops(self):
        self.store.base_url = "https://example.invalid"
        with self.assertRaises(bridge.NativeOpenError):
            self.resolve()
        self.assertFalse(self.store.calls)


if __name__ == "__main__":
    unittest.main()
