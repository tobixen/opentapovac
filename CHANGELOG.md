# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project should adhere to [Semantic Versioning](https://semver.org/spec/v2.0.0.html) - except, for pre-releases PEP440 takes precedence.

## Unreleased

### Added

* Several maps (floors), each with its own rooms: a job for a floor
  without the base (`--map`, or its rooms on the web page) switches the
  robot's map and asks for it to be carried there (it can be started with
  its own button, too), and the map is switched back when it is done, so
  that it finds its way to the base once carried down.  The web page
  shows every map, and can switch and lock them.
* After each run the log says how much of each room was covered.  A room
  the robot missed is sent again, once, and an alert comes when much less
  of a room than usual was covered (something in the way).
* Thorough cleaning (`--thorough`, a checkbox on the web page): mops
  each room twice, first with extra water, then with the water off, and sends
  the robot back to the base to wash the mop before each pass.
* The log names who sent each command (login, address and browser), and
  warns when the robot leaves the base without a command from here.
* Going home from the base's room and leaving it, the robot is paused and
  someone is asked to carry it back; it goes on home once put down.  When
  the map puts the base on a room border, `dock: true` in the room config
  says which room it is.
* `opentapovac status` and the web page show the robot's clock offset
  and its quiet hours (do-not-disturb) in the house's time, with the time
  until they start or end, and a run starting inside the quiet hours
  warns: the robot is then likely silent and does not empty the bin.
* The carry-out question takes "room done": the robot is stopped, to be
  carried to the dock, and the job goes on with the next run once it is
  there, instead of a carry on every trip home after a mid-run mop wash.
* The progress line gives the position the robot reports
  (`real_vac_coor`), and its room when that is not the track's: a wrong
  position points at mislocalization, a right one and a wrong route at
  the robot's own planner.

* `opentapovac clean --no-idle-wait`, for someone next to the robot:
  the run is sent at once to a robot in standby, also one that was
  lifted (err 4) and would otherwise wait for its button.  Any other
  error still waits, and so do the job's later runs and a queued job.
* The CLI can log in to a daemon behind a reverse proxy with basic auth
  (`daemon_credentials` in the config), so no ssh tunnel is needed.

### Changed

* The CLI no longer talks to the robot by itself when the daemon refuses
  the login (HTTP 401), or when `daemon_url` is on another machine and
  does not answer: that is an error now, unless `--no-daemon` is given.
* Passwords in the credentials files are read as written: `0123` and
  `yes` need no quotes.
* "Vacuum then mop" in several rooms is sent as two runs, as the robot
  has skipped the vacuuming in all but the first room (`split_passes`).
* `goto ROOM`, and the rooms of the `home_route` when the robot is lost
  on the way home, go to the spot of the room farthest from its walls,
  not to the one nearest its centre, which in an L-shaped room could be
  next to a wall.

### Fixed

* A run that the robot reports as "going to a point" the whole time, as
  it did on 2026-12-19, is no longer failed as not started; the mop run
  of "vacuum then mop" was then never sent.
* Reading the map while the robot is on another floor no longer replaces
  the rooms of the house.
* A run from the app just after a job that never got going is no longer
  recorded in the track of the job before it.
* A robot without a map (seen on another floor) no longer crashes the
  watcher when it tries to guide it home, nor goto and the map page.
* A robot paused for a carry no longer stays paused when the job ends
  without one (Home, goto, an error): it is resumed first, unless the job
  ended with a stop, a skip or a failed position check, or the robot was
  last seen on the base.
* A robot lifted into standby (err 4) during a run no longer fails the
  job as "robot gave up" after 5 minutes: the job asks for someone to put
  it down and press its button, and goes on once it moves again or is
  put on the base.
* A pause or resume sent by hand during a carry question counts as the
  carry's: a robot paused by hand is resumed once it is carried, and one
  resumed by hand is not sent another resume.
* A job queued behind another records the robot's last moves after that
  one ended (a mop wash, say) in the earlier job's track, not its own.
* Waiting for a job that was stopped before it got going no longer
  raises an error.
* The web page's Stop and "Return to dock" buttons show that a press
  landed ("Stopping…", "Sending home…") and take no more presses until
  the daemon replies, and a stop pressed while one is on its way is not
  sent or logged again.
* The map no longer draws the robot moving through walls and outside the
  house: after a sub-path marker the robot may record points counted from
  (0, 0) until it finds itself on the map, then jump to its real place.
  Those points are left out, and no line is drawn across a jump.

## 0.1.0 - 2026-09-28

Initial release.  See the [README](README.md) for what it does.
