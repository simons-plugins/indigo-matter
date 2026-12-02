/**
 * Issue #141 against a real Matter stack: **the bridge is never online with an
 * empty accessory list.**
 *
 * The defect was measured on jarvis after a reboot, not inferred. The node
 * called `server.start()` with a childless aggregator and stayed that way for
 * 23 seconds, until the plugin connected and attached. Apple reconnects inside
 * that window, reads an empty `PartsList`, concludes every accessory has gone,
 * and when they reappear treats them as NEW accessories — dumped in the
 * bridge's own room, with metadata the user can no longer edit. Every restart
 * of the bridge therefore destroyed the user's room assignments for every
 * exported device.
 *
 * The headline test below is the one that encodes the whole bug: it snapshots
 * the aggregator's children **at the instant `ServerNode.start()` is invoked**
 * and again when the node announces it is online, and both must already hold
 * the accessories. Asserting the endpoint set only after `BridgeNode.start()`
 * returns would pass just as happily with the restore in the wrong place.
 *
 * Its own file for the same reason `persistence.test.ts` is: node's test runner
 * forks per file, matter.js takes an exclusive lock per storage path, and these
 * tests restart a `ServerNode` on the *same* path.
 */

import assert from "node:assert/strict";
import { cpSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { after, describe, it, mock } from "node:test";

import { type Endpoint, Environment, Environmental, Logger, Seconds, ServerNode, Time, UninitializedDependencyError } from "@matter/main";
import { AdministratorCommissioning } from "@matter/main/clusters/administrator-commissioning";
import { DeviceCommissioner, FabricManager, FailsafeContext } from "@matter/main/protocol";
import { BridgedDeviceBasicInformationServer } from "@matter/main/behaviors/bridged-device-basic-information";
import { OnOffServer } from "@matter/main/behaviors/on-off";
import { DeviceTypeConformanceService } from "@matter/main/node";

import {
    ENDPOINT_MAP_FILE,
    ENDPOINT_MAP_VERSION,
    type EndpointMapFile,
    type EndpointMapFileV1,
} from "../src/endpoint-map.js";
import { COUNTDOWNS_FILE } from "../src/countdowns.js";
import { EndpointMapStore } from "../src/endpoint-map.js";
import { IndigoOnOffServer, uniqueIdFor } from "../src/endpoints.js";
import { BridgeNode, ENDPOINT_COUNT_ADVISORY, ENDPOINT_COUNT_WARNING, matterJsVersion } from "../src/node.js";
import { ErrorCode, PROTOCOL_VERSION, RefuseReason } from "../src/protocol.js";
import { BridgeWsServer } from "../src/ws-server.js";
import { TestClient } from "./client.js";
import { closeSharedMdns, LOOPBACK, settleMatterWrites } from "./loopback.js";

/** The On/Off cluster as `endpoints.ts` builds it for a light. */
const OnOffLighting = OnOffServer.with("Lighting");

const BRIDGE_VERSION = "0.1.0-test";
const KITCHEN = 223456789;
const LOUNGE = 223456790;
const HALL = 223456791;

Logger.level = "fatal";

const SCRATCH_ROOT = process.env.INDIGO_MATTER_TEST_SCRATCH ?? tmpdir();
mkdirSync(SCRATCH_ROOT, { recursive: true });
const scratch: string[] = [];

// #330: the mDNS responder is a service on the shared Environment, so no
// node close disposes it — without this the runner cannot exit.
after(closeSharedMdns);
after(settleMatterWrites);

after(() => {
    for (const dir of scratch) {
        rmSync(dir, { recursive: true, force: true });
    }
});

function storage(): string {
    const dir = mkdtempSync(join(SCRATCH_ROOT, "indigo-matter-restore-"));
    scratch.push(dir);
    return dir;
}

const IDENTITY = { installId: "restore000000001", passcode: 20202021, discriminator: 3841 };

const KITCHEN_SPEC = {
    indigoDeviceId: KITCHEN,
    role: "onOffLight",
    label: "Kitchen Lamp",
    reachable: true,
    states: { onOff: true },
    options: {},
};
const LOUNGE_SPEC = {
    indigoDeviceId: LOUNGE,
    role: "dimmableLight",
    label: "Lounge Lamp",
    reachable: true,
    states: { onOff: true, level: 60 },
    options: {},
};
const HALL_SPEC = {
    indigoDeviceId: HALL,
    role: "onOffPlugInUnit",
    label: "Hall Plug",
    reachable: true,
    states: { onOff: false },
    options: {},
};
const BOTH = [KITCHEN_SPEC, LOUNGE_SPEC];

interface Session {
    bridge: BridgeNode;
    client: TestClient;
    logged: string[];
    close: () => Promise<void>;
}

/** Start a real node + protocol server on `storagePath` and connect to it. */
async function boot(storagePath: string, options: { commissionedAt?: string; refusal?: string; commissionableCheckMs?: number } = {}):
    Promise<Session> {
    const logged: string[] = [];
    const bridge = new BridgeNode(
        // Ephemeral on both ports, so a parallel run cannot collide.
        { storagePath, matterPort: 0, wsPort: 0, mdnsInterface: LOOPBACK, commissionableCheckMs: options.commissionableCheckMs },
        options.commissionedAt === undefined
            ? { ...IDENTITY }
            : { ...IDENTITY, commissionedAt: options.commissionedAt },
        BRIDGE_VERSION,
        message => logged.push(message),
        options.refusal,
    );
    await bridge.start();
    const server = new BridgeWsServer({
        port: 0,
        bridge,
        bridgeVersion: BRIDGE_VERSION,
        matterJsVersion,
        log: () => {},
    });
    await server.listen();
    const client = await TestClient.connect(server.port);
    await client.next(); // handshake
    return {
        bridge,
        client,
        logged,
        close: async () => {
            client.close();
            await server.close();
            await bridge.close();
        },
    };
}

/** `attach`, tolerant of an interleaved event frame (see persistence.test.ts). */
async function attach(
    client: TestClient,
    messageId: string,
    endpoints: unknown[],
    intent?: string,
): Promise<{ status: Record<string, unknown>; events: Record<string, unknown>[] }> {
    client.send({
        message_id: messageId,
        command: "attach",
        args: {
            protocolVersion: PROTOCOL_VERSION,
            pluginVersion: "2026.8.4",
            endpoints,
            ...(intent === undefined ? {} : { intent }),
        },
    });
    const events: Record<string, unknown>[] = [];
    for (;;) {
        const frame = await client.next(10_000);
        if (frame.message_id === messageId) {
            return { status: frame, events };
        }
        events.push(frame);
    }
}

function readCountdowns(storagePath: string): Record<string, number> {
    return (JSON.parse(readFileSync(join(storagePath, COUNTDOWNS_FILE), "utf8")) as { countdowns: Record<string, number> })
        .countdowns;
}

function readMap(storagePath: string): EndpointMapFile {
    return JSON.parse(readFileSync(join(storagePath, ENDPOINT_MAP_FILE), "utf8")) as EndpointMapFile;
}

/** `upsert_endpoint` for one freshly-specced onOffLight accessory, awaited. */
async function upsertOne(client: TestClient, messageId: string, indigoDeviceId: number): Promise<void> {
    client.send({
        message_id: messageId,
        command: "upsert_endpoint",
        args: {
            endpoint: {
                indigoDeviceId,
                role: "onOffLight",
                label: `Advisory ${indigoDeviceId}`,
                reachable: true,
                states: { onOff: false },
                options: {},
            },
        },
    });
    for (;;) {
        const frame = await client.next(10_000);
        if (frame.message_id === messageId) {
            assert.equal(frame.error_code, undefined, JSON.stringify(frame));
            return;
        }
    }
}

function numbersOf(bridge: BridgeNode): Record<number, number> {
    return Object.fromEntries(
        bridge.getStatus().endpoints.map(endpoint => [endpoint.indigoDeviceId, endpoint.endpointNumber]),
    );
}

/** The bridged children matter.js is actually carrying, in aggregator order. */
function children(server: ServerNode): Endpoint[] {
    for (const part of server.parts) {
        if (part.id === "aggregator") {
            return [...part.parts];
        }
    }
    return [];
}

function childOf(server: ServerNode, indigoDeviceId: number): Endpoint | undefined {
    return children(server).find(part => part.id === uniqueIdFor(indigoDeviceId));
}

function reachableOf(server: ServerNode, indigoDeviceId: number): boolean | undefined {
    const child = childOf(server, indigoDeviceId);
    return (child?.stateOf("bridgedDeviceBasicInformation") as { reachable?: boolean } | undefined)?.reachable;
}

/** The name the accessory actually publishes — what an ecosystem shows the user. */
function labelOf(server: ServerNode, indigoDeviceId: number): string | undefined {
    const child = childOf(server, indigoDeviceId);
    return (child?.stateOf("bridgedDeviceBasicInformation") as { nodeLabel?: string } | undefined)?.nodeLabel;
}

function onOffOf(server: ServerNode, indigoDeviceId: number): boolean | undefined {
    const child = childOf(server, indigoDeviceId);
    return (child?.stateOf("onOff") as { onOff?: boolean } | undefined)?.onOff;
}

/** Issue #353 — what an ecosystem would actually read as brightness. */
function currentLevelOf(server: ServerNode, indigoDeviceId: number): number | undefined {
    const child = childOf(server, indigoDeviceId);
    return (child?.stateOf("levelControl") as { currentLevel?: number } | undefined)?.currentLevel;
}

/**
 * Establish a storage dir that already holds two exported accessories, and
 * report the endpoint numbers matter.js gave them.
 *
 * A full round trip through a real node rather than a hand-written map, because
 * the numbers are matter.js's to choose and the whole point of the persisted
 * map is that it witnesses the ones it actually chose.
 */
async function seedTwoAccessories(storagePath: string): Promise<Record<number, number>> {
    const first = await boot(storagePath);
    await attach(first.client, "seed", BOTH);
    const numbers = numbersOf(first.bridge);
    await first.close();
    return numbers;
}

interface OnlineSnapshot {
    /** Child `Endpoint.id`s present when `ServerNode.start()` was invoked. */
    atStart: string[];
    /** …and when matter.js announced the node was online. */
    atOnline: string[];
    sawOnline: boolean;
}

/**
 * Snapshot the aggregator's children at the two moments issue #141 is about.
 *
 * `ServerNode.prototype.start` is patched rather than a seam being added to
 * `BridgeNode`, because the production ordering is exactly what is under test:
 * a seam the node called at the right moment would be a second way of asking
 * the same object the same question, and it would go on passing if somebody
 * moved the restore below `server.start()`.
 */
function watchGoingOnline(): { snapshots: OnlineSnapshot[]; restore: () => void } {
    const snapshots: OnlineSnapshot[] = [];
    const original = ServerNode.prototype.start;
    ServerNode.prototype.start = async function patched(this: ServerNode): Promise<void> {
        const snapshot: OnlineSnapshot = {
            atStart: children(this).map(child => child.id),
            atOnline: [],
            sawOnline: false,
        };
        snapshots.push(snapshot);
        this.lifecycle.online.on(() => {
            snapshot.atOnline = children(this).map(child => child.id);
            snapshot.sawOnline = true;
        });
        return original.call(this);
    };
    return {
        snapshots,
        // `delete` rather than reassignment: `start` is inherited from `Node`,
        // so the patch is an own property and removing it puts the prototype
        // chain back exactly as it was.
        restore: () => {
            delete (ServerNode.prototype as { start?: unknown }).start;
        },
    };
}

describe("issue #141: the bridge is never online with an empty accessory list", () => {
    it("has its accessories in the aggregator before the Matter stack is told to go online", async () => {
        // ⊗ THE headline. Before the fix, `start()` was called with a childless
        // aggregator and stayed empty until the plugin attached — 23 seconds on
        // jarvis after a reboot — so `atStart` and `atOnline` were both `[]` and
        // Apple re-created every accessory in the bridge's own room. Move the
        // restore below `server.start()` and this fails on `atStart` alone.
        const storagePath = storage();
        const numbers = await seedTwoAccessories(storagePath);

        const watch = watchGoingOnline();
        let session: Session | undefined;
        try {
            // Deliberately NO attach: the plugin plays no part in this.
            session = await boot(storagePath);
            const snapshot = watch.snapshots.at(-1);

            assert.ok(snapshot !== undefined, "the node must have started a ServerNode");
            assert.deepEqual(
                [...snapshot.atStart].sort(),
                [uniqueIdFor(KITCHEN), uniqueIdFor(LOUNGE)].sort(),
                "the aggregator must already carry both accessories when start() is called",
            );
            assert.equal(snapshot.sawOnline, true, "the node must actually have come online");
            assert.deepEqual(
                [...snapshot.atOnline].sort(),
                [uniqueIdFor(KITCHEN), uniqueIdFor(LOUNGE)].sort(),
                "and still carry them at the moment it announces it is online",
            );
            // The numbers are the identity: a restore that re-created them at
            // fresh numbers would be the same accessory swap by another route.
            assert.deepEqual(numbersOf(session.bridge), numbers, "restored at their PERSISTED numbers");
        } finally {
            watch.restore();
            await session?.close();
        }
    });

    it("restores them unreachable, because nothing has confirmed their state yet", async () => {
        // §3.5 / PRD XAC8: "present but not currently driven" is exactly what
        // Reachable: false says, and it is the honest answer until the plugin
        // attaches. Inventing `reachable: true` would have every ecosystem show
        // a live-looking accessory whose state nobody has read.
        const storagePath = storage();
        await seedTwoAccessories(storagePath);

        const session = await boot(storagePath);
        try {
            assert.equal(reachableOf(session.bridge.server, KITCHEN), false);
            assert.equal(reachableOf(session.bridge.server, LOUNGE), false);

            // …and the attach is what makes them reachable again.
            await attach(session.client, "r1", BOTH);
            assert.equal(reachableOf(session.bridge.server, KITCHEN), true);
            assert.equal(reachableOf(session.bridge.server, LOUNGE), true);
        } finally {
            await session.close();
        }
    });

    it("raises no drift: these are the map's own numbers being re-used", async () => {
        // ⊗ The restore hands matter.js the same `Endpoint.id`s the map is keyed
        // on, so it hands back the same numbers. A restore that counted as drift
        // would tell the user their accessories had swapped identities on every
        // ordinary restart — and #140 means they could not clear the report.
        const storagePath = storage();
        await seedTwoAccessories(storagePath);

        const session = await boot(storagePath);
        try {
            assert.deepEqual(session.bridge.getStatus().drift, [], "restoring is not a comparison");
            assert.equal(
                session.bridge.getStatus().driftChecked,
                false,
                "and it has not checked anything either",
            );

            const { status, events } = await attach(session.client, "r2", BOTH);

            assert.deepEqual((status.result as { drift: unknown[] }).drift, []);
            assert.equal((status.result as { driftChecked: boolean }).driftChecked, true);
            assert.deepEqual(events, [], "no drift_detected for an ordinary restart");
        } finally {
            await session.close();
        }
    });
});

describe("issue #141: attach stays authoritative over the restored set", () => {
    it("updates rather than creates when the plugin asks for the same devices", async () => {
        const storagePath = storage();
        const numbers = await seedTwoAccessories(storagePath);

        const session = await boot(storagePath);
        try {
            await attach(session.client, "a1", BOTH);

            const reconciled = session.logged.filter(line => line.startsWith("Reconciled endpoints:"));
            assert.deepEqual(reconciled, [
                "Reconciled endpoints: 0 created, 2 updated, 0 recreated, 0 rekeyed, 0 removed (2 live)",
            ]);
            assert.deepEqual(numbersOf(session.bridge), numbers, "and nothing was renumbered");
        } finally {
            await session.close();
        }
    });

    it("removes one that was un-exported while the plugin was away", async () => {
        // Restored-then-not-in-attach IS a removal, and that is correct: the
        // allow-list is the source of truth for the export set (§6.2), and the
        // restore is only a guess at what it still says.
        const storagePath = storage();
        await seedTwoAccessories(storagePath);

        const session = await boot(storagePath);
        try {
            assert.equal(session.bridge.getStatus().endpointCount, 2, "both restored");

            await attach(session.client, "a2", [KITCHEN_SPEC]);

            assert.deepEqual(
                session.bridge.getStatus().endpoints.map(endpoint => endpoint.indigoDeviceId),
                [KITCHEN],
            );
            assert.deepEqual(children(session.bridge.server).map(child => child.id), [uniqueIdFor(KITCHEN)]);
        } finally {
            await session.close();
        }
    });

    it("creates one that was exported while the plugin was away", async () => {
        const storagePath = storage();
        await seedTwoAccessories(storagePath);

        const session = await boot(storagePath);
        try {
            await attach(session.client, "a3", [...BOTH, HALL_SPEC]);

            const reconciled = session.logged.filter(line => line.startsWith("Reconciled endpoints:"));
            assert.deepEqual(reconciled, [
                "Reconciled endpoints: 1 created, 2 updated, 0 recreated, 0 rekeyed, 0 removed (3 live)",
            ]);
            assert.equal(session.bridge.getStatus().endpointCount, 3);
        } finally {
            await session.close();
        }
    });
});

describe("issue #353: currentLevel retention over a REAL node restart", () => {
    it("an attach after restoreEndpoints retains the persisted level via applyStates, not registry-level create", async () => {
        // The production path #353 actually has to survive: `restoreEndpoints`
        // (issue #141, node.ts) rebuilds this accessory from
        // `endpoint-map.json` BEFORE the plugin ever attaches — with `states:
        // {}`, so whatever `currentLevel` matter.js restores from disk is the
        // only thing live at that point. By the time `attach` arrives the
        // endpoint is therefore already LIVE, so `reconcile` takes the UPDATE
        // branch — `applyStates`, which is where `retainLevelWhileOff` (#353,
        // endpoints.ts) actually runs. This is deliberately NOT the path
        // `registry.test.ts`'s create-path restart test drives (a fresh
        // `Registry` against old storage, which always takes the CREATE
        // branch regardless of what is on disk — see that test's own comment,
        // and issue #355, fixed since: `create` now runs `applyStates` too).
        const storagePath = storage();
        const LANDING = 223456792;
        const landingSpec = {
            indigoDeviceId: LANDING,
            role: "dimmableLight",
            label: "Landing Lamp",
            reachable: true,
            states: {},
            options: {},
        };

        const first = await boot(storagePath);
        try {
            await attach(first.client, "r1", [landingSpec]);
            await first.client.request({
                message_id: "r2",
                command: "set_state",
                args: { indigoDeviceId: LANDING, states: { onOff: true, level: 20 } },
            });
            // Deliberately `{onOff: false}` alone, NOT `{onOff: false,
            // level: 0}` — a level:0 push here would run through
            // retainLevelWhileOff (#353) and pass this fixture-setup
            // assertion even under a revert, before the restart this test
            // exists to pin ever runs. Omitting level leaves currentLevel at
            // 51 regardless of the fix.
            await first.client.request({
                message_id: "r3",
                command: "set_state",
                args: { indigoDeviceId: LANDING, states: { onOff: false } },
            });
            assert.equal(
                currentLevelOf(first.bridge.server, LANDING),
                51,
                "fixture setup: the pre-off level must be seeded before the restart",
            );
        } finally {
            await first.close();
        }

        const second = await boot(storagePath);
        try {
            // Restored by matter.js before the plugin has said anything at
            // all — proves the persisted value, not a lucky construction
            // default, is what is live at this point.
            assert.equal(
                currentLevelOf(second.bridge.server, LANDING),
                51,
                "restoreEndpoints must not have reset the level to the Lighting minimum",
            );

            const { events } = await attach(second.client, "r4", [
                { ...landingSpec, states: { onOff: false, level: 0 } },
            ]);
            assert.deepEqual(events, [], "a restart's replayed attach must not spray command events");

            const reconciled = second.logged.filter(line => line.startsWith("Reconciled endpoints:"));
            assert.deepEqual(
                reconciled,
                ["Reconciled endpoints: 0 created, 1 updated, 0 recreated, 0 rekeyed, 0 removed (1 live)"],
                "this must be the UPDATE branch (applyStates), not a create",
            );

            assert.equal(
                currentLevelOf(second.bridge.server, LANDING),
                51,
                "the attach's own level:0 must retain, not reset, the restored level",
            );
            assert.equal(onOffOf(second.bridge.server, LANDING), false);
        } finally {
            await second.close();
        }
    });
});

describe("issue #141 meets the §3.1 mass-removal guard", () => {
    it("still refuses an emptying attach — the live set is no longer zero at first attach", async () => {
        // ⊗ The guard reads the LIVE set, and before the restore a fresh node's
        // was empty at first attach, so `live.size > 0` was false and an
        // emptying attach sailed through as a no-op. With a restored set the
        // guard is armed from the very first attach — which is what it is for:
        // a stale or buggy client must not silently un-export everything.
        const storagePath = storage();
        await seedTwoAccessories(storagePath);

        const session = await boot(storagePath);
        try {
            const refused = await attach(session.client, "g1", []);

            assert.equal(refused.status.error_code, ErrorCode.massRemovalRefused);
            assert.equal(
                session.bridge.getStatus().endpointCount,
                2,
                "a refusal leaves the endpoint set untouched",
            );
        } finally {
            await session.close();
        }
    });

    it("still lets the plugin's pending un-export through with intent: replace_all", async () => {
        // The XAC7 debt path: the allow-list was emptied while the node was
        // down, so the reconnect carries the intent and the restored set is
        // exactly what it has to remove.
        const storagePath = storage();
        await seedTwoAccessories(storagePath);

        const session = await boot(storagePath);
        try {
            const discharged = await attach(session.client, "g2", [], "replace_all");

            assert.equal(discharged.status.error_code, undefined, JSON.stringify(discharged.status));
            assert.equal((discharged.status.result as { endpointCount: number }).endpointCount, 0);
            assert.deepEqual(children(session.bridge.server), []);
        } finally {
            await session.close();
        }
    });
});

describe("issue #141: an un-exported device stops being restored", () => {
    it("marks its entry orphaned on removal, keeps its number AND role/label, and never comes back", async () => {
        // ⊗ THE ghost. `check` only ever adds and refreshes, so once v2 recorded
        // a role and label an entry stayed restorable FOR EVER — including for a
        // device the user deliberately un-exported. Every boot rebuilt it as a
        // child endpoint before `server.start()` and the plugin's attach removed
        // it again seconds later: the exact appear-then-vanish churn #141 exists
        // to eliminate, aimed at the devices the user had already removed, and a
        // regression of XAC7's "un-exported accessories are gone". Delete the
        // `forgetRemoved` call in `node.reconcile` and the third boot below
        // restores 2 and the attach removes one of them again.
        //
        // `forget` keeps role/label rather than deleting them — `orphaned` is
        // what keeps the entry out of `restorable`.
        const storagePath = storage();
        const numbers = await seedTwoAccessories(storagePath);

        // The user un-exports the lounge lamp.
        const first = await boot(storagePath);
        try {
            await attach(first.client, "u1", [KITCHEN_SPEC]);
        } finally {
            await first.close();
        }

        const afterRemoval = readMap(storagePath);
        assert.deepEqual(
            afterRemoval.endpoints[uniqueIdFor(LOUNGE)]!,
            { number: numbers[LOUNGE], role: "dimmableLight", label: "Lounge Lamp", orphaned: true, deviceId: LOUNGE },
            "the number AND role/label survive (§3.3) so a re-export returns the SAME accessory, " +
                "but `orphaned` keeps it out of the pre-attach rebuild",
        );
        assert.deepEqual(
            afterRemoval.endpoints[uniqueIdFor(KITCHEN)],
            { number: numbers[KITCHEN], role: "onOffLight", label: "Kitchen Lamp", deviceId: KITCHEN },
            "and the device that is still exported is untouched",
        );

        const second = await boot(storagePath);
        try {
            assert.deepEqual(
                second.bridge.getStatus().endpoints.map(endpoint => endpoint.indigoDeviceId),
                [KITCHEN],
                "only the still-exported device is restored",
            );

            // The second-order cost, pinned: a ghost was in neither the desired
            // set nor the un-export debt, yet the node still spent
            // REMOVAL_PACING_MS on it at every single attach. No restore, no
            // removal, no pacing — the reconcile is a pure update.
            await attach(second.client, "u2", [KITCHEN_SPEC]);
            assert.deepEqual(
                second.logged.filter(line => line.startsWith("Reconciled endpoints:")),
                ["Reconciled endpoints: 0 created, 1 updated, 0 recreated, 0 rekeyed, 0 removed (1 live)"],
                "no ghost to remove, so no removal pacing is spent on one",
            );
        } finally {
            await second.close();
        }

        // …and one re-export refills the entry, at the number it kept.
        const third = await boot(storagePath);
        try {
            await attach(third.client, "u3", BOTH);
            assert.deepEqual(numbersOf(third.bridge), numbers, "the re-export is the same accessory");
        } finally {
            await third.close();
        }
        assert.deepEqual(readMap(storagePath).endpoints[uniqueIdFor(LOUNGE)], {
            number: numbers[LOUNGE],
            role: "dimmableLight",
            label: "Lounge Lamp",
            deviceId: LOUNGE,
        });
    });

    it("says the map is all-orphaned, not 'no role/label yet', when everything in it is un-exported", async () => {
        // #222 review: restoreEndpoints()'s empty-restorable log said "no role/label
        // yet ... the next restart will restore" UNCONDITIONALLY — false once every
        // entry actually has a role/label but is `orphaned` (#219): those entries
        // will NOT restore on the next boot, correctly, and the old message claimed
        // the opposite.
        const storagePath = storage();
        await seedTwoAccessories(storagePath);

        const first = await boot(storagePath);
        try {
            // XAC7's mass-removal guard refuses emptying the live set without
            // explicit intent, so un-exporting BOTH needs it here.
            const discharged = await attach(first.client, "o1", [], "replace_all");
            assert.equal(discharged.status.error_code, undefined, JSON.stringify(discharged.status));
        } finally {
            await first.close();
        }

        const second = await boot(storagePath);
        try {
            assert.ok(
                second.logged.some(line => line.includes("all of them orphaned")),
                "must name the map as all-orphaned",
            );
            assert.ok(
                second.logged.some(line => line.includes("correct outcome")),
                "must say this is the correct outcome, not a fault",
            );
            assert.ok(
                !second.logged.some(line => line.includes("no role/label yet")),
                "must NOT claim the entries lack role/label — they have it; they are orphaned",
            );
        } finally {
            await second.close();
        }
    });

    it("destroys one removed through remove_endpoint too, not just through attach", async () => {
        // ⊗ §3.3's own removal path is the other way a device leaves the live
        // set. Every `remove_endpoint` command is the plugin confirming the
        // driving device is gone for good (issue #274), so this is a destroy,
        // not an orphan.
        const storagePath = storage();
        await seedTwoAccessories(storagePath);

        const session = await boot(storagePath);
        try {
            await attach(session.client, "r0", BOTH);
            session.client.send({
                message_id: "rm1",
                command: "remove_endpoint",
                args: { indigoDeviceId: LOUNGE },
            });
            for (;;) {
                const frame = await session.client.next(10_000);
                if (frame.message_id === "rm1") {
                    assert.equal(frame.error_code, undefined, JSON.stringify(frame));
                    break;
                }
            }
        } finally {
            await session.close();
        }

        assert.equal(readMap(storagePath).endpoints[uniqueIdFor(LOUNGE)], undefined);
    });

    it("forgets only what it watched go, never merely what is absent", async () => {
        // ⊗ The guard rail on the fix, and the reason it diffs the live set
        // rather than reading `restorable()`. Absence is not evidence: an entry
        // can be missing from the live set because it was never restorable to
        // begin with. Here HALL carries a role written by a NEWER node, so the
        // restore skips it and the attach never mentions it — it is absent from
        // the live set throughout, and no user un-exported anything.
        //
        // Widen `forgetRemoved` to "every restorable entry that is not live" and
        // this older node silently strips the newer one's entry on the first
        // attach, which is the v1-migration mistake in the other direction.
        const storagePath = storage();
        const numbers = await seedTwoAccessories(storagePath);
        const fromTheFuture = { number: 903, role: "teleporter", label: "From The Future" };
        writeFileSync(
            join(storagePath, ENDPOINT_MAP_FILE),
            JSON.stringify({
                version: ENDPOINT_MAP_VERSION,
                endpoints: {
                    [uniqueIdFor(KITCHEN)]: {
                        number: numbers[KITCHEN]!,
                        role: "onOffLight",
                        label: "Kitchen Lamp",
                    },
                    [uniqueIdFor(LOUNGE)]: {
                        number: numbers[LOUNGE]!,
                        role: "dimmableLight",
                        label: "Lounge Lamp",
                    },
                    [uniqueIdFor(HALL)]: fromTheFuture,
                } satisfies Record<string, unknown>,
            }),
        );

        const session = await boot(storagePath);
        try {
            await attach(session.client, "n1", BOTH);
        } finally {
            await session.close();
        }

        assert.deepEqual(readMap(storagePath).endpoints, {
            [uniqueIdFor(KITCHEN)]: {
                number: numbers[KITCHEN],
                role: "onOffLight",
                label: "Kitchen Lamp",
                deviceId: KITCHEN,
            },
            [uniqueIdFor(LOUNGE)]: {
                number: numbers[LOUNGE],
                role: "dimmableLight",
                label: "Lounge Lamp",
                deviceId: LOUNGE,
            },
            // Untouched: HALL was never live (its role is from the future),
            // so it was never checked and gains nothing new.
            [uniqueIdFor(HALL)]: fromTheFuture,
        });
    });
});

/** `remove_endpoint`, awaited. */
async function removeOne(
    client: TestClient,
    messageId: string,
    indigoDeviceId: number,
): Promise<{ removed: boolean }> {
    client.send({
        message_id: messageId,
        command: "remove_endpoint",
        args: { indigoDeviceId },
    });
    for (;;) {
        const frame = await client.next(10_000);
        if (frame.message_id === messageId) {
            assert.equal(frame.error_code, undefined, JSON.stringify(frame));
            return frame.result as { removed: boolean };
        }
    }
}

describe("issue #274: remove_endpoint destroys rather than orphans", () => {
    it("drops the map entry entirely — no number, not restorable", async () => {
        const storagePath = storage();
        const numbers = await seedTwoAccessories(storagePath);

        const session = await boot(storagePath);
        try {
            // §2: a fresh connection must attach before any CRUD command —
            // with the SAME set already live, so this is a pure update and
            // does not itself touch LOUNGE.
            await attach(session.client, "a1", BOTH);
            const result = await removeOne(session.client, "r1", LOUNGE);
            assert.equal(result.removed, true);

            assert.deepEqual(readMap(storagePath).endpoints[uniqueIdFor(LOUNGE)], undefined,
                "the entry is gone, not orphaned");
            assert.equal(
                childOf(session.bridge.server, LOUNGE), undefined,
                "the live accessory is gone from the aggregator too",
            );
        } finally {
            await session.close();
        }

        // A later restart does not bring it back — there is nothing left to
        // restore it FROM.
        const second = await boot(storagePath);
        try {
            assert.deepEqual(
                second.bridge.getStatus().endpoints.map(endpoint => endpoint.indigoDeviceId),
                [KITCHEN],
                "only the still-exported device is restored",
            );
            assert.deepEqual(numbersOf(second.bridge), { [KITCHEN]: numbers[KITCHEN] });
        } finally {
            await second.close();
        }
    });

    it("is idempotent on an already-absent endpoint", async () => {
        const storagePath = storage();
        const session = await boot(storagePath);
        try {
            await attach(session.client, "a1", []);
            const result = await removeOne(session.client, "r1", 999999999);
            assert.deepEqual(result, { removed: false });
        } finally {
            await session.close();
        }
    });
});

describe("issue #141: what a restored endpoint actually publishes", () => {
    it("comes up under its own recorded name, before any attach", async () => {
        // ⊗ T1. `label: entry.label` was pinned by nothing: mutate it to a
        // constant and every test still passed while the accessory really did
        // come up in the Home app as "Restored Accessory". The name is the whole
        // point — restoring the SET but not the identity is the same lost
        // metadata #141 is about, by a slower route.
        const storagePath = storage();
        await seedTwoAccessories(storagePath);

        const session = await boot(storagePath);
        try {
            assert.equal(labelOf(session.bridge.server, KITCHEN), "Kitchen Lamp");
            assert.equal(labelOf(session.bridge.server, LOUNGE), "Lounge Lamp");
        } finally {
            await session.close();
        }
    });

    it("invents no state value — the role's own default stands until the plugin speaks", async () => {
        // ⊗ T6. `states: {}` is load-bearing: the restore has read nothing from
        // Indigo, so writing any value would have every ecosystem show a reading
        // nobody has taken. Mutate it to `{onOff: true}` and a lamp that was off
        // when the bridge restarted comes back reported as on.
        const storagePath = storage();
        const off = { ...KITCHEN_SPEC, states: { onOff: false } };
        const first = await boot(storagePath);
        try {
            await attach(first.client, "s0", [off]);
            assert.equal(onOffOf(first.bridge.server, KITCHEN), false);
        } finally {
            await first.close();
        }

        const second = await boot(storagePath);
        try {
            assert.equal(
                onOffOf(second.bridge.server, KITCHEN),
                false,
                "the restore wrote nothing, so nothing changed",
            );
        } finally {
            await second.close();
        }
    });
});

describe("issue #143: a created endpoint publishes the state its spec carried", () => {
    it("does not resurrect the value matter.js persisted for a previously-removed accessory", async () => {
        // Measured on jarvis, not inferred: three lights were un-exported, then
        // re-exported while Alexa was still paired, and all three came back
        // reported OFF while actually on. matter.js keeps
        // `…parts.<id>.onOff.onOff` in its own store after `endpoint.close()`,
        // and a persisted value OUTRANKS the `initialState` the constructor was
        // given — so `create()` handing the spec's states to `createEndpoint`
        // is not enough on its own for any endpoint id the store has seen
        // before. `update()` has always followed up with `applyStates`;
        // `create()` did not.
        const storagePath = storage();
        const off = { ...KITCHEN_SPEC, states: { onOff: false } };

        // LOUNGE stays exported throughout, so removing KITCHEN is an ordinary
        // un-export and not the §3.1 mass removal (which needs an intent).
        const session = await boot(storagePath);
        try {
            await attach(session.client, "a0", [off, LOUNGE_SPEC]);
            assert.equal(onOffOf(session.bridge.server, KITCHEN), false);

            // Un-export: the endpoint goes, its persisted attribute does not.
            await attach(session.client, "a1", [LOUNGE_SPEC]);
            assert.equal(childOf(session.bridge.server, KITCHEN), undefined);

            // Re-export the same device, now genuinely on.
            await attach(session.client, "a2", [KITCHEN_SPEC, LOUNGE_SPEC]);
            assert.equal(
                onOffOf(session.bridge.server, KITCHEN),
                true,
                "the re-created accessory must publish the state Indigo just reported, " +
                    "not the one it had when the user un-exported it",
            );
        } finally {
            await session.close();
        }
    });

    it("publishes the spec's state when a RESTARTED node re-creates an un-exported accessory", async () => {
        // The field sequence exactly: the accessory was off, the user
        // un-exported it, the node restarted (so matter.js loaded the persisted
        // `false` from disk rather than carrying a closed endpoint in memory),
        // and the user then re-exported it while it was on. This is the one the
        // in-process test above cannot reach.
        const storagePath = storage();
        const off = { ...KITCHEN_SPEC, states: { onOff: false } };

        const first = await boot(storagePath);
        try {
            await attach(first.client, "c0", [off, LOUNGE_SPEC]);
            assert.equal(onOffOf(first.bridge.server, KITCHEN), false);
            await attach(first.client, "c1", [LOUNGE_SPEC]);
            assert.equal(childOf(first.bridge.server, KITCHEN), undefined);
        } finally {
            await first.close();
        }

        const second = await boot(storagePath);
        try {
            await attach(second.client, "c2", [LOUNGE_SPEC]);
            second.client.send({
                message_id: "c3",
                command: "upsert_endpoint",
                args: { endpoint: KITCHEN_SPEC },
            });
            for (;;) {
                const frame = await second.client.next(10_000);
                if (frame.message_id === "c3") {
                    assert.equal(frame.error_code, undefined, JSON.stringify(frame));
                    break;
                }
            }
            assert.equal(
                onOffOf(second.bridge.server, KITCHEN),
                true,
                "a re-exported accessory must publish the state Indigo just reported",
            );
        } finally {
            await second.close();
        }
    });

    it("publishes the spec's state for an accessory the store already knows, across a restart", async () => {
        // The same fault by the other route, and the one that hits every user
        // rather than only those who un-export: after a restart the restore
        // creates the endpoint with `states: {}` (correctly — nothing has been
        // read from Indigo yet), so the persisted value is what is live. The
        // plugin's attach then supplies the truth. That lands through
        // `update()` here, so this passes today and pins it.
        const storagePath = storage();
        const off = { ...KITCHEN_SPEC, states: { onOff: false } };
        const first = await boot(storagePath);
        try {
            await attach(first.client, "b0", [off]);
        } finally {
            await first.close();
        }

        const second = await boot(storagePath);
        try {
            await attach(second.client, "b1", [KITCHEN_SPEC]);
            assert.equal(onOffOf(second.bridge.server, KITCHEN), true);
        } finally {
            await second.close();
        }
    });
});

describe("issue #141: one unusable map entry costs only itself", () => {
    it("skips a key that is not ours and a role this build does not know", async () => {
        // ⊗ T3. The `indigoDeviceIdFrom`/`isRole`/`isSupportedRole` skip in
        // node.ts was tested only through its helpers: collapse the whole
        // condition to an undefined check and nothing failed. `indigo-1e3` is
        // the case the strict parse exists for — `Number()` would coerce it to
        // 1000 and invent a device id, which is a new accessory in every paired
        // ecosystem — and an unknown role is what a map written by a NEWER node
        // looks like.
        const storagePath = storage();
        const numbers = await seedTwoAccessories(storagePath);
        const handWritten: EndpointMapFile = {
            version: ENDPOINT_MAP_VERSION,
            endpoints: {
                [uniqueIdFor(KITCHEN)]: {
                    number: numbers[KITCHEN]!,
                    role: "onOffLight",
                    label: "Kitchen Lamp",
                },
                "indigo-1e3": { number: 900, role: "onOffLight", label: "Not Ours" },
                [uniqueIdFor(HALL)]: { number: 901, role: "teleporter", label: "From The Future" },
            },
        };
        writeFileSync(join(storagePath, ENDPOINT_MAP_FILE), JSON.stringify(handWritten));

        const session = await boot(storagePath);
        try {
            assert.deepEqual(
                session.bridge.getStatus().endpoints.map(endpoint => endpoint.indigoDeviceId),
                [KITCHEN],
                "the good entry restores and the two bad ones cost it nothing",
            );
            for (const uniqueId of ["indigo-1e3", uniqueIdFor(HALL)]) {
                assert.ok(
                    session.logged.some(
                        line =>
                            line.startsWith(`Endpoint map entry ${uniqueId} `) &&
                            line.includes("cannot be rebuilt by this bridge version"),
                    ),
                    `${uniqueId} must be skipped AND named: ${session.logged.join(" | ")}`,
                );
            }
        } finally {
            await session.close();
        }
    });

    it("restores the rest when one spec throws on its way into the Matter tree", async () => {
        // ⊗ T2. Deleting `restore()`'s per-spec try/catch survived every test,
        // and without it one corrupt entry aborts the whole restore — so the
        // bridge boots empty, which is the bug.
        //
        // The ORIGINAL fixture here was `indigo-0${KITCHEN}` / `indigo-${KITCHEN}`
        // — two different map keys that parse to the SAME device id, so
        // `restoreEndpoints()` (commit 1's temporary re-derivation of
        // `publishedAs` from the parsed device id, not the map key itself) built
        // BOTH specs with the identical `Endpoint.id`, and the second collided
        // inside matter.js. Since commit 3, `publishedAs` is the map's OWN key —
        // always unique, because a JS object cannot hold two entries under one
        // key — so that collision can no longer happen BY CONSTRUCTION: every
        // restored spec gets a distinct `Endpoint.id` for free. What can still
        // fail on its way into the Matter tree is an entry whose KEY is not a
        // legal one: `deviceId` makes it resolvable (a migrated or hand-edited
        // entry need not have a key `parsePublishedId` accepts) while the key
        // itself violates PR5 design F9's "no `.` in an `Endpoint.id`" —
        // exactly the kind of corrupted-but-resolvable entry `restore()`'s
        // per-spec try/catch exists to survive.
        const storagePath = storage();
        const numbers = await seedTwoAccessories(storagePath);
        const COLLIDER_DEVICE_ID = 902_000_000;
        const handWritten: EndpointMapFile = {
            version: ENDPOINT_MAP_VERSION,
            endpoints: {
                [uniqueIdFor(KITCHEN)]: {
                    number: numbers[KITCHEN]!,
                    role: "onOffLight",
                    label: "Kitchen Lamp",
                },
                "indigo-not.a.legal.id": {
                    number: 902,
                    role: "onOffLight",
                    label: "Collides",
                    deviceId: COLLIDER_DEVICE_ID,
                },
                [uniqueIdFor(LOUNGE)]: {
                    number: numbers[LOUNGE]!,
                    role: "dimmableLight",
                    label: "Lounge Lamp",
                },
            },
        };
        writeFileSync(join(storagePath, ENDPOINT_MAP_FILE), JSON.stringify(handWritten));

        const session = await boot(storagePath);
        try {
            assert.deepEqual(
                session.bridge.getStatus().endpoints.map(endpoint => endpoint.indigoDeviceId).sort(),
                [KITCHEN, LOUNGE].sort(),
                "serving two of three beats serving none",
            );
            assert.ok(
                session.logged.some(line => line.startsWith("Could not restore endpoint ")),
                `the failure must be named, not swallowed: ${session.logged.join(" | ")}`,
            );
            assert.ok(
                session.logged.some(line => line.startsWith("Restored 2 of 3 endpoint(s)")),
                "and counted honestly",
            );
        } finally {
            await session.close();
        }
    });
});

describe("issue #141: the version 1 endpoint map", () => {
    it("migrates in place — the numbers survive, and one attach makes it restorable", async () => {
        // ⊗ A v1 file is numbers-only, which is still the identity every paired
        // ecosystem is keyed on. Treating it as corrupt (or as a v2 file with
        // missing fields) would refuse to serve, or discard the one record that
        // cannot be re-derived. It restores nothing on this start — there is no
        // role or label to build from — and that is the honest answer.
        const storagePath = storage();
        const numbers = await seedTwoAccessories(storagePath);

        // Wind the file back to exactly what E5 wrote.
        const legacy: EndpointMapFileV1 = {
            version: 1,
            endpoints: {
                [uniqueIdFor(KITCHEN)]: numbers[KITCHEN]!,
                [uniqueIdFor(LOUNGE)]: numbers[LOUNGE]!,
            },
        };
        writeFileSync(join(storagePath, ENDPOINT_MAP_FILE), JSON.stringify(legacy));

        const second = await boot(storagePath);
        try {
            assert.equal(second.bridge.endpointMapRefusal(), undefined, "a v1 map is not a fault");
            assert.equal(second.bridge.getStatus().endpointCount, 0, "nothing to rebuild from yet");
            assert.deepEqual(second.bridge.getStatus().warnings, []);

            const { status } = await attach(second.client, "v1", BOTH);

            // The v1 numbers were kept as the baseline, so the attach agrees
            // with them: a migration that dropped them would report drift here.
            assert.deepEqual((status.result as { drift: unknown[] }).drift, []);
            assert.deepEqual(numbersOf(second.bridge), numbers);
        } finally {
            await second.close();
        }

        const migrated = readMap(storagePath);
        assert.equal(migrated.version, ENDPOINT_MAP_VERSION);
        assert.deepEqual(migrated.endpoints, {
            [uniqueIdFor(KITCHEN)]: {
                number: numbers[KITCHEN],
                role: "onOffLight",
                label: "Kitchen Lamp",
                deviceId: KITCHEN,
            },
            [uniqueIdFor(LOUNGE)]: {
                number: numbers[LOUNGE],
                role: "dimmableLight",
                label: "Lounge Lamp",
                deviceId: LOUNGE,
            },
        });

        // …and the start after that one restores, which is the whole point of
        // migrating rather than discarding.
        const third = await boot(storagePath);
        try {
            assert.equal(third.bridge.getStatus().endpointCount, 2);
            assert.deepEqual(numbersOf(third.bridge), numbers);
        } finally {
            await third.close();
        }
    });
});

describe("issue #141: a refusing node restores nothing", () => {
    it("skips the restore entirely when the identity file is unusable", async () => {
        // ⊗ The refusal exists because a node that cannot trust its own records
        // must not create accessories: doing so under an identity nobody has
        // seen duplicates every one of them in every paired ecosystem. The
        // restore is a creation path like any other and has to obey it — and
        // this one is decided before the stack starts, so nothing is ever built.
        const storagePath = storage();
        await seedTwoAccessories(storagePath);

        const watch = watchGoingOnline();
        let session: Session | undefined;
        try {
            session = await boot(storagePath, { refusal: RefuseReason.identityUnreadable });

            assert.equal(session.bridge.endpointMapRefusal(), RefuseReason.identityUnreadable);
            assert.deepEqual(watch.snapshots.at(-1)?.atStart, [], "nothing was ever built");
            assert.equal(session.bridge.getStatus().endpointCount, 0);
            assert.ok(
                session.logged.some(line => line.startsWith("Not restoring any endpoints from the map")),
                "and it says why",
            );
        } finally {
            watch.restore();
            await session?.close();
        }
    });

    it("withdraws the restored set when the fabric-storage-lost refusal lands after start", async () => {
        // That refusal needs the fabric table, which cannot be read before the
        // stack is up — and the restore has to happen before it or there is no
        // restore at all. So it is taken back: by definition this node has NO
        // fabrics, so nothing was ever attached to see it, and the invariant
        // ("nothing is created while refusing") holds where it matters.
        const storagePath = storage();
        await seedTwoAccessories(storagePath);

        const session = await boot(storagePath, { commissionedAt: "2026-08-01T00:00:00.000Z" });
        try {
            assert.equal(session.bridge.endpointMapRefusal(), RefuseReason.fabricStorageLost);
            assert.equal(session.bridge.getStatus().endpointCount, 0);
            assert.deepEqual(children(session.bridge.server), []);
            assert.ok(
                session.logged.some(line => line.startsWith("Withdrawing the 2 endpoint(s) restored")),
                "and it says so rather than leaving the user to wonder",
            );
        } finally {
            await session.close();
        }
    });
});

describe("issue #222: the aggregator is pinned at endpoint 1", () => {
    it("takes endpoint number 1, because it is added to the ServerNode before any child", async () => {
        // ⊗ Alexa requires the bridge's aggregator at endpoint 1 (node.ts's
        // `start()` doc comment). Nothing pinned that ordering decision until
        // now — a future edit that adds another endpoint to the ServerNode
        // before the aggregator would silently break Alexa discovery with no
        // test catching it.
        const storagePath = storage();
        const session = await boot(storagePath);
        try {
            const aggregator = session.bridge.server.parts.find(part => part.id === "aggregator");
            assert.ok(aggregator !== undefined, "the aggregator must be a direct child of the root node");
            assert.equal(aggregator.number, 1);
        } finally {
            await session.close();
        }
    });
});

describe("issue #222: the endpoint-count advisory, softer than the 100 warning", () => {
    /** `count` freshly-specced onOffLight accessories, distinct from every other suite's ids. */
    function manySpecs(count: number): unknown[] {
        return Array.from({ length: count }, (_, i) => ({
            indigoDeviceId: 250000000 + i,
            role: "onOffLight",
            label: `Advisory ${i}`,
            reachable: true,
            states: { onOff: false },
            options: {},
        }));
    }

    it("stays quiet at exactly the advisory threshold — only PAST it counts", async () => {
        const storagePath = storage();
        const session = await boot(storagePath);
        try {
            await attach(session.client, "adv0", manySpecs(ENDPOINT_COUNT_ADVISORY));
            assert.ok(
                !session.logged.some(line => line.includes(`exceeds ${ENDPOINT_COUNT_ADVISORY}`)),
                "50 itself must not trip the advisory",
            );
        } finally {
            await session.close();
        }
    });

    it("logs an advisory once past 50, without also tripping the 100 warning", async () => {
        const storagePath = storage();
        const session = await boot(storagePath);
        try {
            await attach(session.client, "adv1", manySpecs(ENDPOINT_COUNT_ADVISORY + 1));
            assert.ok(
                session.logged.some(
                    line => line.startsWith(`${ENDPOINT_COUNT_ADVISORY + 1} exported endpoints exceeds`) &&
                        line.includes("community-reported"),
                ),
                "the advisory must fire once past 50, phrased as community-reported not a verdict",
            );
            assert.ok(
                !session.logged.some(line => line.includes("bite before memory does")),
                "the harder 100 warning's own wording must not ALSO fire",
            );
        } finally {
            await session.close();
        }
    });

    it("keeps the existing 100 warning, reworded to no longer call itself an advisory", async () => {
        const storagePath = storage();
        const session = await boot(storagePath);
        try {
            await attach(session.client, "adv2", manySpecs(ENDPOINT_COUNT_WARNING + 1));
            assert.ok(
                session.logged.some(
                    line => line.startsWith(`${ENDPOINT_COUNT_WARNING + 1} exported endpoints exceeds ` +
                        `${ENDPOINT_COUNT_WARNING}`) && line.includes("bite before memory does"),
                ),
                "the 100 warning must still fire",
            );
            assert.ok(
                !session.logged.some(line => line.includes("advisory")),
                "review fix: the harder warning's OWN wording must not call itself an advisory " +
                    "now that 50 has a real advisory of its own",
            );
            assert.ok(
                !session.logged.some(line => line.includes("community-reported")),
                "the softer 50 advisory must not ALSO fire once past 100",
            );
        } finally {
            await session.close();
        }
    });

    it("stays at the advisory tier at exactly 100 — only PAST it trips the harder warning", async () => {
        // Pins the `>` (not `>=`) comparison on ENDPOINT_COUNT_WARNING.
        const storagePath = storage();
        const session = await boot(storagePath);
        try {
            await attach(session.client, "adv3", manySpecs(ENDPOINT_COUNT_WARNING));
            assert.ok(
                session.logged.some(line => line.includes("community-reported")),
                "100 itself is still only the advisory tier",
            );
            assert.ok(
                !session.logged.some(line => line.includes("bite before memory does")),
                "100 itself must not trip the harder warning",
            );
        } finally {
            await session.close();
        }
    });

    it("crosses the advisory via one-at-a-time upsertEndpoint, not only a full reconcile", async () => {
        // #222 review: warnOnEndpointCount() used to live only in `reconcile`, so
        // growing the export list one device at a time via `upsert_endpoint` crossed
        // the threshold with no message until the next full reconcile happened.
        const storagePath = storage();
        const session = await boot(storagePath);
        try {
            await attach(session.client, "up0", manySpecs(ENDPOINT_COUNT_ADVISORY));
            session.logged.length = 0;
            await upsertOne(session.client, "up1", 260000000);
            assert.ok(
                session.logged.some(
                    line => line.startsWith(`${ENDPOINT_COUNT_ADVISORY + 1} exported endpoints exceeds`),
                ),
                "the advisory must fire from upsertEndpoint, not wait for the next reconcile",
            );
        } finally {
            await session.close();
        }
    });

    it("crosses the 100 warning via upsertEndpoint too", async () => {
        const storagePath = storage();
        const session = await boot(storagePath);
        try {
            await attach(session.client, "up2", manySpecs(ENDPOINT_COUNT_WARNING));
            session.logged.length = 0;
            await upsertOne(session.client, "up3", 270000000);
            assert.ok(
                session.logged.some(
                    line => line.startsWith(`${ENDPOINT_COUNT_WARNING + 1} exported endpoints exceeds`) &&
                        line.includes("bite before memory does"),
                ),
                "the harder warning must fire from upsertEndpoint too",
            );
        } finally {
            await session.close();
        }
    });

    it("does not re-log a standing count on every subsequent upsert", async () => {
        const storagePath = storage();
        const session = await boot(storagePath);
        try {
            await attach(session.client, "up4", manySpecs(ENDPOINT_COUNT_ADVISORY + 1)); // fires once
            session.logged.length = 0;
            await upsertOne(session.client, "up5", 280000000);
            await upsertOne(session.client, "up6", 280000001);
            assert.ok(
                !session.logged.some(line => line.includes("exported endpoints exceeds")),
                "a standing count above an already-logged tier must not re-log on every upsert",
            );
        } finally {
            await session.close();
        }
    });

    it("logs the harder tier after the softer one already fired, on the SAME session", async () => {
        const storagePath = storage();
        const session = await boot(storagePath);
        try {
            await attach(session.client, "up7", manySpecs(ENDPOINT_COUNT_ADVISORY + 1)); // tier 1 fires
            assert.ok(session.logged.some(line => line.includes("community-reported")));
            await attach(session.client, "up8", manySpecs(ENDPOINT_COUNT_WARNING + 1)); // now tier 2
            assert.ok(
                session.logged.some(
                    line => line.startsWith(`${ENDPOINT_COUNT_WARNING + 1} exported endpoints exceeds`) &&
                        line.includes("bite before memory does"),
                ),
                "each tier is reported once, not the pair as a single unit",
            );
        } finally {
            await session.close();
        }
    });
});

describe("issue #220: a battery survives a restart", () => {
    it("rebuilds the endpoint with PowerSource BEFORE the plugin attaches", async () => {
        // ⊗ node.ts's `restoreEndpoints` reads `entry.battery` off the map —
        // the one line that stops a battery accessory losing PowerSource on
        // every restart. This restore path never goes through
        // `attach`/`upsert_endpoint`, so `battery` is never asked for
        // elsewhere; without that line the endpoint would rebuild bare, and
        // PowerSource — a cluster that can only be declared at construction —
        // would never come back without a remove/re-add the user has no way
        // to trigger. `boot()` here does NOT attach, so this pins the state
        // strictly before the plugin has said anything.
        const storagePath = storage();
        const numbers = await seedTwoAccessories(storagePath);
        const handWritten: EndpointMapFile = {
            version: ENDPOINT_MAP_VERSION,
            endpoints: {
                [uniqueIdFor(KITCHEN)]: {
                    number: numbers[KITCHEN]!,
                    role: "onOffLight",
                    label: "Kitchen Lamp",
                    battery: true,
                },
                [uniqueIdFor(LOUNGE)]: {
                    number: numbers[LOUNGE]!,
                    role: "dimmableLight",
                    label: "Lounge Lamp",
                },
            },
        };
        writeFileSync(join(storagePath, ENDPOINT_MAP_FILE), JSON.stringify(handWritten));

        const session = await boot(storagePath);
        try {
            const kitchen = childOf(session.bridge.server, KITCHEN);
            assert.ok(kitchen !== undefined, "the battery entry must restore at all");
            const kitchenServers = (kitchen!.stateOf("descriptor") as { serverList: unknown[] }).serverList;
            assert.ok(
                kitchenServers.map(Number).includes(47),
                `serverList ${JSON.stringify(kitchenServers)} missing PowerSource (47) on restore`,
            );

            const lounge = childOf(session.bridge.server, LOUNGE);
            const loungeServers = (lounge!.stateOf("descriptor") as { serverList: unknown[] }).serverList;
            assert.ok(
                !loungeServers.map(Number).includes(47),
                "a non-battery entry must not gain PowerSource",
            );
        } finally {
            await session.close();
        }
    });
});

describe("issue #380: an alarm published by 0.19.0 gains its wired PowerSource on restore", () => {
    // Written by bridge 0.19.0 (see the README beside it): a MAINS coAlarm published with no PowerSource, and a
    // BATTERY smokeAlarm. Booted on a copy, through the real `node.ts` restore path, before any attach.
    const FIXTURE = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "test", "fixtures", "bridge-0.19.0-storage");
    const MAINS = 333;
    const BATTERY = 444;

    function copyFixture(): string {
        const storagePath = storage();
        cpSync(FIXTURE, storagePath, { recursive: true });
        rmSync(join(storagePath, "README.md"));
        rmSync(join(storagePath, "generate.mjs"));
        return storagePath;
    }
    const version = (endpoint: Endpoint): number =>
        (endpoint.stateOf("bridgedDeviceBasicInformation") as { configurationVersion: number }).configurationVersion;
    const rootVersion = (server: ServerNode): number =>
        (server.state.basicInformation as { configurationVersion: number }).configurationVersion;
    const violations = (server: ServerNode, endpoint: Endpoint): string[] =>
        [...server.env.get(DeviceTypeConformanceService).validate(endpoint, { refuse: false }).values()]
            .flat()
            .map(violation => `${violation.requirement}: ${violation.detail}`);

    it("the fixture really is the 0.19.0 shape: no marker on either alarm, battery recorded on one", () => {
        const map = readMap(FIXTURE);
        assert.equal(map.endpoints[uniqueIdFor(MAINS)]!.powerSource, undefined);
        assert.equal(map.endpoints[uniqueIdFor(MAINS)]!.battery, undefined);
        assert.equal(map.endpoints[uniqueIdFor(BATTERY)]!.battery, true);
    });

    it("keeps the numbers, adds 47/0x0011 with a correct endpointList, bumps once, records the marker; a second restart bumps nothing", async () => {
        const storagePath = copyFixture();
        const written = readMap(storagePath);
        const first = await boot(storagePath);
        let afterFirst: { mains: number; battery: number; root: number };
        try {
            const mains = childOf(first.bridge.server, MAINS);
            const battery = childOf(first.bridge.server, BATTERY);
            assert.ok(mains !== undefined && battery !== undefined, "both alarms restored before any attach");
            assert.equal(Number(mains.number), written.endpoints[uniqueIdFor(MAINS)]!.number);
            assert.equal(Number(battery.number), written.endpoints[uniqueIdFor(BATTERY)]!.number);

            const descriptor = mains.stateOf("descriptor") as {
                serverList: unknown[];
                deviceTypeList: Array<{ deviceType: unknown }>;
            };
            assert.ok(descriptor.serverList.map(Number).includes(47));
            assert.ok(descriptor.deviceTypeList.some(dt => Number(dt.deviceType) === 17));
            const power = mains.stateOf("powerSource") as { endpointList: unknown[]; status: number };
            assert.deepEqual(power.endpointList.map(Number), [Number(mains.number)], "the wired source powers THIS endpoint");
            assert.equal(power.status, 1);
            assert.deepEqual(violations(first.bridge.server, mains), []);

            const batteryPower = battery.stateOf("powerSource") as Record<string, unknown>;
            assert.equal(batteryPower.description, "Battery power");
            assert.deepEqual(violations(first.bridge.server, battery), []);

            // Bumped exactly once, on the alarm that CHANGED shape and nowhere else.
            assert.equal(version(mains), 2, "the mains alarm's own ConfigurationVersion moves once (1 -> 2)");
            assert.equal(version(battery), 1, "the battery alarm did not change shape");
            assert.equal(rootVersion(first.bridge.server), 3, "matter.js moves the root with it (2 -> 3), once");
            afterFirst = { mains: version(mains), battery: version(battery), root: rootVersion(first.bridge.server) };

            assert.equal(readMap(storagePath).endpoints[uniqueIdFor(MAINS)]!.powerSource, "wired", "marker written");
            assert.equal(readMap(storagePath).endpoints[uniqueIdFor(BATTERY)]!.powerSource, undefined);
        } finally {
            await first.close();
        }

        const second = await boot(storagePath);
        try {
            const mains = childOf(second.bridge.server, MAINS)!;
            assert.equal(version(mains), afterFirst.mains, "a second restart must not bump again");
            assert.equal(version(childOf(second.bridge.server, BATTERY)!), afterFirst.battery);
            assert.equal(rootVersion(second.bridge.server), afterFirst.root);
            assert.equal(Number(mains.number), written.endpoints[uniqueIdFor(MAINS)]!.number);
            assert.deepEqual(
                (mains.stateOf("powerSource") as { endpointList: unknown[] }).endpointList.map(Number),
                [Number(mains.number)],
                "endpointList is set on every restore, not only the upgrading one",
            );
        } finally {
            await second.close();
        }
    });

    it("a FAILED bump keeps the alarm up and working, writes NO marker, says so, and the next start retries", async () => {
        const storagePath = copyFixture();
        const bump = mock.method(BridgedDeviceBasicInformationServer.prototype, "increaseConfigurationVersion", () => {
            throw new Error("injected bump failure");
        });
        const first = await boot(storagePath);
        try {
            const mains = childOf(first.bridge.server, MAINS);
            assert.ok(mains !== undefined, "a failed bump must not take the alarm out of PartsList");
            assert.ok((mains.stateOf("descriptor") as { serverList: unknown[] }).serverList.map(Number).includes(47));
            assert.equal(version(mains), 1, "nothing was bumped");
            assert.equal(readMap(storagePath).endpoints[uniqueIdFor(MAINS)]!.powerSource, undefined, "NO marker");
            const lines = first.logged.join("\n");
            assert.match(lines, /Could not bump ConfigurationVersion for endpoint 333/);
            assert.match(lines, /0 of 1 smoke\/CO alarm\(s\).*1 could not be bumped.*old cluster list.*retried at the next start/s);
            // A later drift check (any attach) must not smuggle the marker in either.
            const { status } = await attach(first.client, "f380", [
                { indigoDeviceId: MAINS, role: "coAlarm", label: "Fixture CO Alarm", reachable: true, states: { co: false }, options: {}, battery: false },
            ]);
            assert.equal(status.error_code, undefined, JSON.stringify(status));
            assert.equal(readMap(storagePath).endpoints[uniqueIdFor(MAINS)]!.powerSource, undefined, "still NO marker after an attach");
        } finally {
            await first.close();
            bump.mock.restore();
        }

        const second = await boot(storagePath);
        try {
            const mains = childOf(second.bridge.server, MAINS)!;
            assert.equal(version(mains), 2, "the retry bumps");
            assert.equal(readMap(storagePath).endpoints[uniqueIdFor(MAINS)]!.powerSource, "wired", "and now records it");
            assert.match(second.logged.join("\n"), /1 of 1 smoke\/CO alarm\(s\)/);
        } finally {
            await second.close();
        }
    });

    it("an attach after the upgrade is an update of the same endpoints (no recreate, no further bump)", async () => {
        const storagePath = copyFixture();
        const session = await boot(storagePath);
        try {
            const before = numbersOf(session.bridge);
            const mainsVersion = version(childOf(session.bridge.server, MAINS)!);
            const { status } = await attach(session.client, "a380", [
                { indigoDeviceId: MAINS, role: "coAlarm", label: "Fixture CO Alarm", reachable: true, states: { co: false }, options: {}, battery: false },
                { indigoDeviceId: BATTERY, role: "smokeAlarm", label: "Fixture Smoke Alarm", reachable: true, states: { smoke: false, batteryLevel: 80 }, options: {}, battery: true },
            ]);
            assert.equal(status.error_code, undefined, JSON.stringify(status));
            assert.deepEqual(numbersOf(session.bridge), before);
            assert.equal(version(childOf(session.bridge.server, MAINS)!), mainsVersion);
            assert.ok(!session.logged.some(line => /Recreating/.test(line)), session.logged.join("\n"));
        } finally {
            await session.close();
        }
    });

    it("a NEWLY created mains alarm gets the marker at once and is never bumped by a later restart", async () => {
        const storagePath = storage();
        const first = await boot(storagePath);
        let after: number;
        try {
            const { status } = await attach(first.client, "n380", [
                { indigoDeviceId: MAINS, role: "coAlarm", label: "New CO Alarm", reachable: true, states: { co: false }, options: {}, battery: false },
            ]);
            assert.equal(status.error_code, undefined, JSON.stringify(status));
            const alarm = childOf(first.bridge.server, MAINS)!;
            assert.equal(readMap(storagePath).endpoints[uniqueIdFor(MAINS)]!.powerSource, "wired");
            assert.deepEqual(
                (alarm.stateOf("powerSource") as { endpointList: unknown[] }).endpointList.map(Number),
                [Number(alarm.number)],
            );
            assert.equal(version(alarm), 1, "creation bumps the root (the set changed), not the new accessory's own");
            after = rootVersion(first.bridge.server);
        } finally {
            await first.close();
        }
        const second = await boot(storagePath);
        try {
            assert.equal(version(childOf(second.bridge.server, MAINS)!), 1);
            assert.equal(rootVersion(second.bridge.server), after, "a marked alarm restores with no bump at all");
        } finally {
            await second.close();
        }
    });
});

describe("issue #274 at node level: remove_endpoint destroys, so a later upsert is a fresh add", () => {
    it("a device confirmed gone and later re-created gets the SAME matter.js number back, with no memory of the old owner", async () => {
        // Once `remove_endpoint` destroys rather than orphans, a plugin-side
        // deletion followed by a later re-export under the same identity (a
        // different device claiming the same `publishedAs` by name) is
        // simply a fresh ADD to this file's own witness — there is no
        // previous record left to compare against, so no "driven by device
        // X, replacing device Y" notice fires. What still holds is the
        // number itself: matter.js's OWN persisted allocation for that
        // `Endpoint.id` is untouched by us destroying our own witness of it
        // (see `EndpointMapStore.destroy`'s own docstring).
        const storagePath = storage();
        const session = await boot(storagePath);
        try {
            await attach(session.client, "a0", [KITCHEN_SPEC]);
            const numberBefore = numbersOf(session.bridge)[KITCHEN];

            session.client.send({
                message_id: "r0",
                command: "remove_endpoint",
                args: { indigoDeviceId: KITCHEN },
            });
            for (;;) {
                const frame = await session.client.next(10_000);
                if (frame.message_id === "r0") {
                    assert.equal(frame.error_code, undefined, JSON.stringify(frame));
                    break;
                }
            }
            assert.equal(readMap(storagePath).endpoints[uniqueIdFor(KITCHEN)], undefined,
                "destroyed outright — nothing left in the witness map");
            session.logged.length = 0;

            const REPLACEMENT_DEVICE_ID = 700_000_001;
            session.client.send({
                message_id: "u0",
                command: "upsert_endpoint",
                args: {
                    endpoint: {
                        indigoDeviceId: REPLACEMENT_DEVICE_ID,
                        publishedAs: uniqueIdFor(KITCHEN),
                        role: "onOffLight",
                        label: "Kitchen Lamp (new)",
                        reachable: true,
                        states: { onOff: false },
                        options: {},
                    },
                },
            });
            let upsertFrame: Record<string, unknown> | undefined;
            for (;;) {
                const frame = await session.client.next(10_000);
                if (frame.message_id === "u0") {
                    upsertFrame = frame;
                    break;
                }
            }
            assert.equal(upsertFrame?.error_code, undefined, JSON.stringify(upsertFrame));
            assert.equal(
                (upsertFrame?.result as { endpointNumber: number } | undefined)?.endpointNumber,
                numberBefore,
                "the SAME Endpoint.id gets the SAME matter.js number back regardless of our own witness",
            );

            assert.deepEqual(
                session.bridge.getStatus().endpoints.map(endpoint => endpoint.indigoDeviceId),
                [REPLACEMENT_DEVICE_ID],
            );
            const map = readMap(storagePath);
            assert.equal(map.endpoints[uniqueIdFor(KITCHEN)]?.deviceId, REPLACEMENT_DEVICE_ID);
            assert.equal(map.endpoints[uniqueIdFor(KITCHEN)]?.orphaned, undefined, "never orphaned — a fresh add");
        } finally {
            await session.close();
        }
    });

    it("does not pair an unrelated upsert against a stale removal of a DIFFERENT device", async () => {
        // `#lastRemoved` is only ever populated by a SOFT (reconcile) removal
        // — `remove_endpoint`'s hard destroy never touches it — but the
        // guard is keyed per device id regardless: removing KITCHEN must
        // never taint a plain, unrelated create for some other, brand-new
        // device.
        const storagePath = storage();
        const session = await boot(storagePath);
        try {
            await attach(session.client, "a0", [KITCHEN_SPEC]);

            session.client.send({
                message_id: "r0",
                command: "remove_endpoint",
                args: { indigoDeviceId: KITCHEN },
            });
            for (;;) {
                const frame = await session.client.next(10_000);
                if (frame.message_id === "r0") break;
            }

            const UNRELATED_DEVICE_ID = 700_000_003;
            await upsertOne(session.client, "u0", UNRELATED_DEVICE_ID);

            assert.equal(readMap(storagePath).endpoints[uniqueIdFor(UNRELATED_DEVICE_ID)]?.supersededBy, undefined);
            assert.equal(
                readMap(storagePath).endpoints[uniqueIdFor(KITCHEN)],
                undefined,
                "KITCHEN's own removal destroyed the entry outright — nothing left to pair with",
            );
        } finally {
            await session.close();
        }
    });
});

async function setStateFor(
    client: TestClient,
    messageId: string,
    indigoDeviceId: number,
    states: Record<string, unknown>,
): Promise<void> {
    client.send({ message_id: messageId, command: "set_state", args: { indigoDeviceId, states } });
    for (;;) {
        const frame = await client.next(10_000);
        if (frame.message_id === messageId) {
            assert.equal(frame.error_code, undefined, JSON.stringify(frame));
            return;
        }
    }
}

describe("issue #355: un-export, restart, re-export", () => {
    it("the states sent with the re-export win over what matter.js persisted for that id", async () => {
        // ADR-0016 deletes the removed endpoint's map record, so the next boot
        // restores nothing for it — but `closeOne` only `close()`s the
        // endpoint, so matter.js still holds its persisted attributes. The
        // re-export is then a CREATE (not the update branch a restored
        // endpoint takes), and before #355 `create()` never applied
        // `spec.states`: the accessory came back with the OLD onOff.
        const storagePath = storage();

        const first = await boot(storagePath);
        try {
            await attach(first.client, "a1", [LOUNGE_SPEC]);
            first.client.send({
                message_id: "s1",
                command: "set_state",
                args: { indigoDeviceId: LOUNGE, states: { onOff: false, level: 20 } },
            });
            for (;;) {
                const frame = await first.client.next(10_000);
                if (frame.message_id === "s1") {
                    assert.equal(frame.error_code, undefined, JSON.stringify(frame));
                    break;
                }
            }
            assert.equal(onOffOf(first.bridge.server, LOUNGE), false, "fixture setup: persisted state is off");
            assert.notEqual(
                currentLevelOf(first.bridge.server, LOUNGE),
                152,
                "fixture setup: the persisted level (20%) differs from the one the re-export carries (60%)",
            );
            await removeOne(first.client, "r1", LOUNGE);
        } finally {
            await first.close();
        }

        const second = await boot(storagePath);
        try {
            assert.equal(
                childOf(second.bridge.server, LOUNGE),
                undefined,
                "the un-exported device is not restored (ADR-0016)",
            );
            const { events } = await attach(second.client, "a2", [LOUNGE_SPEC]);
            assert.equal(
                onOffOf(second.bridge.server, LOUNGE),
                true,
                "#355: the re-exported accessory must show the state it was exported with, not the persisted one",
            );
            assert.equal(currentLevelOf(second.bridge.server, LOUNGE), 152, "level 60% from the export");
            assert.deepEqual(
                events.filter(frame => frame.event === "command"),
                [],
                "applying initial states must not emit command events to the plugin",
            );
        } finally {
            await second.close();
        }
    });

    it("a re-export's colour temperature wins over a different persisted one", async () => {
        const CT_SPEC = {
            indigoDeviceId: HALL,
            role: "colorTemperatureLight",
            label: "Hall Strip",
            reachable: true,
            states: { onOff: true, level: 60, colorTempMireds: 320 },
            options: {},
        };
        const mireds = (server: ServerNode): unknown =>
            (childOf(server, HALL)?.stateOf("colorControl") as { colorTemperatureMireds?: number } | undefined)
                ?.colorTemperatureMireds;
        const storagePath = storage();
        const first = await boot(storagePath);
        try {
            await attach(first.client, "a1", [CT_SPEC]);
            await setStateFor(first.client, "s1", HALL, { colorTempMireds: 200 });
            assert.equal(mireds(first.bridge.server), 200, "fixture setup: the persisted colour temperature is 200");
            await removeOne(first.client, "r1", HALL);
        } finally {
            await first.close();
        }
        const second = await boot(storagePath);
        try {
            const { events } = await attach(second.client, "a2", [CT_SPEC]);
            assert.equal(mireds(second.bridge.server), 320, "the export's colour temperature, not the persisted one");
            assert.deepEqual(events.filter(frame => frame.event === "command"), []);
        } finally {
            await second.close();
        }
    });
});

describe("issue #203: a countdown lost across a real node restart", () => {
    const REASON_OFF = { indigoDeviceId: KITCHEN, command: "onOff", args: { value: false, reason: "countdown_lost_on_restart" } };
    const commandsIn = (frames: Record<string, unknown>[]): unknown[] =>
        frames.filter(frame => frame.event === "command").map(frame => frame.data);

    async function setStateOne(client: TestClient, messageId: string, states: Record<string, unknown>): Promise<void> {
        client.send({
            message_id: messageId,
            command: "set_state",
            args: { indigoDeviceId: KITCHEN, states },
        });
        for (;;) {
            const frame = await client.next(10_000);
            if (frame.message_id === messageId) {
                assert.equal(frame.error_code, undefined, JSON.stringify(frame));
                return;
            }
        }
    }

    /** Frames that arrive within `ms` of now — "nothing more came" is only meaningful with a wait. */
    async function framesWithin(client: TestClient, ms: number): Promise<Record<string, unknown>[]> {
        const frames: Record<string, unknown>[] = [];
        const until = Date.now() + ms;
        while (Date.now() < until) {
            try {
                frames.push(await client.next(Math.max(until - Date.now(), 1)));
            } catch {
                break;
            }
        }
        return frames;
    }

    /** Export the kitchen lamp ON (persisted), start an ecosystem countdown, then stop the node. */
    async function restartMidCountdown(storagePath: string): Promise<void> {
        const first = await boot(storagePath);
        try {
            await attach(first.client, "a1", [{ ...KITCHEN_SPEC, states: { onOff: false } }]);
            await setStateOne(first.client, "s1", { onOff: true });
            const kitchen = childOf(first.bridge.server, KITCHEN);
            assert.ok(kitchen !== undefined);
            await kitchen.act(agent =>
                agent.get(OnOffLighting).onWithTimedOff({
                    onOffControl: { acceptOnlyWhenOn: false },
                    onTime: 30,
                    offWaitTime: 0,
                }),
            );
            assert.ok(
                readCountdowns(storagePath)[uniqueIdFor(KITCHEN)] !== undefined,
                "the countdown must be recorded on disk",
            );
        } finally {
            await first.close();
        }
    }

    /** Move the recorded deadline, or drop it, so the restart's clock position is not at the mercy of boot time. */
    function setDeadline(storagePath: string, deadline: number | undefined): void {
        const countdowns = readCountdowns(storagePath);
        if (deadline === undefined) {
            delete countdowns[uniqueIdFor(KITCHEN)];
        } else {
            countdowns[uniqueIdFor(KITCHEN)] = deadline;
        }
        writeFileSync(join(storagePath, COUNTDOWNS_FILE), JSON.stringify({ version: 1, countdowns }));
    }

    it("sends the off only AFTER the attach response, once, with its reason; a confirmed off ends it for good", async () => {
        const storagePath = storage();
        await restartMidCountdown(storagePath);
        setDeadline(storagePath, Date.now() - 1000);

        const second = await boot(storagePath);
        try {
            assert.ok(childOf(second.bridge.server, KITCHEN) !== undefined, "restored from the map before attach");
            const { status, events } = await attach(second.client, "a2", [{ ...KITCHEN_SPEC, states: { onOff: true } }]);
            assert.equal(status.error_code, undefined, JSON.stringify(status));
            assert.deepEqual(events, [], "NOTHING may precede the attach response — the plugin is not attached yet");
            const after = await framesWithin(second.client, 1500);
            assert.deepEqual(commandsIn(after), [REASON_OFF], "exactly one off, after the response, with its reason");
            assert.equal(after.length, 1);

            // Never confirmed: the next attach on the same node sends it again.
            const again = await attach(second.client, "a2b", [{ ...KITCHEN_SPEC, states: { onOff: true } }]);
            assert.deepEqual(again.events, []);
            assert.deepEqual(commandsIn(await framesWithin(second.client, 1000)), [REASON_OFF], "retried");

            // The plugin's confirmation of the off it performed.
            await setStateOne(second.client, "s2", { onOff: false });
            const confirmed = await attach(second.client, "a2c", [{ ...KITCHEN_SPEC, states: { onOff: false } }]);
            assert.deepEqual(confirmed.events, []);
            assert.deepEqual(await framesWithin(second.client, 500), [], "confirmed: nothing more");
        } finally {
            await second.close();
        }

        const third = await boot(storagePath);
        try {
            const { events } = await attach(third.client, "a3", [{ ...KITCHEN_SPEC, states: { onOff: false } }]);
            assert.deepEqual(events, []);
            assert.deepEqual(await framesWithin(third.client, 500), [], "nothing left to recover on the next restart");
        } finally {
            await third.close();
        }
    });

    it("a plugin-only reattach while a countdown is genuinely running sends nothing; the countdown's own expiry then sends one off, without a reason", async () => {
        const session = await boot(storage());
        try {
            await attach(session.client, "a1", [{ ...KITCHEN_SPEC, states: { onOff: true } }]);
            const kitchen = childOf(session.bridge.server, KITCHEN);
            assert.ok(kitchen !== undefined);
            await kitchen.act(agent =>
                agent.get(OnOffLighting).onWithTimedOff({
                    onOffControl: { acceptOnlyWhenOn: false },
                    onTime: 20,
                    offWaitTime: 0,
                }),
            );
            // The countdown's own ON frame, drained so it cannot land in the second attach.
            const on = await session.client.next(5_000);
            assert.deepEqual(on.data, { indigoDeviceId: KITCHEN, command: "onOff", args: { value: true } });
            const { events } = await attach(session.client, "a2", [{ ...KITCHEN_SPEC, states: { onOff: true } }]);
            assert.deepEqual(commandsIn(events), [], "a reattach must not end a live countdown");
            const frame = await session.client.next(5_000);
            assert.deepEqual(frame.data, { indigoDeviceId: KITCHEN, command: "onOff", args: { value: false } });
            assert.deepEqual(commandsIn(await framesWithin(session.client, 500)), [], "exactly one");
        } finally {
            await session.close();
        }
    });

    it("countdown activity never touches endpoint-map.json — it is the identity witness, the markers have their own file", async () => {
        const storagePath = storage();
        const session = await boot(storagePath);
        const proto = EndpointMapStore.prototype as unknown as { persist: (...args: unknown[]) => boolean };
        const originalPersist = proto.persist;
        try {
            await attach(session.client, "a1", [{ ...KITCHEN_SPEC, states: { onOff: true } }]);
            const before = readFileSync(join(storagePath, ENDPOINT_MAP_FILE));
            let persists = 0;
            proto.persist = function (): boolean {
                persists += 1;
                throw new Error("the endpoint map must not be rewritten for a countdown");
            };
            const kitchen = childOf(session.bridge.server, KITCHEN);
            assert.ok(kitchen !== undefined);
            await kitchen.act(agent =>
                agent.get(OnOffLighting).onWithTimedOff({ onOffControl: { acceptOnlyWhenOn: false }, onTime: 600, offWaitTime: 0 }),
            );
            assert.ok(readCountdowns(storagePath)[uniqueIdFor(KITCHEN)] !== undefined, "start wrote a marker");
            await setStateOne(session.client, "s1", { onOff: false });
            assert.equal(readCountdowns(storagePath)[uniqueIdFor(KITCHEN)], undefined, "the off cleared it");
            assert.equal(persists, 0);
            assert.ok(readFileSync(join(storagePath, ENDPOINT_MAP_FILE)).equals(before), "byte for byte");
        } finally {
            proto.persist = originalPersist;
            await session.close();
        }
    });

    it("a marker for an endpoint the map no longer knows is pruned at boot", async () => {
        const storagePath = storage();
        await restartMidCountdown(storagePath);
        writeFileSync(
            join(storagePath, COUNTDOWNS_FILE),
            JSON.stringify({ version: 1, countdowns: { ...readCountdowns(storagePath), "indigo-999": Date.now() } }),
        );
        const session = await boot(storagePath);
        try {
            const kept = readCountdowns(storagePath);
            assert.equal(kept["indigo-999"], undefined);
            assert.ok(kept[uniqueIdFor(KITCHEN)] !== undefined, "the live endpoint's marker stays");
        } finally {
            await session.close();
        }
    });

    it("an unreadable endpoint map does not wipe the markers at boot (pruning against an empty map would)", async () => {
        const storagePath = storage();
        await restartMidCountdown(storagePath);
        writeFileSync(join(storagePath, ENDPOINT_MAP_FILE), "{ not json");
        const session = await boot(storagePath);
        try {
            assert.ok(
                readCountdowns(storagePath)[uniqueIdFor(KITCHEN)] !== undefined,
                "a map that could not be read says nothing about which endpoints exist",
            );
        } finally {
            await session.close();
        }
    });

    it("an attach that says the device is off sends nothing", async () => {
        const storagePath = storage();
        await restartMidCountdown(storagePath);
        setDeadline(storagePath, Date.now() - 1000);

        const second = await boot(storagePath);
        try {
            const { events } = await attach(second.client, "a2", [{ ...KITCHEN_SPEC, states: { onOff: false } }]);
            assert.deepEqual(events, []);
            assert.deepEqual(await framesWithin(second.client, 800), []);
            const kitchen = childOf(second.bridge.server, KITCHEN);
            assert.equal((kitchen?.stateOf("onOff") as { onTime?: number } | undefined)?.onTime, 0);
            assert.equal(readCountdowns(storagePath)[uniqueIdFor(KITCHEN)], undefined);
        } finally {
            await second.close();
        }
    });

    it("storage with no marker (written before the marker existed) sends nothing", async () => {
        const storagePath = storage();
        await restartMidCountdown(storagePath);
        setDeadline(storagePath, undefined);

        const second = await boot(storagePath);
        try {
            const { events } = await attach(second.client, "a2", [{ ...KITCHEN_SPEC, states: { onOff: true } }]);
            assert.deepEqual(events, []);
            assert.deepEqual(await framesWithin(second.client, 800), []);
        } finally {
            await second.close();
        }
    });

    it("a sweep failure reaches the §4.3 warnings, not just the node log", async () => {
        const storagePath = storage();
        await restartMidCountdown(storagePath);
        setDeadline(storagePath, Date.now() - 1000);

        const second = await boot(storagePath);
        const proto = IndigoOnOffServer.prototype;
        const originalRunning = proto.timerRunning;
        try {
            // Only the sweep asks the behaviour whether its timer runs (the attach's own push reads `internal` directly).
            proto.timerRunning = function (): boolean {
                throw new Error("storage refused the read");
            };
            await attach(second.client, "a2", [{ ...KITCHEN_SPEC, states: { onOff: true } }]);
            await framesWithin(second.client, 500);
            const warnings = second.bridge.getStatus().warnings;
            assert.ok(
                warnings.some(warning => /device 223456789/.test(warning) && /storage refused the read/.test(warning)),
                JSON.stringify(warnings),
            );
        } finally {
            proto.timerRunning = originalRunning;
            await second.close();
        }
    });
});

describe("the commissioning window's timeout agrees with matter.js 0.18's own timer", () => {
    it("passes our duration as the timeout, and a window matter.js closes at that deadline reports 'expired'", async () => {
        const session = await boot(storage());
        const proto = DeviceCommissioner.prototype as unknown as {
            allowEnhancedCommissioning: (...args: unknown[]) => Promise<void>;
        };
        const original = proto.allowEnhancedCommissioning;
        let captured: { timeout?: number; onClose?: () => unknown } | undefined;
        // Not forwarded: matter.js 0.18 refuses an Enhanced window on a node that is not yet
        // commissioned (its own Basic window is in place), and what is under test is the options we pass.
        proto.allowEnhancedCommissioning = function (this: DeviceCommissioner, ...args: unknown[]): Promise<void> {
            captured = args[2] as typeof captured;
            return Promise.resolve();
        };
        try {
            const opened = await session.client.request(
                { message_id: "w1", command: "attach", args: { protocolVersion: PROTOCOL_VERSION, pluginVersion: "t", endpoints: [] } },
                10_000,
            );
            assert.equal(opened.error_code, undefined, JSON.stringify(opened));
            const response = await session.client.request(
                { message_id: "w2", command: "open_commissioning_window", args: { durationSeconds: 180 } },
                10_000,
            );
            assert.equal(response.error_code, undefined, JSON.stringify(response));
            assert.ok(captured !== undefined, "the window must be opened through DeviceCommissioner");
            assert.equal(captured.timeout, Seconds(180), "matter.js's timer must run for OUR duration, not its own default");

            // matter.js's timer ending the window at its deadline: onClose, with the clock at the deadline.
            const realNow = Date.now();
            const clock = mock.method(Date, "now", () => realNow + 180_000);
            try {
                await captured.onClose?.();
            } finally {
                clock.mock.restore();
            }
            const frame = await session.client.next(5000);
            assert.deepEqual(frame, { event: "window_closed", data: { reason: "expired" } });
        } finally {
            proto.allowEnhancedCommissioning = original;
            await session.close();
        }
    });

    it("matter.js ending the window reaches the plugin as window_closed 'commissioned'", async () => {
        // The `onClose` callback is the ONLY path by which a commissioner finishing is noticed.
        const session = await boot(storage());
        try {
            await attach(session.client, "a1", []);
            const commissioner = session.bridge.server.env.get(DeviceCommissioner);
            await commissioner.endCommissioning(); // the node's own basic window
            await session.bridge.openCommissioningWindow(180);
            await commissioner.endCommissioning();
            for (;;) {
                const frame = await session.client.next(5_000);
                if (frame.event === "window_closed") {
                    assert.deepEqual(frame.data, { reason: "commissioned" });
                    break;
                }
            }
        } finally {
            await session.close();
        }
    });
});


describe("an uncommissioned bridge stays pairable (matter.js 0.18's 48-hour window timer)", () => {
    const NOT_OPEN = AdministratorCommissioning.CommissioningWindowStatus.WindowNotOpen;
    type Timer = { name: string; duration: unknown; cb: () => unknown };

    /** Record every "Commissioning timeout" timer matter.js builds, so a test can fire it instead of waiting 48 h. */
    function captureWindowTimers(): { timers: Timer[]; restore: () => void } {
        const timers: Timer[] = [];
        const original = Time.getTimer.bind(Time);
        (Time as unknown as { getTimer: unknown }).getTimer = (name: string, duration: number, cb: () => unknown) => {
            if (name === "Commissioning timeout") {
                timers.push({ name, duration, cb });
            }
            return original(name, duration as never, cb as never);
        };
        return { timers, restore: () => ((Time as unknown as { getTimer: unknown }).getTimer = original) };
    }

    const statusOf = (session: Session): unknown => session.bridge.server.env.get(DeviceCommissioner).windowStatus;
    const settle = (ms = 200): Promise<void> => new Promise(resolve => setTimeout(resolve, ms));

    it("matter.js really does close the node's own window at 48 h, and getPairing then says so", async () => {
        const capture = captureWindowTimers();
        const session = await boot(storage());
        try {
            const before = session.bridge.getPairing();
            assert.equal(before.windowOpen, true);
            assert.ok(before.manualPairingCode !== null);
            const own = capture.timers.at(-1);
            assert.ok(own !== undefined, "matter.js built the window timer");
            assert.equal(Number(own.duration), 48 * 3600 * 1000, "an uncommissioned node's window is 48 h (0.17.8 never started it)");
            await own.cb(); // 48 h pass
            await settle();
            assert.equal(statusOf(session), NOT_OPEN, "precondition: matter.js stopped advertising");
            const gap = session.bridge.getPairing();
            assert.equal(gap.commissioned, false);
            assert.equal(gap.windowOpen, false, "getPairing must not claim an advertising window that is closed");
            assert.equal(gap.manualPairingCode, null);
        } finally {
            capture.restore();
            await session.close();
        }
    });

    it("re-enters commissionable mode with the SAME codes, and says so once", async () => {
        const capture = captureWindowTimers();
        const session = await boot(storage());
        try {
            const before = session.bridge.getPairing();
            await capture.timers.at(-1)!.cb();
            await settle();
            assert.equal(await session.bridge.ensureCommissionable(), true);
            assert.notEqual(statusOf(session), NOT_OPEN);
            const after = session.bridge.getPairing();
            assert.equal(after.windowOpen, true);
            assert.equal(after.manualPairingCode, before.manualPairingCode);
            assert.equal(after.qrPairingCode, before.qrPairingCode);
            assert.equal(session.logged.filter(line => /re-entering commissionable mode/i.test(line)).length, 1);
            assert.equal(await session.bridge.ensureCommissionable(), false, "already open: nothing to do");
        } finally {
            capture.restore();
            await session.close();
        }
    });

    it("the periodic check reopens it with no request at all", async () => {
        const capture = captureWindowTimers();
        const session = await boot(storage(), { commissionableCheckMs: 50 });
        try {
            await capture.timers.at(-1)!.cb();
            await waitUntil(() => statusOf(session) !== NOT_OPEN, 5000);
            assert.equal(session.bridge.getPairing().windowOpen, true);
        } finally {
            capture.restore();
            await session.close();
        }
    });

    it("a pairing request on a closed window reopens it rather than claiming it is open", async () => {
        const capture = captureWindowTimers();
        const session = await boot(storage());
        try {
            const before = session.bridge.getPairing();
            await capture.timers.at(-1)!.cb();
            await settle();
            const report = await session.bridge.getPairingSettled();
            assert.equal(report.windowOpen, true);
            assert.equal(report.manualPairingCode, before.manualPairingCode);
        } finally {
            capture.restore();
            await session.close();
        }
    });

    it("after a factory reset the new window is covered too", async () => {
        const capture = captureWindowTimers();
        const session = await boot(storage());
        try {
            await session.bridge.factoryReset(false);
            await settle(500);
            const own = capture.timers.at(-1)!;
            const codes = session.bridge.getPairing();
            assert.equal(codes.windowOpen, true, "matter.js re-enters commissionable mode after the erase");
            await own.cb();
            await settle();
            assert.equal(session.bridge.getPairing().windowOpen, false);
            assert.equal(await session.bridge.ensureCommissionable(), true);
            assert.equal(session.bridge.getPairing().manualPairingCode, codes.manualPairingCode);
        } finally {
            capture.restore();
            await session.close();
        }
    });

    it("getPairing during an erase either succeeds or throws the retryable UninitializedDependencyError, and never builds a commissioner (#133)", async () => {
        // matter.js tears the commissioner down and rebuilds it during `erase()`. A read that goes through
        // `env.get(DeviceCommissioner)` in that gap either throws UnsupportedDependencyError (which
        // settlePairingRead does not retry) or CONSTRUCTS a stray commissioner and answers "closed".
        const session = await boot(storage());
        const created = { whileReading: 0, total: 0 };
        let reading = false;
        const original = (DeviceCommissioner as unknown as Record<symbol, (env: unknown) => unknown>)[Environmental.create]!;
        (DeviceCommissioner as unknown as Record<symbol, unknown>)[Environmental.create] = function (this: unknown, env: unknown) {
            created.total += 1;
            if (reading) {
                created.whileReading += 1;
            }
            return original.call(this, env);
        };
        try {
            const outcomes = new Map<string, number>();
            let polling = true;
            const poll = (async () => {
                while (polling) {
                    try {
                        reading = true;
                        session.bridge.getPairing();
                        outcomes.set("ok", (outcomes.get("ok") ?? 0) + 1);
                    } catch (error) {
                        const key = error instanceof UninitializedDependencyError ? "retryable" : `OTHER ${String(error)}`.slice(0, 120);
                        outcomes.set(key, (outcomes.get(key) ?? 0) + 1);
                    } finally {
                        reading = false;
                    }
                    await new Promise(resolve => setImmediate(resolve));
                }
            })();
            await session.bridge.server.erase();
            polling = false;
            await poll;
            const others = [...outcomes.keys()].filter(key => key !== "ok" && key !== "retryable");
            assert.deepEqual(others, [], `every read must succeed or throw the retryable error: ${JSON.stringify([...outcomes])}`);
            assert.equal(created.whileReading, 0, "a read must never construct a DeviceCommissioner");
        } finally {
            (DeviceCommissioner as unknown as Record<symbol, unknown>)[Environmental.create] = original;
            await session.close();
        }
    });

    it("a node whose fabric table already has a fabric is NOT reopened, even while isCommissioned has not flipped yet", async () => {
        // matter.js adds the fabric and closes the window when commissioning completes, but `isCommissioned` only
        // flips later (failsafe teardown -> handleFabricChange -> syncCommissioned). Reopening a BASIC window in that
        // gap makes the user's Enhanced window fail with MatterFlowError. Same shape between the last fabric
        // leaving and the erase. Stand-in: a real node (so `isCommissioned` is genuinely false) whose FabricManager
        // reports one fabric — no matter.js test controller is in this suite.
        const capture = captureWindowTimers();
        const session = await boot(storage());
        try {
            await capture.timers.at(-1)!.cb();
            await settle();
            assert.equal(session.bridge.server.lifecycle.isCommissioned, false);
            const fabrics = session.bridge.server.env.get(FabricManager);
            Object.defineProperty(fabrics, "length", { get: () => 1, configurable: true });
            const before = session.logged.length;
            assert.equal(await session.bridge.ensureCommissionable(), false);
            assert.equal(statusOf(session), NOT_OPEN, "no window opened");
            assert.equal((await session.bridge.getPairingSettled()).windowOpen, false);
            assert.equal(statusOf(session), NOT_OPEN, "and asking for the pairing codes did not open one");
            assert.deepEqual(session.logged.slice(before).filter(line => /48 hours/.test(line)), []);
            delete (fabrics as unknown as Record<string, unknown>).length;
            assert.equal(await session.bridge.ensureCommissionable(), true, "with no fabric it reopens as before");
        } finally {
            capture.restore();
            await session.close();
        }
    });

    it("a node with a fail-safe armed (a commissioning in progress) is NOT reopened", async () => {
        const capture = captureWindowTimers();
        const session = await boot(storage());
        const env = session.bridge.server.env;
        try {
            await capture.timers.at(-1)!.cb();
            await settle();
            env.set(FailsafeContext, { construction: { status: "active" }, close: async () => {}, [Symbol.asyncDispose]: async () => {} } as never);
            assert.equal(await session.bridge.ensureCommissionable(), false);
            assert.equal(statusOf(session), NOT_OPEN);
        } finally {
            env.delete(FailsafeContext, env.maybeGet(FailsafeContext) as never);
            capture.restore();
            await session.close();
        }
    });

    it("a COMMISSIONED node is left alone: no window reopens on its own, and getPairing says closed", async () => {
        const capture = captureWindowTimers();
        const session = await boot(storage());
        try {
            await capture.timers.at(-1)!.cb();
            await settle();
            Object.defineProperty(session.bridge.server.lifecycle, "isCommissioned", { get: () => true });
            assert.equal(await session.bridge.ensureCommissionable(), false);
            assert.equal(statusOf(session), NOT_OPEN);
            const report = await session.bridge.getPairingSettled();
            assert.equal(report.windowOpen, false);
            assert.equal(statusOf(session), NOT_OPEN, "and asking did not open one");
        } finally {
            capture.restore();
            await session.close();
        }
    });
});

async function waitUntil(check: () => boolean, capMs: number): Promise<void> {
    const until = Date.now() + capMs;
    while (!check()) {
        if (Date.now() > until) {
            throw new Error("condition not reached");
        }
        await new Promise(resolve => setTimeout(resolve, 25));
    }
}

describe("device-type validation is pinned", () => {
    it("the node sets endpoint.validation to 'warn' itself, whatever the environment says", async () => {
        // matter.js 0.18 reads `endpoint.validation` (default "warn"; also MATTER_ENDPOINT_VALIDATION). A
        // stricter value refuses a device type that fails conformance — e.g. (before 0.19.1, #380) the mains smoke/CO
        // endpoint, which had no Power Source — and that would abort every attach. Pin it so a changed default cannot.
        const vars = Environment.default.vars;
        const before = vars.get("endpoint.validation");
        vars.set("endpoint.validation", "strict");
        const session = await boot(storage());
        try {
            assert.equal(vars.get("endpoint.validation"), "warn");
        } finally {
            vars.set("endpoint.validation", before);
            await session.close();
        }
    });
});

describe("upgrade: a 0.17.x storage directory", () => {
    // Written by bridge 0.17.5 on matter.js 0.17.8 — see the README beside it for how.
    const FIXTURE = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "test", "fixtures", "bridge-0.17.5-storage");

    it("boots on a copy, restores the same endpoint numbers, and keeps a persisted attribute", async () => {
        const storagePath = storage();
        cpSync(FIXTURE, storagePath, { recursive: true });
        rmSync(join(storagePath, "README.md"));
        rmSync(join(storagePath, "generate.mjs"));
        const written = readMap(storagePath);
        const session = await boot(storagePath);
        try {
            const lamp = childOf(session.bridge.server, 111);
            const dimmer = childOf(session.bridge.server, 222);
            assert.ok(lamp !== undefined && dimmer !== undefined, "both accessories restored before any attach");
            assert.equal(Number(lamp.number), written.endpoints[uniqueIdFor(111)]!.number);
            assert.equal(Number(dimmer.number), written.endpoints[uniqueIdFor(222)]!.number);
            assert.equal(
                (dimmer.stateOf("levelControl") as { currentLevel?: number }).currentLevel,
                51,
                "the level 0.17.8 persisted (20%) is still there",
            );
            const { status } = await attach(session.client, "a1", [
                { indigoDeviceId: 111, role: "onOffLight", label: "Fixture Lamp", reachable: true, states: { onOff: false }, options: {} },
                { indigoDeviceId: 222, role: "dimmableLight", label: "Fixture Dimmer", reachable: true, states: { onOff: true, level: 20 }, options: {} },
            ]);
            assert.equal(status.error_code, undefined, JSON.stringify(status));
            assert.deepEqual(
                (status.result as { drift: unknown[] }).drift,
                [],
                "no endpoint-number drift: nothing a paired ecosystem knows has moved",
            );
        } finally {
            await session.close();
        }
    });
});

describe("restore binds to the DRIVING device, and never to a retired identity (issue #240)", () => {
    it("restores an accessory bound to the map's deviceId, not to its key", async () => {
        // The one place nothing else covers: `restore()` runs BEFORE any
        // attach, from the file alone, so a bug here is a migrated accessory
        // that comes back bound to the OLD device — commands routed nowhere
        // and state pushed by nobody, silently, until the plugin's next
        // attach happens to correct it.
        const storagePath = storage();
        const numbers = await seedTwoAccessories(storagePath);
        const REPLACEMENT_DEVICE_ID = 700_000_010;
        const handWritten: EndpointMapFile = {
            version: ENDPOINT_MAP_VERSION,
            endpoints: {
                // Key = the accessory's identity (the OLD device's derivation);
                // deviceId = who drives it now. They deliberately disagree.
                [uniqueIdFor(KITCHEN)]: {
                    number: numbers[KITCHEN]!,
                    role: "onOffLight",
                    label: "Kitchen Lamp",
                    deviceId: REPLACEMENT_DEVICE_ID,
                },
            },
        };
        writeFileSync(join(storagePath, ENDPOINT_MAP_FILE), JSON.stringify(handWritten));

        const session = await boot(storagePath);
        try {
            // The accessory keeps the identity (so every ecosystem keeps the
            // room) but reports the NEW driving device.
            assert.deepEqual(
                session.bridge.getStatus().endpoints.map(endpoint => ({
                    indigoDeviceId: endpoint.indigoDeviceId,
                    publishedAs: endpoint.publishedAs,
                    endpointNumber: endpoint.endpointNumber,
                })),
                [{
                    indigoDeviceId: REPLACEMENT_DEVICE_ID,
                    publishedAs: uniqueIdFor(KITCHEN),
                    endpointNumber: numbers[KITCHEN],
                }],
            );

            // The rest needs an attached client (`set_state` and the §5
            // command event both require one), so attach with exactly what a
            // migrated export sends. It must be an UPDATE of the restored
            // endpoint, not a recreate — the number proves which.
            await attach(session.client, "a0", [{
                ...KITCHEN_SPEC,
                indigoDeviceId: REPLACEMENT_DEVICE_ID,
                publishedAs: uniqueIdFor(KITCHEN),
                states: { onOff: false },
            }]);
            assert.deepEqual(numbersOf(session.bridge), { [REPLACEMENT_DEVICE_ID]: numbers[KITCHEN] });

            // State pushed for the NEW device reaches the OLD identity's
            // accessory — the half an ecosystem reads.
            session.client.send({
                message_id: "s0",
                command: "set_state",
                args: { indigoDeviceId: REPLACEMENT_DEVICE_ID, states: { onOff: true } },
            });
            for (;;) {
                const frame = await session.client.next(10_000);
                if (frame.message_id === "s0") {
                    assert.equal(frame.error_code, undefined, JSON.stringify(frame));
                    break;
                }
            }
            assert.equal(onOffOf(session.bridge.server, KITCHEN), true);

            // ...and a command originating in an ecosystem comes back named
            // for the NEW device — the half Indigo acts on.
            const accessory = childOf(session.bridge.server, KITCHEN);
            assert.ok(accessory !== undefined);
            await accessory!.act(agent => (agent.get(OnOffLighting) as { off: () => void }).off());
            for (;;) {
                const frame = await session.client.next(10_000);
                if (frame.event === "command") {
                    assert.deepEqual(frame.data, {
                        indigoDeviceId: REPLACEMENT_DEVICE_ID,
                        command: "onOff",
                        args: { value: false },
                    });
                    break;
                }
            }
        } finally {
            await session.close();
        }
    });

    it("does not restore an identity the map records as superseded", async () => {
        // `restorable()` filters `supersededBy` in its own right, and this is
        // the level that proves it matters: rebuilding a retired identity puts
        // an OLD-ROLE accessory back under a number every paired ecosystem has
        // already processed a removal for — the wedge #240 exists to remove,
        // re-created at every restart with no plugin involved at all.
        const storagePath = storage();
        const numbers = await seedTwoAccessories(storagePath);
        const handWritten: EndpointMapFile = {
            version: ENDPOINT_MAP_VERSION,
            endpoints: {
                [uniqueIdFor(KITCHEN)]: {
                    number: numbers[KITCHEN]!,
                    role: "onOffLight",
                    label: "Kitchen Lamp",
                    orphaned: true,
                    supersededBy: `${uniqueIdFor(KITCHEN)}~2`,
                },
                // Deliberately WITHOUT `orphaned`, so the skip cannot be
                // riding on that marker instead.
                [uniqueIdFor(LOUNGE)]: {
                    number: numbers[LOUNGE]!,
                    role: "dimmableLight",
                    label: "Lounge Lamp",
                    supersededBy: `${uniqueIdFor(LOUNGE)}~2`,
                },
            },
        };
        writeFileSync(join(storagePath, ENDPOINT_MAP_FILE), JSON.stringify(handWritten));

        const session = await boot(storagePath);
        try {
            assert.deepEqual(session.bridge.getStatus().endpoints, []);
            assert.equal(childOf(session.bridge.server, KITCHEN), undefined);
            assert.equal(childOf(session.bridge.server, LOUNGE), undefined);
        } finally {
            await session.close();
        }
    });

});

describe("a device that fails in an attach reconcile (issue #379), on a real node", () => {
    it("attach answers with a result whose failedEndpoints is what get_status reports, and a restart does not rebuild the failed recreate", async () => {
        const storagePath = storage();
        await seedTwoAccessories(storagePath);
        const first = await boot(storagePath);
        try {
            const aggregator = [...first.bridge.server.parts].find(part => part.id === "aggregator")!;
            const patchable = aggregator as unknown as { add: (...args: unknown[]) => Promise<unknown> };
            const realAdd = patchable.add.bind(aggregator);
            patchable.add = (...args: unknown[]) =>
                (args[0] as Endpoint).id === uniqueIdFor(KITCHEN)
                    ? Promise.reject(new Error("matter.js refused to add the endpoint"))
                    : realAdd(...args);

            // Kitchen changes role under the same identity: a recreate, whose create will fail.
            const { status } = await attach(first.client, "a1", [
                { ...KITCHEN_SPEC, role: "dimmableLight", states: { onOff: true, level: 50 } },
                LOUNGE_SPEC,
            ]);
            assert.equal(status.error_code, undefined, JSON.stringify(status));
            const result = status.result as { failedEndpoints: { indigoDeviceId: number; stage: string; live: boolean }[] };
            assert.deepEqual(
                result.failedEndpoints.map(f => [f.indigoDeviceId, f.stage, f.live]),
                [[KITCHEN, "recreate", false]],
            );
            assert.deepEqual(first.bridge.getStatus().failedEndpoints, result.failedEndpoints);
            assert.deepEqual(Object.keys(numbersOf(first.bridge)).map(Number), [LOUNGE]);
            assert.ok(
                first.bridge.getStatus().warnings.some(w => w.startsWith("export failed for device")),
                "an old plugin hears about it through `warnings`",
            );
        } finally {
            await first.close();
        }

        const second = await boot(storagePath);
        try {
            assert.deepEqual(
                Object.keys(numbersOf(second.bridge)).map(Number),
                [LOUNGE],
                "the endpoint whose recreate failed is not resurrected from the map",
            );
            assert.deepEqual(second.bridge.getStatus().failedEndpoints, [], "the list is memory only");
        } finally {
            await second.close();
        }
    });
});
