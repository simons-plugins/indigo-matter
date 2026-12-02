// Generates the bridge-0.19.0 / matter.js-0.18.0 storage fixture: two smoke/CO alarms, one mains (coAlarm,
// no battery) and one with a battery (smokeAlarm), as 0.19.0 published them.
//   node generate.mjs <clone>/bridge-node <emptyOutDir>
import { pathToFileURL } from "node:url";
import { join } from "node:path";
const [, , root, out] = process.argv;
const { BridgeNode } = await import(pathToFileURL(join(root, "dist/node.js")).href);
const bridge = new BridgeNode(
    { storagePath: out, matterPort: 0, wsPort: 0, mdnsInterface: process.env.MDNS_IF },
    { installId: "fixture000000002", passcode: 20202021, discriminator: 3841 },
    "0.19.0",
    () => {},
);
await bridge.start();
const spec = (id, role, label, states, battery) => ({
    indigoDeviceId: id, role, label, reachable: true, states, options: {}, battery, publishedAs: `indigo-${id}`,
});
await bridge.reconcile([
    spec(333, "coAlarm", "Fixture CO Alarm", { co: false }, false),
    spec(444, "smokeAlarm", "Fixture Smoke Alarm", { smoke: false, batteryLevel: 80 }, true),
], false);
console.log(JSON.stringify(bridge.getStatus().endpoints.map(e => [e.indigoDeviceId, e.endpointNumber])));
await bridge.close();
process.exit(0);
