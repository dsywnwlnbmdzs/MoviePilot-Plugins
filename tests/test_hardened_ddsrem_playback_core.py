import asyncio
import importlib.util
from pathlib import Path
from collections import OrderedDict
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from starlette.requests import Request

CORE_PATH = Path(__file__).resolve().parents[1] / "plugins.v2/cloudsubscribe/vendor/embyreverseproxy/playback_core.py"
if not CORE_PATH.is_file():
    CORE_PATH = Path(__file__).with_name("playback_core.py")
_spec = importlib.util.spec_from_file_location("_ddsrem_core_regression", CORE_PATH)
core = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(core)


def request(*, method='GET', range_value='bytes=8589934592-8589935615', host='media.example:8097', ua='Infuse/8'):
    headers = [(b'host', host.encode()), (b'user-agent', ua.encode()),
               (b'x-emby-token', b'test-token'), (b'authorization', b'MediaBrowser Token="test-token"'),
               (b'cookie', b'private=1'), (b'x-emby-device-id', b'fixture-device'),
               (b'referer', b'http://private.example/'), (b'x-forwarded-host', b'wrong.example')]
    if range_value:
        headers.append((b'range', range_value.encode()))
    return Request({'type': 'http', 'method': method, 'path': '/emby/videos/123/stream.mkv',
                    'query_string': b'api_key=test-token&MediaSourceId=source2', 'headers': headers,
                    'scheme': 'http', 'server': ('fixture', 8097)})


def validate(url, drive):
    p = urlsplit(url)
    if p.scheme != 'https' or p.hostname not in {'cdn.115.com', 'second.115cdn.com', 'drive.quark.cn'} or p.username:
        raise ValueError('unapproved')


@pytest.mark.parametrize('method', ['GET', 'HEAD'])
def test_final_redirect_and_large_range(method):
    req = request(method=method)
    observed = []
    def handler(r):
        observed.append(r)
        assert r.method == 'HEAD'
        assert r.headers['range'] == 'bytes=8589934592-8589935615'
        assert r.headers['user-agent'] == 'Infuse/8'
        for forbidden in ('authorization', 'cookie', 'x-emby-token', 'referer', 'x-emby-device-id'):
            assert forbidden not in r.headers
        if r.url.host == 'cdn.115.com':
            return httpx.Response(302, headers={'location': 'https://second.115cdn.com/movie.mkv?c=0'})
        return httpx.Response(206, headers={'Content-Range': 'bytes 8589934592-8589935615/68719476736', 'Content-Length': '1024'})
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False, follow_redirects=False) as client:
            return await core.resolve_redirect(client, 'https://cdn.115.com/start?c=0', '115', core.media_headers(req), validate)
    assert asyncio.run(run()) == ('https://second.115cdn.com/movie.mkv?c=0', True)
    assert len(observed) == 2


@pytest.mark.parametrize('query', ['c=1', 'c=2', 'c=0&c=1', 'f=3'])
def test_limited_or_cookie_link_not_probed(query):
    url = 'https://cdn.115.com/movie?' + query
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: pytest.fail('probe forbidden'))) as c:
            return await core.resolve_redirect(c, url, '115', {}, validate)
    assert asyncio.run(run()) == (url, False)


@pytest.mark.parametrize('status', [401, 403, 404, 405, 416, 429, 501, 502])
def test_non_success_head_keeps_initial_url_without_cache(status):
    url = 'https://cdn.115.com/movie?c=0'
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(status))) as c:
            return await core.resolve_redirect(c, url, '115', {}, validate)
    assert asyncio.run(run()) == (url, False)


def test_invalid_redirect_rejected_before_network():
    calls = []
    def handler(r):
        calls.append(r)
        return httpx.Response(302, headers={'Location': 'http://internal.example/secret'})
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await core.resolve_redirect(c, 'https://cdn.115.com/start', '115', {}, validate)
    with pytest.raises(ValueError):
        asyncio.run(run())
    assert len(calls) == 1


@pytest.mark.parametrize('headers', [{'Location': 'https://second.115cdn.com/movie?c=1'}, {'Location': 'https://second.115cdn.com/movie?f=3'}, {'Location': 'https://second.115cdn.com/movie', 'Set-Cookie': 'provider=1'}])
def test_follow_does_not_consume_client_chain(headers):
    calls = []
    def handler(r):
        calls.append(r)
        return httpx.Response(302, headers=headers)
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await core.resolve_redirect(c, 'https://cdn.115.com/start', '115', {}, validate)
    assert asyncio.run(run()) == ('https://cdn.115.com/start', False)
    assert len(calls) == 1


def test_network_timeout_does_not_force_relay():
    def handler(r):
        raise httpx.ReadTimeout('fixture', request=r)
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await core.resolve_redirect(c, 'https://cdn.115.com/movie', '115', {}, validate)
    assert asyncio.run(run()) == ('https://cdn.115.com/movie', False)


@pytest.mark.parametrize('source,filename,expected', [({'Id':'source2','Container':'mov,mp4,m4a'}, 'movie.mp4', '.mp4'), ({'Id':'source2','Container':'mkv'}, None, '.mkv'), ({'Id':'source2','Container':'../evil'}, None, ''), ({'Id':'source2','Container':'flac','Type':'Audio'}, None, '.flac'), ({'Id':'source2','Name':'Movie (version).iso'}, None, '.iso')])
def test_native_stream_extension_and_id(source,filename,expected):
    url = core.stream_url('123', source, 'test+token', filename=filename, prefix='/emby', session='session')
    parsed = urlsplit(url)
    kind = 'audio' if source.get('Type') == 'Audio' else 'videos'
    assert parsed.path == f'/emby/{kind}/123/stream{expected}'
    assert parse_qs(parsed.query) == {'Static':['true'],'MediaSourceId':['source2'],'api_key':['test+token'],'PlaySessionId':['session']}


@pytest.mark.parametrize('host', ['media.example:8097', '[2001:db8::1]:8097', 'warp.example:8097'])
def test_connected_origin_ignores_forwarded_host(host):
    assert core.client_origin(request(host=host)) == 'http://'+host


@pytest.mark.parametrize('scheme', ['potplayer','vlc','vlc-x-callback','intent','iina','infuse','mpv-handler','nplayer-mac','nplayer-http','nplayer-https','omniplayer','figplayer','senplayer','filebox','stellar','ddplay'])
def test_external_only_signed_player_schemes(scheme):
    secret = b'x'*32
    encoded = 'test-encoded'
    sig = core.external_signature(secret, encoded)
    assert core.valid_external_link(secret, encoded, sig, scheme+'://test')
    assert not core.valid_external_link(secret, encoded+'x', sig, scheme+'://test')
    assert not core.valid_external_link(secret, encoded, sig, 'https://arbitrary.example/')
    assert not core.valid_external_link(secret, encoded, sig, scheme+':\r\nfixture')


class Boundary:
    policy_errors = (ValueError, TypeError)
    validate_url = staticmethod(validate)
    def __init__(self, *, location='https://cdn.115.com/start?c=0', status=302):
        self.cache = OrderedDict()
        self.pending = {}
        self.calls = 0
        self.source_calls = 0
        self.location = location
        self.status = status
        self.stamp = 'account'
    def playback_context(self, req, item, name):
        return ('test-token', 'source2') if name else None
    def cache_key(self, req, key, item, sid):
        return key, item, sid, req.headers['user-agent'], core.device_digest(req)
    def cached_url(self, key):
        return self.cache.get(key)
    async def source_for(self, req, item, sid, key, cache_key):
        self.source_calls += 1
        assert sid == 'source2'
        return ('original', '/d/signed/source2', '115'), None
    def provider_stamp(self, ref):
        return self.stamp
    async def download_link(self, ref, headers):
        self.calls += 1
        assert ref[1] == '/d/signed/source2'
        assert headers['Range'].startswith('bytes=8589934592')
        assert 'Authorization' not in headers and 'Cookie' not in headers
        await asyncio.sleep(0)
        return SimpleNamespace(status_code=self.status, headers={'Location':self.location})
    def remember_url(self, key, location, ref, stamp, expires):
        self.cache[key] = location


def test_single_pipeline_concurrent_large_ranges():
    obj = Boundary()
    probes = []
    def handler(r):
        probes.append(r)
        return httpx.Response(302, headers={'location':'https://second.115cdn.com/movie?c=0'}) if len(probes)==1 else httpx.Response(206)
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await asyncio.gather(*[core.try_media_response(request(), '123','stream.mkv',obj,cdn_client=client) for _ in range(8)])
    responses = asyncio.run(run())
    assert all(r.status_code == 302 and r.headers['location'] == 'https://second.115cdn.com/movie?c=0' for r in responses)
    assert obj.calls == 1 and obj.source_calls == 1 and len(probes)==2 and not obj.pending


def test_provider_auth_failure_no_probe():
    obj = Boundary(status=409)
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: pytest.fail('probe forbidden'))) as client:
            return await core.try_media_response(request(), '123','stream',obj,cdn_client=client)
    assert asyncio.run(run()).status_code == 409
    assert not obj.cache and not obj.pending


def test_limited_url_no_cache_even_after_concurrent_requests():
    obj = Boundary(location='https://cdn.115.com/movie?c=1')
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: pytest.fail('probe forbidden'))) as client:
            for _ in range(2):
                assert (await core.try_media_response(request(),'123','stream',obj,cdn_client=client)).status_code == 302
    asyncio.run(run())
    assert obj.calls == 2 and not obj.cache


@pytest.mark.parametrize('range_value,expected', [(None,'NONE'), ('bytes=0-','FROM_START'), ('bytes=8589934592-8589935615','SEEK'), ('bytes=-4096','SUFFIX'), ('bytes=0-1,8-9','MULTI'), ('bad','INVALID')])
def test_redacted_range_kind(range_value, expected):
    assert core.range_kind(range_value) == expected


@pytest.mark.parametrize('status,headers,expected', [
    (206, {'Content-Range':'bytes 8589934592-8589935615/68719476736'}, 'PARTIAL'),
    (206, {'Content-Range':'bytes 0-1023/68719476736'}, 'MISMATCH'),
    (206, {}, 'MISSING_OR_INVALID'),
    (200, {}, 'IGNORED'),
    (416, {'Content-Range':'bytes */68719476736'}, 'UNSATISFIABLE'),
    (403, {}, 'UNCONFIRMED'),
])
def test_redacted_head_range(status, headers, expected, caplog):
    core.log_head_response(httpx.Response(status, headers=headers), {'Range':'bytes=8589934592-8589935615'})
    assert 'EMBY302_CDN_HEAD_RANGE='+expected in caplog.text


@pytest.mark.parametrize('missing', [False, True])
def test_empty_user_agent_survives_gateway_and_cdn(missing):
    req = request(ua='')
    if missing:
        req.scope['headers'] = [(k,v) for k,v in req.scope['headers'] if k!=b'user-agent']
    obj = Boundary()
    obj.cache_key = lambda req,key,item,sid: (key,item,sid,req.headers.get('user-agent',''))
    seen = []
    async def download(ref, headers):
        seen.append(headers['User-Agent'])
        return SimpleNamespace(status_code=302, headers={'Location':'https://cdn.115.com/movie?c=0&f=1'})
    obj.download_link = download
    def probe(req):
        seen.append(req.headers.get('user-agent'))
        return httpx.Response(206, headers={'Content-Range':'bytes 8589934592-8589935615/68719476736'})
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
            return await core.try_media_response(req,'123','stream.mkv',obj,cdn_client=client)
    assert asyncio.run(run()).status_code == 302
    assert seen == ['', '']


def test_duplicate_user_agent_rejected_before_cache():
    req = request()
    req.scope['headers'].append((b'user-agent',b'other'))
    obj = Boundary()
    assert asyncio.run(core.try_media_response(req,'123','stream.mkv',obj)).status_code == 400
    assert obj.calls == 0
