import json
import os
from pathlib import Path
import sys
import time

import httpx
import pytest
from starlette.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "plugins.v2/cloudsubscribe/core/api"))
from isolated_package import load_module
_gateway = load_module("core.api.emby_gateway")
Gateway, read_strm, GatewayServer = _gateway.Gateway, _gateway.read_strm, _gateway.GatewayServer
from apply_patch import apply


class Body(httpx.AsyncByteStream):
    def __init__(self, data):
        self.data = data
    async def __aiter__(self):
        yield self.data


@pytest.fixture
def setup(tmp_path):
    root = tmp_path / 'strm'
    folder = root / 'Drive-115' / 'Movies'
    folder.mkdir(parents=True)
    file = folder / 'Example.strm'
    value = 'http://moviepilot:9527/d/ABC123?/Example.mkv'
    file.write_text(value)
    state = {'valid': True, 'allowed': True, 'mode': '302', 'location': 'https://cdn.example.test/video?sig=test', 'seen': [], 'path': str(file), 'value': value, 'supports': True}
    def source():
        return {'Id': 'mediasource_12', 'ItemId': '12', 'Path': state['value'], 'Protocol': 'Http', 'SupportsDirectPlay': state['supports'], 'DirectStreamUrl': '/Videos/12/stream?Static=true&MediaSourceId=mediasource_12&PlaySessionId=xyz'}
    def send(req):
        state['seen'].append(req)
        if req.url.host == '127.0.0.1':
            if state['mode'] == '302':
                return httpx.Response(302, headers={'Location': state['location']})
            return httpx.Response(206, headers={'Content-Range': 'bytes 2-4/10', 'Content-Length': '3', 'Accept-Ranges': 'bytes', 'Set-Cookie': 'cloud-secret=bad'}, stream=Body(b'234'))
        path = req.url.path.removeprefix('/emby')
        valid = state['valid'] and (req.url.params.get('api_key') == 'user-token' or req.headers.get('X-Emby-Token') == 'user-token')
        if path.endswith('/PlaybackInfo'):
            if not valid or not state['allowed']:
                return httpx.Response(401, stream=Body(b'Unauthorized'))
            return httpx.Response(200, headers={'Content-Type': 'application/json'}, stream=Body(json.dumps({'MediaSources': [source()], 'PlaySessionId': 'xyz'}).encode()))
        if path == '/Users/user1/Items/12':
            if not valid or not state['allowed']:
                return httpx.Response(403)
            return httpx.Response(200, json={'Id': '12', 'MediaType': 'Video', 'Path': state['path'], 'MediaSources': [source()]})
        return httpx.Response(200 if valid else 401, headers={'Content-Type': 'text/plain'}, stream=Body(b'native' if valid else b'Unauthorized'))
    gw = Gateway('http://emby:8096', 'http://moviepilot:9527', 9527, root, 'd', ['cdn.example.test'], transport=httpx.MockTransport(send))
    with TestClient(gw) as c:
        yield c, state, gw, file


def info(c, **kwargs):
    return c.get('/emby/Items/12/PlaybackInfo?UserId=user1&api_key=user-token', **kwargs)


def stream(c, **kwargs):
    return c.get('/emby/Videos/12/stream?Static=true&MediaSourceId=mediasource_12&api_key=user-token', follow_redirects=False, **kwargs)


def test_authorized_302(setup):
    c,s,g,f = setup
    r=info(c)
    assert r.status_code == 200
    assert 'api_key=user-token' in r.json()['MediaSources'][0]['DirectStreamUrl']
    r=stream(c)
    assert r.status_code == 302
    assert r.headers['location'] == s['location']
    assert r.headers['referrer-policy'] == 'no-referrer'
    last=s['seen'][-1]
    assert str(last.url) == 'http://127.0.0.1:9527/d/ABC123'
    assert 'api_key' not in last.url.params
    assert 'authorization' not in last.headers


def test_range_relay(setup):
    c,s,g,f = setup
    s['mode']='relay'
    assert info(c).status_code==200
    r=stream(c,headers={'Range':'bytes=2-4','If-Range':'abc'})
    assert r.status_code==206 and r.content==b'234'
    assert r.headers['content-range']=='bytes 2-4/10'
    assert 'set-cookie' not in r.headers
    assert s['seen'][-1].headers['range']=='bytes=2-4'
    assert s['seen'][-1].headers['if-range']=='abc'


def test_head(setup):
    c,s,g,f = setup
    s['mode']='relay'; info(c)
    r=c.head('/emby/Videos/12/stream?Static=true&MediaSourceId=mediasource_12&api_key=user-token',headers={'Range':'bytes=2-4'})
    assert r.status_code==206 and r.content==b'' and r.headers['content-length']=='3'
    assert s['seen'][-1].method=='HEAD'


def test_unauthorized_and_other_user(setup):
    c,s,g,f=setup
    info(c)
    for query in ('', '&api_key=wrong', '&api_key=user-token&api_key=wrong'):
        r=c.get('/Videos/12/stream?Static=true&MediaSourceId=mediasource_12'+query,follow_redirects=False)
        assert r.status_code!=302
    assert not any(r.url.host=='127.0.0.1' for r in s['seen'])


def test_revocation(setup):
    c,s,g,f=setup
    info(c);s['allowed']=False
    assert stream(c).status_code==403
    assert not any(r.url.host=='127.0.0.1' for r in s['seen'])


@pytest.mark.parametrize('location',['http://cdn.example.test/x','https://cdn.example.test.evil.test/x','https://evil.test/x','https://cdn.example.test@evil.test/x','https://127.0.0.1/x','https://cdn.example.test:444/x'])
def test_bad_redirect(setup,location):
    c,s,g,f=setup
    info(c);s['location']=location
    assert stream(c).status_code==502


def test_header_auth_does_not_redirect(setup):
    c,s,g,f=setup
    hdr={'X-Emby-Token':'user-token'}
    assert c.get('/Items/12/PlaybackInfo?UserId=user1',headers=hdr).status_code==200
    r=c.get('/Videos/12/stream?Static=true&MediaSourceId=mediasource_12',headers=hdr,follow_redirects=False)
    assert r.status_code==200 and r.content==b'native'
    assert all('x-emby-token' not in req.headers for req in s['seen'] if req.url.host=='127.0.0.1')


@pytest.mark.parametrize('change',['external','symlink','override','source_mismatch','transcode','outside'])
def test_unverified_files_never_fast_path(setup,change,tmp_path):
    c,s,g,f=setup
    if change=='external':
        s['value']='http://evil.test/d/ABC123';f.write_text(s['value'])
    elif change=='symlink':
        other=tmp_path/'outside.strm';other.write_text(s['value']);f.unlink();f.symlink_to(other)
    elif change=='override':
        s['value']='http://moviepilot:9527/d/ABC123?pickcode=OTHER';f.write_text(s['value'])
    elif change=='source_mismatch':
        s['value']='http://moviepilot:9527/d/OTHER'
    elif change=='transcode':
        s['supports']=False
    elif change=='outside':
        other=tmp_path/'outside.strm';other.write_text(s['value']);s['path']=str(other)
    assert info(c).status_code==200
    assert stream(c).status_code==200
    assert not any(req.url.host=='127.0.0.1' for req in s['seen'])


def test_normal_proxy_and_progress(setup):
    c,s,g,f=setup
    r=c.post('/Sessions/Playing/Progress?api_key=user-token',json={'PositionTicks':123})
    assert r.status_code==200 and r.content==b'native'
    assert s['seen'][-1].url.host=='emby'
    assert s['seen'][-1].method=='POST'


def test_patch_anchors_and_idempotence(tmp_path):
    p=tmp_path/'plugins.v2/cloudsubscribe';(p/'core/api').mkdir(parents=True)
    src=p/'__init__.py'
    src.write_text('class Demo:\n    def init(self):\n        self._sync_strm_proxy_server()\n    def stop_service(self, preserve_subscribe_queue=False):\n        self._stop_strm_proxy_server()\n        if not preserve_subscribe_queue:\n            pass\n')
    apply(tmp_path); first=src.read_text();apply(tmp_path)
    assert src.read_text()==first and (p/'core/api/emby_gateway.py').is_file()
    assert 'start_for(self)' in first and 'gateway.stop()' in first


def test_changed_anchor_fails_without_writing(tmp_path):
    p=tmp_path/'plugins.v2/cloudsubscribe';(p/'core/api').mkdir(parents=True)
    src=p/'__init__.py';src.write_text('class Demo: pass\n')
    with pytest.raises(ValueError):apply(tmp_path)
    assert not (p/'core/api/emby_gateway.py').exists()
    assert src.read_text()=='class Demo: pass\n'


def test_real_listener_and_websocket(tmp_path):
    import websocket
    from starlette.responses import Response
    from starlette.websockets import WebSocket

    async def upstream(scope, receive, send):
        if scope['type'] == 'http':
            await Response(b'live-http')(scope, receive, send)
        elif scope['type'] == 'websocket':
            ws=WebSocket(scope, receive, send)
            await ws.accept()
            await ws.send_text('ready')
            value=await ws.receive_text()
            await ws.send_text('echo:'+value)
            await ws.close()

    def await_started(server):
        deadline=time.monotonic()+5
        while not server.server.started and time.monotonic()<deadline:
            time.sleep(.02)
        assert server.server.started

    native=GatewayServer(upstream,0)
    front=None
    try:
        await_started(native)
        port=native.socket.getsockname()[1]
        root=tmp_path/'strm';root.mkdir()
        app=Gateway(f'http://127.0.0.1:{port}','http://moviepilot:9527',9527,root,'d',[])
        front=GatewayServer(app,0)
        await_started(front)
        fp=front.socket.getsockname()[1]
        r=httpx.get(f'http://127.0.0.1:{fp}/System/Info/Public',trust_env=False,timeout=5)
        assert r.status_code==200 and r.content==b'live-http'
        with_ws=websocket.create_connection(f'ws://127.0.0.1:{fp}/embywebsocket', timeout=5, http_no_proxy=['127.0.0.1'])
        try:
            assert with_ws.recv()=='ready'
            with_ws.send('hello')
            assert with_ws.recv()=='echo:hello'
        finally:
            with_ws.close()
    finally:
        if front: front.stop()
        native.stop()
        assert not native.thread.is_alive()
        if front: assert not front.thread.is_alive()



def test_signed_route_accepted_only_in_scoped_mode(setup, monkeypatch):
    from isolated_package import load_module
    account = load_module("utils.account_strm")
    c, s, gw, f = setup
    key = b"x" * 32
    tag = account.binding(key, "115", "123")
    path = account.sign_path(key, "d", "115", tag, "ABC123")
    value = "http://moviepilot:9527" + path
    monkeypatch.setenv("CS_SCOPED_STRM", "1")
    assert gw.local_url(value) == "http://127.0.0.1:9527" + path
    assert gw.local_url(value + "?pickcode=OTHER") is None
    assert gw.local_url("http://moviepilot:9527/d/ABC123") is None
    monkeypatch.delenv("CS_SCOPED_STRM", raising=False)
    assert gw.local_url(value) is None


@pytest.mark.parametrize("path_kind", ["url", "local"])
def test_scoped_metadata_and_playback(setup, monkeypatch, tmp_path, path_kind):
    account = load_module("utils.account_strm")
    media = load_module("core.api.media_view")
    c, s, gw, f = setup
    monkeypatch.setenv("CS_SCOPED_STRM", "1")
    key = b"x" * 32
    value = "http://moviepilot:9527" + account.sign_path(key, "d", "115", account.binding(key, "115", "123"), "ABC123")
    f.write_text(value)
    s["value"] = value if path_kind == "url" else str(f)
    gw.media_names_dir = tmp_path
    media.save_names(tmp_path, {value: "Original.4K.mkv"})
    catalog = c.get("/Users/user1/Items/12?api_key=user-token")
    assert catalog.status_code == 200
    source = catalog.json()["MediaSources"][0]
    assert source["Name"] == "115 | Original.4K.mkv"
    assert source["Path"] == "/strm/Drive-115/Original.4K.mkv"
    assert value not in catalog.text and not source["SupportsDirectPlay"]
    reply = info(c)
    assert reply.status_code == 200
    source = reply.json()["MediaSources"][0]
    assert source["Path"] == "/strm/Drive-115/Original.4K.mkv"
    assert source["SupportsDirectStream"] and not source["SupportsDirectPlay"]
    assert "api_key=user-token" in source["DirectStreamUrl"]
    assert value not in reply.text
    assert stream(c).status_code == 302
    assert f.read_text() == value


def test_scoped_header_auth_requests_private_relay(setup, monkeypatch):
    account = load_module("utils.account_strm")
    c, s, gw, f = setup
    monkeypatch.setenv("CS_SCOPED_STRM", "1")
    key = b"x" * 32
    s["value"] = "http://moviepilot:9527" + account.sign_path(key, "d", "115", account.binding(key, "115", "123"), "ABC123")
    f.write_text(s["value"])
    s["mode"] = "relay"
    hdr = {"X-Emby-Token": "user-token"}
    assert c.get("/Items/12/PlaybackInfo?UserId=user1", headers=hdr).status_code == 200
    response = c.get("/Videos/12/stream?Static=true&MediaSourceId=mediasource_12", headers=hdr, follow_redirects=False)
    assert response.status_code == 206
    last = s["seen"][-1]
    assert last.url.host == "127.0.0.1"
    assert last.headers["x-cs-internal-relay"] == "1"
    assert "x-emby-token" not in last.headers
