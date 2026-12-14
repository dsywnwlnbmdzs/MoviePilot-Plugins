"""Offline tests for queryless readable paths; no live credentials."""
import importlib.util
import unittest
from pathlib import Path
from urllib.parse import unquote, urlsplit

import httpx
from starlette.requests import Request

source = Path(__file__).resolve().parents[1] / "plugins.v2/cloudsubscribe/vendor/embyreverseproxy/named_media.py"
spec = importlib.util.spec_from_file_location("named_media_under_test", source)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
named_path, open_named_path = module.named_path, module.open_named_path
KEY = b'k' * 32
TOKEN = 'example-fixture-token'


class NamedMediaTest(unittest.TestCase):
    def test_round_trip(self):
        for name in ('movie.mkv', 'movie.iso', 'movie.mp4', '水之道 原盘.iso', 'film #1?.mkv', '片名%20.mkv'):
            with self.subTest(name=name):
                path = named_path(KEY, '123', 'source1', TOKEN, name)
                p = urlsplit(path)
                self.assertEqual(p.query, '')
                self.assertNotIn(TOKEN, path)
                _, _, _, item, ticket, filename = p.path.split('/')
                self.assertEqual(unquote(filename), name)
                self.assertEqual(open_named_path(KEY, item, ticket, unquote(filename)), ('source1', TOKEN))
                self.assertEqual(named_path(KEY, '123', 'source1', TOKEN, name), path)
                self.assertIsNone(open_named_path(KEY, '124', ticket, name))
                self.assertIsNone(open_named_path(KEY, item, ticket, name+'x'))
                self.assertIsNone(open_named_path(b'z'*32, item, ticket, name))
                bad = ('A' if ticket[0] != 'A' else 'B') + ticket[1:]
                self.assertIsNone(open_named_path(KEY, item, bad, name))

    def test_invalid_names(self):
        for name in ('', '.', '..', '/tmp/file', 'a\\b', 'a\nb', 'a\0b', 'x'*256):
            self.assertIsNone(named_path(KEY, '123', 'source1', TOKEN, name))

    def test_readable_infuse_names(self):
        for name in ('115 - 盗梦空间 [4K].iso', '夸克 - 电影.mkv',
                     'film #1? 100%.mkv', '片名%20.iso', 'a"<b>.mp4'):
            with self.subTest(name=name):
                path = named_path(KEY, '123', 'source1', TOKEN, name)
                readable = module.readable_iri(path)
                p = urlsplit(readable)
                self.assertEqual(p.query, '')
                self.assertEqual(p.fragment, '')
                item, ticket, filename = p.path.split('/')[-3:]
                self.assertEqual(unquote(filename), name)
                self.assertEqual(open_named_path(KEY, item, ticket, unquote(filename)), ('source1', TOKEN))
                self.assertEqual(httpx.URL(readable).path.rsplit('/', 1)[-1], name)
        path = named_path(KEY, '123', 'source1', TOKEN, '115 - 盗梦空间 [4K].iso')
        self.assertIn('盗梦空间 [4K].iso', module.readable_iri(path))
        self.assertEqual(module.readable_iri('/emby/videos/123/stream.iso?api_key=fixture'),
                         '/emby/videos/123/stream.iso?api_key=fixture')

    def test_client_family_and_catalog_display(self):
        for headers, query, expected in [
            ([(b'user-agent', b'Infuse/8.5.7')], b'', 'infuse'),
            ([(b'user-agent', b'SenPlayer/2')], b'', 'senplayer'),
            ([(b'x-emby-authorization', b'MediaBrowser Client="SenPlayer", Token="fixture"')], b'', 'senplayer'),
            ([(b'x-emby-client', b'SenPlayer')], b'', 'senplayer'),
            ([], b'X-Emby-Client=SenPlayer', 'senplayer'),
            ([(b'user-agent', b'CFNetwork/1')], b'', ''),
            ([(b'user-agent', b'Infuse/8'), (b'x-emby-client', b'SenPlayer')], b'', ''),
        ]:
            req = Request({'type': 'http', 'method': 'GET', 'path': '/emby/items/123',
                           'headers': headers, 'query_string': query})
            self.assertEqual(module.client_family(req), expected)
        self.assertEqual(module.client_family(None), '')
        name = '盗梦空间 [4K].iso'
        absolute = 'http://fixture/emby/cs-media/123/ticket/' + name
        self.assertEqual(module.catalog_display_path('senplayer', absolute, '115', name), '115 - ' + name)
        self.assertEqual(module.catalog_display_path('senplayer', absolute, 'quark', name), '夸克 - ' + name)
        self.assertEqual(module.catalog_display_path('infuse', absolute, '115', name), absolute)
        self.assertEqual(module.catalog_display_path('', absolute, '115', name), absolute)

    def test_version_binding(self):
        p1 = named_path(KEY, '123', 'source1', TOKEN, 'file.mkv')
        p2 = named_path(KEY, '123', 'source2', TOKEN, 'file.mkv')
        self.assertNotEqual(p1, p2)

    def test_reject_bad_input(self):
        self.assertIsNone(named_path(KEY, '..', 'source1', TOKEN, 'file.iso'))
        self.assertIsNone(named_path(KEY, '123', 'source1', 'a\nb', 'file.iso'))
        self.assertIsNone(open_named_path(KEY, '123', '!'*40, 'file.iso'))
        self.assertIsNone(named_path(b'test', '123', 'source1', TOKEN, 'file.iso'))
        self.assertIsNone(named_path(KEY, '123', 'source1', '"' * 2048, 'file.iso'))


if __name__ == '__main__':
    unittest.main()
