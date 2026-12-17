import copy
import json
from pathlib import Path
import pytest
from isolated_package import load_module
m = load_module("core.api.media_view")

ORIGIN = 'http://moviepilot:9527'

def link(drive, ident='one'):
    return ORIGIN + '/d/v1/' + drive + '/' + 'a'*32 + '/' + ident + '/' + 'b'*64

@pytest.fixture
def data(tmp_path):
    a, b = link('115'), link('quark', 'two')
    path = str(tmp_path / 'Movie.strm')
    Path(path).write_text(a)
    lookup = {a:'Movie.4K.mkv', b:'Movie.1080p.mp4'}
    def read_local(p): return a if p == path else None
    return a, b, path, lookup, read_local


def rewrite(payload, data):
    a,b,path,lookup,read_local = data
    return m.rewrite_metadata(payload, origin=ORIGIN, route='d', read_local=read_local, lookup=lookup.get)


@pytest.mark.parametrize('wrap',[lambda v:v,lambda v:{'Items':[v]},lambda v:[v],lambda v:{'SearchHints':[v]},lambda v:{'NowPlayingItem':v}])
def test_catalog_hides_signed_links_and_keeps_real_fields(data, wrap):
    a,b,path,_,_=data
    real = {'Id':'s1','Path':a,'EncoderPath':a,'ProbePath':a,'Name':a,'SupportsDirectPlay':True,
            'SupportsDirectStream':True,'DirectStreamUrl':'/Videos/1/stream?Static=true',
            'Container':'mkv','Bitrate':123,'RequiredHttpHeaders':{'Cookie':'fixture'},
            'MediaStreams':[{'Type':'Video','Codec':'hevc','Width':3840,'Height':2160}, {'Type':'Audio','Codec':'aac'}]}
    other = {'Id':'s2','Path':b,'SupportsDirectPlay':True,'Container':'mp4'}
    item = {'Id':'1','Name':'Movie','Path':path,'MediaSources':[real,other]}
    payload=wrap(item)
    assert rewrite(payload,data)
    assert real['Name']=='Drive-115 - Movie.4K.mkv' and real['Path']=='Drive-115 - Movie.4K.mkv'
    assert other['Name']=='Drive-Quark - Movie.1080p.mp4'
    assert other['Path']=='Drive-Quark - Movie.1080p.mp4'
    assert real['Container']=='mkv' and real['Bitrate']==123 and real['MediaStreams'][0]['Width']==3840
    assert real['SupportsDirectPlay'] is False and real['SupportsDirectStream'] is True
    assert real['DirectStreamUrl']=='/Videos/1/stream?Static=true'
    assert 'RequiredHttpHeaders' not in real
    assert ORIGIN not in json.dumps(payload)
    assert item['Name']=='Movie'


def test_native_and_external_sources_untouched(data):
    obj={'Items':[{'Name':'A','MediaSources':[{'Path':'https://example.test/a.mkv','Name':'A','SupportsDirectPlay':True}, {'Path':'/media/B.mp4','Name':'B','Container':'mp4'}]}]}
    before=copy.deepcopy(obj)
    assert not rewrite(obj,data) and obj==before


def test_missing_index_uses_real_local_strm_name_without_faking_codec(data):
    a,b,path,lookup,read_local=data
    obj={'Name':'Title','Path':path,'MediaSources':[{'Id':'s','Path':a,'SupportsDirectPlay':True}]}
    assert m.rewrite_metadata(obj,origin=ORIGIN,route='d',read_local=read_local,lookup=lambda _:None)
    src=obj['MediaSources'][0]
    assert src['Name']=='Drive-115 - Movie.strm'
    assert 'Container' not in src and 'MediaStreams' not in src


def test_local_strm_source_accepted_without_cross_source_match(data):
    a,b,path,_,read_local=data
    for value in [a,path]:
        assert m.verified_source({'Path':path},{'Path':value},read_local,lambda v:v)==a
        assert m.source_matches({'Path':value},a,read_local)
    for value in [b,'https://example.test/a.mkv','/not/found.strm']:
        assert m.verified_source({'Path':path},{'Path':value},read_local,lambda v:v) is None


def test_names_index_private_and_updates(tmp_path,data):
    a,b,path,names,_=data
    m.save_names(tmp_path,names)
    index=tmp_path/'strm-media-names.sqlite3'
    assert index.stat().st_mode&0o777==0o600
    assert a.encode() not in index.read_bytes() and b.encode() not in index.read_bytes()
    with m.name_lookup(tmp_path) as get:
        assert get(a)==names[a] and get(b)==names[b] and get(link('115','unknown')) is None
    m.save_names(tmp_path,{a:'renamed.mkv'})
    with m.name_lookup(tmp_path) as get: assert get(a)=='renamed.mkv'


def test_index_rejects_symlink(tmp_path,data):
    a,b,path,names,_=data
    target=tmp_path/'other';target.write_text('keep')
    (tmp_path/'strm-media-names.sqlite3').symlink_to(target)
    with pytest.raises(OSError): m.save_names(tmp_path,names)
    with m.name_lookup(tmp_path) as get: assert get(a) is None
    assert target.read_text()=='keep'


@pytest.mark.parametrize('method,path,expected',[
 ('GET','/emby/Users/user/Items/id',True),('GET','/Items',True),('GET','/Shows/1/Episodes',True),
 ('GET','/emby/Items/Resume',True),('GET','/Videos/1/stream',False),('POST','/Sessions/Playing/Progress',False),
 ('DELETE','/Items/1',False),('GET','/System/Info/Public',False)])
def test_catalog_route(method,path,expected): assert m.catalog_route(method,path)==expected
