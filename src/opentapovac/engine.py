"""Runs jobs: the only thing that talks to the robot.

The daemon is "engine + web + HTTP API"; the standalone CLI runs an engine
in-process.  Nothing here imports the web or CLI code or assumes it owns the
event loop, so a Home Assistant integration could wrap it (docs/design.md §10).
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from . import coverage, mapimg
from .codes import error_text, status_text
from .config import Config
from .coverage import Area, History, room_areas
from .events import EventLog
from .maps import MapBook, RobotMap
from .monitor import (
    AT_BASE,
    CLEANING,
    GOING_HOME,
    GOING_TO_POINT,
    STANDING,
    Ask,
    HomeGuide,
    IdleWatch,
    Monitor,
    MonitorParams,
    Observation,
)
from .payloads import HOME, PAUSE, RESUME, STOP, goto_payload, lock_payload, map_payload, run_payload
from .plan import JobRequest, PlanError, Run, plan
from .robot import Robot, RobotError
from .robotclock import RobotClock
from .rooms import Room, RoomError, RoomTable
from .tracks import KINDS, CleanRecords, Track, describe_record

__all__ = ["AnswerError", "Engine", "Job", "JobRequest", "PlanError"]

_LOGGER = logging.getLogger(__name__)

#: resumed after a carry, but still paused or in standby this long: the resume didn't take
RESUME_CHECK = 60
#: the questions the engine pauses the robot for
CARRY_ASKS = ("carry_in", "carry_out")

#: guiding the robot home more often than this in a day: something else is wrong, ask a human
GUIDES_PER_DAY = 3

#: going home, this far (mm) from any of the base's room counts as having left it
LEFT_DOCK_ROOM = 300
#: a robot leaving the base within this many watch intervals of a command from here was sent by it
COMMAND_GRACE = 3
#: how far back the map shows tracks, seconds
MAP_MAX_AGE = 12 * 3600.0

#: the kinds of pass a mode's run makes, as the track tells them apart
PASSES = {"vac": ("vac",), "mop": ("mop",), "vac_and_mop": ("mop",), "vac_then_mop": ("vac", "mop")}


class JobFailed(Exception):
    pass


class AnswerError(ValueError):
    """An answer to a question that isn't asked, or a choice that isn't offered."""


@dataclass
class Job:
    request: JobRequest
    runs: list[Run]
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    state: str = "queued"  # queued, running, waiting (for a human), done, failed, stopped
    message: str = ""
    step: int = 0
    created: str = field(default_factory=lambda: datetime.now(UTC).isoformat(timespec="seconds"))
    finished: str | None = None
    question: Ask | None = None
    warnings: list[str] = field(default_factory=list)
    #: who submitted it (web: user, address, browser)
    by: str | None = None
    #: the map its rooms are on; None until the robot has listed its maps
    map_id: int | None = None
    #: the robot was started by hand once it had been carried, as seen here: that run is the whole job
    own_start: Observation | None = None
    #: `no_idle_wait` still holds: only for the wait before its first send (after a carry, say), and not once it
    #: was queued (nobody may be there then)
    skip_idle_wait: bool = False
    _answer: asyncio.Future | None = field(default=None, repr=False)

    @property
    def active(self) -> bool:
        return self.state in ("queued", "running", "waiting")

    def describe(self) -> str:
        return " | ".join(run.describe() for run in self.runs)

    def to_dict(self) -> dict[str, Any]:
        q = self.question
        return {
            "id": self.id,
            "state": self.state,
            "message": self.message,
            "step": self.step,
            "steps": len(self.runs),
            "description": self.describe(),
            "rooms": [[r.id for r in run.rooms] for run in self.runs],
            "question": {"code": q.code, "text": q.text, "choices": q.choices} if q else None,
            "warnings": self.warnings,
            "created": self.created,
            "finished": self.finished,
            "by": self.by,
            "map": self.map_id,
        }


class CarryWatch:
    """Whether a robot seen cleaning was started where it was carried to, rather than from the base.

    It was if it stood still or was lifted off the base before, or if contact was lost meanwhile: the coverage
    may be poor where it is put down.  Seen on the base again, all that is forgotten.
    """

    def __init__(self, off_base: bool):
        self.off_base = off_base

    def started(self, o: Observation | None) -> bool:
        if o is None or 4 in o.errors or o.status in STANDING:
            self.off_base = True
        elif o.status in AT_BASE:
            self.off_base = False
        return o is not None and o.status == CLEANING and self.off_base


class Engine:
    def __init__(
        self,
        robot: Robot,
        config: Config,
        events: EventLog,
        *,
        rooms: RoomTable | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self.robot, self.config, self.events = robot, config, events
        self.book = MapBook.load(config.maps_cache, config)
        if rooms is not None:
            self.book.unplaced = rooms
        #: the current map when the robot was last asked; it can be changed in the app
        self.map_id: int | None = None
        #: known maps that were not in the robot's last list
        self._missing: set[int] = set()
        self.clock, self.sleep = clock, sleep
        self.job: Job | None = None
        self.jobs: dict[str, Job] = {}
        #: jobs waiting for the current one; the next starts only when it is done (not stopped or failed)
        self.queue: list[Job] = []
        self._task: asyncio.Task | None = None
        #: the robot's maps by id, fetched once and on refresh; the tracks are drawn on them per request
        self._map_data: dict[int, dict[str, Any]] = {}
        self.records = CleanRecords(config.clean_records_file)
        self.coverage = History(config.coverage_file)
        #: the last run's first send (Unix time), and how far it got by the robot's own percentage
        self._run_since = 0.0
        self._run_percent: int | None = None
        #: a human cut the last run short ("skip", "room done"); its own track points can't be told from older ones
        self._run_cut = self._run_blind = False
        #: the last look at the track failed: it may lack points
        self._track_behind = False
        #: the track of the last job or app run, being recorded
        self.track: Track | None = self._last_track()
        self._track_failed = False
        #: the watcher follows the robot outside jobs
        self._watching = False
        #: the robot may be on a map without a base, left there by a job or before this engine started:
        #: on the base, the map is switched back; the failure to is said once
        self._away, self._away_told = True, False
        #: what the map alone doesn't tell, kept over a restart.  `_ran`: it has cleaned on the current map,
        #: which has no base; once it stands still, the map is switched back, before it is carried down, as it
        #: finds the base by its own home button only on the right map.  `_upstairs`: it is still where that
        #: was, whatever the map, until seen on the base
        self._ran, self._upstairs = self._load_floor()
        #: since when the watcher has seen it stand still without an error
        self._still_since: float | None = None
        #: the status at the watcher's last look outside jobs; when a command was last sent from here
        self._watch_status: int | None = None
        self._commanded_at: float | None = None
        #: going home in the base's room ("armed"), seen out of it once ("out"),
        #: or paused out of it until carried ("paused", "lifted")
        self._homing: str | None = None
        self._dock_room_warned = False
        #: paused by the job being followed, for a carry, and not resumed yet
        self._carry_paused = False
        self._submit_lock = asyncio.Lock()
        #: the stop on its way to the robot, which later stops wait for
        self._stopping: asyncio.Future | None = None
        self.params = MonitorParams(
            config.start_timeout, config.settle, config.gave_up_after, config.verify_after, config.stall_after
        )
        #: the map, for naming the room the robot is in; loaded once per job or app run
        self._map: dict[str, Any] | None = None
        #: guiding the robot home by the home route: once until it is seen at the base, a few times a day
        self._guide: HomeGuide | None = None
        self._goto_as_cleaning = False  # see `_observe`
        self._guided = False
        self._guide_times: list[float] = []
        self._route_warned: set[str] = set()
        self._check_routes()

    # --- planning ---

    @property
    def rooms(self) -> RoomTable:
        """The rooms of the current map, or of the one with the base while that isn't known."""
        m = self.book.get(self.map_id) or self.book.home
        return self._table(m)

    def _table(self, m: RobotMap | None) -> RoomTable:
        """A map's rooms; for the one with the base, those of the old cache until they have been read."""
        if m is None or (m.has_base and not len(m.rooms)):
            return self.book.unplaced or (m.rooms if m else RoomTable([], {}))
        return m.rooms

    def rooms_known(self) -> bool:
        """The robot has listed its maps, and the rooms of every one have been read."""
        return self.map_id is not None and not self.book.old_cache and all(len(m.rooms) for m in self.book)

    def _note_maps(self, info: dict[str, Any]) -> None:
        """Take over what the robot says about its maps (`getMapInfo`)."""
        self.book.note(info)
        for problem in self.book.problems():
            if problem not in self._route_warned:
                self._route_warned.add(problem)
                self._emit("warn", problem, "config")
        self._note_current(info.get("current_map_id"))

    def _note_current(self, map_id: int | None) -> None:
        if map_id != self.map_id:
            if self.map_id is not None:  # else just started
                self._set_floor(ran=False)
            self.map_id, self._map = map_id, None
            # read while another map was the current one, it lacks the base's position (2026-12-16)
            self._map_data.pop(self.map_id, None)

    async def _read_maps(self) -> dict[str, Any]:
        info = await self.robot.map_info()
        listed = {m.get("map_id") for m in info.get("map_list") or []}
        missing = {m.id for m in self.book} - listed
        if missing or (len(self.book) and info.get("current_map_id") not in listed):
            # put down after a lift, it lists fewer until it has found itself (2026-12-16): keep what is known,
            # until it says that it isn't relocating, and the same maps were missing the last time too
            try:
                settled = not (await self.robot.clean_status()).get("is_relocating")
            except RobotError:
                settled = False
            gone, self._missing = settled and missing <= self._missing, missing if settled else set()
            if not gone:
                if self.book.get(info.get("current_map_id")) is not None:
                    self._note_current(info["current_map_id"])
                return info
        self._missing = set()
        self._note_maps(info)
        return info

    def _load_floor(self) -> tuple[bool, bool]:
        try:
            d = json.loads(self.config.floor_file.read_text())
            return bool(d["ran"]), bool(d["upstairs"])
        except (OSError, ValueError, KeyError, TypeError):
            return False, False

    def _set_floor(self, ran: bool | None = None, upstairs: bool | None = None) -> None:
        new = (self._ran if ran is None else ran, self._upstairs if upstairs is None else upstairs)
        if new == (self._ran, self._upstairs):
            return
        self._ran, self._upstairs = new
        try:
            self.config.floor_file.parent.mkdir(parents=True, exist_ok=True)
            self.config.floor_file.write_text(json.dumps({"ran": self._ran, "upstairs": self._upstairs}))
        except OSError as e:
            _LOGGER.warning("could not save %s: %s", self.config.floor_file, e)

    def _note_floor(self, status: int | None) -> None:
        """What a look at the robot says about where it is."""
        if status in AT_BASE:
            self._set_floor(ran=False, upstairs=False)
        elif status == CLEANING and not self._has_base():
            self._set_floor(ran=True, upstairs=True)

    def _has_base(self) -> bool:
        m = self.book.get(self.map_id)
        return m is None or m.has_base

    def _job_map(self, req: JobRequest) -> RobotMap | None:
        """The map a request is for; None: the one with the base, not known yet."""
        if req.map is None:
            return self.book.home
        m = self.book.find(req.map)
        if m is None:
            known = ", ".join(m.label for m in self.book)
            raise PlanError(f"the robot has no map {req.map!r} (known: {known or 'none'})")
        return m

    def plan(self, req: JobRequest, warnings: list[str] | None = None) -> list[Run]:
        m = self._job_map(req)
        if m is None:
            return plan(req, self.rooms, self.config, warnings)
        if not m.has_base and (req.mode or m.config.defaults.mode) == "vac_then_mop" and not req.force:
            raise PlanError(f"{m.label} has no base to fit the mop at between vacuuming and mopping (force to try)")
        return plan(req, self._table(m), m.config, warnings, m.has_base)

    def _last_track(self) -> Track | None:
        files = sorted(self.config.tracks_dir.glob("*.json"), key=lambda f: f.stat().st_mtime)
        for f in reversed(files):
            try:
                return Track.load(f)
            except (OSError, ValueError, KeyError):
                continue
        return None

    # --- jobs ---

    @property
    def busy(self) -> bool:
        return self.job is not None and self.job.active

    async def submit(self, req: JobRequest, by: str | None = None) -> Job:
        """Plan a job and start it in the background, or queue it behind the current one.  Raises PlanError.

        `by`: who sent it, for the log.
        """
        async with self._submit_lock:  # the room refresh awaits; two submits must not both start
            # ask the robot only if need be: a Stop meanwhile would not find this job
            m = self.book.home if req.map is None else self.book.find(req.map)
            if (m is None and req.map is not None) or not len(self._table(m)):
                await self.refresh_rooms()
            elif self.book.old_cache:
                with contextlib.suppress(RobotError):  # then by what is known
                    await self.refresh_rooms()
            warnings: list[str] = []
            job = Job(req, self.plan(req, warnings), warnings=warnings, by=by)
            if (m := self._job_map(req)) is not None:
                job.map_id = m.id
            self.jobs[job.id] = job
            if self.busy:
                self.queue.append(job)
                self._emit(
                    "info", f"job {job.id} queued: {job.describe()} ({len(self.queue)} waiting)", "queued", job, by
                )
                if req.no_idle_wait:
                    msg = "no-idle-wait does not apply to a queued job: it waits for the robot to be idle"
                    self._emit("warn", msg, "no_idle_wait_dropped", job, by)
            else:
                job.skip_idle_wait = req.no_idle_wait
                self._start(job)
            return job

    def _start(self, job: Job) -> None:
        self.job = job
        self._task = asyncio.create_task(self._run(job))

    def _next_job(self, ended: Job) -> None:
        """After a job: the next in the queue if it ended done, else drop the queue (a human stepped in)."""
        if not self.queue:
            return
        if ended.state != "done":
            n = len(self.queue)
            for j in self.queue:
                j.state, j.message = "stopped", f"not started: job {ended.id} {ended.state}"
                j.finished = datetime.now(UTC).isoformat(timespec="seconds")
            self.queue.clear()
            self._emit("warn", f"queue dropped ({n} waiting): job {ended.id} {ended.state}", "queue_dropped", ended)
            return
        self._start(self.queue.pop(0))

    async def wait(self) -> Job | None:
        """Until the current job, and the queue after it, has ended."""
        while self._task is not None:
            task = self._task
            await asyncio.wait([task])  # not shield(): that raises for a job cancelled before it got going
            if self._task is task:
                break
        return self.job

    async def run(self, req: JobRequest) -> Job:
        """Standalone: submit and block until the job ends."""
        job = await self.submit(req)
        await self.wait()
        return job

    def _emit(
        self, level: str, msg: str, code: str | None = None, job: Job | None = None, by: str | None = None
    ) -> None:
        self.events.emit(level, msg, job=job.id if job else None, code=code, by=by)

    async def _run(self, job: Job) -> None:
        job.state = "running"
        self._commanded_at = self.clock()
        self._emit("info", f"job {job.id}: {job.describe()}", "job", job, job.by)
        for w in job.warnings:
            self._emit("warn", w, "plan_warning", job)
        try:
            await self._preflight(job)
            self._map = None
            cut = False
            for i, run in enumerate(job.runs):
                job.step = i + 1
                missed, ended = await self._run_once(job, run)
                cut |= not ended
                if job.own_start:
                    break
                more = i + 1 < len(job.runs)
                if not ended and more:
                    ended = await self._wait_finished(job)
                redo, tried, redone = self._redo_run(run, missed), False, False
                if redo is not None and ended:
                    tried = True
                    redone = await self._may_redo(job, redo, missed)
                if redone:
                    job.message = ""
                    _, ended = await self._run_once(job, redo, again=True)  # once: what it misses now is only reported
                    cut |= not ended
                    if job.own_start:
                        break
                    if not ended and more:
                        ended = await self._wait_finished(job)
                if ended and not self._run_cut:
                    cut |= not await self._check_rooms(job, run, tried, redone, more)
                    if job.own_start:
                        break
                elif not ended and self._has_base():
                    self._emit("info", "no record of a finished run: the rooms are not checked", "rooms_unchecked", job)
            if not self._has_base() and not self.queue:
                here = self.book.get(self.map_id)
                if await self._switch_to_home_map(job) or self.book.home is None:  # None: nothing to switch to
                    self._say_carry_home(job, here if cut else None)
                else:
                    msg = "done here, but the map is not switched back yet: don't carry the robot down before it is"
                    self._emit("alert", msg, "carry_wait", job)
                    self._still_since = self.clock() - self.config.settle  # the watcher tries again at once
            job.state = "done"
            self._emit("info", f"job {job.id} done", "job_done", job)
        except asyncio.CancelledError:
            job.state = "stopped"
            self._emit("warn", f"job {job.id} stopped", "job_stopped", job)
        except (RobotError, JobFailed) as e:
            job.state, job.message = "failed", str(e)
            self._emit("error", f"job {job.id} failed: {e}", "job_failed", job)
        except Exception as e:  # a bug; the job must still end, or it stays "running" forever
            _LOGGER.debug("job %s", job.id, exc_info=True)
            job.state, job.message = "failed", f"{type(e).__name__}: {e}"
            self._emit("error", f"job {job.id} failed: {job.message}", "job_failed", job)
        finally:
            job.question = job._answer = None
            job.finished = datetime.now(UTC).isoformat(timespec="seconds")
            # the robot may still be busy (mop wash, a stuck run): the watcher follows it from here, but not
            # into the track of the job before, if this one never got to send its run
            if self.track is not None and self.track.path == self.config.tracks_dir / f"{job.id}.json":
                self._watching = True
            self._away |= not self._has_base()
            self._next_job(job)

    async def _run_once(self, job: Job, run: Run, again: bool = False) -> tuple[list[str], bool]:
        """Send a run and follow it to the end.

        What the robot left undone (`Monitor.missed`), and whether its task
        really ended: a new clean record.  A charge mid-run held longer than
        `settle` looks like the end to the monitor, but leaves no record.
        """
        while True:
            carried = await self._change_floor(job)
            if job.own_start:
                break
            status = await self._wait_idle(job, own_start=carried, lifted_ok=job.skip_idle_wait)
            if job.own_start or job.map_id is None or self._has_base() or status not in AT_BASE:
                break  # else carried back down: asked again
        job.skip_idle_wait = False
        await self._read_maps_patiently(job)  # the wait may have been long, and the map can be switched in the app
        if job.map_id is not None and self.map_id != job.map_id:
            raise JobFailed("the robot's map was switched meanwhile: its rooms are not the ones of this job")
        if self._map is None:
            await self._load_map()
        path = self.config.tracks_dir / f"{job.id}.json"
        self._run_cut = False
        if not again:
            self._run_blind = False
        if self.track is None or self.track.path != path:  # from its first send: before it, the last one's tail
            self.track, self._track_failed = Track(path, map_id=self.map_id), False
            if not job.own_start:  # if it never gets the run, its button may start it yet, on this map
                self._set_floor(ran=False)
                try:
                    await self.track.note_old(self.robot)
                except Exception as e:  # noqa: BLE001 — as in _poll_track
                    _LOGGER.debug("the track from before: %s", e)
                    self._run_blind = True
        else:
            await self._poll_track(job)  # the tail of the run before
        if not again:
            self._run_since = time.time()
        if job.own_start:
            msg = "started by itself (its button?): taken for this job's run, with the robot's own settings"
            self._emit("warn", msg, "own_start", job)
        else:
            await self._send(job, run, again)
        missed = await self._follow(job, run)
        await self._poll_track(job)
        ended = bool(await self._fetch_records(job))
        if not ended and not self._has_base():  # standing still is all that says it is over
            await self.sleep(self.config.poll_interval)
            ended = bool(await self._fetch_records(job))
            if not ended:
                job.message = "the robot stands still, but has no record of a finished run: it may have stopped early"
                self._emit("alert", job.message, "no_record", job)
        return missed, ended

    async def _wait_finished(self, job: Job) -> bool:
        """After a run that left no record, with another to come: on the base it may only be recharging, and go on.

        Whether it has finished since: it has a record, or a human didn't say to go on without.  Not waited for
        when it calls itself done or a human ended it, or without a base.  The question comes after it has neither
        cleaned nor headed home for `idle_timeout`."""
        if not self._has_base() or self._run_percent == 100 or self._run_cut:
            return False
        at = f" at {self._run_percent} %" if self._run_percent is not None else ""
        msg = f"it stopped{at} without a record of a finished run: recharging?  Waiting for it to go on"
        self._emit("warn", msg, "recharging", job)
        since, errors = self.clock(), set()
        try:
            while True:
                await self.sleep(self.config.poll_interval)
                if job._answer is not None and job._answer.done():
                    return False
                try:
                    o = await self._observe(probe=True)
                except RobotError:
                    continue
                if o.percent is not None:
                    self._run_percent = o.percent
                await self._poll_track(job)
                for e in set(o.errors) - errors:
                    self._emit("alert", error_text(e), "error", job)
                errors = set(o.errors)
                if o.status in (CLEANING, GOING_HOME):
                    since = self.clock()
                elif await self._fetch_records(job):
                    return True
                if job.question is None and self.clock() - since > self.config.idle_timeout:
                    text = "the run before the next one is not finished; waiting for the robot, or go on without"
                    self._pose(job, Ask("recharging", text, ["go on"]))
        finally:
            if job.question is not None:
                self._unpose(job)

    async def _room_areas(self, kind: str) -> dict[int, Area] | None:
        """What the last run covered of each room with a "vac" or "mop" pass; None if that can't be told."""
        if self._map is None or self.track is None or self._track_behind or self._run_blind:
            return None
        try:
            dock = mapimg.dock_position(self._map)
            if not self.track.lines(self._run_since, {"vac", "mop"}, own=True, dock=dock):
                return None
            lines = self.track.lines(self._run_since, {kind}, own=True, dock=dock)
            return await asyncio.to_thread(room_areas, self._map, lines, kind)
        except Exception:  # noqa: BLE001 — bookkeeping on reverse-engineered replies must not end a job
            _LOGGER.debug("coverage", exc_info=True)
            return None

    async def _check_rooms(self, job: Job, run: Run, tried: bool, redone: bool, more: bool) -> bool:
        """After a run: send the robot back, once, for rooms it missed, and say what it covered of each.

        `redone`: it was sent again already; `tried`: or that was declined.  `more`: another run follows.
        Not sent back to rooms it is carried to, nor to vacuum after the mopping.  The percentage alone
        doesn't tell: it said 100 % with rooms left out (2026-12-16).  False if the second try was not finished.
        """
        for kind in ("vac", "mop"):
            items = [(r, s) for r, s in run.items if kind in PASSES[s.mode]]
            if not items:
                continue
            areas = await self._room_areas(kind)
            if areas is None:
                self._emit("info", "no track to tell what was covered of each room", "rooms_unchecked", job)
                return True
            if kind == "mop" and any(s.mode == "vac_then_mop" for _, s in items):
                if not self.track.lines(self._run_since, {"mop"}, own=True, dock=mapimg.dock_position(self._map)):
                    continue  # the monitor sees to it: it knows whether the mop was read all along
            missed = [(r, s) for r, s in items if r.id in areas and areas[r.id].share < self.config.missed_below]
            back = [(r, dataclasses.replace(s, mode="mop") if s.mode == "vac_then_mop" else s) for r, s in missed]
            late = kind == "vac" and any(s.mode == "vac_then_mop" for _, s in missed)
            if back and self.config.redo_missed and not (tried or late or run.carry_in or run.carry_out):
                again, tried = Run(back), True
                # below 100 % somebody most likely stopped it, in the app or by its button: ask
                if await self._may_redo(job, again, ["rooms"] if self._run_percent == 100 else ["unfinished"]):
                    redone = True
                    if not await self._second_try(job, again, more):
                        self._emit("info", "the second try left no record of a finished run", "rooms_unchecked", job)
                        return False
                    if job.own_start:
                        return True
                    areas = await self._room_areas(kind) or areas
            self._say_areas(job, kind, [r for r, _ in items], areas, redone)

        return True

    async def _second_try(self, job: Job, run: Run, more: bool) -> bool:
        """Send `run`, for missed rooms, and follow it.  Failing, it costs the job no more than these rooms,
        unless the robot is left standing off the base.  Whether it finished or failed, not just stopped."""
        try:
            _, ended = await self._run_once(job, run, again=True)
        except (RobotError, JobFailed) as e:
            if (await self.robot.vac_status()).get("status") not in AT_BASE:
                raise
            self._emit("alert", f"the second try failed: {e} — going on without", "second_try_failed", job)
            return True
        if not ended and more and not job.own_start:
            ended = await self._wait_finished(job)
        return ended or job.own_start is not None

    def _say_areas(self, job: Job, kind: str, rooms: list[Room], areas: dict[int, Area], redone: bool) -> None:
        done = {"vac": "vacuumed", "mop": "mopped"}[kind]
        told = []
        for r in rooms:
            if (a := areas.get(r.id)) is None:
                continue
            usual = self.coverage.usual(self.map_id, r.id, kind)
            if a.share < self.config.missed_below:
                msg = f"{r.label} not {done}: {a.covered:.1f} of {a.total:.1f} m²"
                msg += ", though it was sent back" if redone else ""
                self._emit("alert", msg + " — is a door shut, or the doorstep too high?", "room_missed", job)
                told.append(msg)
                continue
            with contextlib.suppress(OSError):
                self.coverage.add(self.map_id, r.id, kind, a.share)
            if usual is not None:
                low, than = a.share < usual * self.config.blocked_below, f"usually {usual * a.total:.1f}"
            else:
                low, than = a.share < self.config.blocked_below_map, "no usual figure yet"
            msg = f"{a.covered:.1f} of {a.total:.1f} m² {done} ({than})"
            if low:
                self._emit("alert", f"{r.label}: only {msg} — is something in the way?", "room_blocked", job)
                told.append(f"{r.label}: only {msg}")
            else:
                self._emit("info", f"{r.label}: {msg}", "room_done", job)
        asked = {r.id for r in rooms}
        for rid, a in areas.items():
            if rid not in asked and a.covered >= coverage.MIN_AREA and a.share >= self.config.missed_below:
                msg = f"{self.rooms.label_of(rid)}: {a.covered:.1f} m² {done}, though not asked for"
                self._emit("warn", msg, "room_unasked", job)
        if told:
            job.message = "; ".join(filter(None, [job.message, *told]))

    async def _read_maps_patiently(self, job: Job) -> None:
        """`_read_maps`, for up to `start_timeout`: contact may be poor where the robot was put down."""
        deadline = self.clock() + self.config.start_timeout
        while True:
            try:
                await self._read_maps()
                return
            except RobotError as e:
                if self.clock() > deadline:
                    raise
                self._emit("warn", f"could not read the maps: {e}", "poll_failed", job)
            await self.sleep(self.config.poll_interval)

    def _redo_run(self, run: Run, missed: list[str]) -> Run | None:
        """The run again: all of it if unfinished, the rooms to be mopped as mop only if the mop pass was missed."""
        if not self.config.redo_missed or not missed:
            return None
        if "unfinished" in missed:
            return run
        items = [(r, dataclasses.replace(s, mode="mop")) for r, s in run.items if s.mode != "vac"]
        return dataclasses.replace(run, items=items) if items else None

    async def _may_redo(self, job: Job, redo: Run, missed: list[str]) -> bool:
        """Battery and water allowing; an unfinished run only if a human says so.

        The robot ends a run unfinished when a human carried it to the dock,
        too (2026-09-26), so that is asked, not assumed.
        """
        why = None
        try:
            pct = (await self.robot.battery()).get("battery_percentage")
            if pct is not None and pct < 30:
                why = f"battery at {pct} %"
            elif (
                any(s.mode != "vac" for _, s in redo.items) and (await self.robot.base_status()).get("clean_water") == 1
            ):
                why = "the clean water tank in the base is empty"
        except RobotError as e:
            why = f"could not read battery/base: {e}"
        if why:
            self._emit("alert", f"not sending {redo.describe()} again: {why}", "redo_skipped", job)
            return False
        if "unfinished" in missed:
            q = Ask("redo", f"the run may be unfinished: send {redo.describe()} again?", ["again", "no"])
            if await self._ask_and_wait(job, q) != "again":
                return False
        self._emit("warn", f"the robot left something undone: sending {redo.describe()} again", "redo", job)
        return True

    async def _ask_and_wait(self, job: Job, q: Ask) -> str | None:
        """Pose `q` and wait for the answer, at most `human_wait_timeout`; None without one."""
        self._pose(job, q)
        deadline = self.clock() + self.config.human_wait_timeout
        fut = job._answer
        try:
            while fut is not None and not fut.done():
                if self.clock() > deadline:
                    self._emit("warn", f"nobody answered: {q.text}", "ask_timeout", job)
                    return None
                await self.sleep(self.config.poll_interval)
            return fut.result() if fut is not None else None
        finally:
            self._unpose(job)

    # --- out of the base's room on the way home ---

    def _dock_room(self) -> Room | None:
        """The room the base stands in: the one room the map puts next to the base, if the room table has it;
        else the first room with `dock: true` in the config (the flag is not per map), else None."""
        configured = next((r for r in self.rooms if r.dock), None)
        xy = ((self._map or {}).get("real_charge_coor") or [0, 0])[:2]
        if not any(xy):
            return configured
        try:
            near = mapimg.rooms_near(self._map, xy, 100)
        except Exception:  # noqa: BLE001 — as in _room_ids_now
            return configured
        rid = next(iter(near)) if len(near) == 1 else None
        return next((r for r in self.rooms if r.id == rid), configured)

    def _rooms_at(self, xy: tuple[int, int], radius: float) -> set[int] | None:
        try:
            return mapimg.rooms_near(self._map, xy, radius)
        except Exception:  # noqa: BLE001 — a bad map costs the check, not the run
            return None

    async def _homing_step(self, o: Observation, job: Job | None) -> None:
        """Going home from the base's room, and out of it: pause it and ask for a carry back.

        The base is in that room, so the way home never leaves it
        (2026-10-01: from the kitchen into the hall and on, then lost, the base
        1 m away).  Out: no pixel of the room within `LEFT_DOCK_ROOM` mm, on
        two looks in a row (one point can be a bad one).  Lifted and put down,
        it is sent on home (resumed, or from standby sent home); carried onto
        the base, it is left be.
        """
        if self._homing in ("paused", "lifted"):
            if o.status in AT_BASE or o.status == CLEANING:  # carried onto the base, or sent on
                self._homing = None
            elif 4 in o.errors:
                self._homing = "lifted"
            elif self._homing == "lifted":
                self._homing = None
                cmd, payload = ("setSwitchCharge", HOME) if o.status == 0 else ("setRobotPause", RESUME)
                try:
                    await self.robot.send(cmd, payload)
                    self._emit("info", "carried: sent on home", "carried", job)
                except RobotError as e:
                    msg = f"carried, but it did not take the command to go on home: {e}"
                    self._emit("alert", msg, "resume_failed", job)
            return
        if not self._has_base() or o.status != GOING_HOME or (self._guide is not None and not self._guide.done):
            self._homing = None
            return
        if self._map is None:
            return
        dock = self._dock_room()
        if dock is None:
            if not self._dock_room_warned:
                self._dock_room_warned = True
                msg = "the map doesn't place the base in one room: not watching for it leaving it on the way home"
                self._emit("warn", msg, "dock_room_unknown", job)
            return
        pts = self.track.segments[-1]["points"] if self.track and self.track.segments else []
        xy = mapimg.position(pts)
        here = self._rooms_at(xy, 100) if xy else None
        if here is None:
            return
        if dock.id in here:
            self._homing = "armed"
            return
        near = self._rooms_at(xy, LEFT_DOCK_ROOM)
        if self._homing not in ("armed", "out") or near is None or dock.id in near:
            return
        if self._homing == "armed":
            self._homing = "out"
            return
        try:
            await self.robot.send("setRobotPause", PAUSE)
        except RobotError as e:
            self._homing = None
            msg = f"on its way home it left {dock.label}, and did not take the pause: {e}"
            self._emit("alert", msg, "left_dock_room", job)
            return
        self._homing = "paused"
        msg = f"on its way home it left {dock.label}, where the base is: paused — carry it to {dock.label}"
        self._emit("alert", msg + "; it goes on home once put down", "left_dock_room", job)

    # --- lost on the way home ---

    def _room_ids_now(self) -> set[int]:
        """The rooms at the last track point, if there is a track and a map."""
        if not (self._map and self.track and self.track.segments and self.track.segments[-1]["points"]):
            return set()
        try:
            return mapimg.rooms_near(self._map, self.track.segments[-1]["points"][-1], 100)
        except Exception:  # noqa: BLE001 — a bad map costs the room name, not the run
            return set()

    def _floor_spot(self, md: dict[str, Any], r: Room) -> tuple[int, int]:
        """Where to send the robot in room `r`: a floor spot outside the no-go zones; PlanError if none."""
        if r.forbidden:
            raise PlanError(f"{r.label} is forbidden")
        spot = mapimg.room_spot(md, r.id)
        if spot is None or not mapimg.is_floor(md, spot):
            raise PlanError(f"{r.label} has no floor spot outside the no-go zones")
        return spot

    def _route_from_here(self) -> list[int | str]:
        """The home route from where the robot is: that room's own `home_route`, else the config's.

        Where it is: the rooms within 10 cm of the last track point; at a
        doorway the lowest room id with a route of its own wins.
        """
        for rid in sorted(self._room_ids_now()):
            here = next((r for r in self.rooms if r.id == rid), None)
            if here is not None and here.home_route is not None:
                return here.home_route
        return self.config.home_route

    def _check_routes(self) -> None:
        """Warn about home-route rooms the robot doesn't have, or that are forbidden; once per problem."""
        if not len(self.rooms) or not self._has_base():
            return
        docks = [r.label for r in self.rooms if r.dock]
        if len(docks) > 1:
            problem = f"dock: true on {', '.join(docks)}: only {docks[0]} is used as the base's room"
            if problem not in self._route_warned:
                self._route_warned.add(problem)
                self._emit("warn", problem, "config")
        routes = [("waypoints.home_route", self.config.home_route)]
        routes += [(f"{r.label}'s home_route", r.home_route) for r in self.rooms if r.home_route]
        for where, route in routes:
            for token in route:
                try:
                    r = self.rooms.resolve(token)
                    problem = f"{where}: {r.label} is forbidden" if r.forbidden else None
                except RoomError as e:
                    problem = f"{where}: {e}"
                if problem and problem not in self._route_warned:
                    self._route_warned.add(problem)
                    self._emit("warn", problem, "config")

    def _may_guide(self, o: Observation) -> bool:
        """Lost (err 21) and standing still: not homing by itself (4), not lifted (err 4); once until the base."""
        lost = 21 in o.errors and o.status == 0 and 4 not in o.errors
        return lost and not self._guided and self._has_base()

    async def _start_guide(self, o: Observation, job: Job | None) -> None:
        self._guided = True
        if self._map is None:
            await self._load_map()
        route, stops = self._route_from_here(), []
        for token in route:
            try:
                r = self.rooms.resolve(token)
                stops.append((r.label, self._floor_spot(self._map, r) if self._map else None))
            except (RoomError, PlanError) as e:
                self._emit("warn", f"home_route: {e}", "config", job)
        stops = [(label, spot) for label, spot in stops if spot is not None]
        if not stops:
            if route:
                self._emit("warn", "lost on the way home, and no waypoint to guide it by (no map?)", "guide", job)
            return
        day_ago = self.clock() - 24 * 3600
        self._guide_times = [t for t in self._guide_times if t > day_ago]
        if len(self._guide_times) >= GUIDES_PER_DAY:
            msg = f"lost on the way home again: guided {GUIDES_PER_DAY} times in a day already — needs a human"
            self._emit("alert", msg, "guide_gave_up", job)
            return
        self._guide_times.append(self.clock())
        via = ", ".join(label for label, _ in stops)
        self._emit("warn", f"lost on the way home: guiding it via {via}, then home (no need to carry it)", "guide", job)
        guide = self._guide = HomeGuide(stops, self.config.waypoint_timeout)
        await self._guide_do(guide, guide.start(o.t), job)

    async def _guide_step(self, o: Observation, job: Job | None) -> None:
        guide = self._guide
        if guide is None or guide.done:
            return
        pts = self.track.segments[-1]["points"] if self.track and self.track.segments else []
        await self._guide_do(guide, guide.step(o, tuple(pts[-1]) if pts else None), job)

    async def _guide_do(
        self, guide: HomeGuide, actions: list[tuple[str, str, tuple[int, int] | None]], job: Job | None
    ) -> None:
        for what, text, point in actions:
            if self._guide is not guide:  # a human took over (stop, home, goto) while we awaited
                return
            try:
                if what == "goto" and point is not None:
                    self._emit("info", f"guiding it home: to {text} {point}", "guide_goto", job)
                    await self.robot.send("gotoPoint", goto_payload(*point))
                elif what == "home":
                    self._emit("info", "guiding it home: last waypoint reached, sending it home", "guide_home", job)
                    await self.robot.send("setSwitchCharge", HOME)
                elif what == "stopped":
                    self._emit("info", f"guiding it home stopped: {text}", "guide_stopped", job)
                else:
                    self._emit("alert", f"guiding it home: {text} — needs a human", "guide_gave_up", job)
            except RobotError as e:
                guide.done = True
                self._emit("alert", f"guiding it home failed: {e} — needs a human", "guide_gave_up", job)

    def watch_delay(self) -> float:
        """Between the watcher's looks: shorter while guiding the robot home, not to miss a short leg,
        while waiting for it to be carried, not to miss the lift, and to switch the map before it is carried down."""
        guiding = self._guide is not None and not self._guide.done
        soon = guiding or self._homing or self._ran
        return self.config.poll_interval if soon else self.config.watch_interval

    # --- what the robot forgets ---

    async def _cleaning_with(self, job: Job | None) -> str | None:
        """What the robot cleans with, "vac" or "mop": the run's modes if they agree, else the robot's mop state.

        Unverified: that `mop_state` is false during the vacuum pass of a
        vac_then_mop run with the mop fitted (TODO.md).
        """
        if job and job.step and not job.own_start:  # started by hand, it has its own settings
            modes = {s.mode for _, s in job.runs[job.step - 1].items}
            if modes == {"vac"}:
                return "vac"
            if modes <= {"mop", "vac_and_mop"}:
                return "mop"
        try:
            return "mop" if (await self.robot.mop_state()).get("mop_state") else "vac"
        except Exception:  # noqa: BLE001 — as in _poll_track
            return None

    async def _poll_track(self, job: Job | None) -> int:
        """Fetch the new track points; how many (0 on failure)."""
        if self.track is None:
            return 0
        try:
            n = await self.track.poll(self.robot, lambda: self._cleaning_with(job))
            self._track_behind = False
            return n
        except Exception as e:  # noqa: BLE001 — bookkeeping on a reverse-engineered reply must not end a job
            self._track_behind = True
            if not self._track_failed:  # once per track
                self._track_failed = True
                self._emit("warn", f"could not fetch the track: {e}", "track_failed", job)
            return 0

    async def _fetch_records(self, job: Job | None, report: bool = True) -> list[dict[str, Any]]:
        """The robot's new clean records; it writes one when a task ends."""
        try:
            new = await self.records.fetch(self.robot)
        except Exception as e:  # noqa: BLE001 — as in _poll_track
            _LOGGER.debug("getCleanRecords: %s", e)
            return []
        for r in new if report else []:
            self._emit("info", f"robot's record: {describe_record(r)}", "clean_record", job)
        return new

    async def watch_step(self) -> None:
        """One look at the robot outside jobs: record the track of a run from the app, or of a job's tail.

        Leaving the base and coming back are logged, with a warning when no
        command was sent from here in the last `COMMAND_GRACE` watch intervals
        (2026-10-01: off the base for two hours, nothing in the log).
        """
        if self.busy:
            self._watch_status = self._still_since = None
            return
        vac = await self.robot.vac_status()
        if self.busy:  # a job started while we asked
            return
        status, errors = vac.get("status"), vac.get("err_status") or []
        was = self._watch_status
        if status is not None and was is not None and (was in AT_BASE) != (status in AT_BASE):
            change = f"({status_text(was)} → {status_text(status)})"
            if status in AT_BASE:
                self._emit("info", f"back on the base {change}", "base_back")
            elif self._commanded_at is not None and (
                self.clock() - self._commanded_at <= COMMAND_GRACE * self.config.watch_interval
            ):
                self._emit("info", f"left the base {change}", "base_left")
            else:
                why = "not sent from here: the app, a schedule, the robot itself or a human"
                self._emit("warn", f"left the base {change}, {why}", "base_left")
        if status is not None:  # a reply without one: keep the last known
            self._watch_status = status
        self._away |= was is not None and was not in AT_BASE
        if status not in STANDING or errors:
            self._still_since = None
        elif self._still_since is None:
            self._still_since = self.clock()
        still = self._still_since is not None and self.clock() - self._still_since >= self.config.settle
        leaving = still and self._ran
        if (status in AT_BASE and self._away) or leaving:
            switched = await self._switch_to_home_map()
            if self.busy:  # a job started meanwhile
                return
            if leaving and switched:
                self._say_carry_home()
        o = Observation.from_replies(self.clock(), vac)
        guiding = self._guide is not None and not self._guide.done
        active = guiding or (status not in (5, 6, 8, 16) and not (status == 0 and not errors))
        if o.status in AT_BASE:
            self._guided = False
        if active and not self._watching:
            self._watching = True
            await self._fetch_records(None, report=False)
            name = datetime.now(UTC).strftime("app-%Y%m%d-%H%M%S.json")
            self.track, self._track_failed = Track(self.config.tracks_dir / name), False
            self._emit("info", f"robot is busy without a job ({status_text(status)}); recording its track", "app_run")
            await self._load_map()
            self.track.map_id = self.map_id
        self._note_floor(status)  # with the map just read
        if active:
            await self._poll_track(None)
            await self._guide_step(o, None)
            await self._homing_step(o, None)
            if self._may_guide(o):
                await self._start_guide(o, None)
            with contextlib.suppress(RobotError):
                self._emit_progress(await self._observe(probe=True), None)
        elif self._watching:
            self._watching = False
            await self._poll_track(None)
            await self._fetch_records(None)
        if not active and self._homing in ("paused", "lifted"):  # put down in standby looks idle
            await self._homing_step(o, None)

    async def watch(self) -> None:
        """The daemon's watcher; runs until cancelled."""
        while True:
            try:
                await self.watch_step()
            except RobotError as e:
                _LOGGER.debug("watch: %s", e)
            except Exception:  # a bug must not end the watcher
                _LOGGER.exception("watch")
            await self.sleep(self.watch_delay())

    # --- humans ---

    def _pose(self, job: Job, q: Ask) -> None:
        """Put `q` to a human.  The job goes on watching the robot; it never goes on without the answer."""
        job.question, job._answer = q, asyncio.get_running_loop().create_future()
        job.state = "waiting"
        self._emit("alert", f"{q.text} — waiting for: {' / '.join(q.choices)}", "ask", job)

    def _unpose(self, job: Job) -> None:
        job.question = job._answer = None
        job.state = "running"

    def answer(self, job_id: str, choice: str, by: str | None = None) -> None:
        job = self.jobs.get(job_id)
        if job is None:
            raise AnswerError("no such job")
        if job.question is None or job._answer is None or job._answer.done():
            raise AnswerError(f"job {job_id} is not waiting for an answer")
        if choice not in job.question.choices:
            raise AnswerError(f"choose one of: {', '.join(job.question.choices)}")
        fut, job.question, job.state = job._answer, None, "running"
        self._emit("info", f"answered: {choice}", "answered", job, by)
        fut.set_result(choice)

    async def _carry_pause(self, job: Job, level: str = "warn") -> None:
        """Pause for a carry, so the run isn't given up at the doorstep; `level`: of the message if it fails."""
        self._carry_paused = True  # before the reply: a job ended while waiting for it must resume the robot
        try:
            await self.robot.send("setRobotPause", PAUSE)
        except RobotError as e:
            self._carry_paused = False
            self._emit(level, f"could not pause it for the carry: {e}", "pause_failed", job)
            return
        self._emit("info", "paused until it is carried", "pause", job)

    async def _carry_resume(self, job: Job, why: str = "carried") -> float | None:
        """Resume after a carry; the time, to check that it goes on."""
        self._carry_paused = False
        try:
            await self.robot.send("setRobotPause", RESUME)
        except RobotError as e:
            self._emit("alert", f"{why}: could not resume it: {e} — press its button", "resume_failed", job)
            return None
        self._emit("info", f"{why}: resumed", "resume", job)
        return self.clock()

    async def _wait_carried_back(self, job: Job, what: str, may_home: bool = False) -> None:
        """Stopped inside a room it can't leave, or on another floor: wait until it is seen on the base, or a human says to go on.

        Standing there it reads plain standby, which counts as idle: the next run would be sent from inside the room.
        It may head home by itself after the stop (docs/protocol.md), towards the doorstep it can't cross: then it is
        paused, once, and not after it was lifted, as a human sends it home then.  `may_home`: not at all.
        """
        text = (
            f'{what}, put it down where it can get to the base, and press its home button or "send it home" here:'
            " the job goes on once it is on the base"
        )
        ask = Ask("carry_back", text, ["send it home", "go on"])
        self._pose(job, ask)
        posed_at, told = self.clock(), False
        handled = may_home  # lifted, or paused on its way home: leave it to the human
        try:
            while True:
                await self.sleep(self.config.carry_poll_interval)
                if job._answer is not None and job._answer.done() and job._answer.result() == "send it home":
                    handled, self._carry_paused = True, False
                    try:
                        await self.robot.send("setSwitchCharge", HOME)
                        self._emit("info", "sent home", "home", job)
                    except RobotError as e:
                        self._emit("alert", f"it did not take the home command: {e}", "home_failed", job)
                    self._pose(job, ask)
                    posed_at, told = self.clock(), False
                    continue
                if job._answer is None or job._answer.done():
                    if self._carry_paused:
                        await self._carry_resume(job, "told to go on")
                    return
                if not told and self.clock() - posed_at > self.config.human_wait_timeout:
                    told = True
                    self._emit("alert", f"nobody has answered: {text}", "ask_timeout", job)
                try:
                    o = await self._observe()
                except RobotError as e:
                    self._emit("warn", f"poll failed: {e}", "poll_failed", job)
                    continue
                if self.track is not None and self.track.path == self.config.tracks_dir / f"{job.id}.json":
                    await self._poll_track(job)
                if o.status in AT_BASE:
                    self._carry_paused = False  # a resume could take it off again
                    self._emit("info", "carry back: seen on the base", "carried", job)
                    return
                if 4 in o.errors:
                    handled = True
                elif o.status == GOING_HOME and not handled:
                    handled = True
                    await self._carry_pause(job, "alert")
                elif o.status == GOING_HOME:
                    self._carry_paused = False  # sent on by a human
        finally:
            self._unpose(job)

    async def _stop_run(self, job: Job) -> None:
        """Stop the robot's run, not to be resumed; an alert if it doesn't take the stop, as the job then fails."""
        paused, self._carry_paused = self._carry_paused, False
        try:
            await self.robot.send("runCleanTask", STOP)
        except RobotError as e:
            state = "still paused in its run" if paused else "still going"
            self._emit("alert", f"could not stop it: {e} — it may be {state}, press Stop", "stop_failed", job)
            raise

    async def _verify_position(self, job: Job, room: Room) -> None:
        """After a carry-in: is the robot where it was put?  Wrong = stop, before it cleans by a wrong map."""
        try:
            md = await self.robot.map_data()
            xy = (md.get("real_vac_coor") or [0, 0])[:2]
            near = mapimg.rooms_near(md, xy) if any(xy) else set()
        except (RobotError, KeyError, TypeError, ValueError) as e:
            self._emit("warn", f"could not check the position ({e}); is it in {room.label}?", "position_unknown", job)
            return
        if room.id in near:
            self._emit("info", f"position checked: in {room.label}", "position_ok", job)
            return
        if not near:
            self._emit("warn", f"could not check the position ({xy}); is it in {room.label}?", "position_unknown", job)
            return
        where = ", ".join(sorted(self.rooms.label_of(r) for r in near))
        await self._stop_run(job)
        raise JobFailed(f"the robot thinks it is in {where}, not {room.label} — stopped; check it in the app")

    async def _ask_until(self, job: Job, q: Ask, seen: Callable[[Observation | None], bool]) -> str | None:
        """Pose `q` and wait for the answer, however long it takes; an alert after `human_wait_timeout`.

        None: `seen` took a look at the robot for the answer; it gets None for a look that failed."""
        self._pose(job, q)
        posed_at, told, fut = self.clock(), False, job._answer
        try:
            while fut is not None and not fut.done():
                if not told and self.clock() - posed_at > self.config.human_wait_timeout:
                    told = True
                    self._emit("alert", f"nobody has answered: {q.text}", "ask_timeout", job)
                await self.sleep(self.config.carry_poll_interval)
                if fut.done():
                    break
                try:
                    o = await self._observe()
                except RobotError:  # the answer is still to come
                    o = None
                if seen(o) and not fut.done():
                    return None
            return fut.result() if fut is not None else ""
        finally:
            self._unpose(job)

    def _target_map(self, job: Job) -> RobotMap | None:
        """The job's map, as the robot lists them now; None if it lists none with a base."""
        if job.map_id is None:
            job.map_id = self.book.home.id if self.book.home else None
            return self.book.home
        m = self.book.get(job.map_id)
        if m is None:
            raise JobFailed("the robot no longer has the map this job is for")
        return m

    async def _change_floor(self, job: Job) -> bool:
        """See to it that the robot is on the job's map: the map switched, and a human asked to carry the robot.

        Whether it was carried to a map without a base just now.  Started there with its own button, the job's
        `own_start` is set.

        To a map without a base, the map is switched as the question goes up, so the robot has the right one
        when it is put down there (and back again if nothing comes of it).  To the map with the base likewise,
        as the robot needs it to find the base from where it is put down.
        """
        await self._read_maps()
        target = self._target_map(job)
        if target is None:
            return False
        before = self.map_id
        if target.has_base and before == target.id and not self._upstairs:
            return False
        status = (await self.robot.vac_status()).get("status")
        self._note_floor(status)
        if target.has_base:
            if status not in STANDING | AT_BASE:
                status = await self._wait_idle(job)
            if status not in AT_BASE:
                self._set_floor(upstairs=True)  # the map no longer says so
            if before != target.id:
                await self._switch_map(target.id, job)
            if status not in AT_BASE:
                await self._wait_carried_back(job, f"next is {target.label}: carry the robot down", may_home=True)
                self._set_floor(upstairs=False)  # also when told to go on: an unpowered base never shows
            return False
        if before == target.id and status not in AT_BASE:
            return False  # there already
        if status not in STANDING:
            await self._wait_idle(job)
        carried, self._away = False, True
        carry = CarryWatch(off_base=status in STANDING)

        def started(o: Observation | None) -> bool:
            if carry.started(o):
                job.own_start = o
            return job.own_start is not None

        try:
            if before != target.id:
                await self._switch_map(target.id, job)
            text = (
                f"carry the robot to {target.label} and put it down there, then press done here,"
                " or start it with its own button (it then uses its own settings)"
            )
            answer = await self._ask_until(job, Ask("change_floor", text, ["done", "cancel"]), started)
            carried = answer in ("done", None)
            if answer is None:
                self._emit("info", "seen started", "carried", job)
        finally:
            if not carried and before is not None and before != target.id:
                with contextlib.suppress(RobotError):
                    if (await self.robot.vac_status()).get("status") in AT_BASE:  # not if it was carried after all
                        await self._switch_map(before, job)
        if not carried:
            raise JobFailed(f"cancelled: not carried to {target.label}")
        return True

    async def _switch_map(self, map_id: int, job: Job | None = None, by: str | None = None) -> None:
        """Make a map the current one, and read back that it is; RobotError if not."""
        await self.robot.send("setMapInfo", map_payload(map_id))
        await self._read_maps()
        m = self.book.get(map_id)
        label = m.label if m else str(map_id)
        if self.map_id != map_id:
            raise RobotError(f"the robot did not switch to the map {label}")
        self._guide = self._homing = None
        self._set_floor(ran=False)
        self._emit("info", f"map switched to {label}", "map_switched", job, by)

    def _say_carry_home(self, job: Job | None = None, cut: RobotMap | None = None) -> None:
        """The run upstairs is over and the map switched back.  `cut`: the map it may have stopped early on."""
        msg = "done here: carry the robot down, put it down near the base and press its home button"
        msg += ' (or "Return to dock")'
        if cut is not None:
            msg += f'; to finish the run up there instead, press "Use this map" on {cut.label} first'
        self._emit("alert", msg, "carry_home", job)

    async def _switch_to_home_map(self, job: Job | None = None) -> bool:
        """The robot is back on the base, or about to be carried there: its map is the right one now.

        `job`: the one that ends with this.  Whether the map is the one with the base now."""
        try:
            await self._read_maps()
            home = self.book.home
            if home is not None and not self._has_base():
                if self.busy and job is None:  # that job sees to the map
                    return False
                await self._switch_map(home.id, job)
            self._away = self._away_told = False
            self._set_floor(ran=False)
            return self._has_base()
        except RobotError as e:  # the next look tries again
            if not self._away_told:
                self._away_told = True
                msg = f"could not switch to the map with the base: {e} — trying again"
                self._emit("alert", msg, "map_switch_failed", job)
            return False

    async def _preflight(self, job: Job) -> None:
        info = await self._read_maps()
        target = self._target_map(job)  # before anyone is asked to carry the robot there
        current = target.id if target else info.get("current_map_id")
        maps = [m for m in info.get("map_list", []) if m.get("map_id") == current]
        problems = []
        known = self.book.get(current)  # the list may lack it while the robot relocates
        if not (maps[0].get("map_locked") if maps else known is not None and known.locked):
            problems.append("the map is not locked")
        if info.get("auto_change_map"):
            problems.append("auto_change_map is on")
        if problems:
            msg = " and ".join(problems) + " — a relocation could overwrite the map"
            if not job.request.force:
                raise JobFailed(msg + " (use force to run anyway)")
            self._emit("warn", msg, "map_unlocked", job)
        try:
            pct = (await self.robot.battery()).get("battery_percentage")
            if pct is not None and pct < 30:
                self._emit("warn", f"battery at {pct} %", "battery_low", job)
            if (await self.robot.base_status()).get("clean_water") == 1:
                self._emit("warn", "clean water tank in the base is empty", "water_empty", job)
        except RobotError as e:
            self._emit("warn", f"could not read battery/base: {e}", "preflight", job)
        clock = await self.robot_clock()
        if clock is not None and clock.quiet():
            msg = f"starting inside the robot's quiet hours, {clock.describe_quiet()}: likely silent, and the bin not emptied"
            if skew := clock.describe_skew():
                msg += f" ({skew})"
            self._emit("warn", msg, "quiet_hours", job)
        await self._fetch_records(job, report=False)  # what came before this job

    async def _observe(self, probe: bool = False, mop_when_cleaning: bool = False) -> Observation:
        """The status; with `probe`, also the mop, the progress and the battery (once a minute).

        `mop_when_cleaning`: the mop on every poll while cleaning, so a short mop pass isn't missed.  It is
        also for a run being watched: there "going to a point" is taken as cleaning, unless the robot has
        been guided home in it.  On 2026-12-19 it said so through a whole run, a day after a guide's `gotoPoint`
        that it left for its own way home; `_goto_as_cleaning` is then set.
        """
        vac = await self.robot.vac_status()
        try:
            clean = await self.robot.clean_status()
        except RobotError:
            clean = None
        o = Observation.from_replies(self.clock(), vac, clean)
        # not once guided in this run: the guide is done as it sends it home, while its last goto may still show
        if mop_when_cleaning and o.status == GOING_TO_POINT and self._guide is None:
            o = dataclasses.replace(o, status=CLEANING)
            self._goto_as_cleaning = True
        self._note_floor(o.status)
        if not probe:
            if mop_when_cleaning and o.status == CLEANING:
                with contextlib.suppress(Exception):
                    o = dataclasses.replace(o, mop=(await self.robot.mop_state()).get("mop_state"))
            return o
        extra: dict[str, Any] = {}
        # each on its own: a failing one must not cost the others, or the poll
        with contextlib.suppress(Exception):
            info = await self.robot.clean_info()
            extra.update(percent=info.get("clean_percent"), clean_time=info.get("clean_time"))
            extra["clean_area"] = info.get("clean_area")
        with contextlib.suppress(Exception):
            extra["mop"] = (await self.robot.mop_state()).get("mop_state")
        with contextlib.suppress(Exception):
            extra["battery"] = (await self.robot.battery()).get("battery_percentage")
        with contextlib.suppress(Exception):  # planner or position?  Compared with the track's room
            x, y = (await self.robot.map_data((self._map or {}).get("map_id")))["real_vac_coor"][:2]
            if x or y:
                extra["xy"] = (x, y)
        return dataclasses.replace(o, **extra)

    async def _load_map(self) -> None:
        try:
            await self._read_maps()
            self._map = await self.robot.map_data(self.map_id)
        except Exception:  # noqa: BLE001 — names rooms in the progress lines, places the home route
            self._map = None
        if self._map is not None and "map_data" not in self._map:  # seen on a second floor: no pixels
            self._map = None

    def _room_now(self) -> str | None:
        """The room of the last track point, if there is a track and a map."""
        return self._labels(self._room_ids_now())

    def _labels(self, ids: set[int] | None) -> str | None:
        return " / ".join(sorted(self.rooms.label_of(r) for r in ids or ())) or None

    def _emit_position(self, job: Job | None) -> None:
        """Where the robot is after a relocation: the room and the point of its newest track point."""
        x, y = self.track.segments[-1]["points"][-1] if self.track and self.track.segments else ("?", "?")
        room = self._room_now() or "no known room"
        self._emit("info", f"position found: in {room} ({x}, {y}) — check that it is right", "position", job)

    def _emit_progress(self, o: Observation, job: Job | None) -> None:
        parts = []
        if o.percent is not None:
            parts.append(f"{o.percent} %")
        if o.clean_time is not None:
            parts.append(f"{o.clean_time} min")
        if o.clean_area is not None:
            parts.append(f"{o.clean_area} m²")
        if o.status == CLEANING and o.mop is not None:
            parts.append("mopping" if o.mop else "vacuuming")
        else:
            parts.append(status_text(o.status))
        room = self._room_now()
        if room:
            parts.append(f"in {room}")
        if o.xy is not None:
            at = f"at ({o.xy[0]}, {o.xy[1]})"
            there = self._labels(self._rooms_at(o.xy, 100)) if self._map else None
            if there and there != room:
                at += f" in {there}"
            parts.append(at)
        if o.battery is not None:
            parts.append(f"battery {o.battery} %")
        self._emit("info", ", ".join(parts), "progress", job)

    async def _wait_idle(self, job: Job, own_start: bool = False, lifted_ok: bool = False) -> int:
        """Until the robot is idle; meanwhile the track the watcher followed (the last job's tail) is recorded.

        Its status then.  `own_start`: it was just carried, so if it starts cleaning, that is the job's run.
        `lifted_ok`: someone is next to it (`IdleWatch`)."""
        carry = CarryWatch(off_base=True) if own_start else None
        watch = IdleWatch(self.config.settle, lifted_ok=lifted_ok)
        deadline = self.clock() + self.config.idle_timeout
        told = False
        while True:
            try:
                o = await self._observe()
            except RobotError as e:
                # a lost poll is not a lost job; the deadline still holds
                if self.clock() > deadline:
                    raise
                self._emit("warn", f"poll failed: {e}", "poll_failed", job)
                await self.sleep(self.config.poll_interval)
                continue
            if carry is not None and carry.started(o):
                job.own_start, self._watching = o, False
                return o.status
            if self._watching:
                await self._poll_track(None)
            if watch.feed(o):
                self._watching = False  # this job follows it from here
                if watch.standby and self._has_base():
                    self._emit("warn", "robot is in standby, not charging — is the base powered?", "standby", job)
                return o.status
            if self.clock() > deadline:
                raise JobFailed(f"robot did not become idle ({status_text(o.status)})")
            if not told:
                self._emit("info", f"waiting for the robot to be idle ({status_text(o.status)})", "waiting", job)
                told = True
            await self.sleep(self.config.poll_interval)

    async def _send(self, job: Job, run: Run, again: bool = False) -> None:
        payload = run_payload([(r.id, s) for r, s in run.items])
        desc = run.describe() if again else ", ".join(r.label for r in run.rooms)
        what = "sending again" if again else "sending"
        self._emit("info", f"step {job.step}/{len(job.runs)}: {what} {desc}", "send", job)
        try:
            await self.robot.send("runCleanTask", payload)
        except RobotError as e:
            if self._has_base():
                raise
            if await self._got_going(job, e):
                return
            self._emit("warn", f"it did not get the run ({e}): sending it again", "send_again", job)
            await self.robot.send("runCleanTask", payload)

    async def _got_going(self, job: Job, lost: RobotError) -> bool:
        """After a run whose reply was lost: whether the robot took it, by what it does at the next look.

        Where the robot was carried to, contact may be poor; `lost` is raised again without any."""
        deadline = self.clock() + self.config.start_timeout
        while self.clock() <= deadline:
            await self.sleep(self.config.poll_interval)
            with contextlib.suppress(RobotError):
                return (await self._observe()).status not in STANDING | AT_BASE
        raise lost

    async def _follow(self, job: Job, run: Run) -> list[str]:
        """Follow a run to its end; what the robot left undone (`Monitor.missed`)."""
        room = run.rooms[0]
        vacuum_first = run.items[0][1].mode == "vac_then_mop"
        mop_expected = any(s.mode != "vac" for _, s in run.items)
        carry_in, carry_out = run.carry_in, run.carry_out
        if job.own_start:  # the whole map, with the robot's own settings
            carry_in = carry_out = vacuum_first = mop_expected = False
        has_base = self._has_base()
        m = Monitor(self.clock(), self.params, room.label, carry_in, carry_out, vacuum_first, mop_expected, has_base)
        if job.own_start:  # it may be paused or done by the next look
            for ev in m.step(job.own_start):
                self._emit(ev.level, ev.msg, ev.code, job)
        self._guide = None
        self._goto_as_cleaning = goto_told = False
        probed_at = float("-inf")
        posed: Ask | None = None
        posed_at, told = 0.0, False
        lost_since: float | None = None
        lost_told = False
        relocated = False
        carry = carry_in or carry_out
        o: Observation | None = None
        resumed_at: float | None = None  # and resumed: it should go on
        interval = self.config.carry_poll_interval if carry else self.config.poll_interval
        try:
            while True:
                await self.sleep(interval)
                if posed is not None and job._answer is not None and job._answer.done():
                    choice = job._answer.result()
                    self._unpose(job)
                    posed = None
                    if choice in ("skip", "room done"):  # carry-in's and carry-out's: drop the rest of the room
                        await self._stop_run(job)
                        self._run_cut = True
                        if choice == "skip":
                            self._emit("warn", f"skipped {room.label}: stop sent", "skipped", job)
                        else:
                            self._emit("info", f"{room.label} done: stop sent", "room_done", job)
                            await self._wait_carried_back(job, f"carry the robot out of {room.label}")
                        return []
                    m.answer(choice)
                    if self._carry_paused:
                        resumed_at = await self._carry_resume(job)
                probe = self.clock() - probed_at >= self.config.progress_interval
                try:
                    o = await self._observe(probe, mop_when_cleaning=True)
                except RobotError as e:
                    # a lost poll is not a lost run; keep watching, but say so when it lasts
                    self._emit("warn", f"poll failed: {e}", "poll_failed", job)
                    lost_since = self.clock() if lost_since is None else lost_since
                    if not lost_told and self.clock() - lost_since > self.config.idle_timeout:
                        lost_told = True
                        mins = (self.clock() - lost_since) / 60
                        self._emit("alert", f"no contact with the robot for {mins:.0f} min", "no_contact", job)
                    continue
                if self._goto_as_cleaning and not goto_told:
                    goto_told = True
                    msg = 'the robot says "going to a point" during the run: taken as cleaning'
                    self._emit("warn", msg, "goto_as_cleaning", job)
                if lost_told:
                    self._emit("info", "contact with the robot is back", "contact", job)
                lost_since, lost_told = None, False
                moved = await self._poll_track(job)  # first: the progress line names the room from it
                if relocated and moved:
                    relocated = False
                    self._emit_position(job)
                if probe:
                    probed_at = o.t
                    self._emit_progress(o, job)
                await self._guide_step(o, job)
                if m.ask is None or m.ask.code not in CARRY_ASKS:  # in a carry, the human at hand sees to it
                    await self._homing_step(o, job)
                for ev in m.step(o):
                    self._emit(ev.level, ev.msg, ev.code, job)
                    relocated |= ev.code == "relocated"  # say where, once it moves on from there
                if o.status in AT_BASE:
                    self._guided = False
                elif self._may_guide(o) and m.ask is None and not carry:
                    await self._start_guide(o, job)  # not in carry runs: a human is at hand there
                if m.phase == "done":
                    self._run_percent = m.percent
                    if m.message:
                        job.message = m.message
                    return m.missed
                if m.phase == "failed":
                    raise JobFailed(m.message)
                if m.ask is not posed:  # a new question, or the monitor saw the old one done
                    if posed is not None and job._answer is not None and job._answer.done():
                        continue  # answered during this poll: the human's choice counts, not what was seen
                    if posed is not None:
                        self._unpose(job)
                        if self._carry_paused and m.ask is None:  # seen carried: lifted and put down
                            resumed_at = await self._carry_resume(job)
                    if m.ask is not None:
                        self._pose(job, m.ask)
                        posed_at, told = self.clock(), False
                        if self.config.pause_for_carry and m.ask.code in CARRY_ASKS and not self._carry_paused:
                            await self._carry_pause(job)
                    posed = m.ask
                elif posed is not None and not told and self.clock() - posed_at > self.config.human_wait_timeout:
                    told = True
                    self._emit("alert", f"nobody has answered: {posed.text}", "ask_timeout", job)
                if m.verify_due:
                    m.verify_due = False
                    await self._verify_position(job, room)
                if resumed_at is not None:
                    if o.status not in (0, 7):
                        resumed_at = None
                    elif self.clock() - resumed_at >= RESUME_CHECK:
                        resumed_at = None
                        msg = "resumed after the carry, but it doesn't go on — press its button"
                        self._emit("alert", msg, "resume_failed", job)
        finally:
            if posed is not None:
                self._unpose(job)
            if self._carry_paused:  # ended by Home, goto or an error; on the base, a resume could take it off again
                self._carry_paused = False
                if o is None or o.status not in AT_BASE:
                    await self._carry_resume(job, "job ended, not carried")

    # --- direct commands ---

    async def stop(self, by: str | None = None) -> None:
        """Stop the current job (if any) and the robot's run; `by`: who sent it, for the log.

        A stop while one is on its way to the robot ends any job started meanwhile, then waits for
        that one, sending and logging nothing more."""
        self._carry_paused = False  # stopped, not to be resumed
        await self._end_job(cut=True)
        if self._stopping is None or self._stopping.done():
            self._stopping = asyncio.ensure_future(self._send_stop(by))
            self._stopping.add_done_callback(self._stop_sent)
        await asyncio.shield(self._stopping)

    def _stop_sent(self, f: asyncio.Future) -> None:
        if f is self._stopping:
            self._stopping = None
        if not f.cancelled():
            f.exception()  # every waiter may be gone: retrieved here, so asyncio does not warn

    async def _send_stop(self, by: str | None) -> None:
        await self.robot.send("runCleanTask", STOP)
        self._commanded_at = self.clock()
        self._emit("warn", "stop sent", "stop", by=by)

    async def _end_job(self, cut: bool = False) -> None:
        """Cancel the current job, if any, the guide home and the wait for a carry.

        The robot is left as it is, except that one paused for a carry is resumed (see `_follow`),
        unless the caller cleared `_carry_paused` first, as `stop` does.  A job already ending is
        waited for, not cancelled again: that would end the resume.  `cut`: cancel it all the same."""
        self._guide = self._homing = None
        if self._task is not None and not self._task.done():
            if cut or not self._task.cancelling():
                self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        if self.job is not None and self.job.active:  # cancelled before it got going
            self.job.state = "stopped"
            self.job.question = self.job._answer = None
            self.job.finished = datetime.now(UTC).isoformat(timespec="seconds")
            self._next_job(self.job)  # _run never ran to its end: drop the queue here

    async def home(self, by: str | None = None) -> None:
        """Send the robot to the dock, ending the current job first: its monitor would take the trip
        home for the end of the run, and what it then finds missed could be sent again."""
        if not self.busy:  # a job knows its map; asking would wait for what it has under way
            with contextlib.suppress(RobotError):  # no answer: better a try than no way home
                await self._read_maps()
                if self._ran and not self._has_base() and (await self.robot.vac_status()).get("status") in STANDING:
                    await self._switch_to_home_map()  # its run there is over, and the map should have been switched
        if (m := self.book.get(self.map_id)) is not None and not m.has_base:
            raise PlanError(f"{m.label} has no base to go home to: carry the robot back (Stop stops it)")
        await self._end_job()
        try:
            await self.robot.send("setSwitchCharge", HOME)
        except RobotError as e:
            self._emit("alert", f"job ended, but the robot did not take the home command: {e}", "home_failed", by=by)
            raise
        self._commanded_at = self.clock()
        self._emit("info", "sent home", "home", by=by)

    async def pause(self, by: str | None = None) -> None:
        """Pause the robot's run (`setRobotPause`); the job, if any, goes on watching.

        During a carry question this is the pause for the carry, resumed as that one is."""
        self._homing = None  # a human steers now
        was = self._carry_paused
        if self.job is not None and self.job.question is not None and self.job.question.code in CARRY_ASKS:
            self._carry_paused = True  # before the reply: the question may be answered meanwhile
        try:
            await self.robot.send("setRobotPause", PAUSE)
        except RobotError:
            self._carry_paused = self._carry_paused and was
            raise
        self._commanded_at = self.clock()
        self._emit("info", "paused", "pause", by=by)

    async def resume(self, by: str | None = None) -> None:
        self._homing = None
        await self.robot.send("setRobotPause", RESUME)
        self._carry_paused = False  # resumed by a human: not to be resumed again
        self._commanded_at = self.clock()
        self._emit("info", "resumed", "resume", by=by)

    async def goto(
        self,
        point: tuple[int, int] | None = None,
        room: str | None = None,
        by: str | None = None,
        map_id: int | None = None,
    ) -> tuple[int, int]:
        """Send the robot to a map point (mm), or to a spot in `room`; the point sent.

        `gotoPoint` is from the app; the robot followed it when sent from the
        app while lost on its way home, and from here (2026-09-28).  Only
        points on the floor, outside no-go zones, are sent.  `map_id`: the map the
        point or room is meant on; it must be the current one.
        """
        await self._read_maps()
        if map_id is not None and map_id != self.map_id:
            here, there = (m.label if (m := self.book.get(i)) else str(i) for i in (self.map_id, map_id))
            raise PlanError(f"the robot is on the map {here}, not {there}")
        md = await self._robot_map()  # also fills the room table on a fresh install
        if room is not None:
            try:
                r = self.rooms.resolve(room)
            except RoomError as e:
                raise PlanError(str(e)) from e
            point = self._floor_spot(md, r)
            where = f"{r.label} {point}"
        elif point is None:
            raise PlanError("goto needs a point or a room")
        else:
            where = str(tuple(point))
        if not mapimg.is_floor(md, point):
            raise PlanError(f"{where} is not on the floor (a wall, unknown, a no-go zone or off the map)")
        on = self.map_id
        await self._end_job()  # a human steers now; as in home()
        if self.map_id != on:  # the job had switched it for a carry, and switched it back
            raise PlanError("the job has ended, and the robot's map was switched back with it: try again")
        await self.robot.send("gotoPoint", goto_payload(*point))
        self._commanded_at = self.clock()
        self._emit("info", f"sent to {where} (gotoPoint)", "goto", by=by)
        return point

    async def status(self) -> dict[str, Any]:
        vac = await self.robot.vac_status()
        out: dict[str, Any] = {
            "status": vac.get("status"),
            "status_text": status_text(vac.get("status")),
            "errors": [{"code": e, "text": error_text(e)} for e in vac.get("err_status") or []],
            "battery": None,
            "clean_water_empty": None,
            "relocating": None,
        }
        with contextlib.suppress(RobotError):
            out["battery"] = (await self.robot.battery()).get("battery_percentage")
        with contextlib.suppress(RobotError):
            out["clean_water_empty"] = (await self.robot.base_status()).get("clean_water") == 1
        with contextlib.suppress(RobotError):
            out["relocating"] = (await self.robot.clean_status()).get("is_relocating")
        clock = await self.robot_clock()
        out["clock"] = clock.to_dict() if clock else None
        out["job"] = self.job.to_dict() if self.job else None
        with contextlib.suppress(RobotError):  # it may have been switched in the app
            await self._read_maps()
        m = self.book.get(self.map_id)
        out["map"] = {"id": m.id, "label": m.label, "has_base": m.has_base} if m else None
        out["queue"] = [j.to_dict() for j in self.queue]
        return out

    async def robot_clock(self) -> RobotClock | None:
        """The robot's clock and quiet hours; None when it can't tell."""
        try:
            return RobotClock.from_replies(
                await self.robot.device_time(), await self.robot.do_not_disturb(), self.config.timezone
            )
        except (RobotError, KeyError, TypeError, ValueError):
            _LOGGER.debug("no robot clock", exc_info=True)
            return None

    async def refresh_rooms(self) -> RoomTable:
        """Read the rooms of every map; a map that can't be read keeps what is known of it."""
        await self._read_maps()
        current = self.map_id
        for map_id in sorted({m.id for m in self.book} | {current}, key=lambda i: i != current):
            try:
                self._set_rooms(map_id, await self.robot.map_data(map_id))
            except RobotError as e:
                if map_id == current:
                    raise
                self._emit("warn", f"could not read the map {self.book.get(map_id).label}: {e}", "map_unread")
        return self.rooms

    def _set_rooms(self, map_id: int, map_data: dict[str, Any]) -> None:
        if "area_list" not in map_data:
            return
        self.book.set_rooms(map_id, map_data)
        self.book.save(self.config.maps_cache)
        self._check_routes()

    async def switch_map(self, map_id: int, by: str | None = None) -> None:
        """A human switches the map, having carried the robot or about to."""
        await self._read_maps()
        if self.book.get(map_id) is None:
            raise PlanError(f"the robot has no map {map_id}")
        if self.busy:
            raise PlanError("not while a job runs")
        await self._switch_map(map_id, by=by)
        self._away = False  # about to be carried, or just put down: leave it

    async def lock_map(self, map_id: int, by: str | None = None) -> None:
        """Lock a map, so a relocation can't overwrite it."""
        await self._read_maps()
        m = self.book.get(map_id)
        if m is None:
            raise PlanError(f"the robot has no map {map_id}")
        await self.robot.send("setMapInfo", lock_payload(map_id))
        self._emit("info", f"map {m.label} locked", "map_locked", by=by)
        await self._read_maps()

    def recent_tracks(self, max_age: float | None, map_id: int | None = None) -> list[Track]:
        """The recorded tracks with points from the last `max_age` seconds (None: all), oldest first.

        `map_id`: only those on this map; the ones that don't say are on the map with the base."""
        home = self.book.home
        since = time.time() - max_age if max_age else 0
        files = []
        for f in self.config.tracks_dir.glob("*.json"):
            with contextlib.suppress(OSError):
                files.append((f.stat().st_mtime, f))
        out = []
        for mtime, f in sorted(files):
            if mtime < since:
                continue
            try:
                t = Track.load(f)
            except (OSError, ValueError, KeyError):
                continue
            on = t.map_id if t.map_id is not None else home.id if home else map_id
            if map_id is None or on == map_id:
                out.append(t)
        return out

    async def _robot_map(self, fresh: bool = False, map_id: int | None = None) -> dict[str, Any]:
        """A map of the robot's (None: the current one), fetched once; `fresh` fetches it anew (the old one stays
        if that fails)."""
        if map_id is None:
            if self.map_id is None or fresh:
                await self._read_maps()
            map_id = self.map_id
        if map_id not in self._map_data or fresh:
            md = await self.robot.map_data(map_id)
            if "map_data" not in md:  # seen on a second floor, and for a minute after being lifted and put down
                raise RobotError("it is still finding its place on the map, so the map can't be read: try again soon")
            self._set_rooms(map_id, md)
            self._map_data[map_id] = md
        return self._map_data[map_id]

    async def map_geometry(self, map_id: int | None = None) -> dict[str, Any]:
        """How the map's pixels relate to map mm: x = origin_x + col × resolution, row 0 at the bottom."""
        d = await self._robot_map(map_id=map_id)
        return {
            "origin": d["real_origin_coor"][:2],
            "resolution": d["resolution"],
            "width": d["width"],
            "height": d["height"],
            "scale": mapimg.SCALE,
        }

    async def map_png(
        self,
        refresh: bool = False,
        max_age: float | None = MAP_MAX_AGE,
        show: Collection[str] = KINDS,
        map_id: int | None = None,
    ) -> bytes:
        """The map with the tracks recorded in the last `max_age` seconds (None: all), of the kinds in `show`.

        The map itself is fetched once and again on `refresh`.  Before the first
        track is ever recorded, the robot's own track is drawn instead, but only
        with `max_age` None: its age is unknown.
        """
        md = await self._robot_map(fresh=refresh, map_id=map_id)
        map_id = self.map_id if map_id is None else map_id
        m = self.book.get(map_id)
        since = time.time() - max_age if max_age else 0
        dock = mapimg.dock_position(md)
        tracks = [line for t in self.recent_tracks(max_age, map_id) for line in t.lines(since, show, dock=dock)]
        if not max_age and not any(self.config.tracks_dir.glob("*.json")):
            with contextlib.suppress(RobotError):
                own = mapimg.track_points(await self.robot.path_data())
                tracks = Track(None, [{"points": own}]).lines(0, show, dock=dock)
        names = {r.id: r.label for r in (m.rooms if m else self.rooms)}
        return mapimg.png_bytes(md, names=names, tracks=tracks)
