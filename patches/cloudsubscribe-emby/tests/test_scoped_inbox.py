from dataclasses import dataclass
from pathlib import PurePosixPath as P
from types import SimpleNamespace as NS
import pytest
from isolated_package import load_module
_module = load_module("utils.scoped_inbox")
globals().update({k: getattr(_module, k) for k in ("InboxRejected", "roots", "discover", "observe", "move_verified", "exact_title", "offline_clear", "cleanup_empty_parents")})

@dataclass
class File:
    id: str
    name: str
    size: int = 100
    sha1: str = 'hash'
    md5: str = ''
    is_directory: bool = False

class Reader:
    def __init__(self):
        self.files = {'/in': [File('1', 'Show.S01E01.mkv')], '/media/TV': []}
        self.ids = {'/in': '10', '/media/TV': '20'}
        self.bad = set()
    def refresh_directories(self): pass
    def resolve_directory(self, path, create=False):
        return NS(checked=path not in self.bad, directory_id=self.ids.get(path))
    def list_directory(self, cid):
        path = next(k for k,v in self.ids.items() if v==cid)
        return NS(checked=path not in self.bad, files=tuple(self.files[path]))

class Mutation:
    def __init__(self, reader, fault=None):
        self.r=reader; self.calls=[]; self.fault=fault
    def move_file(self, item, dest, name):
        self.calls.append((item.id,dest,name))
        if self.fault=='noop': return None
        self.r.files['/in'].remove(item)
        item.name=name if self.fault!='rename' else item.name
        self.r.files[dest].append(item)
        if self.fault=='error': raise RuntimeError('transport')
        return item

    def delete_file(self, file_id):
        for path, files in list(self.r.files.items()):
            if path != '/in' and self.r.ids.get(path) == str(file_id) and not files:
                del self.r.files[path]
                del self.r.ids[path]
                parent = path.rsplit('/', 1)[0] or '/'
                name = path.rsplit('/', 1)[-1]
                if parent in self.r.files:
                    self.r.files[parent] = [item for item in self.r.files[parent]
                                            if not (item.is_directory and item.name == name)]
                return True
        return False


def candidate(r): return discover(r,P('/in'),{'.mkv'},current=lambda:True)[0]
def move(r,m,c=None,name='Show - S01E01.mkv',target='/media/TV',current=lambda:True):
    return move_verified(r,m,c or candidate(r),P('/in'),P('/media'),P(target),name,current)

@pytest.mark.parametrize('a,b',[('/','/media'),('/in','/in/media'),('/In','/in/media'),('/media/in','/media'),('/in/../x','/media'),('in','/media')])
def test_roots(a,b):
    with pytest.raises(InboxRejected): roots(a,b)

def test_stable_and_cooldown():
    r=Reader(); c=candidate(r)
    ready,state=observe([c],{},0); assert not ready
    ready,state=observe([c],state,299); assert not ready
    ready,state=observe([c],state,300); assert ready==[c]
    k=c.fingerprint; state[k]=(0,300,300)
    assert not observe([c],state,600)[0]
    r.files['/in'][0].size+=1
    assert not observe([candidate(r)],state,600)[0]

@pytest.mark.parametrize('fault',[None,'rename','error'])
def test_move_confirmed(fault):
    r=Reader(); m=Mutation(r,fault)
    item=move(r,m)
    assert item.id=='1' and not r.files['/in'] and len(m.calls)==1

@pytest.mark.parametrize('name',['Show.S01E01.mkv','Show - S01E01.mkv','SHOW - S01E01.MKV'])
def test_no_overwrite(name):
    r=Reader(); m=Mutation(r); r.files['/media/TV'].append(File('2',name))
    with pytest.raises(InboxRejected): move(r,m)
    assert not m.calls

def test_conflict_source():
    r=Reader(); m=Mutation(r); r.files['/in'].append(File('2','Show - S01E01.mkv'))
    with pytest.raises(InboxRejected): move(r,m)
    assert not m.calls

@pytest.mark.parametrize('target',['/elsewhere','/in','/media/../bad'])
def test_outside_target(target):
    r=Reader(); m=Mutation(r)
    with pytest.raises(InboxRejected): move(r,m,target=target)
    assert not m.calls

def test_unconfirmed_does_not_succeed():
    r=Reader(); m=Mutation(r,'noop')
    with pytest.raises(InboxRejected): move(r,m)
    assert r.files['/in'] and len(m.calls)==1

def test_bad_listing_fails_closed():
    r=Reader(); r.bad.add('/in')
    with pytest.raises(InboxRejected): candidate(r)

def test_changed_account_no_mutation():
    r=Reader(); m=Mutation(r)
    with pytest.raises(InboxRejected): move(r,m,current=lambda:False)
    assert not m.calls

def test_subdirs_and_no_partial_media():
    r=Reader(); r.files['/in'].extend([File('30','folder',is_directory=True),File('2','partial.mkv',0),File('3','partial.mp4.part')]);r.ids['/in/folder']='30';r.files['/in/folder']=[File('4','Movie.2024.mp4')]
    assert {c.item.id for c in discover(r,P('/in'),{'.mkv','.mp4'},current=lambda:True)}=={'1','4'}

def test_names():
    assert exact_title('A.Show', ['A Show']) and exact_title('某动画',['某动画'])
    assert not exact_title('Wrong', ['A Show'])

@pytest.mark.parametrize('status,ok',[('completed',True),('failed',True),('running',False),('unknown',False)])
def test_offline_clear(status,ok):
    assert offline_clear({'refresh_ok':True,'tasks':[{'state':status}]})==ok
    assert not offline_clear({'refresh_ok':False,'tasks':[]})


@pytest.mark.parametrize("value,minutes,cron", [
    (5, 5, "*/5 * * * *"), ("10", 10, "*/10 * * * *"), (15, 15, "*/15 * * * *"),
    (30, 30, "*/30 * * * *"), (60, 60, "0 * * * *"), (None, 5, "*/5 * * * *"),
    (True, 5, "*/5 * * * *"), (1, 5, "*/5 * * * *"), ("bad", 5, "*/5 * * * *"),
])
def test_inbox_schedule_options(value, minutes, cron):
    assert _module.inbox_interval(value) == minutes
    assert _module.inbox_cron(value) == cron


def test_hourly_observation_can_stabilize():
    from types import SimpleNamespace
    candidate = SimpleNamespace(fingerprint=("one",))
    ready, state = _module.observe([candidate], {}, 1000, max_gap_seconds=7260)
    assert not ready
    ready, state = _module.observe([candidate], state, 4601, max_gap_seconds=7260)
    assert ready == [candidate]
    ready, state = _module.observe([candidate], state, 12000, max_gap_seconds=7260)
    assert not ready


def test_cleanup_empty_nested_directories_never_removes_inbox_root():
    r=Reader()
    r.files['/in']=[File('30','old',is_directory=True)]
    r.ids['/in/old']='30'
    r.files['/in/old']=[File('31','empty',is_directory=True)]
    r.ids['/in/old/empty']='31'
    r.files['/in/old/empty']=[]
    m=Mutation(r)
    removed=cleanup_empty_parents(r,m,P('/in/old/empty'),P('/in'),lambda:True)
    assert removed == ['/in/old/empty','/in/old']
    assert '/in' in r.files and r.files['/in']==[]
    assert '/in/old' not in r.files and '/in/old/empty' not in r.files


def test_cleanup_stops_at_nonempty_directory_and_on_incomplete_listing():
    r=Reader()
    r.files['/in']=[File('30','folder',is_directory=True)]
    r.ids['/in/folder']='30'
    r.files['/in/folder']=[File('31','keep.mkv')]
    m=Mutation(r)
    assert cleanup_empty_parents(r,m,P('/in/folder'),P('/in'),lambda:True)==[]
    assert r.files['/in/folder']
    r.bad.add('/in/folder')
    with pytest.raises(InboxRejected):
        cleanup_empty_parents(r,m,P('/in/folder'),P('/in'),lambda:True)
