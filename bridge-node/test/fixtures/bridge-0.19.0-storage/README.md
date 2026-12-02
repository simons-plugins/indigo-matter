# Storage written by bridge 0.19.0 on matter.js 0.18.0

Used by `restore.test.ts` ("issue #380: an alarm published by 0.19.0 ...") to prove the 0.19.1 node boots
on storage that 0.19.0 wrote: a mains smoke/CO alarm that was published WITHOUT a PowerSource, and a battery
alarm. The tests boot on a COPY, never on this directory.

Contents: `indigo-333` coAlarm "Fixture CO Alarm" (no battery, so no PowerSource) and `indigo-444` smokeAlarm
"Fixture Smoke Alarm" (battery, PowerSource), uncommissioned, identity passed in by the test
(`installId fixture000000002`, passcode 20202021, discriminator 3841). `endpoint-map.json` is exactly what
0.19.0 wrote: no `powerSource` marker.

Generated with `generate.mjs` against a `git clone --local` of this repo checked out at aa2922b (bridge-node
0.19.0), with `node_modules` linked from a current checkout (same matter.js 0.18.0) and `npx tsc`:

    MDNS_IF=<loopback> node generate.mjs <clone>/bridge-node <empty-output-dir>

Do not regenerate it with a newer build: the point is that 0.19.0 wrote it.
