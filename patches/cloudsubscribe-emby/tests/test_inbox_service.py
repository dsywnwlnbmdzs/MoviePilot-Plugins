from contextlib import nullcontext
from dataclasses import dataclass
from enum import Enum
import importlib.util
from pathlib import Path
from threading import Event, Lock, RLock
from types import ModuleType, SimpleNamespace as NS
import sys
import pytest
from isolated_package import load_module, ROOT
from test_scoped_inbox import File, Reader, Mutation, _module as scoped_inbox


class MediaType(Enum):
    TV='TV'
    MOVIE='MOVIE'

class Cap:
    DIRECTORY_READ='reader'
    FILE_MUTATION='mutation'
    PLAYBACK_REFERENCE='reference'
    OFFLINE_TASKS='offline'


def module(monkeypatch, name, **kwargs):
    obj=ModuleType(name); obj.__path__=[]; obj.__dict__.update(kwargs)
    monkeypatch.setitem(sys.modules,name,obj)
    return obj


@pytest.fixture
def fixture(monkeypatch,tmp_path):
    for name in ('fixture','fixture.core','fixture.core.services','fixture.core.api','fixture.utils','fixture.handlers','fixture.handlers.notification','app','app.core','app.schemas','app.db'):
        module(monkeypatch,name)
    class NativeMeta:
        media_source = media_id = episode_group = None
        def __init__(self, title):
            self.org_string = title
        @property
        def name(self):
            return self.cn_name or self.en_name
    module(monkeypatch, 'app.core.metainfo', MetaInfo=NativeMeta)
    sub=NS(id=1,tmdb_id=123,type='TV',season=1,start_episode=1,total_episode=8)
    module(monkeypatch,'app.db',SessionFactory=lambda:nullcontext(None))
    module(monkeypatch,'app.db.subscribe_oper',SubscribeOper=lambda db:NS(list=lambda state:[sub]))
    module(monkeypatch,'app.log',logger=NS(info=lambda msg:None,warning=lambda msg:None))
    module(monkeypatch,'app.schemas.types',MediaType=MediaType)
    module(monkeypatch,'fixture.core.services.runtime',sync_lock=Lock())
    module(monkeypatch,'fixture.core.cloud',CloudDriveCapability=Cap)
    info=NS(tmdb_id=123,type=MediaType.TV,title='Show',original_title='Show',year='2024',number_of_seasons=1)
    module(monkeypatch,'fixture.core.media',recognize_media=lambda *a,**kw:info,tmdb_id_of=lambda x:getattr(x,'tmdb_id',None))
    module(monkeypatch,'fixture.core.api.media_view',save_names=lambda *a:None,
           episode_inventory=lambda *a,**kw:NS(save=lambda rows:None))
    monkeypatch.setitem(sys.modules,'fixture.utils.scoped_inbox',scoped_inbox)
    module(monkeypatch,'fixture.utils.account_strm',DRIVE_NAMES={'115':'Drive-115','quark':'Drive-Quark'},account_root=lambda r,d,b:r/('Drive-115' if d=='115' else 'Drive-Quark'),enabled=lambda:True,sign_path=lambda k,r,d,b,f,**kw:f'/{r}/{d}/{b}/{f}',playback_origin=lambda base,port:base)
    module(monkeypatch,'fixture.utils.strm',StrmGenerator=NS(with_port=lambda base,port:base,proxy_route_segment=lambda route:route))
    sys.modules['fixture.core.services'].__path__ = [str(ROOT / 'core/services')]
    module(monkeypatch, 'fixture.core.services.strm_naming', Recognizer=None,
           english_title=lambda info:info.original_title)
    for name in ('bt_naming', 'scan_lifecycle', 'cloud_routing'):
        monkeypatch.setitem(sys.modules, 'fixture.utils.' + name, load_module('utils.' + name))
    smart = load_module('utils.smart_strm')
    def write(root, provider, key, route, relative, item, value, **kwargs):
        assert kwargs['preserve_source_name']
        target = root / ('Drive-' + provider.key.capitalize()) / Path(*relative) / smart.output_name(item.name)
        target.parent.mkdir(parents=True,exist_ok=True)
        target.write_text(value)
        return target, 'created'
    module(monkeypatch,'fixture.utils.smart_strm',write_managed=write,
           output_name=smart.output_name, MediaName=smart.MediaName)
    spec=importlib.util.spec_from_file_location('fixture.core.services.inbox',Path(__file__).resolve().parents[3] / 'plugins.v2/cloudsubscribe/core/services/inbox.py')
    service=importlib.util.module_from_spec(spec);spec.loader.exec_module(service)
    monkeypatch.setattr(service.InboxNamer, "_request_identity", staticmethod(
        lambda source, prompt: dict(title="Show", original_title="Show", year="2024",
                                    media_type="tv", season=1, episode=1)))
    readers={d:Reader() for d in ('115','quark')}
    mutations={d:Mutation(r) for d,r in readers.items()}
    providers={}
    for drive in readers:
        caps={Cap.DIRECTORY_READ:readers[drive],Cap.FILE_MUTATION:mutations[drive],Cap.PLAYBACK_REFERENCE:NS(proxy_identifier='file_id',reference_values=lambda file:{'file_id':file.id})}
        providers[drive]=NS(key=drive,playback_binding=drive,require=caps.__getitem__,supports=lambda cap:False)
    config={'auto_inbox_enabled':True,'organize_after_transfer':True,'strm_generate_enabled':True,'strm_proxy_enabled':True,'strm_proxy_port':9527,'strm_base_url':'http://moviepilot:9527','strm_proxy_route':'d','local_resource_path':str(tmp_path),'media_server_refresh_enabled':True,'media_servers':['Emby'],'p115_transfer_path':'/in','p115_media_path':'/media','quark_transfer_path':'/in','quark_media_path':'/media'}
    notices=[]; updates=[]
    handler=NS(get_pending_finalize_tasks=lambda:[],_platform_target=lambda *a:('/media/TV','Show - S01E01.mkv'),_media_server_notifier=NS(notify=lambda **kw:notices.append(kw) or True))
    owner=NS(_applied_config=config,_enabled=True,_scoped_scan_lock=Lock(),_stop_event=Event(),_drive_manager=NS(registry=providers,_registration_lock=RLock()),_sync_handler=handler,_strm_proxy_server=NS(running=True),_cross_transfer_manager=NS(list=lambda active_only:[]),_scoped_strm_key=b'k'*32,chain=None,get_data_path=lambda:tmp_path,_subscribe_handler=NS(check_and_finish_subscribe=lambda *a:updates.append(a)))
    now=[1000];monkeypatch.setattr(service.time,'monotonic',lambda:now[0])
    return service,owner,readers,mutations,notices,updates,now


def test_both_drives_and_native_notifier(fixture,tmp_path):
    s,o,r,m,notices,updates,now=fixture
    first=s.run_inbox(o)
    assert first['drives']['115']['stable']==first['drives']['quark']['stable']==0
    now[0]+=301
    result=s.run_inbox(o)
    assert result['drives']['115']['moved']==result['drives']['quark']['moved']==1
    assert result['emby_refresh']=='targeted_notification_queued'
    assert (tmp_path/'Drive-115/TV/Show.2024.S01E01.strm').exists()
    assert (tmp_path/'Drive-Quark/TV/Show.2024.S01E01.strm').exists()
    assert len(notices)==2 and len(updates)==1
    now[0]+=301
    assert s.run_inbox(o)['drives']['115']['moved']==0


def test_pending_native_job_not_stolen(fixture):
    s,o,r,m,notices,updates,now=fixture
    o._sync_handler.get_pending_finalize_tasks=lambda:[{'fixture':True}]
    assert s.run_inbox(o)['status']=='native_tasks_pending'
    assert not any(v.calls for v in m.values())


def test_disabled_no_scan(fixture):
    s,o,r,m,notices,updates,now=fixture
    o._applied_config['auto_inbox_enabled']=False
    assert s.run_inbox(o)['status']=='disabled'


def test_failed_notification_falls_back(fixture,monkeypatch):
    s,o,r,m,notices,updates,now=fixture
    o._sync_handler._media_server_notifier.notify=lambda **kw:False
    calls=[]
    monkeypatch.setattr(s,'refresh_scanned_emby',lambda owner,changed:calls.append(changed) or ('requested' if changed else 'unchanged'))
    s.run_inbox(o);now[0]+=301
    assert s.run_inbox(o)['emby_refresh']=='requested'
    assert calls==[False,True]


def test_public_or_credential_url_rejected(fixture,monkeypatch):
    s,*_=fixture
    module(monkeypatch,'httpx',Client=lambda **kw:pytest.fail('network not permitted'))
    assert not s.request_emby_refresh('http://203.0.113.1:8096','fixture')
    assert not s.request_emby_refresh('http://emby:8096?api_key=x','fixture')
    assert not s.request_emby_refresh('http://name:pass@emby:8096','fixture')


def test_ai_failure_keeps_both_sources_even_with_legacy_toggle(fixture,monkeypatch,tmp_path):
    service,owner,readers,mutations,notices,updates,now=fixture
    owner._applied_config.update(auto_inbox_ai_naming=False, auto_inbox_ai_prompt='自定义规则')
    calls=[]
    def unavailable(source,tags,notes,prompt):
        calls.append(prompt)
        raise TimeoutError
    monkeypatch.setattr(service.InboxNamer, '_request', staticmethod(unavailable))
    for reader in readers.values():
        reader.files['/in'][0].name='Show.S01E01.2160p.mkv'
    service.run_inbox(owner)
    now[0]+=301
    result=service.run_inbox(owner)
    assert calls == ['自定义规则']
    for drive in readers:
        assert result['drives'][drive]['ai_deferred'] == 1
        assert not mutations[drive].calls
        assert readers[drive].files['/in'][0].name == 'Show.S01E01.2160p.mkv'
    assert not notices and not updates and not list(tmp_path.rglob('*.strm'))


def test_ai_success_preserves_episode_and_strm_name(fixture,monkeypatch,tmp_path):
    service,owner,readers,mutations,notices,updates,now=fixture
    def select(source,tags,notes,prompt):
        return {'tags':['2160p','HEVC'], 'notes':[]}
    monkeypatch.setattr(service.InboxNamer, '_request', staticmethod(select))
    for reader in readers.values():
        reader.files['/in'][0].name='Show.S01E01.2160p.HEVC.mkv'
    service.run_inbox(owner)
    now[0]+=301
    result=service.run_inbox(owner)
    for drive in readers:
        assert result['drives'][drive]['ai_named'] == 1
        name='Show.2024.S01E01.2160p.HEVC'
        assert mutations[drive].calls == [('1','/media/TV',name+'.mkv')]
        assert (tmp_path/('Drive-'+drive.capitalize())/'TV'/(name+'.strm')).exists()


def test_ai_identity_uses_native_meta_for_numbered_007_movie(fixture,monkeypatch):
    service,owner,readers,mutations,notices,updates,now=fixture
    from types import SimpleNamespace
    movie=SimpleNamespace(tmdb_id=1001,type=MediaType.MOVIE,title='幽灵党',
                          original_title='Spectre',en_title='Spectre',year='2015',
                          number_of_seasons=0,genre_ids=[])
    calls=[]
    def recognize(chain,meta=None,mtype=None,**kwargs):
        assert isinstance(meta, service.MetaInfo)
        assert meta.media_source is meta.media_id is meta.episode_group is None
        assert meta.type == mtype == MediaType.MOVIE
        assert meta.org_string == meta.name == '幽灵党'
        assert meta.en_name == 'Spectre' and meta.year == '2015'
        assert meta.begin_episode is meta.begin_season is None
        calls.append((meta,mtype))
        return movie
    monkeypatch.setattr(service,'recognize_media',recognize)
    class AI:
        def identify(self,source):
            assert source.startswith('007.')
            return {'title':'幽灵党','original_title':'Spectre','year':'2015',
                    'media_type':'movie','season':None,'episode':None}
    owner.chain=object()
    owner._sync_handler.build_transient_media_target=lambda payload,episodes=None: payload
    candidate=SimpleNamespace(item=SimpleNamespace(name='007.幽灵党.Spectre.2015.ULTRAHD.BluRay.2160p.iso'))
    result=service.media_target(owner,owner._sync_handler,candidate,[],AI())
    assert result is not None
    assert result[0] is movie
    assert result[3] is None and result[4] is None
    assert len(calls)==1


@pytest.mark.parametrize("failure", ["missing", "wrong_year", "wrong_title", "wrong_type"])
def test_007_iso_retries_verification_without_early_move(fixture, monkeypatch, tmp_path, failure):
    s, owner, readers, mutations, notices, updates, now = fixture
    source = ("007.无暇赴死.No.Time.to.Die.2021.V2.HKG.ULTRAHD.BluRay.2160p.HEVC.DV."
              "TrueHD.7.1.Atmos-[SGNB.原生中字.临境国.简繁英.菜修].iso")
    readers["115"].files["/in"][0].name = source
    readers["quark"].files["/in"].clear()
    owner._sync_handler.build_transient_media_target = lambda payload, episodes=None: payload
    owner._sync_handler._platform_target = lambda *a: ("/media/Movies", source)
    readers["115"].files["/media/Movies"] = []
    readers["115"].ids["/media/Movies"] = "30"
    monkeypatch.setattr(s.InboxNamer, "_request_identity", staticmethod(
        lambda name, prompt: dict(title="无暇赴死", original_title="No Time to Die",
                                  year="2021", media_type="movie", season=None, episode=None)))
    monkeypatch.setattr(s.InboxNamer, "_request", staticmethod(
        lambda name, tags, notes, prompt: dict(tags=list(tags), notes=list(notes))))
    calls = []

    def recognize(chain, *, meta, mtype, cache):
        assert meta.media_source is meta.media_id is None
        assert meta.type == mtype == MediaType.MOVIE
        assert meta.begin_episode is meta.end_episode is None
        assert meta.cn_name == "无暇赴死" and meta.en_name == "No Time to Die"
        calls.append(meta)
        movie = NS(tmdb_id=370172, type=mtype, title="007：无暇赴死",
                   original_title="No Time to Die", year="2021")
        if len(calls) == 1:
            if failure == "missing":
                return None
            if failure == "wrong_year":
                movie.year = "2020"
            if failure == "wrong_title":
                movie.title = movie.original_title = "Other"
            if failure == "wrong_type":
                movie.type = MediaType.TV
        return movie

    monkeypatch.setattr(s, "recognize_media", recognize)
    first = s.run_inbox(owner)
    assert first["status"] == "partial" and first["drives"]["115"]["waiting_stable"] == 1
    assert not calls
    now[0] += 300
    failed = s.run_inbox(owner)
    assert failed["status"] == "partial" and failed["drives"]["115"]["ai_deferred"] == 1
    assert any("TMDB" in e.get("reason", "") for e in failed["events"])
    now[0] += 299
    waiting = s.run_inbox(owner)
    assert waiting["status"] == "partial" and waiting["drives"]["115"]["cooldown"] == 1
    assert len(calls) == 1 and not mutations["115"].calls and not notices
    assert readers["115"].files["/in"][0].name == source
    assert not list(tmp_path.rglob("*.strm"))
    now[0] += 1
    done = s.run_inbox(owner)
    assert done["status"] == "complete", done["events"]
    assert len(calls) == 2 and len(mutations["115"].calls) == 1
    assert len(list(tmp_path.rglob("*.iso.strm"))) == len(notices) == 1
    assert not updates


def test_batch_limit_does_not_starve_unattempted_files(fixture, monkeypatch):
    s, owner, readers, mutations, _, _, now = fixture
    readers["quark"].files["/in"].clear()
    readers["115"].files["/in"] = [File(str(n), f"Show.S01E{n:02}.mkv") for n in range(1, 22)]
    calls = []

    def reject(name, prompt):
        calls.append(name)
        return dict(title="Show", original_title="Show", year="1999",
                    media_type="tv", season=1, episode=1)

    monkeypatch.setattr(s.InboxNamer, "_request_identity", staticmethod(reject))
    s.run_inbox(owner)
    now[0] += 300
    batch = s.run_inbox(owner)["drives"]["115"]
    assert batch["queued"] == 1 and batch["ai_deferred"] == len(calls) == 20
    remaining, = {f.name for f in readers["115"].files["/in"]} - set(calls)
    now[0] += 300
    s.run_inbox(owner)
    assert calls[20] == remaining
    assert not mutations["115"].calls
