"""Offline ASGI smoke test of the installed DDSRem routes and signed boundary.

Uses real gateway code, real STRM HMAC and metadata index, simulated Emby/CDN
responses and a stub cloud downloader. Never uses actual accounts or network.
"""
from __future__ import annotations

import asyncio
import importlib
import os
import sys
import tempfile
import types
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import httpx


def load_components():
    root = Path(__file__).resolve().parents[2]
    name = "_ddsrem_offline_smoke"
    for suffix, path in (("", root), (".utils", root / "utils"),
                         (".core", root / "core"), (".core.api", root / "core/api"),
                         (".vendor", root / "vendor")):
        package = types.ModuleType(name + suffix)
        package.__path__ = [str(path)]
        sys.modules[name + suffix] = package
    # Only the actual cloud downloader is mocked; avoid MP startup and accounts.
    stub = types.ModuleType(name + ".core.api.strm_proxy")
    stub.StrmProxyApi = type("StrmProxyApi", (), {})
    sys.modules[stub.__name__] = stub
    return tuple(importlib.import_module(name + suffix) for suffix in (
        ".utils.account_strm", ".core.api.media_view", ".core.api.emby302",
        ".vendor.embyreverseproxy.upstream_proxy", ".vendor.embyreverseproxy.external_players",
        ".vendor.embyreverseproxy.playback_core"))


async def run():
    os.environ["MP_HARDENED"] = "1"
    os.environ["CS_DOWNLOAD_HOSTS_115"] = "115.com,115cdn.com,115cdn.net"
    os.environ["CS_DOWNLOAD_HOSTS_QUARK"] = "drive.quark.cn"
    os.environ["CS_EMBY_TRUST_HEADER_REDIRECT"] = "1"
    account, view, adapter, proxy, players, core = load_components()
    key = b"x" * 32
    registry = {}
    original = {}
    sources = []
    origin = "http://moviepilot:9527"
    for drive, sid, filename, size in (("115", "source1", "movie.mkv", 68719476736),
                                       ("quark", "source2", "movie.mp4", 104857600)):
        tag = account.binding(key, drive, "42")
        registry[drive] = types.SimpleNamespace(playback_binding=tag, playback_scope=drive)
        path = account.sign_path(key, "d", drive, tag, sid)
        original[sid] = path
        sources.append({"Id": sid, "ItemId": "123", "Path": origin + path,
                        "Name": filename, "Container": filename.rsplit(".", 1)[1],
                        "Protocol": "Http", "IsRemote": True, "Size": size,
                        "MediaStreams": [{"Type": "Subtitle", "IsExternal": True,
                                          "Language": "chi", "Codec": "srt", "Index": 9}]})
    token = "fixture-token"
    emby_calls, resolver_calls, probes = [], [], []

    def emby_handler(req):
        path = req.url.path.lower()
        emby_calls.append(path)
        if path.endswith("/system/info/public"):
            return httpx.Response(200, json={"LocalAddress": "http://emby:8096", "ServerName": "fixture"})
        if req.url.params.get("api_key") != token and req.headers.get("x-emby-token") != token:
            return httpx.Response(403)
        if path.endswith("/playbackinfo"):
            return httpx.Response(200, json={"MediaSources": sources, "PlaySessionId": "session1"})
        if path.endswith("/items/123"):
            return httpx.Response(200, json={"Id": "123", "Type": "Movie", "Name": "fixture", "MediaSources": sources})
        if "/subtitles/9/" in path:
            return httpx.Response(200, content=b"fixture-subtitle")
        if path.endswith("/file") or path.endswith("/additionalparts"):
            return httpx.Response(200, content=b"native")
        return httpx.Response(404)

    class Resolver:
        def handle_request(self, params, method, headers, *, scoped_path, redirect_only):
            assert method == "HEAD" and redirect_only
            assert not {"cookie", "authorization", "x-emby-token"}.intersection(k.lower() for k in headers)
            resolver_calls.append((scoped_path, headers))
            if scoped_path == original["source1"]:
                assert headers.get("Range") == "bytes=8589934592-8589935615"
                location = "https://cdn.115.com/start?c=0"
            elif scoped_path == original["source2"]:
                location = "https://drive.quark.cn/movie.mp4"
            else:
                raise AssertionError("Unexpected signed source")
            return types.SimpleNamespace(status_code=302, headers={"Location": location})

    def cdn_handler(req):
        assert req.method == "HEAD"
        for name in ("authorization", "cookie", "x-emby-token", "x-emby-device-id", "referer"):
            assert name not in req.headers
        probes.append(req.url.host)
        if req.url.host == "cdn.115.com":
            assert req.headers["range"] == "bytes=8589934592-8589935615"
            return httpx.Response(302, headers={"location": "https://second.115cdn.com/movie.mkv?c=0"})
        if req.url.host == "second.115cdn.com":
            assert req.headers["range"] == "bytes=8589934592-8589935615"
            return httpx.Response(206, headers={"Content-Range": "bytes 8589934592-8589935615/68719476736"})
        assert req.url.host == "drive.quark.cn"
        return httpx.Response(200)

    with tempfile.TemporaryDirectory() as temp:
        view.save_names(temp, {s["Path"]: (s["Name"], s["Size"]) for s in sources})
        # A later scan without size information must not discard the
        # previously verified size. ISO aliases inherit an existing size.
        view.save_names(temp, {sources[0]["Path"]: ("movie.mkv", None)})
        alias = sources[0]["Path"] + ".iso"
        view.save_names(temp, {alias: ("movie.iso", None)})
        with view.name_lookup(temp, include_size=True) as lookup:
            assert lookup(sources[0]["Path"]) == ("movie.mkv", 68719476736)
            assert lookup(alias) == ("movie.iso", 68719476736)
        resolver = Resolver()
        owner = types.SimpleNamespace(_scoped_strm_key=key, _cloud_drive_registry=registry,
                                      _get_component=lambda cls: resolver, get_data_path=lambda: temp)
        boundary = adapter.ManagedPlayback(owner, "http://emby:8096", "d", temp, origin,
                                           lambda root, path: None)
        app = proxy.create_app("http://emby:8096", managed_playback=boundary, external_player_url=True)
        async with app.router.lifespan_context(app):
            for name, handler in (("http_client_follow", emby_handler), ("http_client_no_follow", emby_handler),
                                  ("http_client_cdn", cdn_handler)):
                await getattr(app.state, name).aclose()
                setattr(app.state, name, httpx.AsyncClient(transport=httpx.MockTransport(handler),
                                                           trust_env=False, follow_redirects=False))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://media.example:8097",
                                         follow_redirects=False, headers={"User-Agent": "Infuse/8"}) as client:
                public = await client.get("/emby/system/info/public")
                assert public.status_code == 200 and public.json()["LocalAddress"] == "http://media.example:8097"
                info = await client.post("/emby/Items/123/PlaybackInfo", params={"api_key": token}, json={"IsPlayback": True})
                assert info.status_code == 200
                media = info.json()["MediaSources"]
                assert [s["Id"] for s in media] == ["source1", "source2"]
                assert media[0]["Size"] == 68719476736
                assert media[0]["SupportsDirectPlay"] is True
                assert urlsplit(media[0]["Path"]).path.rsplit("/", 1)[-1] == "Drive-115 - movie.mkv"
                assert urlsplit(media[0]["Path"]).path.startswith("/emby/cs-media/123/")
                assert not urlsplit(media[0]["Path"]).query and token not in media[0]["Path"]
                assert urlsplit(media[0]["DirectStreamUrl"]).path == "/emby/videos/123/stream.mkv"
                assert media[0]["Name"] == "Drive-115 - movie.mkv"
                assert urlsplit(media[0]["Path"]).netloc == "media.example:8097"
                assert "moviepilot:9527" not in str(media)
                assert urlsplit(media[1]["Path"]).path.rsplit("/", 1)[-1] == "Drive-Quark - movie.mp4"
                assert not urlsplit(media[1]["Path"]).query and token not in media[1]["Path"]
                assert parse_qs(urlsplit(media[1]["DirectStreamUrl"]).query)["MediaSourceId"] == ["source2"]
                assert media[1]["Size"] == 104857600
                assert media[1]["Name"] == "Drive-Quark - movie.mp4"
                assert (await client.get(media[0]["Path"], params={"MediaSourceId": "source2"})).status_code == 400
                assert (await client.get(media[0]["Path"], params={"api_key": "wrong"})).status_code == 403
                assert (await client.get(media[0]["Path"].replace("movie.mkv", "wrong.mkv"))).status_code == 404
                assert not resolver_calls
                for method in ("HEAD", "GET", "GET"):
                    response = await client.request(method, media[0]["Path"], headers={"Range": "bytes=8589934592-8589935615"})
                    assert response.status_code == 302 and response.headers["location"] == "https://second.115cdn.com/movie.mkv?c=0"
                response = await client.get(media[1]["Path"])
                assert response.status_code == 302 and response.headers["location"] == "https://drive.quark.cn/movie.mp4"
                assert len(resolver_calls) == 2 and len(probes) == 3
                assert sum(p.endswith("/playbackinfo") for p in emby_calls) == 1
                unauthorized = await client.get("/emby/videos/123/stream.mkv", params={"api_key": "wrong", "MediaSourceId": "source1"})
                assert unauthorized.status_code == 403 and len(resolver_calls) == 2
                item = await client.get("/emby/users/user1/items/123", params={"api_key": token, "Fields": "MediaSources"})
                assert item.status_code == 200
                catalog = item.json()
                assert catalog["MediaSources"][0]["Name"] == "Drive-115 - movie.mkv"
                assert catalog["MediaSources"][0]["Size"] == 68719476736
                assert catalog["MediaSources"][0]["Path"] == "Drive-115 - movie.mkv"
                assert catalog["MediaSources"][1]["Path"] == "Drive-Quark - movie.mp4"
                # No client-specific presentation branches. Every catalog
                # shows plain names, while PlaybackInfo stays playable.
                for ua in ("Infuse/8", "SenPlayer/2", "Emby/4", "VLC/3", "nPlayer", "Unknown/1", ""):
                    result = await client.get("/emby/users/user1/items/123",
                        params={"api_key": token, "Fields": "MediaSources"},
                        headers={"User-Agent": ua})
                    assert result.status_code == 200
                    displayed = result.json()["MediaSources"]
                    assert [x["Path"] for x in displayed] == ["Drive-115 - movie.mkv", "Drive-Quark - movie.mp4"]
                    assert [x["Name"] for x in displayed] == ["Drive-115 - movie.mkv", "Drive-Quark - movie.mp4"]
                    assert [x["Size"] for x in displayed] == [68719476736, 104857600]
                    assert urlsplit(displayed[0]["DirectStreamUrl"]).path == "/emby/videos/123/stream.mkv"
                    assert parse_qs(urlsplit(displayed[1]["DirectStreamUrl"]).query)["MediaSourceId"] == ["source2"]
                    for is_playback in (False, True):
                        playback = await client.post("/emby/Items/123/PlaybackInfo",
                            params={"api_key": token}, json={"IsPlayback": is_playback},
                            headers={"User-Agent": ua})
                        assert playback.status_code == 200
                        playable = playback.json()["MediaSources"]
                        assert playable[0]["Path"] == media[0]["Path"]
                        assert playable[1]["Path"] == media[1]["Path"]
                        assert playable[0]["Size"] == 68719476736
                urls = catalog["ExternalUrls"]
                assert {u["Name"].split(":", 1)[0] for u in urls} == set(players.ALL_EXTERNAL_PLAYER_KEYS)
                assert len(urls) == 28
                for entry in urls:
                    params = parse_qs(urlsplit(entry["Url"]).query)
                    decoded = players.decode_redirect_link(params["link"][0])
                    assert core.valid_external_link(app.state.external_link_key, params["link"][0], params["sig"][0], decoded)
                    # AsyncClient constructs a next_request even when redirects
                    # are disabled, which rejects opaque intent:/ddplay: URIs.
                    # Exercise the real ASGI route without HTTP URL parsing
                    # of the player's custom protocol, and verify its exact Location.
                    from urllib.parse import quote
                    async with httpx.ASGITransport(app=app) as transport:
                        launch = await transport.handle_async_request(httpx.Request("GET", entry["Url"]))
                        try:
                            assert launch.status_code == 302
                            assert launch.headers["location"] == quote(decoded, safe=":/%#?=@[]!$&'()*+,;")
                        finally:
                            await launch.aclose()
                bad = await client.get("/redirect2external", params={"link": "aHR0cHM6Ly9leGFtcGxlLmNvbQ==", "sig": "0" * 64})
                assert bad.status_code == 400
                subtitle = await client.get("/emby/videos/123/source1/Subtitles/9/Stream.srt", params={"api_key": token})
                assert subtitle.status_code == 200 and subtitle.content == b"fixture-subtitle"
                for route in ("/emby/items/123/file", "/emby/videos/123/additionalparts"):
                    native = await client.get(route, params={"api_key": token})
                    assert native.status_code == 200 and native.content == b"native"
                assert len(resolver_calls) == 2
    print("DDSREM_OFFLINE_ROUTE_SMOKE=OK")


if __name__ == "__main__":
    asyncio.run(run())
