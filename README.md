# OpenTapoVac

Disclaimer: parts of this file are AI-generated (Claude Opus 5.5), but all of it has been reviewed by a human.

Local control of a TP-Link Tapo robot vacuum (developed against the
RV50 Pro Omni): a daemon, a command-line tool and a small web page for
day-to-day cleaning, with house-specific rules kept in a config file.

## Background

I was not doing my research properly, and ended up with the RV50 Pro
Omni robot vacuum.  I learned a few things about this device:

* The robot itself is quite decent.
* The software does not work out very well in my home.  The firmware seems to be quite buggy; it's frequently doing weird things, particularly it has the tendency to not find the way back to the dock - sometimes searching the whole house without success even if the dock is very visible on the map.  It's also aborting the whole run (e.g. "wash and then mop all the rooms") midway without any way to resume if anything goes wrong.  It frequently needs to look around to "find my position", and it's not reliably finding the position.
* The firmware is locked down - not possible to fix it, hack it, nor replace it with Valetudo - we're stuck with the vendor-provided firmware.  Hence, the "Open" part of this project is limited to the client-side software; this is not open firmware.
* The robot has problems with doorsteps.
* It is possible to reverse-engineer the cellphone app, and it is possible to control the device from the local network (see also [python-kasa PR #1592](https://github.com/python-kasa/python-kasa/pull/1592)).
* Apparently, if only using the robot in the late nights and early mornings, it will never empty the dust container - and it seems that the water container in the robot won't be refilled.  Its clock was an hour off (UTC+1 while Oslo was on summer time), which pushed the quiet hours into the morning - it stayed that way with its internet access open, so either it doesn't handle DST or it holds a fixed UTC+1.

This project has a few goals:

* Make workarounds for many of the issues found in the software
* Make a CLI for me
* Make a web interface for my family
* Leave enough documentation in the project that the AI can do everything that can be done from the app, if not more.

## Status

"It seems to work" with my 'bot and my home.  It has a daemon, a command-line tool and a web page.  There are still some planned features that are missing.  At the start I had the idea that there was no point trying to replace the app - just make an interface suitable for daily routines and for working around all the problems encountered.  However, the app stopped working the moment I closed the egress for the vacuum, and I do find it a lot easier to do things from the laptop than from a cellphone app - so the long-term design goal now is to make the cellphone app completely obsolete.

## Installation

From PyPI:

```
pipx install opentapovac     # or: uv tool install opentapovac
```

From a checkout:

```
make install
```

(This auto-detects `uv`, `pipx`, or `pip` and does the right thing.)
Tab completion for bash and zsh comes with it; bash needs the
`bash-completion` package.

TPAP support is not in a python-kasa release yet, so the package carries
its own copy of the TPAP transport from the python-kasa PR branch
(`src/opentapovac/_tpap.py`, see docs/design.md, "Decisions") and runs it
on a released python-kasa.

### NixOS

`nix/package.nix` builds the package and `nix/module.nix` runs the daemon as `services.opentapovac`:

```nix
imports = [ "${opentapovac-src}/nix/module.nix" ];
services.opentapovac = {
  enable = true;
  credentialsFile = "/etc/opentapovac/credentials.yaml";  # user: / pass:
  settings = { robot.host = "192.0.2.10"; timezone = "Europe/Oslo"; };
};
```

`settings` is the config file below, as Nix.  The daemon binds to
localhost; put nginx with authentication in front of it.

## Configuration

`~/.config/opentapovac/config.yaml`; the account password stays in
`~/.config/tapo/credentials.yaml` (`user:` and `pass:`, mode 0600), or in
`$KASA_USERNAME`/`$KASA_PASSWORD`.  A minimal config:

```yaml
robot: {host: 192.0.2.10}
timezone: Europe/Oslo
defaults: {mode: vac_then_mop, suction: 2, water: 2, passes: 1}
rooms:                       # keyed by the robot's room name or id
  "kjøkken": {aliases: [kitchen], dock: true}  # the base's room, if the map can't tell
  6: {aliases: [outer hall]}
  stairs: {forbidden: true}  # refused without --force
  "bedroom 2": {carry_in: true}    # can't get in by itself
  "living room": {carry_out: true} # can't get out by itself
  "boys room": {home_route: [kjøkken]}  # lost here: this route instead
order: {first: ["bedroom 1", 6], last: ["kjøkken"]}  # within a run
presets:
  - {label: "Halls + kitchen", rooms: [5, 6, "kjøkken"]}
waypoints: {home_route: [hall, kjøkken]}  # lost on the way home: via these, then home
waypoint_timeout: 3m         # a waypoint not reached in this long: an alert
listen: 127.0.0.1:8765       # the daemon
human_wait_timeout: 15m      # then an alert; it keeps waiting
```

Room names come from the robot; `opentapovac rooms --refresh` reads them.
With several maps (floors), the above is for the one with the base; the
others go by their name in the app:

```yaml
maps:
  attic: {rooms: {1: {aliases: [junk room]}}, defaults: {mode: vac}}
```
The poll interval and the monitor's timeouts can be set under `monitor:`
(see `src/opentapovac/config.py`).

## Usage

Run `opentapovac --help`, or `opentapovac COMMAND --help`, for the full
list of options.

```
opentapovac clean kitchen "outer hall"      # one run, rooms in this order
opentapovac clean --mop --sequential hall 6 # one run per room
opentapovac clean --thorough kitchen        # mop twice: wet, then dry
opentapovac clean --no-idle-wait kitchen    # standing next to it: send at once
opentapovac status | stop | home | rooms | log
opentapovac answer done                     # "carry the robot into ..."
opentapovac map map.png                     # map with the last 12 h of tracks
opentapovac clean --map attic 1             # on another floor, see below
opentapovac goto hall | goto 4100 3000      # send it to a room or a point (mm)
opentapovac pause | resume
opentapovac serve                           # the daemon and the web page
```

Without a daemon, `clean` blocks until the robot is back on the dock and
reports what happens on the way (stuck, dock not found, relocation, empty
water tank).  With a daemon running, every command goes through it and
`clean` returns at once; `--wait` follows the job.  A job started while
another runs is queued and runs in turn; Stop, or a job that fails or is
stopped, drops the queue.

A run goes out once the robot is idle: back on the base for a minute,
or in standby without an error.  Lifted (error 4, after it has been
carried) it waits for its button.  Standing next to the robot,
`--no-idle-wait` (`"no_idle_wait": true` to the daemon's `/jobs`) sends
the run at once to a robot in standby, lifted or not; with any other
error (stuck, say) it still waits.  It holds for the job's first run
only, and not for a job that has to queue: by then nobody may be there.

While the robot works, a progress line comes every minute (percent done,
vacuuming or mopping, room, the position the robot reports with its room
when that differs, battery), with a warning when a vacuum pass
is skipped or the robot makes no progress for five minutes.  After a
relocation, a "position found" line says which room the robot now
thinks it is in.

"Vacuum then mop" in several rooms goes out as two runs, one that
vacuums all the rooms and one that mops them all: left to one run, the
robot has vacuumed only the first room.  `split_passes: false` in the
config turns this off.  `--thorough` ("Thorough" on the web page,
`thorough: true` in a preset) mops each room twice before the next
one, first with the most water, then with the water off, each pass a run of
its own so that the robot washes the mop at the base in between.  It
takes two trips to the base per room.  `--passes` (or `passes` in the
defaults, if above 2) sets how many such runs a room gets, the first
one wet; the vacuuming then has the default passes.

After each run the recorded track is compared with the map, and the log
says how many square metres of each room were covered.  Rooms the robot
missed (under a quarter covered) are sent again, once, the vacuuming
before the mopping starts; an alert says if that didn't help.  If the
robot ended the run below 100 %, the job asks first, as somebody may
have stopped it.  An alert
also comes when it covered much less of a room than it usually does:
something is likely in the way.  "Usually" is the median of the last
ten passes; until there are three, half of the room on the map is the
limit.  (`missed_below`, `blocked_below`, `blocked_below_map` in the
config.)

When the robot ends a run without its mop pass, the mopping is sent
once more; when it leaves a run unfinished, the job asks whether to send
it again.  Nothing is sent again with the battery low or the water tank
empty.  `redo_missed: false` in the config turns it all off.

Lost on the way home ("dock not found"), the robot is guided room by
room along the configured route (`waypoints: {home_route: [...]}`, or a
room's own `home_route`), then sent home.  `goto` does the same by hand:
it sends the robot to a floor spot in a room, or to a point, outside the
no-go zones.  Like Stop and Home, it ends the current job.

Going home from the room the base stands in (from the map, or the
room with `dock: true` when the base is on a border), the robot
has no reason to leave that room.  If it does, and is more than 30 cm
from any part of the room on two looks in a row, it is paused and an
alert asks for it to be carried back; once lifted and put down it is
sent on home.  Carried onto the base, it is left be.  Resumed by hand
instead (its button, the app, or Home here), it is not paused again on
that trip.

### Several floors

Each of the robot's maps has its own rooms, and a job is for one map.
For a map without the base ("delete dock" on it in the app), the job
switches the robot to that map and asks someone to carry it there; press
"done" once it is put down, or start the robot with its own button.  The
button cleans the whole map with the robot's own settings, not the job's.
The run is over when the robot stands still.
There is no base to wash the mop or fit it at, so the mode is "vacuum and
mop" unless told otherwise, the mop should be wet when it leaves the
base, and "vacuum then mop" takes `--force`.

When the run is over the map is switched back, and a message says so.
Then carry the robot down, put it down near the base and press its home
button, or "Return to dock" on the web page.  To finish a run up there
that stopped early, press "Use this map" on that floor's map first.  A
job for the house, sent before the robot is back on the base, switches
the map if needed and asks for the robot to be carried down first.
`opentapovac use-map NAME`, or "Use this map" on the web page, switches
by hand.

## The web page

`opentapovac serve` also serves a web page for day-to-day runs: buttons
for the rooms and the presets, the mode, Stop and "Return to dock", the
status, the event log, questions to answer, and the map.  Tapping the map
sends the robot there.  The map shows the tracks of the last 12 hours,
mopping in its own colour, with checkboxes for vacuuming, mopping and
movement.  The version is shown next to the title.

The robot keeps only a short track and clears it now and then, so the
daemon fetches it while a run goes on, also for runs started from the
app, and keeps it in `~/.local/state/opentapovac/tracks/`, with the robot's
own clean records (time, area, mop washes) in `clean-records.jsonl` next
to it.  The map shows the recorded tracks of the last 12 hours
(`opentapovac map --max-age HOURS`).

The daemon binds to localhost.  To reach the web page from phones, put a
reverse proxy with authentication in front of it; the daemon has no
accounts of its own.  Name the proxy's host in `allowed_hosts:` in the
config: the daemon answers only to localhost and the names listed there,
and takes POSTs only as JSON from its own origin, so other web pages can't
drive the robot through your browser.

The CLI on another machine goes through the same proxy.  In its config:

```yaml
daemon_url: https://vacuum.example.com
daemon_credentials: ~/.config/opentapovac/daemon.yaml   # user: / pass:, mode 0600
```

The password is sent to that URL only (not to another `--daemon`), over
https, or plain http to localhost for a tunnel.  When a daemon on another
machine refuses the login or does not answer, that is an error: the CLI
does not go on to talk to the robot by itself then.  `--no-daemon` makes
it do so.

The log names who sent each command: the proxy's basic-auth user (so give
each person a login of their own; it is trusted only from a basic-auth
proxy), the address and the browser.  The address is the proxy's
`X-Real-IP` when the request comes from localhost, so the proxy must set
it (nginx: `proxy_set_header X-Real-IP $remote_addr;`, which NixOS's
`recommendedProxySettings` does).  Everyone who can open the web page
sees these.  Outside jobs, the robot leaving the base with no command
sent from here in the last few minutes (the app, a schedule, the robot
itself or a human hand) is logged as a warning.

A carry room gets a run of its own, before the others.  For a
`carry_in` room the run starts from the dock as usual (so the mops go on
first), and the job asks someone to carry the robot in when it leaves
the base; the robot waits at the doorstep.  A minute after it is put
down the job checks that the robot knows where it is, and stops it if
it thinks it is in another room.  "skip" drops the room and goes on with
the rest.  For a `carry_out` room it asks each time the robot heads for
the dock, and a robot that cleans on after a mop wash goes back into
the room: "room done" stops it there, and the job goes on with the rest
once it has been carried to the dock.  Lifting the robot and putting it down counts as "done".  The question shows on the web page, on the
terminal of a standalone or `--wait` clean, and in `opentapovac status`;
the job waits until someone answers or stops it.  Meanwhile the robot is
paused, so it doesn't give up the run at the doorstep, and resumed once
carried (`pause_for_carry: false` turns this off).

Before a run the robot's map must be locked and "auto change map" off,
since a bad relocation can otherwise overwrite the map; `--force` skips
that check.  The web page has a "Lock" button for an unlocked map.

## Are you using this?  Please say so

The maintainer's interest in this project will likely die the day the robot breaks down.  If you use OpenTapoVac, or would like to, please open an issue or a discussion and say which robot you have.  Knowing there are other users matters, and at some point someone else may need to take over as maintainer.

## License

AGPL-3.0-or-later.  See [LICENSE](LICENSE).
