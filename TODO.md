# TODO

## From 2026-09-28 (field-notes.md)

* **Robot time and quiet hours:** `time_diff` 60 on a UTC+2 day, and
  do-not-disturb 22:00–08:00 robot time (23:00–09:00): likely why the
  bin isn't emptied and the voice is quiet on morning runs.  Fix the
  offset (`setDeviceTime`) or the hours (`setDoNotDisturb`), in the app
  or from here.  (`opentapovac status` shows both, and a run starting
  inside the quiet hours warns.)  Neither setter has been sent yet, and
  the app may set the time again once it reaches the robot.  NTP does
  not help: the clock is right, the offset is not.  It was still UTC+1
  on 2026-10-22, weeks after the egress was opened again, and the
  phone's zone is not UTC+1 either.  On 2026-10-29, after DST ended,
  the skew was 0 as predicted: the robot ignores DST or holds a fixed
  UTC+1, and the house timezone is fine.  Fix the offset before
  2027-03-28, when the skew returns.
* **Dry mop**, even at water 3: the quiet hours are the likely cause,
  not yet proved.  A mop run at 13:00 CET on 2026-12-22, outside them,
  left the hall floor wet (seen by a human); the morning runs that were
  dry were all inside them.  Not ruled out: hardware (pump, filter,
  pads; `rag_time` reads 0).  A mop run inside the quiet hours that
  comes out dry, or a wet one after fixing the offset or the hours,
  would settle it.
* **The app shows the robot offline** since the egress was closed, and
  still with it open again.  Find out what brings it back (robot
  restart? re-pair?), and whether the app ever talks to it locally.
* **Move the living room / hall border** 10 cm into the hall:
  `docs/scripts/move-border-living-room-hall.py MAP-BACKUP --send`, with
  the robot idle; then refresh the rooms on broxbox06 and check that the
  preset's ids (5 = hall) still hold.
* **Not yet tried on the robot:** pause for a carry and resume after it,
  pausing while it goes home (left the base's room) and what status it
  shows once put down, the job queue (in memory only: a restart loses
  it), "room done" on a carry-out question (stops it at the doorstep,
  then waits for it to be carried to the base; does it head
  home by itself after the stop?  Lifting it and putting it down first
  answers "done" instead).  Watch the first real use.  Most of this
  (the carry resume, "room done", asking when lifted into standby) is on
  branch `fix/api-error-handling`, held unpushed for this trial: it has
  to be rebased onto main and pushed before it can be deployed and
  tried; a bad deploy is undone by pinning the previous rev.
* **The laptop CLI reaches broxbox06 only through an ssh tunnel**:
  `DaemonClient` has no basic auth for the nginx front.

## From the review of the track fix (2026-10-01)

* `mapimg.drop_lost` drops a sub-path that starts within 100 mm of
  (0, 0), up to its first jump over 1 m.  With a dock at (0, 0) (not
  this house: (4167, 3651)) a run from the dock followed by a carry
  could lose its points up to the carry.  Excluding starts near
  `real_charge_coor` needs the map in `Track.lines`.

## From the pre-release review (2026-09-28)

* **Home or goto during a carry question is untried on the robot:** it is
  resumed first and sent on right after.  Whether it takes the resume if
  lifted (err 4), and whether an error's resume runs it into the doorstep
  it was paused at, is unknown.

## Monitor and engine, from the first real run (2026-09-26, field-notes.md)

* **Lifted into standby is not "gave up".**  Carried after the run, the
  robot sat at status 0 with err 4 for 5 minutes and the job was failed
  as "robot gave up".  Err 4 needs a human (button, see protocol.md), so
  it should ask one, not time out.  Done: every run asks
  (`lifted_standby`); untried on the robot.
* **The idle check refuses standby with err 4**, so a new run can't be
  sent after a carry until the error is cleared by the button.  Done:
  `clean --no-idle-wait` for when a human is next to the robot; untried
  on the robot (does it take `runCleanTask` with err 4 pending?).
* **Pause for a carry, resume after it** is built (design.md) but
  untried: whether `setRobotPause {"pause": false}` resumes a robot that
  was paused, lifted and put down, or err 4 needs the button again.
* **A run abandoned after err 21 is sent again as a whole** (design.md).
  Which rooms were done is unknown; resending only the rest would need
  the recorded track and the clean record as evidence.

## From the code review (2026-09-26)

* **`stop()` may cancel a query mid-flight**, then send STOP at once; if
  the TPAP session is left out of step, STOP fails (502) and the job says
  "stopped" while the robot runs on.  Never seen; test on the robot, then
  close the session on `CancelledError` in `KasaRobot._raw` or retry STOP.
* **Cleared-track detection** only notices `total_points < start`; a track
  regrown past that between polls is glued onto the old segment, minus its
  start.  Decide with a few server-recorded runs: compare the first point,
  or refetch from 0 after an error.
* **API error handling:** `?backlog=abc` gives a text 500, and the CLI then
  shows a traceback (`ContentTypeError`).  Validate, add a JSON catch-all to
  the middleware, read non-JSON error bodies as text.
* **CLI on the NixOS host:** the state dir is 0700 under `DynamicUser`, so
  `opentapovac log` (without `-f`) shows nothing and the standalone
  fallback tracebacks on the credentials.  Document, or give the service a
  fixed group an admin can join.

## Map

* **Is `mop_state` "mopping now" or "mop fitted"?**  False all through
  the vacuum pass of a vac_then_mop run (2026-09-28), but the mop is
  fitted only after it there, so either reading fits.  Still open for
  app runs that vacuum with the mop fitted; the map and the missed-mop
  check both lean on it.
* **Draw the tracks in the browser.**  Serve the map without tracks (it
  rarely changes) and `/tracks.json` with the lines and the map geometry
  (origin, resolution, height), and draw them on a `<canvas>` over the
  image.  The checkboxes and max age then filter without a round trip,
  and the event stream can add points live.  Costs the point-type colours
  and the coordinate transform in JS, next to mapimg.py.
* **A no-go zone over a room's deepest spot fails `goto ROOM`.**
  `room_spot()` returns one spot; `_floor_spot()` raises PlanError ("no
  floor spot outside the no-go zones") if it lies in a zone, even when
  the room has other floor.  Count no-go pixels as edge in the distance
  transform (or rank candidates by depth and take the first outside a
  zone).  Done when a test with a zone over the deepest spot passes.

## From the 2026-09-26 evening runs (field-notes.md)

* **Planner or position?**  The progress line now logs `real_vac_coor`
  (and its room when the track's differs); compare it with what a human
  sees on the next lost run: a wrong position means mislocalization
  (relocation watchdog, design.md §4, gets priority); a right position and
  a wrong route means the firmware planner.
  The position costs a whole `getMapData` reply a minute, inline in the
  poll loop (30 s timeout): mostly under 1 s, 2.2 s once (2026-12-16,
  docked), so once a minute is fine.
* **Skipped vacuum pass** (22:18): find out why.  Try `support_continue:
  false`, or a stop before the run, and see if it vacuums.  (`getMopState`
  is now read on every poll while cleaning, so a short vacuum pass is no
  longer missed.)
* **The kitchen doorstep** cost minutes in both passes on 2026-12-22:
  the robot sat at it (x 4690–4860, y 1010–1390, its room flipping
  between hall and kjøkken) 12:46–12:48 and 12:50–12:52 CET vacuuming,
  and 13:04–13:10 mopping, coverage standing still; a human saw it run
  at the wall beside the opening going into the kitchen, while the way
  out was easy.  Its position was right.  Ideas:
  - make the doorstep a thin room of its own, never cleaned but
    passable: a room needs at least about 0.3 m², 40 cm into the
    kitchen where the doorway is 20 cm deep (protocol.md, split
    limits), so 20 cm of kitchen floor would go uncleaned;
  - clean rectangles (`area` zones in `runCleanTask`) that leave the
    doorways out (untried protocol);
  - a ramp;
  - not a no-go zone over the doorway set while it cleans a room:
    untried mid-run, the route is likely fixed at the start, and with
    the base in the kitchen a zone left behind locks it out;
  - a no-go line in front of the living room, to keep the planner out
    of it when the living room is not in the run.

  (The 2026-09-26 22:47 log has it "cleaning" all through 22:38-22:54, relocating once
  for 20 s, which is a flag beside the status: the `no_progress` warning
  would have fired, and a test pins that.)
* **Own-start test:** nothing covers a run the robot started itself
  (`own_start`) turning `vacuum_first` off, so that a vac_then_mop job
  mopping from the first poll does not warn `skipped_vacuum`.
* ~~`gotoPoint`~~ works (2026-09-28), and so does the home route.

## Several maps (attic, 2026-12-15)

Built (design.md §9).  On the real robot, 2026-12-16: carried up after the
map switch, it knew where it was; its button started a run of its own;
that run ended as "going home" for 45 s, then standby, at 100 %.  To try:

* Does the robot take the map switch standing upstairs, and find the
  base by its home button once carried down?  (Switched only on the base,
  it left the kitchen searching, 2026-12-16.)
* "Vacuum then mop" upstairs (with `--force`): the robot can carry the
  mops along unused, if they were wet when it left the base.
* **Is the button needed upstairs?**  Both attic jobs of 2026-12-17
  (12:19 and 19:58 UTC) went the same way: "done" pressed on the page,
  then 40 s later the robot was cleaning, logged as `own_start` ("started
  by itself (its button?)").  The daemon's log cannot tell a button press
  from a start on its own, as it only sees the status change; the robot's
  own clean records might say how a run was started (not checked yet).
  To find out: press "done" upstairs and do not touch the button.

## From the runs of 2026-12-16

* **Two runs and the check per room** (design.md §9): on 2026-12-22
  hall + kitchen, "vacuum then mop" sent as two runs (`split_passes`),
  had both rooms vacuumed and then mopped.  Vacuumed: hall 2.9 of
  3.4 m², kitchen 3.9 of 5.6; mopped: 2.9 and 4.2.  So two runs work.
  Hypothesis, not yet proved: the kitchen doorstep, rather than the
  firmware, cost the second room in the single run of 2026-12-16 (the
  tracks of that run could show it).  Whether the limits (25, 50 and
  70 %) fit needs more runs.  Also untried: `cistern` 3 and
  `clean_number` 2 (thorough).
* **The doorstep to the outer hall** (hall → outer hall; the way back is
  easy) is passed only with luck or a push, with the mop even less.  It
  is not for plain `carry_in`, as the robot should try first.  One clean
  sample, the mop pass at 11:34: at the door (x ≈ 7550) for about 2½ min,
  never beyond x = 7950, then it gave up and went on elsewhere.  The other
  crossings that day were pushed.  Wanted: polls every 5 s near the door;
  not clearly inside (about 0.5 m past it, not just "in the room") after
  90 s: pause and ask for a push or a carry.  More samples are in the
  tracks of the three outer hall jobs of 2026-12-15 evening.  Unknown:
  whether the robot's own timeout goes on while it is paused.  On
  2026-12-16 in the evening it went there while mopping the hall, not
  asked to, and stopped with error 7 (its cliff sensors).
* **Error names:** `codes.py` knows six; the app's `RobotCleanErrorType`
  has 45.
* **Dust box:** show when it was last emptied into the base
  (`dust_collection` of the clean records).  It is never emptied after an
  attic run, as there is no base there.
* **A queued job can't be removed** from the page or the API; only Stop
  drops the queue, with the current job.
