# Changelog

Notable changes per release. Versions are `YYYY.R.P`; the authoritative
current version is `Info.plist`'s `PluginVersion`.

## 2026.47.2 — The Configure dialog fits on screen, and nothing in it is cut off

- The notes added in 2026.47.1 were too long. With "Show advanced server settings" ticked the dialog grew taller than
  the window, which cannot scroll, so "Verbose Matter logging" and the WebSocket trace checkbox were pushed off the
  bottom. Every note is now one to four lines.
- The full notes moved to the README, under "Settings in the Configure dialog".
- The text beside "Enable Matter export" and "Allow test/development device certificates" ran off the right edge.
  Both are shorter.
- The "Matter bridge (export)" and "Connection details" headings were blue, which is very hard to read in Dark
  Mode. They now use the normal text colour.
- Found from screenshots of the dialog on a real server. The shortened notes have not been looked at yet.

## 2026.47.1 — The help text in the plugin's Configure dialog is now visible

- Seven settings had explanations that Indigo never displayed in full. The notes on the Node bin directory, Primary
  network interface, Fabric label and the two export ports were not shown at all, and the notes on "Allow
  test/development device certificates" and "Enable Matter export" were cut off after the first few words.
- Each note is now small grey text under its setting, and it wraps. No setting, default or behaviour changed.
- Not yet looked at in the dialog on a real server.

## 2026.47.0 — A colour-temperature-only lamp no longer shows a colour picker (#445)

- Lamps are now set up from what each one reports about itself. A white-spectrum bulb (for example the IKEA
  KAJPLATS) gets white temperature but no colour controls; a colour-only lamp gets colour but no white
  temperature; a lamp that has not reported anything yet is a plain dimmer until it does. Before, every lamp with a
  ColorControl cluster was created as full colour, so clients such as dom.io showed a colour picker for bulbs that
  cannot do colour.
- Existing lamps are corrected on the next reconcile (plugin start or a node refresh): a white-spectrum bulb
  created as full colour loses RGB and keeps white temperature, and a lamp created before it reported its
  capabilities gains them once it does. A lamp whose capabilities cannot be read at that moment is left exactly as
  it is, so a temporary gap never strips a working colour lamp.
- A colour or white-temperature request for a lamp that has not reported that capability is now refused with a log
  line, instead of being sent to the lamp.
- Nothing here has been tested on a real lamp yet.

## 2026.46.0 — Brightness and white temperature after a power cut, and "Previous" is now a real choice (#441, #360)

- Two new settings in the Edit Device Settings dialog of a Matter dimmer or colour light: **Brightness after power
  cut** (dimmers and colour lights) and **White temp after power cut** (colour lights). Each is a menu with two
  choices: "Previous brightness" / "Previous white temperature", or "A set brightness" / "A set white temperature",
  which shows a box to type the value in. Brightness is a percentage from 1 to 100. White temperature is in kelvin,
  within the range the lamp itself reports. A lamp that does not offer the setting does not show it.
- "Previous state" is now a real choice for **After a power cut** (on, off, toggle) on relays, dimmers and colour
  lights. Until now it was shown when the device held it but could not be chosen (#360). All three settings now let
  you put a lamp back to "previous" after you have set a value.
- White temperature is stored on the lamp in a different unit (mireds), so the value read back can differ from the
  one you typed by a few kelvin (for example 2700 K may show as 2703 K). That is rounding, not a failed change.
- A lamp that reports a value the setting cannot hold (some ship with a white temperature of 0) now shows "unknown"
  for that setting, keeps the stored value, and is treated as not read, so choosing "previous" afterwards really
  writes it. One line in the Event Log says so per lamp and setting.
- In that case the menu's first choice now says what the lamp reported, for example "Device reports 0, which is not
  a valid value (leave unchanged)", instead of claiming the setting was not read from the lamp.
- A change the device does not accept is reported as before: in the Event Log, and in the device's Settings Error
  state.
- Checked on an IKEA KAJPLATS through matter-server 1.6.1: a write of "no value" is accepted and reads back, for
  both brightness and white temperature. The settings dialog itself has not been checked in Indigo yet.

## 2026.45.0 — The name you choose at setup is now also written to the device itself (#440)

- After a successful commission, the name typed during setup (in Domio or the plugin's own commission menu) is also
  written to the device's own name (Matter NodeLabel), so other Matter apps can show it instead of just the model
  name. Indigo's own device naming is unchanged.
- This happens only at commissioning, not on a later rename in Indigo. Devices commissioned before this release are
  not changed.
- A name another Matter app has already set on the device is never overwritten; the plugin logs that it left it
  alone. Names longer than 32 bytes are shortened (the log line says so).
- If the write fails or is refused, the plugin logs a warning and the commission still succeeds. A device that
  does not list a name of its own, or whose current name could not be read, is skipped without a warning.
- Not verified: whether iOS's Settings > General > Matter Accessories list reads this name.

## 2026.44.0 — Bridge node 0.19.3: a lock or unlock Indigo could not carry out now shows as failed in the Home app (#426)

**To get this, update the plugin and then run "Install/update the Matter bridge" (Plugins > Matter).** Updating the
plugin alone does not change the bridge: the change is in bridge node 0.19.3, which this release now installs in
place of 0.19.2. Until you run the menu item, the plugin logs that the running bridge node is older than this
release expects, and lock commands behave as before.

- Once both are updated, a lock or unlock from a controller such as Apple Home that Indigo could not carry out now
  shows as failed in the controller ("No Response" in Apple Home) instead of succeeded (#426, ADR-0023). The bridge
  waits up to 8 seconds for the plugin's answer. The plugin asks the bridge for permission just before it calls
  Indigo; the bridge refuses if more than 5 seconds have passed or it has already given up, and then the command is
  not run.
- The limits: the 5-second check happens when permission is granted, so a command delayed after that, or one
  already running in Indigo when the 8 seconds pass, can still start or complete after the controller shows a
  failure. The lock's own state is the truth. "Carried out" means the call to Indigo returned; it does not confirm
  the bolt moved.
- Only locks are affected. Other device types answer as before.
- Tested on a real gate lock from Apple Home on 2026-12-06: a normal lock and unlock worked; a forced failure showed
  "No Response" in Home within a second and the gate did not move. Apple Home was seen to wait at least 10 seconds
  for a lock command, longer than the bridge's 8. Not tested with Alexa or Google.
- One log line is clearer: when a command fails and the controller has been told so, the Indigo log now says that,
  instead of saying the controller still shows the state it asked for.

The 2026.43.2 entry below said this was "not in use yet". That no longer applies from this release.

## 2026.43.2 — A lock or unlock Indigo could not carry out will show as failed in the Home app (#426), not in use yet

- Once bridge node 0.19.3 is installed (see below), a lock or unlock from a controller such as Apple Home will no
  longer be reported as "done" before it is known to have gone anywhere. Today the controller is told "done" as soon
  as the bridge node has passed the request to the plugin, even if the plugin then could not hand it to Indigo (the
  device is gone, Indigo failed to answer, the command raised) or the plugin was held up so long behind another
  device that it ran the command only much later. With 0.19.3 the plugin will tell the bridge node what happened to
  each lock or unlock, and the controller will show a failure when Indigo did not carry it out. The plugin asks the
  bridge node for permission just before it calls Indigo, and does not call Indigo if more than 5 seconds have
  passed or the bridge node has given up on it. A command that was already running in Indigo when the 8-second
  limit passed can still complete after the controller shows a failure; the lock's own state is the truth. The
  Indigo log will say, in one line, when a lock command was not run and why. "Carried out" means the call to Indigo
  returned; it does not confirm the bolt moved, which is still shown only by the lock's own state.
- **This takes effect only with bridge node 0.19.3, which this release does not yet publish or install.** The plugin
  still installs 0.19.2, and with 0.19.2 behaviour is exactly as before, apart from one clearer log line when Indigo
  fails to look up a device for a command. That node sends no command id, so the plugin asks for no permission and
  sends no answers. The release that publishes 0.19.3 and makes the plugin install it follows (ADR-0023).

## 2026.43.1 — Design record for lock commands (no behaviour change)

- Docs only: ADR-0023 (accepted) sets out how a lock or unlock from a controller will be answered only after the
  plugin reports whether it handed the command to Indigo (#426). Nothing is built yet.

## 2026.43.0 — Bridge node 0.19.2: a lock refuses modes it ignores, and a battery is credited to its own accessory

**To get the two bridge fixes, update the plugin and then run "Install/update the Matter bridge" (Plugins > Matter).**
Updating the plugin alone does not change the bridge: the fixes are in bridge node 0.19.2, which this release now
installs in place of 0.19.1. Until you run the menu item, the plugin logs a warning that the running bridge node is
older than this release expects. The plugin fixes listed under 2026.42.1 to 2026.42.5 below arrive with the plugin
update itself.

- An exported door lock can no longer be switched by a controller into a mode such as "no remote lock or unlock"
  that the bridge would accept but then ignore (#427). It now reports Normal as its only mode. Locking and
  unlocking are unchanged; checked from Apple Home on a real lock.
- An exported accessory with a battery now says its battery belongs to that accessory rather than to the whole
  bridge (#428). Apple Home still shows the battery level; checked on a door sensor.

Details of both are under 2026.42.7 below. That entry was written before 0.19.2 was pinned: what it says about the
fixes not reaching anyone, and about the battery display not yet being checked, no longer applies from this release.

## 2026.42.7 — Two small fixes for exported accessories, in bridge node 0.19.2 (not yet released)

These two fixes are in bridge node 0.19.2. **They do not reach anyone with this release.** The bridge node ships as a
separate package, and 0.19.2 has to be published and then pinned in a later plugin release before any install
uses it. Until then exported accessories behave exactly as before.

- An exported door lock no longer accepts "no remote lock or unlock" as its operating mode (#427). A controller could
  set it and be told it worked, but the lock kept accepting remote lock and unlock. The lock now reports that only
  Normal is supported and refuses any other mode. The Matter spec expects a lock to support "no remote lock or
  unlock"; the bridge deliberately reports it as unsupported because it does not act on it. Vacation, Privacy and Passage were already refused. Locking and
  unlocking are unchanged.
- An exported accessory with a battery now says its battery powers that accessory, not the whole bridge (#428).
  Nothing visible was known to go wrong, and the Apple Home battery display has not yet been checked against this
  change.

## 2026.42.5 — Docs corrections, a clearer sprinkler reason and one new log line

- The reason shown for sprinklers in the export picker now reads "sprinkler export is v2 (matter.js valve control is
  a stub)" instead of saying Matter has no irrigation type (it does; the valve support is what is missing).
- New log warning: if the Matter server's launchd job is already loaded with settings that have not changed and it
  reports a process id the plugin cannot read, the plugin still leaves it running untouched, but now says so instead
  of staying silent.
- The follow-up check after starting the Matter server no longer reports an unreadable process id as "did not
  survive its own bootstrap"; it waits and checks again instead.
- When `launchctl bootstrap` fails and the plugin falls back to `launchctl load`, the Matter server's or the bridge
  node's launchd job now gets the same follow-up check that it holds its port as the normal start-up path does.
- Docs: the commissioning `discriminator` is accepted but unused; the exported colour-temperature range and the
  Alexa accessory-limit estimate are stated accurately.
- Internal: tests for lsof exit codes, a protocol parity test and a more faithful `ps` test fake.

## 2026.42.4 — Thread mesh: a device of yours is no longer drawn twice under its router

The Thread mesh report and map could draw one of your sleepy devices twice: once as itself, and again as an
anonymous "Child 0x...." under its router (#386). The code compared the router's address with the device's
own, and the two can never be equal.

A device is now recognised among its router's child entries by its own Thread address. The match needs that
address to arrive intact: older matter-server data can round it, and then it does not match. It also covers a
stale entry still held by an old router after the device moved. Whenever a device cannot be told apart from
its router's child entries, nothing is hidden: both are drawn and the report adds a line naming the device,
instead of guessing which entry is it. A device that keeps its radio on and hears several routers is named
under each router it could belong to.

On the test mesh no router currently lists any children, so nothing was drawn twice there. The address match
is confirmed on router entries and tested on a child entry built to match, but it has not yet been seen on a
real child entry on a live mesh page.

## 2026.42.2 — A standing notice from the bridge node is no longer repeated in the log

When the bridge node reports a notice that stays until it restarts (for example "Accessory X is now driven by
device Y" after a migrate), the plugin logged it again every time an unrelated notice from the node arrived or
cleared, which could be days later (#248).

- Each notice from the bridge node is now logged once per time it appears. A new notice beside an existing one is
  logged on its own, and one that clears and later comes back is logged again, provided the plugin saw a report
  without it in between (it checks about every 15 seconds while connected).
- Switching the export off and on again makes a notice that is still present be logged again. A reconnect or a
  bridge-node restart on its own does not.
- This only changes the Indigo log. A notice about something that happened (such as a migrate) stays on the export
  dialog's status line until the bridge node restarts; other notices stay until their cause clears.

## 2026.42.1 — A Node that is too old is now reported, instead of "connection lost" forever

matter-server and the Matter bridge node need Node 22.13 or newer. Until now only a Node you had set by hand in
"Node bin directory" was checked against that. The Node the plugin found for itself was not, so on a Mac whose
Node is older (Homebrew still on Node 20, say) the only symptom was "matter-server is not responding" on every
start (#270).

- The plugin now checks the Node it is about to use whenever it sets up matter-server or the bridge node's
  LaunchAgent: at plugin start, from the install and restart menus, and when the bridge node is started. (Restoring
  a fabric backup restarts an existing LaunchAgent without this check.) If that Node is older than 22.13, the log
  says which Node it is, which version it found, what is needed and how to fix it (install a current Node, or point
  "Node bin directory" at one). The server is not started, and a LaunchAgent that was already set up for it is
  removed.
- The one exception: if the server's process is running, is not crash-looping, and its launch settings are
  unchanged, it is left running and the log warns about the old Node. The "Restart the Matter controller" menu
  then refuses to restart it, with an error, until Node is updated.
- When matter-server is not responding, the log now gives the reason it cannot start (Node too old, Node not found,
  or package not installed) instead of "appears to be crashing" with old error-log lines, or "may not be
  installed". For the bridge node only the "Node too old" reason is new. If a server that was left running on an old
  Node later fails for an unrelated reason, that report will still give the old-Node reason.
- When looking for a Node on its own, the plugin now skips one that is too old and uses the next one it finds
  (for example an nvm Node 22 instead of Homebrew's Node 20), and says so once each time the plugin starts. If the
  next one's version cannot be read, it says that instead of claiming a working Node. If every Node it finds is too
  old, it logs one error (once each time the plugin starts) and carries on with the first one, as before.
- If the plugin cannot read a Node's version (the check times out, fails to run, or prints something
  unrecognisable), it does not treat that as too old: it starts anyway and logs a warning (or, for unrecognisable
  output, an info line) naming the Node and what went wrong. A Node you set by hand in "Node bin directory" that
  will not run is still ignored in favour of auto-detect, as before; if auto-detect finds only a Node that is too
  old, the log now says so and names it.

## 2026.42.0 — Bridge node 0.19.1: lock commands that cannot be delivered now fail, and a smoke or CO alarm with no battery gets a Power Source

**To get these fixes, update the plugin and then run "Install/update the Matter bridge" (Plugins > Matter).**
Updating the plugin alone fixes nothing: the fixes are in bridge node 0.19.1, which this release now
installs in place of 0.19.0. Until you run the menu item, the plugin logs a warning that the running bridge
node is older than this release expects. The plugin code itself is unchanged apart from that version.

- A lock or unlock sent from a controller while the plugin was not connected to the bridge is now answered
  as failed, and the lock's state does not change (#423). Before, the controller was told success and the
  command was thrown away. Details under 2026.41.2.
- "Unlock with timeout" is now refused. Before, the bridge answered success and showed the lock as unlocked
  without telling Indigo, so the real door did not move. Details under 2026.41.2.
- Commands that arrive just after the bridge starts, before the plugin has connected, are now logged as
  dropped (#422). They were always dropped; you may now see those lines after a bridge restart.
- A smoke or CO alarm exported with no battery level now has the Power Source that Matter requires, and the
  warning matter.js logged about it at each bridge start is gone (#380). The bridge describes such an alarm
  as mains-powered, which is an assumption made from the missing battery level. Controllers are told once
  that the accessory's layout changed. Details under 2026.41.1.

Checked on one system before release: 64 accessories restored unchanged, one CO alarm upgraded, and a lock
operated from Apple Home. How Alexa and Google Home show the alarm's new Power Source was not checked.

## 2026.41.2 — Fixes in the bridge node source: a lock command with no plugin attached now fails, and early commands are logged

**Nothing changes for you yet.** These fixes are in the bridge node source and reach nobody until a new bridge node version is published, a plugin release moves
to it, and you run "Install/update the Matter bridge" (Plugins > Matter).
The plugin itself is unchanged.

- A lock or unlock sent from Apple Home (or another controller) while the plugin was not connected to the
  bridge, during start-up or while the plugin reloads, was answered as success and thrown away, so the
  controller could show a door as locked or unlocked that never moved (#423). The bridge now tells the
  controller the command failed, and the lock's state does not change. Lights, plugs and the other
  device types behave as before: the command is dropped and corrected at the next connect.
- Commands that arrive just after the bridge comes online, before its connection to the plugin is
  ready, were dropped without any line in the log (#422). They are now logged as dropped, like any other
  command sent while the plugin is not attached.
- A second, older fault in the same lock: a controller can send "unlock with timeout" (Matter command 3,
  which the lock lists as supported). The bridge handled it entirely by itself: the controller was told
  success and the lock showed Unlocked and later relocked, but the command was never sent to Indigo, so the
  real door did not move. This has been the case in every published bridge node version up to and including
  0.19.0. The bridge now refuses that command (the controller is told it failed), leaves the lock's state
  alone, and logs a warning. It is not turned into a plain unlock, because the bridge cannot relock the door
  afterwards.
- Because the bridge now builds its connection to the plugin before the Matter node starts, pairing,
  fabric and drift events raised during start-up are also logged as dropped when no plugin is attached.
  These are new start-up log lines only; nothing else about them changes.
- Not changed: when the plugin is connected but then fails to act on a lock command, the controller is
  still told success (the bridge has no way to hear back), and the lock's state stays as it was.

## 2026.41.1 — A mains-powered smoke or CO alarm is fixed in bridge node 0.19.1 (not published or installed yet)

**This release changes nothing you can see yet.** The fix is in bridge node 0.19.1, which has not been
published, and this plugin still installs bridge node 0.19.0. Nothing changes on your system until a later
plugin release installs 0.19.1 and you run the "Install/update the Matter bridge" menu item.

- A smoke or CO alarm exported with no battery was published without a Power Source, which Matter's smoke/CO
  alarm device type requires. matter.js 0.18 logged a warning about it each time the bridge started or the
  alarm was added ("PowerSource requires min 1 endpoint"). Bridge node 0.19.1 gives such an alarm a mains
  Power Source on the alarm's own accessory. "No battery" here means the Indigo device reports no battery
  level (a panel zone, or a battery detector that has not reported yet), so the mains supply, its AC type and
  "in use" status are assumptions, not readings. The bridge does not remove and re-add an alarm that was
  already exported (it keeps its endpoint number); it signals a configuration change once, so controllers
  re-read it, and records that in its endpoint map so later starts do not signal again (if the signal
  fails it is logged and tried again at the next start). The alarm's Power
  Source now lists the alarm's own endpoint rather than "the whole bridge". Alarms with a battery are
  unchanged, as is every other device type. An alarm that later reports a battery is rebuilt with a battery
  Power Source, the same as any device that gains one.
- Apple Home never reads the smoke/CO alarm cluster and shows the alarm as "Not Supported", so you will not see
  this there. It brings the alarm in line with the Matter specification. Whether Alexa or Google behave any
  differently has not been checked.
- Not run on hardware. The automated tests check that matter.js's conformance check no longer finds the
  violation, what the alarm now publishes, and that a storage directory written by 0.19.0 restores with the
  same endpoint numbers and one configuration-change signal.

## 2026.41.0 — The plugin now installs bridge node 0.19.0, and two failure log lines are corrected

**To get bridge node 0.19.0, run the "Install/update the Matter bridge" menu item once** (Plugins > Matter).
Updating the plugin does not update the bridge node by itself. Until you do, the plugin keeps working with
the node you have, and the behaviours below stay as they were.

- This plugin release installs bridge node 0.19.0 (it installed 0.18.0). That turns on what 2026.40.0 added
  and what had been waiting for it: one exported device that cannot be built, updated or removed no longer
  stops the rest (the node carries on, stays attached, and reports the device), the log names the failed
  device once, a failed create is retried (when the device changes, and about every 5 minutes), and a stuck
  removal of every device is noticed. It also includes the fix for #404.
- A failed single export used to log a general "upsert_endpoint ... failed" line that said the device "is
  not exported until the next reconnect/attach", which was wrong: the plugin retried it about 5 minutes
  later with no reconnect, and the "export problem" line naming the device followed. Both lines are still
  logged (the general line is the only report if the status read after it fails), but the general line now
  says what really happens next. For a create on a 0.19.0 node: if the node reports it as failed the plugin
  names it in a following line and retries (when the device changes, at most once a minute, and about every
  5 minutes otherwise). For a rename or other change to a device that is already exported: the accessory
  stays as it was and the change is applied at the next reconnect. Where nothing retries (an older node, or
  a refusal the node does not record) it still says "next reconnect/attach". A failed removal now says the
  accessory may still be in your ecosystems and is removed at the next reconnect or when the plugin
  next starts.
- The "export problem ... could not be removed" warning now also says when the removal is tried again. While
  other devices are still exported that is at the next reconnect or when the plugin next starts. (The
  5-minute retry is only for an un-export of every device, not for one failed removal.) It is said once with that warning, not at every poll.

Tried on real hardware (one test server): a clean attach of 64 accessories, one injected create failure and
one injected removal failure, with bridge node 0.19.0. Not run on hardware: retrying when a device's state
changes, and this release's two log-line changes (the reworded single-operation failure line and the removal
note). Those are covered by the automated tests only.

## 2026.40.2 — A node's real power or energy reading is no longer reset to 0 when the device restarts

- A Matter node device that has a real power or energy meter of its own (an ordinary reading on endpoint 0,
  not one shown on a plug or switch) had that reading overwritten with 0 and "<no meter>" every time the
  device started: at plugin start, and on any save of its settings. The plugin took blank display text to
  mean "no meter", but a real reading has no display text of its own. It now treats any stored power or
  energy value other than 0 as a real reading, and any display text other than blank or "<no meter>" (such as
  "unknown") on either state the same way, and leaves it alone. A node with no meter still shows 0 and
  "<no meter>".
- A real reading that arrives while "<no meter>" is shown now replaces it. Known limit: a node whose power
  AND energy both read exactly 0 looks like a node with no meter, so it shows "<no meter>" after a plugin
  start or a settings save, and stays that way until the reading changes or the plugin next reconnects to
  matter-server (nothing is sent while the value stays 0). Each such start also moves the device's
  last-communication time. This has not been measured on a real device. Also not fixed here: a node device
  that once held its own reading and whose meter later becomes linked to a child device (or disappears)
  keeps its last stored value (follow-up issue #420).
  (issue #417)

## 2026.40.1 — A measurement or lock that reports no value shows "unknown"

- When a device reports a temperature, humidity, light level, pressure, flow, CO2, PM2.5, TVOC, power or
  energy reading as "no value" (null), or a lock's state as null, the reading is now shown as **unknown**
  instead of the last value as if it were current (checked on a sensor and a relay; a thermostat's room
  temperature does the same). The stored value is kept, so triggers and conditions still see the last
  value. Showing or clearing "unknown" fires nothing by itself; a real reading that changes the value fires
  as usual, and one equal to the last value replaces "unknown" too. A restart that finds the device still
  reporting null does not write the null again, so on its own it does not move the "last communication"
  time, and an "unreachable" flag is never cleared by this. The first time each plugin run, one log line
  per device and attribute names the states that now show "unknown". All other states (motion, contact,
  on/off, level, valve, battery, setpoints, settings) are unchanged.
- A Toggle on a lock that shows "unknown" sends LockDoor (the safe direction) instead of unlocking from a
  possibly stale "locked", and logs a warning once per device. A lock's icon is expected to keep following
  the stored value while the text says "unknown"; that has not yet been checked on a real lock.
  See `docs/adr/0022-a-null-measurement-or-lock-reading-keeps-its-value-and-shows-unknown.md`. (issue #397)

## 2026.40.0 — The plugin acts on devices the bridge node could not export (needs bridge node 0.19.0, not published yet)

**These behaviours only take effect with bridge node 0.19.0, which is not published to npm yet and which
this plugin does not install (it still pins 0.18.0).** Until then every bridge node is older and never sends
the failure report. What changes for an older node: the two new states below read "unknown", and the
messages for a refused connection and the version check on a refusal change (see the last bullet).

- When the node reports that some exported devices could not be built, updated, re-keyed or removed, the
  plugin now says so in the Indigo log, once per device (not every 15 seconds): which Indigo device, what
  failed, whether its accessory is still in your ecosystems, and the node's reason. When the device is
  exported again (or a stuck removal finally succeeds) it says that too. Failure reports the plugin cannot
  read are counted and mentioned once, and in that case the node's own warning text is kept in the log.
- A device whose accessory the node could not build no longer gets state updates it would only refuse.
  When the device next changes state the plugin retries creating it (at most once a minute per device); a
  change that arrived inside that minute is retried once from the status poll with the current state, and a
  device that never changes is retried every 5 minutes.
- Emptying the export list (un-exporting every device) is no longer treated as finished if the node could
  not remove some accessories, or if the plugin cannot tell: it logs how many are still in your ecosystems
  (once, not at every retry) and keeps the outstanding work recorded. While nothing is exported it tries
  again about every 5 minutes while the bridge node stays connected, and at every reconnect; while devices
  are exported it is tried again at the next reconnect or when the plugin next starts.
- A device that Indigo failed to answer for (an Indigo lookup error, as opposed to the device not existing)
  is no longer treated as deleted. Before, the bridge could drop its export-list entry and remove its
  accessory permanently after such a hiccup. Now the read is retried once, and if it fails again the device
  is left out of that update with a warning; its export is kept, but a full re-sync without it withdraws its
  accessory until the next reconnect. A migrate is not sent at all in that case: the dialog says it was saved
  but the bridge node was not told, no reconnect comes on its own, the accessory stays driven by the old
  device until the plugin is reloaded once Indigo is answering.
- Migrating an accessory to another Indigo device now checks the node actually applied it; if not, the
  dialog says it was saved but not applied (or that it cannot tell), instead of confirming.
- New states on the "Matter Bridge Health" device, usable in triggers: `exportFailures` (how many exported
  accessories the node could not build, update, re-key or remove, plus failure reports the plugin could not
  read; it reads **-1, shown as "unknown", rather than 0**, when the node cannot say) and
  `exportFailuresDetail` (their names, comma-separated, "… and N more" when long). The export dialog marks
  a failed row with "— export problem, see log".
- Messages for a refused connection no longer say "Nothing is being exported", which was untrue for a node
  that had already added some devices. A refusal that can come mid-way through applying the list says the
  list may be only partly applied and that no state updates reach your ecosystems until it is fixed; a
  refusal made before anything was changed says only the latter. The bridge node version is now checked
  when a connection is refused too, and a node older than 0.19.0 is named: bridge nodes before 0.19.0 stop
  at the first device they cannot build, and a node that carries on past one bad device is not available
  until 0.19.0 is published (the Install/update menu is only suggested once this plugin installs it).
  (issue #379)

## 2026.39.11 — Bridge node 0.19.0 source: one bad device no longer stops an attach (not live yet)

- Up to bridge node 0.18.0, if one exported device failed while the node was applying the list of devices
  (for example it could not be created), the node stopped at that device, never tried the ones after it,
  and answered the plugin with an error. The plugin then stayed unattached, so the healthy devices stopped
  receiving updates. The bridge node's source now attempts every device, answers the plugin with success,
  and lists what failed in a new `failedEndpoints` field of its status report: one entry per accessory,
  with the step it failed at and whether the node still publishes that accessory (`live`). Whether a given
  Indigo device has an accessory is still read from the report's `endpoints`. A plugin that does not read
  the field gets one warning per failed accessory. If every operation of an attach fails and nothing is
  published, or the bridge itself is unhealthy, the attach is still refused as a whole, so a broken bridge
  does not look like several broken devices.
- The plugin can read the new field (it is parsed and tested), but nothing in the plugin acts on it yet.
  **Nothing changes for any install until bridge node 0.19.0 is published to npm and the plugin's pin is
  moved to it, and the pin moves only after the plugin-side handling** (staying attached, warning about
  each failed device in the Indigo log) has shipped in a later change. Until then this plugin behaves like
  an older plugin against a 0.19.0 node, which hides two failures (see `docs/BRIDGE_PROTOCOL.md` §4.3).
  The bridge-node version in `package.json` is now 0.19.0; the plugin still installs 0.18.0. The protocol
  version stays 2. (issue #379)
- The bridge-node README no longer tells you to run `npm login`; it points at the repo's token rule.

## 2026.39.10 — A countdown ending sends Indigo one turn-off

- When a timer (a Matter "on for a time" command) ran out while the bridge node was briefly held
  up, Indigo could be sent the turn-off more than once. The bridge node's source now drops a
  timer tick that was queued behind the one that ended the countdown, so Indigo gets one
  turn-off. This is fixed in the bridge node's source only: it is NOT in any install until a
  bridge-node release is published and the plugin's pin is bumped. A test that waited for a
  countdown to end without checking it had cleared its marker now checks it. (issue #404)

## 2026.39.9 — Fabric label and storage-lock messages tell the truth

- The plugin used to log `fabric label set to "Indigo" (was server default)` on every
  connection, whether or not anything changed, and it re-sent the label every time. It now reads
  the label from matter-server first and sends nothing when it already matches. When it does
  change the label it reads it back, and logs the real previous value. If matter-server accepts
  the request but keeps its old label (for example because it was started with
  `--default-fabric-label`, or another connection owns it), the plugin now warns once for each label
  matter-server keeps, instead of claiming success. An older matter-server that cannot report its label is still sent
  the label, with nothing logged beyond the debug log. A label matter-server refused is not
  re-sent on later connects until the preference changes or the plugin restarts. When the label
  cannot be read on a connect (timeout, lost connection), nothing is sent on that connect.
  (issue #397)
- When matter-server fails to start because its storage is locked, the Event Log message used to
  say the pid file was missing even when it was not, because it looked in the wrong folder.
  It now reads the lock files in the storage subfolders (`config/`, `server-1-fff1/` and so on),
  names the folder when different folders disagree, and says "could not be read" instead of
  "missing" when a pid file exists but cannot be opened. It also names folders it could not
  read, folders that hold a lock with no recorded owner, and says so when the storage folder
  could not be listed. (issue #397)
## 2026.39.8 — A restart no longer moves "last successful communication" on an unreachable device with settings

- A device that has a setting state (for example a plug with StartUpOnOff) and whose Matter node
  matter-server reports as unavailable used to show a fresh "last successful communication" after
  every plugin restart, although it was never heard from: the plugin wrote "unknown" to each
  setting at start-up and then wrote the last known value back. It no longer writes "unknown" at
  start-up. A setting is marked "unknown" only if it is still unread once the first reconcile
  with matter-server has finished. (issue #405)
- The limit: whenever no reconcile completes (matter-server never connects, or every resync
  fails), settings are still marked "unknown" about a minute after start-up, and that write does
  move the timestamp. A setting the node's stored snapshot does not carry is likewise still
  marked "unknown" after the first reconcile, which is one write. This fix is unverified on
  hardware.

## 2026.39.7 — Actions that do nothing now say so

- An action the plugin has no command for (for example Toggle on a window covering) used to
  vanish without a log line. It now logs a warning:
  `"<device>": the Matter plugin has no command for <action> on this device; nothing was sent`.
  A water valve's Toggle with an unknown on/off state keeps its own, more specific line; there
  is still one line per press. (issue #401)
- A device type the plugin has no handler for now logs an error
  (`... has no handler for device type <type>; nothing was sent`) instead of the warning above,
  because that is a plugin fault that would repeat for every action. (issue #401)
- A device that has not been set up against a Matter node yet (no node or endpoint saved) used
  to reach Indigo as a bare traceback. It now logs
  `"<device>": <action> was not sent: the device has not been set up against a Matter node yet`
  and sends nothing. This covers the device and thermostat action callbacks. (issue #401)
- A command that could not be built for any other reason (for example a value that is not a
  number) now logs an error with the traceback and marks the device "cmd failed", like any
  other failed command. (issue #401)
- A thermostat's own status requests (Request Status All, Mode, Setpoints and the rest) now
  refresh the device instead of doing nothing. (issue #401)
- When matter-server reports the device's own Matter status for a failed request, that status
  number (and cluster status) is now part of the error text. (issue #401)
- When a setting write is refused by the device, both the Edit Device dialog and the Set
  Sensitivity Level action now say what the device answered (for example `Status 136`). The
  read-back still decides whether a setting was applied; if the device already held the value,
  the message says it refused the write but already held that value. (issue #401)
- Request Status / Energy Update skipped because the plugin is still starting, or the device
  has no node yet, is now a warning rather than a debug line. Beep, and any other universal
  action the plugin does not handle, logs `"<device>": <action> is not supported by the Matter
  plugin; nothing was sent` at info, naming the device; the plugin sends nothing for it. (issue #401)

What was checked: the test suite, plus two measurements on Indigo 2026.1: action names print as
`TurnOn` and so on, and a missing key in a device's props raises `KeyError` with the text
`key nodeId not found in dict`. Nothing else was tried on a device. Whether matter-server can
return a refused cluster command (not an attribute write) as a normal result with a status is
still unobserved, so nothing handles that shape.

## 2026.39.6 — A flapping server is reported, and a halted connection can recover

- A matter-server (or bridge) that sent one message and then dropped, over and over, used
  to reconnect every second forever with no repeated-failure report. A connection now only
  counts as healthy after 30 seconds up; a drop sooner keeps the wait between attempts
  growing (up to 30 seconds), is logged, and, when the plugin manages matter-server, is
  reported as a repeated failure with its own message. Plugins ▸ Matter ▸ Restart the
  Matter controller and a finished install now retry at once rather than waiting out that
  delay (issue #403).
- A message over the 64 MiB limit during the connection handshake now halts the connection
  with a clear error, instead of retrying forever (issue #403).
- When the plugin manages matter-server, Plugins ▸ Matter ▸ Restart the Matter controller
  (or a finished install or update) retries a halted connection without a plugin reload;
  with a self-managed remote matter-server, restart it yourself and reload the plugin. The
  usual cause of a halt (too many nodes for one message) has to be fixed first: restarting
  does not shrink the list. The halt warning in the log says which applies (issue #403).

## 2026.39.5 — Toggle and settings checks tightened

- Toggle on a lock, fan or valve counted a value such as the text "false" as on, so Toggle could
  unlock a lock or close a valve. They now read the on/off state Indigo shows only when it is a
  real on/off value. If it is not (it is missing or unreadable), a lock is sent Lock rather than
  guessed at, a fan is switched on, a valve is left alone, and the plugin logs one warning per
  device (issue #384).
- In remote mode the plugin settings now check the matter-server port (a whole number from 1 to
  65535), add a missing leading "/" to the WebSocket path, and, when a pasted address such as
  `http://host:8176` had to be cleaned, refuse the save and say what was removed instead of
  dropping it silently. An address that cannot be valid (for example `host:abc` or one containing
  `@`) is refused too, and an old saved address the plugin has to clean at connect time is now
  reported in the log. An IPv6 address is now written correctly in the connection URL
  (issue #77).
- If Indigo keeps refusing to clear a device's settings error text, the plugin warns once per
  device and setting (until a clear succeeds) instead of on every report (issue #392). When a
  setting was changed on the device but Indigo's state could not be updated, the setting is now
  shown as not read until the device next reports it, for example after a reconnect or a plugin
  restart, and the log no longer promises the state will correct itself (issue #392).
- Developer tooling only, no change to the plugin (issues #391, #206): the tests now catch writes
  to device states the plugin does not declare, and the settings generator now sees the Thread
  diagnostics handler.

## 2026.39.4 — A lock that needs a PIN now says so

- A lock whose "require PIN for remote operation" setting has been switched on in another
  app (Apple Home, for example) refuses every lock and unlock Indigo sends, because Indigo
  sends no PIN, and the log only said "Matter command ... failed" (issue #389). The plugin
  now reads that setting and logs one warning naming the lock, once per plugin start and
  again if the setting is switched off and back on. A note about the setting is also added
  to that lock's command-failure line. The setting is only read: the plugin never changes
  it and never offers it, so turn it off in the app that turned it on. Not verified on a
  real lock yet.

## 2026.39.3 — An unreachable device no longer looks freshly heard from

- After a plugin restart, the devices of a Matter node that was still unreachable showed a
  fresh "last successful communication" time, and a relay's "unreachable" flag was cleared
  by a placeholder write (issue #402). The plugin's placeholder and reachability
  writes (on a relay and on a node device) are skipped when the device already shows that
  value, and no longer clear a device's error flag.
- A colour or white-level command no longer clears a device's error flag (issue #390).
- A state a device does not implement is no longer re-created and removed again at every plugin start, which also moved its "last successful communication" time (issue #402).

## 2026.39.2 — Failed commands are no longer hidden

- A command pressed while the plugin is still starting or shutting down used to vanish
  without a trace. It now logs a warning naming the device and saying the Matter
  connection is not started (issue #383).
- When a thermostat or fan refuses a setting you send it (a setpoint outside its limits,
  for example), the plugin used to log nothing, clear any error on the device and leave the
  old value in place. It now logs an error naming the device and the attribute, and flags
  the device (issue #395). If the Matter controller's answer to a setting is in a form the
  plugin does not recognise, it now logs a warning with that answer and leaves the
  device's error status as it was.
- When a colour change needs two commands and the first fails, the second is still sent,
  but a later success no longer clears the error the first one raised: the device stays
  flagged (issue #390).

## 2026.39.1 — A very large Matter device list no longer causes a silent reconnect loop

- If matter-server's list of devices was ever bigger than the plugin could receive in one
  piece (more than about 140 devices), the plugin dropped the connection and reconnected
  every second, and every Matter device kept flipping to unreachable (issue #396). The
  log only repeated the connection library's own "frame exceeds limit" text, with no
  plain statement of the cause and no end to the loop. The plugin now accepts a list of
  several thousand devices.
- If the device list is too large even for that, the plugin stops reconnecting to
  matter-server and logs one error naming the cause. Restarting the plugin will fail the
  same way for as long as the list stays that large. The plugin's regular connection
  check now also says the matter-server connection is halted, instead of "still not
  connected".
- This one concerns the matter-server connection only: a connection that opens but drops
  before matter-server has sent anything is no longer treated as a good connection. The
  wait between reconnects now grows. When the plugin manages matter-server itself, its
  usual "cannot reach matter-server" diagnosis also appears, as for any other failing
  connection; with a matter-server you run yourself, only the growing wait and the
  per-attempt log lines show it.

## 2026.39.0 — The Matter controller moves to matter-server 1.6.1

- The Matter controller this release installs moves from matter-server 1.2.2 to
  **1.6.1** (issue #374). It still needs Node.js 22.13.0 or later.
- **Existing installs are not upgraded automatically.** Updating the plugin leaves the
  matter-server you already have running. When the plugin manages matter-server it logs
  a warning that it is older than 1.6.1 (for a matter-server you run yourself, an
  information line instead). To upgrade, run **Plugins ▸ Matter ▸ Back up the Matter fabric…** first,
  then **Plugins ▸ Matter ▸ Install/update the Matter controller (matter-server)**.
- Make the backup first, and treat the upgrade as one-way. matter-server 1.6 changes
  what it stores about each device, and running 1.2.2 again over storage that 1.6 has
  used is not tested with real devices. To go back, reinstall the previous plugin
  release and run **Install/update the Matter controller (matter-server)** to get 1.2.2
  back. That step starts 1.2.2 on the storage 1.6 has used, which is the untested part,
  so straight away restore the backup you made before upgrading with **Restore a fabric
  backup…**.
- A device the controller cannot reach is shown as unreachable sooner. The controller no
  longer adds three minutes of grace after it gives up reaching a device, so such a
  device is shown as unreachable straight away instead of three minutes later. A brief
  drop that the controller rides out still shows as available.
- What the new controller fixes that matters here, from its own release notes: a device
  that changed its IP address is found again sooner; a broken device subscription is set
  up again sooner, and lost message confirmations no longer make a device drop its
  connection; the controller notices when this Mac's network addresses change; and it
  no longer needs minutes to start or stop after running for a long time.
- When matter-server 1.6.1 cannot start (for example because another program holds its
  port, or its storage is locked), it stops and macOS restarts it about every 10
  seconds until the cause goes away, instead of staying running without a connection
  as 1.2.2 did. The plugin reports this once, as one error, about 15 seconds after it
  first sees the controller restarting (so a little over two minutes after the plugin
  itself starts it), naming the error matter-server logged and any other program
  holding its port. The line saying the start-up problem is resolved appears when the
  controller is serving on its port again. A controller that was simply restarted a
  few times and is running normally is not reported.
- Commissioning: the hint to restart the controller when no device was discovered now
  also goes by the reason code matter-server 1.6.1 sends with the error, not only by the
  wording of its message.
- "Allow test/development device certificates" now says what it does with matter-server
  1.6.0 and later: besides test/development certificates, it also accepts a device that
  does not report the vendor or product ID its certification is checked against. The
  log warning shown when it is on says the same.

## 2026.38.1 — Documentation: two decision records accepted, bridge restart note

No code change.

- ADR-0019 (a real setting may be withheld from the settings report) and ADR-0020 (a
  setting's state is trusted in the dialog only once read this run) are now Accepted;
  both describe what 2026.38.0 shipped.
- Known issue (issue #393): after the Matter bridge restarts (an update or a reboot),
  exported accessories can be unavailable for 60 to 90 seconds while the bridge restores
  each ecosystem's subscriptions, and the log may show "bridge node is not responding"
  and "still not attached" warnings meanwhile. It recovers on its own.
- The 2026.35.0 entry no longer says the bridge is unsoaked against Apple Home and Alexa.

## 2026.38.0 — Door lock settings, and a restart hint when commissioning finds no device

- New (issue #368): a Matter lock's **Edit Device** dialog now offers up to three
  settings, each shown only if that lock says it implements it: **Auto-relock**
  (seconds; 0 turns it off), **Wrong-code limit** (attempts, 1-255) and **Lockout
  time** (seconds, 1-255; how long code entry is disabled after too many wrong
  codes). Like other device settings they are stored on the lock itself, are read
  back after a change, and each has a state you can use in triggers. Locks you
  already have gain them on upgrade with no need to recreate the device.
  Matter sets no upper limit on auto-relock; the plugin caps what you can enter at
  86400 seconds (one day) by choice. Separately, a reading past 2,147,483,647 is never
  stored in a state (it would overflow SQL Logger's integer column and stop that
  device's history); the setting then shows as not read. A lock already holding more
  than a day keeps its value unless you change it.
- A setting whose value the device has not reported yet now shows blank in the dialog
  (a picker leads with "Not read from the device yet (leave unchanged)"), and
  "unknown" on the device, instead of Indigo's default 0 (which looked like a real
  value; for auto-relock it read as "off"). Leaving it alone changes nothing; typing or
  choosing a value, including 0, writes it. This applies to the existing sensor and relay
  settings too. The values shown are the last the device reported, including for a
  device that is currently unreachable. A save no longer refuses a value you did not
  change. After a change the lock does not confirm, the setting is "not read" again the
  next time you open it. Restarting a device in Indigo no longer overwrites a newer
  value with an older one, and no longer clears its unreachable flag.
- With the power-on behaviour setting for dimmers (2026.37.0): a device reporting "previous
  state" counts as read. It shows the "Previous state" row (not "Not read from the device
  yet"), and a write whose read-back comes back null is recorded as "previous state".
- A setting edit that cannot be sent is now refused when you click Save, with a message on the
  field: "Not connected to matter-server, so this cannot be written now" or "This device is
  unreachable". Clear the field (or leave the picker as it was) to save the rest. An untouched
  field is judged against the value the dialog opened with, so a change made by another app
  while the dialog is open is not overwritten by saving. Only one settings dialog per device
  can be used at a time; if the dialog's starting values are unavailable (it was reopened, or
  the plugin restarted), nothing is written and the log says to reopen it. There is no way
  to force a resend of the value the dialog opened with: change it and change it back.
  A settings dialog that was never closed (a crash) stops blocking that device after ten minutes.
  A value equal to what an older, replaced settings window started with is refused in the dialog (it cannot be told apart from a stale save): reopen the settings and set it again.
  The dialog says why values may be out of date (device unreachable, or plugin not connected).
- Fix: a Matter node device's own "reachable" state was written in a way that cleared its
  "unreachable" flag the moment it was set, so a node going offline could show as fine.
- A failed or unconfirmed setting write no longer marks the whole device as in error (a lock
  keeps showing Locked/Unlocked, a relay on/off). The failure is recorded on a new text state,
  **Settings Error**, on every device type that has settings, e.g. "Auto-relock time: the
  device rejected 99999 seconds", shown in the Edit Device dialog and usable in triggers. It is
  cleared per setting by the next successful write of that setting, or by the device later
  reporting the value you asked for, and not by unrelated reports. The Event Log ERROR line is
  unchanged. The device error flag now means "unreachable" only.
- The existing sensor and relay setting states now carry a display value (the number with
  its unit, or the option name, such as "Standard"), and while a state shows "unknown"
  its numeric value, which triggers compare, is still the previous number.
- Fix (issue #368): when matter-server reports "No commissionable device was
  discovered", the error (Event Log, and the message dom.io shows) now
  suggests Plugins ▸ Matter ▸ **Restart the Matter controller** and retrying with a
  fresh pairing code (or, if you run matter-server yourself, restarting it there). That was the fix for the reporter's Aqara lock after a
  long-running matter-server stopped hearing it. The cause is not confirmed, and
  nothing is restarted automatically. Other commissioning errors are unchanged.

## 2026.37.0 — Power-on behaviour setting for dimmers and colour dimmers

- New (issue #360): a dimmer or colour dimmer that implements the OnOff Lighting
  feature now offers **After a power cut:** (Off / On / Toggle) in its Edit Device
  dialog, the same setting on/off relays already had, with a **Power-On Behaviour**
  state showing what the device holds. It is only shown when the device's own
  attribute list says it supports it. Existing dimmers pick it up on upgrade;
  nothing needs recreating. The "settable attributes not offered yet" log message
  no longer lists StartUpOnOff for them.
- A device that reports "restore the previous state" (null, the usual factory
  default) is shown as **Previous state** in the dialog and as state value 255
  ("previous state") for triggers, instead of a made-up "Off". That choice can be
  **shown but not set from Indigo yet**: Indigo cannot write it back. Picking Off,
  On or Toggle works as normal, and saving without touching the setting changes
  nothing. This also fixes the same wrong "Off" on on/off relays.
- Log lines for this setting now name the choice ("After a power cut is now On").

## 2026.36.0 — The Thread mesh report reads routers live and stops calling an unreachable device "detached"

- Fix (issue #348): **Report Thread mesh…** with the live-read option on (and the
  Thread page's **Refresh (live)**) now reads every node, routers included. Before,
  routers were skipped on the assumption that a mains-powered node's cache is fresh,
  but a router's neighbour and route tables are never refreshed by matter-server's
  subscription, so they could be hours out of date. The checkbox is now **Live-read
  every node first**; `?live=1` is unchanged. Reads still run at the same time, so a
  live report takes at most about 50 s however many routers you have.
- Fix (issue #348): a live answer only replaces the cache when it is usable. If a node's
  live read fails, times out, or comes back unusable (no RoutingRole, RouteTable,
  PartitionId or LeaderRouterId, a neighbour table whose rows none could be parsed, or an
  empty neighbour table from a node whose role is unchanged and still attached while the
  cache had neighbours), the node keeps its cached data, is listed under
  **Unreadable** with the reason (naming each attribute that failed), and carries the
  `stale` note. It is never half cached and half live. A node that really has detached (live role Unassigned or Unspecified, empty
  tables, no partition), or split off as the Leader of its own partition, is a correct
  live answer and is shown as such, flagged `detached` / `role_unknown` / no neighbours.
- Fix (issue #348): a child a router's cache listed but its usable live table no longer
  does is not drawn as an anonymous child of that router; the node's block says so
  ("child 0x5C04 was in matter-server's cache but is absent from this router's live
  neighbour table (it has left or re-attached elsewhere) ..."). If the router's live read
  fails, its cached children are left exactly as they were.
- Fix (issue #348): every cached node now carries the `stale` note, routers included, and
  it says a router's neighbour and route tables are never refreshed by subscription.
- Fix (issue #348): the Thread page's header badge follows what the survey did: **LIVE**
  only when every node was read live, **PARTLY LIVE** (with "n of m") when some were, and
  **CACHED** when a live read was asked for but no node answered. The stale-cache banner
  is based on the cached nodes only. Nodes matter-server marks unavailable show an
  `unreachable` chip in the Nodes table. The menu report only says "could not be
  live-read" for nodes whose live read was asked for and failed.
- Fix (issue #369): the Flags section no longer says `detached` for a node the controller
  merely reports as unavailable. `detached` now means the node's Thread role is
  Unassigned, and nothing else. A device matter-server marks unavailable gets a new
  `unreachable` flag that says only that, says it is not about Thread attachment, and
  says whether the Thread data shown is matter-server's cache or a live read succeeded
  anyway. A node whose Thread role could not be read (or is Unspecified) gets a separate
  `role_unknown` flag. `unreachable` and `role_unknown` are both BAD, so the
  `threadHealth` state a trigger might watch is unchanged. A node that is both Unassigned
  and unavailable gets both flags.

## 2026.35.2 — Toggle follows what Indigo shows, not what the bulb believes

- Fix (issue #367): Indigo's Toggle on a light (relay, dimmer or colour dimmer)
  was sent to the device as Matter's own `Toggle`, which flips the device's idea
  of its state. When that differs from what Indigo shows (IKEA KAJPLATS bulbs keep
  reporting "on" while dark after a power cut) you got the opposite of what the
  screen promised. Toggle now sends `Off` if Indigo shows the light on and `On` if
  it shows it off, the same way the plugin's locks, valves and thermostats already
  behave. It falls back to Matter `Toggle` only when Indigo has no usable on/off
  state for the device. Dimmers are judged by their on/off state, not brightness.
- User-visible consequences. If Indigo shows a light as off while it is actually
  lit, Toggle sends `On` and nothing visible happens; a second Toggle then turns
  it off. Two Toggles sent before the device has reported back used to return the
  light to where it started (Matter `Toggle` twice); now both read the same shown
  state and send the same command, so it ends in that state.
- Explicit On/Off is also safer when a command times out and is retried: a late
  command plus its retry give the same end state, where two Toggles would cancel.
- The Matter `Toggle` fallback is defensive and not expected on real devices
  (relays and dimmers always have an on/off state). If it is ever used, one
  warning per device per plugin run names the device and the value.

## 2026.35.1 — A null attribute update no longer turns an on/off device off

- Fix (issue #374): matter-server 1.5.0 and later report an attribute that has been
  removed from a node (after a firmware update or a re-interview) as an ordinary
  update whose value is null. The plugin read a null on/off value as "off" and
  wrote it to the device. A null now means "no value known": the plugin keeps the
  device's last state, or its creation default if no value was ever received, and
  logs one info line per device and attribute naming the device, node, endpoint,
  cluster and attribute (repeats stay at debug). A null can also be a nullable
  attribute that is temporarily unknown, so the line does not say "removed". The same applies to a null in a node's initial snapshot. Every other
  device type already ignored nulls; this is now enforced in one place for all of
  them. Thread diagnostics still reads a null neighbour table as "unknown" as before.
  Nothing here changes which matter-server the plugin uses.

## 2026.35.0 — Bridge 0.18.0: three Matter export fixes on matter.js 0.18

Needs **bridge 0.18.0** (Install/update the Matter bridge; the plugin now pins it).
The plugin/bridge protocol is unchanged (still v2), so no handshake or minimum-version
check moves.

- Upgrade (issue #375): the bridge node now runs on matter.js 0.18.0 (was 0.17.8). A
  bridge commissioned on 0.17.8 starts on 0.18.0 with the same fabric and endpoints in
  a matter.js test controller, and has since run against real Apple Home and Alexa
  (see 2026.38.1 for the one thing that showed up). matter.js 0.18 now also publishes a Groupcast cluster
  and the Auxiliary ACL on the bridge's root endpoint, and logs a device-type warning
  for a smoke or CO alarm exported without a battery (it always lacked the Power Source
  cluster its device type calls for; 0.18 is just the first version to say so).
- Fix (issue #338): turning a device off from Indigo while an ecosystem's timed-on
  countdown (`OnWithTimedOff`) was running could fail with a transaction conflict,
  leaving Indigo showing off and the ecosystem showing on. The bridge now waits for the
  countdown's lock instead of failing. The same wait protects pushing a device on.
- Fix (first pairing, found in review): matter.js 0.18 now really ends the window an unpaired
  bridge advertises on after 48 hours (0.17.8 never did), so a bridge left unpaired for two days —
  or two days after a factory reset or after its last ecosystem was removed — stopped being
  discoverable while the pairing menu still said it was advertising. The bridge now reports the real
  window state and re-enters commissionable mode itself (same pairing codes) within a minute, or at
  once when you ask for the pairing codes. A paired bridge is unaffected.
- Fix (issue #203): restarting the bridge node mid-countdown left the device on for
  good, because the countdown timer lived only in memory. The bridge now records each
  timed-on countdown it starts (its end time, in a small `countdowns.json` beside
  `endpoint-map.json`, which countdown activity never rewrites) and clears that record when the countdown ends, when the device
  goes off by any route, and when the endpoint is removed or freshly exported. After the
  next attach it turns off, in Indigo, a device that reads on with a recorded countdown
  and no timer running: at once if the end time has passed, otherwise when it does. It
  never infers a lost countdown from the remaining time alone, so a controller writing
  the On-time attribute, or a device you re-export while its old countdown was
  pending, is left alone. The off is sent only after the attach has completed, carries a
  reason, and is logged in the Indigo log (`turning "<name>" off — its timed-on countdown
  was lost when the bridge node restarted`). The recovery never marks itself done: Indigo's confirmation that
  the device is off does, so an off that was never executed is sent again at the next attach
  (a countdown that ends naturally while the plugin is detached is the one case where the off is
  dropped and the device stays on, as before); a recovery that fails is reported in the Indigo log. A controller changing the On-time
  of a running countdown moves or cancels the record with it. A countdown that is still
  running (a plugin-only reconnect) and a device Indigo reports off are left alone.
  **Known limitations:** a countdown already running when the bridge is upgraded (started under
  bridge 0.17.x, or recorded by an earlier unreleased build) has no recorded end time and is not
  recovered; and if you turn the device off and on again in Indigo while the
  node is down, that deliberate "on" is indistinguishable from the lost countdown and is
  turned off.
- Fix (issue #355): un-exporting a device, restarting the bridge node and exporting it
  again brought the accessory back showing its old state (on/off, brightness, colour
  temperature) instead of the state sent with the export. The bridge now applies those
  states when it creates the endpoint. A failure to do so is reported naming the device and
  saying the accessory is live but may show stale state, instead of "nothing is exported",
  and the plugin re-sends that device's state on its next change.
- New: the plugin now warns, once per connection, when the running bridge node is older than
  the version this plugin release installs, naming **Install/update the Matter bridge**
  (and notes a newer one), like the existing matter-server check.
- Internal: the bridge pins matter.js's device-type validation to `warn` explicitly, so a future
  matter.js default change cannot refuse the mains smoke/CO endpoint and abort every attach; and
  the commissioning window passes its duration to matter.js 0.18's own window timer so the two
  agree (an expiry is still reported as expired).
- Internal: the session-hygiene age in the bridge log is now a whole number of
  milliseconds (matter.js 0.18 reports session times on a monotonic clock; only
  differences between them are used).

## 2026.34.1 — Stopping the bridge node on purpose is no longer reported as a failure

- Fix (issue #366): an un-export that had completed was repeated on every plugin
  start while the export list was empty, with "'Dict' object has no attribute
  'pop'" in the log. The "outstanding un-export" flag is now actually cleared. The
  same mistake in the node device's config dialog is fixed too.
- Fix (issue #366): **Stop the Matter bridge node** no longer sometimes warns that
  the agent "could not be stopped" when launchd was merely slow to drop it; the
  plugin now waits up to two seconds before deciding it failed. A node that really
  is still running afterwards still gets the warning.
- Fix (issue #366): about two minutes after a deliberate stop, the plugin no longer
  logs a false "did not survive its own bootstrap" error. A job that dies on its
  own still does.
- Fix (issue #342): after **Stop the Matter bridge node** the Event Log no longer
  fills with a "bridge node connection lost" warning on every reconnect attempt
  (about 120 an hour), followed by "still not attached" and "not responding"
  warnings carrying an old error-log tail. You now get one info line saying the node
  was stopped from the menu and how to bring it back (changing an export, reloading
  the plugin, or Install/update). Starting the node again, or it attaching, switches
  normal reporting back on, so a start that then fails is still reported in full. A
  stop that did not take is not treated as a deliberate one.

## 2026.34.0 — Warn when matter-server is older than this plugin release expects

- Fix (issue #75): upgrading the plugin never upgraded matter-server. The pinned
  version moved on, but the npm install only runs from **Plugins ▸ Matter ▸
  Install/update the Matter controller (matter-server)**, so a server could sit on
  0.6.x for months while looking perfectly healthy. The plugin now compares the
  running version with the one it is built for when it connects. If the plugin
  manages matter-server and it is older, one Event Log warning names both menu
  items to run: **Back up the Matter fabric…**, then **Install/update the Matter
  controller (matter-server)**. If you run matter-server elsewhere (remote mode),
  you get an info line instead, since the server has to be upgraded where it runs.
  A server ahead of the pin gets an info line in both modes.
- A pre-release of the pinned version (for example `1.2.2-alpha.0-…` against 1.2.2)
  counts as older.
- If the server's version cannot be read, the plugin says so once rather than
  silently skipping the check.
- Each case is reported once per plugin start (again if the running version
  changes), and never delays the reconcile.
- The HTTP status response gains `matterServerPinnedVersion` and
  `matterServerVersionStatus` (`current`, `older`, `newer` or `unknown`).

## 2026.33.0 — Replace a Matter node…, for a device you factory-reset and paired again

- New: **Plugins ▸ Matter ▸ Replace a Matter node…** (issue #364). When a
  device is reset and paired again it gets a new node number and the plugin
  created a second set of Indigo devices for it, leaving everything that
  refers to the originals pointing at a dead node. This points the original
  Indigo devices at the new node and deletes the new duplicates, so ids, names,
  settings and every trigger, schedule and control page that uses them carry
  on unchanged.
- It shows a preview first, and refuses (changing nothing) if the nodes have
  different devices (unless you tick "Matching only"), if a duplicate is
  exported as a Matter accessory, if anything refers to a duplicate, or if
  Indigo could not check. A partial result is reported as an error that names
  what was skipped.
- Optionally tries to remove the old node from the fabric afterwards. This
  usually fails for a reset device, which is fine: it warns and the replacement
  stands.
- Known limit: Indigo's dependency check cannot see references inside plugin
  settings (such as Lamplighter zones), so those are not checked. See
  `docs/MATTER.md`.

## 2026.32.10 — Ships the Alexa 15 s stall fix (bridge 0.17.5)

- The 2026.32.9 fix lives in the bridge node, which is a separate npm
  package. This release moves the plugin's pinned bridge to
  `indigo-matter-bridge@0.17.5`, so the fix now reaches installs: Alexa no
  longer stalls ~15 s on the first command after a minute of quiet. See
  2026.32.9 for the details.
- Nothing else changes.

## 2026.32.9 — Alexa no longer stalls ~15 s on the first command after a minute of quiet

- Fixed: the first command after a minute or more of quiet could take ~15
  seconds to run from Alexa (and any other controller that polls rather than
  subscribes). The bridge was silently dropping a controller's session once
  it had been quiet for 60 seconds, without telling the controller. The next
  command went out on a session the bridge no longer had; the bridge ignored
  it, and the Echo kept retransmitting for ~15 s before it gave up and
  reconnected. Measured on a real home: 235 such stalls, median 15.3 s.
- What changed: the bridge no longer closes sessions just because they are
  quiet (60 s) or old (4 h). The one cleanup that remains is unchanged: when
  a controller opens a NEW session, its older sessions are closed. That is
  safe because the controller already holds the replacement. matter.js's own
  per-controller session cap remains as a backstop, though it also closes
  sessions silently; with one session per controller it should not trigger.
- The `sessionHygiene.closed.dead` and `closed.rotated` counters in the
  bridge's status report are kept so the frame shape does not change, but
  they are now always 0.
- **Bridge package 0.17.5 must be published to npm and the plugin's
  `DEFAULT_INSTALL_SPEC` pin moved to it before this reaches users**; this
  release only carries the source change, the docs and the version bumps.
- Technical note: `NodeSession.initiateForceClose` sets `#isPeerLost` in
  matter.js 0.17.8, so `close()` skips `gracefulClose` and no CloseSession is
  sent. `session-hygiene.ts` therefore lost `deadSessions`, `rotatableSessions`,
  `periodicSweep`, `DEAD_SESSION_QUIET_MS` and `SESSION_MAX_AGE_MS`;
  `pollHygiene` is now diagnostics-only (per-peer live-session counts). A
  graceful CloseSession was considered and not built (a controller's
  reaction cannot be verified from here, and it would still end a session a
  polling controller regards as healthy); raising the quiet threshold would
  only have reduced the stall's frequency. The log warning when hygiene stops
  watching now names only the superseded-session mitigation. A failure in the
  read-only per-peer diagnostic no longer switches the superseded sweep off.

## 2026.32.8 — storage-lock crash-loop: a correct, corroborated diagnosis

- The "matter-server is not responding" error the plugin logs when it can't
  reach the controller after several attempts now correctly diagnoses a
  stale storage lock: it names the pid currently recorded in `matter.pid`
  and what that process actually is (via `ps`), and says plainly when the
  pid does not belong to a Matter process at all, or when `matter.pid` is
  missing/unreadable, or when the FATAL line named a different pid than
  `matter.pid` currently does (both are named). It no longer tells you to
  reboot the Mac — that was never the fix — and it no longer claims "lost
  the port bind race and exited on EADDRINUSE" unless the error log
  actually says EADDRINUSE.
- The diagnosis now only trusts a FATAL line that is actually recent:
  matter-server's error log is append-only across restarts, so a FATAL
  from an earlier crash-loop (or an earlier day) could previously be
  reported as the cause of a failure happening right now. Every FATAL line
  carries its own local-time timestamp, which is now checked against this
  LaunchAgent instance's last bootstrap (or, absent one, a bounded recent
  window) before it is trusted; matter-server's ANSI colour codes are also
  stripped before matching and before any line is quoted into a message.
- Considered and deliberately NOT shipped: a mid-run self-heal (sweep +
  restart the controller the instant this diagnostic fires). PR #354's
  stale-lock sweep already runs at every plugin start, which is after
  every reboot — the case that matters — so a second sweep triggered from
  inside the live crash diagnostic only added a way to race the fabric
  restore and the Restart menu, for a narrower case that a stale/old FATAL
  line in the append-only log could trigger spuriously. Plugins ▸ Matter ▸
  **Restart the Matter controller** still runs the sweep on demand and
  remains the documented remedy.
- Technical: `LaunchAgent.last_fatal_line()` / `describe_fatal_cause()`
  (`launch_agent.py`) classify the tailed err log into a `FatalCause`
  (storage-lock / port-conflict / other), freshness-gated via a new
  wall-clock `now` seam and `_bootstrap_wall_time`; both the post-bootstrap
  VERDICT_DEAD diagnostic and the live-crash diagnostic in `plugin.py` now
  read from it instead of a hard-coded guess.

## 2026.32.7 — two more warnings that were silently going nowhere now reach the Event Log

- The "battery level above 100" warning (clamped to 100, logged once per
  device) now actually appears in the Indigo Event Log. It was being logged
  to a module logger with no handler attached in production, so it has
  never been visible to a user, even though the whole point of the warning
  is to surface a misbehaving device.
- When a device cannot be classified for export (and is listed as a device
  error in the export picker), the error and its traceback now appear in
  the Indigo Event Log too, explaining why — before, they went to the same
  kind of unattached logger and were invisible.
- Technical: `battery_percent` (`export_handlers.py`) now logs through
  `_PLUGIN_LOG` (`logging.getLogger("Plugin")`, the same logger the module's
  other user-facing notices already use), not `_LOG`. `export_catalog.py`'s
  `classify()` gets the same treatment, through a new `_PLUGIN_LOG` of its
  own. No bridge-node change.

## 2026.32.6 — a warning in the Event Log when a dimmer is reported on at brightness 0

- The plugin now logs a warning in the Indigo Event Log, once per device per
  plugin run, if a dimmer is reported ON at brightness 0. It explains what that means for
  how the light shows in the ecosystem: the exported Matter light keeps
  showing its last brightness instead of dropping to a minimum, so Apple
  Home/Alexa may show it on at that previous level — harmless if it is
  momentary while the device turns off; if it persists, the device's own
  plugin is reporting on-at-0.
- Technical: the check lives plugin-side, in
  `DimmableLightExport.states_for` (`export_handlers.py`), and so covers all
  three light roles — `dimmableLight`, `colorTemperatureLight` and
  `extendedColorLight` all route through it; `windowCovering` is unaffected.
  It is diagnostic only — `states_for` still returns `{"onOff": true,
  "level": 0}` exactly as before, nothing pushed to the bridge changes. This
  is deliberately plugin-side rather than node-side: the bridge node only
  ever sees the CHANGED keys of one push, so a dimmer that is already on and
  simply drops to 0 arrives there as a bare `{level: 0}` with no `onOff` in
  the same frame — indistinguishable from the routine off-in-two-frames
  shape the node must stay silent on. The plugin's `states_for` runs against
  the whole device on every update, so it is the one place that can see a
  device reported on at brightness 0 at all. It still cannot tell a
  persistent on-at-0 from a momentary one mid-turn-off, which is why the
  message says so and why it is latched once per device. ADR-0017
  accepted, as unreachable, that a device reporting on at brightness 0 would
  show in the ecosystem at its retained level rather than the Lighting
  minimum (`retainLevelWhileOff()`, `bridge-node/src/endpoints.ts`); a breach
  of that premise now leaves a line in the Event Log. Fixes issue #357.
- Test pins: on the Python side (`tests/test_export_handlers.py`), the
  warning fires exactly once per device and names it, does not re-fire on a
  repeat call, is keyed per device, never fires for a routine off/on-at-50%/
  on-at-1%/a device that cannot report brightness at all, fires for all
  three light roles, and does not fire for `windowCovering`; plus the
  existing pin that an off dimmer reports `level` as the exact int `0`, not
  floored to `1` — which would defeat #353's retention, since `level: 1`
  overwrites the retained level with `currentLevel` 3 on every off (whether
  Alexa overrides at that level is untested). On the bridge-node side
  (`bridge-node/test/registry.test.ts`), a mutation-kill pin: an emptied
  `levelControl: {}` left after `retainLevelWhileOff` strips `currentLevel`
  is deleted from the patch, so a bare `level: 0` and a routine off make no
  `endpoint.set()` call at all. Tests only — the published `bridge-node`
  package is unchanged at 0.17.4, no npm publish needed.

## 2026.32.5 — Alexa's "turn on" no longer forces a dimmer to 100%

- Saying "Alexa, turn on `<dimmer>`" no longer overrides the dimmer's own
  on-level. An exported dimmable, colour-temperature, or extended-colour
  light now receives a plain "on" from Alexa and nothing else, so it comes on
  at whatever level the dimmer itself chooses — its configured on-level, or
  its last level, as the hardware decides — instead of being driven to
  maximum brightness. The bridge passes on no brightness of its own. (Live-
  tested on a dimmable light; the colour-temperature and extended-colour
  roles run the same code path but were not individually live-tested.)
  **Known caveat:** a light that has not been turned on since this update
  (or since it was first exported) can still be driven to 100% on its first
  Alexa turn-on; after that first turn-on the override stops. See
  `docs/DEVICE-NOTES.md`'s "Alexa's Matter "turn on" for dimmable lights
  (#353)" entry if a light opens at an unexpected level.
- `bridge-node` **0.17.4**: `retainLevelWhileOff()` now withholds a pushed
  `level: 0` from ever writing Matter's `currentLevel`, full stop, for a
  `dimmableLight`/`colorTemperatureLight`/`extendedColorLight` endpoint — no
  on/off test any more, so `currentLevel` simply keeps the last non-zero
  level Indigo confirmed regardless of what the same push (or the endpoint's
  own attribute) says about `onOff`. Fixes issue #353: Alexa was observed
  sending `onOff.on` followed, tens of milliseconds later (40–85 ms
  observed), by a separate plain `moveToLevel(254)` (not the `WithOnOff`
  variant Apple Home was observed using). The bridge still forwards that
  command completely unchanged (`executeIfOff` stays seeded `true`) — the
  fix works by removing the condition under which Alexa was observed sending
  it in the first place (an endpoint already advertising a non-minimum
  level), not by neutralising the command itself. Live, that measurably
  changed what Alexa sent: with a retained level advertised while off, Alexa
  sent `on` alone (5 of 5). An earlier attribute-gated version of this rule
  was built, passed review, and was replaced after being measured to
  re-open #353 for an off pushed across two frames instead of one — see
  ADR-0017. No plugin (Python) change, no protocol frame change. See
  ADR-0017 (confirmed live against a real Alexa fabric, 2026-09-19, both
  arms from one Alexa controller) and `BRIDGE_PROTOCOL.md` §4.2.
- `bridge-node` **0.17.4** published to npm; `DEFAULT_INSTALL_SPEC` moves to
  `indigo-matter-bridge@0.17.4` (publish first, then the pin — CLAUDE.md). After
  updating the plugin, run **Plugins ▸ Matter ▸ Install/update the Matter bridge** to
  pick up the new node; the fix is in the node, not the plugin.

## 2026.32.4 — a rebooted Mac can no longer wedge a LaunchAgent behind a stale storage lock

- New `LaunchAgent.clear_stale_storage_locks()`, run immediately before
  bootstrap on `start()`, `restart()`, and the fresh-bootstrap path in
  `_apply_plist()`. matter.js's own stale-lock check
  (`@matter/nodejs/src/fs/lock-utils.ts`, `staleReason`) only compares the
  recorded pid's token against its own; for any other pid it does a bare
  `process.kill(pid, 0)` and calls the lock live the moment that succeeds.
  After a reboot, macOS is free to hand that recorded pid to anything —
  2026-09-15 22:03 on jarvis, pid 1621 (the pre-reboot matter-server) came
  back as `IndigoPluginHost3` running Home Intelligence, an unrelated,
  still-live process — so matter.js never cleared the lock and matter-server
  crash-looped on `"Storage is locked by another process"` for 28 minutes
  across 155 attempts.
- The new check walks the agent's storage root and its immediate
  subdirectories, **never following a symlink** out of that tree
  (matter-server keeps its lock at the root; the bridge keeps one per subdir
  — `config/`, `certificates/`, `vendors/`, `ota/`, `server-1-fff1/`, …), and
  clears a `matter.lock` only when the recorded pid is dead, or — if it is
  alive — an ORDERED judgement of it: a readable command line settles it
  outright (naming this agent's package and storage path ends the decision
  as "ours", full stop; naming anything else is stale), and only when the
  command line is unreadable does a live process having started later than
  `matter.pid`'s mtime (the reboot-proof signal) get a vote. When nothing can
  decide either way — an unusable `ps`, an unreadable/missing-but-probe-
  failed `matter.pid`, or an unreadable command line plus an unknowable
  process age — the lock is left exactly as found and the plugin says so,
  naming the pid and which probe failed, rather than silently reporting a
  clean sweep — matching the workspace's degradation-path convention, since
  clearing a live server's lock would corrupt a running fabric. A binary or
  truncated `matter.pid` (what a power cut mid-write leaves) is handled
  without raising, and a lock the plugin fails to remove (e.g. a read-only
  directory) is reported as a failure, never as a false "cleared".
- matter-server is an upstream package (0.17.9, the current stable, ships a
  byte-identical `lock-utils.ts`), so this is carried on our side rather
  than waited on upstream.
- Review fix: `_apply_plist()`'s "healthy and untouched" branch (matching
  plist digest, a live managed pid, no orphan to reap) used to return
  *before* ever reaching the sweep. That is exactly what a reboot-reused
  pid's crash-loop looks like the instant a plugin reload samples it —
  launchd keeps respawning the doomed process every ~10s, and whichever
  attempt is alive at that instant has the right digest and nothing for
  `reap_orphan_servers()` to reap (the reused pid belongs to someone else's
  legitimate process). "Reload the plugin" is the natural remedy a stuck
  user reaches for first, so that branch now sweeps too, before returning —
  still without re-bootstrapping a job that stays launchd's to respawn.
- Review fix: `reap_orphan_servers()`'s SIGTERM path already polled until
  the signalled pids left `ps`; the SIGKILL branch signalled and returned
  immediately. All three sweep call sites run right after it, and a
  just-KILLed pid stays visible in `ps` — with its full, still-matching
  command line — for a beat after `kill(2)` returns, so the sweep read it as
  a live owner (`LIVE_PID_OURS`) and left its lock in place. That was the
  worst case to miss: a SIGKILLed matter-server never runs matter.js's exit
  handler, so unlike a clean SIGTERM exit it has definitely *not* released
  its lock, and the fresh bootstrap that follows would die on the exact
  `"Storage is locked by another process"` failure this feature exists to
  end. The SIGKILL branch now waits the same way the SIGTERM branch does,
  and reports a pid that is still present once that wait is exhausted.

## 2026.32.3 — colour-temperature writes are temperature-only again

- `ColorTemperatureLightExport._set_color_temp` no longer co-writes
  `whiteLevel` alongside `whiteTemperature`. The co-write was added in #281
  (2026-08-23) because the z2m plugin's colour handler at the time could not
  take a CT-only write without a missing `whiteLevel` reading as 0 and
  switching the lamp off; the z2m plugin's `plugin_color_control.py` (last
  modified 2026-08-26, after the workaround shipped) now handles `whiteLevel`
  and `whiteTemperature` as two independent writes, so the workaround is
  obsolete. It had also turned actively harmful: on a lossy Tuya TS0502B the
  combined write made the lamp echo its brightness back one point lower than
  commanded, which the next CT write re-sent, ratcheting the level down about
  one point per Apple adaptive-lighting tick — measured 40→39→38→37→36→35
  over an evening, three nights running.
- This is a **version dependency** on the z2m plugin build, documented in
  `docs/DEVICE-NOTES.md` — a rollback older than 2026-08-26 reopens the
  original #281 off-switch bug for CT-only writes.
- ADR-0013's commanded-colour-temperature-push machinery
  (`commanded_states`, `_push_commanded`, `CT_TOLERANCE_MIREDS`) is
  unaffected; it does not read or write `whiteLevel`.
- Supersedes PR #351, which is not merging.

## 2026.32.2 — the two node diagnostics 2026.32.1 silenced are back: bridge node pinned to 0.17.3

- `bridge-node` **0.17.3**: the #143 ghost-off note (an off push matching an
  already-off lamp while its timed-on countdown runs) and the HR-6 no-op line
  (a `stepColor` command dropped because CIE xy steps are not converted) are
  logged at `info` instead of `debug`, so they survive the `MATTER_LOG_LEVEL=info`
  the LaunchAgent now sets.
- Deliberately NOT promoted: `clampLogged`'s per-value "Clamped …" line. It
  sits behind eight call sites (percentages, battery, mireds, hue, thermostat
  setpoints, humidity, covering position, the CT patch) and fires only when a
  value was actually clamped — so it is a noise call, not a colour-only one.
  The cost is real: `endpoints.ts` documents that line as the fingerprint of a
  plugin-side unit bug (a °F thermostat pushing 68 landing on 50), and at INFO
  that fingerprint is no longer in the log. Promote it too if that ever bites.
- `bridge-node` **0.17.3** published to npm; `DEFAULT_INSTALL_SPEC` moves to
  `indigo-matter-bridge@0.17.3` (publish first, then the pin — CLAUDE.md).

## 2026.32.1 — the bridge node logs at INFO, not matter.js's DEBUG default

- The bridge LaunchAgent now sets `MATTER_LOG_LEVEL=info`. Nothing had ever set
  a level, so matter.js ran at its DEBUG default and launchd's `StandardOutPath`
  grew without rotation — 1.4 GB in a fortnight on the reference install, 99.5%
  of it per-message MRP and subscription chatter. INFO keeps every inbound
  invoke, subscribe and read, plus the session and endpoint-ready lines. The
  level is global, so the node's own two `logger.debug` diagnostics (the HR-6
  no-op line and the #143 ghost-off note) are silenced as well; promoting them
  to `info` in the node is the follow-up if they are wanted back.
  `AgentSpec` gains an optional `env`
  tuple to carry it; the matter-server agent is unchanged (it already logs at
  INFO), so only the bridge agent is re-bootstrapped once on the first start
  after this upgrade.

## 2026.32.0 — the Thread mesh page is drawn radially with role glyphs (#346)

The Thread mesh page's map was a three-row layout (leader row, router row,
child row) with same-layer links bowed into arcs to stay visible. It now
draws radially, styled after Apple's Thread Doctor app (Simon's own
reference, approved): the leader at the centre, every other router-layer
node on a ring around it, and every remaining device clustered on an outer
ring beside whichever ring-1 node it links to. A four-reviewer pass on the
first draft is folded into every bullet below, not called out separately.

- **Radial layout**: ring 1 (owned routers, foreign routers, and any
  non-router one hop off the leader) is ordered by a three-part objective —
  fewest router-to-router links crossing each other, then fewest chords
  passing through the centre's own label, then the shortest chords overall
  — exhaustive search for up to 8 nodes, a greedy walk above that, so the
  map is deterministic (same mesh, same picture) but no longer just
  alphabetical. Ring 2 clusters each device beside its own parent's
  position on ring 1; a device with no placeable parent gets its own
  trailing sector rather than a phantom guess.
- **A glyph vocabulary, not boxes**: filled circles for the leader/router/
  end device, a hollow ring for a REED, a rounded square for a router this
  plugin doesn't own, and a square split blue/purple when that foreign
  router is also the leader ("probably your border router"). The larger
  glyphs (leader, router, REED, unidentified router) carry their own RLOC16
  (the same 4-hex-digit id a neighbour table uses) inside them; an end
  device's glyph is too small for that, so its RLOC16 — like every glyph's
  — lives in its tooltip instead, alongside a red or amber triangle badge
  when it has a bad/warn health flag.
- **Quiet edges**: straight lines now (no more arcs — each is shortened to
  start and end AT its own two glyphs, not behind them; keeping a chord
  clear of a THIRD node is the ring-1 ordering objective's job, above, not
  this). No visible label on any edge, including a "poor" one (a short
  spoke gave a label nowhere to go without colliding with the far node's
  own name) — the colour, the node's warning badge, the flags list, and
  every edge's own tooltip (a hover on desktop; on a phone, rely on the
  colour, the badge and the flags list instead) already carry the
  RSSI/LQI/frame-error reading.
- **Four display bands, not the health thresholds**: excellent (≥ -65 dBm),
  good (-77…-66), fair (-87…-78), poor (≤ -88) — the map's OWN thresholds,
  deliberately separate from `thread_mesh`'s `RSSI_WEAK`/`RSSI_BAD` (still
  -80/-90), which still drive the health flags a node actually gets. A -78
  dBm link is still "good" for health but reads "fair" on the map — the two
  scales answer different questions and are allowed to disagree.
- **A collapsible legend**, moved out of the SVG into a `<details>` block
  under the map (collapsed by default, and now with its own background —
  it was unreadable in dark mode, sat on a hard-coded light-amber box with
  no dark override): every glyph's meaning — including a role this plugin
  hasn't resolved yet, and a minority-partition leader, which now draws (and
  sizes) as a router instead of falling through to that same "role
  unknown" glyph — the four bands plus Unknown (signal not reported),
  RLOC16/Partition/Frame-error definitions, and the leader-failover and
  unowned-router notes Thread Doctor's own legend carries.
- **A phone-width pass**: a 560px minimum width inside a sideways-
  scrollable wrapper, and name/role/RLOC16 fonts up to 14/11/12px, so a
  phone pans a readable map instead of shrinking an unreadable one. Node
  text carries the same halo edge labels used to, so a line running behind
  it reads as interrupted rather than struck through; a ring-1 (or
  straight-up ring-2) label now draws on the OUTWARD side of the ring
  instead of always below, and the warning badge always sits on the glyph
  corner OPPOSITE the label, so neither a line nor a badge ever sits on top
  of label text. A name up to 24 characters is shown whole; longer ones are
  cut to 22 visible characters. The role sub-line reads plain English
  ("Sleepy end device"), not the raw internal role name. The viewBox is a
  TIGHT bounding box around the drawn glyphs and labels (no square padding)
  — sized from the ACTUAL drawn label lines, name AND role each at its own
  font size, so a short name with a long role line can no longer clip past
  the edge, and UAT feedback that a square viewBox centred on the leader
  padded empty bands around the map's (usually asymmetric) content is
  fixed the same way: not square, not centred, just as big as the content
  plus a margin.

## 2026.31.0 — the Thread mesh report and page now show the cache's age (#344)

The Thread page/report already labelled data `CACHED` vs `LIVE`, but gave no
age — the badge's timestamp is when the page rendered, not when the data was
true. matter-server's `get_nodes` carries per-node `date_commissioned` and
`last_interview` — the cache's baseline (observed spread on real hardware:
hours to six days) — and this release surfaces it, per node, everywhere the
mesh is shown.

- **Per-node cache age**: the menu report, the IWS page, and the page's Nodes
  table all now show an interview baseline (`interviewed 6d ago`) and, when
  this plugin has itself seen a live cluster-0x35 event for that node since
  it last started, a `last 0x35 update 2h ago` alongside it. **The baseline
  is a LOWER bound, never "accurate as of"** — a stale `PartitionId` has been
  observed to survive a later interview, so this names when the interview
  happened, not how fresh the data actually is.
- **Cached stays the page's default; old data is highlighted, not hidden**
  (Simon's UX call): a per-node interview baseline older than an hour gets an
  amber `chip-stale` cell, and the header gains an `oldest node baseline`
  note plus an amber banner pointing at the existing "Refresh (live)" link —
  the note also says how many nodes have NO baseline at all, so a handful of
  fresh readings can never read as though the whole fabric were freshly
  surveyed. Never shown on a live render, and never invented when no node's
  baseline is known at all.
- **The live-0x35-event stamp lives in `device_sync`, not the cluster
  handler** — the handler is also invoked while priming a device from
  matter-server's cached snapshot at plugin startup, and stamping there
  would mark stale cache "just now" on every restart, exactly the lie this
  feature exists to remove. Only a genuine live `attribute_updated` event
  stamps a node; the stamp is in-memory only, never persisted.
- A future-dated timestamp (clock skew) never reads as maximum freshness —
  it degrades to unknown (`—`), the same as an absent field, rather than
  "just now" or worse "just now ago".

## 2026.30.3 — Report Thread mesh… runs in the background; dialog text fits (#339)

Field report against v2026.30.0: the "Report Thread mesh…" dialog's intro
text rendered wider than the dialog, and with live-read on, the survey (up
to ~50 s) timed out inside the dialog itself.

- **Backgrounded**: the menu now submits the survey to the async runtime and
  closes immediately — "the report will follow in the Event Log within about
  a minute." Every failure that used to come back as a dialog error (a
  timeout, matter-server unreachable, an unaddressable fabric, a partial
  live-read failure) now logs to the Event Log instead, keeping its exact
  former wording; only the destination changed, because the dialog is
  already closed by the time any of them could fire.
- **Dialog text fits**: the intro, checkbox label/help and footer were
  rewritten as short, separate `label` fields (which wrap) instead of long
  text crammed beside the checkbox (which does not).
- **Discoverable**: the report now ends with a link to the visual Thread mesh
  map page. `_pairing_page_url`'s URL-resolution logic was generalised into a
  shared `HttpApiMixin._iws_page_url(action_id)` so both the pairing QR page
  and this report can build a page URL the same way.
## 2026.30.2 — A bridge update is no longer logged as a crash (#340)

Updating the bridge node takes it down for ~16 seconds, and the plugin
reported that outage as though the node had fallen over: five per-attempt
`connection lost` warnings, plus "the bridge node is not responding" with a
tail of `bridge-node.err.log` attached as evidence — a file that is appended
to and never truncated, so in the reported case its newest line was eight
days old.

The controller side already had the answer: `plugin._expect_restart()` opens a
~30s window, and inside it the crash diagnostic is replaced by one line and
**deferred** — the client's failure latch is re-armed so a server that never
comes back still surfaces its real error on a later cycle. The bridge was
never wired to it.

- **The bridge gets the same window.** `ExportBridge.expect_restart()` /
  `cancel_expected_restart()`, armed by the install path **before
  `ensure_installed()`** — rewriting the LaunchAgent is itself what drops the
  socket, 1.1s before the first warning and 2s before any `restart()` runs, so
  a window armed around the restart alone starts too late.
- **The window is a claim that a bounce is in flight, so anything that
  disproves the claim closes it**: an attach, an attach *refusal* (a node that
  answers is up — and a failed update is exactly when a refusal is the line
  worth reading), a `stop()` (the window belongs to the client it was armed
  for, and must not be inherited by the next one), and every failure branch of
  the install. That last is now structural — one `finally`, so a branch added
  later cannot forget, including on a `BaseException` the handler cannot see.
  Expiry is the backstop for none of those happening, on a **monotonic**
  deadline: on a wall clock a backwards NTP step (macOS steps rather than slews
  a large offset) would extend the window by the size of the step.
- **The shared transport quiets its own reconnect warnings.** Those five lines
  come from `ws_json_client`, which both peers use — so a *controller* restart
  was equally noisy, just without the stderr dump. The client now takes an
  `outage_expected` seam and drops per-attempt connect failures to DEBUG while
  the supervisor's window is open. It keeps no copy of the window: a supervisor
  that disarms it goes loud again on the very next attempt, and one whose seam
  *raises* turns quieting off and says so.
- **The controller's own install menu had the same ordering defect** it was the
  model for — it armed after `ensure_installed()`, so a slow plist rewrite
  could still print this bug on the peer the fix was borrowed from. Both peers'
  windows are now monotonic and armed at the same point.
- **Quieting is not swallowing.** The repeated-failure hook still fires on the
  same schedule inside the window; the `logger.exception` branch (an unexpected
  teardown, not a refused connect) still gets its traceback; and a handshake the
  peer *answered* is never quieted at all — an update that produced an
  incompatible node must not be quieter than one that produced no node.

Not covered: the fabric-restore path (`fabric_backup.py`) also restarts the
bridge deliberately, through a different control seam and over a much longer
outage than this window is sized for. Neither is **Stop the bridge node**,
which is the nearest neighbour of all: it removes the plist but leaves the
client reconnecting, so a user-ordered stop still ends in the stale-error-log
report — a window is the wrong tool there, because the node is not coming back
(#342). The `reap_orphan_servers` warning during a planned bounce is factually
correct — whether it should be quieter is a separate call.

## 2026.30.0 — Thread mesh diagnostics: states, a report, and a read-only map (#334)

Thread devices commissioned through Indigo/Domio are invisible to Apple's own
Thread tooling (Thread Doctor only lists HomeKit accessories), even though
matter-server already caches every node's ThreadNetworkDiagnostics cluster
(0x0035). This release turns that cache into three surfaces, all read-only
(ADR-0004 — nothing here writes to a device, now or ever) and all built on
one shared model (`thread_mesh.py`). Two of the three — the menu report and
the IWS page — also share one survey coroutine (`thread_survey.py`), so the
cache-vs-live policy lives in exactly one place; the four `matterNode`
states are different — they are fed directly by `device_sync`'s existing
per-attribute dispatch (one changed attribute at a time, live or replayed
from the cache at device creation) straight into `thread_mesh`, and never
call `thread_survey` at all:

- **Four new `matterNode` states**: `threadRole`, `threadNeighbourCount`,
  `threadLinkRssi` and `threadHealth` ("ok"/"warn"/"bad"), kept deliberately
  short (ADR-0008) — only what a trigger would plausibly bind to. Channel,
  network name and partition are **not** states: the reason is ADR-0008
  itself (a shipped state is permanent, so the bar is "would a trigger
  plausibly bind to this"), not staleness — all four shipped states come
  from exactly the same cache and are equally stale for a sleepy device.
  Channel/network/partition simply are not the kind of thing an automation
  binds to; they live in the report and page instead, where `threadLinkRssi`
  is also never written as a `-128` sentinel when unknown (it is left
  untouched, alongside the other three states, until the neighbour table
  itself is known).
- **"Report Thread mesh…"** — a new read-only menu diagnostic alongside the
  existing settable-attribute report and attribute explorer. Prints roles,
  neighbour/route links (RSSI/LQI/frame-error), the leader, foreign routers and
  health flags to the event log, with an option to live-read every sleepy
  (non-router) node first for accuracy — routers are never live-read; they are
  mains-powered and polled continuously already, so their cache is not the
  stale one. A live-read timeout on one node still prints everything else
  (from cache) and says so, rather than silently thinning the report.
- **A read-only Thread mesh page**, served over the Indigo Web Server at
  `/message/com.simons-plugins.indigo-matter/thread` — the same report as a
  self-contained HTML page with an inline SVG map (no JS, no external assets,
  readable on a phone over the Reflector): the leader, every other router, and
  every non-router placed under whichever router it links to, edges coloured
  by RSSI and labelled with LQI/frame-error, plus the flags list and a
  per-node table. `?live=1` runs the same live-read pass as the menu item,
  with its own shorter per-node timeout (12 s vs. the menu's 30 s — a
  synchronous IWS handler's worst case would otherwise near 50 s) and a
  cache-only fallback when the live pass times out outright, rather than
  giving up entirely. A matter-server failure renders as the page's own
  error banner, never a silently empty map.
- **Foreign routers are shown but not named** — a router referenced by an
  owned node's tables that no Indigo device claims is drawn as "Router N",
  the fabric's leader captioned "probably your border router" when it is one
  of them. Naming them (via mDNS `_meshcop._udp` discovery of a border
  router's own ext address) is a separate concern, tracked as #335.
- **A non-router with no parent is unhealthy, not silently "ok"** — a
  SED/ED/REED whose neighbour table is known but has no usable parent link
  now gets a `bad` `no_parent` health flag; this check used to live only
  inside the router branch, so a detached leaf node reported clean.
- **A router's children that can only be partly matched to Indigo devices
  are no longer individually mislabelled** — which specific RLOC becomes
  which "child:0x.." box was a NeighborTable-iteration-order coin flip once
  some (not all) of a router's children were already attributed to an owned
  device; the unmatched remainder now collapses into one order-independent
  "N unattributed child(ren)" box instead.

## 2026.29.15 — the bridge-node suite stops hiding tests it did not run

Fixes #330. `npm test` reported `# fail 0` and `# skipped 0` on runs where it
had silently not executed whole suites. Counts alternated between two values —
144 suites or 141, never anything else — and the missing block was always the
same: `planReconcile (§3.1)` with its `battery composition (issue #220)` and
`driving-device rekey (issue #246/ADR-0011)` children. Eight tests of real
regression coverage could vanish from a green run with nothing to say so.

The proximate cause was `--test-force-exit`, which terminates the runner while a
concurrently-forked file is still streaming TAP. But that flag was load-bearing:
without it the suite hung indefinitely. Two leaks were holding the loop open.

**Every interface, not just loopback.** matter.js advertises mDNS on every
interface the host has, VPN tunnels included, and a send queued against a tunnel
that is not carrying traffic never completes — leaving UDP 5353 sockets and
pending `SendWrap` requests behind (`UdpMulticastServer utun8: UDP send
timeout`). `main.test.ts` already pinned its spawned children to loopback; the
four in-process files that stand up real `ServerNode`s did not. They now share
`test/loopback.ts`, which also replaces `main.test.ts`'s private copy.

**A responder nothing owned.** `MdnsService` is a service on the *Environment* —
`Environment.default`, a process-wide singleton — not on any node, so it outlives
the last node closed and keeps four UDP sockets open. Verified directly: 50
nodes started, 50 closed, sockets still held. `closeSharedMdns()` disposes it in
an `after()` hook.

With the flag gone, a **pre-existing failure it had been hiding** appeared:
`persistence.test.ts` reported 47 tests / 0 fail with the flag and 48 tests /
1 fail without. `VolatileEventStore.add()` issues
`storage.set("lastEventNumber", …)` without awaiting it, so a write can still be
in flight after `ServerNode.close()` resolves; deleting the scratch directory in
that window fails `ENOENT` and surfaces as an `unhandledRejection` attributed to
whichever test ran last. Cleanup now settles first, and stays tolerant, because
only matter.js awaiting its own write could close the race properly.

Three consecutive runs now give **676 tests / 144 suites / 0 fail**, exit 0, with
`planReconcile` and both its children present every time. 676 is the highest
count ever observed under the old flag — the 144-suite mode was always the
complete set, and every lower number was truncation.

## 2026.29.13 — ships the SIGTERM fix: bridge node pinned to 0.17.2

Release of the work banked in 2026.29.12, which changed only `bridge-node` and
so could not reach anyone until the node was published and the pin moved.

- `bridge-node` **0.17.2** published to npm.
- `DEFAULT_INSTALL_SPEC` moves to `indigo-matter-bridge@0.17.2` — the one line a
  release bumps, in step with `bridge-node/package.json`'s `version`.

What that carries, in full detail under 2026.29.12: the bridge node's
`SIGTERM`/`SIGINT` handlers now sit at module scope rather than on the last line
of `main()`, so a stop arriving during startup is a clean exit 0 with an ordered
shutdown instead of death by signal with nothing closed. A Matter node that came
online during the stop is closed and named in the log; the `main().catch`
shutdown guard logs rather than swallowing, keeping the `EADDRINUSE` marker the
plugin greps for out of the dark.

Existing installs pick the new node up on the next install/upgrade pass;
`launch_agent.py` warns when a running job's arguments have drifted from the
plist, so a stale node is visible rather than silent.

## 2026.29.12 — the bridge node answers SIGTERM from its first line, not its last

**bridge-node 0.17.2** (not yet published; the `DEFAULT_INSTALL_SPEC` pin still
points at 0.17.1 and moves when it is).

`main.ts` installed its `SIGTERM`/`SIGINT` handlers as the **last** statement of
`main()`. Everything before them — reading and writing `identity.json`, the
whole of `bridge.start()`, `ws.listen()` — therefore ran on node's default
signal disposition: a stop arriving in that window killed the process outright,
with no `close()` of the Matter node or the protocol socket and an exit code of
`null` rather than a number.

The visible symptom was an intermittent CI failure (#328): `main.test.ts`
resolves the moment it reads `Protocol WebSocket listening`, which
`ws-server.ts` logs from *inside* `listen()`, a few ticks before the old
`process.on` was reached — so on a loaded runner the test's own SIGTERM
sometimes landed in the gap. Twice, on PRs touching no TypeScript at all.

Handlers now live at module scope, in place before `main()` runs a line, and
what has to come down lives in a small registry that `shutdown` **drains**
(rather than a pair of variables it snapshots — `main()` keeps running during a
shutdown, so the protocol WS can register after the drain has already begun,
and a snapshot left that socket unclosed).

The registration *point* is the load-bearing part:

- The **Matter node** registers *before* `start()` resolves, because `start()`
  returns long after `server.start()` has brought the node online — mDNS
  advertising, sessions accepted, storage lock held — and only then wires churn
  detection, session hygiene and the endpoint-identity assertion. Registering on
  the return walked a stop straight past a running node. Its closer sequences
  itself behind the in-flight start rather than racing it, since `#server` is
  assigned before `server.start()`; the escape hatch bounds that wait, so a
  start wedged past it is a forced exit 1, which for a wedged bridge is right.
- The **protocol WS** registers before `listen()` and needs no sequencing:
  `close()` reads its own handle, so it is either a guarded no-op or an ordinary
  close of a live server.

`Shutdown complete` now names what it closed. A bare line certified three
different outcomes — everything closed, *nothing* closed because the stop beat
startup, and every close throwing — and nothing outside the process could tell
them apart, which is the shape the workspace's degradation-path rule warns
about.

`main().catch` defers to an in-progress shutdown so a step that rejects on its
way out cannot turn a clean stop into exit 1 — but it **logs** rather than
returning silently. That window is reachable with a real fault in it (a SIGTERM
landing while `listen()` rejects `EADDRINUSE`, confirmed against `ws`), and the
`console.error` there is this program's only writer to launchd's
`StandardErrorPath` — the file `_err_log_mentions_port_conflict` greps for
exactly that marker. Swallowing it would have hidden the one startup fault the
plugin knows how to diagnose.

Two claims worth recording as **false**, since both were believed while writing
this. The identity file was never at risk: `storage.ts` writes it through a temp
file and `rename`, so a death by signal leaves either the old file or the new
one. And launchd never read this as a crash on the plugin's own stop path:
`launchctl bootout` *removes* the job, so `KeepAlive {SuccessfulExit: false}` is
not consulted and no respawn was ever caused by this. The real cost was always
the unclean shutdown itself. Relatedly, `node.ts`'s comment that matter.js's
signal handlers "being registered first they run first" was made stale by this
change and has been corrected — matter.js's `ProcessManager` does install
handlers, gated on a `runtime.signals` var that defaults to **true**, and is
silent here only because `BridgeNode.start()` sets it false.

Covered by a test that SIGTERMs the child on its version banner, ~90 ms before
readiness (measured — an earlier draft of this entry claimed "seconds", which
was wrong by about 20×). Startup then completes alongside the shutdown, so the
guard is the *order* of the two log lines rather than the absence of one, and
the test asserts the node that came up during the stop was closed and named —
it fails against both the pre-#328 code (exit `null`) and against the first cut
of the fix (bare `Shutdown complete`). A restart on the same storage directory
pins that an interrupted start leaves a startable box and no temp-file debris,
SIGINT gets its own case, and `start()`'s timeout path now kills the child it
used to leak — an orphan holding mDNS 5353 for the rest of the run, which can
only have worsened the contention its own file header warns about.

## 2026.29.11 — one unreadable device no longer empties the migrate picker, and a broken matter-server answer is a 500

**API change (API.md v1.5).** The `diagnostics` endpoint returned 503
`matter_server_unreachable` for *any* failure reading a node — including
matter-server answering with a protocol error, or a fault in the plugin. Since
API.md tells the client to prompt the user to retry on a 503, that sent Domio
away to try again against a server that was up and answering, over a fault that
would recur every time. 503 is now reserved for the two conditions that really
mean "no answer" — the socket being down and the read timing out — and
everything else surfaces as 500 `internal_error`, which should not be
auto-retried. `TimeoutError` is named explicitly alongside `ConnectionError`
because it is a sibling of it under `OSError`, not a subclass; catching only
`ConnectionError` would have turned every timeout into a 500.

The shortcomings #310's review recorded, now fixed — and writing the test for
one of them found a defect nobody had recorded.

- **One unreadable device used to empty the whole "Migrate an exported
  accessory…" target picker.** The per-row guard that exists to stop exactly
  that read the device's id one line ABOVE its own `try`, so a device being
  deleted underneath the dialog escaped containment and the picker degraded to
  a single "(error building list)" row — every legitimate target lost. Its
  sibling picker reads the id inside the try; these two loops describe
  themselves as the same rule and had drifted. Found by writing the missing
  test, not by reading the code.
- **The restore picker now says when it is broken.** A failed storage-path
  resolution rendered identically to "you have no backups" — the one answer a
  user acts on, by concluding there is nothing to restore. It shows the error
  row instead, and the listing itself is now covered too (its failure used to
  escape and take the dialog down).
- **A failed setting whose failure could not be recorded now warns.** The write
  failure was always reported; what was silent was the follow-up write that
  keeps the dialog honest. Without it the settings dialog re-seeds from state
  and shows a value the device never adopted — the divergence that write exists
  to prevent. A device deleted mid-flight stays quiet, as before.

Three test gaps closed with it: `matter_client`'s raising event handler (its
`bridge_client` twin has been tested for months), the migrate picker's hostile
row, and `_previous_accessory_number`'s guarantee that a malformed status
report cannot fail a migrate that has already committed — a pin deleted along
with the re-adopt suite in #274b, leaving the decision unwatched.

## 2026.29.10 — every broad exception handler in the plugin has now been read

No user-visible change, and the end of issue #310's triage. The last 40 broad
`except Exception` handlers — across the menu mixins, commissioning, the
WebSocket clients and the HTTP API — were each read with their comment, their
originating commit, the issues and ADRs they cite, and whether a test actually
pins the decision. Every one now states what it absorbs and why that is safe.

**Plugin-wide `broad-exception-caught`: 120 → 0**, pylint 9.48 → 9.59, across
2026.29.4 – 2026.29.10. Not one handler was suppressed unread.

Three comments were found to be **wrong** and are corrected here. The frame
catches in `ws_json_client`, `bridge_client` and `matter_client` each said
"must not kill the loop"; the loop is already protected by the run-loop catch
above them, and what they actually buy is "drop one frame and keep the
connection" rather than a teardown that would reconnect, re-attach and very
likely be handed the same bad frame again. The distinction matters the next
time someone decides whether one of them is removable.

Two handlers are recorded as known shortcomings rather than changed, because
fixing them alters behaviour and belongs with a test: `_apply_setting`'s device
flag (2026.29.8) and `getFabricBackups`, which renders a failed storage-path
lookup identically to "you have no backups".

## 2026.29.9 — a raising rollback restart is now covered by a test, and four more modules are reviewed

Mostly internal (issue #310). The six broad exception handlers in
`device_settings.py`, `settings_report.py`, `fabric_backup.py` and
`color_control.py` were read with their commits, issues and tests, and each now
states what it absorbs and why that is safe.

**One real gap closed.** `fabric_backup`'s rollback path — the worst case a
restore can reach, where the original fabric is back on disk but matter-server
is down — has a handler catching a raising restart so that the CRITICAL
manual-recovery message, and the bridge restart with it, still run. No test
could reach it: the test double could make that restart *return False*, but
nothing could make it *raise*, and the two arrive by different routes. The
double gained the missing mode and the path now has a test, verified to fail
when the handler stops catching.

Nothing was narrowed. The two write paths in `device_settings.py` cannot report
a swallowed failure as success — success is only ever declared by a read-back —
and `color_control`'s echo guard fails to an absent value, never a wrong one.

## 2026.29.8 — internal: every broad exception handler in plugin.py is now a reviewed one

No user-visible change. All 34 `except Exception` handlers in `plugin.py` were
read — with their comments, their originating commits, the issues and ADRs they
cite, and whether any test actually pins the decision — and each now carries a
`# pylint: disable=broad-except` and a stated reason (issue #310, step 3).

With `device_sync.py` (2026.29.6) and the energy guard (2026.29.7) now merged,
the two big files are finished and the plugin-wide `broad-exception-caught`
count falls **120 → 46**, all of it now in twelve smaller modules.

Nothing was narrowed here. The audit found one genuine candidate
(`_apply_setting`'s device flag) and it is recorded at the site rather than
changed, because narrowing it is a behaviour change and belongs with a test.
## 2026.29.7 — a node's energy reading can no longer be overwritten because Indigo was briefly unreadable

`_prime_absent_node_energy_state` flags a node device's `curEnergyLevel` /
`accumEnergyTotal` as `<no meter>` so a node without an endpoint-0 meter does
not display a bare `0` that reads as a real "0 W". It is guarded: before
writing, it reads what the device currently shows and does nothing if a real
reading is already there. `deviceStartComm` re-fires on **every** prop change,
so that guard runs constantly.

The guard's own failure was swallowed, and priming went ahead anyway. A read
that failed for a transient reason — the very moment Indigo is least
trustworthy — therefore let the placeholder overwrite a real reading.
`accumEnergyTotal` moves slowly enough that SQL Logger would record a large
negative delta immediately followed by an equally large positive one.

**The two failures are now told apart**, which is the whole fix:

- **The device is absent** (`KeyError`) — it cannot be holding a reading worth
  protecting, so the prime still happens. Leaving the state at Indigo's bare
  `0` would be the plausible-looking-value mistake this method exists to
  avoid. Unchanged behaviour, and the existing test that pins it still passes
  untouched.
- **The lookup itself failed** — the device most likely still exists, so the
  prime is skipped and the reason is logged. The display shows a bare `0`
  until `device_sync`'s own priming pass runs on the next connect; nothing is
  destroyed.
## 2026.29.6 — internal: every broad exception handler in device_sync.py is now a reviewed one

No user-visible change. All 40 `except Exception` handlers in `device_sync.py`
were read and each now carries a `# pylint: disable=broad-except` **and** a
stated reason — what it absorbs, and why absorbing it is safe. The plugin-wide
`broad-exception-caught` count falls 120 → 80; the remainder are other modules,
`plugin.py` holding 34 of them (issue #310, step 3).

The suppression is the point: it is only added where someone has read the
handler, so the count that remains is an honest backlog rather than noise.

## 2026.29.3 – 2026.29.5 — a failed device lookup is no longer mistaken for a deleted device

`indigo.devices[dev_id]` raises `KeyError` for "no such device" and anything
else — a busy server, a dropped connection — for "the lookup itself failed".
`device_sync.py` collapsed both into one handler at eight places, so a sick
Indigo server was indistinguishable from a device the user had deleted, and
the work behind the lookup was skipped with a debug line nobody reads.

Seven of the eight now say so, once per device per kind of failure (the
true-up paths run on every reconcile, so an undeduped warning would nag
forever):

- **Marking a device unreachable** — the one that looks exactly like health.
  If the error state cannot be written, the device carries on showing as
  normal while its Matter node is not responding.
- **Clearing an error state** — the mirror: a recovered device keeps a stale
  "unreachable" badge.
- **Writing a node's `reachable` state** — the most consequential, because
  `reachable` is a state triggers and schedules are written against. A failed
  write leaves those automations reading a value that has stopped tracking the
  node, and until now nothing anywhere said so.
- **Applying a commissioned name and folder**, and **both name true-ups** —
  each returns "it didn't land", which was already the safe answer, but a
  caller should not be told that in silence when the cause was a failed lookup
  rather than a failed rename.
- **Grouping a newly created device** — it is left ungrouped and nothing else
  reports it.

The eighth is deliberately unchanged: a refused **ungroup during a
decommission** stays at debug, because an open device dialog refuses it
routinely, the delete that follows is still attempted, and when *that* fails
it already warns. A test pins that level, and it caught the first version of
this change trying to escalate it.

A device that is genuinely gone still says nothing — that is not a failure,
and reconcile heals the index on the next pass.

Also in these versions, both internal: a reproduction test for issue #203 (a
bridge-node restart drops a running `OnWithTimedOff` countdown, leaving the
device on — confirmed, not yet fixed), and the deletion of 116 `# noqa: BLE001`
comments that suppressed nothing because ruff is not a dependency of this
repo (issue #310, step 1).

## 2026.29.2 — the bridge node for permanent removal

- Pins the bundled bridge node to **0.17.1**, which is where 2026.29.0's and
  2026.29.1's wire changes actually live. 0.17.0 had already been published
  when those landed, so the repo was holding the new plugin against the old
  published node — a combination that fails quietly rather than loudly:
  `protocolVersion` is still 2 on both sides, the handshake passes, nothing
  refuses, and removals simply go on orphaning. The deletion behaviour below
  would have been inert on any install that had not rebuilt the node by hand.

## 2026.29.1 — "Re-adopt a Matter accessory…" is gone

With a confirmed deletion now destroying the accessory (2026.29.0), nothing
can leave an orphan behind, so the whole concept comes out — 14 methods, the
`list_orphans` wire command, the `orphanedAt` field and the menu item itself.

- **The plugin menu loses "Re-adopt a Matter accessory…".** There is no
  longer anything for it to list. If you want to keep an accessory's identity
  and number while changing which Indigo device drives it, that is what
  **"Migrate an exported accessory…"** does, and it is unaffected.
- **Migrate is verified end to end against the new mechanism.** Its two-command
  sequence now destroys and re-adds rather than superseding in place; the
  accessory number comes from matter.js's own persisted allocation, so both the
  number and the identity still move correctly.
- **A role change's old accessory was never re-adoptable** and still is not —
  that number is retired on purpose (issue #240).
- `mass_removal_refused` is untouched, and matters more now than it did: it is
  the single guard between a plugin bug that sends a short list and a wiped
  fabric.

ADR-0016 supersedes ADR-0015's mechanism; ADR-0015's ruling stands. Closes #274.

## 2026.29.0 — a deleted Indigo device destroys its Matter accessory

**Behaviour change.** Deleting an Indigo device now removes the Matter
accessory it exported, in every paired ecosystem. Previously the accessory was
kept as an "orphan" so it could be handed to another device later.

The reason for the change is what an orphan actually costs. Issue #273 measured
it on the reference rig: **nine live published endpoints** whose Indigo devices
no longer existed — duplicate names, dead accessories and inflated endpoint
counts in Apple Home and Alexa. An orphan is not free; it is an accessory every
controller still sees.

- **If you want to keep an accessory, migrate it before you delete the device**
  — "Migrate an exported accessory…" moves the identity and the number across.
  Delete first and you re-pair in Apple/Alexa, which takes a few minutes.
- **A deletion the plugin was not running for is now caught too.** Indigo told
  nobody, so on the next attach an endpoint whose device is gone is destroyed
  rather than retained.
- **Existence is the whole rule, and it is deliberately narrow.** A device is
  gone when it is not in `indigo.devices` — nothing else. A device whose owning
  plugin is disabled, restarting or still loading STILL EXISTS, so none of those
  is ever read as a deletion. There is no grace period because none is needed.

## 2026.28.9 — a failed save now says so, and a state-removal notice stops repeating

- **A survey-log save that fails is now logged.** `_save_survey_log` had no
  error handling at all, so a raising `savePluginPrefs()` was swallowed further
  down and nobody said anything — the comment describing "the caller logs there
  if it wants to" pointed at a contract nothing honoured. It now warns, naming
  the failure and its consequence (issue #308).
- **The state-removal INFO logs on change, not on every rebuild.** Indigo
  rebuilds the state list on each plugin start, and the notice reprinted its
  unchanged answer every time — around three lines per start, measured across a
  week of jarvis logs. It now prints the first time a device loses a set of
  states, and again if a device later loses a *different* one (issue #312).

## 2026.28.7 – 2026.28.8 — internal: the repo gets a test gate

No user-visible change.

- **CI now runs pytest, pylint and the bridge-node suite** on every PR and on
  every push to main. Until now it ran only version-check and create-release,
  so the refactor below was verified by nothing but someone running pytest on a
  laptop. The bridge-node run matters because `frames.json` is the one golden
  fixture both suites read — a frame change has to satisfy both.
- **Python 3.11 is back in the matrix.** Four bridge-client tests read
  `client.status` immediately after `wait_connected()` and passed on 3.13 only
  because its event loop happened to have run the attach by then; they now wait
  for the attach itself (issue #304). Pre-existing, and invisible for exactly as
  long as no CI ran the suite.
- A drifted duplicate of the inbound Indigo test fakes was unified into
  `tests/indigo_fakes.py` (issue #306).

## 2026.28.2 – 2026.28.6 — internal: five refactor passes, no behaviour change

No user-visible change; recorded so the version numbers are not a blank.

- **Six re-derived decisions collapsed into single helpers** — the
  `SupportsPowerMeter`/`SupportsEnergyMeter` derivation alone had been written
  out at six places, the same class of defect already fixed once for batteries.
- **`server_menu_mixin` split into three mixins** (2325 lines, six unrelated
  bands), **`BridgeHealthReporter` extracted from `ExportBridge`** (2888 → 2192
  lines) and **`NodeResolver` extracted from `LaunchAgent`** — all pure moves,
  no method renamed, added or dropped.
- **`exportAddOrUpdate` 165 → 104 lines**, with accessory-identity resolution
  and the colour-temperature carry-forward given their own names.
- The `LaunchAgent` split stopped well short of what the plan called for:
  measured, the code has 48 cross-band calls, most of them mutual, in exactly
  the paths hardened against #182 and #187. Composing those would have produced
  a worse file than the one we started with.

## 2026.28.1 — learned colour-temperature bounds are now visible in the UI

Issue #293 shipped the learner and the calibration sweep, but nothing in the
plugin's UI ever displayed what they found: the export dialog's two Kelvin
fields read only the user's SEED, so a lamp whose real range had been
measured showed two empty boxes — indistinguishable from a lamp that had
never been calibrated. Six exports on the live server were in exactly that
state.

- **The two Kelvin fields now show the EFFECTIVE bounds** (learned, else
  seed, else generic per side), with a new read-only "Range shown:" line
  saying, per side, whether the number was measured from the device or typed
  by the user.
- **An unedited field is no longer saved as a declaration.** The dialog
  records what it put on screen, and writes `ctMinMireds`/`ctMaxMireds` only
  for a value that actually changed — so pressing "Add / update export" for
  an unrelated reason (a rename) can no longer copy the learner's evidence
  into a seed that would outlive it. Editing a value still declares it, and
  clearing both still returns the device to the generic range.
- **The "Currently exported" list carries the range** (e.g.
  `Cats Lamp → Colour-temperature light · 2203-5000K measured`), so whether
  a calibration took can be read for every lamp at once. Silent for the
  generic range, which every un-calibrated export would otherwise repeat
  identically.
- **A sweep that finds no clamp now records the full range instead of
  discarding it — but only where nothing else already claims that side.**
  A lamp measured as reaching the whole 153-500 mired range used to store
  nothing at all, leaving it indistinguishable from one nobody ever swept.
  It can now store `ctLearnedMinMireds: 153`/`ctLearnedMaxMireds: 500`,
  letting the plugin say the range was measured — but a no-clamp reach is
  weak evidence (the device merely reached what was asked, which a driver
  can confirm optimistically), so it is recorded only on a side nothing
  else already claims: a user's declared seed, or an earlier measurement,
  always wins. It can therefore never widen a range the user set, and never
  overwrite a clamp a previous sweep actually measured. The learner's
  "nothing new to say" guard moved with it, from "equals the effective
  bounds" to "equals the stored learned key", which is what made a
  measurement landing on the generic edge unrecordable.
- A displayed bound is clamped to what the fields accept: 153 mireds is
  6536K, one Kelvin above the 6535K ceiling, and editing the other field
  would have bounced the save over a number the plugin itself supplied.

## 2026.28.0 — app-level session hygiene against the matter.js report-routing defect (issue #283 "Finding 2")

- **New: the bridge node now closes stale CASE sessions on its own**, ahead
  of any recurrence of the Alexa subscription-staleness fault banked in issue
  #283. Built entirely through matter.js 0.17.8's public session-layer API —
  no dependency patching (`bridge-node/src/session-hygiene.ts`):
  - **Superseded-session sweep** (the core deliverable) — when a peer opens
    a new CASE session, its older ones are closed immediately, removing the
    pile-up precondition for the still-open matter.js routing defect that
    Finding 1 documents (that defect itself remains an upstream matter.js
    fix, not addressed here).
  - **Dead-session force-close** — a subscription-free CASE session quiet
    for 60s is closed.
  - **Age-based rotation** — a subscription-free CASE session older than 4h
    is closed. A session holding a live subscription is never rotated by
    age: probing confirmed a `ServerSubscription` cannot be migrated to a
    replacement session, so doing so would strand it rather than rotate it
    cleanly.
  - A fourth mechanism (a "wedge watchdog" for a controller that keeps
    MRP-acking pushed reports while it has stopped issuing new requests) was
    assessed and **not built** — the one matter.js internal that could
    distinguish "acked" from "consumed" is private with no public path to it.
  - Every closure is logged once and counted; a new `sessionHygiene` field on
    the §4.3 `get_status`/`attach` `StatusReport` reports live CASE-session
    counts per peer (issue #283's own "diagnostic to run first" recipe) and
    the cumulative close counts. Additive, no `protocolVersion` bump — an
    older plugin ignores the field. See `docs/BRIDGE_PROTOCOL.md` §0(k)-(o)
    for the matter.js internals this was probed against, and §4.3 for the
    field.
  - Plugin-side: `bridge_protocol.py` parses the new field (tolerant of
    absence from an older node); no UI/log surfacing yet.

## 2026.27.1 — a fresh re-read gates every learned colour-temperature adoption

- **Fixed: a stale caller snapshot could let a colour-temperature bounds
  adoption collapse the learned range instead of being refused** (issue
  #293 review, live-demonstrated 2026-08-24 15:39 on device 1894385558, a
  MiBoxer strip). A calibration sweep's cool-extreme adoption wrote a
  learned bound to the store; the SAME sweep's warm-extreme call still held
  its own pre-loop `entry` snapshot with empty options, so its collapse
  guard checked against the unlearned generic domain instead of what was
  actually stored — a warm candidate equal to the just-adopted cool bound
  sailed past the guard and was persisted as an invalid (215, 215) pair.
  Production self-healed a few seconds later when a settled reading
  re-widened it, but the invalid pair was genuinely stored in that window.
  `CTBoundsLearner._adopt` now re-reads the store FIRST and derives the
  guard's current bounds from that fresh read, never from a caller's own
  snapshot.
- **`ExportStore.upsert`/`replace_all` now validate the options they
  persist**, the same checks `ExportEntry.from_dict` (the load path) has
  always enforced. Previously only the LOAD path caught an invalid stored
  entry, so a bad write from anywhere else was silently persisted and only
  surfaced as a rejected/corrupt entry at the next plugin restart. A write
  that fails validation now raises immediately instead — for the learner,
  this is exactly the "could not be saved" failure its own adoption code
  already logs and recovers from.
- **Fixed: re-adopting an orphaned accessory onto a device could hard-fail
  the save when its previous export's options did not belong to the new
  role** (issue #293 review, exposed by the write-time validation above). A
  CT-light's learned colour-temperature bounds carried onto a `windowCovering`
  orphan (or a covering's `invert` carried the other way) is a legitimate
  cross-role re-adopt (`export_catalog`'s dimmer rule makes one device
  eligible for both), but `_readopt_commit` was carrying `previous.options`
  wholesale onto the orphan's role — handing `upsert`'s new validation a pair
  it had to reject. `options_lawful_for_role()` now filters the carry-forward
  using the same role tables `_validate_options` enforces: a cross-role
  re-adopt drops what the new role cannot carry (and now names the dropped
  key(s) in its confirmation log, so the loss is not silent) while a
  same-role re-adopt keeps everything unchanged.
- **Fixed: a shortfall streak could complete on a delayed duplicate echo
  answering an EARLIER dispatch, not the one it was recorded against** (PR
  #295 review, the race variant of the 2026-08-24 16:40 incident above).
  The distinct-dispatch rule compares the live commanded reference against
  the streak's own — but a duplicate of dispatch N delivered late, after a
  same-valued dispatch N+1 was already recorded (the #281 storm re-asserts
  every ~3-9s), inherits N+1's timestamp and reads as "a different dispatch"
  even though it never answered one. Timing alone cannot tell the two
  apart, so completion now also requires the streak to have been open at
  least `MIN_CONFIRMATION_GAP_SECONDS` (2.0s) — comfortably separating a
  duplicate callback's millisecond-scale echo from a genuine second
  confirmation riding the storm's re-assert cadence. An observation that
  clears the distinct-dispatch check but not this gap is inert, exactly
  like a same-dispatch duplicate.

## 2026.27.0 — physical colour-temperature bounds, learned from what the device actually does

- **Exported colour-temperature and extended-colour lights can now publish
  their REAL warm/cool limits to paired ecosystems, instead of the generic
  2000-6500K range** (issue #293). A device that permanently clamps a
  commanded colour temperature (issue #281's Hue/Innr warm-limit case) used
  to rely entirely on the 2026.26.2 commanded-push-and-tolerance workaround;
  now the fabric itself is told the device's honest range, so Apple's own
  adaptive-lighting curve stops asking for a colour the bulb was never going
  to reach in the first place.
- **The bounds are learned, not merely declared.** A user-set or plugin-
  reported range is still only a claim — nothing guarantees it matches the
  hardware (a MiBoxer strip's z2m props claimed 2200K while the silicon
  clamps at 2500K). The plugin instead watches a commanded colour-
  temperature write against the device's own confirmed echo: two consistent
  shortfalls adopt the echoed value as that side's learned bound, and any
  reading outside the current bounds immediately proves reach and widens
  them again — self-healing a wrong seed with no manual configuration. A
  stale commanded reference (anything more than 15 seconds old) is never
  read as evidence, so an unrelated Indigo-side change hours later cannot be
  mistaken for a hardware clamp.
- **"Manage Matter Exports…" gained two optional fields** — "Warmest white
  (K):" and "Coolest white (K):" — for a device's own colour-temperature
  role. Left empty, the generic range is used until the learner has
  evidence of its own; filled in, they seed the learner's starting point
  rather than being taken as ground truth.
- The ADR-0013 commanded-push-and-tolerance mechanism (2026.26.2) is
  unchanged: it is still what keeps the fabric attribute converged while the
  learner gathers evidence, and it never clamps to the learned/seeded range
  — only to the generic domain, as before.
- **Requires the bridge node update to `indigo-matter-bridge@0.16.0`**,
  which declares the effective bounds on the ColorControl cluster
  (`colorTempPhysicalMinMireds`/`MaxMireds`) when they differ from the
  generic 153-500 mired domain.
- **New plugin action: "Calibrate Colour-Temperature Bounds"** (issue #293's
  calibration extension). Passive learning only ever adopts a shortfall
  against a command the FABRIC sent, so a lamp nobody's paired ecosystem has
  driven yet has no reference to learn from, however many times its colour
  temperature changes in Indigo. This action closes that gap on request: it
  sweeps chosen (or all) exported colour-temperature lights through both
  extremes via the same dispatch path a real fabric command takes, reads the
  echo, and persists whatever it measures through the same learner used for
  passive evidence — no new mechanism, no automatic probing (still rejected
  as automatic behaviour per ADR-0014 Option C), and no lamp that stays off
  the whole time ever visibly reacts.

## 2026.26.2 — adaptive lighting no longer fights warm-limited lamps, and a colour-temperature change no longer dims them

- **Apple adaptive lighting no longer loops forever against a lamp that has
  reached its warm limit** (issue #281). A device that permanently clamps a
  commanded colour temperature (e.g. a bulb whose warmest setting is 2500K,
  clamping Apple's requested 2347K) used to echo the clamped value back
  every ~3 seconds without end, because the ecosystem's tile never matched
  what the accessory reported. After a successful colour-temperature
  command, the plugin now pushes the value it actually asked for as the
  accessory's own state, and tolerates a small (≤30 mireds) gap between that
  and the device's own clamped echo — closing the loop instead of
  re-opening it on every tick.
- **A colour-temperature change on a lit, exported lamp no longer dims or
  switches it off.** Every `setColorTemp` write used to carry the device's
  stored `whiteLevel`, which on channel-publishing drivers (z2m) does not
  track brightness — observed sitting at 0 (and elsewhere stale) while the
  lamp's real brightness was 29/49/69. That published a literal
  `{"brightness": 0}` on the wire with every write, switching an ON lamp
  OFF on each adaptive-lighting tick. The write now carries the lamp's
  live brightness instead, for any lamp that is actually on.
- **No bridge node update required for this release** — both fixes are
  plugin-side.

## 2026.26.1 — a virtual on/off device exported as a lock can now actually be locked

- **Fixed: a plain Indigo relay (e.g. a Virtual On/Off Device) exported under
  the `doorLock` role showed up correctly in Apple Home/Alexa but ignored
  every lock/unlock tap — Home briefly showed the requested state, then
  reverted** (issue #289). The export already read that relay's on/off state
  as the lock's bolt position; commands now drive the same relay the same
  way (`lock` turns it on, `unlock` turns it off), so a device like this only
  needs its own "on = locked" wiring, not a lock sub-type declaration from
  an owning plugin. A device that genuinely IS a lock sub-type (checked
  against its owning plugin's own declaration, not this plugin's) is
  unaffected — it still uses Indigo's real lock/unlock commands.

## 2026.26.0 — which paired ecosystem is churning, not just that one is

- **"Matter Bridge Health" now shows five per-fabric slots** (issue #288):
  `fabric1Name`/`fabric1Health` through `fabric5Name`/`fabric5Health`. With
  more than one ecosystem paired, `subscriptionHealth` alone could say
  "churning" but not WHICH — these slots name each connected fabric and each
  one's own health (`healthy`, `churning`, or `unknown`), so a trigger can
  target the specific ecosystem having trouble. A slot's name is the
  ecosystem's own vendor ("Apple Home", "Amazon Alexa", ...), not its Matter
  label — Apple, Alexa and Google never set one on a real fabric, so a
  label-only name would have read "fabric 1 / fabric 8 / fabric 9" for
  everyone; an unrecognised vendor falls back to its hex id, and a fabric
  that DOES carry a label shows it as a suffix. Slots are positional, not
  tied to a fabric's real index — they fill in order and repack when a
  fabric leaves, so a slot's occupant can change over time; an unused slot
  is empty. A house with more than five paired ecosystems (unusual) keeps
  the first five by fabric index and logs which were left out, once per
  streak, rather than silently dropping them.
- **No bridge node update required for this release** — unlike 2026.25.0,
  everything here is plugin-side: it reads the fabric list and per-fabric
  churn attribution the node was already sending.

## 2026.25.0 — a device for the bridge's own health, and Alexa subscription-churn detection

- **A new "Matter Bridge Health" device** now appears once export is in use
  (issue #286). Its `subscriptionHealth` state — `healthy`, `churning`, or
  `unknown` — is triggerable in an ordinary Indigo trigger, so "Alexa is
  churning its subscriptions against the bridge again" (issue #283) no
  longer requires reading the event log. `unknown` is the honest answer
  whenever nothing has actually been observed: before the first attach, while
  the bridge node is halted, recovering, or detached, or after a run of
  failed status polls — it is never read as "healthy". `churnDetail` names
  the affected controller peer(s) when churning.
- **Requires the bridge node updated to `0.15.0`** for `subscriptionHealth`
  to leave `unknown` — the churn detector lives there. Update the plugin,
  then run *Plugins ▸ Matter ▸ Install/update the Matter bridge* (same
  step as 2026.24.5). An un-updated 0.14.x node is not an error: the plugin
  reads its `StatusReport`'s absent field as "never checked" and the device
  simply stays `unknown`.
- The detection itself (matter.js session/subscription bookkeeping) is the
  bridge node's own change, described in its own release notes.

## 2026.24.6 — manual colour/CT changes no longer flash blue or switch off

- **Manual colour and colour-temperature changes on exported RGBW bulbs no
  longer flash blue, flick off, or fail to stick** (issue #282, broker
  capture attached). Setting a colour temperature used to zero the RGB
  channels alongside it, and setting a colour used to zero the white
  channel — both were real `setColorLevels` hardware writes, so a
  channel-publishing driver (z2m Bridge) put the zero on the wire and the
  bulb actually executed it: a deep-blue flash on a CT write, an off flick
  on a colour write. Coherence for the bridge node's colour-mode belief
  (which of colour-temperature vs. hue/saturation it should trust) now
  lives on the reporting side instead — the export publishes exactly one
  colour channel per snapshot, chosen by the device's own colour mode — so
  the write side no longer has to touch a channel nobody asked it to
  change. Interacts with issue #281's still-open re-assert loop but does
  not close it. Known limitation: a non-z2m RGBW driver that never reports
  a colour mode and leaves RGB levels populated after a colour-temperature
  write can keep the exported tile showing hue/saturation instead of CT —
  the wire command is still correct, only the reported tile is affected;
  see the export handler's mode heuristic for when to revisit.

## 2026.24.5 — the bridge node for the OccupancyChanged fix

The Node half of 2026.24.3's occupancy event fix (issue #276) — pins
`indigo-matter-bridge@0.14.0`. Update the plugin, then run *Plugins ▸
Matter ▸ Install/update the Matter bridge*.

Live-verified on the reference rig: with this node installed, motion from
an exported occupancy sensor renders in the Alexa app, which it never did
before.

## 2026.24.4 — a warning before you export a leak sensor to Alexa

- **The "Manage Matter Exports…" dialog now warns when you pick the Water
  Leak, Freeze or Rain Sensor role** (issue #278). Measured on the reference
  rig: Alexa cannot model the Matter Water Leak Detector device type, and
  exporting even one causes Alexa to either stop subscribing to the *entire*
  bridge — every exported device goes stale in Alexa, not just this one — or
  to silently drop its own pairing. Apple Home is unaffected. The warning is
  shown before the export goes live, so this is not a behaviour change for
  anyone already exporting one of these roles — just the label a future
  export now carries. `docs/MATTER.md`'s Alexa conformance section gains a
  matching note.

## 2026.24.3 — exported motion sensors gain the OccupancyChanged event

> Takes effect on a live install only once the paired bridge-node release
> ships; the plugin pins the bridge node by exact version.

- **Exported motion sensors now emit Matter's `OccupancyChanged` event, not
  just the `occupancy` attribute** (issue #276). Apple reads the attribute
  directly and always showed the right value; #276's instrumentation points
  to Alexa consuming the event instead of polling the attribute, and the
  bridge never enabled the Occupancy Sensing cluster's `OccupancyEvent`
  feature, so a bridged motion sensor's attribute reports went out but
  nothing downstream ever moved there. The cluster now declares
  `OccupancyEvent` alongside `PassiveInfrared`, which is enough for
  matter.js to emit the event itself on every change — no other behaviour
  changes.

  **Live-verified on the reference rig 2026-08-22** — with the event
  enabled, motion now renders in the Alexa app, which it never did before.
  (A directly-commissioned occupancy sensor without this feature — an Aqara
  FP300 on its own fabric — already updates live in Alexa from the
  attribute alone, so Alexa reads attributes on devices it commissions
  itself; it drives *bridged* sensor state from the event instead, which is
  exactly the gap this closes.)

## 2026.24.2 — a half-edited device now says so

- **A Matter device made invisible by Indigo's "Edit Device Type" menu is now
  named in the log at every reconcile** (issue #62). Indigo changes a device's
  type the instant you pick it — before any save, and even if you cancel — and
  a device left that way is marked *not configured*, which hides it from the
  plugin completely: no updates, no commands, while it still holds its name.
  The plugin cannot refuse the change (it happens before any save) and cannot
  detect it the usual way (the hidden device is never started), so until now the
  only sign was an obscure name-collision warning, and then only if a reconcile
  happened to try recreating that exact endpoint. A device on an offline or
  decommissioned node produced no sign at all. It is now reported directly, by
  name, with the remedy: delete it and reload — the next reconcile recreates it.
- The install guide gains a section on this, and a standing warning not to use
  the Type menu on Matter devices. The Node-pin troubleshooting row is also
  corrected: that problem was fixed in 2026.24.1 and the guide still described
  it as open.

## 2026.24.1 — fans turn on

- **Turn On now works on fans that refuse the "On" mode** (issue #46). The
  plugin asked for a fan mode called "On" — which Matter deprecated in version
  1.2 and which appears in none of the speed lists a fan can declare. Older fans
  quietly treated it as "High"; newer ones reject it outright, and on those
  Indigo's Turn On did nothing at all. It now sets the speed to 100% instead,
  which every Matter fan accepts whatever modes it offers. Turn Off is unchanged
  — "Off" is the one mode every fan has.

  Setting a fan's brightness already worked and is untouched. Turn On means full
  speed rather than the speed it was last on; if you want a particular speed,
  set the brightness.
- **"Fan Always On" on a thermostat had the same problem**, and is fixed the
  same way — it now asks for "High", which every fan offers, instead of the
  deprecated "On".

  Both are **untested against real hardware** — there is no Matter fan on the
  development fabric — so if you own one, please report whether Turn On and Fan
  Always On behave.

## 2026.24.0 — momentary-only buttons work

- **A button that only reports "pressed" now reports it** (issue #231, reported
  by @coolcaper777 on an Aqara Light Switch H2). Its wired gang worked; both
  *wireless* gangs did nothing at all. Their Switch endpoints declare FeatureMap
  `0x02` — MomentarySwitch and nothing else — and Matter gates every Switch
  event on its feature, so those gangs emit `InitialPress` and no other event,
  ever. The plugin discarded `InitialPress` and waited for the release/long/
  multi-press event that tells one kind of press from another, which for these
  devices never comes: the Indigo device sat at its creation state for the life
  of the install. A switch declaring no release, long-press or multi-press
  feature now maps `InitialPress` to `shortPress` and increments `pressCount`,
  like any other button. Switches that *do* send a terminal event are unchanged
  — the leading edge is still discarded there, so a press is still counted once.
- **Existing button devices are healed at the next reconcile.** The capability
  is read from the endpoint's own FeatureMap and carried on the device; buttons
  created before this release pick it up automatically, with no need to delete
  and re-add them. If the FeatureMap later *changes* — a firmware update adding
  long-press to a gang, say — the device is corrected rather than left on the
  old answer.
- **A button whose device never reports its FeatureMap now says so.** Without
  that attribute the plugin cannot tell a momentary-only switch from a
  release-capable one, so it ignores the press — which looks exactly like the
  bug above. There is now one warning per such button in the event log, naming
  the device and what to send in if you hit it.

## 2026.23.10 — a pinned node is checked before it is trusted

- **A stale "Node bin directory" pin no longer shadows a newer node** (issue
  #101). The pin was honoured on an `npx`-exists check alone, and a successful
  install re-wrote it — so once a pin existed it kept itself alive. A user whose
  pin pointed at a leftover `/usr/local/bin/node` (an old Node.js `.pkg`, or
  Intel Homebrew on an Apple-Silicon Mac) could install a current node to fix
  the problem and have nothing change, because the pin still won; the only
  symptom was `matter-server connection lost … Connect call failed
  ('127.0.0.1', 5580)`. The pin is now checked before it is used: if the `node`
  beside it will not run, or reports a version below the required 22.13, the
  plugin says so — naming the pin, its version, and the node it was hiding —
  and falls back to auto-detect. Nothing is written to your prefs; the next
  successful *Install/update matter-server* re-pins to the node that ran it. A
  healthy pin (an nvm version directory, say) behaves exactly as before.
- **A rejected pin can no longer resolve straight back to itself.** The pin is
  usually one of the directories auto-detect checks first (that is where the
  install put it), so rejecting it used to walk into the same directory one step
  later — logging that the bad node had been ignored while going on to use it,
  and never reaching a healthy node further down the chain. When there genuinely
  is no alternative the pin is kept and the message says so, rather than
  claiming a fallback that did not happen.
- **The rejection message carries the real error.** "Bad CPU type in executable"
  or "Library not loaded: …" is the answer; it now appears in the log line
  instead of a flat "could not be run".
- The version check is bounded by a timeout, so a node on a stale network mount
  or a sleeping external disk cannot hang plugin startup.

## 2026.23.9 — the re-adopt picker leads with the likely answer

- **The re-adopt device picker now sorts its strongest candidates to the top**
  (issue #247). Selectable rows were alphabetical, which is scannable but says
  nothing about *which* row is the one you came for — on a large install the
  right device sat several screens down a list of every plug in the house. Two
  pieces of evidence already known to the dialog now rank it: a device whose
  name is the left-behind accessory's name (the same rule the bridge node's own
  "you could re-adopt this" nudge fires on), and a device that is already
  exported (`●`). Name match first, so the two together — the exact case the
  nudge reports — lead the list, then a name match, then any other exported
  device, then the alphabet as before. Nothing is hidden or dropped: selectable
  rows still come first and are still never truncated.

## 2026.23.8 — renaming, and what it does not do

Documentation only; no behaviour change.

- **Renaming an exported device in Indigo does not rename it in your
  ecosystem** (issue #221), and now both the Matter guide and the bridge field
  notes say so. Measured on 2026-08-19: the plugin *does* push the new name and
  the bridge records it within seconds — but Apple Home stores an accessory's
  name in your home, set when it was added, and a later change from the bridge
  does not override it. The Indigo name, and the optional *Name in ecosystems*
  field, decide what an accessory is called **when it first appears**, and
  nothing after that. To rename one you already have, rename it there.

## 2026.23.7 — the reboot leg is validated

Documentation only; no behaviour change.

The last outstanding leg of the export half's live validation is done. On
2026-08-19 the reference server was fully rebooted with **50 exported
accessories** paired into Apple Home. All 50 came back on the **same endpoint
numbers** under the same published identities; the bridge did not
re-commission itself (its install id and commissioning timestamp were
unchanged); both LaunchAgents started unattended; and the bridge was serving
**17 seconds** after the plugin started. Apple Home showed every accessory in
its own room with no duplicates and nothing unresponsive — including six that
had been *migrated*, and so publish an identity belonging to a different Indigo
device than the one driving them.

README, `MATTER.md` and `INSTALL.md` all carried the "still outstanding" note
and now record what was measured instead.

## 2026.23.6 — the documentation catches up with the sensors

Documentation only; no behaviour change.

### Changed

- **README** — the export section still said "the seven sensor types". There
  are now twelve, and they are named. It also gained the custom-state mapping,
  which had shipped without ever being mentioned to anyone reading the front
  page, and heat alarms among the roles deliberately not offered.
- **The Matter guide and the bridge field notes** — the mapping walkthrough
  still described a tick-box by its old name and its old meaning ("state is
  inverted", offered only for mapped devices). Rewritten for what the dialog
  does now: the role is suggested from the device's name, and *Reading is
  inverted* belongs to every binary sensor with contact sensors starting
  ticked. Both pages explain why that asymmetry exists — Indigo's on/off means
  *tripped*, Matter's contact means *closed* — and that a saved export is
  never re-derived, so a hand-corrected polarity stays corrected.
- **Heat alarms** are now in the "what cannot be exported" table rather than
  only in the prose above it.

## 2026.23.5 — contact sensors read the right way round

### Fixed

- **A contact sensor exported as itself reported every closed door as open.**
  Indigo's on/off state means *tripped* for every binary sensor — motion seen,
  leak seen, door OPEN. Matter agrees for all of them but one: its contact
  sensor reads true as **closed**. So exporting a Z-Wave door sensor straight
  through inverted it, and there was no way to correct it — the polarity
  tick-box only appeared for devices needing a state mapping, which an
  ordinary sensor does not.

  The tick-box now belongs to **every** sensor role that publishes a boolean,
  and a new contact export starts with it **ticked**, which is right for the
  common device. Change the role and it re-derives, because the same boolean
  means something different under a different role. Untick it and that is the
  last word — and an export you have already saved is never re-derived, so a
  polarity you corrected by hand stays corrected.

  **Existing exports are unchanged.** If you exported a contact sensor before
  this and its state reads backwards in your ecosystem, open it in
  *Manage Matter Exports…* and tick *Reading is inverted*.

## 2026.23.4 — the suggested role actually appears

### Fixed

- **Exporting a mapped device left the role blank, so every zone of a panel
  had to have its role set by hand.** The dialog pre-selects the state to read
  — from a sibling device of the same type where one exists — and the callback
  that suggests a role only fires when you *change* that menu. Having chosen
  for you, it never fired. The role is now suggested at the same moment the
  state is, and the status line says what it guessed and that you can change
  it. This is the whole point of the name heuristic, and on the path where it
  matters most it was doing nothing visible.
- **Zones named for more than one thing now read correctly.** "Patio Doors"
  and "Garden Doors" — ordinary door contacts — matched no needle and fell
  through to occupancy, because the needles were singular. Names of *things*
  are now matched in the plural too (doors, windows, gates, contacts,
  skylights); names of *phenomena* stay singular, since nobody calls a sensor
  "motions". The word-boundary anchors are unchanged, so "Drainage" still does
  not read as rain and "Defrost" still does not read as frost.

## 2026.23.3 — migrate onto a device you have already mapped

### Fixed

- **A device you had already exported with a state mapping was still refused
  as a migrate or re-adopt target**, telling you to do the thing you had just
  done. Both dialogs asked the classifier about the device *bare*, ignoring
  the mapping saved in its own export — so a Texecom zone exported five
  minutes earlier read back as one still needing a mapping. They now ask about
  the device **as configured**.
- **Migrating an accessory onto a mapped device would have left it dark.** The
  new entry took its options from the accessory's old device, so migrating
  from a Masquerade proxy — which needs no mapping, having a real on/off state
  — onto an alarm zone produced an entry with no mapping for a device that
  requires one: nothing would have been published, and the accessory would
  have gone quiet rather than moved. A state mapping describes *the hardware*,
  not the accessory riding on it, so it now comes from the device being
  migrated **to**. The mirror case is fixed with it: migrating off a mapped
  zone onto ordinary hardware no longer carries a state key the new device
  never publishes. Re-adopt already worked this way; migrate now agrees.

## 2026.23.2 — mappable devices come back to the migrate and re-adopt pickers

### Fixed

- **A device needing a state mapping vanished from "Migrate an exported
  accessory…" and "Re-adopt a Matter accessory…"** — no row, no reason, no
  clue (issue #252 follow-up, reported live). 2026.23.0 gave the classifier a
  third answer for devices Indigo does not type, and these two dialogs still
  asked their question the old way, so every such device — all 24 Texecom
  zones on the reference system — silently disappeared from both lists rather
  than being shown with a reason.

  They now appear, unselectable, saying *needs a state mapping first; export
  it directly, then retry*. That is the honest answer: inheriting an accessory
  never asks which state is the reading, so a migration onto an unmapped
  device would leave the accessory publishing nothing — dark rather than
  moved. Export the device directly first, which is where the mapping is
  asked, and it becomes an ordinary target afterwards. The same wording now
  appears if the migration is attempted anyway.
- **Both device pickers are now in alphabetical order.** They followed
  Indigo's own device order, which is not alphabetical — it collates
  punctuation Finder-style, so "Apple TV Power Socket" came before
  "AP_78:8a:20:b3:cc:4f" — and the list is built as two runs, selectable
  devices then explained ones. Across several hundred devices that reads as an
  alphabet restarting halfway down. Each block is now sorted A→Z on its own,
  so the devices you can pick still come first and never get truncated, but
  both halves are scannable.

## 2026.23.1 — the bridge node for the new sensor roles

The Node half of 2026.23.0's five new sensor roles — water leak, freeze, rain,
smoke and carbon monoxide. Pins `indigo-matter-bridge@0.13.0`; update the
plugin, then run *Plugins ▸ Matter ▸ Install/update the Matter bridge*.

Take the pair together. The older node does not know those roles, and refuses
an unknown role for the **whole** attach rather than the one endpoint — so
exporting a leak sensor against it would quieten every export, not just the
new one. Recovering is only this update: nothing is un-paired and no accessory
is renumbered.

## 2026.23.0 — export every sensor you actually own

The sensor half of the export bridge, widened. Five new roles, an on/off
default that reads the device's name instead of always guessing occupancy, and
— the big one — devices whose plugin keeps its reading in a state of its own
can now be exported at all. On the database this was developed against that
last change moves 229 devices out of "no resolvable Matter role", which was
the largest exclusion bucket in the product by a factor of ten.

### Added

- **Export devices whose reading lives in a plugin-named state** (issue #252).
  Alarm-panel zones are the case that prompted this: a plugin defining its
  devices as `custom` gives Indigo no on/off flag to read, so every zone —
  ordinary PIRs, door contacts, smoke and CO detectors — was listed as having
  no resolvable Matter role. The export dialog now asks **which state is the
  reading**, offering the boolean states the device actually publishes, with a
  tick-box for a state that is true when *nothing* is detected. Map the first
  zone of a panel and every other device of the same type pre-selects the same
  state, so the rest need only their role. If the plugin later renames or drops
  that state, the export stops publishing and says so in the log rather than
  reporting a fabricated "nothing detected". Only on/off states are mappable in
  this version; a device whose only readings are numbers says so in the picker.
  See ADR-0012.
- **Smoke alarm and carbon monoxide alarm export roles** (issue #179). Two
  roles, not one combined accessory: Matter gives both one device type and
  selects the sensing half by feature, while an Indigo sensor is a single
  on/off reading meaning a single thing — exporting a smoke-only sensor as
  both would leave it permanently reporting a CO reading nothing measured.
  Read-only, like every other exported sensor; Matter makes the self-test
  command optional and the plugin has nothing to run. Heat alarms are
  deliberately not offered a role — Matter's alarm type senses smoke and CO
  only, and an ecosystem automating on a "smoke alarm" that cannot detect
  smoke is worse than no export.
- **Water leak, freeze and rain export roles** (issue #236). An Indigo leak
  sensor exports as Matter's own Water Leak Detector, so Apple Home shows it
  as a leak sensor with leak alerts instead of forcing it out as an occupancy
  tile; freeze and rain sensors get the adjacent Matter types. All three are
  read-only, like every other exported sensor.

### Changed

- **The occupancy export role is now labelled "Occupancy sensor
  (PIR/motion)"** (issue #252). Matter 1.x has no motion device type —
  Occupancy Sensor is the standard's own representation of a PIR — so an
  Indigo motion sensor already exported correctly, but the picker offered no
  word a user searching for "motion" would recognise, and the absence read as
  "this sensor cannot be exported". Nothing about the exported accessory
  changes; this is the label, plus the ceiling written down in MATTER.md and
  the bridge field notes.
- **The default role for an on/off sensor is now read from its name** (issues
  #236/#252). A binary sensor publishes one boolean and no unit, so its name
  is the only evidence about what it detects — "Utility Leak Sensor" now
  defaults to Water leak, "Front Door" to Contact, "Study PIR" to Occupancy,
  and anything unrecognised still falls back to Occupancy as before. It
  remains a default only: all five binary roles stay selectable in the picker.
  This matters more than it used to, because changing a role after export
  costs the accessory's room in every paired ecosystem.

## 2026.22.1 — the bridge node for migrate

The Node half of 2026.22.0. Install it with
*Plugins ▸ Matter ▸ Install/update the Matter bridge* — the plugin pins
`indigo-matter-bridge@0.12.0`, and the migrate action needs the rekey the node
release carries. Nothing else changed.

## 2026.22.0 — Migrate an exported accessory…

### Added

- **`Plugin ▸ Migrate an exported accessory…`** (issue #246) — moves a live
  export onto a **different Indigo device**, for the case that turns out to be
  the common one: a thing in your house getting replaced while both Indigo
  devices exist at once. A socket swapped for a new model, a light moved from
  Zigbee to Matter. Pick the export, pick the device that drives it now, and
  the accessory's room, name, scenes and automations survive **by
  construction** in every paired ecosystem — not restored afterwards, but never
  disturbed, because nothing is removed and re-added and no ecosystem ever sees
  a change. This is the difference between migrate and re-adopt: re-adopt
  rescues an accessory whose device is already gone, and by then Apple has
  purged the room within seconds, so it lands in the Default Room. Migrate,
  used before you delete the old device, keeps everything. The role must match
  — a migration cannot also change what the accessory is. See ADR-0011.

### Changed

- **Re-adopt's dialog, log and documentation stopped overclaiming.** They
  implied the room and name came back with the accessory; measured on live
  hardware, they do not — only the accessory number, absence of duplicates and
  correct control routing are restored. The wording now says so, and points at
  migrate for the case where the room really can be kept.

## 2026.21.1 — the bridge node for protocol v2

The Node half of 2026.21.0, pinned to `indigo-matter-bridge@0.11.0`. Exports
stay offline until it is installed via
*Plugins ▸ Matter ▸ Install/update the Matter bridge* — version skew fails
closed by design, and restarting the bridge agent does not help, because
launchd relaunches the same node.

## 2026.21.0 — Re-adopt a Matter accessory…, and role changes cost the room on purpose

> **This release bumps the bridge protocol to v2 — Matter export stops until
> the paired bridge-node release is installed via
> *Plugins ▸ Matter ▸ Install/update the Matter bridge*.** Version skew fails
> closed by design: nothing is un-paired and nothing is renumbered, but no
> accessory is served until the node matches. Restarting the bridge agent does
> not help — launchd relaunches the same node.

### Added

- **`Plugin ▸ Re-adopt a Matter accessory…`** (issue #219) — hands a
  left-behind accessory identity to a different Indigo device. An accessory
  is left behind when the Indigo device that exported it is deleted, or when
  it stops being exported; the room, name, scenes and automations built on it
  in Apple Home and every other paired ecosystem survive untouched, because
  nothing is re-paired and nothing is renumbered. Only works when the
  replacement device can take the same role as the accessory it is
  inheriting — cross-role re-adopt is refused, since that is exactly the
  wedge this release's role-change fix exists to eliminate. **A role change
  is NOT recoverable this way**: its old accessory number is retired on
  purpose (see Changed, below), so those accessories are not offered. An
  accessory un-exported by a plugin older than 2026.16.2 has no role/name on
  record and cannot be re-adopted either; export the device normally
  instead.

### Changed

- **Changing an export's role now costs the room, on purpose** (issue #240).
  Previously an in-place role change sometimes left Apple Home stuck on
  "could not change settings" until the home hub was restarted, because a
  cached accessory structure changed under a Matter endpoint number a
  controller believed was stable. A role change now removes the old
  accessory from every ecosystem and adds a new one under a fresh number —
  one deliberate re-room every time, predictably, instead of an occasional
  wedge. `Manage Matter Exports…` states this before you confirm. If you are
  already stuck from an older version, the hub-restart recipe in
  `docs/MATTER.md` still applies as a one-time recovery.

## 2026.20.0 — colour-while-off forwards, like brightness

> Takes effect on a live install only once the paired bridge-node release
> ships; the plugin pins the bridge node by exact version.

### Changed

- **Picking a colour or colour temperature on a lamp that is showing off now
  reaches Indigo** (issue #235) — the same rule brightness follows: the
  bridge sends, Indigo decides. On many RGB lamps a colour write lights the
  lamp at the new colour (the device driver's own behaviour); on lamps with a
  white channel a colour-temperature change is normally stored without
  turning the lamp on (an RGB-only lamp refuses it with a logged reason).
  Previously direct colour commands were dropped while the accessory was off
  (scene recalls always went through).

## 2026.19.0 — exported brightness and colour wait for Indigo too

> Takes effect on a live install only once the paired bridge-node release
> ships; the plugin pins the bridge node by exact version.

### Changed

- **Exported dimmers and colour lights no longer move optimistically**
  (issue #143, the LevelControl/ColorControl half — the onOff half shipped
  in 2026.17.0). Dragging the brightness slider, or picking a new colour or
  colour temperature, in Apple Home/Google/Alexa sends the command to Indigo
  and the control springs back only once Indigo reports the real level or
  colour — the same rule the on/off tile, locks and covers already followed.
  Commands while the accessory is showing off forward too — brightness turns
  the light on to that level (Indigo's own semantics); colour originally
  stayed gated in this version and was aligned with brightness in 2026.20.0
  (issue #235), which is the behaviour that actually ships.
  **No accessory is re-created and no room assignment is lost by this
  release** — unlike 2026.18.0's battery migration, this is a behaviour
  change only: the exported accessory's identity, name and room stay exactly
  as they were.
- **CIE xy colour commands now reach Indigo too.** An ecosystem driving an
  exported colour light in its xy representation used to be silently
  ignored; it now reports the equivalent hue/saturation, converted through
  the cluster's own conversion utility for that direction.

### Fixed

- **`extendedColorLight` accessories gain the `RemainingTime` attribute
  their device type mandates** (conformance fix, HR-1) — attribute addition
  only, no accessory recreation.
- **A dimmer command carrying `WithOnOff` can no longer strand a running
  ecosystem "on for N minutes" countdown** — closes the remaining half of
  issue #201's ghost-timer defect: the coupling that used to move the on/off
  state directly, ahead of Indigo's confirmation, is now itself invocation-
  driven.

## 2026.18.0 — battery level on exported accessories

> Takes effect on a live install only once the paired bridge-node release
> ships; the plugin pins the bridge node by exact version.

### Added

- **Battery level now appears on exported accessories that report one**
  (issue #220) — automatic, no export setting to change. A device's own
  `batteryLevel` state is the whole trigger: the plugin declares a
  `PowerSource` cluster the first time it sees one, and every ecosystem then
  shows the reading on its normal update cadence. A device that has never
  polled (Indigo's own `0` at device creation) does not trigger a false
  "battery critical" alarm. **Migration note:** on the first reconnect after
  this update, every already-exported battery-bearing device is re-created
  once — endpoint identity is preserved, but names/rooms assigned in paired
  ecosystems may need re-assigning.

## 2026.17.0 — exported switches, plugs and lights wait for Indigo

> Takes effect on a live install only once the paired bridge-node release
> ships; the plugin pins the bridge node by exact version.

### Changed

- **Exported on/off accessories no longer move optimistically** (issue #143,
  onOff half). Tapping a tile in Apple Home/Google/Alexa sends the command to
  Indigo and the tile confirms only when Indigo reports the device's real
  state — the same rule locks and covers already followed. A command that
  matches the accessory's current state is now forwarded instead of silently
  dropped.

### Fixed

- **Turning a device off in Indigo now cancels a running ecosystem
  "on for N minutes" countdown** (issue #201) — previously the countdown
  fired late and switched off a device that was already off (or had been
  turned back on since).

## 2026.16.2 — export conformance guards and port-bind verification

### Fixed

- **A managed matter-server or bridge node that lost its port-bind race right
  after bootstrap is now detected and reported** (issue #187) — previously
  the bridge node was never checked for port conflicts at all.
- **Un-exporting a device no longer destroys the evidence a future re-adopt
  needs** (issue #219 groundwork) — the endpoint map keeps the role/label and
  marks the record orphaned instead.

### Changed

- Warnings added for the two Alexa-relevant configurations: a non-default
  Matter port, and export counts past the community-reported ~50-endpoint
  ceiling. The full Alexa conformance sweep (issue #222) is documented in
  `docs/MATTER.md`.

## 2026.16.1 — manual commission now logs what happened

### Fixed

- **A manual commission that failed via a matter-server protocol error or a
  commissioning error logged nothing at all** (issue #227) — the reason was
  stored on the job for a poller that doesn't exist on the menu path, so a
  failed commission was indistinguishable from a silently successful one.
  `_fail()` now logs an ERROR line naming the device and the reason the
  moment it happens.

### Changed

- **Manual commission now narrates what it's doing, in the Event Log**
  (issue #226) — the raw `manual commission → 202 {'jobId': …}`
  acknowledgment read like an error to anyone unfamiliar with the wire
  format, and success logged nothing tied to the commission at all. It now
  reads:
  - Accepted: `Commissioning "<name>" — this takes up to a minute; the
    result will be logged here.`
  - Already running: `A commission for this setup code is already
    running — its result will be logged here.`
  - Succeeded: `Commissioned "<name>" → node <id>, created N Indigo
    device(s).`
  - Failed: the #227 ERROR line above.
  - Timed out: the existing warning, now led by the device's name (job id
    kept in parens), and — for the "matter-server gave up but the device
    may still join" case — extended with the most common real-world
    causes (a pasted original QR code instead of a fresh share code,
    an expired share window, or the device not being IP-reachable from
    this Mac).

  The raw wire acknowledgment (202/409) is unchanged in substance but now
  logs at DEBUG instead of INFO.

## 2026.16.0 — share an Indigo-commissioned device with another ecosystem

### Added

- **"Share a Matter device with another ecosystem…"** menu item (issue
  #210) — opens a fresh commissioning window on a device Indigo already
  controls, so a second ecosystem (Apple Home, Alexa, Google, Home
  Assistant) can add it too without you finding the device's own pairing
  mode. The reverse of the share model this plugin already uses to join
  devices commissioned elsewhere. Codes go to the Event Log, same reason
  the export bridge's pairing codes do — Indigo dialogs have no dynamic
  labels. Warns (never blocks) when a device's fabric capacity is getting
  tight; an Apple Home pairing alone uses two slots.
- **"Share this device with another ecosystem"** device action on the
  Matter Node device type — the same feature, reachable from a control
  page, trigger, or action group.

## 2026.15.0 — every Matter node gets an Indigo device

**Read the upgrade notes below before installing: this release renames some
existing devices and adds one device per Matter node.**

Matter describes a device as a *node* made of *endpoints*, with endpoint 0 as
the node's own "read me first" endpoint. This plugin has always created one
Indigo device per endpoint and nothing for endpoint 0 — so everything the node
itself carries (its identity, firmware version, reachability, battery, and on
some hardware its energy metering) had nowhere to live. Every other Matter
controller — Home Assistant, SmartThings, Hubitat, openHAB, Apple Home, Alexa
— has a node-level object; this plugin was the outlier. It does now.

### Upgrade notes — what changes on an existing install

Nothing you must do, but three visible changes, on the first reconcile after
upgrading:

1. **A new device per Matter node.** Named after the family (an Aqara FP300
   called "Landing sensor" gets a "Landing sensor" node device beside its
   "Landing sensor - Motion" and the rest). It carries the node's name,
   firmware version, reachability and — where the hardware reports one —
   battery level.

2. **Some devices are renamed.** Only devices still wearing a name *this
   plugin generated* are touched; **a device you renamed yourself is never
   renamed**. In practice the ones that change are single-endpoint devices,
   which gain their role suffix so the family reads consistently:
   `Office Plug` becomes `Office Plug - Switch`, and the bare `Office Plug`
   becomes the node device. Devices named after the product where the family
   has a better name also true up (`ALPSTUGA air quality monitor - Switch` →
   `Bedroom air quality monitor - Switch`).

   **Triggers, schedules, action groups and control pages are unaffected** —
   Indigo binds those to a device's *id*, not its name. What a rename does
   break is anything that looks a device up **by name**: Python scripts using
   `indigo.devices["Office Plug"]`, and any external integration keyed on the
   name rather than the id. If you have those, check them after upgrading.

3. **A node's devices are grouped together** in the device list, and node
   devices are filed alongside their siblings.

   ⚠️ **New hazard that comes with grouping:** deleting a grouped device in
   Indigo's UI now offers to delete **every device in that family**, and if
   you confirm, the plugin recreates the endpoint devices with **new ids** —
   so anything bound to the old ids stops working, silently. To hide a device
   you do not want, move it to a folder you do not look at. To remove the
   hardware, **decommission the node** instead. See `docs/MATTER.md`.

Battery routing also becomes evidence-based (below). On hardware whose power
source declares which endpoints it actually powers, a device that previously
showed a battery level may stop being fed one — the plugin logs a one-time
line naming any device this affects, so it is discoverable rather than silent.

### Added

- **A `Matter Node` device per node** (issue #204, ADR-0008), created only
  where the node's own attribute list evidences it. Carries `nodeLabel`,
  `softwareVersion` (parsed since the first release and never displayed until
  now), `reachable`, and `batteryLevel` where the node reports one.
- **Node-level energy** (issue #204): energy clusters on endpoint 0 are no
  longer dropped. Where the node says which endpoint they measure, the reading
  joins that device; where it cannot be attributed, it lands on the node
  device.
- **Grouping** (ADR-0009): a node's devices are grouped, so the family shows
  together and Indigo reads battery from the group's leading device.
- **"Recreate Matter node devices…"** menu item — the way back from deleting a
  node device, which is otherwise honoured permanently.
- **"Report this node's settable attributes"** device action, and the last
  survey summary on the node device's Edit dialog.

### Changed

- **`PowerSource.EndpointList` is now the authority for battery routing**
  (issue #205). The spec has always said which endpoints a power source
  powers; the plugin used to reconstruct that with a heuristic in four
  separate places, and issue #82 was a bug in one of them. Firmware too old to
  report it keeps the old heuristic, per source.
- Devices recreated after a deletion take their family's name rather than the
  product name.
- Node-level settings (the localization clusters) remain unimplemented: no
  device on the validation fabric reports them, and shipping a settings screen
  no hardware could exercise is how issues #190 and #197 happened. Tracked as
  issue #212.

### Fixed

- Battery readings can no longer cross-contaminate between the children of a
  bridge (the conditions for issue #82 are gone).
- A decommission no longer leaves a node unable to get a node device if it is
  later recommissioned onto the same node id.
- Meter links survive the empty attribute snapshot that follows a
  matter-server restart, so a node device cannot latch a duplicate power
  reading.
