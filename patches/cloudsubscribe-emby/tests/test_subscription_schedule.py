from datetime import date
from types import SimpleNamespace
from isolated_package import load_module

m = load_module('utils.subscription_schedule')
TODAY = date(2026, 12, 14)


def test_missing_dates_remain_eligible():
    eligible, future = m.split_targets({1, 2, 3}, {1: '2026-12-14', '2': '2026-12-15'}, TODAY)
    assert eligible == [1, 3]
    assert future == {2: date(2026, 12, 15)}


def test_all_future_never_means_complete():
    eligible, future = m.split_targets({1, 2}, {1: '2027-01-01', 2: '2027-01-02'}, TODAY)
    assert not eligible and len(future) == 2
    assert m.next_recheck(future, TODAY) == date(2026, 12, 15)


def test_episode_dict_object_and_conflicting_dates():
    items = [dict(episode_number=1, air_date='2026-12-14'),
             SimpleNamespace(episode_number=2, air_date='2026-12-15'),
             dict(episode_number=2, air_date='2026-12-16'),
             dict(episode_number=3, air_date='unknown'),
             dict(episode_number=4, air_date='2026-12-30')]
    assert m.episode_dates(items) == {1: '2026-12-14', 4: '2026-12-30'}


def test_unknown_incomplete_date_does_not_defer():
    assert m.calendar_date('2027') is None
    assert m.calendar_date('2026-02-30') is None
    assert m.calendar_date('2026-12-14') == TODAY
    assert m.split_targets([1], {1: '2027'}, TODAY) == ([1], {})


def test_cooldown_independent_by_subscription_and_scope():
    now = [0]
    cache = m.SearchCooldowns(clock=lambda: now[0])
    first = ('115', 1, 'S01', 12)
    second = ('115', 2, 'S01', 12)
    assert cache.due(first, 3)
    cache.mark(first)
    now[0] = 3600
    assert not cache.due(first, 3)
    assert cache.due(second, 3)
    assert cache.due(('115', 1, 'S01', 13), 3)
    assert cache.due(('quark', 1, 'S01', 12), 3)
    now[0] = 10800
    assert cache.due(first, 3)


def test_bounds_and_bounded_memory():
    cache = m.SearchCooldowns(clock=lambda: 0, capacity=2)
    for n in range(3):
        cache.mark(n)
    assert cache.due(0, 3) and not cache.due(2, 3)
    assert [m.cooldown_hours(v) for v in [None, 0, 100, '6']] == [3, 1, 24, 6]
