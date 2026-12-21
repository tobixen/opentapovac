import asyncio
import dataclasses
import json
import os
import time

import pytest

from opentapovac import mapimg
from opentapovac.codes import status_text
from opentapovac.engine import AnswerError, Engine, JobRequest, PlanError
from opentapovac.monitor import HomeGuide
from opentapovac.payloads import STOP
from opentapovac.robot import RobotError
from opentapovac.rooms import RoomTable
from opentapovac.tracks import Track
from tests.conftest import FakeClock, FakeRobot, make_map, record, vac


def make_engine(config, events, robot, rooms=True):
    clock = FakeClock()
    table = RoomTable.from_map(make_map(), config.rooms) if rooms else None
    return Engine(robot, config, events, clock=clock, sleep=clock.sleep, rooms=table), clock


A_RUN = [16, 1, 1, 4, 19, 16]


async def test_run_to_done(config, events):
    robot = FakeRobot(A_RUN)
    engine, _ = make_engine(config, events, robot)
    job = await engine.run(JobRequest(rooms=["kitchen", "outer hall"], mode="vac"))
    assert job.state == "done", job.message
    [(method, payload)] = robot.sent
    assert method == "runCleanTask"
    assert [(a["id"], a["clean_type"]) for a in payload["area_list"]] == [(1, 2), (6, 2)]
    assert "done" in [r["code"] for r in events.recent()]


async def test_sequential_is_one_run_per_room(config, events):
    robot = FakeRobot(A_RUN + A_RUN)
    robot.clean_info_reply = {"clean_percent": 100}
    engine, _ = make_engine(config, events, robot)
    job = await engine.run(JobRequest(rooms=["kitchen", "6"], sequential=True))
    assert job.state == "done", job.message
    assert [[a["id"] for a in p["area_list"]] for _, p in robot.sent] == [[1], [6]]


async def test_waits_for_idle_before_sending(config, events):
    robot = FakeRobot([5, 5, 5, 5, 5, 1, 4, 16])
    engine, clock = make_engine(config, events, robot)
    job = await engine.run(JobRequest(rooms=["kitchen"]))
    assert job.state == "done", job.message
    assert clock.t >= config.settle


async def test_rejected_send_fails_job(config, events):
    robot = FakeRobot(A_RUN, fail={"runCleanTask": "error -3002"})
    engine, _ = make_engine(config, events, robot)
    job = await engine.run(JobRequest(rooms=["kitchen"]))
    assert job.state == "failed"
    assert "-3002" in job.message


async def test_forbidden_room(config, events):
    engine, _ = make_engine(config, events, FakeRobot(A_RUN))
    with pytest.raises(PlanError, match="stairs"):
        await engine.submit(JobRequest(rooms=["stairs"]))
    job = await engine.run(JobRequest(rooms=["stairs"], force=True))
    assert job.state == "done"


async def test_unknown_room(config, events):
    engine, _ = make_engine(config, events, FakeRobot(A_RUN))
    with pytest.raises(PlanError, match="bathroom"):
        await engine.submit(JobRequest(rooms=["bathroom"]))


async def test_unlocked_map_refused(config, events):
    robot = FakeRobot(A_RUN, map_info={"current_map_id": 42, "map_list": [{"map_id": 42, "map_locked": 0}]})
    engine, _ = make_engine(config, events, robot)
    job = await engine.run(JobRequest(rooms=["kitchen"]))
    assert job.state == "failed"
    assert "not locked" in job.message
    assert robot.sent == []


async def test_queued_behind_a_running_job_and_stop_clears_the_queue(config, events):
    robot = FakeRobot([16, 1])  # never finishes
    engine, _ = make_engine(config, events, robot)
    first = await engine.submit(JobRequest(rooms=["kitchen"]))
    await until(lambda: any(m == "runCleanTask" for m, _ in robot.sent))
    second = await engine.submit(JobRequest(rooms=["outer hall"]))
    assert second.state == "queued"
    assert [j["id"] for j in (await engine.status())["queue"]] == [second.id]
    await engine.stop()
    assert first.state == "stopped"
    assert second.state == "stopped"
    assert "not started" in second.message
    assert (await engine.status())["queue"] == []
    assert robot.sent[-1] == ("runCleanTask", STOP)
    assert len([p for m, p in robot.sent if m == "runCleanTask" and p.get("clean_on")]) == 1


async def test_queue_runs_in_turn(config, events):
    robot = FakeRobot([*A_RUN, *A_RUN])
    engine, _ = make_engine(config, events, robot)
    first = await engine.submit(JobRequest(rooms=["kitchen"], mode="vac"))
    second = await engine.submit(JobRequest(rooms=["outer hall"], mode="vac"))
    await engine.wait()
    assert (first.state, second.state) == ("done", "done")
    sends = [p["area_list"][0]["id"] for m, p in robot.sent if m == "runCleanTask" and p.get("clean_on")]
    assert sends == [1, 6]
    assert engine.job is second


async def test_queue_dropped_when_a_job_fails(config, events):
    robot = FakeRobot([16], map_info={"current_map_id": 42, "map_list": [{"map_id": 42, "map_locked": 0}]})
    engine, _ = make_engine(config, events, robot)
    first = await engine.submit(JobRequest(rooms=["kitchen"]))  # fails: the map is not locked
    second = await engine.submit(JobRequest(rooms=["kitchen"]))
    await engine.wait()
    assert first.state == "failed"
    assert second.state == "stopped"
    assert "queue_dropped" in [r["code"] for r in events.recent()]


@pytest.mark.parametrize("command", ["home", "goto"])
async def test_home_and_goto_drop_the_queue(config, events, command):
    """A human steers now: what was queued behind the job is not started."""
    robot = FakeRobot([16, 1])  # never finishes
    engine, _ = make_engine(config, events, robot)
    first = await engine.submit(JobRequest(rooms=["kitchen"]))
    await until(lambda: any(m == "runCleanTask" for m, _ in robot.sent))
    second = await engine.submit(JobRequest(rooms=["outer hall"]))
    await (engine.home() if command == "home" else engine.goto((300, 200)))
    assert (first.state, second.state) == ("stopped", "stopped")
    assert "not started" in second.message
    assert (await engine.status())["queue"] == []
    assert "queue_dropped" in [r["code"] for r in events.recent()]
    assert len([p for m, p in robot.sent if m == "runCleanTask" and p.get("clean_on")]) == 1


async def test_queued_job_starts_after_no_to_a_redo_question(config, events):
    """ "no" is an answer, not a human stepping in: the job is done, and the next one goes."""
    robot = forgetful([*LOST_DOCK, 16, 1, 4, 16], percent=20)
    engine, _ = make_engine(config, events, robot)
    first = await engine.submit(JobRequest(rooms=["outer hall"], mode="vac"))
    second = await engine.submit(JobRequest(rooms=["kitchen"], mode="vac"))
    await until(lambda: first.question is not None)
    assert first.question.code == "redo"
    engine.answer(first.id, "no")
    await engine.wait()
    assert (first.state, second.state) == ("done", "done")
    assert [p["area_list"][0]["id"] for p in _sends(robot)] == [6, 1]


async def test_wait_for_a_job_stopped_before_it_got_going(config, events):
    engine, _ = make_engine(config, events, FakeRobot([16, 1]))
    job = await engine.submit(JobRequest(rooms=["kitchen"]))  # its task has not run yet
    waiter = asyncio.ensure_future(engine.wait())
    await engine.stop()
    assert await waiter is job
    assert job.state == "stopped"


async def test_the_tail_of_a_job_is_recorded_with_it_when_a_queued_job_starts(config, events):
    """Done at the base, the robot may still be busy (a mop wash): the next job waits, and records that tail
    with the job it belongs to."""
    robot = FakeRobot([16, 1, 1, 4, 16, 19, 19, 19, 19, 16, 1, 4, 16])
    tail = []

    def path():
        if len(_sends(robot)) < 2:
            return 7, [(1, 0), (100, 100), *tail]
        return 8, [(1, 0), (500, 500)]

    robot.path = path
    engine, _ = make_engine(config, events, robot)
    first = await engine.submit(JobRequest(rooms=["kitchen"], mode="vac"))
    second = await engine.submit(JobRequest(rooms=["outer hall"], mode="vac"))
    await until(lambda: first.state == "done")
    tail.append((104, 100))
    await engine.wait()
    assert second.state == "done", second.message
    tracks = config.state_dir / "tracks"
    assert Track.load(tracks / f"{first.id}.json").points() == [[(100, 100), (104, 100)]]
    assert Track.load(tracks / f"{second.id}.json").points() == [[(500, 500)]]


async def test_rooms_fetched_when_cache_empty(config, events):
    engine, _ = make_engine(config, events, FakeRobot(A_RUN), rooms=False)
    job = await engine.run(JobRequest(rooms=["kitchen"]))
    assert job.state == "done"
    assert (config.cache_dir / "maps.json").exists()


async def test_status(config, events):
    engine, _ = make_engine(config, events, FakeRobot([{"status": 7, "err_status": [3]}]))
    st = await engine.status()
    assert st["status_text"] == "paused"
    assert st["errors"] == [{"code": 3, "text": "stuck"}]
    assert st["battery"] == 88
    assert st["job"] is None
    assert st["clock"]["skew"] == 0
    assert st["clock"]["quiet_hours"] is None


async def test_status_without_the_clock(config, events):
    robot = FakeRobot([16], fail={"getDoNotDisturb": "-1002"})
    engine, _ = make_engine(config, events, robot)
    assert (await engine.status())["clock"] is None


async def test_warns_when_a_run_starts_inside_the_quiet_hours(config, events):
    robot = FakeRobot(A_RUN)
    # 2026-09-28 07:37 in Oslo: time_diff 60 on a UTC+2 day, quiet 22:00–08:00 robot time
    robot.device_time_reply = {"timestamp": 1790573820, "time_diff": 60}
    robot.dnd_reply = {"do_not_disturb": True, "s_min": 1320, "e_min": 480}
    engine, _ = make_engine(config, events, robot)
    job = await engine.run(JobRequest(rooms=["kitchen"]))
    assert job.state == "done", job.message
    [w] = [r["msg"] for r in events.recent() if r["code"] == "quiet_hours"]
    assert "22:00–08:00 robot time (23:00–09:00 here)" in w
    assert "60 min behind" in w


async def test_no_quiet_hours_warning_outside_them(config, events):
    robot = FakeRobot(A_RUN)
    robot.dnd_reply = {"do_not_disturb": True, "s_min": 1320, "e_min": 480}  # 1790000000 is 16:13 in Oslo
    engine, _ = make_engine(config, events, robot)
    await engine.run(JobRequest(rooms=["kitchen"]))
    assert "quiet_hours" not in [r["code"] for r in events.recent()]


async def test_home(config, events):
    robot = FakeRobot()
    engine, _ = make_engine(config, events, robot)
    await engine.home()
    assert robot.sent == [("setSwitchCharge", {"switch_charge": True})]


async def test_map_png(config, events):
    engine, _ = make_engine(config, events, FakeRobot())
    png = await engine.map_png(refresh=True)
    assert png.startswith(b"\x89PNG")
    assert await engine.map_png() == png


def _track_file(config, name, when, kind="vac", y=100):
    f = config.tracks_dir / f"{name}.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    seg = {"path_id": 7, "n": 3, "points": [[100, y], [800, y]], "marks": [[0, when, kind]]}
    f.write_text(json.dumps({"segments": [seg]}))
    os.utime(f, (when, when))


async def test_map_shows_recent_tracks_only(config, events):
    now = time.time()
    _track_file(config, "old", now - 20 * 3600)
    _track_file(config, "new", now - 3600, "mop")
    _track_file(config, "newer", now - 60, y=300)
    engine, _ = make_engine(config, events, FakeRobot())
    assert [t.path.stem for t in engine.recent_tracks(12 * 3600)] == ["new", "newer"]
    assert len(engine.recent_tracks(None)) == 3
    both = await engine.map_png(refresh=True)
    assert await engine.map_png(show={"vac"}) != both
    assert await engine.map_png(show=set()) != both
    assert await engine.map_png() == both
    _track_file(config, "newest", now, y=400)  # no refresh needed to show it
    assert await engine.map_png() != both


async def test_the_robots_own_track_is_filtered_too(config, events):
    robot = FakeRobot()
    engine, _ = make_engine(config, events, robot)
    bare = await engine.map_png(refresh=True)
    robot.path = (7, [(0, 0), (100, 100), (800, 100), (802, 300)])
    everything = await engine.map_png(max_age=None)
    assert everything != bare
    # its age is unknown, so only "all" shows it
    assert await engine.map_png() == bare
    assert await engine.map_png(max_age=None, show=set()) == bare
    assert bare != await engine.map_png(max_age=None, show={"move"}) != everything


async def test_stop_without_job(config, events):
    robot = FakeRobot()
    engine, _ = make_engine(config, events, robot)
    await engine.stop()
    assert robot.sent == [("runCleanTask", STOP)]
    await asyncio.sleep(0)


def hold_stops(robot):
    """Hold the robot's reply to a stop until the returned (sending, gate) `gate` is set."""
    sending, gate = asyncio.Event(), asyncio.Event()
    raw = robot._raw

    async def slow_raw(method, params):
        if params == STOP:
            sending.set()
            await gate.wait()
        return await raw(method, params)

    robot._raw = slow_raw
    return sending, gate


async def test_stops_in_flight_are_sent_once(config, events):
    """2026-10-01: stop pressed ~57 times in 10 s; presses while one is on its way add nothing."""
    robot = FakeRobot()
    sending, gate = hold_stops(robot)
    engine, _ = make_engine(config, events, robot)
    presses = [asyncio.create_task(engine.stop(by="web")) for _ in range(5)]
    await sending.wait()
    gate.set()
    await asyncio.gather(*presses)
    assert robot.sent == [("runCleanTask", STOP)]
    assert [r["code"] for r in events.recent()].count("stop") == 1
    await engine.stop()  # the next press, after the reply, is sent again
    assert robot.sent == [("runCleanTask", STOP)] * 2


async def test_stop_after_one_just_done_is_sent(config, events):
    """A done stop not yet cleared up (its callback is still to run) is not one on its way."""
    robot = FakeRobot()
    engine, _ = make_engine(config, events, robot)
    engine._stopping = asyncio.get_running_loop().create_future()
    engine._stopping.set_exception(RobotError("the old one"))
    await engine.stop()
    assert robot.sent == [("runCleanTask", STOP)]


async def test_stops_in_flight_all_get_the_error(config, events):
    robot = FakeRobot(fail={"runCleanTask": "timeout"})
    engine, _ = make_engine(config, events, robot)
    results = await asyncio.gather(engine.stop(), engine.stop(), return_exceptions=True)
    assert [type(r) for r in results] == [RobotError, RobotError]
    robot.fail = {}
    await engine.stop()  # a failed stop does not swallow the next one
    assert robot.sent == [("runCleanTask", STOP)]


async def test_a_stop_in_flight_ends_a_job_started_meanwhile(config, events):
    robot = FakeRobot([16, 1])  # never finishes
    sending, gate = hold_stops(robot)
    engine, _ = make_engine(config, events, robot)
    first = asyncio.create_task(engine.stop())
    await sending.wait()
    job = await engine.submit(JobRequest(rooms=["kitchen"]))  # waits for the robot, held by the stop
    for _ in range(10):
        await asyncio.sleep(0)
    second = asyncio.create_task(engine.stop())
    await until(lambda: job.state == "stopped")
    for _ in range(10):  # the second stop gets to wait for the first
        await asyncio.sleep(0)
    gate.set()
    await asyncio.gather(first, second)
    assert [p for _, p in robot.sent] == [STOP]  # the job never sent its run


async def test_standby_counts_as_idle_with_warning(config, events):
    engine, _ = make_engine(config, events, FakeRobot([0, 0, 0, 0, 1, 4, 16]))
    job = await engine.run(JobRequest(rooms=["kitchen"]))
    assert job.state == "done", job.message
    assert "standby" in [r["code"] for r in events.recent()]


async def test_no_idle_wait_sends_while_lifted(config, events):
    robot = FakeRobot([vac(0, 4), vac(0, 4), 1, 4, 16])
    engine, _ = make_engine(config, events, robot)
    job = await engine.run(JobRequest(rooms=["kitchen"], no_idle_wait=True))
    assert job.state == "done", job.message
    assert [m for m, _ in robot.sent] == ["runCleanTask"]
    assert robot.left_at_sends[0] == 4  # sent on the first status read, lifted
    assert "standby" not in [r["code"] for r in events.recent()]


async def test_lifted_standby_is_not_idle(config, events):
    robot = FakeRobot([vac(0, 4), vac(0, 4), 1, 4, 16])
    engine, _ = make_engine(config, events, robot)
    job = await engine.run(JobRequest(rooms=["kitchen"]))
    assert robot.left_at_sends[0] == 1  # sent only once it sat on the base
    assert job.state == "failed"
    assert "did not start" in job.message  # and then it never left it


async def test_no_idle_wait_does_not_send_with_another_error(config, events):
    robot = FakeRobot([vac(0, 3), vac(0, 3), vac(0, 3), 1, 4, 16])
    engine, _ = make_engine(config, events, robot)
    await engine.run(JobRequest(rooms=["kitchen"], no_idle_wait=True))
    assert robot.left_at_sends[0] == 1  # stuck (err 3) is not sent off: it waited for the base


async def test_no_idle_wait_only_for_the_first_wait(config, events):
    robot = FakeRobot([vac(0, 4), 1, 4, 16, vac(0, 4), vac(0, 4), vac(0, 4), 16, 1, 4, 16])
    robot.clean_info_reply = {"clean_percent": 100}
    engine, _ = make_engine(config, events, robot)
    job = await engine.run(JobRequest(rooms=["kitchen", "6"], sequential=True, no_idle_wait=True))
    assert job.state == "done", job.message
    assert robot.left_at_sends == [10, 3]  # the first run went out lifted; the second waited for the base


async def test_no_idle_wait_does_not_carry_into_the_queue(config, events):
    robot = FakeRobot([16, 1, 4, 16, vac(0, 4), vac(0, 4), vac(0, 4), 16, 1, 4, 16])
    engine, _ = make_engine(config, events, robot)
    first = await engine.submit(JobRequest(rooms=["kitchen"]))
    second = await engine.submit(JobRequest(rooms=["kitchen"], no_idle_wait=True))
    await engine.wait()
    assert (first.state, second.state) == ("done", "done"), second.message
    assert robot.left_at_sends[1] == 3  # the queued job waited out err 4: nobody need be there by then
    assert "no_idle_wait_dropped" in [r["code"] for r in events.recent()]


async def test_unexpected_error_fails_job(config, events):
    class Broken(FakeRobot):
        async def _raw(self, method, params):
            raise TypeError("boom")

    engine, _ = make_engine(config, events, Broken())
    job = await engine.run(JobRequest(rooms=["kitchen"]))
    assert job.state == "failed"
    assert "boom" in job.message


async def until(pred):
    for _ in range(10000):
        if pred():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition never came true")


def carry_config(config, **flags):
    config.rooms[6] = {"aliases": ["outer hall"], **flags}
    return config


IN_ROOM_6 = [750, 250, 0]


async def carry_in_job(engine, robot, rooms=("outer hall",)):
    """Submit, and wait for the carry-in question: the robot sits at "cleaning" on its way to the door."""
    job = await engine.submit(JobRequest(rooms=list(rooms)))
    await until(lambda: job.question is not None)
    return job


async def test_carry_in_asks_once_it_leaves_the_base(config, events):
    config.carry_poll_interval = config.poll_interval  # the position check's timing, at the old pace
    robot = FakeRobot([16, 17, 15, 1], map_data=make_map(real_vac_coor=IN_ROOM_6))
    engine, _ = make_engine(carry_config(config, carry_in=True), events, robot)
    job = await carry_in_job(engine, robot)
    # sent at once: the mops go on before anyone carries it; paused until carried
    assert [m for m, _ in robot.sent] == ["runCleanTask", "setRobotPause"]
    assert job.state == "waiting"
    assert "outer hall" in job.question.text
    assert job.to_dict()["question"]["choices"] == ["done", "skip"]
    engine.answer(job.id, "done")
    robot.statuses = [vac(1)] * 5 + [vac(4), vac(16)]
    await engine.wait()
    assert job.state == "done", job.message
    assert job.question is None
    assert {"ask", "answered", "position_ok"} <= {r["code"] for r in events.recent()}


async def test_carry_in_seen_lifted_needs_no_answer(config, events):
    config.carry_poll_interval = config.poll_interval  # the position check's timing, at the old pace
    robot = FakeRobot([16, 1], map_data=make_map(real_vac_coor=IN_ROOM_6))
    engine, _ = make_engine(carry_config(config, carry_in=True), events, robot)
    job = await carry_in_job(engine, robot)
    robot.statuses = [vac(0, 4), vac(1)] + [vac(1)] * 5 + [vac(4), vac(16)]
    await engine.wait()
    assert job.state == "done", job.message
    assert {"carried", "position_ok"} <= {r["code"] for r in events.recent()}


async def test_carry_in_skip_goes_on_with_the_rest(config, events):
    robot = FakeRobot([16, 1])
    engine, _ = make_engine(carry_config(config, carry_in=True), events, robot)
    job = await carry_in_job(engine, robot, rooms=("kitchen", "outer hall"))
    engine.answer(job.id, "skip")
    robot.statuses = [vac(16), vac(1), vac(4), vac(16)]
    await engine.wait()
    assert job.state == "done", job.message
    runs = [
        (p.get("clean_on"), [a["id"] for a in p.get("area_list", [])]) for m, p in robot.sent if m == "runCleanTask"
    ]
    assert runs == [(True, [6]), (False, []), (True, [1])]
    assert "skipped" in [r["code"] for r in events.recent()]


async def test_position_wrong_stops_the_robot(config, events):
    robot = FakeRobot([16, 1], map_data=make_map(real_vac_coor=[200, 200, 0]))
    engine, _ = make_engine(carry_config(config, carry_in=True), events, robot)
    job = await carry_in_job(engine, robot)
    engine.answer(job.id, "done")
    await engine.wait()
    assert job.state == "failed"
    assert "kjøkken" in job.message
    assert robot.sent[-1] == ("runCleanTask", STOP)


async def test_position_unknown_warns(config, events):
    config.carry_poll_interval = config.poll_interval  # the position check's timing, at the old pace
    robot = FakeRobot([16, 1])  # real_vac_coor [0, 0, 0], as when docked
    engine, _ = make_engine(carry_config(config, carry_in=True), events, robot)
    job = await carry_in_job(engine, robot)
    engine.answer(job.id, "done")
    robot.statuses = [vac(1)] * 5 + [vac(4), vac(16)]
    await engine.wait()
    assert job.state == "done", job.message
    assert "position_unknown" in [r["code"] for r in events.recent()]


async def test_carry_out_waits_for_a_human(config, events):
    robot = FakeRobot([16, 1, 1, 4])
    engine, _ = make_engine(carry_config(config, carry_out=True), events, robot)
    job = await engine.submit(JobRequest(rooms=["outer hall"]))
    await until(lambda: job.question is not None)
    assert job.question.choices == ["done", "room done"]
    engine.answer(job.id, "done")
    robot.statuses = [vac(16)]
    await engine.wait()
    assert job.state == "done", job.message


async def test_carry_out_room_done_goes_on_with_the_rest(config, events):
    """Re-entered after a mid-run mop wash, each trip home is another carry: "room done" ends that run."""
    robot = FakeRobot([16, 1, 1, 4])
    engine, _ = make_engine(carry_config(config, carry_out=True), events, robot)
    job = await engine.submit(JobRequest(rooms=["kitchen", "outer hall"]))
    await until(lambda: job.question is not None)
    await until(lambda: PAUSE in robot.sent)
    robot.statuses = [vac(0)]  # stopped, still in the room
    engine.answer(job.id, "room done")
    await until(lambda: job.question is not None)
    assert job.question.code == "carry_back"
    for _ in range(1000):  # longer than `settle`: standby alone would count as idle
        await asyncio.sleep(0)
    assert len(_sends(robot)) == 1
    assert job.state == "waiting"
    robot.statuses = [vac(5), vac(16), vac(1), vac(4), vac(16)]
    await engine.wait()
    assert job.state == "done", job.message
    runs = [
        (p.get("clean_on"), [a["id"] for a in p.get("area_list", [])]) for m, p in robot.sent if m == "runCleanTask"
    ]
    assert runs == [(True, [6]), (False, []), (True, [1])]
    assert RESUME not in robot.sent  # stopped, not to be resumed
    assert "room_done" in [r["code"] for r in events.recent()]


async def _room_done(config, events, statuses):
    """The only run of a job, "room done" answered, the robot then at `statuses`."""
    robot = Flaky([16, 1, 1, 4])
    engine, _ = make_engine(carry_config(config, carry_out=True), events, robot)
    job = await engine.submit(JobRequest(rooms=["outer hall"]))
    await until(lambda: PAUSE in robot.sent)
    robot.statuses = [s if isinstance(s, dict) else vac(s) for s in statuses]
    engine.answer(job.id, "room done")
    await until(lambda: job.question is not None)
    return engine, robot, job


async def test_room_done_on_the_last_run_ends_the_job_on_the_base(config, events):
    engine, robot, job = await _room_done(config, events, [0])
    assert job.state == "waiting"
    robot.statuses = [vac(0, 4), vac(5)]
    await engine.wait()
    assert job.state == "done", job.message
    assert robot.sent[-1] == ("runCleanTask", STOP)


async def test_room_done_while_lifted_stops_it_and_waits_for_the_base(config, events):
    robot = FakeRobot([16, 1, 1, 4])
    engine, _ = make_engine(carry_config(config, carry_out=True), events, robot)
    job = await engine.submit(JobRequest(rooms=["outer hall"]))
    await until(lambda: PAUSE in robot.sent)
    robot.statuses = [vac(7, 4), vac(7, 4)]
    await until(lambda: len(robot.statuses) == 1)  # in someone's hands, and seen so
    engine.answer(job.id, "room done")
    await until(lambda: job.question is not None)
    assert job.question.code == "carry_back"
    assert RESUME not in robot.sent
    robot.statuses = [vac(5)]
    await engine.wait()
    assert job.state == "done", job.message
    assert robot.sent[-1] == ("runCleanTask", STOP)


async def test_room_done_goes_on_without_the_base_if_told_to(config, events):
    """The base may be unpowered: it then never shows as being on it."""
    engine, _, job = await _room_done(config, events, [0])
    engine.answer(job.id, "go on")
    await engine.wait()
    assert job.state == "done", job.message


async def test_room_done_robot_starting_for_home_is_paused_once(config, events):
    """After a stop it may head home by itself, towards the doorstep it can't cross; after that a human steers."""
    engine, robot, job = await _room_done(config, events, [0, 4])
    await until(lambda: robot.sent[-1] == PAUSE)
    robot.statuses = [vac(7, 4), vac(4), vac(4), vac(4), vac(5)]  # carried out of the room, and its button pressed
    await engine.wait()
    assert job.state == "done", job.message
    assert robot.sent.count(PAUSE) == 2  # for the carry question, and on its way home
    assert RESUME not in robot.sent


async def test_room_done_robot_carried_and_sent_home_is_not_paused(config, events):
    engine, robot, job = await _room_done(config, events, [vac(0, 4), 4, 4, 5])
    await engine.wait()
    assert job.state == "done", job.message
    assert robot.sent.count(PAUSE) == 1  # the carry question's


@pytest.mark.parametrize("how", ["home", "go on"])
async def test_room_done_robot_paused_on_its_way_home_is_resumed(config, events, how):
    engine, robot, job = await _room_done(config, events, [4, 7])
    await until(lambda: robot.sent[-1] == PAUSE)
    if how == "home":
        await engine.home()
        assert robot.sent[-2:] == [RESUME, ("setSwitchCharge", {"switch_charge": True})]
    else:
        engine.answer(job.id, "go on")
        await engine.wait()
        assert job.state == "done", job.message
        assert robot.sent[-1] == RESUME


async def test_room_done_robot_not_taking_the_pause_alerts(config, events):
    engine, robot, job = await _room_done(config, events, [0])
    robot.flaky["setRobotPause"] = 1
    robot.statuses = [vac(4), vac(4), vac(5)]
    await engine.wait()
    assert job.state == "done", job.message
    assert [r["level"] for r in events.recent() if r["code"] == "pause_failed"] == ["alert"]


async def test_answer_during_the_poll_that_sees_it_put_down_wins(config, events):
    """2026-12-16 review: "room done" was logged, then dropped, and the robot resumed."""
    robot = FakeRobot([16, 1, 1, 4])
    engine, _ = make_engine(carry_config(config, carry_out=True), events, robot)
    job = await engine.submit(JobRequest(rooms=["outer hall"]))
    await until(lambda: PAUSE in robot.sent)
    robot.statuses = [vac(7, 4), vac(7, 4)]
    await until(lambda: len(robot.statuses) == 1)

    def answer_meanwhile():  # asked for in the same poll, after the status
        if job.question is not None and job.question.code == "carry_out" and robot.statuses == [vac(7)]:
            engine.answer(job.id, "room done")
        return False

    robot.relocating = answer_meanwhile
    robot.statuses = [vac(7)]
    await until(lambda: job.question is not None and job.question.code == "carry_back")
    assert RESUME not in robot.sent
    assert robot.sent[-1] == ("runCleanTask", STOP)
    await engine.stop()


async def test_room_done_nobody_carries_it_back(config, events):
    config.human_wait_timeout = 100
    engine, robot, job = await _room_done(config, events, [0])
    robot.flaky["getVacStatus"] = 1
    await until(lambda: "ask_timeout" in [r["code"] for r in events.recent()])
    assert "poll_failed" in [r["code"] for r in events.recent()]
    assert job.state == "waiting"
    await engine.home()
    assert job.state == "stopped"


async def test_answer_errors(config, events):
    robot = FakeRobot([16, 1])
    engine, _ = make_engine(carry_config(config, carry_in=True), events, robot)
    with pytest.raises(AnswerError, match="no such job"):
        engine.answer("nope", "done")
    job = await carry_in_job(engine, robot)
    with pytest.raises(AnswerError, match="choose one of"):
        engine.answer(job.id, "maybe")
    engine.answer(job.id, "skip")
    robot.statuses = [vac(16)]
    await engine.wait()
    with pytest.raises(AnswerError, match="not waiting"):
        engine.answer(job.id, "done")


async def test_human_wait_timeout_alerts_but_keeps_waiting(config, events):
    config.human_wait_timeout = 100
    robot = FakeRobot([16, 1])
    engine, _ = make_engine(carry_config(config, carry_in=True), events, robot)
    job = await carry_in_job(engine, robot)
    await until(lambda: "ask_timeout" in [r["code"] for r in events.recent()])
    await asyncio.sleep(0.01)
    assert job.state == "waiting"
    assert [r["level"] for r in events.recent() if r["code"] == "ask_timeout"] == ["alert"]
    engine.answer(job.id, "skip")
    robot.statuses = [vac(16)]
    await engine.wait()


async def test_stop_while_waiting(config, events):
    robot = FakeRobot([16, 1])
    engine, _ = make_engine(carry_config(config, carry_in=True), events, robot)
    job = await carry_in_job(engine, robot)
    await engine.stop()
    assert job.state == "stopped"
    assert job.question is None


async def test_home_ends_the_job_first(config, events):
    """Else the monitor sees the run end on the dock and may send what it "missed" again."""
    robot = FakeRobot([16, 1])
    engine, _ = make_engine(carry_config(config, carry_in=True), events, robot)
    job = await carry_in_job(engine, robot)
    await engine.home()
    assert job.state == "stopped"
    assert robot.sent[-1] == ("setSwitchCharge", {"switch_charge": True})


async def test_warns_when_carry_in_room_is_not_first(config, events):
    robot = FakeRobot([16, 1])
    engine, _ = make_engine(carry_config(config, carry_in=True), events, robot)
    job = await carry_in_job(engine, robot, rooms=("kitchen", "outer hall"))
    assert any("outer hall" in w for w in job.warnings)
    assert job.to_dict()["warnings"] == job.warnings
    assert "plan_warning" in [r["code"] for r in events.recent()]
    await engine.stop()


async def test_order_applied(config, events):
    config.order = {"first": [6], "last": ["kjøkken"]}
    robot = FakeRobot(A_RUN)
    engine, _ = make_engine(config, events, robot)
    job = await engine.run(JobRequest(rooms=["kitchen", "outer hall"], mode="vac"))
    assert job.state == "done", job.message
    assert [a["id"] for a in robot.sent[0][1]["area_list"]] == [6, 1]


async def test_run_records_track_and_clean_record(config, events):
    robot = FakeRobot(A_RUN)
    robot.path = (7, [(1, 0), (100, 100), (104, 100)])
    robot.records = [record(100)]
    robot.next_record = record(200, 18, 11)
    engine, _ = make_engine(config, events, robot)
    job = await engine.run(JobRequest(rooms=["kitchen"]))
    assert job.state == "done", job.message
    track = Track.load(config.state_dir / "tracks" / f"{job.id}.json")
    assert track.points() == [[(100, 100), (104, 100)]]
    assert track.segments[0]["marks"][0][2] == "vac"  # vac_then_mop, and getMopState says no mop
    [rec] = [r for r in events.recent() if r["code"] == "clean_record"]
    assert "18 min, 11 m²" in rec["msg"]
    assert (await engine.map_png(refresh=True)).startswith(b"\x89PNG")


async def test_watch_records_app_runs(config, events):
    robot = FakeRobot([16])
    robot.path = (7, [(1, 0), (100, 100)])
    robot.records = [record(100)]
    engine, _ = make_engine(config, events, robot)
    await engine.watch_step()
    assert robot.path_calls == []  # idle: nothing to record
    robot.statuses = [vac(1)]
    await engine.watch_step()
    assert robot.path_calls == [0]
    robot.records.append(record(300, 5, 3))
    robot.statuses = [vac(16)]
    await engine.watch_step()
    assert "5 min, 3 m²" in next(r["msg"] for r in events.recent() if r["code"] == "clean_record")
    assert list((config.state_dir / "tracks").glob("app-*.json"))


async def test_watch_logs_status_changes_outside_jobs(config, events):
    """2026-10-01: docked at 17:39, off the base in standby by 19:33 local, nothing in the log in between."""
    robot = FakeRobot([16])
    engine, _ = make_engine(config, events, robot)
    for s in (16, 6, 0, 0, 6):  # drying -> charged is the robot's own business
        robot.statuses = [vac(s)]
        await engine.watch_step()
    await engine.home()
    for s in (4, 6):
        robot.statuses = [vac(s)]
        await engine.watch_step()
    changes = [(r["level"], r["msg"]) for r in events.recent() if r["code"] in ("base_left", "base_back")]
    assert changes == [
        (
            "warn",
            "left the base (charged → standby), not sent from here: the app, a schedule, the robot itself or a human",
        ),
        ("info", "back on the base (standby → charged)"),
        ("info", "left the base (charged → going home)"),
        ("info", "back on the base (going home → charged)"),
    ]


async def test_watch_left_the_base_shortly_after_a_command(config, events):
    """A look between the command and the robot leaving must not lose the command."""
    robot = FakeRobot([6])
    engine, clock = make_engine(config, events, robot)
    await engine.watch_step()
    await engine.home()
    clock.t += 2
    await engine.watch_step()  # still on the base
    robot.statuses = [vac(4)]
    clock.t += 60
    await engine.watch_step()
    robot.statuses = [vac(6)]
    await engine.watch_step()
    clock.t += 3600
    robot.statuses = [vac(0)]
    await engine.watch_step()
    left = [r["level"] for r in events.recent() if r["code"] == "base_left"]
    assert left == ["info", "warn"]


async def test_watch_reply_without_status_is_not_a_change(config, events):
    robot = FakeRobot([6])
    engine, _ = make_engine(config, events, robot)
    await engine.watch_step()
    robot.statuses = [{"err_status": [0]}]
    await engine.watch_step()
    robot.statuses = [vac(6)]
    await engine.watch_step()
    assert not [r for r in events.recent() if r["code"] in ("base_left", "base_back")]


async def test_watch_leaves_jobs_alone(config, events):
    robot = FakeRobot([16, 1])  # never finishes
    robot.path = (7, [(1, 0), (100, 100)])
    engine, _ = make_engine(config, events, robot)
    await engine.submit(JobRequest(rooms=["kitchen"]))
    calls = len(robot.path_calls)
    await engine.watch_step()
    assert len(robot.path_calls) == calls
    await engine.stop()


class Flaky(FakeRobot):
    """Fails the named method the first `n` times."""

    def __init__(self, *a, flaky=None, **kw):
        super().__init__(*a, **kw)
        self.flaky = dict(flaky or {})

    async def _raw(self, method, params):
        if self.flaky.get(method, 0) > 0:
            self.flaky[method] -= 1
            raise RobotError(f"{method} timed out")
        return await super()._raw(method, params)


async def test_lost_poll_while_waiting_for_idle_is_not_fatal(config, events):
    robot = Flaky(A_RUN, flaky={"getVacStatus": 1})
    engine, _ = make_engine(config, events, robot)
    job = await engine.run(JobRequest(rooms=["kitchen"]))
    assert job.state == "done", job.message


async def test_long_loss_of_contact_alerts(config, events):
    config.idle_timeout = 100  # also the "no contact" alert threshold
    robot = Flaky([16, 1, 1, 4, 16], flaky={})
    engine, _ = make_engine(config, events, robot)
    job = await engine.submit(JobRequest(rooms=["kitchen"]))
    await until(lambda: robot.sent)
    robot.flaky["getVacStatus"] = 8  # 8 polls x 20 s
    await engine.wait()
    assert job.state == "done", job.message
    assert [r["level"] for r in events.recent() if r["code"] == "no_contact"] == ["alert"]


async def test_position_check_failure_is_a_warning(config, events):
    config.carry_poll_interval = config.poll_interval  # the position check's timing, at the old pace
    robot = Flaky([16, 1])
    engine, _ = make_engine(carry_config(config, carry_in=True), events, robot)
    job = await carry_in_job(engine, robot)
    robot.flaky["getMapData"] = 1
    engine.answer(job.id, "done")
    robot.statuses = [vac(1)] * 5 + [vac(4), vac(16)]
    await engine.wait()
    assert job.state == "done", job.message
    assert "position_unknown" in [r["code"] for r in events.recent()]


async def test_broken_track_reply_does_not_end_the_job(config, events):
    class OddPath(FakeRobot):
        async def _raw(self, method, params):
            if method == "getPathData":
                return {"path_id": 1, "point_counts": 3}  # no pos_array
            return await super()._raw(method, params)

    engine, _ = make_engine(config, events, OddPath(A_RUN))
    job = await engine.run(JobRequest(rooms=["kitchen"]))
    assert job.state == "done", job.message
    assert "track_failed" in [r["code"] for r in events.recent()]


async def test_concurrent_submits_start_one_job(config, events):
    class Slow(FakeRobot):
        async def _raw(self, method, params):
            await asyncio.sleep(0)  # a real query yields
            return await super()._raw(method, params)

    engine, _ = make_engine(config, events, Slow([16, 1]), rooms=False)
    results = await asyncio.gather(
        engine.submit(JobRequest(rooms=["kitchen"])),
        engine.submit(JobRequest(rooms=["kitchen"])),
        return_exceptions=True,
    )
    assert sorted(r.state for r in results) == ["queued", "running"]
    await engine.stop()


async def test_watcher_backs_off_when_a_job_starts_meanwhile(config, events):
    robot = FakeRobot([1])
    robot.path = (7, [(1, 0), (100, 100)])
    engine, _ = make_engine(config, events, robot)
    real = robot.vac_status

    async def slow_vac_status():
        engine.job = type("J", (), {"active": True, "id": "x", "state": "running"})()
        return await real()

    robot.vac_status = slow_vac_status
    await engine.watch_step()
    assert robot.path_calls == []


async def test_progress_line_gives_what_the_robot_says(config, events):
    robot = FakeRobot([16, 1, 1, 1, 1, 1, 1, 1, 4, 16])
    robot.clean_info_reply = {"clean_time": 20, "clean_area": 9, "clean_percent": 45}
    robot.mop = True
    engine, _ = make_engine(config, events, robot)
    job = await engine.run(JobRequest(rooms=["kitchen"]))
    assert job.state == "done", job.message
    lines = [r["msg"] for r in events.recent() if r["code"] == "progress"]
    assert lines[0].startswith("45 %, 20 min, 9 m², mopping")
    assert "battery 88 %" in lines[0]


async def test_progress_logged_by_the_watcher(config, events):
    robot = FakeRobot([1])
    robot.mop = False
    engine, _ = make_engine(config, events, robot)
    await engine.watch_step()
    assert [r["msg"] for r in events.recent() if r["code"] == "progress"][0].startswith("20 %, 5 min, 3 m², vacuuming")


async def test_progress_names_the_room(config, events):
    robot = FakeRobot([16, 1, 1, 1, 1, 4, 16])
    robot.path = (7, [(1, 0), (100, 100)])
    engine, _ = make_engine(config, events, robot)
    job = await engine.run(JobRequest(rooms=["kitchen"]))
    assert job.state == "done", job.message
    assert " in " in [r["msg"] for r in events.recent() if r["code"] == "progress"][0]


async def test_progress_gives_the_position(config, events):
    # the track (100, 100) and real_vac_coor agree on the room: only the point is added
    robot = FakeRobot([16, 1, 1, 1, 1, 4, 16], map_data=make_map(real_vac_coor=[150, 250, 90]))
    robot.path = (7, [(1, 0), (100, 100)])
    engine, _ = make_engine(config, events, robot)
    job = await engine.run(JobRequest(rooms=["kitchen"]))
    assert job.state == "done", job.message
    line = [r["msg"] for r in events.recent() if r["code"] == "progress"][0]
    assert "at (150, 250)" in line, line
    assert line.count(" in ") == 1, line


async def test_progress_names_the_room_of_the_position_when_the_track_disagrees(config, events):
    # planner or position?  The track says room 1, real_vac_coor room 6
    robot = FakeRobot([16, 1, 1, 1, 1, 4, 16], map_data=make_map(real_vac_coor=IN_ROOM_6))
    robot.path = (7, [(1, 0), (100, 100)])
    engine, _ = make_engine(config, events, robot)
    job = await engine.run(JobRequest(rooms=["kitchen"]))
    assert job.state == "done", job.message
    line = [r["msg"] for r in events.recent() if r["code"] == "progress"][0]
    assert f"at (750, 250) in {engine.rooms.label_of(6)}" in line, line


async def test_progress_leaves_out_a_position_of_zero(config, events):
    robot = FakeRobot([1])  # real_vac_coor [0, 0, 0], as when docked
    engine, _ = make_engine(config, events, robot)
    await engine.watch_step()
    line = [r["msg"] for r in events.recent() if r["code"] == "progress"][0]
    assert " at (" not in line, line


async def test_progress_without_the_map_data(config, events):
    robot = FakeRobot([1], fail={"getMapData": "timeout"})
    engine, _ = make_engine(config, events, robot)
    await engine.watch_step()
    line = [r["msg"] for r in events.recent() if r["code"] == "progress"][0]
    assert line.startswith("20 %, 5 min, 3 m²"), line
    assert " at (" not in line, line


async def test_progress_without_the_position_once_the_map_has_loaded(config, events):
    class MapOnce(FakeRobot):
        maps = 0

        async def _raw(self, method, params):
            if method == "getMapData":
                self.maps += 1
                if self.maps > 1:  # the job's own load works, the probes' fetches fail
                    raise RobotError("timeout")
            return await super()._raw(method, params)

    robot = MapOnce([16, 1, 1, 1, 1, 4, 16], map_data=make_map(real_vac_coor=IN_ROOM_6))
    robot.path = (7, [(1, 0), (100, 100)])
    engine, _ = make_engine(config, events, robot)
    job = await engine.run(JobRequest(rooms=["kitchen"]))
    assert job.state == "done", job.message
    line = [r["msg"] for r in events.recent() if r["code"] == "progress"][0]
    assert robot.maps > 1
    assert f"in {engine.rooms.label_of(1)}" in line, line
    assert " at (" not in line, line


async def test_progress_names_both_rooms_of_a_position_on_a_border(config, events):
    robot = FakeRobot([16, 1, 1, 1, 1, 4, 16], map_data=make_map(real_vac_coor=[500, 250, 0]))
    robot.path = (7, [(1, 0), (100, 100)])
    engine, _ = make_engine(config, events, robot)
    job = await engine.run(JobRequest(rooms=["kitchen"]))
    assert job.state == "done", job.message
    line = [r["msg"] for r in events.recent() if r["code"] == "progress"][0]
    both = " / ".join(sorted(engine.rooms.label_of(r) for r in (1, 6)))
    assert f"at (500, 250) in {both}" in line, line


async def test_a_corrupt_map_costs_only_the_room_name(config, events):
    robot = FakeRobot([16, 1, 1, 1, 1, 4, 16])
    robot.path = (7, [(1, 0), (100, 100)])
    robot.map_data_reply = {**robot.map_data_reply, "map_data": "AAAA"}  # lz4 refuses it
    engine, _ = make_engine(config, events, robot)
    job = await engine.run(JobRequest(rooms=["kitchen"]))
    assert job.state == "done", job.message
    assert [r for r in events.recent() if r["code"] == "progress"]


async def test_progress_leaves_out_what_the_robot_did_not_say(config, events):
    robot = FakeRobot([1])
    robot.clean_info_reply = {"clean_percent": 20}
    robot.mop = False
    engine, _ = make_engine(config, events, robot)
    await engine.watch_step()
    line = [r["msg"] for r in events.recent() if r["code"] == "progress"][0]
    assert line.startswith("20 %, vacuuming"), line
    assert "None" not in line


@pytest.mark.parametrize(
    ("method", "gone", "kept"),
    [
        ("getCleanInfo", ["20 %", " min", "m²"], ["vacuuming", "battery 88 %"]),
        ("getMopState", ["vacuuming", "mopping"], ["20 %, 5 min, 3 m²", "battery 88 %"]),
        ("getBatteryInfo", ["battery"], ["20 %, 5 min, 3 m², vacuuming"]),
    ],
)
async def test_progress_line_without_a_failing_probe(config, events, method, gone, kept):
    """Each probe on its own: one failing costs its part of the line, not the others, the line or the run."""
    script = [16, 1, 1, 1, 1, 4, 16]
    robot = FakeRobot(script)
    robot.mop = False
    robot.fail = {method: "timeout"}
    engine, _ = make_engine(config, events, robot)
    job = await engine.run(JobRequest(rooms=["kitchen"]))
    assert job.state == "done", job.message
    lines = [r["msg"] for r in events.recent() if r["code"] == "progress"]
    ## What is kept is checked on lines taken while cleaning: a probe that
    ## falls before or after (drying the mop, going home) says so instead,
    ## whatever failed.
    elsewhere = {status_text(code) for code in script if code != 1}
    cleaning = [line for line in lines if not any(text in line for text in elsewhere)]
    assert cleaning
    for line in lines:
        assert not any(g in line for g in gone), line
        assert "None" not in line
    for line in cleaning:
        assert all(k in line for k in kept), line
    assert "poll_failed" not in [r["code"] for r in events.recent()]


async def test_progress_lines_a_progress_interval_apart(config, events):
    """A line at the first poll of the run, then one each `progress_interval` (rounded up to a poll)."""
    robot = FakeRobot([16, *[1] * 20, 4, 16])
    engine, clock = make_engine(config, events, robot)
    at = []
    events.add_listener(lambda r: r["code"] == "progress" and at.append(clock.t))
    job = await engine.run(JobRequest(rooms=["kitchen"]))
    assert job.state == "done", job.message
    poll, every = config.poll_interval, config.progress_interval
    sent = 0.0  # the fake clock does not move before the run is sent: the first sleep is the follow loop's
    assert at[0] == sent + poll
    gaps = [b - a for a, b in zip(at, at[1:], strict=False)]
    assert gaps
    assert all(every <= g < every + poll for g in gaps), gaps


@pytest.mark.parametrize(("mode", "warned"), [("vac_then_mop", True), ("vac", False), ("mop", False)])
async def test_skipped_vacuum_pass_warned_for_vacuum_then_mop_only(config, events, mode, warned):
    """The run's mode reaches the monitor: mopping from the start is a skipped vacuum pass in vac_then_mop."""
    robot = FakeRobot([16, 1, 1, 1, 4, 16])
    robot.mop = True
    engine, _ = make_engine(config, events, robot)
    job = await engine.run(JobRequest(rooms=["kitchen"], mode=mode))
    assert job.state == "done", job.message
    assert ("skipped_vacuum" in [r["code"] for r in events.recent()]) is warned


async def test_no_skipped_vacuum_warning_when_vacuum_then_mop_starts_with_the_vacuum(config, events):
    robot = FakeRobot([16, 1, 1, 1, 1, 4, 16])
    reads = iter([False, False])  # then the mop
    robot.mop = lambda: next(reads, True)
    engine, _ = make_engine(config, events, robot)
    job = await engine.run(JobRequest(rooms=["kitchen"], mode="vac_then_mop"))
    assert job.state == "done", job.message
    codes = [r["code"] for r in events.recent()]
    assert "skipped_vacuum" not in codes
    assert codes.index("vacuum_pass") < codes.index("mop_pass")


def _sends(robot):
    return [p for m, p in robot.sent if m == "runCleanTask" and p.get("clean_on")]


# vacuumed, went home, washed the mop and ended: no mop pass (2026-09-28 00:48)
NO_MOP = [16, 1, 1, 4, 15, 16]


def forgetful(statuses, percent=100):
    """A robot that doesn't mop, reaches `percent`, and writes a clean record for each run."""
    robot = FakeRobot(statuses)
    robot.mop = False
    robot.clean_info_reply = {**robot.clean_info_reply, "clean_percent": percent}
    stamps = iter(range(1000, 100000, 1000))
    robot.next_record = lambda: record(next(stamps))
    return robot


async def test_missed_mop_pass_is_sent_again_as_mop(config, events):
    robot = forgetful([*NO_MOP, 16, 15, 1, 1, 4, 16])
    robot.mop = lambda: len(_sends(robot)) > 1  # mops on the second run
    engine, _ = make_engine(config, events, robot)
    job = await engine.run(JobRequest(rooms=["outer hall"], mode="vac_then_mop"))
    assert job.state == "done", job.message
    first, again = _sends(robot)
    assert [a["id"] for a in again["area_list"]] == [6]
    assert again["area_list"][0]["clean_type"] == 1  # mop only, as in test_web's mop job
    assert first["area_list"][0]["clean_type"] != 1
    assert "redo" in [r["code"] for r in events.recent()]
    assert any("again" in r["msg"] for r in events.recent() if r["code"] == "send")


async def test_missed_mop_pass_sent_again_only_once(config, events):
    robot = forgetful([*NO_MOP, *NO_MOP, *NO_MOP])
    engine, _ = make_engine(config, events, robot)
    job = await engine.run(JobRequest(rooms=["outer hall"], mode="vac_then_mop"))
    assert job.state == "done", job.message
    assert len(_sends(robot)) == 2


async def test_redo_missed_off(config, events):
    config.redo_missed = False
    robot = forgetful([*NO_MOP, *NO_MOP])
    engine, _ = make_engine(config, events, robot)
    await engine.run(JobRequest(rooms=["outer hall"], mode="vac_then_mop"))
    assert len(_sends(robot)) == 1
    assert "no_mop_pass" in [r["code"] for r in events.recent()]


@pytest.mark.parametrize(("attr", "value", "word"), [("clean_water", 1, "water"), ("battery_pct", 25, "battery")])
async def test_no_redo_with_the_water_tank_empty_or_the_battery_low(config, events, attr, value, word):
    robot = forgetful([*NO_MOP, *NO_MOP])
    engine, _ = make_engine(config, events, robot)
    setattr(robot, attr, value)
    await engine.run(JobRequest(rooms=["outer hall"], mode="vac_then_mop"))
    assert len(_sends(robot)) == 1
    [rec] = [r for r in events.recent() if r["code"] == "redo_skipped"]
    assert word in rec["msg"]


async def test_no_redo_when_the_robot_does_not_answer_the_checks(config, events):
    robot = forgetful([*NO_MOP, *NO_MOP])
    robot.fail = {"getBatteryInfo": "timeout"}
    engine, _ = make_engine(config, events, robot)
    await engine.run(JobRequest(rooms=["outer hall"], mode="vac_then_mop"))
    assert len(_sends(robot)) == 1
    assert "redo_skipped" in [r["code"] for r in events.recent()]


async def test_no_redo_when_stopped_by_a_human_mid_pass(config, events):
    """Stopped from the app during the vacuum pass: it docks at 20 %, which is not the robot forgetting."""
    robot = forgetful([16, 1, 1, 0, 4, 16, *NO_MOP], percent=20)
    engine, _ = make_engine(config, events, robot)
    await engine.run(JobRequest(rooms=["outer hall"], mode="vac_then_mop"))
    assert len(_sends(robot)) == 1
    assert "no_mop_pass" in [r["code"] for r in events.recent()]


async def test_no_redo_without_a_new_clean_record(config, events):
    """Charging mid-run for longer than `settle` looks done; the robot writes no record then."""
    robot = forgetful([16, 1, 1, 4, *[5] * 8, *NO_MOP])
    robot.next_record = None
    engine, _ = make_engine(config, events, robot)
    await engine.run(JobRequest(rooms=["outer hall"], mode="vac_then_mop"))
    assert len(_sends(robot)) == 1


async def test_no_redo_when_mop_reads_failed_while_cleaning(config, events):
    robot = forgetful([*NO_MOP, *NO_MOP])
    reads = iter([False])  # then it fails: a mop pass it may have had
    robot.mop = lambda: next(reads, None)
    engine, _ = make_engine(config, events, robot)
    await engine.run(JobRequest(rooms=["outer hall"], mode="vac_then_mop"))
    assert len(_sends(robot)) == 1


async def test_only_the_rooms_to_mop_are_mopped_again(config, events):
    config.split_passes = False
    robot = forgetful([*NO_MOP, *NO_MOP])
    engine, _ = make_engine(config, events, robot)
    req = JobRequest(rooms=["kitchen", "outer hall"], mode="vac_then_mop")
    [run] = engine.plan(req)
    run.items[0] = (run.items[0][0], dataclasses.replace(run.items[0][1], mode="vac"))
    assert [(r.id, s.mode) for r, s in engine._redo_run(run, ["mop"]).items] == [(run.items[1][0].id, "mop")]


LOST_DOCK = [16, 1, 4, vac(0, 21), vac(0), 4, 19, 16]


async def test_unfinished_run_is_sent_again_when_a_human_says_so(config, events):
    robot = forgetful([*LOST_DOCK, 16, 1, 4, 16], percent=20)  # lost at 20 %, as at 00:48
    engine, _ = make_engine(config, events, robot)
    job = await engine.submit(JobRequest(rooms=["outer hall"], mode="vac"))
    await until(lambda: job.question is not None)
    assert job.question.code == "redo"
    engine.answer(job.id, "again")
    await engine.wait()
    assert job.state == "done", job.message
    first, again = _sends(robot)
    assert first == again
    assert job.message == ""  # the second run finished


async def test_unfinished_run_not_sent_again_without_an_answer(config, events):
    robot = forgetful([*LOST_DOCK, *LOST_DOCK], percent=20)  # lost at 20 %, as at 00:48
    engine, _ = make_engine(config, events, robot)
    job = await engine.run(JobRequest(rooms=["outer hall"], mode="vac"))
    assert len(_sends(robot)) == 1
    assert "unfinished" in job.message
    assert job.question is None


async def test_stop_during_the_redo(config, events):
    robot = forgetful([*NO_MOP, 16, 15, 1])
    engine, _ = make_engine(config, events, robot)
    job = await engine.submit(JobRequest(rooms=["outer hall"], mode="vac_then_mop"))
    await until(lambda: len(_sends(robot)) == 2)
    await engine.stop()
    assert job.state == "stopped"
    assert len(_sends(robot)) == 2


async def test_mop_state_read_on_every_poll_while_cleaning(config, events):
    robot = FakeRobot([16, 1, 1, 1, 1, 4, 16])
    asked = []
    robot.mop = lambda: asked.append(1) or False
    engine, _ = make_engine(config, events, robot)
    await engine.run(JobRequest(rooms=["outer hall"], mode="vac"))
    assert len(asked) >= 4


async def test_goto_room_with_no_rooms_known_yet(config, events):
    robot = FakeRobot()
    engine, _ = make_engine(config, events, robot, rooms=False)
    x, y = await engine.goto(room="kitchen")
    assert mapimg.rooms_near(robot.map_data_reply, (x, y), 10) == {1}


async def test_failed_map_refresh_keeps_the_map(config, events):
    robot = FakeRobot()
    engine, _ = make_engine(config, events, robot)
    await engine.map_png(refresh=True)
    robot.fail = {"getMapData": "timeout"}
    with pytest.raises(RobotError):
        await engine.map_png(refresh=True)
    assert (await engine.map_png()).startswith(b"\x89PNG")


async def test_goto_point_and_room(config, events):
    robot = FakeRobot()
    engine, _ = make_engine(config, events, robot)
    await engine.goto((300, 200))
    assert robot.sent == [("gotoPoint", {"switch": True, "point": [300, 200]})]
    with pytest.raises(PlanError, match="floor"):
        await engine.goto((4100, 3000))  # off the map
    x, y = await engine.goto(room="kitchen")
    assert robot.sent[-1] == ("gotoPoint", {"switch": True, "point": [x, y]})
    assert mapimg.rooms_near(robot.map_data_reply, (x, y), 10) == {1}
    with pytest.raises(PlanError):
        await engine.goto(room="nowhere")
    assert "goto" in [r["code"] for r in events.recent()]


async def test_home_mid_run_sends_nothing_again(config, events):
    robot = forgetful([16, 1, 1, 1, 1, *NO_MOP])
    engine, _ = make_engine(config, events, robot)
    job = await engine.submit(JobRequest(rooms=["outer hall"], mode="vac_then_mop"))
    await until(lambda: len(_sends(robot)) == 1)
    await engine.home()
    assert job.state == "stopped"
    assert robot.sent[-1] == ("setSwitchCharge", {"switch_charge": True})
    assert ("runCleanTask", STOP) not in robot.sent
    assert len(_sends(robot)) == 1


async def test_home_command_failing_after_the_job_ended(config, events):
    robot = FakeRobot([16, 1])
    engine, _ = make_engine(config, events, robot)
    robot.fail = {"setSwitchCharge": "-40210"}
    with pytest.raises(RobotError):
        await engine.home()
    assert "home_failed" in [r["code"] for r in events.recent()]


async def test_goto_ends_the_job_first(config, events):
    """Guiding the robot home is a human taking over: no redo when it docks."""
    robot = forgetful([16, 1, 1, 1, 1, *NO_MOP])
    engine, _ = make_engine(config, events, robot)
    job = await engine.submit(JobRequest(rooms=["outer hall"], mode="vac_then_mop"))
    await until(lambda: len(_sends(robot)) == 1)
    await engine.goto(room="kitchen")
    assert job.state == "stopped"
    assert robot.sent[-1][0] == "gotoPoint"


# heading home it loses the dock; the goto is taken (11) and done (0), twice; then home
LOST_ON_THE_WAY_HOME = [16, 1, 4, vac(0, 21), 11, 0, 11, 0, 4, 19, 16]


def _gotos(robot):
    return [tuple(p["point"]) for m, p in robot.sent if m == "gotoPoint"]


async def test_lost_on_the_way_home_is_guided_by_the_home_route(config, events):
    config.home_route = ["outer hall", "kitchen"]
    robot = FakeRobot(LOST_ON_THE_WAY_HOME)
    engine, _ = make_engine(config, events, robot)
    await engine.run(JobRequest(rooms=["outer hall"], mode="vac"))
    hall, kitchen = _gotos(robot)
    assert mapimg.rooms_near(robot.map_data_reply, hall, 10) == {6}
    assert mapimg.rooms_near(robot.map_data_reply, kitchen, 10) == {1}
    methods = [m for m, _ in robot.sent]
    assert methods.index("setSwitchCharge") > methods.index("gotoPoint")
    assert "guide" in [r["code"] for r in events.recent()]


async def test_home_route_overridden_by_the_room_it_is_lost_in(config, events):
    config.home_route = ["outer hall", "kitchen"]
    config.rooms[6] = {"aliases": ["outer hall"], "home_route": ["kitchen"]}
    robot = FakeRobot([16, 1, 4, vac(0, 21), 11, 0, 4, 19, 16])
    robot.path = (7, [(1, 0), (700, 200)])  # in room 6
    engine, _ = make_engine(config, events, robot)
    await engine.run(JobRequest(rooms=["outer hall"], mode="vac"))
    [kitchen] = _gotos(robot)
    assert mapimg.rooms_near(robot.map_data_reply, kitchen, 10) == {1}


async def test_no_home_route_no_guide(config, events):
    config.rooms[6] = {"aliases": ["outer hall"], "home_route": []}
    config.home_route = ["kitchen"]
    robot = FakeRobot([16, 1, 4, vac(0, 21), 4, 19, 16])
    robot.path = (7, [(1, 0), (700, 200)])
    engine, _ = make_engine(config, events, robot)
    await engine.run(JobRequest(rooms=["outer hall"], mode="vac"))
    assert _gotos(robot) == []
    config.home_route = []
    robot = FakeRobot([16, 1, 4, vac(0, 21), 4, 19, 16])
    engine, _ = make_engine(config, events, robot)
    await engine.run(JobRequest(rooms=["outer hall"], mode="vac"))
    assert _gotos(robot) == []


async def test_guided_once_per_run(config, events):
    config.home_route = ["kitchen"]
    robot = FakeRobot([16, 1, 4, vac(0, 21), 11, 0, 4, vac(0, 21), vac(0, 21), 4, 19, 16])
    engine, _ = make_engine(config, events, robot)
    await engine.run(JobRequest(rooms=["outer hall"], mode="vac"))
    assert len(_gotos(robot)) == 1


async def test_watcher_guides_an_app_run_home(config, events):
    config.home_route = ["outer hall", "kitchen"]
    # each look asks twice (the status, then the progress line)
    robot = FakeRobot([s for s in (4, vac(0, 21), 11, 0, 11, 0, 4, 16) for _ in range(2)])
    engine, _ = make_engine(config, events, robot)
    for _ in range(9):
        await engine.watch_step()
    assert len(_gotos(robot)) == 2
    assert robot.sent[-1] == ("setSwitchCharge", {"switch_charge": True})


async def test_watcher_survives_a_map_without_pixels(config, events):
    """2026-12-15, on a second floor: getMapData had no `map_data`, and the guide raised KeyError."""
    config.home_route = ["outer hall", "kitchen"]
    pixelless = {k: v for k, v in make_map().items() if k != "map_data"}
    robot = FakeRobot([s for s in (4, vac(0, 21), vac(0, 21)) for _ in range(2)], map_data=pixelless)
    engine, _ = make_engine(config, events, robot)
    for _ in range(3):
        await engine.watch_step()
    assert _gotos(robot) == []
    assert "no waypoint to guide it by" in " ".join(r["msg"] for r in events.recent())


async def test_stop_ends_the_guide(config, events):
    config.home_route = ["outer hall", "kitchen"]
    robot = FakeRobot([16, 1, 4, vac(0, 21), 11, 0, 11, 0, 0, 0])
    engine, _ = make_engine(config, events, robot)
    await engine.submit(JobRequest(rooms=["outer hall"], mode="vac"))
    await until(lambda: len(_gotos(robot)) == 1)
    await engine.stop()
    for _ in range(6):
        await engine.watch_step()
    assert len(_gotos(robot)) == 1
    assert "setSwitchCharge" not in [m for m, _ in robot.sent]


async def test_guide_leaves_remote_control_alone(config, events):
    config.home_route = ["outer hall", "kitchen"]
    robot = FakeRobot([16, 1, 4, vac(0, 21), 11, 3, 3, 3, 4, 19, 16])  # a human steers it from the app
    engine, _ = make_engine(config, events, robot)
    await engine.run(JobRequest(rooms=["outer hall"], mode="vac"))
    assert len(_gotos(robot)) == 1
    assert "setSwitchCharge" not in [m for m, _ in robot.sent]


async def test_no_guide_while_homing_by_itself_or_in_a_carry_run(config, events):
    config.home_route = ["kitchen"]
    robot = FakeRobot([16, 1, vac(4, 21), vac(4, 21), 4, 19, 16])  # err 21, but still trying
    engine, _ = make_engine(config, events, robot)
    await engine.run(JobRequest(rooms=["outer hall"], mode="vac"))
    assert _gotos(robot) == []
    robot = FakeRobot([16, 1, 1, 4, vac(0, 21), vac(0, 21), vac(0, 21)])
    engine, _ = make_engine(carry_config(config, carry_out=True), events, robot)
    job = await engine.submit(JobRequest(rooms=["outer hall"], mode="vac"))
    await until(lambda: job.question is not None)
    for _ in range(50):
        await asyncio.sleep(0)
    assert _gotos(robot) == []
    await engine.stop()


async def test_watcher_guides_again_only_after_the_base(config, events):
    config.home_route = ["kitchen"]
    looks = [4, vac(0, 21), 11, 0, 0, vac(0, 21), vac(0, 21), vac(0, 21)]
    robot = FakeRobot([s for s in looks for _ in range(2)])
    engine, _ = make_engine(config, events, robot)
    for _ in range(len(looks)):
        await engine.watch_step()
    assert len(_gotos(robot)) == 1


async def test_guides_at_most_three_a_day(config, events):
    config.home_route = ["kitchen"]
    lost = [4, vac(0, 21), 11, 0, 5]  # guided, then back on the base
    robot = FakeRobot([s for s in lost * 5 for _ in range(2)])
    engine, _ = make_engine(config, events, robot)
    for _ in range(len(lost) * 5):
        await engine.watch_step()
    assert len(_gotos(robot)) == 3


async def test_forbidden_rooms_left_out_of_the_route(config, events):
    config.home_route = ["stairs", "kitchen"]
    robot = FakeRobot(LOST_ON_THE_WAY_HOME)
    engine, _ = make_engine(config, events, robot)
    await engine.run(JobRequest(rooms=["outer hall"], mode="vac"))
    [kitchen] = _gotos(robot)
    assert mapimg.rooms_near(robot.map_data_reply, kitchen, 10) == {1}
    assert any("stairs" in r["msg"] for r in events.recent() if r["code"] == "config")


async def test_unknown_route_rooms_warned_when_the_rooms_load(config, events):
    config.home_route = ["bathroom"]
    make_engine(config, events, FakeRobot())
    assert any("bathroom" in r["msg"] for r in events.recent() if r["code"] == "config")


async def test_no_redo_question_after_a_guided_trip_home_from_a_finished_run(config, events):
    config.home_route = ["outer hall", "kitchen"]
    robot = FakeRobot(LOST_ON_THE_WAY_HOME)
    robot.clean_info_reply = {**robot.clean_info_reply, "clean_percent": 100}
    engine, _ = make_engine(config, events, robot)
    job = await engine.run(JobRequest(rooms=["outer hall"], mode="vac"))
    assert job.state == "done"
    assert "ask" not in [r["code"] for r in events.recent()]


def test_watcher_looks_more_often_while_guiding(config, events):
    engine, _ = make_engine(config, events, FakeRobot())
    assert engine.watch_delay() == config.watch_interval
    engine._guide = HomeGuide([("hall", (0, 0))], 180)
    assert engine.watch_delay() == config.poll_interval


async def test_position_found_after_a_relocation(config, events):
    """Relocating from the run's first look until the monitor says so; it moves on once it says it is done."""
    robot = FakeRobot([16, 1, 1, 1, 1, 4, 16])
    engine, _ = make_engine(config, events, robot)

    def codes():
        return [r["code"] for r in events.recent()]

    robot.relocating = lambda: bool(_sends(robot)) and "relocating" not in codes()
    moved = [(700, 200)]  # in room 6
    robot.path = lambda: (7, [(1, 0), (200, 200), *(moved if "relocated" in codes() else [])])
    job = await engine.run(JobRequest(rooms=["outer hall"], mode="vac"))
    assert job.state == "done", job.message
    [rec] = [r for r in events.recent() if r["code"] == "position"]
    assert rec["msg"].startswith("position found: in outer hall")
    assert codes().index("relocated") < codes().index("position")


PAUSE, RESUME = ("setRobotPause", {"pause": True}), ("setRobotPause", {"pause": False})


async def test_paused_for_carrying_out_and_resumed_on_the_answer(config, events):
    robot = FakeRobot([16, 1, 1, 4, 7])
    engine, _ = make_engine(carry_config(config, carry_out=True), events, robot)
    job = await engine.submit(JobRequest(rooms=["outer hall"]))
    await until(lambda: job.question is not None)
    await until(lambda: PAUSE in robot.sent)
    assert RESUME not in robot.sent
    engine.answer(job.id, "done")
    await until(lambda: RESUME in robot.sent)
    robot.statuses = [vac(4), vac(16)]
    await engine.wait()
    assert job.state == "done", job.message


async def test_resumed_when_seen_carried(config, events):
    """Lifted and put down: the monitor takes that for the answer; the robot is resumed too."""
    robot = FakeRobot([16, 1, 1, 4, 7, vac(7, 4), vac(7, 4), 7, 4, 16])
    engine, _ = make_engine(carry_config(config, carry_out=True), events, robot)
    job = await engine.run(JobRequest(rooms=["outer hall"]))
    assert job.state == "done", job.message
    assert robot.sent.index(PAUSE) < robot.sent.index(RESUME)


async def test_lifted_into_standby_asks_without_pausing(config, events):
    robot = FakeRobot([16, 1, vac(0, 4)])
    engine, _ = make_engine(config, events, robot)
    job = await engine.submit(JobRequest(rooms=["kitchen"], mode="vac"))
    await until(lambda: job.question is not None)
    assert job.question.code == "lifted_standby"
    assert job.state == "waiting"
    robot.statuses = [vac(1), vac(4), vac(16)]  # its button pressed
    await engine.wait()
    assert job.state == "done", job.message
    assert job.question is None
    assert "setRobotPause" not in [m for m, _ in robot.sent]


async def test_resume_without_effect_alerts(config, events):
    robot = FakeRobot([16, 1, 1, 4, 7])
    engine, _ = make_engine(carry_config(config, carry_out=True), events, robot)
    job = await engine.submit(JobRequest(rooms=["outer hall"]))
    await until(lambda: job.question is not None)
    engine.answer(job.id, "done")
    await until(lambda: "resume_failed" in [r["code"] for r in events.recent()])  # it stays paused
    await engine.stop()


async def test_no_pause_when_switched_off(config, events):
    config.pause_for_carry = False
    robot = FakeRobot([16, 1, 1, 4])
    engine, _ = make_engine(carry_config(config, carry_out=True), events, robot)
    job = await engine.submit(JobRequest(rooms=["outer hall"]))
    await until(lambda: job.question is not None)
    engine.answer(job.id, "done")
    robot.statuses = [vac(16)]
    await engine.wait()
    assert PAUSE not in robot.sent


async def test_carry_runs_poll_faster(config, events):
    robot = FakeRobot([16, 1, 1, 4])
    engine, clock = make_engine(carry_config(config, carry_out=True), events, robot)
    job = await engine.submit(JobRequest(rooms=["outer hall"]))
    await until(lambda: job.question is not None)
    t = clock.t
    await until(lambda: clock.t > t)
    assert clock.t - t == config.carry_poll_interval
    await engine.stop()


async def _paused_for_a_carry(config, events, statuses=(16, 1, 1, 4, 7), **kw):
    """A carry-out question open, the robot paused for it."""
    robot = FakeRobot(statuses, **kw)
    engine, _ = make_engine(carry_config(config, carry_out=True), events, robot)
    job = await engine.submit(JobRequest(rooms=["outer hall"]))
    await until(lambda: PAUSE in robot.sent)
    return engine, robot, job


async def test_home_during_a_carry_question_resumes_first(config, events):
    """Whether a paused robot takes setSwitchCharge is untested, so it isn't left to."""
    engine, robot, job = await _paused_for_a_carry(config, events)
    await engine.home()
    assert job.state == "stopped"
    assert robot.sent[-2:] == [RESUME, ("setSwitchCharge", {"switch_charge": True})]
    assert any("not carried: resumed" in r["msg"] for r in events.recent())


async def test_home_while_the_carry_pause_is_being_sent_resumes_first(config, events):
    """The robot may have taken the pause before its reply is in."""
    sending = asyncio.Event()

    class SlowPause(FakeRobot):
        async def _raw(self, method, params):
            result = await super()._raw(method, params)
            if (method, params) == PAUSE:
                sending.set()
                await asyncio.Event().wait()  # the reply never comes
            return result

    robot = SlowPause([16, 1, 1, 4, 7])
    engine, _ = make_engine(carry_config(config, carry_out=True), events, robot)
    await engine.submit(JobRequest(rooms=["outer hall"]))
    await sending.wait()
    await engine.home()
    assert robot.sent[-2:] == [RESUME, ("setSwitchCharge", {"switch_charge": True})]


async def test_goto_during_a_carry_question_resumes_first(config, events):
    engine, robot, job = await _paused_for_a_carry(config, events)
    await engine.goto((300, 200))
    assert job.state == "stopped"
    assert robot.sent[-2:] == [RESUME, ("gotoPoint", {"switch": True, "point": [300, 200]})]


async def test_stop_during_a_carry_question_does_not_resume(config, events):
    engine, robot, job = await _paused_for_a_carry(config, events)
    await engine.stop()
    assert job.state == "stopped"
    assert RESUME not in robot.sent
    assert robot.sent[-1] == ("runCleanTask", STOP)


async def test_skip_does_not_resume(config, events):
    robot = FakeRobot([16, 1], map_data=make_map(real_vac_coor=IN_ROOM_6))
    engine, _ = make_engine(carry_config(config, carry_in=True), events, robot)
    job = await carry_in_job(engine, robot)
    await until(lambda: PAUSE in robot.sent)
    engine.answer(job.id, "skip")
    robot.statuses = [vac(16)]
    await engine.wait()
    assert job.state == "done", job.message
    assert RESUME not in robot.sent


async def test_job_failing_during_a_carry_question_resumes(config, events, monkeypatch):
    engine, robot, job = await _paused_for_a_carry(config, events)

    async def broken(_job):
        raise RobotError("gone")

    monkeypatch.setattr(engine, "_poll_track", broken)
    await engine.wait()
    assert job.state == "failed"
    assert robot.sent[-1] == RESUME


async def test_skip_whose_stop_fails_alerts(config, events):
    """The robot is left paused in an unfinished run: "job failed" alone doesn't say so."""
    robot = Flaky([16, 1])
    engine, _ = make_engine(carry_config(config, carry_in=True), events, robot)
    job = await carry_in_job(engine, robot)
    await until(lambda: PAUSE in robot.sent)
    robot.flaky["runCleanTask"] = 1
    engine.answer(job.id, "skip")
    await engine.wait()
    assert job.state == "failed"
    assert RESUME not in robot.sent
    [rec] = [r for r in events.recent() if r["code"] == "stop_failed"]
    assert rec["level"] == "alert"
    assert "paused" in rec["msg"]


async def test_home_again_while_the_resume_is_being_sent_waits_for_it(config, events):
    """A second cancel would end the resume the first one waits for, and Home would reach a paused robot."""
    sending, gate = asyncio.Event(), asyncio.Event()

    class SlowResume(FakeRobot):
        async def _raw(self, method, params):
            if (method, params) == RESUME:
                sending.set()
                await gate.wait()
            return await super()._raw(method, params)

    robot = SlowResume([16, 1, 1, 4, 7])
    engine, _ = make_engine(carry_config(config, carry_out=True), events, robot)
    await engine.submit(JobRequest(rooms=["outer hall"]))
    await until(lambda: PAUSE in robot.sent)
    first = asyncio.create_task(engine.home())
    await sending.wait()
    second = asyncio.create_task(engine.home())
    for _ in range(10):
        await asyncio.sleep(0)
    gate.set()
    await asyncio.gather(first, second)
    home = ("setSwitchCharge", {"switch_charge": True})
    assert robot.sent[-3:] == [RESUME, home, home]


async def test_failed_position_check_during_a_carry_question_does_not_resume(config, events):
    """The check sends a stop; a resume after it must not undo that."""
    config.carry_poll_interval = config.poll_interval  # the position check's timing, at the old pace
    robot = FakeRobot([16, 1], map_data=make_map(real_vac_coor=[250, 250, 0]))
    engine, _ = make_engine(carry_config(config, carry_in=True, carry_out=True), events, robot)
    job = await carry_in_job(engine, robot)
    await until(lambda: PAUSE in robot.sent)
    robot.statuses = [vac(4), vac(1)]  # the carry-out question; its pause doesn't show
    engine.answer(job.id, "done")
    await engine.wait()
    assert job.state == "failed"
    assert "thinks it is in" in job.message
    assert robot.sent[-1] == ("runCleanTask", STOP)
    assert robot.sent.count(RESUME) == 1  # the answer's, before the second question


async def test_home_after_being_carried_onto_the_base_does_not_resume(config, events):
    """A resume could take it off the base again."""
    engine, robot, job = await _paused_for_a_carry(config, events)
    robot.statuses = [vac(5), vac(5), vac(5)]
    await until(lambda: len(robot.statuses) == 1)  # seen there, and the question still open
    assert job.question is not None
    await engine.home()
    assert RESUME not in robot.sent
    assert robot.sent[-1] == ("setSwitchCharge", {"switch_charge": True})


async def test_run_over_on_the_base_with_a_question_open_does_not_resume(config, events):
    engine, robot, job = await _paused_for_a_carry(config, events)
    robot.statuses = [vac(16)]
    await engine.wait()
    assert job.state == "done", job.message
    assert RESUME not in robot.sent


async def test_resume_failing_when_the_job_ends_alerts_and_home_still_goes(config, events):
    class NoResume(FakeRobot):
        async def _raw(self, method, params):
            if method == "setRobotPause" and params == {"pause": False}:
                raise RobotError("no")
            return await super()._raw(method, params)

    robot = NoResume([16, 1, 1, 4, 7])
    engine, _ = make_engine(carry_config(config, carry_out=True), events, robot)
    job = await engine.submit(JobRequest(rooms=["outer hall"]))
    await until(lambda: PAUSE in robot.sent)
    await engine.home()
    assert job.state == "stopped"
    assert robot.sent[-1] == ("setSwitchCharge", {"switch_charge": True})
    assert [r["level"] for r in events.recent() if r["code"] == "resume_failed"] == ["alert"]


async def test_pause_failing_for_a_carry_warns_and_is_not_resumed(config, events):
    robot = FakeRobot([16, 1, 1, 4], fail={"setRobotPause": "-40210"})
    engine, _ = make_engine(carry_config(config, carry_out=True), events, robot)
    job = await engine.submit(JobRequest(rooms=["outer hall"]))
    await until(lambda: "pause_failed" in [r["code"] for r in events.recent()])
    engine.answer(job.id, "done")
    robot.statuses = [vac(4), vac(16)]
    await engine.wait()
    assert job.state == "done", job.message
    assert [r["level"] for r in events.recent() if r["code"] == "pause_failed"] == ["warn"]
    assert not {"resume", "resume_failed"} & {r["code"] for r in events.recent()}


async def test_resumed_by_hand_during_a_carry_question_is_not_resumed_again(config, events):
    engine, robot, job = await _paused_for_a_carry(config, events)
    await engine.resume()
    engine.answer(job.id, "done")
    robot.statuses = [vac(4), vac(16)]
    await engine.wait()
    assert job.state == "done", job.message
    assert robot.sent.count(RESUME) == 1


async def test_resumed_by_hand_during_a_carry_question_is_not_resumed_when_the_job_ends(config, events):
    engine, robot, job = await _paused_for_a_carry(config, events)
    await engine.resume()
    await engine.home()
    assert robot.sent.count(RESUME) == 1


async def test_paused_by_hand_during_a_carry_question_is_resumed_on_the_answer(config, events):
    """As the engine's own pause for the carry, when that is switched off or did not take."""
    config.pause_for_carry = False
    robot = FakeRobot([16, 1, 1, 4, 7])
    engine, _ = make_engine(carry_config(config, carry_out=True), events, robot)
    job = await engine.submit(JobRequest(rooms=["outer hall"]))
    await until(lambda: job.question is not None)
    await engine.pause()
    engine.answer(job.id, "done")
    await until(lambda: RESUME in robot.sent)
    robot.statuses = [vac(4), vac(16)]
    await engine.wait()
    assert job.state == "done", job.message
    assert robot.sent.count(RESUME) == 1


async def test_question_answered_while_a_pause_by_hand_is_being_sent(config, events):
    sending, gate = asyncio.Event(), asyncio.Event()

    class SlowPause(FakeRobot):
        async def _raw(self, method, params):
            if (method, params) == PAUSE:
                sending.set()
                await gate.wait()
            return await super()._raw(method, params)

    config.pause_for_carry = False
    robot = SlowPause([16, 1, 1, 4, 7])
    engine, _ = make_engine(carry_config(config, carry_out=True), events, robot)
    job = await engine.submit(JobRequest(rooms=["outer hall"]))
    await until(lambda: job.question is not None)
    pausing = asyncio.create_task(engine.pause())
    await sending.wait()
    engine.answer(job.id, "done")
    for _ in range(10):
        await asyncio.sleep(0)
    gate.set()
    await pausing
    await until(lambda: RESUME in robot.sent)
    assert robot.sent[-2:] == [PAUSE, RESUME]
    await engine.stop()


async def test_pause_by_hand_that_fails_is_not_resumed(config, events):
    config.pause_for_carry = False
    robot = FakeRobot([16, 1, 1, 4], fail={"setRobotPause": "-40210"})
    engine, _ = make_engine(carry_config(config, carry_out=True), events, robot)
    job = await engine.submit(JobRequest(rooms=["outer hall"]))
    await until(lambda: job.question is not None)
    with pytest.raises(RobotError):
        await engine.pause()
    robot.fail = {}
    await engine.home()
    assert RESUME not in robot.sent


async def test_paused_by_hand_without_a_carry_question_is_left_paused(config, events):
    robot = FakeRobot([16, 1, 1, 7, 7, 7])
    engine, _ = make_engine(config, events, robot)
    job = await engine.submit(JobRequest(rooms=["outer hall"], mode="vac"))
    await until(lambda: len(robot.statuses) <= 4)
    await engine.pause()
    await engine.home()
    assert job.state == "stopped"
    assert RESUME not in robot.sent


async def test_pause_and_resume_commands(config, events):
    robot = FakeRobot()
    engine, _ = make_engine(config, events, robot)
    await engine.pause()
    await engine.resume()
    assert robot.sent == [PAUSE, RESUME]


async def test_left_the_dock_room_on_the_way_home_is_paused_until_carried(config, events):
    """2026-10-01: going home from the kitchen (the base's room) it went out into the hall and on.

    Test map: kitchen x 0-500, room 6 x 500-1000, the base at (100, 100).
    """
    robot = FakeRobot([vac(4)])
    pts = [(1, 0), (200, 200)]
    robot.path = lambda: (7, pts)
    engine, _ = make_engine(config, events, robot)
    await engine.watch_step()  # going home, in the kitchen
    pts.append((600, 200))  # past the doorway, but within the margin
    await engine.watch_step()
    assert ("setRobotPause", {"pause": True}) not in robot.sent
    assert engine.watch_delay() == config.poll_interval  # going home in the base's room: watched closely
    pts.append((900, 200))  # well out of the kitchen: once could be a bad point
    await engine.watch_step()
    assert ("setRobotPause", {"pause": True}) not in robot.sent
    pts.append((950, 200))
    await engine.watch_step()
    assert robot.sent[-1] == ("setRobotPause", {"pause": True})
    alert = next(r for r in events.recent() if r["code"] == "left_dock_room")
    assert alert["level"] == "alert"
    assert "carry it to kjøkken" in alert["msg"]
    assert engine.watch_delay() == config.poll_interval  # not to miss the lift
    for s in (vac(7), vac(7, 4), vac(7)):  # paused, lifted, put down
        robot.statuses = [s]
        await engine.watch_step()
    assert robot.sent[-1] == ("setRobotPause", {"pause": False})
    assert "carried" in [r["code"] for r in events.recent()]
    assert engine.watch_delay() == config.watch_interval


async def test_base_on_a_room_border_takes_the_dock_room_from_the_config(config, events):
    """The map puts the base next to two rooms: `dock: true` in the room config says which one."""
    config.rooms["kjøkken"]["dock"] = True
    robot = FakeRobot([vac(4)])
    robot.map_data_reply = make_map(real_charge_coor=[500, 100, 0])
    pts = [(1, 0), (200, 200)]
    robot.path = lambda: (7, pts)
    engine, _ = make_engine(config, events, robot)
    for p in [None, (900, 200), (950, 200)]:
        if p:
            pts.append(p)
        await engine.watch_step()
    assert robot.sent[-1] == ("setRobotPause", {"pause": True})
    assert "dock_room_unknown" not in [r["code"] for r in events.recent()]


async def test_the_map_wins_over_dock_true_when_it_is_clear(config, events):
    """The base clearly in the kitchen: a `dock: true` on another room does not move it."""
    config.rooms[6]["dock"] = True
    robot = FakeRobot([vac(4)])
    pts = [(1, 0), (200, 200)]
    robot.path = lambda: (7, pts)
    engine, _ = make_engine(config, events, robot)
    for p in [None, (900, 200), (950, 200)]:
        if p:
            pts.append(p)
        await engine.watch_step()
    assert robot.sent[-1] == ("setRobotPause", {"pause": True})
    alert = next(r for r in events.recent() if r["code"] == "left_dock_room")
    assert "carry it to kjøkken" in alert["msg"]


async def test_more_than_one_dock_true_is_warned_about(config, events):
    config.rooms["kjøkken"]["dock"] = True
    config.rooms[6]["dock"] = True
    make_engine(config, events, FakeRobot([vac(6)]))
    warned = [r["msg"] for r in events.recent() if r["code"] == "config"]
    assert any("dock: true" in m and "kjøkken" in m for m in warned)


async def test_going_home_from_another_room_is_left_alone(config, events):
    robot = FakeRobot([vac(4)])
    pts = [(1, 0), (900, 200)]
    robot.path = lambda: (7, pts)
    engine, _ = make_engine(config, events, robot)
    await engine.watch_step()
    pts.append((950, 300))
    await engine.watch_step()
    assert not [m for m, _ in robot.sent if m == "setRobotPause"]


async def test_left_the_dock_room_on_the_way_home_during_a_job(config, events):
    statuses = [16, 1, 4, 4, 4, vac(7), vac(7, 4), vac(7), 4, 19, 16]
    robot = FakeRobot(statuses)
    track = [(200, 200), (250, 200), (900, 200), (900, 200), (900, 200), (150, 150), (100, 100)]
    calls = []

    def path():
        calls.extend([1] if robot.sent else [])  # not the look before the run
        return 7, [(1, 0), *track[: min(len(calls), len(track))]]

    robot.path = path
    engine, _ = make_engine(config, events, robot)
    await engine.run(JobRequest(rooms=["kitchen"], mode="vac"))
    pauses = [p for m, p in robot.sent if m == "setRobotPause"]
    assert pauses == [{"pause": True}, {"pause": False}]
    assert "left_dock_room" in [r["code"] for r in events.recent()]


async def test_left_the_dock_room_during_a_job_and_put_down_in_standby(config, events):
    """Held, it reads standby with err 4: the lifted question must not keep it from being sent home."""
    statuses = [16, 1, 4, 4, 4, vac(7), vac(0, 4), vac(0), 4, 19, 16]
    robot = FakeRobot(statuses)
    track = [(200, 200), (250, 200), (900, 200), (900, 200), (900, 200), (150, 150), (100, 100)]
    calls = []

    def path():
        calls.extend([1] if robot.sent else [])  # not the look before the run
        return 7, [(1, 0), *track[: min(len(calls), len(track))]]

    robot.path = path
    engine, _ = make_engine(config, events, robot)
    job = await engine.run(JobRequest(rooms=["kitchen"], mode="vac"))
    assert job.state == "done", job.message
    assert ("setSwitchCharge", {"switch_charge": True}) in robot.sent
    assert "carried" in [r["code"] for r in events.recent()]


async def test_points_before_the_robot_finds_itself_are_no_position(config, events):
    """After a sub-path marker the robot may count from (0, 0) until it relocates (mapimg.drop_lost)."""
    robot = FakeRobot([vac(4)])
    pts = [(1, 0), (200, 200)]
    robot.path = lambda: (7, pts)
    robot.map_data_reply = make_map(real_charge_coor=[900, 100, 0])
    engine, _ = make_engine(config, events, robot)
    pts[1:] = [(900, 200)]
    await engine.watch_step()  # going home, in room 6
    pts += [(1, 0), (20, 20), (60, 60)]  # counted from (0, 0): "in the kitchen"
    await engine.watch_step()
    assert not [m for m, _ in robot.sent if m == "setRobotPause"]


async def _paused_out_of_the_kitchen(config, events):
    robot = FakeRobot([vac(4)])
    pts = [(1, 0), (200, 200)]
    robot.path = lambda: (7, pts)
    engine, _ = make_engine(config, events, robot)
    for p in [None, (900, 200), (950, 200)]:
        if p:
            pts.append(p)
        await engine.watch_step()
    assert robot.sent[-1] == ("setRobotPause", {"pause": True})
    return engine, robot


async def test_put_down_in_standby_is_sent_home(config, events):
    engine, robot = await _paused_out_of_the_kitchen(config, events)
    for s in (vac(0, 4), vac(0)):  # lifted, put down: standby, which the watcher calls idle
        robot.statuses = [s]
        await engine.watch_step()
    assert robot.sent[-1] == ("setSwitchCharge", {"switch_charge": True})
    assert "carried" in [r["code"] for r in events.recent()]


async def test_carried_onto_the_base_is_not_resumed(config, events):
    engine, robot = await _paused_out_of_the_kitchen(config, events)
    for s in (vac(7, 4), vac(6), vac(6, 4), vac(6)):
        robot.statuses = [s]
        await engine.watch_step()
    assert robot.sent[-1] == ("setRobotPause", {"pause": True})
    assert engine.watch_delay() == config.watch_interval


async def test_home_while_waiting_for_the_carry_ends_the_wait(config, events):
    engine, robot = await _paused_out_of_the_kitchen(config, events)
    await engine.home()
    assert engine.watch_delay() == config.watch_interval
    for s in (vac(0, 4), vac(0)):
        robot.statuses = [s]
        await engine.watch_step()
    assert robot.sent[-1] == ("setSwitchCharge", {"switch_charge": True})  # ours, not a second one
    assert "carried" not in [r["code"] for r in events.recent()]


async def test_one_bad_point_out_of_the_kitchen_is_no_pause(config, events):
    robot = FakeRobot([vac(4)])
    pts = [(1, 0), (200, 200)]
    robot.path = lambda: (7, pts)
    engine, _ = make_engine(config, events, robot)
    for p in [None, (900, 200), (250, 200), (900, 200), (260, 200)]:
        if p:
            pts.append(p)
        await engine.watch_step()
    assert not [m for m, _ in robot.sent if m == "setRobotPause"]


async def test_a_bad_map_costs_the_check_not_the_watcher(config, events, monkeypatch):
    robot = FakeRobot([vac(4)])
    robot.path = (7, [(1, 0), (200, 200)])
    engine, _ = make_engine(config, events, robot)
    await engine.watch_step()

    calls, real = [], mapimg.rooms_near

    def broken(*a, **kw):  # the base's room is found; the robot's position then fails
        calls.append(1)
        if len(calls) > 1:
            raise ValueError("bad map")
        return real(*a, **kw)

    monkeypatch.setattr(mapimg, "rooms_near", broken)
    await engine.watch_step()  # no exception
    assert len(calls) > 1


async def test_base_room_unknown_is_said_once(config, events):
    robot = FakeRobot([vac(4)])
    robot.path = (7, [(1, 0), (200, 200)])
    robot.map_data_reply = make_map(real_charge_coor=[0, 0, 0])
    engine, _ = make_engine(config, events, robot)
    await engine.watch_step()
    await engine.watch_step()
    assert [r["code"] for r in events.recent()].count("dock_room_unknown") == 1


async def test_map_without_pixels_is_an_error_and_not_kept(config, events):
    robot = FakeRobot()
    robot.map_data_reply = {k: v for k, v in make_map().items() if k != "map_data"}
    engine, _ = make_engine(config, events, robot)
    with pytest.raises(RobotError, match="finding its place"):
        await engine.goto((300, 200))
    with pytest.raises(RobotError, match="finding its place"):
        await engine.map_png()
    robot.map_data_reply = make_map()
    assert (await engine.map_png()).startswith(b"\x89PNG")


async def test_going_to_a_point_while_cleaning_counts_as_cleaning(config, events):
    """2026-12-19: through a whole vacuum run the robot said "going to a point" (11), never cleaning (1).

    The job failed at the start timeout, and the mop run was never sent.
    """
    robot = FakeRobot([16, *[11] * 20, 4, 19, 16, *A_RUN])
    robot.clean_info_reply = {"clean_percent": 100}
    engine, _ = make_engine(config, events, robot)
    job = await engine.run(JobRequest(rooms=["kitchen", "outer hall"], mode="vac_then_mop"))
    assert job.state == "done", job.message
    sends = [p for m, p in robot.sent if m == "runCleanTask"]
    assert [{a["clean_type"] for a in p["area_list"]} for p in sends] == [{2}, {1}]  # vacuum, then mop
    assert "goto_as_cleaning" in [r["code"] for r in events.recent()]


async def test_going_to_a_point_after_a_guide_is_not_cleaning(config, events):
    """The guide is done once it sends the robot home; an 11 still read after that is its last goto."""
    config.home_route = ["outer hall", "kitchen"]
    robot = FakeRobot([*LOST_ON_THE_WAY_HOME[:-3], 11, *LOST_ON_THE_WAY_HOME[-3:]])
    engine, _ = make_engine(config, events, robot)
    await engine.run(JobRequest(rooms=["outer hall"], mode="vac"))
    assert "setSwitchCharge" in [m for m, _ in robot.sent]
    assert "goto_as_cleaning" not in [r["code"] for r in events.recent()]
