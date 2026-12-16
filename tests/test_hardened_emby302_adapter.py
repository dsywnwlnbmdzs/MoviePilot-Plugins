import asyncio
import contextlib
import copy
import importlib.util
import json
import sys
import types
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import urlsplit, parse_qs

import httpx
import pytest
from starlette.requests import Request


@pytest.fixture
def adapter(monkeypatch):
    prefix = '_test_emby302'
    for name in (prefix, prefix+'.utils', prefix+'.core', prefix+'.core.api'):
        package = types.ModuleType(name)
        package.__path__ = []
        monkeypatch.setitem(sys.modules, name, package)
    def register(suffix, **attrs):
        name = prefix + suffix
        module = types.ModuleType(name)
        module.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, name, module)
    class ScopeError(ValueError):
        pass
    class DownloadPolicyError(ValueError):
        pass
    def parse_path(route, path):
        if path == '/d/v1/115/test/signed/reference':
            return '115', 'test', 'signed', 'reference'
        if path == '/d/v1/quark/test/second/reference':
            return 'quark', 'test', 'second', 'reference'
        raise ScopeError()
    def resolve_path(key, route, path, registry):
        drive, _, file_id, _ = parse_path(route, path)
        if key != b'x'*32:
            raise ScopeError()
        return registry[drive], file_id
    def validate_url(url, drive):
        if (drive, url) not in {('115', 'https://cdn.115.com/test'),
                                ('quark', 'https://drive.quark.cn/test')}:
            raise DownloadPolicyError()
    @contextlib.contextmanager
    def name_lookup(*args, **kwargs):
        yield lambda value: ('movie.mkv', 123)
    register('.utils.account_strm', parse_path=parse_path, resolve_path=resolve_path, ScopeError=ScopeError)
    register('.utils.download_guard', validate_url=validate_url, DownloadPolicyError=DownloadPolicyError)
    register('.utils.scoped_scan', safe_name=lambda n: bool(n))
    register('.core.api.media_view', name_lookup=name_lookup, rewrite_metadata=Mock(), media_size=lambda n: n)
    register('.core.api.strm_proxy', StrmProxyApi=object)
    repo = Path(__file__).resolve().parents[1]
    vendor = repo / 'plugins.v2/cloudsubscribe/vendor'
    for suffix, directory in (('.vendor', vendor), ('.vendor.embyreverseproxy', vendor / 'embyreverseproxy')):
        package = types.ModuleType(prefix + suffix)
        package.__path__ = [str(directory)]
        monkeypatch.setitem(sys.modules, prefix + suffix, package)
    for suffix in ('.vendor.embyreverseproxy.playback_core', '.vendor.embyreverseproxy.upstream_proxy', '.vendor.embyreverseproxy.external_players'):
        monkeypatch.delitem(sys.modules, prefix + suffix, raising=False)
    source = repo / 'plugins.v2/cloudsubscribe/core/api/emby302.py'
    name = prefix + '.core.api.emby302'
    spec = importlib.util.spec_from_file_location(name, source)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    monkeypatch.delenv('CS_EMBY_TRUST_HEADER_REDIRECT', raising=False)
    return module


def request(path='/videos/123/stream', query='api_key=test-token&Static=true&MediaSourceId=source1', headers=()):
    return Request({'type': 'http', 'method': 'GET', 'path': path, 'query_string': query.encode(),
                    'headers': [(b'user-agent', b'fixture-player'), *headers], 'scheme': 'http',
                    'server': ('fixture', 8097)})


def source(**updates):
    return {'Id': 'source1', 'ItemId': '123', 'Path': 'http://old-origin:9527/d/v1/115/test/signed/reference',
            'SupportsDirectPlay': False, 'SupportsDirectStream': False, **updates}


def setup(adapter, sources=None, status=200, location='https://cdn.115.com/test', resolver_status=302):
    data = {'MediaSources': [source()] if sources is None else sources, 'PlaySessionId': 'session1'}
    calls = []
    def handler(req):
        calls.append(req)
        assert req.url.host == 'emby'
        assert req.headers['x-emby-token'] == 'test-token'
        return httpx.Response(status, json=data)
    api = Mock()
    api.handle_request.return_value = types.SimpleNamespace(status_code=resolver_status, headers={'Location': location})
    owner = types.SimpleNamespace(_scoped_strm_key=b'x'*32, _cloud_drive_registry={'115': types.SimpleNamespace(playback_scope='fixture'),
                                                                                      'quark': types.SimpleNamespace(playback_scope='quark-fixture')},
                                  _get_component=lambda cls: api, get_data_path=lambda: '/tmp')
    obj = adapter.ManagedPlayback(owner, 'http://emby:8096', 'd', '/strm', 'http://moviepilot:9527',
                                  lambda root, path: None, transport=httpx.MockTransport(handler))
    return obj, api, calls, data


@pytest.mark.parametrize('name', ['stream','stream.mkv','original','original.mkv'])
def test_signed_static_redirect_ignores_false_probe_flags(adapter, name):
    obj, api, calls, _ = setup(adapter)
    response = asyncio.run(obj.redirect(request('/videos/123/'+name), '123', name))
    assert response.status_code == 302
    assert response.headers['location'] == 'https://cdn.115.com/test'
    assert len(calls) == 1
    api.handle_request.assert_called_once_with({}, 'HEAD', {'User-Agent': 'fixture-player'},
                                              scoped_path='/d/v1/115/test/signed/reference', redirect_only=True)


def test_force_direct_for_verified_source(adapter):
    obj, api, calls, data = setup(adapter)
    def force(data, item):
        for s in data['MediaSources']:
            s['SupportsDirectPlay'] = True
            s['DirectStreamUrl'] = f'/videos/{item}/stream?Static=true&MediaSourceId=source1'
    asyncio.run(obj.prepare_info(request(), data, '123', b'{"EnableDirectPlay":false,"EnableDirectStream":false}', force))
    assert data['MediaSources'][0]['SupportsDirectPlay']
    assert 'api_key=test-token' in data['MediaSources'][0]['DirectStreamUrl']
    assert data['MediaSources'][0]['Size'] == 123
    api.handle_request.assert_not_called()


@pytest.mark.parametrize('name,query', [
    ('stream', 'Static=false'), ('stream', 'VideoCodec=h264&AudioCodec=aac'),
    ('stream.mkv', 'StartTimeTicks=12345&MaxStreamingBitrate=1000000'),
    ('stream.mp4', 'MediaSourceId=source1'), ('original', ''),
    ('master.m3u8', 'VideoCodec=h264'), ('video.unknown', 'Static=false'),
])
def test_ddsrem_media_route_ignores_custom_static_restrictions(adapter, name, query):
    obj, api, calls, _ = setup(adapter)
    req = request('/videos/123/'+name, query='api_key=test-token&'+query)
    assert asyncio.run(obj.redirect(req, '123', name)).status_code == 302
    api.handle_request.assert_called_once()


@pytest.mark.parametrize('path', ['/items/123/download', '/emby/items/123/file', '/sync/jobitems/123/file'])
def test_download_authorization_stays_native(adapter, path):
    obj, api, calls, _ = setup(adapter)
    assert asyncio.run(obj.redirect(request(path), '123', '')) is None
    assert not calls
    api.handle_request.assert_not_called()


@pytest.mark.parametrize('sources', [[source(Path='https://invalid.example/forged')], [source(RequiresOpening=True)]])
def test_invalid_reference(adapter, sources):
    obj, api, calls, _ = setup(adapter, sources)
    assert asyncio.run(obj.redirect(request(query='api_key=test-token&Static=true'), '123', 'stream')) is None
    api.handle_request.assert_not_called()


def test_multiple_sources_never_skip_emby_first_source(adapter):
    obj, api, calls, _ = setup(adapter, [source(Path='https://invalid.example/forged'), source(Id='other')])
    assert asyncio.run(obj.redirect(request(query='api_key=test-token'), '123', 'stream')) is None
    api.handle_request.assert_not_called()


def test_explicit_source_id_never_falls_back_to_other_source(adapter):
    obj, api, calls, _ = setup(adapter, [source(Path='https://invalid.example/forged'), source(Id='other')])
    assert asyncio.run(obj.redirect(request(), '123', 'stream')) is None
    api.handle_request.assert_not_called()


def test_auth_header_redirects_by_default_without_forwarding_credentials(adapter):
    obj, api, calls, _ = setup(adapter)
    response = asyncio.run(obj.redirect(request(headers=((b'x-emby-token', b'test-token'),)), '123', 'stream'))
    assert response.status_code == 302
    assert response.headers['location'] == 'https://cdn.115.com/test'
    assert len(calls) == 1
    api.handle_request.assert_called_once_with({}, 'HEAD', {'User-Agent': 'fixture-player'},
                                              scoped_path='/d/v1/115/test/signed/reference', redirect_only=True)


def test_auth_header_blocked_without_relay_when_strict(adapter, monkeypatch):
    monkeypatch.setenv('CS_EMBY_TRUST_HEADER_REDIRECT', '0')
    obj, api, calls, _ = setup(adapter)
    response = asyncio.run(obj.redirect(request(headers=((b'x-emby-token',b'test-token'),)), '123', 'stream'))
    assert response.status_code == 409
    api.handle_request.assert_not_called()


def test_bad_provider_url(adapter):
    obj, api, calls, _ = setup(adapter, location='http://unapproved.example/test')
    assert asyncio.run(obj.redirect(request(), '123', 'stream')).status_code == 502


def test_provider_needs_headers_no_relay(adapter):
    obj, api, calls, _ = setup(adapter, resolver_status=409)
    assert asyncio.run(obj.redirect(request(), '123', 'stream')).status_code == 409
    assert api.handle_request.call_args.kwargs['redirect_only'] is True


def test_unauthenticated_no_lookup(adapter):
    obj, api, calls, _ = setup(adapter)
    assert asyncio.run(obj.redirect(request(query='Static=true'), '123', 'stream')) is None
    assert not calls
    api.handle_request.assert_not_called()


def test_cache_reuses_authenticated_redirect(adapter):
    obj, api, calls, _ = setup(adapter)
    async def run():
        for _ in range(3):
            assert (await obj.redirect(request(), '123', 'stream')).status_code == 302
    asyncio.run(run())
    assert len(calls) == 1
    api.handle_request.assert_called_once()


def test_concurrent_requests_share_lookup(adapter):
    obj, api, calls, _ = setup(adapter)
    async def run():
        responses = await asyncio.gather(*[obj.redirect(request(), '123', 'stream') for _ in range(8)])
        assert all(r.status_code == 302 for r in responses)
    asyncio.run(run())
    assert len(calls) == 1
    api.handle_request.assert_called_once()
    assert not obj.pending


def test_cache_invalidated_on_provider_change(adapter):
    obj, api, calls, _ = setup(adapter)
    async def run():
        assert (await obj.redirect(request(), '123', 'stream')).status_code == 302
        obj.owner._cloud_drive_registry['115'] = types.SimpleNamespace(playback_scope='new')
        assert (await obj.redirect(request(), '123', 'stream')).status_code == 302
    asyncio.run(run())
    assert len(calls) == 2
    assert api.handle_request.call_count == 2


def test_cache_isolated_by_user_agent(adapter):
    obj, api, calls, _ = setup(adapter)
    async def run():
        assert (await obj.redirect(request(), '123', 'stream')).status_code == 302
        req = request()
        req.scope['headers'] = [(b'user-agent', b'other-player')]
        assert (await obj.redirect(req, '123', 'stream')).status_code == 302
    asyncio.run(run())
    assert len(calls) == 2


def test_cache_isolated_by_token(adapter):
    obj, api, calls, _ = setup(adapter)
    async def run():
        req = request()
        assert (await obj.redirect(req, '123', 'stream')).status_code == 302
        assert obj.cached_url(obj.cache_key(req, 'another-token', '123', 'source1')) is None
    asyncio.run(run())


def test_expired_cache_not_reused(adapter, monkeypatch):
    obj, api, calls, _ = setup(adapter)
    now = [1000.]
    monkeypatch.setattr(adapter, 'monotonic', lambda: now[0])
    async def run():
        assert (await obj.redirect(request(), '123', 'stream')).status_code == 302
        now[0] += 91
        assert (await obj.redirect(request(), '123', 'stream')).status_code == 302
    asyncio.run(run())
    assert len(calls) == 2


def prime(obj, data, req=None, body=b'{}'):
    def force(data, item):
        for source in data['MediaSources']:
            source['DirectStreamUrl'] = f'/videos/{item}/stream?Static=true&MediaSourceId={source["Id"]}'
    # The server sends independent JSON objects on subsequent requests.
    return obj.prepare_info(req or request(query='api_key=test-token'), copy.deepcopy(data), '123', body, force)


def test_source_cache_skips_duplicate_playbackinfo(adapter, caplog):
    obj, api, calls, data = setup(adapter)
    async def run():
        await prime(obj, data)
        assert (await obj.redirect(request(), '123', 'stream')).status_code == 302
    asyncio.run(run())
    assert not calls
    api.handle_request.assert_called_once()
    assert 'EMBY302=SOURCE_CACHE_HIT' in caplog.text


def test_source_cache_exact_version_cross_user_agent(adapter):
    obj, api, calls, data = setup(adapter)
    async def run():
        await prime(obj, data)
        req = request()
        req.scope['headers'] = [(b'user-agent', b'other-player')]
        assert (await obj.redirect(req, '123', 'stream')).status_code == 302
    asyncio.run(run())
    assert not calls
    assert api.handle_request.call_args.args[2] == {'User-Agent': 'other-player'}


def test_source_cache_no_token_or_other_token(adapter):
    obj, api, calls, data = setup(adapter)
    async def run():
        await prime(obj, data)
        req = request()
        assert obj.cached_source(obj.cache_key(req, 'another-token', '123', 'source1')) is None
        assert await obj.redirect(request(query='Static=true'), '123', 'stream') is None
    asyncio.run(run())
    assert not calls
    api.handle_request.assert_not_called()


def test_source_cache_expiry_caps_url_lifetime(adapter, monkeypatch):
    obj, api, calls, data = setup(adapter)
    now = [1000.]
    monkeypatch.setattr(adapter, 'monotonic', lambda: now[0])
    async def run():
        await prime(obj, data)
        now[0] += 290
        assert (await obj.redirect(request(), '123', 'stream')).status_code == 302
        assert not calls
        now[0] += 11
        assert (await obj.redirect(request(), '123', 'stream')).status_code == 302
    asyncio.run(run())
    assert len(calls) == 1
    assert api.handle_request.call_count == 2


def test_source_cache_reuses_after_url_expires(adapter, monkeypatch):
    obj, api, calls, data = setup(adapter)
    now = [1000.]
    monkeypatch.setattr(adapter, 'monotonic', lambda: now[0])
    async def run():
        await prime(obj, data)
        assert (await obj.redirect(request(), '123', 'stream')).status_code == 302
        now[0] += 91
        assert (await obj.redirect(request(), '123', 'stream')).status_code == 302
    asyncio.run(run())
    assert not calls
    assert api.handle_request.call_count == 2


def test_source_cache_drops_old_account(adapter):
    obj, api, calls, data = setup(adapter)
    async def run():
        await prime(obj, data)
        obj.owner._cloud_drive_registry['115'] = types.SimpleNamespace(playback_scope='new')
        assert (await obj.redirect(request(), '123', 'stream')).status_code == 302
    asyncio.run(run())
    assert len(calls) == 1


def test_source_cache_targeted_response_never_primes_default(adapter):
    obj, api, calls, data = setup(adapter)
    async def run():
        await prime(obj, data, request())
        req = request(query='api_key=test-token')
        assert obj.cached_source(obj.cache_key(req, 'test-token', '123', '')) is None
        assert (await obj.redirect(req, '123', 'stream')).status_code == 302
    asyncio.run(run())
    assert len(calls) == 1


def test_source_cache_non_playback_is_not_authorization(adapter):
    obj, api, calls, data = setup(adapter)
    async def run():
        await prime(obj, data, body=b'{"IsPlayback":false}')
        assert not obj.sources
        assert (await obj.redirect(request(), '123', 'stream')).status_code == 302
    asyncio.run(run())
    assert len(calls) == 1


def test_new_playbackinfo_invalidates_removed_source(adapter):
    obj, api, calls, data = setup(adapter)
    async def run():
        await prime(obj, data)
        assert (await obj.redirect(request(), '123', 'stream')).status_code == 302
        await prime(obj, {'MediaSources': []})
        assert not obj.sources
        assert not obj.cache
    asyncio.run(run())


def test_source_cache_duplicate_source_id_not_cached(adapter):
    obj, api, calls, data = setup(adapter, [source(), source()])
    asyncio.run(prime(obj, data))
    assert not obj.sources


QUARK_PATH = '/d/v1/quark/test/second/reference'


def quark_source():
    return source(Id='other', Path='http://old-origin:9527'+QUARK_PATH)


def enable_both_drives(api):
    def resolve(*args, **kwargs):
        location = ('https://drive.quark.cn/test' if kwargs['scoped_path'] == QUARK_PATH
                    else 'https://cdn.115.com/test')
        return types.SimpleNamespace(status_code=302, headers={'Location': location})
    api.handle_request.side_effect = resolve


@pytest.mark.parametrize('cached', [False, True])
def test_explicit_second_disk_remains_emby_choice(adapter, cached):
    obj, api, calls, data = setup(adapter, [source(), quark_source()])
    enable_both_drives(api)
    async def run():
        if cached:
            await prime(obj, data)
        req = request(query='api_key=test-token&MediaSourceId=other')
        response = await obj.redirect(req, '123', 'stream')
        assert response.headers['location'] == 'https://drive.quark.cn/test'
        assert [s['Id'] for s in data['MediaSources']] == ['source1', 'other']
    asyncio.run(run())
    assert len(calls) == (0 if cached else 1)
    assert api.handle_request.call_args.kwargs['scoped_path'] == QUARK_PATH


@pytest.mark.parametrize('cached', [False, True])
def test_default_keeps_emby_order_not_preferred_disk(adapter, cached):
    obj, api, calls, data = setup(adapter, [quark_source(), source()])
    enable_both_drives(api)
    async def run():
        if cached:
            await prime(obj, data)
        response = await obj.redirect(request(query='api_key=test-token'), '123', 'stream')
        assert response.headers['location'] == 'https://drive.quark.cn/test'
    asyncio.run(run())
    assert len(calls) == (0 if cached else 1)
    assert api.handle_request.call_args.kwargs['scoped_path'] == QUARK_PATH


def test_cache_does_not_choose_later_valid_version(adapter):
    obj, api, calls, data = setup(adapter, [source(Path='https://invalid.example/forged'), quark_source()])
    enable_both_drives(api)
    async def run():
        await prime(obj, data)
        req = request(query='api_key=test-token')
        assert obj.cached_source(obj.cache_key(req, 'test-token', '123', '')) is None
        assert await obj.redirect(req, '123', 'stream') is None
        api.handle_request.assert_not_called()
        # An explicitly selected second version is still available.
        response = await obj.redirect(request(query='api_key=test-token&MediaSourceId=other'), '123', 'stream')
        assert response.headers['location'] == 'https://drive.quark.cn/test'
    asyncio.run(run())
    assert len(calls) == 1


def test_default_duplicate_id_does_not_resolve(adapter):
    obj, api, calls, _ = setup(adapter, [source(), source()])
    assert asyncio.run(obj.redirect(request(query='api_key=test-token'), '123', 'stream')) is None
    api.handle_request.assert_not_called()


def test_full_response_reordering_invalidates_default_url(adapter):
    obj, api, calls, data = setup(adapter, [source(), quark_source()])
    enable_both_drives(api)
    async def run():
        await prime(obj, data)
        req = request(query='api_key=test-token')
        assert (await obj.redirect(req, '123', 'stream')).headers['location'] == 'https://cdn.115.com/test'
        data['MediaSources'].reverse()
        await prime(obj, data)
        assert (await obj.redirect(req, '123', 'stream')).headers['location'] == 'https://drive.quark.cn/test'
    asyncio.run(run())
    assert not calls
    assert api.handle_request.call_count == 2


def test_targeted_response_invalidates_default_but_preserves_other_explicit(adapter):
    obj, api, calls, data = setup(adapter, [source(), quark_source()])
    enable_both_drives(api)
    async def run():
        await prime(obj, data)
        default_req = request(query='api_key=test-token')
        other_req = request(query='api_key=test-token&MediaSourceId=other')
        assert (await obj.redirect(default_req, '123', 'stream')).status_code == 302
        assert (await obj.redirect(other_req, '123', 'stream')).status_code == 302
        await prime(obj, {'MediaSources': [source(Path='https://invalid.example/forged')]}, request())
        default_key = obj.cache_key(default_req, 'test-token', '123', '')
        other_key = obj.cache_key(other_req, 'test-token', '123', 'other')
        assert obj.cached_url(default_key) is None
        assert obj.cached_source(default_key) is None
        assert obj.cached_url(other_key) == 'https://drive.quark.cn/test'
    asyncio.run(run())
    assert not calls


@pytest.mark.parametrize('host,scheme', [('lan.example:8097','http'), ('warp.example:8097','http'), ('[2001:db8::1]:8097','http'), ('media.example','https')])
def test_infuse_path_uses_connected_origin(adapter, host, scheme):
    obj, api, calls, data = setup(adapter)
    req = request(headers=((b'host', host.encode()), (b'x-forwarded-host', b'ignored.example')))
    req.scope['scheme'] = scheme
    def force(data, item):
        for ms in data['MediaSources']:
            ms['DirectStreamUrl'] = f'/videos/{item}/stream?Static=true&MediaSourceId={ms["Id"]}'
    async def run():
        await obj.prepare_info(req, data, '123', b'{}', force)
        source = data['MediaSources'][0]
        assert source['Path'].startswith(scheme+'://'+host+'/emby/cs-media/123/')
        assert source['Name'] == 'Drive-115 - movie.mkv'
        assert source['Size'] == 123
        assert source['Protocol'] == 'Http'
        assert source['IsRemote'] is True
        assert 'moviepilot:9527' not in source['Path']
        assert urlsplit(source['Path']).path.rsplit('/', 1)[-1] == 'Drive-115 - movie.mkv'
        assert not urlsplit(source['Path']).query
        assert urlsplit(source['DirectStreamUrl']).path == '/emby/videos/123/stream.mkv'
        # Infuse requests the absolute Path. The signed original was cached
        # before the DTO was rewritten, so no extra Emby round-trip is needed.
        p = urlsplit(source['DirectStreamUrl'])
        media_req = request(p.path, p.query, headers=((b'host', host.encode()),))
        assert (await obj.redirect(media_req, '123', 'stream')).status_code == 302
    asyncio.run(run())
    assert not calls
    assert api.handle_request.call_args.kwargs['scoped_path'] == '/d/v1/115/test/signed/reference'


def test_infuse_catalog_exact_version_paths(adapter):
    obj, api, calls, data = setup(adapter, [source(), quark_source()])
    data['Id'] = '123'
    data['Path'] = data['MediaSources'][1]['Path']
    req = request(headers=((b'host', b'warp.example:8097'),))
    obj.decorate(data, request=req)
    assert [s['Id'] for s in data['MediaSources']] == ['source1', 'other']
    for ms, drive in zip(data['MediaSources'], ['Drive-115', 'Drive-Quark']):
        assert ms['Path'] == drive + ' - movie.mkv'
        assert ms['Name'] == ms['Path']
        assert ms['Size'] == 123
        assert parse_qs(urlsplit(ms['DirectStreamUrl']).query)['MediaSourceId'] == [ms['Id']]
    assert data['Path'] == data['MediaSources'][1]['Path']
    assert not obj.sources
    assert not calls
    api.handle_request.assert_not_called()


def test_catalog_path_requires_authentication(adapter):
    obj, api, calls, data = setup(adapter)
    data['Id'] = '123'
    obj.decorate(data, request=request(query='', headers=((b'host', b'warp.example:8097'),)))
    # The metadata mask (mocked in this fixture) may hide the original Path,
    # but unauthenticated requests must never receive a generated playback URL.
    assert '/videos/123/stream?' not in data['MediaSources'][0]['Path']
    assert not obj.sources


def test_invalid_host_never_generates_absolute_path(adapter):
    req = request(headers=((b'host', b'evil.example@other.example'),))
    assert adapter.client_origin(req) is None


@pytest.mark.parametrize('query,cacheable', [
    ('c=0', True), ('c=', True), ('', True), ('c=1', False),
    ('c=2', False), ('c=0&c=1', False), ('c=unknown', False),
])
def test_115_concurrency_limited_urls_never_enter_gateway_cache(adapter, query, cacheable):
    obj, _, _, _ = setup(adapter)
    key = obj.cache_key(request(), 'test-token', '123', 'source1')
    ref = obj.reference(source())
    stamp = obj.provider_stamp(ref)
    obj.remember_url(key, 'https://cdn.115.com/test?' + query, ref, stamp)
    assert (key in obj.cache) is cacheable


def test_quark_unrelated_c_parameter_keeps_redirect_cache(adapter):
    obj, _, _, _ = setup(adapter, [quark_source()])
    key = obj.cache_key(request(), 'test-token', '123', 'other')
    ref = obj.reference(quark_source())
    obj.remember_url(key, 'https://drive.quark.cn/test?c=1', ref, obj.provider_stamp(ref))
    assert key in obj.cache


def test_iso_strm_source_preserves_iso_in_playback_info(adapter):
    obj, _, _, data = setup(adapter, sources=[source(Path='/strm/movie.iso.strm', Container='mkv', VideoType='VideoFile')])
    obj.read_strm = lambda root, path: 'http://old-origin:9527/d/v1/115/test/signed/reference'
    def force(data, item):
        data["MediaSources"][0]["SupportsDirectPlay"] = True
    asyncio.run(obj.prepare_info(request(), data, '123', b'', force))
    media = data["MediaSources"][0]
    assert media["Container"] == "iso"
    assert media["VideoType"] == "Iso"
    assert urlsplit(media["Path"]).path.endswith("/Drive-115 - movie.iso")
    assert media["Name"] == "Drive-115 - movie.iso"
    assert urlsplit(media["DirectStreamUrl"]).path.endswith("/stream.iso")


def test_iso_catalog_preserves_extension(adapter):
    obj, _, _, _ = setup(adapter)
    obj.read_strm = lambda root, path: 'http://old-origin:9527/d/v1/115/test/signed/reference'
    data = {'Id':'123', 'Type':'Movie', 'Path':'/strm/movie.iso.strm',
            'MediaSources':[source(Path='/strm/movie.iso.strm', Container='mkv')]}
    assert obj.decorate(data, request=request(), item_id='123')
    media = data["MediaSources"][0]
    assert media["Container"] == "iso"
    assert media["VideoType"] == "Iso"
    assert media["Path"] == "Drive-115 - movie.iso"
    assert media["Name"] == media["Path"]
    assert urlsplit(media["DirectStreamUrl"]).path.endswith("/stream.iso")
    assert data["Path"] == media["Path"]
