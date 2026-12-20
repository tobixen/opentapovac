import pytest

from opentapovac.config import Config
from opentapovac.plan import JobRequest, PlanError, plan
from opentapovac.rooms import RoomTable

ROOMS = [
    (1, "kjøkken"),
    (2, "living room"),
    (3, "stairs"),
    (4, "bedroom 1"),
    (5, "hall"),
    (6, None),
    (7, "bedroom 2"),
]


@pytest.fixture
def config():
    return Config.from_dict(
        {
            "rooms": {
                "kjøkken": {"aliases": ["kitchen"], "dock": True},
                6: {"aliases": ["outer hall"]},
                "bedroom 2": {"carry_in": True},
                "living room": {"carry_out": True},
                "stairs": {"forbidden": True},
            },
            "order": {"first": ["bedroom 1", 6], "last": ["kjøkken"]},
        }
    )


@pytest.fixture
def table(config):
    return RoomTable(ROOMS, config.rooms)


def ids(runs):
    return [[r.id for r in run.rooms] for run in runs]


def test_order_first_and_last(config, table):
    runs = plan(JobRequest(rooms=["kitchen", "hall", "bedroom 1", "6"], mode="vac"), table, config)
    assert ids(runs) == [[4, 6, 5, 1]]


def test_order_keeps_request_order_for_the_rest(config, table):
    runs = plan(JobRequest(rooms=["kitchen", "6", "hall", "bedroom 1"], mode="vac"), table, config)
    assert ids(runs) == [[4, 6, 5, 1]]
    runs = plan(JobRequest(rooms=["hall", "kitchen"], mode="vac"), table, config)
    assert ids(runs) == [[5, 1]]


def test_sequential_follows_the_order(config, table):
    runs = plan(JobRequest(rooms=["kitchen", "6"], sequential=True), table, config)
    assert ids(runs) == [[6], [1]]


def test_carry_rooms_get_their_own_runs_first(config, table):
    runs = plan(JobRequest(rooms=["kitchen", "living room", "bedroom 2", "hall"], mode="vac"), table, config)
    assert ids(runs) == [[2], [7], [5, 1]]
    assert [(r.carry_in, r.carry_out) for r in runs] == [(False, True), (True, False), (False, False)]


def test_room_both_carry_in_and_out(table):
    config = Config.from_dict({"rooms": {"bedroom 2": {"carry_in": True, "carry_out": True}}})
    [run] = plan(JobRequest(rooms=["bedroom 2"]), RoomTable(ROOMS, config.rooms), config)
    assert run.carry_in
    assert run.carry_out


def test_unknown_rooms_in_order_are_ignored(table):
    config = Config.from_dict({"order": {"first": ["attic"], "last": [99]}})
    runs = plan(JobRequest(rooms=["hall", "kjøkken"], mode="vac"), RoomTable(ROOMS, config.rooms), config)
    assert ids(runs) == [[5, 1]]


def test_forbidden(config, table):
    with pytest.raises(PlanError, match="stairs"):
        plan(JobRequest(rooms=["stairs"]), table, config)
    assert ids(plan(JobRequest(rooms=["stairs"], force=True), table, config)) == [[3]]


def test_settings_from_defaults_and_request(config, table):
    [run] = plan(JobRequest(rooms=["hall"], mode="mop", passes=2), table, config)
    [(_, s)] = run.items
    assert (s.mode, s.suction, s.water, s.passes) == ("mop", 2, 2, 2)


@pytest.mark.parametrize(("rooms", "match"), [([], "no rooms"), (["bathroom"], "bathroom")])
def test_bad_requests(config, table, rooms, match):
    with pytest.raises(PlanError, match=match):
        plan(JobRequest(rooms=rooms), table, config)


def test_bad_mode(config, table):
    with pytest.raises(PlanError, match="mode"):
        plan(JobRequest(rooms=["hall"], mode="turbo"), table, config)


def test_duplicates_dropped(config, table):
    assert ids(plan(JobRequest(rooms=["hall", "5", "Hall"]), table, config)) == [[5]]


def test_warning_when_carry_in_room_not_first(config, table):
    warnings = []
    plan(JobRequest(rooms=["kitchen", "bedroom 2"]), table, config, warnings)
    [w] = warnings
    assert "bedroom 2" in w
    warnings = []
    plan(JobRequest(rooms=["bedroom 2", "kitchen", "living room"]), table, config, warnings)
    assert warnings == []  # carry_out rooms go first too, but need no warning


def modes(runs):
    return [[(r.id, s.mode) for r, s in run.items] for run in runs]


def test_vacuum_then_mop_in_several_rooms_is_split(config, table):
    runs = plan(JobRequest(rooms=["hall", "kitchen"]), table, config)
    assert modes(runs) == [[(5, "vac"), (1, "vac")], [(5, "mop"), (1, "mop")]]


def test_split_can_be_turned_off(config, table):
    config.split_passes = False
    runs = plan(JobRequest(rooms=["hall", "kitchen"]), table, config)
    assert modes(runs) == [[(5, "vac_then_mop"), (1, "vac_then_mop")]]


@pytest.mark.parametrize("mode", ["vac", "mop", "vac_and_mop"])
def test_other_modes_are_not_split(config, table, mode):
    assert len(plan(JobRequest(rooms=["hall", "kitchen"], mode=mode), table, config)) == 1


def mop_runs(runs):
    return [(r.rooms[0].label, r.items[0][1].water, r.items[0][1].passes) for r in runs if len(r.items) == 1]


def test_thorough_vacuums_once_then_mops_each_room_wet_then_damp(config, table):
    """Each mop pass is a run of its own, so the mop is washed at the base in between."""
    vacuum, *mops = plan(JobRequest(rooms=["hall", "kitchen"], thorough=True), table, config)
    assert [(r.label, s.mode, s.passes) for r, s in vacuum.items] == [("hall", "vac", 1), ("kjøkken", "vac", 1)]
    assert {s.mode for r in mops for _, s in r.items} == {"mop"}
    assert mop_runs(mops) == [("hall", 3, 1), ("hall", 0, 1), ("kjøkken", 3, 1), ("kjøkken", 0, 1)]
    assert "extra water" in mops[0].describe()
    assert "no water" in mops[1].describe()


def test_thorough_mop_only_has_no_vacuum_run(config, table):
    runs = plan(JobRequest(rooms=["hall"], thorough=True, mode="mop"), table, config)
    assert mop_runs(runs) == [("hall", 3, 1), ("hall", 0, 1)]


def test_thorough_vacuum_and_mop_vacuums_with_the_wet_pass(config, table):
    wet, damp = plan(JobRequest(rooms=["hall"], thorough=True, mode="vac_and_mop"), table, config)
    assert (wet.items[0][1].mode, wet.items[0][1].water) == ("vac_and_mop", 3)
    assert (damp.items[0][1].mode, damp.items[0][1].water) == ("mop", 0)


def test_thorough_leaves_what_was_asked_for(config, table):
    """passes: the mop runs per room, the first one wet; water: that of the wet one."""
    _, *mops = plan(JobRequest(rooms=["hall"], thorough=True, water=2, passes=3), table, config)
    assert mop_runs(mops) == [("hall", 2, 1), ("hall", 0, 1), ("hall", 0, 1)]


def test_thorough_without_mopping_is_refused(config, table):
    with pytest.raises(PlanError, match="mop"):
        plan(JobRequest(rooms=["hall"], thorough=True, mode="vac"), table, config)


def test_thorough_without_a_base_stays_one_run(config, table):
    [run] = plan(JobRequest(rooms=["hall"], thorough=True, mode="vac_and_mop"), table, config, has_base=False)
    assert (run.items[0][1].passes, run.items[0][1].water) == (2, 3)
    assert len(plan(JobRequest(rooms=["hall", "kitchen"], force=True), table, config, has_base=False)) == 1


def test_thorough_is_never_less_than_the_default(config, table):
    config.defaults.passes = 3
    _, *mops = plan(JobRequest(rooms=["hall"], thorough=True), table, config)
    assert len(mops) == 3
