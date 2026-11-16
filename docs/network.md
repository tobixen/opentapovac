# Tapo vacuum — reaching it from outside the house (plan, 2026-09-24)

*Historical.*  Since written, the robot has moved to an isolated
2.4 GHz network (10.47.128.10).  Kept for the reasoning, which applies
to any setup.  How the router is set up is in its own (private) config
repo, not here.  The robot notes come from the app code and
python-kasa, not from the robot.

## Two networks — check this first

* The robot is on wifi "old ISP wifi", LAN 192.168.1.0/24.
* The OpenWrt router is a different network, with its own WAN.  So it
  is not behind the 192.168.1.x box and cannot reach the robot today.
* Consequence: once the robot has moved, a laptop at home on
  "old ISP wifi" can no longer reach it either.  At home the laptop
  must be on the OpenWrt wifi (or use the tunnel even at home).

Laptop access is for testing only, from one laptop.

**Web control through the cloud: not from TP-Link.**  TP-Link's pages
only mention the Tapo app and voice assistants for the robot vacuums; there
is no browser portal.  The cloud route the app uses (the "thing cloud"
pass-through) is not public.  A web page would have to be our own,
e.g. Home Assistant with the RV50 integration, running at home and
reached over WireGuard — the same path as the laptop.

## A 2.4 GHz network for the robot

What the robot needs from it:

* **WPA2 only, not WPA3 or WPA2/WPA3 transition mode (PMF).**  IoT wifi
  chips often fail on those.  WPA2 matches python-kasa's `wifi join`
  default, `wpa2_psk`.
* Isolated: no access to the LAN, and from outside only the robot's
  tcp/4433, from the LAN and the VPN.
* A fixed address (static lease), 10.47.128.10.

### Closing the egress

The router can let the robot out to the internet, or to the TP-Link
cloud only, and logs what it tries to reach either way.  How to toggle
that lives with the (private) router config.  DNS stays allowed even
with the egress closed, which leaves a DNS exfiltration channel;
accepted.

The cloud names the robot uses (2026-09-29):
`security.iot.i.tplinknbu.com`,
`euw1-device-cloudgateway.iot.i.tplinknbu.com` and
`n-device-api.tplinkcloud.com`, all tcp/443 to AWS eu-west-1.  It also
tried 13.251.124.35 (AWS ap-southeast-1, name unknown) at 02:00 every
night, 2026-10-16..23.

Cutting the robot off from the cloud costs:

* The phone app reaches the robot through the cloud, so it can lose the
  robot altogether, at home as well as away (it did, see below).  Whether
  the app can also talk to it locally is not known.
* No firmware updates, no cloud map backup (`mapRecovery` pulls from the
  cloud), no voice-language changes, no "find my robot".
* Time: the robot presumably uses NTP.  Without it, schedules may drift
  or stop, so the router serves NTP to the robot's network.
* Local control should keep working: TPAP's SPAKE2+ handshake runs
  against the robot itself, with credentials stored on the robot.
  **Verified** 2026-09-26–28: the daemon ran every job with the egress
  closed.

What happened once the egress was closed (2026-09-26 04:24):

* **The phone app shows the robot offline** since about then, even from
  a phone on the home network, and it stayed offline after the egress
  was opened again (2026-09-28).  Whether the app needs the cloud to see
  the robot at all, or the robot has to reconnect to it, is not known.
* **Time: the clock stays right, the offset doesn't.**  It is not a
  lost update: the offset was still UTC+1 on 2026-10-22, weeks after
  the egress was opened again.  Whether the robot ignores DST or holds a
  fixed UTC+1 is not known.  `getDeviceTime`
  gave `time_diff: 60` (UTC+1) on 2026-09-28, while Oslo was on summer
  time (UTC+2), so the robot's local time runs an hour behind.  Its
  do-not-disturb hours (22:00–08:00 robot time, so 23:00–09:00) then
  covered the early morning runs, which fits the voice going quiet and
  the dust bin not being emptied (field-notes.md, 2026-09-28).

## WireGuard instead of opening the robot to the internet

Remote access goes through WireGuard on the router: it does not answer
packets without a valid key, so its one open UDP port reveals nothing,
and the robot is never reachable from the internet directly, only by
peers that hold a key.

## Robot side: switching wifi — what the code says

* The robot remembers the networks it has been on:
  `getWirelessConnectedList`, `getWirelessConnectedStatus` (fields
  `key_type`, `signal_level`, `last_fail_reason`), and
  `delWirelessConnectedItem {"ssid"}`.  The app lists them in the robot's
  settings.
* The app has **no "add network" call** for the robot.  A new network goes
  through the generic Tapo quick setup, `set_qs_info` with
  `wireless: {ssid, password, key_type}` (base64), over the robot's own
  AP or over BLE.
* python-kasa has this built in: `kasa wifi scan` (`get_wireless_scan_info`)
  and `kasa wifi join SSID --password …` (`set_qs_info`, key type
  `wpa2_psk`).  Its docstring says the device falls back to the previous
  network if joining fails.  **Untested on this robot, and unknown whether
  it accepts `set_qs_info` over TPAP once it is already set up.**
* Worst case the robot drops off wifi.  Recovery is the app's normal
  re-setup (BLE, button on the robot).  Map, rooms and settings live on
  the robot and in the cloud backup, so they should survive.  Take a map
  backup in the app first anyway.

### Pre-checks, all read-only, once back on the home LAN

1. `kasa … command getWirelessConnectedList` and
   `getWirelessConnectedStatus`: which networks it remembers, the current
   key type and signal.
2. After the 2.4 GHz network is up: `kasa … wifi scan`, or
   `command getWirelessScanInfo`.  Does the robot see the new SSID, with
   what signal, and with which `key_type`/`cipher_type`?
3. `component_nego`: look for `quick_setup` / `wireless` components and
   their versions.
4. Then decide between `kasa wifi join` from the laptop (quick, but
   untested) and "change Wi-Fi" / re-setup in the app (known to work).
   Either way, with someone at home.

## Order

1. Set up the 2.4 GHz network on the router.
2. Robot pre-checks 1–3.
3. Move the robot to the new SSID; update the IP in
   `field-notes.md`.
4. WireGuard on the router, laptop as peer; test from outside.
5. Read the egress log for a while to see what the robot talks to, then
   close the egress.
