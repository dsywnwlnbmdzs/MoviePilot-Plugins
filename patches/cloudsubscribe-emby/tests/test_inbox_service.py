import json
import re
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
    FILE_QUERY='query'
    PLAYBACK_REFERENCE='reference'
    OFFLINE_TASKS='offline'


def module(monkeypatch, name, **kwargs):
    obj=ModuleType(name); obj.__path__=[]; obj.__dict__.update(kwargs)
    monkeypatch.setitem(sys.modules,name,obj)
    return obj


def tv_result(row):
    episode = int(re.search(r"E(\d+)", row["filename"])[1])
    return dict(id=row["id"], title="Show", original_title="Show", year="2024",
                media_type="tv", season=1, episode=episode, tags=list(row["tags"]), notes=list(row["notes"]))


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
    monkeypatch.setitem(sys.modules, "fixture.core.services.strm_naming", load_module("core.services.strm_naming"))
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
    monkeypatch.setattr(service.InboxNamer, "_request", staticmethod(
        lambda rows, system: json.dumps([tv_result(row) for row in rows])))
    monkeypatch.setattr(service, "MOVE_INTERVAL", 0)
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
    def unavailable(rows,prompt):
        calls.append(prompt)
        raise TimeoutError
    monkeypatch.setattr(service.InboxNamer, '_request', staticmethod(unavailable))
    for reader in readers.values():
        reader.files['/in'][0].name='Show.S01E01.2160p.mkv'
    service.run_inbox(owner)
    now[0]+=301
    result=service.run_inbox(owner)
    assert len(calls) == 1 and '自定义规则' in calls[0]
    for drive in readers:
        assert result['drives'][drive]['ai_deferred'] == 1
        assert not mutations[drive].calls
        assert readers[drive].files['/in'][0].name == 'Show.S01E01.2160p.mkv'
    assert not notices and not updates and not list(tmp_path.rglob('*.strm'))


def test_ai_success_preserves_episode_and_strm_name(fixture,monkeypatch,tmp_path):
    service,owner,readers,mutations,notices,updates,now=fixture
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
    identity = dict(title="幽灵党", original_title="Spectre", year="2015",
                    media_type="movie", season=None, episode=None)
    owner.chain=object()
    owner._sync_handler.build_transient_media_target=lambda payload,episodes=None: payload
    candidate=SimpleNamespace(item=SimpleNamespace(name='007.幽灵党.Spectre.2015.ULTRAHD.BluRay.2160p.iso'))
    result=service.media_target(owner,owner._sync_handler,candidate,[],identity,{})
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
    monkeypatch.setattr(s.InboxNamer, "_request", staticmethod(
        lambda rows, system: json.dumps([dict(id=row["id"], title="无暇赴死", original_title="No Time to Die",
            year="2021", media_type="movie", season=None, episode=None,
            tags=list(row["tags"]), notes=list(row["notes"])) for row in rows])))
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


def test_failed_first_batch_does_not_block_next_batch(fixture, monkeypatch):
    s, owner, readers, mutations, _, _, now = fixture
    readers["quark"].files["/in"].clear()
    readers["115"].files["/in"] = [File(str(n), f"Show.S01E{n:02}.mkv") for n in range(1, 22)]
    calls = []

    def reject(rows, system):
        calls.extend(row["filename"] for row in rows)
        return json.dumps([dict(tv_result(row), year="1999") for row in rows])

    monkeypatch.setattr(s.InboxNamer, "_request", staticmethod(reject))
    s.run_inbox(owner)
    now[0] += 300
    batch = s.run_inbox(owner)["drives"]["115"]
    assert batch["queued"] == 0 and batch["ai_deferred"] == len(calls) == 21
    assert batch["batches"] == batch["ai_requests"] == 2
    assert len(set(calls)) == 21
    assert not mutations["115"].calls


def episodes(readers, count):
    readers["quark"].files["/in"].clear()
    readers["115"].files["/in"] = [
        File(str(n), f"Show.S01E{n:02}.2160p.HEVC.mkv") for n in range(1, count + 1)]


def test_twenty_episodes_one_request_reverse_order_and_single_verification(fixture, monkeypatch, tmp_path):
    s, owner, readers, mutations, notices, updates, now = fixture
    episodes(readers, 20)
    requests, lookups = [], []
    original = s.recognize_media

    def recognize(*args, **kwargs):
        lookups.append(kwargs["meta"].begin_episode)
        return original(*args, **kwargs)

    def request(rows, system):
        requests.append(rows)
        return json.dumps([tv_result(row) for row in reversed(rows)])

    monkeypatch.setattr(s, "recognize_media", recognize)
    monkeypatch.setattr(s.InboxNamer, "_request", staticmethod(request))
    s.run_inbox(owner)
    assert not requests
    now[0] += 300
    stats = s.run_inbox(owner)["drives"]["115"]
    assert stats["ai_requests"] == len(requests) == len(lookups) == 1
    assert stats["moved"] == len(notices) == len(list(tmp_path.rglob("*.strm"))) == 20
    assert all(set(row) == {"id", "filename", "tags", "notes"} for row in requests[0])
    assert all(f"S01E{int(fid):02}" in name for fid, _, name in mutations["115"].calls)


def test_only_retry_incorrect_rows_and_never_apply_duplicate_or_swapped_results(fixture, monkeypatch):
    s, owner, readers, mutations, _, _, now = fixture
    episodes(readers, 4)
    requests = []

    def request(rows, system):
        requests.append([row["id"] for row in rows])
        result = []
        for row in rows:
            item = tv_result(row)
            if row["id"] == 1:
                item["episode"] = 3
            if row["id"] == 2 and len(requests) == 1:
                result.append(item)
            if row["id"] == 3:
                item["tags"] = ["AV1"]
            result.append(item)
        return json.dumps(result)

    monkeypatch.setattr(s.InboxNamer, "_request", staticmethod(request))
    s.run_inbox(owner)
    now[0] += 300
    stats = s.run_inbox(owner)["drives"]["115"]
    assert requests[:3] == [[0, 1, 2, 3], [1, 2, 3], [1, 3]]
    assert stats["ai_deferred"] == 2 and stats["moved"] == 2
    assert {entry[0] for entry in mutations["115"].calls} == {"1", "3"}


def test_broken_json_splits_and_recovers(fixture, monkeypatch):
    s, owner, readers, _, _, _, now = fixture
    episodes(readers, 4)
    def request(rows, system):
        return "truncated" if len(rows) > 2 else json.dumps([tv_result(row) for row in rows])
    monkeypatch.setattr(s.InboxNamer, "_request", staticmethod(request))
    s.run_inbox(owner)
    now[0] += 300
    stats = s.run_inbox(owner)["drives"]["115"]
    assert stats["moved"] == 4 and stats["ai_requests"] == 3 and stats["ai_retries"] == 2


def test_cache_rechecks_tmdb_after_move_failure(fixture, monkeypatch):
    s, owner, readers, mutations, _, _, now = fixture
    episodes(readers, 1)
    owner._applied_config["auto_inbox_interval_minutes"] = 60
    mutations["115"].fault = "noop"
    calls = []
    original = s.recognize_media
    def recognize(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)
    monkeypatch.setattr(s, "recognize_media", recognize)
    s.run_inbox(owner)
    now[0] += 3600
    assert s.run_inbox(owner)["drives"]["115"]["review"] == 1
    mutations["115"].fault = None
    now[0] += 3600
    stats = s.run_inbox(owner)["drives"]["115"]
    assert stats["ai_cache_hits"] == stats["moved"] == 1
    assert stats["ai_requests"] == 0 and len(calls) == 2


def test_separate_directories_cache_and_payload_bounds(fixture, monkeypatch):
    s, _, _, _, _, _, _ = fixture
    from pathlib import PurePosixPath
    rows_seen = []
    def request(rows, system):
        rows_seen.append(rows)
        return json.dumps([tv_result(row) for row in rows])
    monkeypatch.setattr(s.InboxNamer, "_request", staticmethod(request))
    candidates = [scoped_inbox.Candidate(PurePosixPath("/in") / group,
                  File(str(n), f"Show.S01E{n:02}." + "长" * 200 + ".mkv"))
                  for n, group in enumerate(["A"] * 19 + ["B"], 1)]
    stats = {}
    results = s.InboxNamer().prepare(candidates, {}, lambda: True, stats, lambda msg: None)
    assert len(results) == 20 and len(rows_seen) >= 3
    assert len(rows_seen[-1]) == 1 and rows_seen[-1][0]["id"] == 19
    assert all(len(json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode()) <= 12000
               for rows in rows_seen)


def test_five_bond_isos_one_request_five_independent_tmdb_checks(fixture, monkeypatch, tmp_path):
    s, owner, readers, mutations, notices, _, now = fixture
    films = [
        ("大战皇家赌场", "Casino Royale", "2006"),
        ("大破量子危机", "Quantum of Solace", "2008"),
        ("大破天幕杀机", "Skyfall", "2012"),
        ("幽灵党", "Spectre", "2015"),
        ("无暇赴死", "No Time to Die", "2021"),
    ]
    readers["quark"].files["/in"].clear()
    reader = readers["115"]
    reader.files["/in"] = []
    for index, (title, english, year) in enumerate(films):
        filename = f"007.{title}.{english.replace(' ', '.')}.{year}.ULTRAHD.BluRay.2160p.HEVC.iso"
        reader.files["/in"].append(File(str(index + 1), filename))
        folder = f"/media/电影/007（系列）/007：{title} ({year})"
        reader.files[folder] = []
        reader.ids[folder] = str(index + 40)
    calls = []
    def request(rows, system):
        responses = []
        for row in reversed(rows):
            title, english, year = films[row["id"]]
            responses.append(dict(id=row["id"], title=title, original_title=english, year=year,
                                  media_type="movie", season=None, episode=None,
                                  tags=list(row["tags"]), notes=[]))
        return json.dumps(responses)

    def recognize(chain, *, meta, mtype, cache):
        calls.append(meta.name)
        return NS(type=mtype, tmdb_id=len(calls)+500, title="007：" + meta.name,
                  original_title=meta.en_name, year=meta.year,
                  tmdb_info={"belongs_to_collection": {"id": 645, "name": "James Bond Collection"}})

    def target(root, sub, info, name, *args):
        routing = load_module("utils.cloud_routing")
        original = f"{info.title} ({info.year})/{name}"
        path = routing.resolve_relative(routing.settings({"cloud_route_115_enabled": True}.get, "115"),
                                        root, info, "", original, None, lambda path: [])
        return str(Path(root) / path.parent), path.name

    monkeypatch.setattr(s.InboxNamer, "_request", staticmethod(request))
    monkeypatch.setattr(s, "recognize_media", recognize)
    owner._sync_handler.build_transient_media_target = lambda payload, episodes=None: payload
    owner._sync_handler._platform_target = target
    s.run_inbox(owner)
    now[0] += 300
    stats = s.run_inbox(owner)["drives"]["115"]
    assert stats["ai_requests"] == 1
    assert stats["moved"] == len(set(calls)) == len(notices) == 5
    assert len(list((tmp_path / "Drive-115/电影/007（系列）").rglob("*.iso.strm"))) == 5
    assert all(films[int(fid)-1][0] in directory for fid, directory, _ in mutations["115"].calls)


def test_mixed_directory_does_not_assign_one_title_to_other_files(fixture, monkeypatch):
    s, _, _, _, _, _, _ = fixture
    from pathlib import PurePosixPath
    names = ["Show.S01E01.HEVC.mkv", "007.Spectre.2015.2160p.iso", "Other.S01E01.HEVC.mkv"]
    candidates = [scoped_inbox.Candidate(PurePosixPath("/in"), File(str(i+1), name))
                  for i, name in enumerate(names)]
    calls = []
    def request(rows, system):
        calls.append([row["id"] for row in rows])
        return json.dumps([
            dict(id=1, title="幽灵党", original_title="Spectre", year="2015", media_type="movie",
                 season=None, episode=None, tags=["2160p"], notes=[]) if row["id"] == 1
            else tv_result(row) for row in rows])
    monkeypatch.setattr(s.InboxNamer, "_request", staticmethod(request))
    results = s.InboxNamer().prepare(candidates, {}, lambda: True, {}, lambda msg: None)
    assert calls == [[0, 1, 2], [2]]
    assert results[candidates[0].fingerprint]["media_type"] == "tv"
    assert results[candidates[1].fingerprint]["original_title"] == "Spectre"
    assert results[candidates[2].fingerprint] == "ai_source_mismatch"


def test_prompt_change_drops_cached_decision(fixture, monkeypatch):
    s, owner, readers, mutations, _, _, now = fixture
    episodes(readers, 1)
    mutations["115"].fault = "noop"
    s.run_inbox(owner)
    now[0] += 300
    assert s.run_inbox(owner)["drives"]["115"]["review"] == 1
    owner._applied_config["auto_inbox_ai_prompt"] = "保留片名"
    mutations["115"].fault = None
    now[0] += 300
    assert s.run_inbox(owner)["drives"]["115"]["waiting_stable"] == 1
    now[0] += 300
    stats = s.run_inbox(owner)["drives"]["115"]
    assert stats["ai_requests"] == stats["moved"] == 1 and not stats["ai_cache_hits"]


@pytest.mark.parametrize("count", [21, 50, 188])
def test_all_ready_files_processed_in_one_pass(fixture, monkeypatch, tmp_path, count):
    s, owner, readers, mutations, notices, _, now = fixture
    episodes(readers, count)
    batches = []
    def request(rows, system):
        batches.append((len(rows), len(mutations["115"].calls)))
        return json.dumps([tv_result(row) for row in reversed(rows)])
    monkeypatch.setattr(s.InboxNamer, "_request", staticmethod(request))
    s.run_inbox(owner)
    assert not batches
    now[0] += 300
    result = s.run_inbox(owner)
    stats = result["drives"]["115"]
    assert batches == [(min(20, count - start), start) for start in range(0, count, 20)]
    assert stats["batches"] == stats["ai_requests"] == len(batches)
    assert stats["moved"] == len(notices) == len(list(tmp_path.rglob("*.strm"))) == count
    assert len({fid for fid, _, _ in mutations["115"].calls}) == count
    assert result["status"] == "complete" and stats["queued"] == 0


@pytest.mark.parametrize("priority", ["subscription", "cross", "finalize"])
def test_priority_between_batches_releases_locks_and_resumes(fixture, monkeypatch, priority):
    s, owner, readers, mutations, _, _, now = fixture
    episodes(readers, 25)
    active = [False]
    original = mutations["115"].move_file
    def move(*args):
        value = original(*args)
        if len(mutations["115"].calls) == 20:
            active[0] = True
            if priority == "subscription":
                owner._subscribe_search_pending = {1: True}
        return value
    monkeypatch.setattr(mutations["115"], "move_file", move)
    owner._cross_transfer_manager.list = lambda **kw: [1] if priority == "cross" and active[0] else []
    owner._sync_handler.get_pending_finalize_tasks = lambda: [1] if priority == "finalize" and active[0] else []
    s.run_inbox(owner)
    now[0] += 300
    result = s.run_inbox(owner)
    stats = result["drives"]["115"]
    assert result["status"] == "partial" and stats["queued"] == 5
    assert stats["moved"] == 20 and stats["ai_requests"] == 1
    assert not s.sync_lock.locked() and not owner._scoped_scan_lock.locked()
    active[0] = False
    owner._subscribe_search_pending = {}
    now[0] += 300
    stats = s.run_inbox(owner)["drives"]["115"]
    assert stats["queued"] == 0 and stats["moved"] == 5
    assert len({fid for fid, _, _ in mutations["115"].calls}) == len(mutations["115"].calls) == 25


def test_discovery_over_three_thousand_entries(fixture):
    s, owner, readers, _, _, _, _ = fixture
    episodes(readers, 3001)
    stats = s.run_inbox(owner)["drives"]["115"]
    assert stats["discovered"] == stats["waiting_stable"] == 3001
    assert not stats["ai_requests"]


def test_moves_are_paced_and_interruptible(fixture, monkeypatch):
    s, owner, readers, _, _, _, now = fixture
    episodes(readers, 3)
    waits = []
    monkeypatch.setattr(s, "MOVE_INTERVAL", 0.25)
    def wait(delay):
        waits.append(delay)
        owner._stop_event.set()
    monkeypatch.setattr(owner._stop_event, "wait", wait)
    s.run_inbox(owner)
    now[0] += 300
    stats = s.run_inbox(owner)["drives"]["115"]
    assert waits == [0.25]
    assert stats["queued"] == 2 and stats["moved"] == 1


@pytest.mark.parametrize("title, original, year, canonical, release", [
    ("1917", "1917", "2019", "2019", None),
    ("逃出白垩纪", "65", "2023", "2023", None),
    ("斯巴达300勇士", "300", "2006", "2007", "2006-12-09"),
    ("星之彩", "Color Out of Space", "2019", "2020", "2019-09-07"),
    ("疾速备战", "John Wick Chapter 3 Parabellum", "2019", "2019", None),
    ("教父终章", "The Godfather Coda The Death of Michael Corleone", "1990", "1990", None),
])
def test_verified_iso_titles_and_release_evidence(fixture, monkeypatch, tmp_path, title, original, year, canonical, release):
    s, owner, readers, mutations, _, _, now = fixture
    readers["quark"].files["/in"].clear()
    filename = f"{title + '.' if title != original else ''}{original.replace(' ', '.')}.{year}.2160p.HEVC.iso"
    readers["115"].files["/in"][0].name = filename
    owner._sync_handler.build_transient_media_target = lambda payload, episodes=None: payload
    def request(rows, system):
        return json.dumps([dict(id=0, title=title, original_title=original, year=year, media_type="movie",
                                season=None, episode=None, tags=["2160p", "HEVC"], notes=[])])
    monkeypatch.setattr(s.InboxNamer, "_request", staticmethod(request))
    movie = NS(tmdb_id=12345, title=title, original_title=original, type=MediaType.MOVIE, year=canonical,
               tmdb_info={"release_dates": {"results": [{"release_dates": [{"release_date": release}]}]}})
    if title == "疾速备战":
        movie.title = "疾速追杀3"
        movie.original_title = "John Wick: Chapter 3 – Parabellum"
    if title == "教父终章":
        movie.title, movie.original_title = "教父3", "The Godfather Part III"
        movie.names = [original]
    monkeypatch.setattr(s, "recognize_media", lambda *args, **kw: movie)
    s.run_inbox(owner)
    now[0] += 300
    result = s.run_inbox(owner)
    assert result["drives"]["115"]["moved"] == 1, result["events"]
    output = mutations["115"].calls[0][-1]
    assert canonical in output and output.endswith(".iso")
    if title == "教父终章":
        assert "Coda" in output
    if original.isdigit():
        assert original in output and not output.startswith("1917.1917.")
    assert len(list(tmp_path.rglob("*.iso.strm"))) == 1


def test_retry_clock_excludes_ai_latency_and_preserves_previous_reason(fixture, monkeypatch):
    s, owner, readers, mutations, _, _, now = fixture
    episodes(readers, 1)
    calls = []
    def request(rows, system):
        calls.append(now[0])
        now[0] += 7
        return json.dumps([dict(tv_result(rows[0]), year="2023")])
    monkeypatch.setattr(s.InboxNamer, "_request", staticmethod(request))
    s.run_inbox(owner)
    now[0] += 300
    failed = s.run_inbox(owner)
    assert failed["drives"]["115"]["ai_deferred"] == 1
    now[0] += 100
    waiting = s.run_inbox(owner)
    assert any("上次失败" in e.get("reason", "") and "2023" in e["reason"] and "2024" in e["reason"]
               for e in waiting["events"])
    now[0] += 193
    assert s.run_inbox(owner)["drives"]["115"]["ai_requests"] == 1
    assert len(calls) == 2 and not mutations["115"].calls


def test_move_failure_reason_retained_during_hour_guard(fixture):
    s, owner, readers, mutations, _, _, now = fixture
    episodes(readers, 1)
    mutations["115"].fault = "noop"
    s.run_inbox(owner)
    now[0] += 300
    failed = s.run_inbox(owner)
    assert any("网盘未确认移动结果" in e.get("reason", "") for e in failed["events"])
    now[0] += 900
    waiting = s.run_inbox(owner)
    assert any("网盘未确认移动结果" in e.get("reason", "") and "2700" in e["reason"] for e in waiting["events"])
    assert len(mutations["115"].calls) == 1


def test_adjacent_year_needs_dated_release_and_source_evidence(fixture):
    s = fixture[0]
    info = NS(title="星之彩", original_title="Color Out of Space", year="2020", release_dates=[])
    source = "星之彩.Color.Out.of.Space.2019.2160p.iso"
    identity = dict(title=info.title, original_title=info.original_title)
    assert not s.verified_movie_year(info, "2019", source, identity)
    info.release_dates = [{"date": "2019-09-07"}]
    assert s.verified_movie_year(info, "2019", source, identity)
    assert not s.verified_movie_year(info, "2019", "Other.2019.iso", identity)
    info.year = "1990"
    assert not s.verified_movie_year(info, "2019", source, identity)


@pytest.mark.parametrize("case,reason", [
    ("reuse", None), ("deleted", None), ("other", "其他有效文件"),
    ("duplicate", "SHA1"), ("timeout", "无法确认是否失效"), ("unknown", "无法确认是否失效"),
    ("wrong_account", "签名"), ("invalid", "签名"), ("symlink", "普通文件"),
    ("remote_copy", "SHA1"), ("remote_conflict", "网盘目标已有同名文件"),
    ("duplicate_pointer", "多条 STRM"), ("changed", "STRM 已变化"),
])
def test_restore_existing_iso_by_signed_pickcode(fixture, monkeypatch, tmp_path, case, reason):
    s, owner, readers, mutations, notices, _, now = fixture
    account = load_module("utils.account_strm")
    smart = load_module("utils.smart_strm")
    monkeypatch.setattr(s, "sign_path", account.sign_path)
    monkeypatch.setattr(s, "write_managed", smart.write_managed)
    series, film = "极限特工（系列）", "极限特工3：终极回归 (2017)"
    filename = "极限特工3.终极回归.xXx.Return.of.Xander.Cage.2017.2160p-[SGNB.次国.简繁英.菜修].iso"
    src = f"/in/{series}/{film}"
    dest = f"/media/电影/{series}/{film}"
    reader = readers["115"]
    readers["quark"].files["/in"].clear()
    item = File("11", filename, sha1="a" * 40)
    reader.files = {"/in": [File("2", series, is_directory=True)],
                    f"/in/{series}": [File("3", film, is_directory=True)], src: [item], dest: []}
    reader.ids = {"/in": "1", f"/in/{series}": "2", src: "3", dest: "4"}
    if case.startswith("remote_"):
        reader.files[dest].append(File("99", filename, sha1=("a" if case == "remote_copy" else "b") * 40))
    provider = owner._drive_manager.registry["115"]
    provider.playback_binding = tag = "a" * 32
    key = owner._scoped_strm_key
    origin = owner._applied_config["strm_base_url"]
    def link(code, binding=tag):
        return origin + account.sign_path(key, "d", "115", binding, code, iso=True)
    expected = link("current")
    prior = link("old") if case in {"deleted", "other", "duplicate", "timeout", "unknown"} else expected
    if case == "wrong_account":
        prior = link("current", "b" * 32)
    if case == "invalid":
        prior = prior.replace("/current/", "/tampered/")
    path = tmp_path / "Drive-115" / "电影" / series / film / (filename + ".strm")
    path.parent.mkdir(parents=True)
    if case == "symlink":
        real = tmp_path / "other"
        real.write_text(prior)
        path.symlink_to(real)
    else:
        path.write_text(prior)
    if case == "duplicate_pointer":
        (path.parent / "another.strm").write_text(prior)
    old_inode = path.stat().st_ino
    calls = []
    def inspect(code):
        calls.append(code)
        if case == "timeout":
            raise TimeoutError
        if case in ("deleted", "unknown"):
            return case, None
        return "live", File("98", filename, sha1=("a" if case == "duplicate" else "b") * 40)
    reference = NS(proxy_identifier="pickcode", reference_values=lambda f: {"pickcode": "current"})
    caps = {Cap.DIRECTORY_READ: reader, Cap.FILE_MUTATION: mutations["115"],
            Cap.PLAYBACK_REFERENCE: reference, Cap.FILE_QUERY: NS(inspect_pickcode=inspect)}
    provider.require = caps.__getitem__
    def move(file, target, name):
        mutations["115"].calls.append((file.id, target, name))
        reader.files[src].remove(file)
        reader.files[target].append(file)
        if case == "changed":
            path.write_text("external change")
        return file
    mutations["115"].move_file = move
    owner._sync_handler.build_transient_media_target = lambda payload, episodes=None: payload
    owner._sync_handler._platform_target = lambda *args: (dest, filename)
    movie = NS(type=MediaType.MOVIE, title="极限特工3：终极回归", original_title="xXx: Return of Xander Cage",
               year="2017", tmdb_id=991)
    monkeypatch.setattr(s, "recognize_media", lambda *a, **kw: movie)
    monkeypatch.setattr(s.InboxNamer, "_request", staticmethod(lambda rows, system: json.dumps([
        dict(id=0, title=movie.title, original_title=movie.original_title, year="2017", media_type="movie",
             season=None, episode=None, tags=list(rows[0]["tags"]), notes=list(rows[0]["notes"]))])))
    inventory = []
    monkeypatch.setattr(s, "episode_inventory", lambda *args, **kwargs: NS(save=inventory.extend))
    s.run_inbox(owner)
    now[0] += 300
    result = s.run_inbox(owner)
    stats = result["drives"]["115"]
    if reason:
        assert any(reason in e.get("reason", "") for e in result["events"]), result["events"]
        assert not notices and not inventory
        if case == "changed":
            assert path.read_text() == "external change"
        else:
            assert not mutations["115"].calls and reader.files[src] == [item]
            assert path.read_text() == prior
        return
    assert stats["moved"] == len(notices) == len(inventory) == 1, result["events"]
    assert mutations["115"].calls == [("11", dest, filename)]
    assert inventory[0][0] == path.read_text() == expected
    assert len(list(tmp_path.rglob("*.strm"))) == 1
    if case == "reuse":
        assert path.stat().st_ino == old_inode and not calls
    else:
        assert calls == ["old"] and next(path.parent.glob("*.removed")).read_text() == prior


def test_p115_inspection_requires_explicit_matching_deletion(monkeypatch):
    for name in ("fixture", "fixture.drive", "fixture.drive.p115", "app", "app.core"):
        module(monkeypatch, name)
    module(monkeypatch, "app.core.cache", TTLCache=object)
    module(monkeypatch, "app.log", logger=NS())
    module(monkeypatch, "fixture.drive.common", create_directory_cache=None, normalize_path=None, safe_int=int)
    module(monkeypatch, "fixture.core", OwnerDelegator=object)
    module(monkeypatch, "fixture.core.cloud", CloudFile=NS, DirectoryListing=NS, DirectoryLookup=NS, native_dict=dict)
    module(monkeypatch, "fixture.core.transfer", HttpFileDownloadService=None)
    path = ROOT / "drive/p115/files.py"
    spec = importlib.util.spec_from_file_location("fixture.drive.p115.files", path)
    files = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, files)
    spec.loader.exec_module(files)
    row = dict(fid="33", pc="old", aid=1, n="film.iso", s=100, sha="a"*40)
    response = {"state": True, "data": [row]}
    manager = NS(client=NS(to_id=lambda code: 33, fs_file=lambda fid: response),
                 rate_limiter=NS(call=lambda fn, fid: fn(fid)))
    query = files.P115FileQuery(manager)
    status, item = query.inspect_pickcode("old")
    assert status == "live" and item.sha1 == "a"*40
    row["aid"] = 120
    assert query.inspect_pickcode("old") == ("deleted", None)
    assert query.inspect_pickcode("other") == ("unknown", None)
    row["fid"] = "45"
    assert query.inspect_pickcode("old") == ("unknown", None)
    response["data"] = []
    assert query.inspect_pickcode("old") == ("unknown", None)
    response.update(state=False, errno=20018)
    assert query.inspect_pickcode("old") == ("unknown", None)


def test_stale_pointer_rollback_on_write_error(tmp_path):
    path = tmp_path / "file.iso.strm"
    path.write_bytes(b"previous")
    with pytest.raises(OSError):
        with scoped_inbox.repair_target(tmp_path, (path.name,), "stale", b"previous", lambda: True):
            assert not path.exists()
            raise OSError("write failed")
    assert path.read_bytes() == b"previous"
