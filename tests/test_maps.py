"""Several maps: the house (42, with the base) and the attic (43, without one)."""

import asyncio
import json

import pytest

from opentapovac.engine import Engine, JobRequest, PlanError
from opentapovac.maps import MapBook
from opentapovac.monitor import Monitor, MonitorParams, Observation
from opentapovac.robot import RobotError
from opentapovac.rooms import RoomTable
from opentapovac.tracks import Track
from tests.conftest import FakeClock, FakeRobot, b64, make_map, record, vac

HOUSE, ATTIC = 42, 43
ATTIC_MAP = make_map(
    map_id=ATTIC, rooms=[{"id": 1, "type": "room", "name": b64("loft")}], real_charge_coor=None, width=10
)


def map_info(current=HOUSE, locked=1):
    return {
        "current_map_id": current,
        "auto_change_map": False,
        "map_list": [
            {"map_id": HOUSE, "map_name": b64("house"), "map_locked": 1, "is_base_exist": True},
            {"map_id": ATTIC, "map_name": b64("attic"), "map_locked": locked, "is_base_exist": False},
        ],
    }


def switch(map_id):
    return ("setMapInfo", {"current_map_id": map_id})


def two_maps(config, events, statuses=(16,), current=HOUSE, locked=1):
    robot = FakeRobot(statuses, map_info=map_info(current, locked))
    robot.map_data_replies = {ATTIC: ATTIC_MAP}
    clock = FakeClock()
    return Engine(robot, config, events, clock=clock, sleep=clock.sleep), robot


def codes(events):
    return [r["code"] for r in events.recent()]


async def until(pred):
    for _ in range(10000):
        if pred():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition never came true")


def runs(robot):
    return [[a["id"] for a in p["area_list"]] for m, p in robot.sent if m == "runCleanTask" and p["clean_on"]]


async def test_each_map_has_its_rooms(config, events):
    engine, _ = two_maps(config, events, current=ATTIC)
    await engine.refresh_rooms()
    assert [r.label for r in engine.book.get(HOUSE).rooms] == ["kjøkken", "outer hall", "stairs"]
    assert [r.label for r in engine.book.get(ATTIC).rooms] == ["loft"]
    assert [r.label for r in engine.rooms] == ["loft"]  # the current map's
    again = MapBook.load(config.maps_cache, config)
    assert [(m.id, m.name, m.has_base, [r.label for r in m.rooms]) for m in again] == [
        (HOUSE, "house", True, ["kjøkken", "outer hall", "stairs"]),
        (ATTIC, "attic", False, ["loft"]),
    ]


async def test_reloading_the_attic_leaves_the_house_rooms(config, events):
    """2026-12-15: the attic's only room replaced the house's, also after a restart."""
    engine, robot = two_maps(config, events)
    await engine.refresh_rooms()
    robot.map_info_reply = map_info(ATTIC)
    await engine.map_png(refresh=True)
    assert len(engine.book.get(HOUSE).rooms) == 3
    assert engine.plan(JobRequest(rooms=["kitchen"]))[0].rooms[0].id == 1


async def test_rooms_cache_from_before_goes_to_the_map_with_the_base(config, events):
    RoomTable.from_map(make_map(), config.rooms).save(config.rooms_cache)
    engine, robot = two_maps(config, events, [16, 1, 4, 16], current=HOUSE)
    assert [r.label for r in engine.rooms] == ["kjøkken", "outer hall", "stairs"]
    job = await engine.run(JobRequest(rooms=["kitchen"]))
    assert job.state == "done", job.message
    assert job.map_id == HOUSE
    assert len(engine.book.get(HOUSE).rooms) == 3


def test_config_section_per_map(config):
    config.maps = {"attic": {"rooms": {1: {"aliases": ["junk room"]}}, "defaults": {"mode": "vac"}}}
    config.order = {"first": [1]}
    book = MapBook(config)
    book.note(map_info())
    book.set_rooms(ATTIC, ATTIC_MAP)
    attic, house = book.get(ATTIC), book.get(HOUSE)
    assert attic.rooms.resolve("junk room").id == 1
    assert attic.config.defaults.mode == "vac"
    assert attic.config.order == {}  # the house's: its room ids mean other rooms here
    assert attic.config.presets == []
    assert house.config.order == {"first": [1]}
    assert book.find("attic") is book.find(str(ATTIC)) is attic


def test_a_deleted_map_is_forgotten(config):
    book = MapBook(config)
    book.note(map_info())
    info = map_info()
    del info["map_list"][1]
    book.note(info)
    assert [m.id for m in book] == [HOUSE]


async def test_map_without_a_base_is_drawn(config, events):
    """The attic's has no `real_charge_coor` (2026-12-16)."""
    engine, _ = two_maps(config, events, current=ATTIC)
    assert (await engine.map_png()).startswith(b"\x89PNG")


async def test_map_read_from_another_map_is_read_again_once_current(config, events):
    """Read while the attic is the current map, the house's comes without the base's position (2026-12-16)."""
    engine, robot = two_maps(config, events, current=ATTIC)
    robot.map_data_replies[HOUSE] = make_map(real_charge_coor=None)
    await engine.map_png(map_id=HOUSE)
    robot.map_data_replies[HOUSE] = make_map()
    await engine.switch_map(HOUSE)
    assert (await engine._robot_map())["real_charge_coor"] == [100, 100, 0]


async def test_unknown_map(config, events):
    engine, _ = two_maps(config, events)
    with pytest.raises(PlanError, match="cellar"):
        await engine.submit(JobRequest(rooms=["1"], map="cellar"))


async def attic_job(config, events, no_idle_wait=False, **kw):
    engine, robot = two_maps(config, events, **kw)
    job = await engine.submit(JobRequest(rooms=["loft"], map="attic", no_idle_wait=no_idle_wait))
    await until(lambda: job.question is not None or not job.active)
    return engine, robot, job


async def test_job_in_the_attic(config, events):
    engine, robot, job = await attic_job(config, events)
    assert "attic" in job.question.text
    assert robot.sent == [switch(ATTIC)]  # with the question: carried while it already has the right map
    robot.statuses = [vac(0)] * 5 + [vac(1), vac(1), vac(0)]
    engine.answer(job.id, "done")
    await engine.wait()
    assert job.state == "done", job.message
    assert runs(robot) == [[1]]
    assert robot.sent[1][1]["area_list"][0]["clean_type"] == 0  # vacuum and mop: no base to fit the mop at
    assert "carry_home" in codes(events)
    assert robot.sent[-1] == switch(HOUSE)  # still upstairs: ready for its home button downstairs
    assert "no_record" in codes(events)  # it may have stopped early
    assert "gave up" not in job.message
    assert Track(None).map_id is None
    assert engine.track.map_id == ATTIC


async def test_no_idle_wait_holds_across_the_carry(config, events):
    # charging on the base: it waits for idle before the carry question, and the flag is for after it
    engine, robot, job = await attic_job(config, events, no_idle_wait=True, statuses=(5,))
    assert "attic" in job.question.text
    robot.statuses = [vac(0, 4)] * 4 + [vac(1), vac(1), vac(0)]
    engine.answer(job.id, "done")
    await engine.wait()
    assert job.state == "done", job.message
    assert runs(robot) == [[1]]
    assert robot.left_at_sends[0] > 3  # put down lifted, and sent at once, without its button


async def test_attic_job_cancelled_switches_back(config, events):
    engine, robot, job = await attic_job(config, events)
    engine.answer(job.id, "cancel")
    await engine.wait()
    assert job.state == "failed"
    assert robot.sent == [switch(ATTIC), switch(HOUSE)]


async def test_attic_job_cancelled_after_the_carry_keeps_the_map(config, events):
    engine, robot, job = await attic_job(config, events)
    robot.statuses = [vac(0)]
    engine.answer(job.id, "cancel")
    await engine.wait()
    assert robot.sent == [switch(ATTIC)]


async def test_attic_job_stopped_while_waiting_for_the_carry_switches_back(config, events):
    engine, robot, job = await attic_job(config, events)
    await engine.stop()
    assert job.state == "stopped"
    assert switch(HOUSE) in robot.sent


async def test_attic_job_in_the_attic_already(config, events):
    engine, robot, job = await attic_job(config, events, statuses=[0] * 8 + [1, 1, 0], current=ATTIC)
    await engine.wait()
    assert job.state == "done", job.message
    assert runs(robot) == [[1]]
    assert switch(ATTIC) not in robot.sent


async def test_switch_not_taken_fails_the_job(config, events):
    engine, robot = two_maps(config, events)
    robot.takes_map_switch = False
    job = await engine.run(JobRequest(rooms=["loft"], map="attic"))
    assert job.state == "failed"
    assert "map" in job.message
    assert runs(robot) == []


async def test_vacuum_then_mop_needs_force_without_a_base(config, events):
    engine, _ = two_maps(config, events)
    await engine.refresh_rooms()
    with pytest.raises(PlanError, match="base"):
        engine.plan(JobRequest(rooms=["loft"], map="attic", mode="vac_then_mop"))
    assert engine.plan(JobRequest(rooms=["loft"], map="attic", mode="vac_then_mop", force=True))


async def test_house_job_from_the_attic_waits_for_the_base(config, events):
    engine, robot = two_maps(config, events, [0], current=ATTIC)
    job = await engine.submit(JobRequest(rooms=["kitchen"]))
    await until(lambda: job.question is not None)
    assert robot.sent == [switch(HOUSE)]  # before the carry: put down near the base, it must find its way
    robot.statuses = [vac(0), vac(4), vac(4), vac(16), vac(16), vac(1), vac(4), vac(16)]  # its home button
    await engine.wait()
    assert job.state == "done", job.message
    assert [m for m, _ in robot.sent] == ["setMapInfo", "runCleanTask"]  # not paused on its way to the base
    assert runs(robot) == [[1]]


async def test_back_on_the_base_the_map_is_switched_back(config, events):
    engine, robot = two_maps(config, events, [0], current=ATTIC)
    await engine.watch_step()
    assert robot.sent == []
    robot.statuses = [vac(5)]
    await engine.watch_step()
    assert robot.sent == [switch(HOUSE)]
    await engine.watch_step()
    assert robot.sent == [switch(HOUSE)]


async def test_switched_by_hand_on_the_base_is_left_alone(config, events):
    """Someone is about to carry it."""
    engine, robot = two_maps(config, events, [5])
    await engine.watch_step()
    await engine.switch_map(ATTIC)
    await engine.watch_step()
    assert robot.sent == [switch(ATTIC)]
    assert engine.map_id == ATTIC


async def test_switch_refused_during_a_job_and_for_an_unknown_map(config, events):
    engine, robot = two_maps(config, events, [16, 1])
    with pytest.raises(PlanError, match="no map"):
        await engine.switch_map(7)
    await engine.submit(JobRequest(rooms=["kitchen"]))
    with pytest.raises(PlanError, match="job"):
        await engine.switch_map(ATTIC)
    await engine.stop()
    assert switch(ATTIC) not in robot.sent


async def test_home_and_goto_mind_the_map(config, events):
    engine, robot = two_maps(config, events, [0], current=ATTIC)
    await engine.refresh_rooms()
    with pytest.raises(PlanError, match="no base"):
        await engine.home()
    with pytest.raises(PlanError, match="house"):
        await engine.goto((300, 200), map_id=HOUSE)
    assert robot.sent == []
    await engine.goto((300, 200), map_id=ATTIC)
    assert robot.sent[-1][0] == "gotoPoint"


async def test_no_guide_home_without_a_base(config, events):
    config.home_route = ["loft"]  # a room that is there
    engine, robot = two_maps(config, events, [vac(0, 21)], current=ATTIC)
    await engine.watch_step()
    await engine.watch_step()
    assert robot.sent == []


async def test_unlocked_map_is_refused_and_can_be_locked(config, events):
    engine, robot, job = await attic_job(config, events, statuses=[0], current=ATTIC, locked=0)
    await engine.wait()
    assert job.state == "failed"
    assert "not locked" in job.message
    await engine.lock_map(ATTIC)
    assert robot.sent[-1] == ("setMapInfo", {"map_list": [{"map_id": ATTIC, "map_locked": True}]})


async def test_tracks_are_shown_on_their_own_map(config, events):
    engine, _ = two_maps(config, events)
    await engine.refresh_rooms()
    for name, map_id in (("old", None), ("house", HOUSE), ("attic", ATTIC)):
        Track(config.tracks_dir / f"{name}.json", [{"path_id": 1, "n": 1, "points": []}], map_id).save()
    assert Track.load(config.tracks_dir / "attic.json").map_id == ATTIC
    assert json.loads((config.tracks_dir / "attic.json").read_text())["map_id"] == ATTIC
    names = {m: {t.path.stem for t in engine.recent_tracks(None, m)} for m in (HOUSE, ATTIC)}
    assert names == {HOUSE: {"old", "house"}, ATTIC: {"attic"}}


async def test_app_run_after_a_job_that_never_got_going_has_its_own_track(config, events):
    """Else it is added to the track of the job before."""
    engine, robot = two_maps(config, events, [16, 1, 4, 16])
    await engine.run(JobRequest(rooms=["kitchen"]))
    first = engine.track.path
    await engine.watch_step()
    robot.statuses = [vac(1)]  # started from the app
    robot.path = (9, [(1, 0), (100, 100)])
    await engine.submit(JobRequest(rooms=["kitchen"]))
    await until(lambda: "waiting" in codes(events))
    await engine.stop()
    await engine.watch_step()
    assert engine.track.path != first
    assert engine.track.path.name.startswith("app-")


@pytest.mark.parametrize("still", [0, 8])
def test_without_a_base_standing_still_is_the_end(still):
    m = Monitor(sent_at=0, params=MonitorParams(), has_base=False)
    for t, s in [(10, 1), (30, 1), (50, still), (80, still)]:
        m.step(Observation(t, s))
    assert m.phase == "running"
    [done] = [e for e in m.step(Observation(120, still)) if e.code == "done"]
    assert m.phase == "done"
    assert "dock" not in done.msg


def test_without_a_base_an_error_is_not_the_end():
    m = Monitor(sent_at=0, params=MonitorParams(), has_base=False)
    for t, s in [(10, 1), (30, 1)]:
        m.step(Observation(t, s))
    for t in (50, 120, 200):
        m.step(Observation(t, 0, (3,)))
    assert m.phase == "running"


async def test_map_switch_failing_is_said(config, events):
    engine, robot = two_maps(config, events)
    await engine.watch_step()
    robot.statuses = [vac(0)]
    await engine.watch_step()
    robot.map_info_reply = map_info(ATTIC)
    robot.fail = {"setMapInfo": "-40210"}
    robot.statuses = [vac(5)]
    await engine.watch_step()
    await engine.watch_step()
    assert codes(events).count("map_switch_failed") == 1  # said once, tried on every look
    robot.fail = {}
    await engine.watch_step()
    assert robot.sent == [switch(HOUSE)]


async def test_clean_record_in_the_attic_is_a_finished_run(config, events):
    engine, robot = two_maps(config, events, [0] * 8 + [1, 1, 0], current=ATTIC)
    robot.next_record = record(200, 13, 7)
    job = await engine.run(JobRequest(rooms=["loft"], map="attic"))
    assert job.state == "done", job.message
    assert "no_record" not in codes(events)


async def test_after_an_attic_job_the_base_switches_the_map(config, events):
    """Carried down between two looks of the watcher: it never sees the robot off the base."""
    engine, robot = two_maps(config, events, [0] * 8 + [1, 1, 0], current=ATTIC)
    await engine.run(JobRequest(rooms=["loft"], map="attic"))
    robot.statuses = [vac(5)]
    await engine.watch_step()
    assert robot.sent[-1] == switch(HOUSE)


async def test_daemon_started_with_the_attic_map_on_the_base(config, events):
    """Restarted while someone was asked to carry the robot up."""
    engine, robot = two_maps(config, events, [5], current=ATTIC)
    await engine.watch_step()
    assert robot.sent == [switch(HOUSE)]


async def test_switch_taken_but_not_read_back_is_undone(config, events):
    engine, robot = two_maps(config, events)
    await engine.refresh_rooms()
    raw = robot._raw

    async def deaf_once(method, params):
        if method == "getMapInfo" and robot.sent == [switch(ATTIC)]:
            raise RobotError("timeout")
        return await raw(method, params)

    robot._raw = deaf_once
    job = await engine.run(JobRequest(rooms=["loft"], map="attic"))
    assert job.state == "failed"
    robot._raw = raw
    await engine.watch_step()
    assert robot.map_info_reply["current_map_id"] == HOUSE


async def test_no_watch_on_the_base_room_without_a_base(config, events):
    engine, _ = two_maps(config, events, [4], current=ATTIC)
    await engine.watch_step()
    await engine.watch_step()
    assert "dock_room_unknown" not in codes(events)


async def test_map_gone_fails_the_job(config, events):
    """Mapped again in the app, the attic has a new id; its rooms must not be taken for the house's."""
    engine, robot = two_maps(config, events, [16, 1])
    await engine.refresh_rooms()
    first = await engine.submit(JobRequest(rooms=["kitchen"]))
    queued = await engine.submit(JobRequest(rooms=["loft"], map="attic"))
    await until(lambda: runs(robot))
    info = map_info()
    info["map_list"].pop()
    robot.map_info_reply = info
    robot.statuses = [vac(1), vac(4), vac(16)]
    await engine.wait()
    assert (first.state, queued.state) == ("done", "failed")
    assert "map" in queued.message
    assert runs(robot) == [[1]]
    with pytest.raises(PlanError, match="no map"):
        await engine.submit(JobRequest(rooms=["loft"], map="attic"))


async def test_map_switched_in_the_app_during_the_carry(config, events):
    engine, robot, job = await attic_job(config, events)
    robot.map_info_reply = map_info(HOUSE)
    robot.statuses = [vac(0)]
    engine.answer(job.id, "done")
    await engine.wait()
    assert job.state == "failed"
    assert runs(robot) == []


async def test_goto_during_the_carry_question_is_not_sent_on_another_map(config, events):
    engine, robot, job = await attic_job(config, events)
    with pytest.raises(PlanError, match="switched"):
        await engine.goto((300, 200), map_id=ATTIC)
    assert job.state == "stopped"
    assert robot.sent == [switch(ATTIC), switch(HOUSE)]


async def test_second_attic_run_is_not_sent_from_the_base(config, events):
    engine, robot = two_maps(config, events, [0] * 8 + [1, 1, 0, 0, 0, 0, 5], current=ATTIC)
    robot.map_data_replies[ATTIC] = {
        **ATTIC_MAP,
        "area_list": [{"id": i, "type": "room", "name": b64(n)} for i, n in ((1, "loft"), (6, "closet"))],
    }
    job = await engine.submit(JobRequest(rooms=["loft", "closet"], map="attic", sequential=True))
    await until(lambda: job.question is not None or not job.active)
    assert job.question is not None, job.message
    assert job.question.code == "change_floor"
    assert runs(robot) == [[1]]
    await engine.stop()


async def test_home_asks_which_map_it_is_on(config, events):
    """Right after a start, or switched in the app."""
    engine, robot = two_maps(config, events, [0], current=ATTIC)
    with pytest.raises(PlanError, match="no base"):
        await engine.home()
    robot.fail = {"getMapInfo": "timeout"}
    engine.map_id = HOUSE
    await engine.home()  # no answer: better a try than no way home
    assert robot.sent == [("setSwitchCharge", {"switch_charge": True})]


async def test_status_reads_the_map(config, events):
    engine, robot = two_maps(config, events)
    assert (await engine.status())["map"]["label"] == "house"
    robot.map_info_reply = map_info(ATTIC)
    assert (await engine.status())["map"]["label"] == "attic"


async def test_unlocked_map_is_refused_before_the_carry(config, events):
    engine, robot, job = await attic_job(config, events, locked=0)
    assert job.state == "failed"
    assert "not locked" in job.message
    assert robot.sent == []


async def test_old_cache_with_the_attics_room_is_not_the_house(config, events):
    RoomTable.from_map(ATTIC_MAP, {}).save(config.rooms_cache)
    engine, _ = two_maps(config, events, [0])
    await engine.watch_step()
    with pytest.raises(PlanError, match="loft"):
        await engine.submit(JobRequest(rooms=["loft"]))
    assert len(engine.book.get(HOUSE).rooms) == 3


async def test_waiting_for_the_base_records_no_track(config, events):
    engine, robot = two_maps(config, events, [16, 1, 4, 16])
    await engine.run(JobRequest(rooms=["kitchen"]))
    robot.map_info_reply = map_info(ATTIC)
    robot.statuses = [vac(0)]
    robot.path = (9, [(1, 0), (100, 100)])
    job = await engine.submit(JobRequest(rooms=["kitchen"]))
    await until(lambda: job.question is not None)
    for _ in range(200):
        await asyncio.sleep(0)
    assert robot.path_calls == []
    await engine.stop()


async def test_config_sections_are_checked(config, events):
    config.maps = {"ATTIC": {"rooms": {1: {"forbidden": True}}}, "House": {"rooms": {}}, "cellar": {}}
    engine, _ = two_maps(config, events)
    await engine.refresh_rooms()
    await engine.refresh_rooms()
    with pytest.raises(PlanError, match="forbidden"):
        engine.plan(JobRequest(rooms=["loft"], map="attic"))
    assert engine.book.get(HOUSE).rooms.resolve("stairs").forbidden  # the top-level settings still hold
    said = [r["msg"] for r in events.recent() if r["code"] == "config"]
    assert len(said) == 2
    assert any("cellar" in m for m in said)
    assert any("House" in m for m in said)


def test_asleep_with_an_error_without_a_base_gives_up():
    m = Monitor(sent_at=0, params=MonitorParams(), has_base=False)
    for t, s, e in [(10, 1, ()), (30, 1, ()), (50, 0, (3,)), (100, 8, (3,)), (400, 8, (3,))]:
        m.step(Observation(t, s, e))
    assert m.phase == "failed"


async def test_started_by_its_button_is_the_jobs_run(config, events):
    """2026-12-16: the job waited for that run to end, recorded nothing of it, and cleaned the attic again."""
    engine, robot, job = await attic_job(config, events)
    robot.next_record = None
    robot.path = (9, [(1, 0), (100, 100), (200, 100)])
    robot.statuses = [vac(0)] * 2 + [vac(1)] * 3 + [vac(4), vac(0)]
    engine.answer(job.id, "done")
    await engine.wait()
    assert job.state == "done", job.message
    assert runs(robot) == []
    assert "own_start" in codes(events)
    assert engine.track.path.name == f"{job.id}.json"
    assert engine.track.map_id == ATTIC
    assert engine.track.points()[0]


async def test_started_by_its_button_needs_no_answer(config, events):
    engine, robot, job = await attic_job(config, events)
    robot.statuses = [vac(0, 4), vac(0), vac(1), vac(1), vac(1), vac(4), vac(0)]
    await engine.wait()
    assert job.state == "done", job.message
    assert runs(robot) == []
    assert robot.sent == [switch(ATTIC), switch(HOUSE)]  # back only once it is done


async def test_own_start_covers_every_run_of_the_job(config, events):
    """Its button cleans the whole map, with its own settings: not judged by the job's mode."""
    engine, robot = two_maps(config, events)
    robot.map_data_replies[ATTIC] = {
        **ATTIC_MAP,
        "area_list": [{"id": i, "type": "room", "name": b64(n)} for i, n in ((1, "loft"), (6, "closet"))],
    }
    robot.clean_info_reply["clean_percent"] = 100
    robot.mop = False
    robot.next_record = None
    job = await engine.submit(JobRequest(rooms=["loft", "closet"], map="attic", sequential=True))
    await until(lambda: job.question is not None)
    robot.statuses = [vac(0), vac(1)]
    await until(lambda: "started" in codes(events))
    robot.records.append(record(300))
    robot.statuses = [vac(1), vac(1), vac(0)]
    await engine.wait()
    assert job.state == "done", job.message
    assert runs(robot) == []
    assert "no_mop_pass" not in codes(events)


async def test_cleaning_from_the_base_during_the_question_is_not_the_jobs_run(config, events):
    """Started in the app before anyone lifted it: on the wrong floor."""
    engine, robot, job = await attic_job(config, events)
    robot.statuses = [vac(16), vac(1)]
    for _ in range(300):
        await asyncio.sleep(0)
    assert job.state == "waiting"
    assert "own_start" not in codes(events)
    await engine.stop()


async def test_carried_down_before_the_run_was_sent_asks_again(config, events):
    engine, robot, job = await attic_job(config, events)
    robot.statuses = [vac(5)]
    engine.answer(job.id, "done")
    await until(lambda: codes(events).count("ask") == 2 or not job.active)
    assert job.active, job.message
    assert runs(robot) == []
    await engine.stop()


async def test_button_on_a_robot_already_standing_upstairs(config, events):
    """Off the base when the job came, the house's map still on: cleaning at the first look after the question."""
    engine, robot, job = await attic_job(config, events, statuses=[0])
    robot.statuses = [vac(1), vac(1), vac(1), vac(0)]
    await engine.wait()
    assert job.state == "done", job.message
    assert runs(robot) == []


async def test_button_after_contact_was_lost_on_the_stairs(config, events):
    """The coverage is poor where the robot is put down: the lift and the standing still may go unseen."""
    engine, robot, job = await attic_job(config, events)
    robot.fail = {"getVacStatus": "timeout"}
    for _ in range(50):
        await asyncio.sleep(0)
    robot.fail = {}
    robot.statuses = [vac(1), vac(1), vac(1), vac(0)]
    await engine.wait()
    assert job.state == "done", job.message
    assert runs(robot) == []


@pytest.mark.parametrize("done_first", [False, True])
async def test_put_back_on_the_base_and_started_there_is_not_the_jobs_run(config, events, done_first):
    engine, robot, job = await attic_job(config, events)
    robot.statuses = [vac(0, 4), vac(5), vac(5), vac(1)]
    if done_first:
        engine.answer(job.id, "done")
    for _ in range(300):
        await asyncio.sleep(0)
    assert "own_start" not in codes(events)
    await engine.stop()


async def test_paused_right_after_its_button_start(config, events):
    engine, robot, job = await attic_job(config, events)
    robot.statuses = [vac(0), vac(1), vac(7)]
    await until(lambda: "own_start" in codes(events))
    for _ in range(300):  # longer than `start_timeout`
        await asyncio.sleep(0)
    assert job.active, job.message
    robot.statuses = [vac(1), vac(0)]
    await engine.wait()
    assert job.state == "done", job.message


async def test_own_start_minds_no_carry_rooms(config, events):
    config.maps = {"attic": {"rooms": {1: {"carry_in": True, "carry_out": True}}}}
    engine, robot, job = await attic_job(config, events)
    robot.statuses = [vac(0), *[vac(1)] * 8, vac(4), vac(0)]
    await engine.wait()
    assert job.state == "done", job.message
    assert robot.sent == [switch(ATTIC), switch(HOUSE)]


async def test_own_start_is_drawn_as_what_it_did(config, events):
    engine, robot = two_maps(config, events)
    robot.mop = True
    robot.path = (9, [(1, 0), (100, 100), (200, 100)])
    job = await engine.submit(JobRequest(rooms=["loft"], map="attic", mode="vac"))
    await until(lambda: job.question is not None)
    robot.statuses = [vac(0), vac(1), vac(1), vac(1), vac(0)]
    await engine.wait()
    assert engine.track.segments[0]["marks"][0][2] == "mop"


async def test_own_start_instead_of_the_repeat_ends_the_job(config, events):
    engine, robot = two_maps(config, events, [0], current=ATTIC)
    robot.map_data_replies[ATTIC] = {
        **ATTIC_MAP,
        "area_list": [{"id": i, "type": "room", "name": b64(n)} for i, n in ((1, "loft"), (6, "closet"))],
    }
    await engine.refresh_rooms()
    calls = []

    async def run_once(job, run, again=False):
        calls.append(again)
        if again:
            job.own_start = Observation(0, 1)
        return ["unfinished"], True

    async def may_redo(*_):
        return True

    engine._run_once, engine._may_redo = run_once, may_redo
    job = await engine.run(JobRequest(rooms=["loft", "closet"], map="attic", sequential=True))
    assert job.state == "done", job.message
    assert calls == [False, True]


async def test_no_map_with_a_base(config, events):
    """ "Delete dock" on the only map: a job goes out as it did before there were several."""
    info = map_info()
    info["map_list"] = [{**info["map_list"][0], "is_base_exist": False}]
    robot = FakeRobot([16, 16, 1, 1, 0], map_info=info)
    clock = FakeClock()
    engine = Engine(robot, config, events, clock=clock, sleep=clock.sleep)
    job = await engine.submit(JobRequest(rooms=["kjøkken"]))
    await until(lambda: not job.active or len(runs(robot)) > 0)
    assert runs(robot) == [[1]]
    await engine.stop()


def losing(robot, method, n):
    """`robot`, with the first `n` replies to `method` after the carry lost; whether the command arrived."""
    raw, left = robot._raw, [n]

    async def lossy(m, params):
        if m == method and left[0] and (m != "runCleanTask" or params["clean_on"]):
            left[0] -= 1
            raise RobotError("timeout")
        return await raw(m, params)

    robot._raw = lossy


async def test_poor_contact_after_the_carry_does_not_fail_the_job(config, events):
    engine, robot, job = await attic_job(config, events)
    losing(robot, "getMapInfo", 2)
    robot.statuses = [vac(0)] * 6 + [vac(1), vac(1), vac(0)]
    engine.answer(job.id, "done")
    await engine.wait()
    assert job.state == "done", job.message
    assert runs(robot) == [[1]]


async def test_run_that_did_not_arrive_is_sent_again(config, events):
    engine, robot, job = await attic_job(config, events)
    losing(robot, "runCleanTask", 1)
    robot.statuses = [vac(0)] * 16
    engine.answer(job.id, "done")
    await until(lambda: runs(robot) or not job.active)
    assert runs(robot) == [[1]]
    robot.statuses = [vac(1), vac(1), vac(0)]
    await engine.wait()
    assert job.state == "done", job.message


async def test_run_whose_reply_was_lost_is_not_sent_again(config, events):
    engine, robot, job = await attic_job(config, events)
    raw = robot._raw

    async def reply_lost(m, params):
        result = await raw(m, params)
        if m == "runCleanTask" and params["clean_on"]:
            robot.statuses = [vac(1), vac(1), vac(1), vac(0)]
            raise RobotError("timeout")
        return result

    robot._raw = reply_lost
    robot.statuses = [vac(0)]
    engine.answer(job.id, "done")
    await engine.wait()
    assert job.state == "done", job.message
    assert runs(robot) == [[1]]


async def test_next_attic_job_keeps_the_map(config, events):
    engine, robot, job = await attic_job(config, events)
    second = await engine.submit(JobRequest(rooms=["loft"], map="attic"))
    robot.statuses = [vac(0)] * 5 + [vac(1), vac(1), vac(0)]
    engine.answer(job.id, "done")
    await until(lambda: job.state == "done")
    assert switch(HOUSE) not in robot.sent
    await until(lambda: len(runs(robot)) == 2)
    robot.statuses = [vac(1), vac(0)]
    await engine.wait()
    assert second.state == "done", second.message
    assert robot.sent[-1] == switch(HOUSE)


async def stand_still(engine):
    """The watcher's looks while the robot does what it does for as long as `settle`."""
    await engine.watch_step()
    engine.clock.t += engine.config.settle
    await engine.watch_step()


async def test_stopped_in_the_attic_the_map_is_switched_once_it_stands_still(config, events):
    engine, robot, job = await attic_job(config, events)
    robot.statuses = [vac(0)] * 5 + [vac(1)]
    engine.answer(job.id, "done")
    await until(lambda: "started" in codes(events))
    await engine.stop()
    await engine.watch_step()  # still rolling
    assert switch(HOUSE) not in robot.sent
    robot.statuses = [vac(0)]
    await stand_still(engine)
    assert robot.sent[-1] == switch(HOUSE)


async def test_after_an_app_run_in_the_attic_the_map_is_switched(config, events):
    engine, robot = two_maps(config, events, [0], current=ATTIC)
    await engine.watch_step()
    await engine.watch_step()
    assert robot.sent == []  # put there with "use this map", perhaps about to be started
    robot.statuses = [vac(1)]
    await engine.watch_step()
    robot.statuses = [vac(0)]
    await engine.watch_step()
    assert robot.sent == []  # it may be started again
    await stand_still(engine)
    assert robot.sent == [switch(HOUSE)]
    assert "carry_home" in codes(events)


async def test_job_refused_in_the_attic_leaves_the_map(config, events):
    engine, robot, job = await attic_job(config, events, statuses=[0], current=ATTIC, locked=0)
    await engine.wait()
    assert job.state == "failed"
    await engine.watch_step()
    assert robot.sent == []


async def test_switch_after_the_job_failing_is_tried_again(config, events):
    engine, robot = two_maps(config, events, [0] * 8 + [1, 1, 0], current=ATTIC)
    robot.fail = {"setMapInfo": "timeout"}
    job = await engine.run(JobRequest(rooms=["loft"], map="attic"))
    assert job.state == "done", job.message
    assert "map_switch_failed" in codes(events)
    robot.fail = {}
    await engine.watch_step()
    assert robot.sent[-1] == switch(HOUSE)


async def test_sent_home_from_the_page_once_carried_down(config, events):
    engine, robot = two_maps(config, events, [0], current=ATTIC)
    job = await engine.submit(JobRequest(rooms=["kitchen"]))
    await until(lambda: job.question is not None)
    assert job.question.choices == ["send it home", "go on"]
    engine.answer(job.id, "send it home")
    await until(lambda: robot.sent[-1][0] == "setSwitchCharge")
    await until(lambda: job.question is not None)  # until it is there
    robot.statuses = [vac(4), vac(16), vac(16), vac(1), vac(4), vac(16)]
    await engine.wait()
    assert job.state == "done", job.message
    assert ("setRobotPause", {"pause": True}) not in robot.sent


async def attic_run_done(config, events):
    """An attic job has ended, and the robot still stands there."""
    engine, robot = two_maps(config, events, [0] * 8 + [1, 1, 0], current=ATTIC)
    job = await engine.run(JobRequest(rooms=["loft"], map="attic"))
    assert job.state == "done", job.message
    assert robot.sent[-1] == switch(HOUSE)
    return engine, robot


async def asks_for_the_carry_down(engine, robot):
    n = len(runs(robot))
    job = await engine.submit(JobRequest(rooms=["kitchen"]))
    await until(lambda: job.question is not None or not job.active or len(runs(robot)) > n)
    assert len(runs(robot)) == n
    assert job.question.code == "carry_back"
    return job


async def test_house_job_before_the_carry_down_asks_for_it(config, events):
    engine, robot = await attic_run_done(config, events)
    await asks_for_the_carry_down(engine, robot)
    await engine.stop()
    job = await asks_for_the_carry_down(engine, robot)  # stopped: it is still up there
    robot.statuses = [vac(16), vac(16), vac(1), vac(4), vac(16)]
    await engine.wait()
    assert job.state == "done", job.message


async def test_house_job_before_the_carry_down_asks_for_it_after_a_restart(config, events):
    _, robot = await attic_run_done(config, events)
    clock = FakeClock()
    engine = Engine(robot, config, events, clock=clock, sleep=clock.sleep)
    await asks_for_the_carry_down(engine, robot)
    await engine.stop()


async def test_house_job_stopped_during_the_carry_question_asks_again(config, events):
    """Carried up by hand, and nothing has run there."""
    engine, robot = two_maps(config, events, [0], current=ATTIC)
    await asks_for_the_carry_down(engine, robot)
    await engine.stop()
    await asks_for_the_carry_down(engine, robot)
    await engine.stop()


async def test_told_to_go_on_it_is_not_asked_again(config, events):
    """An unpowered base never shows."""
    engine, robot = await attic_run_done(config, events)
    job = await asks_for_the_carry_down(engine, robot)
    n = len(runs(robot))
    engine.answer(job.id, "go on")
    await until(lambda: len(runs(robot)) > n)
    await engine.stop()
    job = await engine.submit(JobRequest(rooms=["kitchen"]))
    await until(lambda: len(runs(robot)) > n + 1)
    assert job.question is None
    await engine.stop()


async def test_seen_on_the_base_it_is_down(config, events):
    engine, robot = await attic_run_done(config, events)
    robot.statuses = [vac(16)]
    await engine.watch_step()
    robot.statuses = [vac(0)]  # standing in the house
    n = len(runs(robot))
    job = await engine.submit(JobRequest(rooms=["kitchen"]))
    await until(lambda: len(runs(robot)) > n or job.question is not None)
    assert job.question is None
    await engine.stop()


async def test_lifted_on_the_way_up_the_map_stays(config, events):
    engine, robot = two_maps(config, events, [5])
    await engine.watch_step()
    await engine.switch_map(ATTIC)
    robot.statuses = [vac(0, 4)]
    await engine.watch_step()
    robot.statuses = [vac(0)]
    await stand_still(engine)
    await stand_still(engine)
    assert robot.sent == [switch(ATTIC)]


async def test_map_chosen_during_a_mop_wash_stays(config, events):
    engine, robot = two_maps(config, events, [15])
    await engine.watch_step()
    await engine.switch_map(ATTIC)
    await engine.watch_step()
    robot.statuses = [vac(16)]
    await engine.watch_step()
    robot.statuses = [vac(0)]
    await stand_still(engine)
    await stand_still(engine)
    assert robot.sent == [switch(ATTIC)]


async def test_map_chosen_again_after_a_run_stays(config, events):
    engine, robot = await attic_run_done(config, events)
    await engine.switch_map(ATTIC)
    await stand_still(engine)
    await stand_still(engine)
    assert robot.sent[-1] == switch(ATTIC)


async def test_run_that_never_arrived_leaves_the_map(config, events):
    engine, robot, job = await attic_job(config, events)
    robot.statuses = [vac(0)]
    robot.fail = {"runCleanTask": "timeout"}
    engine.answer(job.id, "done")
    await engine.wait()
    assert job.state == "failed"
    robot.fail = {}
    await stand_still(engine)
    await stand_still(engine)
    assert robot.sent == [switch(ATTIC)]  # its button may start it yet


async def test_started_again_and_lifted_the_map_stays(config, events):
    engine, robot = two_maps(config, events, [1], current=ATTIC)
    await engine.watch_step()
    robot.statuses = [vac(0)]
    await engine.watch_step()
    robot.statuses = [vac(1)]
    engine.clock.t += config.settle
    await engine.watch_step()
    robot.statuses = [vac(0, 4)]
    await stand_still(engine)
    assert robot.sent == []
    robot.statuses = [vac(0)]
    await engine.watch_step()
    assert robot.sent == []  # just put down


async def failed_switch(config, events):
    engine, robot = two_maps(config, events, [0] * 8 + [1, 1, 0], current=ATTIC)
    robot.fail = {"setMapInfo": "timeout"}
    job = await engine.run(JobRequest(rooms=["loft"], map="attic"))
    assert job.state == "done", job.message
    robot.fail = {}
    return engine, robot


async def test_not_told_to_carry_it_down_before_the_map_is_switched(config, events):
    engine, robot = await failed_switch(config, events)
    assert "carry_wait" in codes(events)
    assert "carry_home" not in codes(events)
    await engine.watch_step()
    assert robot.sent[-1] == switch(HOUSE)
    assert "carry_home" in codes(events)


async def test_return_to_dock_switches_the_map_first(config, events):
    engine, robot = await failed_switch(config, events)
    await engine.home()
    assert robot.sent[-2:] == [switch(HOUSE), ("setSwitchCharge", {"switch_charge": True})]


async def test_return_to_dock_is_refused_during_an_app_run_in_the_attic(config, events):
    engine, robot = two_maps(config, events, [1], current=ATTIC)
    await engine.watch_step()
    with pytest.raises(PlanError, match="no base"):
        await engine.home()
    assert robot.sent == []


async def test_after_a_restart_the_map_is_still_switched(config, events):
    _, robot = await failed_switch(config, events)
    clock = FakeClock()
    engine = Engine(robot, config, events, clock=clock, sleep=clock.sleep)
    await stand_still(engine)
    assert robot.sent[-1] == switch(HOUSE)


async def test_run_that_stopped_early_can_be_finished(config, events):
    await attic_run_done(config, events)  # the robot has no record of it
    msg = next(r["msg"] for r in events.recent() if r["code"] == "carry_home")
    assert 'press "Use this map" on attic first' in msg


async def test_run_with_a_record_says_nothing_of_finishing_it(config, events):
    engine, robot, job = await attic_job(config, events)
    robot.statuses = [vac(0)] * 5 + [vac(1), vac(1), vac(0)]
    engine._fetch_records = lambda *a, **k: asyncio.sleep(0, [{"a": "record"}])
    engine.answer(job.id, "done")
    await engine.wait()
    msg = next(r["msg"] for r in events.recent() if r["code"] == "carry_home")
    assert "Use this map" not in msg


async def test_nothing_to_wait_for_without_a_map_with_a_base(config, events):
    engine, robot = two_maps(config, events, [0] * 8 + [1, 1, 0], current=ATTIC)
    for m in robot.map_info_reply["map_list"]:
        m["is_base_exist"] = False
    await engine.run(JobRequest(rooms=["loft"], map="attic"))
    assert "carry_home" in codes(events)
    assert "carry_wait" not in codes(events)


async def test_map_list_while_relocating_forgets_no_map(config, events):
    """Put down after a lift, the robot lists fewer maps until it has found itself (2026-12-16)."""
    engine, robot = two_maps(config, events, [1])
    await engine.refresh_rooms()
    whole = robot.map_info_reply
    robot.map_info_reply = {**whole, "current_map_id": 0, "map_list": whole["map_list"][1:]}
    robot.relocating = True
    await engine.status()
    assert {m.id for m in engine.book} == {HOUSE, ATTIC}
    assert engine.map_id == HOUSE
    robot.relocating = False
    await engine.status()
    assert {m.id for m in engine.book} == {HOUSE, ATTIC}  # it may have found itself between the two questions
    await engine.status()
    assert {m.id for m in engine.book} == {ATTIC}  # gone for good


async def test_maps_are_not_forgotten_when_the_robot_does_not_say_whether_it_relocates(config, events):
    engine, robot = two_maps(config, events, [1])
    await engine.refresh_rooms()
    whole = robot.map_info_reply
    robot.map_info_reply = {**whole, "map_list": whole["map_list"][1:]}
    robot.fail = {"getCleanStatus": "timeout"}
    for _ in range(3):
        await engine._read_maps()
    assert {m.id: len(m.rooms) for m in engine.book} == {HOUSE: 3, ATTIC: 1}


async def test_missing_now_and_then_is_not_gone(config, events):
    engine, robot = two_maps(config, events, [1])
    await engine.refresh_rooms()
    whole = robot.map_info_reply
    for _ in range(3):
        robot.map_info_reply = {**whole, "map_list": whole["map_list"][1:]}
        await engine._read_maps()
        robot.map_info_reply = whole
        await engine._read_maps()
    assert {m.id for m in engine.book} == {HOUSE, ATTIC}


async def test_map_switch_while_relocating_is_seen(config, events):
    engine, robot = two_maps(config, events, [0])
    await engine.refresh_rooms()
    whole = robot.map_info_reply
    robot.map_info_reply = {**whole, "map_list": whole["map_list"][1:]}
    robot.relocating = True
    await engine.switch_map(ATTIC)
    assert engine.map_id == ATTIC
    assert {m.id for m in engine.book} == {HOUSE, ATTIC}


async def test_map_without_pixels_says_to_try_again(config, events):
    engine, robot = two_maps(config, events, [1])
    await engine.map_png()
    robot.map_data_reply = {k: v for k, v in robot.map_data_reply.items() if k != "map_data"}
    with pytest.raises(RobotError, match="try again"):
        await engine.map_png(refresh=True)
    assert (await engine.map_png()).startswith(b"\x89PNG")  # the one from before


async def test_job_while_relocating_knows_that_the_map_is_locked(config, events):
    engine, robot = two_maps(config, events, [16, 1, 4, 16])
    await engine.refresh_rooms()
    whole = robot.map_info_reply
    robot.map_info_reply = {**whole, "map_list": whole["map_list"][1:]}
    robot.relocating = True
    job = await engine.run(JobRequest(rooms=["kitchen"], mode="vac"))
    assert job.state == "done", job.message
