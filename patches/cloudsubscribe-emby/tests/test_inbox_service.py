from contextlib import nullcontext
from dataclasses import dataclass
from enum import Enum
import importlib.util
from pathlib import Path
from threading import Event, Lock, RLock
from types import ModuleType, SimpleNamespace as NS
import sys
import pytest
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
    module(monkeypatch,'app.core.metainfo',MetaInfo=lambda name:NS(name='Show',type=MediaType.TV,begin_season=1,begin_episode=1,year='2024'))
    sub=NS(id=1,tmdb_id=123,type='TV',season=1,start_episode=1,total_episode=8)
    module(monkeypatch,'app.db',SessionFactory=lambda:nullcontext(None))
    module(monkeypatch,'app.db.subscribe_oper',SubscribeOper=lambda db:NS(list=lambda state:[sub]))
    module(monkeypatch,'app.log',logger=NS(info=lambda msg:None,warning=lambda msg:None))
    module(monkeypatch,'app.schemas.types',MediaType=MediaType)
    module(monkeypatch,'fixture.core.services.runtime',sync_lock=Lock())
    module(monkeypatch,'fixture.core.cloud',CloudDriveCapability=Cap)
    info=NS(tmdb_id=123,type=MediaType.TV,title='Show',original_title='Show',year='2024',number_of_seasons=1)
    module(monkeypatch,'fixture.core.media',recognize_media=lambda *a,**kw:info,tmdb_id_of=lambda x:getattr(x,'tmdb_id',None))
    module(monkeypatch,'fixture.core.api.media_view',save_names=lambda *a:None)
    monkeypatch.setitem(sys.modules,'fixture.utils.scoped_inbox',scoped_inbox)
    module(monkeypatch,'fixture.utils.account_strm',DRIVE_NAMES={'115':'Drive-115','quark':'Drive-Quark'},account_root=lambda r,d,b:r/('Drive-115' if d=='115' else 'Drive-Quark'),enabled=lambda:True,sign_path=lambda k,r,d,b,f:f'/{r}/{d}/{b}/{f}',validate_origin=lambda base,port:base)
    module(monkeypatch,'fixture.utils.strm',StrmGenerator=NS(with_port=lambda base,port:base,proxy_route_segment=lambda route:route))
    def write(root,parts,name,value):
        target=root.joinpath(*parts,name)
        target.parent.mkdir(parents=True,exist_ok=True); target.write_text(value)
        return 'created'
    module(monkeypatch,'fixture.utils.scoped_scan',write_new=write)
    spec=importlib.util.spec_from_file_location('fixture.core.services.inbox',Path(__file__).resolve().parents[3] / 'plugins.v2/cloudsubscribe/core/services/inbox.py')
    service=importlib.util.module_from_spec(spec);spec.loader.exec_module(service)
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
    assert (tmp_path/'Drive-115/TV/Show - S01E01.strm').exists()
    assert (tmp_path/'Drive-Quark/TV/Show - S01E01.strm').exists()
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
