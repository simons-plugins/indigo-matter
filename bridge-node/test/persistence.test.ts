/**
 * E5 / XAC5 against a real Matter stack: endpoint identity survives a restart,
 * its loss is loud, and the documented way back works over the wire.
 *
 * `endpoint-map.test.ts` proves the detector in isolation; this file proves the
 * numbers it is fed are the ones matter.js actually assigns, and that the
 * refuse-to-start state a corrupted map produces really does stop endpoints
 * being created. Neither is provable without the stack.
 *
 * Its own file because node's test runner forks per file and matter.js takes an
 * exclusive lock per storage path — the "restart" tests here rebuild a
 * `ServerNode` on the *same* path, which only works once the previous one has
 * fully closed, and which would fight `integration.test.ts` for
 * `Environment.default` if they shared a process.
 */

import assert from "node:assert/strict";
import {
    chmodSync,
    existsSync,
    mkdirSync,
    mkdtempSync,
    readFileSync,
    rmSync,
    writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, describe, it } from "node:test";

import { Logger, type ServerNode } from "@matter/main";
import { type NodeSession, SessionManager } from "@matter/main/protocol";

import {
    ENDPOINT_MAP_FILE,
    ENDPOINT_MAP_VERSION,
    type EndpointMapFile,
    type EndpointMapFileV1,
} from "../src/endpoint-map.js";
import { churnWarning } from "../src/churn.js";
import { uniqueIdFor } from "../src/endpoints.js";
import { BridgeNode, matterJsVersion } from "../src/node.js";
import { ErrorCode, PROTOCOL_VERSION, RefuseReason } from "../src/protocol.js";
import { BridgeWsServer } from "../src/ws-server.js";
import { TestClient } from "./client.js";
import { closeSharedMdns, LOOPBACK, settleMatterWrites } from "./loopback.js";

const BRIDGE_VERSION = "0.1.0-test";
const KITCHEN = 123456789;
const LOUNGE = 123456790;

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
    const dir = mkdtempSync(join(SCRATCH_ROOT, "indigo-matter-persistence-"));
    scratch.push(dir);
    return dir;
}

const IDENTITY = { installId: "persistence00001", passcode: 20202021, discriminator: 3840 };

/** §3.10 takes the Matter stack down and back up; 2s is not enough for that. */
const RESET_TIMEOUT_MS = 20_000;

const ENDPOINTS = [
    {
        indigoDeviceId: KITCHEN,
        publishedAs: uniqueIdFor(KITCHEN),
        role: "onOffLight",
        label: "Kitchen Lamp",
        reachable: true,
        states: { onOff: false },
        options: {},
    },
    {
        indigoDeviceId: LOUNGE,
        publishedAs: uniqueIdFor(LOUNGE),
        role: "dimmableLight",
        label: "Lounge Lamp",
        reachable: true,
        states: { onOff: true, level: 60 },
        options: {},
    },
];

/**
 * A {@link BridgeNode} that can be posed as commissioned.
 *
 * Three of the decisions this file is about only ever run once a fabric
 * exists — the E5 migration bootstrap, the commissioning witness, and §3.11
 * leaving that witness alone on a bridge that is still paired — and a fabric
 * cannot be manufactured in a test: commissioning needs a controller, real
 * certificates and a real network. That is why `refuseReasonFor` was extracted
 * as a pure function in the first place; this is the same problem one layer up,
 * where the code under test is `node.ts` and a real ServerNode has to be there.
 *
 * What is posed is only matter.js's *answer about its own commissioning state*:
 * the two properties `node.ts` reads, `lifecycle.isCommissioned` and
 * `state.commissioning.fabrics`. Everything underneath is the real stack doing
 * the real work, so the endpoint map, the identity file and the log are all
 * genuine — which is the point, because they are what these tests assert on.
 */
class PosedNode extends BridgeNode {
    /** The fabric table the node will see. Empty means never paired. */
    posedFabrics: { fabricIndex: number; label: string; rootVendorId: number }[] = [];

    override get server(): ServerNode {
        const real = super.server;
        if (this.posedFabrics.length === 0) {
            return real;
        }
        // `isCommissioned` is a getter on the lifecycle object's prototype, so
        // an own data property shadows it. The fabric table is NOT
        // configurable — matter.js seals it — hence the read-through Proxy for
        // that one and only that one.
        Object.defineProperty(real.lifecycle, "isCommissioned", { value: true, configurable: true });
        const fabrics = Object.fromEntries(this.posedFabrics.map(fabric => [fabric.fabricIndex, fabric]));
        return new Proxy(real, {
            get(target, prop) {
                if (prop !== "state") {
                    const value: unknown = Reflect.get(target, prop, target);
                    // Bound, or a method reached through the proxy would run
                    // with the proxy as `this` and fail on matter.js's own
                    // private fields.
                    return typeof value === "function" ? value.bind(target) : value;
                }
                const state = Reflect.get(target, prop, target) as Record<string, unknown>;
                return new Proxy(state, {
                    get(stateTarget, stateProp) {
                        if (stateProp !== "commissioning") {
                            return Reflect.get(stateTarget, stateProp, stateTarget);
                        }
                        const commissioning = Reflect.get(stateTarget, stateProp, stateTarget) as Record<
                            string,
                            unknown
                        >;
                        return new Proxy(commissioning, {
                            get: (target_, prop_) =>
                                prop_ === "fabrics" ? fabrics : Reflect.get(target_, prop_, target_),
                        });
                    },
                });
            },
        });
    }
}

/**
 * A node that cannot reach its own environment — the shape of a `ServerNode`
 * whose `SessionManager` is not where issue #286's wiring looks for it, which
 * is what a matter.js upgrade would do to it.
 *
 * `env` is the ONLY property the Proxy intercepts, so everything else `start()`
 * does through `this.server` is the real stack: the failure under test is the
 * churn wiring's alone, not a node broken into behaving.
 */
class ChurnBlindNode extends BridgeNode {
    override get server(): ServerNode {
        const real = super.server;
        return new Proxy(real, {
            get(target, prop) {
                if (prop === "env") {
                    throw new Error("SessionManager is not in this environment");
                }
                const value: unknown = Reflect.get(target, prop, target);
                return typeof value === "function" ? value.bind(target) : value;
            },
        });
    }
}

/** One posed fabric, shaped as matter.js's own `state.commissioning.fabrics` entries. */
const POSED_FABRIC = { fabricIndex: 1, label: "Apple Home", rootVendorId: 4937 };

interface PosedSession {
    bridge: PosedNode;
    /** Everything the node logged, which is where several of these answers live. */
    logged: string[];
    close: () => Promise<void>;
}

/** Start a posed node — `commissioned: true` gives it one fabric from the off. */
async function bootPosed(
    storagePath: string,
    options: { commissioned: boolean; commissionedAt?: string },
): Promise<PosedSession> {
    const logged: string[] = [];
    const bridge = new PosedNode(
        { storagePath, matterPort: 0, wsPort: 0, mdnsInterface: LOOPBACK },
        options.commissionedAt === undefined
            ? { ...IDENTITY }
            : { ...IDENTITY, commissionedAt: options.commissionedAt },
        BRIDGE_VERSION,
        message => logged.push(message),
    );
    // Before `start()`: the migration decision is taken during it.
    bridge.posedFabrics = options.commissioned ? [POSED_FABRIC] : [];
    await bridge.start();
    return { bridge, logged, close: () => bridge.close() };
}

function migrationLines(logged: readonly string[]): string[] {
    return logged.filter(line => line.startsWith("MIGRATION"));
}

interface Session {
    bridge: BridgeNode;
    client: TestClient;
    close: () => Promise<void>;
}

/** Start a real node + protocol server on `storagePath` and connect to it. */
async function boot(storagePath: string, commissionedAt?: string): Promise<Session> {
    const bridge = new BridgeNode(
        // Ephemeral on both ports, so a parallel run cannot collide.
        { storagePath, matterPort: 0, wsPort: 0, mdnsInterface: LOOPBACK },
        commissionedAt === undefined ? { ...IDENTITY } : { ...IDENTITY, commissionedAt },
        BRIDGE_VERSION,
        () => {},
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
        close: async () => {
            client.close();
            await server.close();
            await bridge.close();
        },
    };
}

/**
 * `attach`, tolerant of the frame ordering the drift path produces.
 *
 * `handleAttach` marks the socket attached *before* it reconciles, so a
 * `drift_detected` raised by that reconcile is written ahead of the attach
 * response. That is lawful — §1's ordering guarantee is about requests, and the
 * plugin's own handshake pump dispatches an interleaved event and keeps waiting
 * — but a test that assumed "the next frame is my answer" would read the event
 * as the response and fail with something unrelated to what it is checking.
 */
async function attach(
    client: TestClient,
    messageId: string,
): Promise<{ status: Record<string, unknown>; events: Record<string, unknown>[] }> {
    client.send({
        message_id: messageId,
        command: "attach",
        args: { protocolVersion: PROTOCOL_VERSION, pluginVersion: "2026.7.30", endpoints: ENDPOINTS },
    });
    const events: Record<string, unknown>[] = [];
    for (;;) {
        const frame = await client.next(5000);
        if (frame.message_id === messageId) {
            return { status: frame, events };
        }
        events.push(frame);
    }
}

function readMap(storagePath: string): EndpointMapFile {
    return JSON.parse(readFileSync(join(storagePath, ENDPOINT_MAP_FILE), "utf8")) as EndpointMapFile;
}

function driftOf(status: Record<string, unknown>): unknown[] {
    return (status.result as { drift: unknown[] }).drift;
}

function numbersOf(status: Record<string, unknown>): Record<number, number> {
    const endpoints = (status.result as { endpoints: { indigoDeviceId: number; endpointNumber: number }[] })
        .endpoints;
    return Object.fromEntries(endpoints.map(endpoint => [endpoint.indigoDeviceId, endpoint.endpointNumber]));
}

describe("XAC5: endpoint identity across a bridge-node restart", () => {
    it("records the numbers matter.js assigned, and reports the same ones after a restart", async () => {
        const storagePath = storage();

        const first = await boot(storagePath);
        const before = numbersOf((await attach(first.client, "p1")).status);
        // The map is written by the reconcile, not by shutdown: a node that is
        // killed (or whose Mac loses power) between the two must still have a
        // baseline for the next start.
        const persisted = readMap(storagePath);
        await first.close();

        // Since #141 the entry carries the role and label too — that is what
        // lets the next start rebuild the accessory before it goes online.
        // Since #219 it also carries the driving device id.
        assert.deepEqual(persisted.endpoints, {
            [uniqueIdFor(KITCHEN)]: {
                number: before[KITCHEN],
                role: "onOffLight",
                label: "Kitchen Lamp",
                deviceId: KITCHEN,
            },
            [uniqueIdFor(LOUNGE)]: {
                number: before[LOUNGE],
                role: "dimmableLight",
                label: "Lounge Lamp",
                deviceId: LOUNGE,
            },
        });

        const second = await boot(storagePath);
        const restarted = await attach(second.client, "p2");
        await second.close();

        assert.deepEqual(numbersOf(restarted.status), before, "XAC5: numbers must survive a restart");
        assert.deepEqual(driftOf(restarted.status), []);
        assert.deepEqual(restarted.events, [], "a clean restart must raise no drift event");
        assert.equal((restarted.status.result as { driftChecked: boolean }).driftChecked, true);
    });

    it("reports drift when the recorded number no longer matches, and never repairs it", async () => {
        const storagePath = storage();
        const first = await boot(storagePath);
        const before = numbersOf((await attach(first.client, "p3")).status);
        await first.close();

        // Stand in for the one failure this whole milestone exists for: the
        // persisted allocation and the live one disagreeing. Poisoning the map
        // is the only way to produce it deterministically — the real cause is
        // matter.js's storage being lost, which is exactly what we cannot ask a
        // test to arrange without also losing the fabric.
        const current = readMap(storagePath);
        const poisoned: EndpointMapFile = {
            ...current,
            endpoints: {
                ...current.endpoints,
                [uniqueIdFor(KITCHEN)]: { ...current.endpoints[uniqueIdFor(KITCHEN)]!, number: 99 },
            },
        };
        writeFileSync(join(storagePath, ENDPOINT_MAP_FILE), JSON.stringify(poisoned));

        const second = await boot(storagePath);
        // §5: the drift event reaches the attached client, not just the report.
        const { status, events } = await attach(second.client, "p4");
        const afterMap = readMap(storagePath);
        await second.close();

        assert.deepEqual(driftOf(status), [
            { uniqueId: uniqueIdFor(KITCHEN), expected: 99, actual: before[KITCHEN] },
        ]);
        assert.equal(events.length, 1, JSON.stringify(events));
        assert.equal(events[0]?.event, "drift_detected");
        assert.deepEqual((events[0]?.data as { drift: unknown[] }).drift, driftOf(status));
        // §4.3: never auto-repaired. If the baseline moved to match, the next
        // start would call the same fault clean.
        assert.equal(afterMap.endpoints[uniqueIdFor(KITCHEN)]?.number, 99);
    });

    it("stops reporting drift once the user rebuilds the map (§3.11)", async () => {
        const storagePath = storage();
        const first = await boot(storagePath);
        const before = numbersOf((await attach(first.client, "p5")).status);
        await first.close();

        writeFileSync(
            join(storagePath, ENDPOINT_MAP_FILE),
            JSON.stringify({ version: 1, endpoints: { [uniqueIdFor(KITCHEN)]: 99 } }),
        );

        const second = await boot(storagePath);
        const drifted = await attach(second.client, "p6");
        assert.equal(drifted.events.length, 1, "the poisoned map must have been reported");
        const rebuilt = await second.client.request({
            message_id: "p7",
            command: "rebuild_endpoint_map",
            args: {},
        });
        const status = await second.client.request({ message_id: "p8", command: "get_status", args: {} });
        await second.close();

        assert.deepEqual(driftOf(rebuilt), []);
        assert.equal((status.result as { driftChecked: boolean }).driftChecked, true);
        assert.deepEqual(driftOf(status), []);
        assert.deepEqual(readMap(storagePath).endpoints, {
            [uniqueIdFor(KITCHEN)]: {
                number: before[KITCHEN],
                role: "onOffLight",
                label: "Kitchen Lamp",
                deviceId: KITCHEN,
            },
            [uniqueIdFor(LOUNGE)]: {
                number: before[LOUNGE],
                role: "dimmableLight",
                label: "Lounge Lamp",
                deviceId: LOUNGE,
            },
        });
    });
});

describe("factory_reset (§3.10) and the endpoint map", () => {
    it("keeps endpoint-map.json by default — that is why it lives outside matter.js storage", async () => {
        const storagePath = storage();
        const session = await boot(storagePath);
        await attach(session.client, "f1");
        const before = readMap(storagePath);

        const reset = await session.client.request({
            message_id: "f2",
            command: "factory_reset",
            args: { preserveEndpointNumbers: true },
        }, RESET_TIMEOUT_MS);
        const after = readMap(storagePath);
        await session.close();

        assert.deepEqual(reset.result, {});
        // `ServerNode.erase()` wipes matter.js's own storage context. The map
        // surviving it is the entire reason the file is a sibling of it rather
        // than a member. Since issue #140 the numbers themselves are also
        // marked VOID — matter.js's own allocation was just wiped along with
        // them — so the entries keep their number/role/label but every one
        // gains `numberVoid: true`, which the next `check()` clears silently.
        assert.deepEqual(
            after.endpoints,
            Object.fromEntries(
                Object.entries(before.endpoints).map(([uniqueId, record]) => [
                    uniqueId,
                    { ...record, numberVoid: true },
                ]),
            ),
        );
    });

    it("deletes it on preserveEndpointNumbers: false — PRD §7's explicit rebuild", async () => {
        const storagePath = storage();
        const session = await boot(storagePath);
        await attach(session.client, "f3");
        assert.ok(existsSync(join(storagePath, ENDPOINT_MAP_FILE)));

        await session.client.request({
            message_id: "f4",
            command: "factory_reset",
            args: { preserveEndpointNumbers: false },
        }, RESET_TIMEOUT_MS);
        const gone = !existsSync(join(storagePath, ENDPOINT_MAP_FILE));
        await session.close();

        assert.ok(gone, "the map must go when the map is what was corrupt");
    });

    it("clears the commissioning witness, so the reset does not refuse to itself", async () => {
        // Without this the very next start would see witness-says-paired and
        // stack-says-no-fabrics — the fabric-storage-lost signature — and refuse
        // to serve anything, caused by the reset the user had just asked for.
        const storagePath = storage();
        const session = await boot(storagePath, "2026-08-01T00:00:00.000Z");
        // It refuses at first, exactly as it should with that witness and no fabrics.
        assert.equal(session.bridge.endpointMapRefusal(), RefuseReason.fabricStorageLost);
        await session.client.request({ message_id: "f5", command: "rebuild_endpoint_map", args: {} });

        await session.client.request({
            message_id: "f6",
            command: "factory_reset",
            args: { preserveEndpointNumbers: true },
        }, RESET_TIMEOUT_MS);
        await session.close();

        const identity = JSON.parse(readFileSync(join(storagePath, "identity.json"), "utf8"));
        assert.equal(identity.commissionedAt, undefined);
        const restarted = await boot(storagePath);
        const refusal = restarted.bridge.endpointMapRefusal();
        await restarted.close();
        assert.equal(refusal, undefined);
    });

    it("leaves a fresh commissionable pairing state behind (§3.10's whole point)", async () => {
        // The user-visible outcome, and nothing asserted it: the reset exists so
        // the bridge can be paired again, and a node that wiped its credentials
        // but stopped advertising would have "succeeded" identically.
        const storagePath = storage();
        const session = await boot(storagePath);
        await attach(session.client, "f7");

        await session.client.request({
            message_id: "f8",
            command: "factory_reset",
            args: { preserveEndpointNumbers: true },
        }, RESET_TIMEOUT_MS);
        const pairing = await session.client.request({ message_id: "f9", command: "get_pairing", args: {} });
        await session.close();

        const report = pairing.result as {
            commissioned: boolean;
            windowOpen: boolean;
            manualPairingCode: string | null;
            qrPairingCode: string | null;
        };
        assert.equal(report.commissioned, false);
        assert.equal(report.windowOpen, true, "a reset bridge must be advertising again");
        assert.ok(report.manualPairingCode, "and it must hand back a usable code");
        assert.match(String(report.qrPairingCode), /^MT:/);
    });

    it("is REFUSED while the node is refusing — §3.11 is the exit, not this", async () => {
        // The design call behind RECOVERY_COMMANDS, pinned. `factory_reset` is
        // arguably an exit from a corrupt map, but it is the destructive one:
        // it drops every ecosystem pairing, which §3.11 does not, and §3.11
        // already exits every refusal state. A user staring at a scary error
        // must not be offered the bigger hammer as an alternative to the
        // smaller one that works.
        const storagePath = storage();
        const session = await boot(storagePath, "2026-08-01T00:00:00.000Z");
        assert.equal(session.bridge.endpointMapRefusal(), RefuseReason.fabricStorageLost);

        const refused = await session.client.request({
            message_id: "f10",
            command: "factory_reset",
            args: { preserveEndpointNumbers: true },
        }, RESET_TIMEOUT_MS);

        assert.equal(refused.error_code, ErrorCode.endpointMapInvalid);
        assert.equal(session.bridge.endpointMapRefusal(), RefuseReason.fabricStorageLost);

        // And the documented sequence — rebuild, attach, then reset — works.
        await session.client.request({ message_id: "f10a", command: "rebuild_endpoint_map", args: {} });
        await attach(session.client, "f10c");
        const reset = await session.client.request({
            message_id: "f10b",
            command: "factory_reset",
            args: { preserveEndpointNumbers: true },
        }, RESET_TIMEOUT_MS);
        await session.close();
        assert.deepEqual(reset.result, {});
    });

    it("verifies the witness is really gone before reporting completion", async () => {
        const storagePath = storage();
        const session = await boot(storagePath, "2026-08-01T00:00:00.000Z");
        await session.client.request({ message_id: "f11", command: "rebuild_endpoint_map", args: {} });
        await attach(session.client, "f11a");

        await session.client.request({
            message_id: "f12",
            command: "factory_reset",
            args: { preserveEndpointNumbers: true },
        }, RESET_TIMEOUT_MS);
        const status = await session.client.request({ message_id: "f13", command: "get_status", args: {} });
        await session.close();

        // §4.3 `warnings`: a witness that survived the erase is the exact
        // fabricStorageLost signature, so it must be reported, not assumed.
        assert.deepEqual((status.result as { warnings: string[] }).warnings, []);
        assert.equal(
            JSON.parse(readFileSync(join(storagePath, "identity.json"), "utf8")).commissionedAt,
            undefined,
        );
    });
});

describe("factory_reset (preserve: true) voids the map instead of drift-checking it (issue #140)", () => {
    it("marks every entry VOID and logs the adoption message, not the old §3.11 remedy", async () => {
        const storagePath = storage();
        const logged: string[] = [];
        const bridge = new BridgeNode(
            { storagePath, matterPort: 0, wsPort: 0, mdnsInterface: LOOPBACK },
            { ...IDENTITY },
            BRIDGE_VERSION,
            message => logged.push(message),
        );
        await bridge.start();
        try {
            await bridge.reconcile(ENDPOINTS as never, false);
            const before = readMap(storagePath);
            assert.ok(Object.keys(before.endpoints).length > 0, "sanity: something was recorded");

            await bridge.factoryReset(true);

            const after = readMap(storagePath);
            for (const [uniqueId, record] of Object.entries(before.endpoints)) {
                assert.deepEqual(
                    after.endpoints[uniqueId],
                    { ...record, numberVoid: true },
                    "the reset erased matter.js's own allocation, so the witness must be voided, not left standing",
                );
            }
            assert.ok(
                logged.some(line => line.includes("now VOID")),
                `expected the new voiding log line, got: ${logged.join("\n")}`,
            );
            // #140's whole complaint: this remedy sent the user to a §3.11
            // rebuild the plugin refuses on a healthy node.
            assert.ok(
                !logged.some(line => line.includes("rebuild the map (§3.11) to accept it")),
                "the old drift-and-rebuild-remedy line must be gone",
            );
        } finally {
            await bridge.close();
        }
    });

    it("tells the truth when the VOID markers cannot reach disk, instead of claiming success", async t => {
        // ⊗ `voidNumbers`'s boolean return used to be discarded here, so a
        // failed write still logged "its numbers are now VOID ... a §3.11
        // rebuild is not needed" — over markers that existed in memory only.
        // A crash before the next successful persist would have brought back
        // #140's forever-drift report after the user was told it was fixed.
        if (process.getuid?.() === 0) {
            t.skip("root ignores directory permissions");
            return;
        }
        const storagePath = storage();
        const logged: string[] = [];
        const bridge = new BridgeNode(
            { storagePath, matterPort: 0, wsPort: 0, mdnsInterface: LOOPBACK },
            { ...IDENTITY },
            BRIDGE_VERSION,
            message => logged.push(message),
        );
        await bridge.start();
        try {
            await bridge.reconcile(ENDPOINTS as never, false);

            chmodSync(storagePath, 0o500);
            try {
                await bridge.factoryReset(true);
            } finally {
                chmodSync(storagePath, 0o700);
            }

            assert.ok(
                logged.some(line => line.includes("VOID markers could NOT be written")),
                `expected the write-failure branch, got: ${logged.join("\n")}`,
            );
            assert.ok(
                !logged.some(line => line.includes("its numbers are now VOID")),
                "the success message must not fire over an unwritten baseline",
            );
        } finally {
            await bridge.close();
        }
    });
});

describe("noteLastFabricGone voids the endpoint map too (issue #140)", () => {
    it("marks every entry VOID for the same reason as a preserving factory reset", async () => {
        // The last-fabric self-reset (§3.9's last unpair, or an ecosystem
        // removing us) drives matter.js to erase itself exactly as `erase()`
        // does, so `noteLastFabricGone` carries the same obligation. Reached
        // directly, the way `noteFabrics never swallows the read` below reaches
        // its private method: a real self-reset cannot be manufactured without
        // a real commissioner.
        const storagePath = storage();
        writeFileSync(
            join(storagePath, ENDPOINT_MAP_FILE),
            JSON.stringify({
                version: ENDPOINT_MAP_VERSION,
                endpoints: {
                    [uniqueIdFor(KITCHEN)]: { number: 2, role: "onOffLight", label: "Kitchen Lamp" },
                },
            }),
        );
        const witness = "2026-08-01T00:00:00.000Z";
        const bridge = new BridgeNode(
            { storagePath, matterPort: 0, wsPort: 0, mdnsInterface: LOOPBACK },
            { ...IDENTITY, commissionedAt: witness },
            BRIDGE_VERSION,
            () => {},
        );
        await bridge.start();
        try {
            assert.equal(
                bridge.endpointMapRefusal(),
                RefuseReason.fabricStorageLost,
                "sanity: a witness with no real fabric must be refusing",
            );

            (bridge as unknown as { noteLastFabricGone(): void }).noteLastFabricGone();

            assert.deepEqual(readMap(storagePath).endpoints, {
                [uniqueIdFor(KITCHEN)]: {
                    number: 2,
                    role: "onOffLight",
                    label: "Kitchen Lamp",
                    numberVoid: true,
                },
            });
        } finally {
            await bridge.close();
        }
    });
});

describe("the drift check runs on every path that can move a number", () => {
    it("runs after a reconcile that part-applied (one device failed, #379)", async () => {
        // A part-applied reconcile has still CREATED endpoints, and those are exactly the
        // numbers most worth checking. Since #379 this path RESOLVES (it used to throw), so
        // this pins the success path; the throwing path is pinned by the next test.
        const storagePath = storage();
        const session = await boot(storagePath);
        try {
            // Since #379 the reconcile RESOLVES and names the device; the
            // detector must still run over what was built.
            const status = await session.bridge.reconcile(
                    [
                        ENDPOINTS[0]!,
                        // A label past Matter's NodeLabel limit: the registry
                        // builds the first endpoint, then throws while building
                        // this one. A bad *role* would not do — `reconcileNow`
                        // validates every role up front, so nothing is created
                        // and there is no part-applied set to check.
                        { ...ENDPOINTS[1]!, label: "x".repeat(300) },
                    ] as never,
                    false,
                );
            assert.deepEqual(status.failedEndpoints.map(f => [f.indigoDeviceId, f.stage]), [
                [(ENDPOINTS[1] as { indigoDeviceId: number }).indigoDeviceId, "create"],
            ]);

            // The first endpoint IS there, and `driftChecked` is the observable.
            assert.equal(session.bridge.getStatus().endpointCount, 1, "the reconcile must have part-applied");
            assert.equal(
                session.bridge.getStatus().driftChecked,
                true,
                "the failed reconcile must still have run the detector",
            );
        } finally {
            await session.close();
        }
    });

    it("runs after a reconcile that THROWS (every operation failed, #379), because the check is in a `finally`", async () => {
        // The `finally` in `BridgeNode.reconcile` is load-bearing and nothing held it there. Since
        // #379 the only reconciles that throw after the registry has been asked to mutate are an
        // unexpected failure and the "every operation failed" / unhealthy-bridge verdicts, so
        // that is what forces the throw here; `checkDrift` is counted rather than inferred.
        const session = await boot(storage());
        try {
            const bridge = session.bridge as unknown as { checkDrift: () => void };
            const real = bridge.checkDrift.bind(bridge);
            let calls = 0;
            bridge.checkDrift = () => {
                calls += 1;
                real();
            };
            await assert.rejects(
                session.bridge.reconcile(
                    [
                        { ...ENDPOINTS[0]!, label: "x".repeat(300) },
                        { ...ENDPOINTS[1]!, label: "x".repeat(300) },
                    ] as never,
                    false,
                ),
                /all 2 operations failed/,
            );
            assert.equal(calls, 1, "the drift check must still run after a throwing reconcile");
        } finally {
            await session.close();
        }
    });

    it("runs after a remove, not only after a create", async () => {
        // §3.3 was the one operation that reshapes the live set and never
        // looked, so a surviving endpoint whose number had moved stayed
        // unreported until something else happened to create one.
        //
        // The observable is the drift being RECOMPUTED rather than
        // `driftChecked` flipping: an empty comparison no longer claims to have
        // checked anything (§4.3), so a remove on a node that never attached —
        // which is what this test used to do — verifies nothing at all now.
        // Poisoning one number and watching the removal clear the report is the
        // same assertion against a live set that actually exists.
        const storagePath = storage();
        writeFileSync(
            join(storagePath, ENDPOINT_MAP_FILE),
            JSON.stringify({ version: 1, endpoints: { [uniqueIdFor(LOUNGE)]: 99 } }),
        );
        const session = await boot(storagePath);
        try {
            assert.equal(session.bridge.getStatus().driftChecked, false, "nothing checked yet");
            await attach(session.client, "d1");
            assert.equal(session.bridge.getStatus().drift.length, 1, "the poisoned number must be reported");

            await session.bridge.removeEndpoint(LOUNGE);

            assert.deepEqual(
                session.bridge.getStatus().drift,
                [],
                "remove_endpoint must re-run the detector, not leave the last answer standing",
            );
            assert.equal(session.bridge.getStatus().driftChecked, true);
        } finally {
            await session.close();
        }
    });

    it("raises no drift when a role change re-creates an endpoint", async () => {
        // §3.3 retains the allocation, so a remove-then-add restores the same
        // number. The retention is pinned by registry.test.ts; the *absence* of
        // a drift event was not, and a regression there would tell every user
        // their accessories had swapped identities on an ordinary role edit.
        const storagePath = storage();
        const session = await boot(storagePath);
        try {
            await attach(session.client, "d2");
            await session.bridge.removeEndpoint(KITCHEN);
            await session.bridge.upsertEndpoint({ ...ENDPOINTS[0]!, role: "dimmableLight" } as never);

            assert.deepEqual(session.bridge.getStatus().drift, []);
        } finally {
            await session.close();
        }
    });
});

describe("the E5 migration bootstrap, on a node (PRD §7, §4.3)", () => {
    it("adopts a baseline and serves when a commissioned bridge has no map at all", async () => {
        // ⊗ Skipping the bootstrap leaves a commissioned bridge serving with no
        // baseline whatsoever: `driftChecked` never becomes meaningful, and the
        // one fault this milestone exists to catch — matter.js's own allocation
        // being lost — has nothing to be compared against, forever.
        const storagePath = storage();
        const session = await bootPosed(storagePath, { commissioned: true });
        try {
            assert.equal(session.bridge.endpointMapRefusal(), undefined, "the upgrade path must SERVE");
            assert.equal(migrationLines(session.logged).length, 1, session.logged.join("\n"));
            // The baseline is empty and on disk: the first reconcile fills it
            // from the live set, which IS matter.js's persisted allocation.
            assert.deepEqual(readMap(storagePath), { version: ENDPOINT_MAP_VERSION, endpoints: {} });
        } finally {
            await session.close();
        }
    });

    it("leaves a map that IS there completely alone", async () => {
        // ⊗ Bootstrapping on `commissioned` alone re-seeds an empty baseline
        // over a good map on EVERY start — which does not renumber anything,
        // and is far worse than that: it silently throws away the only record
        // of what the numbers were, so the storage loss it exists to detect
        // becomes undetectable on the very next boot.
        const storagePath = storage();
        // A v1 (numbers-only) file on purpose: the migration path must leave a
        // legacy map exactly as it found it too.
        const existing: EndpointMapFileV1 = { version: 1, endpoints: { [uniqueIdFor(KITCHEN)]: 7 } };
        writeFileSync(join(storagePath, ENDPOINT_MAP_FILE), JSON.stringify(existing));

        const session = await bootPosed(storagePath, { commissioned: true });
        try {
            // The file itself, not just the log line: a re-seed writes a
            // perfectly valid map and logs a perfectly reassuring line.
            assert.deepEqual(readMap(storagePath), existing as unknown as EndpointMapFile);
            assert.deepEqual(migrationLines(session.logged), []);
        } finally {
            await session.close();
        }
    });

    it("says nothing about a migration on a bridge that has never been paired", async () => {
        // ⊗ A never-commissioned bridge has no map because it has never needed
        // one. Announcing a MIGRATION there tells every fresh install that
        // something was recovered, which is the log line a user reads when they
        // are trying to work out whether their accessories moved.
        const storagePath = storage();
        const session = await bootPosed(storagePath, { commissioned: false });
        try {
            assert.equal(session.bridge.endpointMapRefusal(), undefined);
            assert.deepEqual(migrationLines(session.logged), []);
            assert.ok(!existsSync(join(storagePath, ENDPOINT_MAP_FILE)), "and it writes no baseline");
        } finally {
            await session.close();
        }
    });

    it("does not claim the migration happened when the baseline could not be written", async t => {
        if (process.getuid?.() === 0) {
            t.skip("root ignores directory permissions");
            return;
        }
        // ⊗ The MIGRATION line is written before the answer is known, and
        // `seed()`'s return was dropped on the floor — so a bridge that could
        // not write the baseline reported the migration as done, and the next
        // start bootstrapped again over a log that said it never needed to.
        const storagePath = storage();
        // One clean run first, so matter.js's own storage subdirectory already
        // exists: the read-only directory below must block OUR new file, not
        // the Matter stack's startup.
        await (await bootPosed(storagePath, { commissioned: true })).close();
        rmSync(join(storagePath, ENDPOINT_MAP_FILE));

        chmodSync(storagePath, 0o500);
        try {
            const session = await bootPosed(storagePath, { commissioned: true });
            try {
                assert.equal(migrationLines(session.logged).length, 2, session.logged.join("\n"));
                assert.ok(
                    session.logged.some(line => line.startsWith("MIGRATION NOT RECORDED")),
                    session.logged.join("\n"),
                );
                assert.ok(!existsSync(join(storagePath, ENDPOINT_MAP_FILE)));
            } finally {
                await session.close();
            }
        } finally {
            chmodSync(storagePath, 0o700);
        }
    });

    it("surfaces a commissioning witness that could not be written as a §4.3 warning", async () => {
        // ⊗ Two mutations live here: `applyWitness` recording the failure as a
        // *cleared* warning, and `noteCommissioningWitness` taking the identity
        // back without going through it at all. Either way the bridge comes up
        // looking healthy while the witness that arms PRD §7's refuse-to-start
        // is quietly absent — and nobody finds out until the fabric storage is
        // lost and nothing refuses.
        const storagePath = storage();
        // A directory where identity.json goes: the atomic write's `rename`
        // cannot land on it, which is a write failure the node must survive.
        mkdirSync(join(storagePath, "identity.json"));

        const session = await bootPosed(storagePath, { commissioned: true });
        try {
            const warnings = session.bridge.getStatus().warnings;
            assert.ok(
                warnings.some(warning => warning.includes("Could not record the commissioning marker")),
                `expected the witness failure in warnings, got ${JSON.stringify(warnings)}`,
            );
        } finally {
            await session.close();
        }
    });
});

describe("§3.11 on a bridge that is still paired", () => {
    it("leaves the commissioning witness alone while fabrics remain", async () => {
        // ⊗ The witness is cleared by a rebuild only when the fabrics are
        // already gone — that is the user accepting a loss. Clearing it
        // unconditionally disarms PRD §7's refuse-to-start on a bridge that is
        // still paired: the NEXT time matter.js's storage vanishes there is no
        // evidence it was ever commissioned, so the node serves happily and
        // duplicates every accessory in every ecosystem.
        const storagePath = storage();
        const witness = "2026-08-01T00:00:00.000Z";
        writeFileSync(join(storagePath, "identity.json"), JSON.stringify({ ...IDENTITY, commissionedAt: witness }));

        const session = await bootPosed(storagePath, { commissioned: true, commissionedAt: witness });
        try {
            assert.equal(session.bridge.endpointMapRefusal(), undefined);

            await session.bridge.rebuildEndpointMap();

            const onDisk = JSON.parse(readFileSync(join(storagePath, "identity.json"), "utf8"));
            assert.equal(onDisk.commissionedAt, witness, "a rebuild must not un-witness a live pairing");
        } finally {
            await session.close();
        }
    });
});

describe("refuse-to-start: previously commissioned, fabric storage gone (PRD §7)", () => {
    it("refuses to create a single endpoint, and says which remedy applies", async () => {
        const storagePath = storage();
        const session = await boot(storagePath, "2026-08-01T00:00:00.000Z");
        try {
            assert.equal(session.bridge.endpointMapRefusal(), RefuseReason.fabricStorageLost);

            const { status: refused } = await attach(session.client, "r1");

            assert.equal(refused.error_code, ErrorCode.endpointMapInvalid);
            assert.match(String(refused.details), /Matter fabric storage is gone/);
            // The claim that matters: nothing was created. A node that served
            // endpoints here would re-create every accessory in every paired
            // ecosystem under fresh numbers.
            const status = await session.client.request({ message_id: "r2", command: "get_status", args: {} });
            assert.equal((status.result as { endpointCount: number }).endpointCount, 0);
            assert.ok(!existsSync(join(storagePath, ENDPOINT_MAP_FILE)));
        } finally {
            await session.close();
        }
    });

    it("serves normally after the user confirms the rebuild, and stays served after a restart", async () => {
        const storagePath = storage();
        const first = await boot(storagePath, "2026-08-01T00:00:00.000Z");
        await first.client.request({ message_id: "r3", command: "rebuild_endpoint_map", args: {} });
        const { status: served } = await attach(first.client, "r4");
        await first.close();

        assert.equal((served.result as { endpointCount: number }).endpointCount, 2);

        // The witness is cleared by the rebuild, so the acknowledged loss is not
        // re-litigated on every subsequent start.
        const second = await boot(storagePath);
        const refusal = second.bridge.endpointMapRefusal();
        const again = await attach(second.client, "r5");
        await second.close();

        assert.equal(refusal, undefined);
        assert.deepEqual(driftOf(again.status), []);
    });
});

describe("refusing for an unusable identity is a different refusal (E5 R4)", () => {
    /** Reach the private refusal directly: it needs no Matter stack to speak. */
    function refusalLineFor(reason: string): string {
        const logged: string[] = [];
        const bridge = new BridgeNode(
            { storagePath: storage(), matterPort: 0, wsPort: 0, mdnsInterface: LOOPBACK },
            { ...IDENTITY },
            BRIDGE_VERSION,
            message => logged.push(message),
        );
        (bridge as unknown as { refuse(reason: string): void }).refuse(reason);
        assert.equal(logged.length, 1, logged.join("\n"));
        return logged[0]!;
    }

    it("does not send the user to rebuild the map, which cannot fix it", () => {
        // ⊗ One remedy sentence was printed for every reason, and for this one
        // it names the single command guaranteed to refuse them: §3.11 THROWS
        // on `identityUnreadable` by design, because rebuilding the map would
        // leave the bridge serving under a SerialNumber no paired ecosystem has
        // ever seen. Following the log line got the user nowhere and left the
        // file that actually needs restoring unmentioned.
        const line = refusalLineFor(RefuseReason.identityUnreadable);

        assert.match(line, /REFUSING to serve endpoints/);
        assert.doesNotMatch(line, /§3\.11/);
        assert.doesNotMatch(line, /map is rebuilt/);
        assert.match(line, /identity\.json\.unreadable-<stamp>/);
        assert.match(line, /restart/);
    });

    it("still sends a map refusal to §3.11, which is where that one is fixed", () => {
        // #132: the remedy used to promise the rebuild WILL duplicate
        // accessories. It cannot — it renumbers nothing; any duplication
        // belongs to the storage loss that caused the refusal.
        const line = refusalLineFor(RefuseReason.mapUnreadable);

        assert.match(line, /endpoint map is unreadable/);
        assert.match(line, /BRIDGE_PROTOCOL §3\.11/);
        assert.match(line, /renumbers nothing/);
    });

    it("carries a refusal decided before the node existed all the way in", async () => {
        // ⊗ `main.ts` takes the identity decision before this object can be
        // built, because loading the identity is what would overwrite it. The
        // constructor argument is the only route that reason has into the node,
        // and dropping the hand-off leaves a bridge that refuses silently —
        // with nothing in the launchd log to say why anything stopped working.
        const storagePath = storage();
        const logged: string[] = [];
        const bridge = new BridgeNode(
            { storagePath, matterPort: 0, wsPort: 0, mdnsInterface: LOOPBACK },
            { ...IDENTITY },
            BRIDGE_VERSION,
            message => logged.push(message),
            RefuseReason.identityUnreadable,
        );
        await bridge.start();
        try {
            assert.equal(bridge.endpointMapRefusal(), RefuseReason.identityUnreadable);
            assert.ok(
                logged.some(line => line.startsWith("REFUSING to serve endpoints")),
                `the refusal never reached the log: ${logged.join("\n")}`,
            );
        } finally {
            await bridge.close();
        }
    });
});

describe("the §4.3 warnings channel actually reaches the plugin", () => {
    it("puts an endpoint-map write failure on the wire, not just in the store", async t => {
        if (process.getuid?.() === 0) {
            t.skip("root ignores directory permissions");
            return;
        }
        // ⊗ Nothing read this channel end to end: every assertion on `warnings`
        // was that it is EMPTY, so dropping either half of the merge in
        // `getStatus` — the node's own identity warnings or the endpoint map's —
        // passed the whole suite. `warnings` is the only channel that reaches a
        // user in this milestone; the node's other one is a stdout nobody is
        // watching.
        const storagePath = storage();
        const session = await boot(storagePath);
        // After `start()`: matter.js creates its own storage subdirectory under
        // this path, and it must be allowed to. What the read-only directory
        // blocks is OUR new file — the endpoint map's temp-plus-rename write.
        chmodSync(storagePath, 0o500);
        try {
            await attach(session.client, "w1");

            const status = await session.client.request({ message_id: "w2", command: "get_status", args: {} });
            const warnings = (status.result as { warnings: string[] }).warnings;

            assert.ok(
                warnings.some(warning => warning.includes("Could not write the endpoint map")),
                `expected the write failure on the wire, got ${JSON.stringify(warnings)}`,
            );
            // §4.3: an unwritten baseline has verified nothing durable.
            assert.equal((status.result as { driftChecked: boolean }).driftChecked, false);
        } finally {
            chmodSync(storagePath, 0o700);
            await session.close();
        }
    });
});

describe("factory_reset tells the truth about what it could not do (§3.10)", () => {
    it("warns that the witness could not be VERIFIED when identity.json is unreadable", async () => {
        // ⊗ The verification read answers `undefined` both for "the file is
        // gone, so the witness certainly is" and for "the file is there and I
        // cannot parse it" — so a reset over a corrupt identity reported the
        // witness verified when nothing had been verified at all. If that file
        // does still carry `commissionedAt`, the next start refuses to serve
        // anything and blames lost fabric storage for the reset the user asked
        // for; being told is the difference between a two-minute fix and a
        // bridge that will not come back.
        const storagePath = storage();
        const session = await boot(storagePath);
        try {
            await attach(session.client, "v1");
            writeFileSync(join(storagePath, "identity.json"), "{ truncated", "utf8");

            await session.client.request(
                { message_id: "v2", command: "factory_reset", args: { preserveEndpointNumbers: true } },
                RESET_TIMEOUT_MS,
            );
            const status = await session.client.request({ message_id: "v3", command: "get_status", args: {} });

            const warnings = (status.result as { warnings: string[] }).warnings;
            assert.ok(
                warnings.some(warning => warning.includes("could NOT verify")),
                `expected an unverifiable-witness warning, got ${JSON.stringify(warnings)}`,
            );
            assert.ok(
                warnings.some(warning => warning.includes("identity.json")),
                "and it must name the file the user has to look at",
            );
        } finally {
            await session.close();
        }
    });

    it("says the endpoint map survived a discard it could not perform", async () => {
        // ⊗ `discard()` returns whether the file went, and `factoryReset`
        // ignored it before logging "Factory reset complete" — so a map that
        // outlived `preserveEndpointNumbers: false` was reported as discarded,
        // and the next start loaded it as a baseline for numbers that no longer
        // mean anything.
        const storagePath = storage();
        const logged: string[] = [];
        const bridge = new BridgeNode(
            { storagePath, matterPort: 0, wsPort: 0, mdnsInterface: LOOPBACK },
            { ...IDENTITY },
            BRIDGE_VERSION,
            message => logged.push(message),
        );
        await bridge.start();
        try {
            await bridge.reconcile(ENDPOINTS as never, false);
            assert.ok(existsSync(join(storagePath, ENDPOINT_MAP_FILE)));
            // A directory in its place: `unlinkSync` cannot remove it, which is
            // the shape of every real deletion failure (a locked file, a
            // read-only volume) without needing either.
            rmSync(join(storagePath, ENDPOINT_MAP_FILE));
            mkdirSync(join(storagePath, ENDPOINT_MAP_FILE));

            await bridge.factoryReset(false);

            assert.ok(
                logged.some(line => line.includes("endpoint map file survived the reset")),
                `the ignored discard failure never surfaced: ${logged.join("\n")}`,
            );
            assert.ok(
                bridge.getStatus().warnings.some(warning => warning.includes("Could not delete the endpoint map")),
                "§4.3: and the plugin has to be told, not just the log",
            );
        } finally {
            await bridge.close();
        }
    });
});

describe("noteFabrics never swallows the read it depends on (E5 S2)", () => {
    it("logs what a failed fabric read costs, and does not rethrow", () => {
        // ⊗ A bare `catch { return }` hid three things at once: the failure
        // itself, every §5 fabrics_changed / commissioned / decommissioned
        // event, and — worst because it is silent and delayed — the clearing of
        // `commissionedAt` when the last fabric leaves. A deliberate unpair
        // whose read failed here strands the witness, and the NEXT start refuses
        // to serve anything, reporting lost fabric storage for something the
        // user did on purpose.
        //
        // A node that was never started reproduces exactly the read this catch
        // exists for: `fabrics()` throws on a stack that is not there, which is
        // what the teardown paths hand it.
        const logged: string[] = [];
        const bridge = new BridgeNode(
            { storagePath: storage(), matterPort: 0, wsPort: 0, mdnsInterface: LOOPBACK },
            { ...IDENTITY },
            BRIDGE_VERSION,
            message => logged.push(message),
        );

        assert.doesNotThrow(() =>
            (bridge as unknown as { noteFabrics(change?: string): void }).noteFabrics("removed"),
        );

        assert.equal(logged.length, 1, logged.join("\n"));
        assert.match(logged[0]!, /Fabric list unavailable/);
        assert.match(logged[0]!, /commissioning witness has NOT been cleared/);
        assert.match(logged[0]!, /fabrics_changed/);
    });
});

/**
 * A subscription set shaped like matter.js's `BasicSet`.
 *
 * `SessionManager`'s own `sessions.added` observer (SessionManager.js:116)
 * hooks `subscriptions.added`/`.deleted`, so a bare `Set` makes it throw before
 * our handler is ever reached.
 */
function fakeSubscriptionSet(): Record<string, unknown> {
    const items = new Set<unknown>();
    const inert = { on: () => {}, off: () => {} };
    return {
        has: (item: unknown) => items.has(item),
        add: (item: unknown) => items.add(item),
        delete: (item: unknown) => items.delete(item),
        get size() {
            return items.size;
        },
        added: inert,
        deleted: inert,
    };
}

/**
 * A stand-in for matter.js's `NodeSession`.
 *
 * It has to satisfy every reactor already on `sessions.added`, not just ours,
 * because `Observable.emit` runs them in registration order and a throw from an
 * earlier one means our handler never runs at all:
 *
 * - `SessionManager`'s eviction check — skipped via `isInitiator: true`;
 * - `SessionManager`'s subscription hook (SessionManager.js:116) — needs
 *   `subscriptions.added`/`.deleted`, hence {@link fakeSubscriptionSet};
 * - `PeerSet.js:111` — skipped via a `NO_FABRIC` `peerAddress`;
 * - `PeerSet.js:119` — bails only when `fabric` is `undefined`, which is why
 *   these doubles carry none. Giving one a real index makes `PeerSet.for()`
 *   construct a `Peer`, which calls `fabricFor()` and throws
 *   `Fabric index #2 does not exist`. So these tests exercise
 *   `fabricIndexOf`'s no-fabric fallback (0) rather than its lookup; the
 *   lookup needs a genuinely commissioned node, which needs hardware — the
 *   same wall `PosedNode` above exists because of.
 * - `SessionsBehavior` — needs the display fields.
 */
function fakeSession(options: {
    id: number;
    peerNodeId: bigint;
    isPase?: boolean;
    throwOnPeerNodeId?: boolean;
}): Record<string, unknown> {
    const session: Record<string, unknown> = {
        id: options.id,
        isPase: options.isPase ?? false,
        via: `fake-${options.id}`,
        nodeId: 1n,
        fabric: undefined,
        peerAddress: { fabricIndex: 0, nodeId: options.peerNodeId },
        isClosed: false,
        isPeerActive: true,
        isInitiator: true,
        isClosing: false,
        closing: { on: () => {}, once: () => {}, off: () => {} },
        timestamp: 0,
        activeTimestamp: 0,
        subscriptions: fakeSubscriptionSet(),
    };
    if (options.throwOnPeerNodeId) {
        // The point of this one: a handler that throws must mark the detector
        // broken rather than escape into matter.js's observable.
        Object.defineProperty(session, "peerNodeId", {
            get: () => { throw new Error("peerNodeId is unreadable"); },
        });
    } else {
        session.peerNodeId = options.peerNodeId;
    }
    return session;
}

/**
 * Issue #286 review B — drive the WIRED callbacks, not the detector.
 *
 * `churn.test.ts` proves the decision and `boot()` proves the observables exist,
 * but between them sat seven mutations nothing would have caught: inverting the
 * `isPase` filter, inverting or deleting the add/delete discrimination,
 * hard-coding `wasTerminated`, breaking the `session.id` plumbing, formatting
 * the peer id in decimal, and dropping either half of the `#warnings`
 * bookkeeping. These emit synthetic sessions through the real SessionManager
 * observables, which is the only way to reach that code.
 */
describe("the wired churn callbacks (issue #286)", () => {
    /** Where `node.ts` hangs its handlers. */
    function sessionsOf(bridge: BridgeNode): {
        added: { emit: (session: unknown) => void };
        deleted: { emit: (session: unknown) => void };
        subscriptionsChanged: { emit: (session: unknown, subscription: unknown) => void };
    } {
        const manager = bridge.server.env.get(SessionManager) as unknown as {
            sessions: { added: { emit: (s: unknown) => void }; deleted: { emit: (s: unknown) => void } };
            subscriptionsChanged: { emit: (s: unknown, sub: unknown) => void };
        };
        return {
            added: manager.sessions.added,
            deleted: manager.sessions.deleted,
            subscriptionsChanged: manager.subscriptionsChanged,
        };
    }

    /** A terminated subscription leaving `session` — the deletion direction. */
    function terminatedDeletion(
        events: ReturnType<typeof sessionsOf>,
        session: Record<string, unknown>,
    ): void {
        // NOT in session.subscriptions, which is what makes it a delete.
        events.subscriptionsChanged.emit(session, { isTerminated: true });
    }

    it("turns real session + subscription events into an ACTIVE verdict", async () => {
        const session = await boot(storage());
        try {
            const events = sessionsOf(session.bridge);
            // Two sessions for one peer: the pile the deletion arm requires.
            const first = fakeSession({ id: 9001, peerNodeId: 0x41869fbd537ef01n });
            const second = fakeSession({ id: 9002, peerNodeId: 0x41869fbd537ef01n });
            events.added.emit(first);
            events.added.emit(second);
            for (let i = 0; i < 3; i++) {
                terminatedDeletion(events, first);
            }

            const status = session.bridge.getStatus();
            assert.equal(status.subscriptionChurn.active, true);
            assert.deepEqual(status.subscriptionChurn.peers.map(peer => peer.peerNodeId), ["41869fbd537ef01"],
                "hex, as matter.js logs it — decimal would not match the evidence a user is reading");
            assert.equal(status.subscriptionChurn.peers[0]?.fabricIndex, 0,
                "the no-fabric fallback — see fakeSession for why a real index is unreachable here");
            assert.equal(status.subscriptionChurn.peers[0]?.liveSessions, 2);
            assert.equal(status.subscriptionChurn.peers[0]?.invalidDeletions, 3);

            // The prose half must ride along, and must be the real text.
            assert.deepEqual(status.warnings, [churnWarning(status.subscriptionChurn)]);

            // …and must be withdrawn when the pile is reaped.
            events.deleted.emit(first);
            events.deleted.emit(second);
            const after = session.bridge.getStatus();
            assert.equal(after.subscriptionChurn.active, false);
            assert.deepEqual(after.warnings, [], "a cleared fault must stop being reported");
        } finally {
            await session.close();
        }
    });

    it("counts neither PASE sessions nor subscription ADDS", async () => {
        const session = await boot(storage());
        try {
            const events = sessionsOf(session.bridge);
            // PASE is commissioning, not a controller subscription.
            for (let i = 0; i < 6; i++) {
                events.added.emit(fakeSession({ id: 9100 + i, peerNodeId: 0x1234n, isPase: true }));
            }
            // An ADD is a subscription still present in the session's set.
            const live = fakeSession({ id: 9200, peerNodeId: 0x5678n });
            const other = fakeSession({ id: 9201, peerNodeId: 0x5678n });
            events.added.emit(live);
            events.added.emit(other);
            for (let i = 0; i < 6; i++) {
                const subscription = { isTerminated: true };
                (live.subscriptions as { add: (item: unknown) => void }).add(subscription);
                events.subscriptionsChanged.emit(live, subscription);
            }

            const churn = session.bridge.getStatus().subscriptionChurn;
            assert.equal(churn.checked, true);
            assert.equal(churn.active, false,
                "six PASE sessions and six subscription adds are not churn");
        } finally {
            await session.close();
        }
    });

    it("counts only TERMINATED deletions, not clean unsubscribes", async () => {
        const session = await boot(storage());
        try {
            const events = sessionsOf(session.bridge);
            const first = fakeSession({ id: 9300, peerNodeId: 0xabcn });
            events.added.emit(first);
            events.added.emit(fakeSession({ id: 9301, peerNodeId: 0xabcn }));
            for (let i = 0; i < 6; i++) {
                events.subscriptionsChanged.emit(first, { isTerminated: false });
            }

            assert.equal(session.bridge.getStatus().subscriptionChurn.active, false);
        } finally {
            await session.close();
        }
    });

    it("marks the detector broken when a handler throws, and says so on the warnings channel", async () => {
        const session = await boot(storage());
        try {
            const events = sessionsOf(session.bridge);
            assert.equal(session.bridge.getStatus().subscriptionChurn.checked, true, "healthy first");

            assert.doesNotThrow(
                () => events.added.emit(fakeSession({ id: 9400, peerNodeId: 0n, throwOnPeerNodeId: true })),
                "a throw must never escape into matter.js's observable",
            );

            const status = session.bridge.getStatus();
            assert.equal(status.subscriptionChurn.checked, false,
                "a detector that dropped an event cannot claim to have checked");
            // Review C: broke mid-flight, so the channel must confess it.
            assert.equal(status.warnings.length, 1, status.warnings.join("\n"));
            assert.match(status.warnings[0]!, /Subscription-churn detection FAILED/);
            assert.match(status.warnings[0]!, /Restart the Matter bridge node/);
        } finally {
            await session.close();
        }
    });
});

describe("subscription-churn detection reaches get_status (issue #286)", () => {
    it("a real started node reports the session layer as CHECKED and quiet", async () => {
        // The wiring half of #286: `churn.test.ts` owns the thresholds, but
        // only a live ServerNode can say whether the observables it hangs off
        // are actually there in matter.js 0.17.8.
        const session = await boot(storage());
        try {
            assert.deepEqual(session.bridge.getStatus().subscriptionChurn, {
                checked: true,
                active: false,
                peers: [],
            });
        } finally {
            await session.close();
        }
    });

    it("reports checked:false — not a quiet all-clear — when the wiring fails", async () => {
        const logged: string[] = [];
        const bridge = new ChurnBlindNode(
            { storagePath: storage(), matterPort: 0, wsPort: 0, mdnsInterface: LOOPBACK },
            { ...IDENTITY },
            BRIDGE_VERSION,
            message => logged.push(message),
        );
        await bridge.start();
        try {
            const status = bridge.getStatus();
            assert.equal(status.subscriptionChurn.checked, false,
                "a session layer nobody is watching must never be reported as a quiet one");
            assert.equal(status.subscriptionChurn.active, false);
            assert.deepEqual(status.subscriptionChurn.peers, []);
            assert.deepEqual(status.warnings, [],
                "…and it must not raise a notice about churn it could not have seen");
            assert.ok(
                logged.some(line => line.includes("Subscription-churn detection could not be wired")),
                logged.join("\n"),
            );
        } finally {
            await bridge.close();
        }
    });
});

/**
 * A `NodeSession` double for the issue #283 session-hygiene wiring tests.
 *
 * Unlike the churn section's `fakeSession()` + `events.added.emit(...)`
 * pattern, session hygiene reads the REAL live set (`sessions.sessions`,
 * iterated by `pollHygiene`/`sweepSuperseded`), so these are `.add()`-ed to
 * it instead — which is safe for the same reason `fakeSession`'s own
 * docstring already establishes: `BasicSet.add()` fires the identical
 * `.added` observable `.emit()` does (`Set.ts`'s `add()` ends with
 * `this.#added?.emit(created)`), so every reactor `fakeSession` was built to
 * survive runs either way. `.add()` additionally makes the fake genuinely
 * enumerable via `for...of sessions.sessions`, which `pollHygiene` and
 * `sweepSuperseded` both need and `.emit()` alone does not provide.
 *
 * `createdAt`/`activeTimestamp` default to "now" — `fakeSession`'s own
 * defaults (`activeTimestamp: 0`, no `createdAt` at all) would otherwise
 * read as hours old in tests that are not about age.
 */
function hygieneSession(
    liveSessions: { delete: (item: NodeSession) => boolean },
    options: {
        id: number;
        peerNodeId: bigint;
        createdAt?: number;
        activeTimestamp?: number;
        subscriptionCount?: number;
    },
): Record<string, unknown> & { forceCloseCount: number } {
    const session = fakeSession({ id: options.id, peerNodeId: options.peerNodeId }) as Record<string, unknown> & {
        forceCloseCount: number;
    };
    session.createdAt = options.createdAt ?? Date.now();
    session.activeTimestamp = options.activeTimestamp ?? Date.now();
    const subscriptions = session.subscriptions as { add: (item: unknown) => void };
    for (let i = 0; i < (options.subscriptionCount ?? 0); i++) {
        subscriptions.add({});
    }
    session.forceCloseCount = 0;
    // Real `initiateForceClose` raises no session-teardown handshake with the
    // peer (§0(l)) — this double models the shape that matters here:
    // synchronous, no await, so by the time `node.ts`'s fire-and-forget
    // caller's `.then`/`.catch` are attached the removal has already
    // happened, matching what a real force-close achieves (removal from
    // `SessionManager`'s live set).
    session.initiateForceClose = async () => {
        session.forceCloseCount++;
        session.isClosing = true;
        liveSessions.delete(session as unknown as NodeSession);
    };
    return session;
}

/**
 * Flush the microtask queue (via a macrotask boundary, for safety regardless
 * of how many `.then()` hops `closeSession`'s promise chain takes) so its
 * now-deferred `#hygieneClosed[reason]++` (issue #283 review, Finding 2 — it
 * only counts once `initiateForceClose` actually SETTLES) has landed before a
 * test reads `sessionHygiene.closed`. `hygieneSession`'s own
 * `initiateForceClose` above resolves with no internal `await`, so the
 * synchronous side effects (`forceCloseCount`, `isClosing`, removal from the
 * live set) are visible immediately — only the COUNT needs this.
 */
async function flushHygiene(): Promise<void> {
    await new Promise(resolve => setTimeout(resolve, 0));
}

describe("the wired session-hygiene superseded sweep (issue #283 Finding 2)", () => {
    it("closes the peer's older session when it opens a new one, and never touches another peer's", async () => {
        const session = await boot(storage());
        try {
            const manager = session.bridge.server.env.get(SessionManager);
            const peerOld = hygieneSession(manager.sessions, { id: 9500, peerNodeId: 0x41869fbd537ef01n });
            const otherPeer = hygieneSession(manager.sessions, { id: 9501, peerNodeId: 0x9f2c00114b3d201n });
            manager.sessions.add(peerOld as unknown as NodeSession);
            manager.sessions.add(otherPeer as unknown as NodeSession);

            const peerNew = hygieneSession(manager.sessions, { id: 9502, peerNodeId: 0x41869fbd537ef01n });
            manager.sessions.add(peerNew as unknown as NodeSession);

            assert.equal(peerOld.forceCloseCount, 1, "the superseded session must be force-closed");
            assert.equal(peerNew.forceCloseCount, 0, "the just-opened session must never close itself");
            assert.equal(otherPeer.forceCloseCount, 0, "a different peer's session must never be touched");

            // Finding 2: the cumulative count only lands once `initiateForceClose`
            // SETTLES, so it needs a flush even though the synchronous side
            // effects above (forceCloseCount, the live-session removal) do not.
            await flushHygiene();
            const status = session.bridge.getStatus();
            assert.equal(status.sessionHygiene.closed.superseded, 1);
            const peerCount = status.sessionHygiene.peers.find(peer => peer.peerNodeId === "41869fbd537ef01");
            assert.equal(peerCount?.liveSessions, 1, "the superseded session is gone from the live count");
        } finally {
            await session.close();
        }
    });

    it("closes nothing when a peer opens its first session", async () => {
        const session = await boot(storage());
        try {
            const manager = session.bridge.server.env.get(SessionManager);
            const first = hygieneSession(manager.sessions, { id: 9510, peerNodeId: 0xabcn });
            manager.sessions.add(first as unknown as NodeSession);
            assert.equal(first.forceCloseCount, 0);
            assert.equal(session.bridge.getStatus().sessionHygiene.closed.superseded, 0);
        } finally {
            await session.close();
        }
    });

    it("marks hygiene broken (checked:false) when a handler throws, independently of subscriptionChurn", async () => {
        const session = await boot(storage());
        try {
            const manager = session.bridge.server.env.get(SessionManager);
            const broken = fakeSession({ id: 9520, peerNodeId: 0n, throwOnPeerNodeId: true });
            assert.doesNotThrow(() => manager.sessions.add(broken as unknown as NodeSession));

            const status = session.bridge.getStatus();
            assert.equal(status.sessionHygiene.checked, false);
            // Churn's own handler throws on the same fake (same
            // `peerNodeIdHex` read) — both wrap their own work in a
            // `note*` try/catch, so one breaking must not mask or prevent
            // the other's own independent breakage.
            assert.equal(status.subscriptionChurn.checked, false);
        } finally {
            await session.close();
        }
    });
});

/**
 * Regression for the Alexa ~15 s first-command stall (CHANGELOG 2026.32.9).
 *
 * `initiateForceClose` raises NO CloseSession toward the peer (matter.js
 * 0.17.8 sets `#isPeerLost`, so `close()` skips `gracefulClose`). A controller
 * whose session holds no subscription (Alexa's command/read session) was
 * treated as dead 60 s after its last message, but kept using the session the
 * bridge had silently dropped; its next command was ignored as "unknown
 * session" until the Echo's ~15 s retransmit gave up and did CASE resume.
 * The old dead (quiet >= 60 s) and rotated (age >= 4 h) closes did exactly
 * that, so they were REMOVED. The assertion is "never touched": every close
 * entry point on the fake throws and records the attempt.
 */
function fatalCloseSession(
    liveSessions: { delete: (item: NodeSession) => boolean },
    options: Parameters<typeof hygieneSession>[1],
): Record<string, unknown> & { forceCloseCount: number; closeAttempts: string[] } {
    const session = hygieneSession(liveSessions, options) as Record<string, unknown> & {
        forceCloseCount: number;
        closeAttempts: string[];
    };
    session.closeAttempts = [];
    for (const method of ["initiateForceClose", "initiateClose", "close", "gracefulClose"]) {
        session[method] = () => {
            session.closeAttempts.push(method);
            throw new Error(`session-hygiene must never call ${method} on a quiet or aged session`);
        };
    }
    return session;
}

describe("quiet and aged sessions are never closed (Alexa 15 s stall regression)", () => {
    // (Two sessions of one peer cannot coexist at node level: matter.js adds
    // them one at a time and the second add supersedes the first, so the
    // "subscribed session beside a quiet sibling" case is a pure-function
    // test in session-hygiene.test.ts.)
    // Deliberately enormous (60 days, quiet and age): a closer that merely
    // raised the old 60 s / 4 h thresholds (to 15 min / 6 h, a day, ...)
    // must still fail these tests.
    const SIXTY_DAYS = 60 * 24 * 60 * 60 * 1000;
    // Several polls, not two, so a "close after N polls" closer is caught too.
    const POLLS = 5;

    async function pollRepeatedly(bridge: BridgeNode): Promise<ReturnType<BridgeNode["getStatus"]>> {
        let status = bridge.getStatus();
        for (let i = 1; i < POLLS; i++) {
            await flushHygiene();
            status = bridge.getStatus();
        }
        await flushHygiene();
        return status;
    }

    it("leaves a subscription-free session quiet for 60 days alone, still listed and uncounted as closed", async () => {
        const session = await boot(storage());
        try {
            const manager = session.bridge.server.env.get(SessionManager);
            const quiet = fatalCloseSession(manager.sessions, {
                id: 9530,
                peerNodeId: 0x1111n,
                activeTimestamp: Date.now() - SIXTY_DAYS,
            });
            manager.sessions.add(quiet as unknown as NodeSession);

            const status = await pollRepeatedly(session.bridge);
            assert.deepEqual(quiet.closeAttempts, [], "a quiet polling-controller session must not be closed");
            assert.equal(status.sessionHygiene.checked, true);
            assert.deepEqual(status.sessionHygiene.closed, { superseded: 0, dead: 0, rotated: 0 });
            const peerCount = status.sessionHygiene.peers.find(peer => peer.peerNodeId === "1111");
            assert.equal(peerCount?.liveSessions, 1, "the live session must stay in the per-peer diagnostic");
        } finally {
            await session.close();
        }
    });

    it("leaves a subscription-free session aged 60 days alone, still listed and uncounted as closed", async () => {
        const session = await boot(storage());
        try {
            const manager = session.bridge.server.env.get(SessionManager);
            const old = fatalCloseSession(manager.sessions, {
                id: 9550,
                peerNodeId: 0x3333n,
                createdAt: Date.now() - SIXTY_DAYS,
            });
            manager.sessions.add(old as unknown as NodeSession);

            const status = await pollRepeatedly(session.bridge);
            assert.deepEqual(old.closeAttempts, [], "an aged subscription-free session must not be rotated");
            assert.equal(status.sessionHygiene.checked, true);
            assert.deepEqual(status.sessionHygiene.closed, { superseded: 0, dead: 0, rotated: 0 });
            const peerCount = status.sessionHygiene.peers.find(peer => peer.peerNodeId === "3333");
            assert.equal(peerCount?.liveSessions, 1);
        } finally {
            await session.close();
        }
    });

    it("leaves a session that is both quiet and old, with or without a subscription, alone", async () => {
        const session = await boot(storage());
        try {
            const manager = session.bridge.server.env.get(SessionManager);
            const sessions = [
                fatalCloseSession(manager.sessions, {
                    id: 9540,
                    peerNodeId: 0x2222n,
                    createdAt: Date.now() - SIXTY_DAYS,
                    activeTimestamp: Date.now() - SIXTY_DAYS,
                    subscriptionCount: 1,
                }),
                fatalCloseSession(manager.sessions, {
                    id: 9541,
                    peerNodeId: 0x2223n,
                    createdAt: Date.now() - SIXTY_DAYS,
                    activeTimestamp: Date.now() - SIXTY_DAYS,
                }),
            ];
            for (const fake of sessions) {
                manager.sessions.add(fake as unknown as NodeSession);
            }

            const status = await pollRepeatedly(session.bridge);
            for (const fake of sessions) {
                assert.deepEqual(fake.closeAttempts, []);
            }
            assert.deepEqual(status.sessionHygiene.closed, { superseded: 0, dead: 0, rotated: 0 });
            assert.equal(status.sessionHygiene.peers.length, 2);
        } finally {
            await session.close();
        }
    });

    it("DOES close a quiet, old session once the same peer opens a NEW session (superseded sweep, intentional)", async () => {
        const session = await boot(storage());
        try {
            const manager = session.bridge.server.env.get(SessionManager);
            const stale = hygieneSession(manager.sessions, {
                id: 9544,
                peerNodeId: 0x2225n,
                createdAt: Date.now() - SIXTY_DAYS,
                activeTimestamp: Date.now() - SIXTY_DAYS,
            });
            manager.sessions.add(stale as unknown as NodeSession);
            // Quiet and old alone does nothing, however often we poll...
            await pollRepeatedly(session.bridge);
            assert.equal(stale.forceCloseCount, 0, "quiet+old alone must not close it");

            // ...but a replacement from the same peer+fabric supersedes it.
            const fresh = hygieneSession(manager.sessions, { id: 9545, peerNodeId: 0x2225n });
            manager.sessions.add(fresh as unknown as NodeSession);
            const status = await pollRepeatedly(session.bridge);
            assert.equal(stale.forceCloseCount, 1, "the superseded sweep closes it");
            assert.equal(fresh.forceCloseCount, 0);
            assert.equal(status.sessionHygiene.closed.superseded, 1);
            assert.equal(status.sessionHygiene.closed.dead, 0);
            assert.equal(status.sessionHygiene.closed.rotated, 0);
        } finally {
            await session.close();
        }
    });

    it("reports checked:false — not a quiet all-clear — when the wiring fails", async () => {
        const logged: string[] = [];
        const bridge = new ChurnBlindNode(
            { storagePath: storage(), matterPort: 0, wsPort: 0, mdnsInterface: LOOPBACK },
            { ...IDENTITY },
            BRIDGE_VERSION,
            message => logged.push(message),
        );
        await bridge.start();
        try {
            const status = bridge.getStatus();
            assert.equal(status.sessionHygiene.checked, false,
                "a session layer nobody is watching must never be reported as a quiet one");
            assert.deepEqual(status.sessionHygiene.peers, []);
            assert.deepEqual(status.sessionHygiene.closed, { superseded: 0, dead: 0, rotated: 0 });
            assert.ok(
                logged.some(line => line.includes("Session hygiene could not be wired")),
                logged.join("\n"),
            );
        } finally {
            await bridge.close();
        }
    });
});

describe("closeSession's async-outcome discipline (issue #283 review, Finding 2)", () => {
    it("does not count a rejected force-close, logs the failure once, and a later sweep does not re-select or re-log it", async () => {
        const logged: string[] = [];
        const bridge = new BridgeNode(
            { storagePath: storage(), matterPort: 0, wsPort: 0, mdnsInterface: LOOPBACK },
            { ...IDENTITY },
            BRIDGE_VERSION,
            message => logged.push(message),
        );
        await bridge.start();
        try {
            const manager = bridge.server.env.get(SessionManager);
            const flaky = fakeSession({ id: 9560, peerNodeId: 0x4444n }) as Record<string, unknown> & {
                closeAttempts: number;
            };
            flaky.createdAt = Date.now() - 1000;
            flaky.activeTimestamp = Date.now();
            flaky.closeAttempts = 0;
            // Models a close matter.js marks as STARTED (`isClosing`) but
            // that then fails — the shape that used to get re-selected and
            // re-counted on every subsequent sweep (the bug Finding 2 fixes).
            flaky.initiateForceClose = async () => {
                flaky.closeAttempts++;
                flaky.isClosing = true;
                throw new Error("close refused by the peer's stack");
            };
            manager.sessions.add(flaky as unknown as NodeSession);

            // Sequence: (1) `replacement` (9561) opens and its superseded
            // sweep selects `flaky` (9560), whose close is rejected; the
            // assertions up to "second" below are about that rejected close.
            // (2) A later session (9562) opens, and THAT sweep closes
            // `replacement` (the healthy one, the only close ever counted).
            const replacement = hygieneSession(manager.sessions, { id: 9561, peerNodeId: 0x4444n });
            manager.sessions.add(replacement as unknown as NodeSession);

            const first = bridge.getStatus();
            assert.equal(first.sessionHygiene.closed.superseded, 0,
                "a close whose outcome is not yet known must not be counted");
            assert.equal(flaky.closeAttempts, 1);

            await flushHygiene();
            assert.ok(
                logged.some(line => line.includes("force-closing session 9560 failed")),
                logged.join("\n"),
            );
            assert.equal(
                // The narrower "Session hygiene: closing session" prefix,
                // not the bare id — "force-closing session 9560 failed"
                // also contains "closing session 9560" as a substring and
                // would otherwise double-count the FAILURE log as a second
                // decision-to-close log.
                logged.filter(line => line.includes("Session hygiene: closing session 9560")).length, 1,
                "the decision to close is logged once, before the outcome is known",
            );

            const second = bridge.getStatus();
            assert.equal(second.sessionHygiene.closed.superseded, 0,
                "a REJECTED close must never be counted as a success");

            // A later session-open for the same peer re-runs the sweep.
            // `flaky` is `isClosing` (set before the rejection), so it must
            // not be re-selected; `replacement`, now a healthy older session
            // superseded by 9562, is.
            manager.sessions.add(hygieneSession(manager.sessions, { id: 9562, peerNodeId: 0x4444n }) as unknown as NodeSession);
            await flushHygiene();
            assert.equal(flaky.closeAttempts, 1,
                "isClosing (set before the rejection) must stop the session being re-selected");
            assert.equal(
                logged.filter(line => line.includes("Session hygiene: closing session 9560")).length, 1,
                "a session already isClosing must not be re-logged on a later sweep",
            );
            assert.equal(bridge.getStatus().sessionHygiene.closed.superseded, 1,
                "only the healthy superseded session was closed and counted");
        } finally {
            await bridge.close();
        }
    });
});

describe("PASE immunity across the session-hygiene paths (issue #283 review, Finding 7a)", () => {
    it("a PASE session, however old and quiet, is never swept, never closed, and never counted in peers", async () => {
        // Mirrors the churn section's "counts neither PASE sessions nor
        // subscription ADDS" — same principle, the hygiene mechanisms
        // instead of the churn detector.
        const session = await boot(storage());
        try {
            const manager = session.bridge.server.env.get(SessionManager);
            const pase = hygieneSession(manager.sessions, {
                id: 9570,
                peerNodeId: 0x5555n,
                // Old and quiet, and a peer-mate of `real` below — isPase is
                // the only thing that may stand between it and a
                // superseded close.
                createdAt: Date.now() - 8 * 60 * 60 * 1000,
                activeTimestamp: Date.now() - 8 * 60 * 60 * 1000,
            });
            pase.isPase = true;
            manager.sessions.add(pase as unknown as NodeSession);

            // A second CASE session for the SAME peer — the shape that would
            // trigger the superseded sweep if PASE sessions were not
            // filtered out of the peer's own snapshot.
            const real = hygieneSession(manager.sessions, { id: 9571, peerNodeId: 0x5555n });
            manager.sessions.add(real as unknown as NodeSession);

            await flushHygiene();
            const status = session.bridge.getStatus();
            assert.equal(pase.forceCloseCount, 0,
                "a PASE session must never be force-closed by any hygiene path, however old or quiet");
            assert.equal(status.sessionHygiene.closed.dead, 0);
            assert.equal(status.sessionHygiene.closed.rotated, 0);
            assert.equal(status.sessionHygiene.closed.superseded, 0);
            // `real` is a genuine live CASE session for this peer and DOES
            // belong in the diagnostic — the claim under test is narrower:
            // the count must be 1 (real alone), not 2, which is what it
            // would be if `pase` were counted alongside it.
            const peerCount = status.sessionHygiene.peers.find(peer => peer.peerNodeId === "5555");
            assert.equal(peerCount?.liveSessions, 1,
                "a PASE session must never be counted in the live-CASE-session diagnostic");
        } finally {
            await session.close();
        }
    });
});

describe("the #hygieneBroken latch actually stops the sweep (issue #283 review, Finding 4)", () => {
    it("once broken, a new session-open for a HEALTHY peer performs no closes and bumps no counters", async () => {
        const session = await boot(storage());
        try {
            const manager = session.bridge.server.env.get(SessionManager);
            // Break hygiene the same way the existing "marks hygiene broken" test does.
            const broken = fakeSession({ id: 9580, peerNodeId: 0n, throwOnPeerNodeId: true });
            assert.doesNotThrow(() => manager.sessions.add(broken as unknown as NodeSession));
            assert.equal(session.bridge.getStatus().sessionHygiene.checked, false,
                "hygiene must already be broken before this test's own scenario runs");

            // A brand-new, entirely healthy peer opening two sessions — the
            // second of which WOULD trigger a real superseded close if the
            // listener still ran despite the latch (the bug this fixes:
            // the OLD `noteHygiene` only checked `#hygieneBroken` inside its
            // own catch block, never before calling `update()`).
            const healthyFirst = hygieneSession(manager.sessions, { id: 9581, peerNodeId: 0x6666n });
            manager.sessions.add(healthyFirst as unknown as NodeSession);
            const healthySecond = hygieneSession(manager.sessions, { id: 9582, peerNodeId: 0x6666n });
            manager.sessions.add(healthySecond as unknown as NodeSession);

            await flushHygiene();
            assert.equal(healthyFirst.forceCloseCount, 0,
                "a broken hygiene latch must stop the sweep from RUNNING at all, not merely from acting");
            assert.equal(healthySecond.forceCloseCount, 0);
            assert.deepEqual(session.bridge.getStatus().sessionHygiene.closed,
                { superseded: 0, dead: 0, rotated: 0 });
        } finally {
            await session.close();
        }
    });
});

describe("the per-peer diagnostic's failure latch is separate from the sweep's", () => {
    it("a throw in the read-only diagnostic reports checked:false but a later session-open still sweeps a superseded session", async () => {
        const session = await boot(storage());
        try {
            const manager = session.bridge.server.env.get(SessionManager);
            // A session whose `subscriptions.size` throws only once armed:
            // healthy when the sweep looks at it on its own add, then it
            // breaks `pollHygiene`'s per-peer count (`describeSession`).
            let armed = false;
            const bomb = hygieneSession(manager.sessions, { id: 9600, peerNodeId: 0x8888n });
            const inert = { on: () => {}, off: () => {} };
            bomb.subscriptions = {
                has: () => false,
                add: () => {},
                delete: () => {},
                get size(): number {
                    if (armed) {
                        throw new Error("subscriptions.size unreadable");
                    }
                    return 0;
                },
                added: inert,
                deleted: inert,
            };
            manager.sessions.add(bomb as unknown as NodeSession);
            assert.equal(session.bridge.getStatus().sessionHygiene.checked, true,
                "nothing has failed yet");

            armed = true;
            const broken = session.bridge.getStatus();
            assert.equal(broken.sessionHygiene.checked, false, "a diagnostic failure must report unchecked");
            assert.deepEqual(broken.sessionHygiene.peers, []);

            // The sweep, a DIFFERENT peer's pair, must still run.
            const older = hygieneSession(manager.sessions, { id: 9601, peerNodeId: 0x9999n });
            manager.sessions.add(older as unknown as NodeSession);
            const newer = hygieneSession(manager.sessions, { id: 9602, peerNodeId: 0x9999n });
            manager.sessions.add(newer as unknown as NodeSession);
            await flushHygiene();
            assert.equal(older.forceCloseCount, 1,
                "the diagnostic's failure must not switch the superseded sweep off");
            assert.equal(newer.forceCloseCount, 0);
            const after = session.bridge.getStatus();
            assert.equal(after.sessionHygiene.closed.superseded, 1);
            assert.equal(after.sessionHygiene.checked, false, "the diagnostic stays latched broken");
        } finally {
            await session.close();
        }
    });
});

describe("cross-failure independence (issue #283 review, Finding 7c)", () => {
    it("a fault reachable only through session hygiene's own logic leaves subscriptionChurn.checked true", async () => {
        const session = await boot(storage());
        try {
            const manager = session.bridge.server.env.get(SessionManager);
            // `subscriptions.SIZE` is read by `describeSession` (hygiene's
            // own path, via `sweepSuperseded`) but NOT by churn's `added`
            // handler, which only reads `session.id`/`peerNodeId`/`fabric`
            // — so a session whose `subscriptions.size` getter throws
            // breaks hygiene alone, unlike the shared `peerNodeId` fault the
            // existing "marks hygiene broken… independently of
            // subscriptionChurn" test uses, which breaks both at once.
            // Only `.size` may throw here — matter.js's OWN `sessions.added`
            // wiring (registered ahead of ours) reads `subscriptions.added`
            // on every new session regardless of either detector, so making
            // the whole `subscriptions` object unreadable breaks the add
            // itself, before either detector's own handler ever runs.
            const hygieneOnly = fakeSession({ id: 9590, peerNodeId: 0x7777n });
            const inert = { on: () => {}, off: () => {} };
            hygieneOnly.subscriptions = {
                has: () => false,
                add: () => {},
                delete: () => {},
                get size(): number {
                    throw new Error("subscriptions.size unreadable");
                },
                added: inert,
                deleted: inert,
            };

            assert.doesNotThrow(() => manager.sessions.add(hygieneOnly as unknown as NodeSession));

            const status = session.bridge.getStatus();
            assert.equal(status.sessionHygiene.checked, false, "hygiene's own fault must break hygiene");
            assert.equal(status.subscriptionChurn.checked, true,
                "…but must not take churn down with it — the two are independently wired");
        } finally {
            await session.close();
        }
    });
});
