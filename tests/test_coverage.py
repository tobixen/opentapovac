"""What a pass covered of each room: sending the robot back for a missed room, warning about a blocked one."""

import json
import time

import pytest

from opentapovac.coverage import History, room_areas
from opentapovac.engine import JobRequest
from opentapovac.robot import RobotError
from opentapovac.tracks import Track
from tests.conftest import FakeRobot, make_map, record, vac
from tests.test_engine import make_engine, until

KITCHEN, OUTER = 1, 6  # make_map: 0-500 mm and 500-1000 mm of x, 500 mm of y each
#: one run: out, home, done
ONE = [16, 1, 1, 4, 16]


def sweep(x0, x1, y1=500):
    """Cleaning points (type 0: both coordinates divisible by 4) over a part of the map."""
    pts = [(1, 0)]  # a sub-path marker: no line from where it was before
    for n, y in enumerate(range(0, y1, 100)):
        pts += [(x0, y), (x1, y)] if n % 2 == 0 else [(x1, y), (x0, y)]
    return pts


ALL_KITCHEN, ALL_OUTER = sweep(0, 340), sweep(660, 1000)
BOTH = ALL_KITCHEN + ALL_OUTER


class Sweeper(FakeRobot):
    """Each run adds the points of the next of `covers` to the track."""

    def __init__(self, *covers, old=(), percent=100):
        super().__init__(ONE * len(covers))
        self.covers, self.pts, self.n = list(covers), [(1, 0), *old], 1
        self.path = lambda: (self.n, self.pts)
        self.clean_info_reply = {"clean_percent": percent}
        stamps = iter(range(1000, 100000, 1000))
        self.next_record = lambda: record(next(stamps))

    async def _raw(self, method, params):
        if method == "runCleanTask" and params["clean_on"] and self.covers:
            self.pts = self.pts + self.covers.pop(0)
        return await super()._raw(method, params)


def sends(robot):
    return [
        ([a["id"] for a in p["area_list"]], p["area_list"][0]["clean_type"])
        for m, p in robot.sent
        if m == "runCleanTask" and p["clean_on"]
    ]


def msgs(events, code):
    return [r["msg"] for r in events.recent() if r["code"] == code]


VAC, MOP = 2, 1


async def run(config, events, robot, rooms=("kitchen", "outer hall"), **kw):
    engine, _ = make_engine(config, events, robot)
    job = await engine.run(JobRequest(rooms=list(rooms), **kw))
    return engine, job


def lines(pts):
    return [[(*p, "vac") for p in pts]]


def test_areas():
    areas = room_areas(make_map(), lines(ALL_KITCHEN), "vac")
    assert areas[KITCHEN].total == pytest.approx(0.25, abs=0.02)
    assert areas[KITCHEN].share > 0.9
    assert areas[OUTER].share < 0.1
    assert room_areas(make_map(), [], "vac")[KITCHEN].covered == 0


def test_no_go_zones_are_not_expected_to_be_cleaned():
    md = make_map()
    whole = room_areas(md, [], "vac")[KITCHEN].total
    zone = {"type": "forbid", "id": 302, "vertexs": [[-50, 600], [250, 600], [250, -50], [-50, -50]]}
    md["area_list"] = [*md["area_list"], zone]
    assert room_areas(md, [], "vac")[KITCHEN].total < 0.6 * whole
    md["area_list"][-1] = {**zone, "type": "forbid_mop"}
    assert room_areas(md, [], "mop")[KITCHEN].total < 0.6 * whole
    assert room_areas(md, [], "vac")[KITCHEN].total > 0.9 * whole


async def test_vacuum_then_mop_in_several_rooms_is_two_runs(config, events):
    robot = Sweeper(BOTH, BOTH)
    _, job = await run(config, events, robot)
    assert job.state == "done", job.message
    assert sends(robot) == [([1, 6], VAC), ([1, 6], MOP)]
    assert len(msgs(events, "room_done")) == 4
    assert not msgs(events, "room_missed") + msgs(events, "room_blocked")


async def test_a_room_not_vacuumed_is_done_before_the_mopping(config, events):
    robot = Sweeper(ALL_KITCHEN, ALL_OUTER, BOTH)
    _, job = await run(config, events, robot)
    assert job.state == "done", job.message
    assert sends(robot) == [([1, 6], VAC), ([6], VAC), ([1, 6], MOP)]
    assert not msgs(events, "room_missed")
    assert job.message == ""


async def test_sent_back_only_once(config, events):
    robot = Sweeper(ALL_KITCHEN, [], BOTH)
    _, job = await run(config, events, robot)
    assert job.state == "done", job.message
    assert sends(robot) == [([1, 6], VAC), ([6], VAC), ([1, 6], MOP)]
    [msg] = msgs(events, "room_missed")
    assert "outer hall" in msg
    assert "vacuumed" in msg
    assert "outer hall" in job.message  # on the web page, too


async def test_not_sent_back_with_redo_missed_off(config, events):
    config.redo_missed = False
    robot = Sweeper(ALL_KITCHEN, BOTH)
    await run(config, events, robot)
    assert sends(robot) == [([1, 6], VAC), ([1, 6], MOP)]
    assert msgs(events, "room_missed")


@pytest.mark.parametrize("percent", [20, 60, 99, None])
async def test_ended_early_a_human_is_asked(config, events, percent):
    """Below 100 % somebody most likely stopped it, in the app or by its button."""
    robot = Sweeper(ALL_KITCHEN, percent=percent)
    engine, _ = make_engine(config, events, robot)
    job = await engine.submit(JobRequest(rooms=["kitchen", "outer hall"], mode="vac"))
    await until(lambda: job.question is not None or not job.active)
    assert job.question.code == "redo"
    engine.answer(job.id, "no")
    await engine.wait()
    assert job.state == "done"
    assert sends(robot) == [([1, 6], VAC)]


async def test_declined_once_it_is_neither_sent_nor_asked_again(config, events):
    robot = Sweeper(ALL_KITCHEN, percent=60)
    robot.statuses = [vac(16), vac(1), vac(4), vac(0, 21), vac(0), vac(4), vac(16)]
    engine, _ = make_engine(config, events, robot)
    job = await engine.submit(JobRequest(rooms=["kitchen", "outer hall"], mode="vac"))
    await until(lambda: job.question is not None or not job.active)
    engine.answer(job.id, "no")
    await engine.wait()
    assert sends(robot) == [([1, 6], VAC)]
    assert len(msgs(events, "ask")) == 1


async def test_second_try_failing_on_the_base_does_not_cost_the_mopping(config, events):
    robot = Sweeper(ALL_KITCHEN, [], BOTH)
    robot.statuses = [vac(s) for s in [*ONE, 16, *[4] * 2, *[16] * 8, *ONE]]
    engine, _ = make_engine(config, events, robot)
    job = await engine.submit(JobRequest(rooms=["kitchen", "outer hall"]))
    queued = await engine.submit(JobRequest(rooms=["kitchen"], mode="vac"))
    await until(lambda: not job.active)
    assert job.state == "done", job.message
    assert sends(robot)[:3] == [([1, 6], VAC), ([6], VAC), ([1, 6], MOP)]
    assert msgs(events, "second_try_failed")
    assert msgs(events, "room_missed")
    assert queued.state != "stopped"
    await engine.stop()


async def test_stranded_on_the_second_try_fails_the_job(config, events):
    robot = Sweeper(ALL_KITCHEN, [], BOTH)
    robot.statuses = [vac(s) for s in [*ONE, 16, 1]] + [vac(0, 7)]
    _, job = await run(config, events, robot)
    assert job.state == "failed"
    assert sends(robot) == [([1, 6], VAC), ([6], VAC)]


async def test_recharging_mid_run_is_waited_for(config, events):
    """On the base for longer than `settle`, with no record of a finished run: it goes on when charged."""
    robot = Sweeper(BOTH, BOTH, percent=40)
    robot.statuses = [vac(s) for s in [16, 1, 1, 4, *[5] * 12, 1, 1, 4, 16, 16, *ONE]]
    rec, n = robot.next_record, []
    robot.next_record = None
    raw = robot._raw

    async def _raw(method, params):
        if method == "getVacStatus" and len(robot.statuses) == 7 and not n:
            n.append(1)  # back with the vacuuming finished
            robot.records.append(rec())
            robot.next_record = rec
            robot.clean_info_reply = {"clean_percent": 100}
        return await raw(method, params)

    robot._raw = _raw
    _, job = await run(config, events, robot)
    assert job.state == "done", job.message
    assert sends(robot) == [([1, 6], VAC), ([1, 6], MOP)]
    assert msgs(events, "recharging")
    assert len(msgs(events, "room_done")) == 4


async def test_recharging_for_long_a_human_is_asked(config, events):
    robot = Sweeper(BOTH, BOTH, percent=40)
    robot.statuses = [vac(s) for s in [16, 1, 1, 4, 5]]
    robot.next_record = None
    engine, clock = make_engine(config, events, robot)
    job = await engine.submit(JobRequest(rooms=["kitchen", "outer hall"]))
    await until(lambda: job.question is not None or not job.active)
    assert job.question.code == "recharging"
    assert clock.t > config.idle_timeout
    assert len(sends(robot)) == 1
    engine.answer(job.id, "go on")
    await until(lambda: len(sends(robot)) == 2 or not job.active)
    assert sends(robot)[1] == ([1, 6], MOP)
    assert not msgs(events, "room_done")  # nothing is concluded without a record
    await engine.stop()


async def test_done_by_its_own_word_without_a_record_is_not_waited_for(config, events):
    robot = Sweeper(BOTH, BOTH)
    robot.next_record = None
    _, job = await run(config, events, robot)
    assert job.state == "done", job.message
    assert not msgs(events, "recharging")
    assert msgs(events, "rooms_unchecked")


async def test_nothing_is_concluded_from_a_second_try_without_a_record(config, events):
    robot = Sweeper(ALL_KITCHEN, ALL_OUTER)
    recs = iter([record(1000)])
    robot.next_record = lambda: next(recs, record(1000))
    _, job = await run(config, events, robot, mode="vac")
    assert job.state == "done", job.message
    assert len(sends(robot)) == 2
    assert not msgs(events, "room_done")
    assert msgs(events, "rooms_unchecked")


async def test_track_cleared_right_after_the_start(config, events):
    """The robot may clear its track and keep the path id."""
    robot = Sweeper(BOTH, old=ALL_OUTER + ALL_OUTER)
    robot.n = 188
    cover = robot.covers[0]
    robot.path = lambda: (188, [(1, 0), *cover] if sends(robot) else robot.pts)
    await run(config, events, robot, mode="vac")
    assert sends(robot) == [([1, 6], VAC)]
    assert len(msgs(events, "room_done")) == 2


async def test_without_the_track_from_before_nothing_is_concluded(config, events):
    robot = Sweeper(ALL_KITCHEN, BOTH, old=BOTH)
    raw, lost = robot._raw, []

    async def _raw(method, params):
        if method == "getPathData" and not lost:
            lost.append(1)
            raise RobotError("timeout")
        return await raw(method, params)

    robot._raw = _raw
    await run(config, events, robot)
    assert sends(robot) == [([1, 6], VAC), ([1, 6], MOP)]
    assert len(msgs(events, "rooms_unchecked")) == 1
    assert len(msgs(events, "room_done")) == 2  # the mopping is told apart by the time


async def test_one_lost_track_reply_does_not_turn_the_check_off(config, events):
    robot = Sweeper(BOTH, BOTH)
    raw, calls = robot._raw, []

    async def _raw(method, params):
        if method == "getPathData":
            calls.append(1)
            if len(calls) == 2:
                raise RobotError("timeout")
        return await raw(method, params)

    robot._raw = _raw
    await run(config, events, robot)
    assert len(msgs(events, "track_failed")) == 1
    assert len(msgs(events, "room_done")) == 4


async def test_no_vacuuming_after_the_mopping(config, events):
    """Of a combined run: the room not vacuumed is only told about."""
    config.split_passes = False
    robot = Sweeper(BOTH)
    robot.statuses = [vac(s) for s in [16, 1, 1, 1, 1, 1, 1, 4, 16]]
    grow = iter([ALL_KITCHEN, ALL_KITCHEN])
    seen = []

    def path():
        if not sends(robot):
            return 7, [(1, 0)]
        seen.extend(next(grow, ALL_KITCHEN + ALL_OUTER if len(seen) < 60 else []))
        return 7, [(1, 0), *seen]

    polls = iter([False, False, False])
    robot.mop = lambda: next(polls, True)
    robot.path = path
    await run(config, events, robot)
    assert len(sends(robot)) == 1
    assert any("outer hall not vacuumed" in m for m in msgs(events, "room_missed"))


async def test_skipped_carry_room_is_not_checked(config, events):
    config.rooms["kjøkken"]["carry_in"] = True
    robot = Sweeper([(700, 100), (704, 100)])
    robot.statuses = [vac(s) for s in (16, 15, 16, 1, 1, 4, 16)]
    engine, _ = make_engine(config, events, robot)
    job = await engine.submit(JobRequest(rooms=["kitchen"], mode="vac"))
    await until(lambda: job.question is not None or not job.active)
    assert "skip" in job.question.choices
    engine.answer(job.id, "skip")
    await engine.wait()
    assert not msgs(events, "room_missed") + msgs(events, "room_blocked")


async def test_points_from_before_the_job_do_not_count(config, events):
    robot = Sweeper(ALL_KITCHEN, ALL_OUTER, old=BOTH)
    await run(config, events, robot, mode="vac")
    assert sends(robot) == [([1, 6], VAC), ([6], VAC)]


async def test_without_a_track_nothing_is_concluded(config, events):
    robot = FakeRobot(ONE)
    robot.next_record = record(1000)
    _, job = await run(config, events, robot, mode="vac")
    assert job.state == "done"
    assert sends(robot) == [([1, 6], VAC)]
    assert not msgs(events, "room_missed")
    assert msgs(events, "rooms_unchecked")


async def test_blocked_room_is_warned_about_and_not_sent_again(config, events):
    robot = Sweeper(ALL_KITCHEN + sweep(660, 1000, 100))
    _, job = await run(config, events, robot, mode="vac")
    assert sends(robot) == [([1, 6], VAC)]
    [msg] = msgs(events, "room_blocked")
    assert "outer hall" in msg
    assert "m²" in msg
    assert "in the way" in msg
    assert "outer hall" in job.message


async def test_usual_share_decides_once_known(config, events):
    h = History(config.coverage_file)
    for _ in range(3):
        h.add(42, OUTER, "vac", 0.98)
        h.add(42, KITCHEN, "vac", 0.4)
        h.add(42, KITCHEN, "mop", 1.0)
    robot = Sweeper(sweep(0, 340, 100) + sweep(660, 1000, 200))
    await run(config, events, robot, mode="vac")
    [msg] = msgs(events, "room_blocked")  # the outer hall is above half, but below what it usually is
    assert "outer hall" in msg
    assert "usual" in msg
    assert len(config.coverage_file.read_text().splitlines()) == 11


def test_history_of_a_missed_room_or_a_broken_file(tmp_path):
    f = tmp_path / "coverage.jsonl"
    h = History(f)
    assert h.usual(42, 1, "vac") is None
    h.add(42, 1, "vac", 0.7)
    with f.open("a") as fh:
        fh.write("garbage\n[]\n{}\n")
    h.add(42, 1, "vac", 0.5)
    assert h.usual(42, 1, "vac") is None  # too few
    h.add(42, 1, "vac", 0.6)
    assert h.usual(42, 1, "vac") == 0.6
    assert h.usual(43, 1, "vac") is None
    assert json.loads(f.read_text().splitlines()[0])["share"] == 0.7


async def test_cleaning_a_room_not_asked_for_is_said(config, events, monkeypatch):
    monkeypatch.setattr("opentapovac.coverage.MIN_AREA", 0.1)
    robot = Sweeper(BOTH)
    await run(config, events, robot, rooms=["kitchen"], mode="mop")
    [msg] = msgs(events, "room_unasked")
    assert "outer hall" in msg


async def test_one_room_stays_one_run(config, events):
    robot = Sweeper(ALL_KITCHEN)
    _, job = await run(config, events, robot, rooms=["kitchen"])
    assert job.state == "done", job.message
    assert sends(robot) == [([1], 3)]


async def test_missed_mop_pass_of_a_combined_run_is_left_to_the_monitor(config, events):
    """It knows whether the mop was read all the time."""
    robot = Sweeper(ALL_KITCHEN, ALL_KITCHEN)
    robot.mop = lambda: len(sends(robot)) > 1
    _, job = await run(config, events, robot, rooms=["kitchen"])
    assert job.state == "done", job.message
    assert sends(robot) == [([1], 3), ([1], MOP)]
    assert not msgs(events, "room_missed")


async def test_mostly_unmopped_in_a_combined_run_is_mopped_again(config, events):
    robot = Sweeper([], ALL_KITCHEN)
    mopping = iter([False, False, True])
    robot.mop = lambda: next(mopping, True)
    robot.statuses = [vac(s) for s in [16, 1, 1, 1, 1, 4, 16, 16, 1, 1, 4, 16]]
    grow = iter([ALL_KITCHEN, ALL_KITCHEN, [*ALL_KITCHEN, (1, 0), (100, 100), (104, 100)]])
    last = []

    def path():
        if not sends(robot):
            return 7, [(1, 0)]
        if len(sends(robot)) == 1:
            last[:] = next(grow, last)
            return 7, [(1, 0), *last]
        return 7, [(1, 0), *last, *ALL_KITCHEN]

    robot.path = path
    _, job = await run(config, events, robot, rooms=["kitchen"])
    assert job.state == "done", job.message
    assert sends(robot) == [([1], 3), ([1], MOP)]


async def test_carried_room_is_not_sent_again(config, events):
    config.rooms["kjøkken"]["carry_out"] = True
    robot = Sweeper([(700, 100), (704, 100)])
    engine, _ = make_engine(config, events, robot)
    job = await engine.submit(JobRequest(rooms=["kitchen"], mode="vac"))
    robot.statuses = [vac(s) for s in (16, 1, 1, 16)]
    await until(lambda: job.question is not None or not job.active)
    if job.question:
        engine.answer(job.id, job.question.choices[0])
    await engine.wait()
    assert len(sends(robot)) == 1


def test_track_own_points_only():
    t = Track(
        None, [{"path_id": 1, "n": 5, "points": [[0, 0], [400, 0], [400, 400], [0, 400]], "marks": [[0, 9, "vac"]]}]
    )
    t.old = (1, [(0, 0), (400, 0)])
    assert [p[:2] for p in t.lines(0, {"vac"}, own=True)[0]] == [(400, 400), (0, 400)]
    assert len(t.lines(0, {"vac"})[0]) == 4
    assert t.lines(time.time(), {"vac"}) == []


def test_only_the_first_segment_has_points_from_before():
    """The robot reuses the path id for a new track; the same points again are this track's own."""
    pts = [[400, 0], [800, 0]]
    t = Track(None, [{"path_id": 1, "n": 3, "points": list(pts)}, {"path_id": 1, "n": 3, "points": list(pts)}])
    t.old = (1, [(400, 0), (800, 0)])
    assert len(t.lines(0, {"vac"}, own=True)) == 1


async def test_tail_of_the_run_before_does_not_count_for_the_next(config, events):
    robot = Sweeper(BOTH, ALL_KITCHEN, ALL_OUTER)
    engine, _ = make_engine(config, events, robot)
    read, calls = engine._read_maps_patiently, []

    async def read_maps(job):  # just before each send
        calls.append(1)
        if len(calls) == 2:
            robot.pts = robot.pts + ALL_OUTER
        await read(job)

    engine._read_maps_patiently = read_maps
    await engine.run(JobRequest(rooms=["kitchen", "outer hall"]))
    assert sends(robot) == [([1, 6], VAC), ([1, 6], MOP), ([6], MOP)]


async def test_contact_lost_at_the_end_nothing_is_concluded(config, events):
    robot = Sweeper(ALL_KITCHEN)
    raw, calls = robot._raw, []

    async def _raw(method, params):
        if method == "getPathData":
            calls.append(1)
            if len(calls) > 2:
                raise RobotError("timeout")
        return await raw(method, params)

    robot._raw = _raw
    await run(config, events, robot, mode="vac")
    assert sends(robot) == [([1, 6], VAC)]
    assert msgs(events, "rooms_unchecked")
