"""Isolated playback-gateway regression using the actual gateway methods.

No live Emby, account credentials, network or plugin import side effects.
"""
import ast
import asyncio
import hashlib
import json
import logging
import re
import time
import unittest
from collections import OrderedDict
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit

from starlette.requests import Request
from starlette.responses import Response


ROOT = Path(__file__).resolve().parents[1]
PATH = ROOT / "plugins.v2/cloudsubscribe/core/api/emby_gateway.py"
FUNCTIONS = {"token_and_query", "query_value", "playback_user", "static_source", "fast_log"}
METHODS = {"remember_user", "remembered_user", "validate_user", "grant",
           "optimize_info", "stream_fast"}

# Keep the production functions verbatim; replace I/O methods in the fixture.
tree = ast.parse(PATH.read_text(encoding="utf-8"))
nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in FUNCTIONS]
gateway = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "Gateway")
gateway.body = [node for node in gateway.body if getattr(node, "name", "") in METHODS]
nodes.append(gateway)
_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_AUTH_KEYS = {"api_key", "x-emby-token", "x-mediabrowser-token"}
_GRANT_TTL = 3600
_MAX_GRANTS = 2048
_FAST_LOG = logging.getLogger("gateway-test")
_FAST_LOG.disabled = True
def scoped_enabled():
    return True
def read_strm(root, path):
    return None
def source_matches(source, content, read_local):
    return source.get("Path") == content
exec(compile(ast.Module(body=nodes, type_ignores=[]), str(PATH), "exec"), globals())

REF = "http://moviepilot:9527/d/synthetic"
CDN = "https://media.115cdn.net/video?synthetic=1"


def request(query, headers=()):
    return Request({
        "type": "http", "method": "GET", "path": "/Videos/item/stream",
        "root_path": "", "scheme": "http", "server": ("gateway", 8097),
        "query_string": urlencode(query).encode("ascii"),
        "headers": [(k.encode("ascii"), v.encode("ascii")) for k, v in headers],
    })


class LocalClient:
    def __init__(self, owner):
        self.owner = owner

    def build_request(self, method, target, headers):
        self.owner.local_headers = dict(headers)
        return (method, target)

    async def send(self, request, stream=False):
        self.owner.local_calls += 1
        return Upstream(self.owner.local_status)

    async def aclose(self):
        pass


class Upstream:
    def __init__(self, status):
        self.status_code = status
        self.headers = {"location": CDN}

    async def aclose(self):
        pass


class Fixture(Gateway):
    def __init__(self):
        self.grants = OrderedDict()
        self.users = OrderedDict()
        self.root = Path("/")
        self.allowed = True
        self.policy = {}
        self.source_path = REF
        self.local_status = 302
        self.local_calls = 0
        self.local_headers = {}
        self.user_checks = []
        self.info = {"MediaSources": [
            {"Id": "source", "Path": REF, "SupportsDirectPlay": True}
        ]}

    async def get_json(self, client, path, req, auth_query, extra=()):
        if path.startswith("/Users/"):
            self.user_checks.append(path)
            return {"Id": path.rsplit("/", 1)[1], "Policy": self.policy} if self.allowed else None
        return self.info

    async def item_source(self, client, req, auth_query, user, item, sid):
        return self.source_path

    def local_url(self, value):
        return "http://127.0.0.1:9527/d/synthetic" if value else None

    def allowed_location(self, value):
        return value == CDN

    def client(self):
        return LocalClient(self)

    def stream_response(self, client, upstream, method, allowed=None):
        return Response(status_code=upstream.status_code)


class GatewayFastTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.gateway = Fixture()

    async def play(self, *, user="alice", source="source", static="true",
                   token="test-auth", headers=(), extra=()):
        query = [("Static", static)]
        if user is not None:
            query.append(("UserId", user))
        if source is not None:
            query.append(("MediaSourceId", source))
        if token is not None:
            query.append(("api_key", token))
        req = request(query + list(extra), headers)
        return await self.gateway.stream_fast(LocalClient(self.gateway), req, "item")

    async def test_cold_grant_recovers_and_redirects(self):
        result = await self.play()
        self.assertEqual(result.status_code, 302)
        self.assertEqual(result.headers["location"], CDN)
        self.assertEqual(self.gateway.user_checks, ["/Users/alice"])

    async def test_remembered_user_without_query_hint(self):
        await self.play()
        self.gateway.grants.clear()
        result = await self.play(user=None)
        self.assertEqual(result.status_code, 302)

    async def test_no_identity_falls_back(self):
        self.assertIsNone(await self.play(user=None))
        self.assertEqual(self.gateway.local_calls, 0)

    async def test_user_denied_falls_back(self):
        self.gateway.allowed = False
        self.assertIsNone(await self.play())
        self.assertEqual(self.gateway.local_calls, 0)

    async def test_user_playback_policy_preserved(self):
        self.gateway.policy = {"EnableMediaPlayback": False}
        self.assertIsNone(await self.play())

    async def test_conflicting_user_hints_not_ignored(self):
        await self.play()
        self.assertIsNone(await self.play(extra=[("UserId", "bob")]))
        self.assertEqual(self.gateway.local_calls, 1)

    async def test_single_source_without_id(self):
        self.assertEqual((await self.play(source=None)).status_code, 302)

    async def test_ambiguous_source_no_implicit_selection(self):
        self.gateway.info["MediaSources"].append({"Id": "other", "Path": REF})
        self.assertIsNone(await self.play(source=None))

    async def test_nonstatic_and_transcode_unchanged(self):
        self.assertIsNone(await self.play(static="false"))
        self.gateway.info["MediaSources"][0]["SupportsDirectPlay"] = False
        self.assertIsNone(await self.play())
        self.assertEqual(self.gateway.local_calls, 0)

    async def test_playback_error_falls_back(self):
        self.gateway.info["ErrorCode"] = "NotAllowed"
        self.assertIsNone(await self.play())

    async def test_changed_grant_source_denied(self):
        await self.play()
        self.gateway.source_path = REF + "2"
        self.gateway.info["MediaSources"][0]["Path"] = REF + "2"
        self.assertEqual((await self.play()).status_code, 403)
        self.assertEqual(self.gateway.local_calls, 1)

    async def test_header_auth_single_relay_never_forwarded_to_cdn(self):
        self.gateway.local_status = 206
        response = await self.play(token=None, headers=[("x-emby-token", "test-auth")])
        self.assertEqual(response.status_code, 206)
        self.assertEqual(self.gateway.local_headers, {b"x-cs-internal-relay": b"1"})

    async def test_header_auth_unsafe_redirect_rejected(self):
        response = await self.play(token=None, headers=[("x-emby-token", "test-auth")])
        self.assertEqual(response.status_code, 502)
        self.assertNotIn("location", response.headers)

    async def test_conflicting_auth_tokens_not_accepted(self):
        self.assertIsNone(await self.play(headers=[("x-emby-token", "other")]))
        self.assertEqual(self.gateway.local_calls, 0)

    async def test_playbackinfo_recovers_verified_user_and_sets_static_url(self):
        req = request([("api_key", "test-auth"), ("UserId", "alice")])
        info = {"MediaSources": [{"Id": "source", "Path": REF,
                                 "SupportsDirectPlay": True}]}
        self.assertTrue(await self.gateway.optimize_info(
            LocalClient(self.gateway), req, info, "item", b""))
        values = dict(parse_qsl(urlsplit(info["MediaSources"][0]["DirectStreamUrl"]).query))
        self.assertEqual(values["UserId"], "alice")
        self.assertEqual(values["Static"], "true")

if __name__ == "__main__":
    unittest.main()
