# OpenTapoVac — design (draft 2, 2026-09-26)

Replaces the old spec `tapo-clean-spec.md`
("tapo-clean"), which is still the reference for payloads, status
codes, pitfalls and the robot tests.  This document only covers what
changes: a daemon, a web UI for the family, and the home-specific
logic.  Milestones 1–5 are built (2026-09-28), see §9; real runs are logged
in field-notes.md.

## 0. Arguments against, read first

1. **Home Assistant + TapoVac-ADV already does most of this.**  It is
   verified on the RV50 Pro Omni and gives room buttons, a map card,
   authentication, a phone app with push notifications, and remote access.
   Our special logic (room order, carry-rooms, dock recovery) could be an
   HA script or a small custom integration calling `vacuum.send_command`.
   What HA does *not* give: the relocation watchdog and the carry flow as
   real state machines with tests, and it is a big thing to run 24/7 for one
   robot.  **This is the first decision (Q1).**  The rest of this document
   assumes our own daemon.
2. **Ramps help, but don't remove the special logic.**  Homing failures
   have been seen at every doorstep the robot has crossed, not only the
   two one-way ones (the author's observation; not every run is in the
   field notes).  Logged: err 21 on the way home from the outer hall
   (after the mop pass; the same route worked after the vacuum pass) and
   from bedroom 2.  Separately, err 3 (stuck) at the kitchen doorstep
   while cleaning.  Ramps on the
   one-way doorsteps would drop two carry-rooms, but the carry flow is
   needed anyway: the robot has not been in the bathroom or the attic
   yet, and those will likely need carrying too.  Keep carry-rooms a
   config setting, so a ramp is a config change.
3. **The recovery logic rests on untested calls.**  "Drive to the hall,
   then the kitchen, then dock" needs `gotoPoint` (never sent) or a
   zone-clean stand-in (never tried).  Resuming an interrupted run needs
   to know what was done (`getPathData`, `getCleanRecords` — unclear).
   v1 must work without them: stop, report, ask a human.  (2026-09-28:
   `gotoPoint` works, and the home route is built, §9.)
4. **Reverse-engineered protocol from an unmerged python-kasa branch.**  A
   firmware update can break everything.  Vendor the transport, keep the robot's
   egress closed when not updating.  (2026-09-28: the family will not be
   given the Tapo app, so if a firmware update breaks the protocol, they
   have nothing to fall back on until it is fixed here.)
5. **Not on the router.**  Python on OpenWrt is possible (`python3` is in
   the package feed), but python-kasa pulls in `aiohttp`, `cryptography`,
   `mashumaro` and friends; not all are packaged, pip-building them on the
   router is painful, and flash/RAM on a home router are tight.  Rewriting
   in C means reimplementing TPAP/SPAKE2+ — out of the question.  The
   router does networking; the daemon runs on a real box (§6).

## 1. Scope

Two front ends, same features: a **CLI** (for the owner, scripts, tab
completion on room names) and a **web UI** (for the family).  Neither is
second-class; both go through the same HTTP API or the same in-process
engine.

In: start a run (rooms + mode), stop / send home, status, battery/base
warnings, event log, map with the recent tracks (max age, vacuum / mop /
movement checkboxes), the home rules below, notifications.  One robot.

Not yet: schedules, consumables, settings, map editing.  Out:
multi-robot.  The family does not use the Tapo app, and the app has
shown the robot offline since its egress was closed (2026-09-26), so the
long-term aim is to make the app unnecessary (README).

## 2. Components

One repository, one Python package, three entry points.  Split into
"generic library" and "our home" later only if someone else wants the
library; config already carries everything home-specific.

```
opentapovac/
  robot.py      thin async wrapper over python-kasa: connect, query,
                error-checked send (-3002 and empty replies become exceptions)
  payloads.py   THE flag -> payload table (mode, suction, water, passes)
  rooms.py      id <-> name <-> alias resolution, rooms cache
  plan.py       rooms + mode + home rules -> ordered list of Steps
  monitor.py    pure state machine: (state, observation) -> (state, events,
                actions).  No I/O, fed recorded logs in tests
  engine.py     runs a plan: owns the robot connection, polls, feeds the
                monitor, executes actions, emits events, waits for humans
  events.py     event log (sqlite or jsonl), timestamps in UTC, shown in
                Europe/Oslo
  notify.py     later: ntfy / desktop / email, pluggable
  mapimg.py     map + track rendering (was the tapo-render-map.py prototype)
  web/          small server + one page, no JS build step
  cli.py        opentapovac clean|answer|status|stop|home|pause|resume|
                goto|rooms|log|map|render-map|serve
```

**Engine is the only thing that talks to the robot.**  The daemon is
"engine + web + HTTP API".  Standalone CLI is "engine in-process": the
same code, blocking until the plan is done, prompts on the terminal
instead of in the browser.

### CLI vs daemon

* `opentapovac clean ...` checks for a daemon (socket/URL in config).  If
  found: submit, print the job id, return.  `--wait` follows the event
  stream until the job ends.  If not found: run standalone, blocking
  (it has to — nothing else will watch the robot).
* Two engines against one robot must not happen: the daemon holds a lock;
  standalone refuses to start if the daemon answers.
* This answers the open question in the old spec: blocking only in
  standalone, or on request.

## 3. Plans, steps and home rules

A job is a list of **Steps**, built by `plan.py` from the request and the
config:

* `Run(rooms=[...], per-room settings)` — one `runCleanTask`.
* `HumanCarry(to=room)` — ask a human to carry the robot, wait for "done".
* `VerifyPosition(room)` — after relocation, check `real_vac_coor` is
  inside the room's pixels in `getMapData`.  Fail → pause + ask.
* `Home()` — `setSwitchCharge`, with the recovery policy (§4).

Rules, all from config:

* `order.first: [bedroom 1, outer hall]`, `order.last: [kjøkken]`.
  Sorted into one multi-room run where possible (fewer trips home, fewer
  homing crossings — see the doorstep notes in the old spec).
* `carry_in` rooms (bedroom 2): must be carried *in*; own Run, preceded
  by HumanCarry + VerifyPosition.  `carry_out` rooms (living room): the
  robot gets in, but must be carried out before going home — monitor pauses
  when the robot wants the dock (`recharge_status` 1 / status 4) and asks.
  A room can be both.  Not yet mapped: the bathroom and the attic,
  probably carry rooms as well.
* Stairs (3) refused without `--force`.
* Vac-then-mop across several rooms: in the one such run so far
  (bedroom 1 + kitchen, 2026-09-25, same `clean_type` 3 for both) the
  robot vacuumed both rooms, then mopped both; later ones vacuumed only
  the first (see "two runs" in §9).  Mixed `clean_type`s per
  room are robot test 2 in the old spec, still to do.

Human waits have a timeout (config).  On timeout the job keeps waiting
(with the robot paused, if the question is a carry) and a notification
says so; it never proceeds on its own.  Only "send it again?" is dropped
on timeout: the job goes on without sending the run again.  A job ended
while waiting (Home, goto, an error) resumes the robot first, as a pause
would otherwise outlive the job.  It stays paused when the job ended
with a stop, a skip or a failed position check, and when the robot was
last seen on the base, where a resume could take it off again.

## 4. Monitor and recovery

The monitor is the old spec's monitor loop, plus relocation, as one state
machine.  Observations: `getVacStatus`, `getCleanStatus`, `getBatteryInfo`,
`getBaseStatus`, position.  Actions it may return: `pause`, `resume`,
`home`, `stop`, `ask_human(msg, choices)`, `notify(level, msg)`.

Dock not found (err 21):

1. Robot **not** in the dock room (position vs polygons): one `Home()`
   retry.  If it fails and waypoints are configured and `gotoPoint` is
   verified: go to each waypoint (`hall`, then `kjøkken`), then `Home()`.
   Otherwise ask a human.
2. Robot **in** the dock room: ask a human — "check the dock's power
   (shared socket) and chairs in the way", with a "done, retry" button.
3. Interrupted run: record which rooms of the plan were finished (status
   sequence + per-room track from `getPathData`, if that works) and offer
   "queue the rest" as a button.  Not automatic in v1.

As built (§9), the home route starts at once, without a `Home()` retry,
and an interrupted run is offered again as a whole.

Relocation watchdog: as in the old spec (pause, ask, turn-on-the-spot,
give up after N).  Refuse to start on an unlocked map or with
`auto_change_map` on.

## 5. Web UI

One page, phones first.

* Preset buttons from config ("Halls + kitchen + bedroom 1"), then one
  button per room.
* Mode selector: vac / vac+mop / vac then mop / mop.  Default in config.
* Big red "Stop", and "Return to dock" next to it.
* Status box: state in words, battery, water, current job and step.
  When the engine waits for a human: the question and its buttons,
  prominent.
* Log: last N events, Oslo time.
* Map: PNG of the last `getMapData` + `getPathData`, "reload" button.
  The app's cleaned-area overlay needs the cleaned-area data, which we
  may not have — v1 draws the track only.
* Live updates via server-sent events; plain HTML + a little JS
  (htmx or hand-written), no build step.

HTTP API (the CLI uses it too): `POST /jobs`, `GET /jobs/{id}`,
`POST /jobs/{id}/answer`, `POST /stop`, `POST /home`, `POST /pause`, `POST /resume`,
`GET /status`, `GET /events`
(SSE), `GET /map.png?max_age=HOURS&show=vac,mop,move`, `POST /map/refresh`,
`GET /map.json` (pixel ↔ mm), `POST /goto` (`{x, y}` in map mm or `{room}`;
gotoPoint).

Framework: aiohttp (python-kasa already depends on it) or Starlette.
Lean: aiohttp, one dependency less.

## 6. Where it runs, networking, auth

The daemon must reach 10.47.128.10:4433.  Options:

| Host | Reach robot | Family reaches UI | Notes |
|---|---|---|---|
| Box at home (a family member's server) | LAN, trivial | home wifi; outside: needs tunnel | best robustness; depends on that box |
| Own server elsewhere (Ubuntu/puppet or NixOS) | WireGuard **from the router to the server** | public HTTPS + auth, no VPN on phones | router dials out, so dynamic IPv6/IP doesn't matter (keepalive) |
| Laptop | WireGuard or home wifi | no | dev/test only |

Lean: develop on the laptop; deploy on the NixOS server (NixOS module in the
repo, nice for open source) with the router as a WireGuard *client* of
that server.  Robot traffic then leaves the house,
encrypted; the robot itself is still only reachable on tcp/4433 from the
tunnel.

Auth: reverse proxy (nginx/caddy) with HTTP basic auth or OIDC in front,
the daemon binds to localhost only.  No accounts in the daemon.  Family
gets a bookmark with one shared password (or one per person, for the log).

## 7. Config

`~/.config/opentapovac/config.yaml` (credentials stay in
`~/.config/tapo/credentials.yaml`, or a path the config names):

```yaml
robot: {host: 10.47.128.10, credentials: ~/.config/tapo/credentials.yaml}
timezone: Europe/Oslo
defaults: {mode: vac_then_mop, suction: 2, water: 2, passes: 1}
rooms:            # keyed by robot room name or id; names come from the robot
  "kjøkken": {aliases: [kitchen], dock: true}   # the base's room when the map is unclear
  6: {aliases: [outer hall, ytre gang]}
  "bedroom 2": {carry_in: true}
  "living room": {carry_out: true}
  "stairs": {forbidden: true}
order: {first: ["bedroom 1", 6], last: ["kjøkken"]}
presets:
  - {label: "Halls + kitchen + bedroom 1", rooms: [5, 6, "kjøkken", "bedroom 1"]}
waypoints: {home_route: [hall, kjøkken]}     # lost on the way home: via these, then home
# notify: [{type: ntfy, topic: ...}]     # later, see §10
human_wait_timeout: 15m
```

On another machine the config has `daemon_url`, and `daemon_credentials`:
a file with the `user:` and `pass:` of the proxy's basic auth.  As the
engine lock is per host, the CLI there never starts an engine of its own
without `--no-daemon`.

## 8. Testing

As in the old spec: pytest, tests before code.  Fixtures: the recorded
status logs (not in this repository; copy the relevant ones into
`tests/fixtures/`, scrubbed), the known-good payloads in
`payloads/`, a `getMapData` dump for polygon tests.  A fake
robot (scripted observations) drives the engine end to end, so the web UI
and CLI can be developed without the robot.  Robot tests 1–7 in the old
spec still gate the features that depend on them.

## 9. Milestones

1. Library + standalone CLI (`clean`, `status`, `stop`, `rooms`), monitor
   for the simple cases.  = the old "tapo-clean" spec.  Retires
   `tapo-run-queue.sh`.
2. Daemon + HTTP API + CLI-via-daemon.  Messages on the page only.
3. Web UI, map image.
4. Home rules: ordering, carry-rooms, position check.
5. Recovery with waypoints (done: `home_route`, 2026-09-28).
6. Notifications, deployment (NixOS module / puppet).  The NixOS module
   is done and the daemon runs on a NixOS server (by 2026-09-28);
   notifications are not.

State 2026-09-26: 1–4 are written and tested against a scripted robot and
the recorded 2026-09-24 evening log; read-only calls (status, rooms, map)
were checked against the real robot.  No run has been sent by it yet
(the first went out on 2026-09-26 09:03; field-notes.md).
Where the build differs from the text above:

* **Idle** (safe to send the next run) is 16, or 5/6 held for `settle`
  (60 s), not "5/6 seen twice": in the evening log the robot sat at 5 for
  ~30 s after coming home and then went on to wash the mop.  Before a
  send, standby (0) without an error, held as long, also counts, with a
  warning — the robot reported standby on an unpowered dock on
  2026-09-26.  During a run it does not: the robot also stands in standby
  off the dock (at a doorstep, waiting to be carried), so there it counts
  only as giving up, after `gave_up_after`.  A run that goes back to the
  base without ever cleaning fails after `start_timeout`.
  With `no_idle_wait` (someone is next to the robot), standby or sleep
  counts at once, also lifted (err 4), where it would otherwise wait for
  its button; any other error still waits.  Charging still settles.
  Only the wait before the job's first send (after a carry to another
  floor too), and not for a queued job, which may run when nobody is
  there.  If the robot refuses the run with err 4
  pending, the start timeout says to press its button.
* **Lifted into standby asks a human** (`lifted_standby`), in any run:
  standby with err 4 goes on only once the robot's button is pressed
  (2026-09-26: carried after the run, it sat there 5 minutes and the job
  failed as "gave up").  While the question is open, standby doesn't
  count as giving up; it is seen answered once the robot leaves standby
  (it goes on, or it was put on the base).  Asked once per lift; the
  robot is not paused for it, and the walk home from the base's room
  still sends it on home once it is put down.
* **Err 21 is not the end of the job**: the robot went home by itself
  ~90 s later once (2026-09-25); on 2026-09-26 it was carried to the dock
  after ~40 s and then ended the run there, unfinished.  Standby during a
  run counts as given up only after `gave_up_after` (300 s); a run that
  ends after err 21 without going out again is reported as maybe
  unfinished (alert).
* **What the robot left undone is sent again, once** (`redo_missed`,
  on by default), and only once its task really ended (a new clean
  record: a charge mid-run that looks like the end leaves none):
  * a missed mop pass, as mop only for the rooms that were to be
    mopped.  Missed means seen cleaning, never with the mop on, every
    mop read answered, and 100 % reached (2026-09-28: vacuumed to 100 %,
    washed the mop, ended).  Below 100 % a human most likely stopped it
    from the app or its button: only a warning.  `getMopState` is read
    on every poll while cleaning for this.
  * an unfinished run (ended after losing the dock) as a whole, which
    rooms were done being unknown, but only if a human answers "again":
    being carried to the dock ends a run the same way.
  Not with the battery under 30 % or, for mopping, the water tank
  empty.  A skipped vacuum pass is only warned about: the floor is
  mopped by then.
* **Vacuum then mop in several rooms is two runs** (`split_passes`), as
  in one run only the first room was vacuumed, several times on
  2026-12-16; why is unknown (two rooms were, on 2026-09-25).  Not for
  carry rooms or without a base.
* **Thorough is one run per mop pass:** the vacuuming of all the rooms as
  one run, then room by room a wet run (`WATER_MAX`) and one with the
  water off (`WATER_DAMP`, 0): the mop is washed at the base before
  each pass, and the floor is wiped dry while still wet.  Sequenced
  here, not by the robot: its own `clean_number` 2 neither washes in
  between nor changes the water.  A mop run with the water off is
  untried on the robot.  `passes` counts these runs.  Carry rooms and maps
  without a base keep one run, mopping twice with the most water.
* **A run that left no record, below 100 %, is waited for** when another
  is to follow: on the base for more than `settle` it may only be
  recharging, and the mopping would start on a half-vacuumed floor.
  After `idle_timeout` without cleaning the job asks whether to go on
  without.
* **Each room is checked after a run** (`coverage.py`): the floor within
  15 cm of the cleaning points of that run and pass, of the room's pixels
  outside the no-go zones.  On 2026-12-16 rooms that were done came to
  68–74 %, missed ones to 0–8 %.
  * Under `missed_below` (25 %) is missed, and sent again once, before
    the next run.  By itself only at the robot's own 100 %: below that a
    human most likely stopped it, as above, so one is asked.  A second try
    that fails costs the job nothing more, unless the robot is stranded
    off the base.  Not for carry rooms, and not to vacuum after the
    mopping.  The mop pass missing altogether from a
    combined run is the monitor's, above.
  * Under `blocked_below` (70 %) of the room's usual share, or
    `blocked_below_map` (50 %) of the room until that is known, is an
    alert: something in the way.  Not sent again, as it would still be.
    The shares are kept in `coverage.jsonl`, the low ones too, so a room
    that stays refurnished becomes the usual.
  * The points the robot still has from before the job are left out, and
    without a track, or a record of a finished run, nothing is concluded,
    nor of a run a human cut short ("skip", "room done").
    A position the robot has wrong makes the figures wrong.
* **Lost on the way home** (err 21, standing in standby): at once, no
  `Home()` retry first, the robot goes by `gotoPoint` to a floor spot in
  each room of the home route, then gets `setSwitchCharge`.  The room it
  is lost in (the last track point; at a doorway the lowest room id with
  a route) may name its own, `rooms: {X: {home_route: [...]}}`, `[]` for
  none.  Forbidden rooms and spots in no-go zones are left out.
  * A waypoint is reached with the robot within 40 cm of it, or back in
    standby after going (status 11).  Not reached within
    `waypoint_timeout` (3 min, counted from the last poll that saw it
    going): an alert.
  * Anything else ends the guide: heading home or cleaning by itself,
    remote control or a pause (a human), lifted, another status; so do
    Stop, Home and goto.  Not while a question is open or in a carry run.
  * Once until the robot is seen at the base, and at most 3 times a day.
    The watcher looks every `poll_interval` while guiding.  Jobs and runs
    from the app alike.
  * A run that lost the dock only after reaching 100 % is not
    "unfinished".
* **A queue**: a job submitted while one runs waits its turn (`/status`
  lists `queue`); the next starts only when the current one ended done.
  A stopped or failed job (Stop, Home, goto, an error) drops the queue,
  since a human stepped in or something is wrong.  Kept in memory only:
  a daemon restart loses it.
* **Stop** is the app's stop payload (protocol.md); the robot has been
  seen heading home ~20 s later, perhaps by itself.  A stop while one is on its way is not sent again:
  it ends any job started meanwhile and waits for that one.  On the page,
  Stop and Home each disable themselves until the daemon replies to them
  (35 s at most).  **Home** (`setSwitchCharge`, from the app, works
  since 2026-09-28) ends the current job first (its monitor would take the
  trip home for the end of the run and might send the rest again), and
  so does a goto: a human steers the robot then.
* The web page selects rooms and then starts; the presets start at once.
* **Carry rooms go first**: each gets a run of its own, before the
  multi-room run, since whoever pressed the button is most likely still
  around.
* **Paused for a carry** (`pause_for_carry`, on by default): unpaused,
  the robot gives up the run quickly at a high doorstep and forgets
  where it has cleaned.  So when a carry question goes up the engine
  sends `setRobotPause`, and resumes the robot once the question is
  answered or it is seen lifted and put down.  If it is still paused or
  in standby a minute after the resume, an alert says to press its
  button (resume from standby with err 4 did nothing on 2026-09-26).
  A pause sent by hand while a carry question is open counts as this
  one, and so does a resume by hand: the engine doesn't resume it again.
  Carry runs are polled every `carry_poll_interval` (5 s), to pause it
  before it gives up.  The engine keeps watching the robot while a
  question is open (standby then doesn't count as giving up).  A carry-in run is sent from the dock like
  any other, so the mops go on first; the question comes when the robot
  leaves the base, and again each time it leaves it mid-run (after a mop
  wash, say).  The robot stops at the doorstep by itself (2026-09-25).  A
  carry-in room asked for later than first gets a warning.  In a
  `carry_out` run the question comes once per trip home (status 4, or
  `recharge_status` 1 away from the base).  Seeing the robot lifted
  (err 4) and put down answers the question as "done"; "skip" (carry-in)
  and "room done" (carry-out) stop that run and go on with the next, the
  robot left where it stands, not resumed.  A carry-out room is re-entered
  after a mid-run mop wash, each trip home another carry: "room done"
  ends that, answered before it is lifted and put down (which answers "done").
  After "room done" the robot is inside a room it can't leave, and in
  standby, which would pass as idle: the job waits until it is seen on
  the base (`carry_back`; "send it home" sends it there), or someone answers "go on" (an unpowered base
  never shows).  If it heads home by itself after the stop, it is paused
  once, unless it has been lifted.  Untried on the robot.
* **VerifyPosition is not a step of its own**: `real_vac_coor` reads
  (0, 0) while docked, so the check is made during the run, once the robot
  has been cleaning, not relocating, for `verify_after` (60 s) after the
  carry.  Any pixel of the room within 15 cm of the position passes;
  another room's pixels stop the run (the app's stop payload) and fail the
  job; no room at all (wall, (0, 0)) is only a warning.
* **Human wait timeout** raises an alert and keeps waiting (but for
  "send it again?", §3); the job is "waiting" until answered or stopped.  `opentapovac answer`, the web
  page, and the terminal of a standalone or `--wait` clean all answer.
* Extra endpoints: `GET /ping`, `GET /rooms`, `POST /rooms/refresh`,
  `POST /maps/ID/use` and `/lock`; `/map.png`, `/map.json` and
  `/map/refresh` take `?map=ID`.
* **Several maps** (`maps.py`): room ids are small integers on every
  map, so the rooms are kept per map, and the current map is always what
  the robot says (it can be changed in the app).  The map with the base
  (`is_base_exist`) is the default, and the config's `rooms`, `order` and
  `presets` are its.
  * A job for a map without a base: the map is switched as the question
    "carry the robot there" goes up, so it is right when the robot is put
    down; cancelled with the robot still on the base, it is switched back.
    The run is sent after "done", not from the base; carried back down
    before it was sent, the question is asked again.
  * Started with its own button after the carry (with or without "done"),
    the robot's run is taken for the whole job: followed and recorded, and
    nothing more is sent.  Not if it was last seen on the base; contact
    lost since then counts as carried, as the coverage may be poor where
    it is put down.  A wrong guess only follows a run, it sends nothing.
  * For the same reason, after the carry the maps are read for up to
    `start_timeout`, and a run whose reply was lost is sent again if the
    robot is seen standing still at the next look.
  * Right before every run the map is read again, and a job whose map is
    gone or no longer the current one fails; a run for another floor is
    never sent from the base.
  * Without a base, standing still (standby or sleeping, no error, held
    for `settle`) after cleaning is the end of a run, with an alert if the
    robot has no new clean record of it; there is no guide
    home, no watch on the base's room, and Home is refused.
  * Once a run there is over and the robot stands still, the map with the
    base is switched to, before the robot is carried down: it has to get
    onto the base by itself, and with the other map it went searching
    (2026-12-16).  The same when a job for the house finds it upstairs.
    Not before a run: it may be about to be started there.  So only once
    it has been seen cleaning on that map, and outside jobs only after
    standing still for `settle` without an error.  The alert to carry it
    down comes once the switch has worked.
  * With the map switched back, the map no longer tells that the robot is
    still upstairs.  That is remembered until it is seen on the base (or
    someone answers "go on"), also over a restart (`floor.json` in the
    state directory), so that a job for the house asks for the carry.
  * Coming back to the base switches to its map, too, also outside jobs and
    when the daemon starts with the robot there; tried again until it works.
    Switched by hand while on the base, it is left alone: someone is about
    to carry the robot.
  * A recorded track says which map it is on; older ones count as the
    base's.
* **Track and clean records are kept** (`tracks.py`): the robot's track
  was cleared mid-run on 2026-09-26 (14 points left of a 25-minute run),
  so every status poll also fetches the new track points (`getPathData`
  from `start_pos`, which returns only the points from there on).  After
  each run, `getCleanRecords` is read and new records go to
  `clean-records.jsonl` and the log.  Outside jobs the daemon checks the
  status every `watch_interval` (60 s) and records runs from the app the
  same way.

## 10. Decisions (2026-09-26)

* **Own daemon**, not Home Assistant — but keep a later move to HA cheap:
  `robot`, `rooms`, `plan`, `monitor` and `engine` must not import
  anything from `web/` or `cli.py`, and must not assume they own the
  event loop.  An HA custom integration could then wrap the engine, or
  HA could just drive the daemon's HTTP API.
* **Name:** OpenTapoVac (package `opentapovac`).  `tapovac` was too
  generic and sounded official.  The README says up front that this is
  not open firmware.
* **License:** AGPL-3.0-or-later.  Compatible with python-kasa's
  GPL-3.0-or-later.
* **Host:** later.  Development and testing from the laptop, over the
  home wifi or WireGuard.  §6 stays as background.  (By 2026-09-28: a
  NixOS server, §9.)
* **Notifications:** later.  v1 shows messages on the web page (and in
  the CLI) only; `notify.py` waits.
* **python-kasa:** a release from PyPI (0.10.2), with the TPAP transport
  vendored as `src/opentapovac/_tpap.py` (and its tests as
  `tests/test_tpap.py`), taken from `<python-kasa checkout>`, branch
  `tpap-rv50-tls-fix` at 6ed51c7.  `KasaRobot` builds python-kasa's
  `SmartProtocol` on that transport itself, skipping device detection,
  which needs `DeviceEncryptionType.Tpap`.  Decided 2026-09-27 over
  publishing a python-kasa fork on PyPI (which would clash with
  python-kasa on the `kasa` import) and over the git dependency (which
  PyPI refuses).  Drop `_tpap.py` once a python-kasa release has TPAP.
  State on 2026-09-26:
  upstream is active (commits weekly, last 2026-09-18) but has not
  released since 0.10.2 (2025-02).  TPAP is ZeliardM's PR
  <https://github.com/python-kasa/python-kasa/pull/1592>: open, mergeable,
  review required, updated 2026-09-24.  Our branch is that PR plus one
  commit, e3338d0 ("Keep TPAP on https if in-band discover says
  tls=0"), which is on the tobixen fork but not offered to the PR yet.
  v1 needs no further library changes: rooms, maps and `runCleanTask`
  go through raw queries.  Room cleaning in python-kasa's `Clean` module
  is a possible later upstream contribution.
* **Ramp:** three months away at least, maybe never.  So the carry flow
  in §3 is real work, not a stop-gap: milestone 4 stays.
