/**
 * #423 / #422 — a lock or unlock a controller sends while NO plugin client is
 * attached must FAIL to the controller and leave `lockState` alone.
 *
 * `registry.test.ts` covers the case with no command SINK. These cover the case
 * that test cannot: an endpoint that HAS a sink (restored at start-up, or still
 * registered after the plugin's socket went away) whose `emit` has nowhere to
 * go. Real `BridgeNode` + real `BridgeWsServer`.
 *
 * The invoke helper ({@link asController}) calls the cluster command on a LOCAL agent whose acting
 * context carries a fabric. That is what makes matter.js's stock lock commands run instead of being
 * refused for lack of a remote requester, but it is still an in-process call: no session, ACL or wire
 * encoding is involved, so it is NOT a wire invoke from a real controller.
 */

import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { after, describe, it } from "node:test";

import { type Agent, type Endpoint, Logger, type ServerNode } from "@matter/main";
import { LocalActorContext } from "@matter/main";
import { FabricIndex, Status, StatusResponseError } from "@matter/main/types";
import { DoorLockServer } from "@matter/main/behaviors/door-lock";
import { OnOffServer } from "@matter/main/behaviors/on-off";

import { uniqueIdFor } from "../src/endpoints.js";
import { BridgeNode, matterJsVersion } from "../src/node.js";
import { PROTOCOL_VERSION } from "../src/protocol.js";
import { BridgeWsServer } from "../src/ws-server.js";
import { TestClient } from "./client.js";
import { closeSharedMdns, LOOPBACK, settleMatterWrites } from "./loopback.js";

const BRIDGE_VERSION = "0.1.0-test";
const FRONT_DOOR = 323456789;
const LAMP = 323456790;
const IDENTITY = { installId: "lockundel000001", passcode: 20202021, discriminator: 3842 };

Logger.level = "fatal";

const SCRATCH_ROOT = process.env.INDIGO_MATTER_TEST_SCRATCH ?? tmpdir();
mkdirSync(SCRATCH_ROOT, { recursive: true });
const scratch: string[] = [];
after(closeSharedMdns);
after(settleMatterWrites);
after(() => {
    for (const dir of scratch) {
        rmSync(dir, { recursive: true, force: true });
    }
});

const DOOR_SPEC = {
    indigoDeviceId: FRONT_DOOR,
    role: "doorLock",
    label: "Front Door",
    reachable: true,
    states: { locked: true },
    options: {},
};
const LAMP_SPEC = {
    indigoDeviceId: LAMP,
    role: "onOffLight",
    label: "Lamp",
    reachable: true,
    states: { onOff: false },
    options: {},
};

function newStorage(): string {
    const dir = mkdtempSync(join(SCRATCH_ROOT, "indigo-matter-lockundel-"));
    scratch.push(dir);
    return dir;
}

function childOf(server: ServerNode, indigoDeviceId: number): Endpoint {
    for (const part of server.parts) {
        if (part.id === "aggregator") {
            const found = [...part.parts].find(child => child.id === uniqueIdFor(indigoDeviceId));
            assert.ok(found !== undefined, `no endpoint for ${indigoDeviceId}`);
            return found;
        }
    }
    throw new Error("no aggregator");
}

const lockStateOf = (endpoint: Endpoint): unknown => (endpoint.stateOf("doorLock") as Record<string, unknown>).lockState;

/**
 * Run `fn` the way a REMOTE invoke arrives: with a fabric in the acting context.
 * A plain `endpoint.act()` has none, and matter.js's stock lock commands refuse that earlier
 * ("Lock commands need the fabric of a remote requester") — so a test written that way would
 * pass by accident on any command the bridge fails to override.
 */
async function asController(endpoint: Endpoint, fn: (agent: Agent) => unknown): Promise<unknown> {
    return LocalActorContext.act("controller-invoke", async context => {
        const remote = Object.create(context, { fabric: { value: FabricIndex(1) } });
        return fn(endpoint.agentFor(remote as never));
    });
}

/** What a controller's invoke gets back: success, or the thrown error. Prints as `success` / `rejected: <message>`. */
interface Outcome {
    readonly error?: unknown;
    toString(): string;
}

async function invoke(endpoint: Endpoint, which: "lockDoor" | "unlockDoor" | "unlockWithTimeout"): Promise<Outcome> {
    try {
        await asController(endpoint, agent =>
            which === "unlockWithTimeout"
                ? agent.get(DoorLockServer).unlockWithTimeout({ timeout: 30 })
                : agent.get(DoorLockServer)[which]({}),
        );
        return { toString: () => "success" };
    } catch (error) {
        return { error, toString: () => `rejected: ${error instanceof Error ? error.message : String(error)}` };
    }
}

/** The invoke FAILED to the controller, as a Matter `Failure` status (not Busy, not a bare throw), matching `pattern`. */
function assertFailed(outcome: Outcome, pattern: RegExp, message?: string): void {
    assert.ok(outcome.error !== undefined, message ?? `reported success; wanted a Failure matching ${pattern}`);
    assert.ok(outcome.error instanceof StatusResponseError, `not a StatusResponseError: ${String(outcome.error)}`);
    assert.equal(outcome.error.code, Status.Failure, "the controller was not given the Failure status");
    assert.match(outcome.error.message, pattern);
}

interface Rig {
    bridge: BridgeNode;
    logged: string[];
}

function newBridge(storagePath: string): Rig {
    const logged: string[] = [];
    const bridge = new BridgeNode(
        { storagePath, matterPort: 0, wsPort: 0, mdnsInterface: LOOPBACK },
        { ...IDENTITY },
        BRIDGE_VERSION,
        message => logged.push(message),
    );
    return { bridge, logged };
}

/** First run: attach the lock (locked) and a lamp, then stop everything, leaving them in storage. */
async function seedStorage(storagePath: string): Promise<void> {
    const { bridge } = newBridge(storagePath);
    await bridge.start();
    const server = new BridgeWsServer({ port: 0, bridge, bridgeVersion: BRIDGE_VERSION, matterJsVersion, log: () => {} });
    await server.listen();
    const client = await TestClient.connect(server.port);
    try {
        await client.next();
        const reply = await client.request({
            message_id: "seed",
            command: "attach",
            args: { protocolVersion: PROTOCOL_VERSION, pluginVersion: "2026.41.0", endpoints: [DOOR_SPEC, LAMP_SPEC] },
        });
        assert.equal(reply.error_code, undefined, JSON.stringify(reply));
    } finally {
        client.close();
        await server.close();
        await bridge.close();
    }
}

describe("a lock command with no plugin client attached (#423)", () => {
    it("start-up window: restored endpoint, no client has EVER attached", async () => {
        const storagePath = newStorage();
        await seedStorage(storagePath);

        const { bridge, logged } = newBridge(storagePath);
        await bridge.start();
        const server = new BridgeWsServer({ port: 0, bridge, bridgeVersion: BRIDGE_VERSION, matterJsVersion, log: m => logged.push(m) });
        await server.listen();
        try {
            const door = childOf(bridge.server, FRONT_DOOR);
            const before = lockStateOf(door);
            // A restored lock has no confirmed reading until the plugin pushes one (null).

            const unlock = await invoke(door, "unlockDoor");
            const lock = await invoke(door, "lockDoor");
            console.log(`#423 start-up: unlockDoor -> ${unlock}; lockDoor -> ${lock}; lockState ${before} -> ${lockStateOf(door)}`);
            assertFailed(unlock, /not connected/, "an undeliverable unlock reported success");
            assertFailed(lock, /not connected/, "an undeliverable lock reported success");
            assert.equal(lockStateOf(door), before, "lockState moved without the plugin");
            assert.ok(logged.some(l => /Dropping command event .*\(unlock\): no client is attached/.test(l)), "the drop was not logged");
        } finally {
            await server.close();
            await bridge.close();
        }
    });

    it("plugin reload window: a client attached, then disconnected", async () => {
        const storagePath = newStorage();
        const { bridge } = newBridge(storagePath);
        await bridge.start();
        const server = new BridgeWsServer({ port: 0, bridge, bridgeVersion: BRIDGE_VERSION, matterJsVersion, log: () => {} });
        await server.listen();
        const client = await TestClient.connect(server.port);
        try {
            await client.next();
            const reply = await client.request({
                message_id: "a1",
                command: "attach",
                args: { protocolVersion: PROTOCOL_VERSION, pluginVersion: "2026.41.0", endpoints: [DOOR_SPEC] },
            });
            assert.equal(reply.error_code, undefined, JSON.stringify(reply));
            const door = childOf(bridge.server, FRONT_DOOR);
            assert.equal((await invoke(door, "lockDoor")).error, undefined, "control: with a client attached the command is delivered");
            assert.deepEqual(await client.next(), {
                event: "command",
                data: { indigoDeviceId: FRONT_DOOR, command: "lock", args: {} },
            });

            client.close();
            // The server notices the close asynchronously; wait for it to say so.
            const deadline = Date.now() + 5_000;
            const before = lockStateOf(door);
            let lock = await invoke(door, "lockDoor");
            while (lock.error === undefined && Date.now() < deadline) {
                await new Promise(resolve => setTimeout(resolve, 20));
                lock = await invoke(door, "lockDoor");
            }
            const unlock = await invoke(door, "unlockDoor");
            console.log(`#423 disconnected: unlockDoor -> ${unlock}; lockDoor -> ${lock}; lockState ${before} -> ${lockStateOf(door)}`);
            assertFailed(lock, /not connected/, "an undeliverable lock reported success");
            assertFailed(unlock, /not connected/, "an undeliverable unlock reported success");
            assert.equal(lockStateOf(door), before, "lockState moved without the plugin");
        } finally {
            client.close();
            await server.close();
            await bridge.close();
        }
    });

    it("control: with a client attached, unlockDoor succeeds and the plugin receives `unlock`", async () => {
        const storagePath = newStorage();
        const { bridge } = newBridge(storagePath);
        await bridge.start();
        const server = new BridgeWsServer({ port: 0, bridge, bridgeVersion: BRIDGE_VERSION, matterJsVersion, log: () => {} });
        await server.listen();
        const client = await TestClient.connect(server.port);
        try {
            await client.next();
            const reply = await client.request({
                message_id: "a1",
                command: "attach",
                args: { protocolVersion: PROTOCOL_VERSION, pluginVersion: "2026.41.0", endpoints: [DOOR_SPEC] },
            });
            assert.equal(reply.error_code, undefined, JSON.stringify(reply));
            const door = childOf(bridge.server, FRONT_DOOR);
            const outcome = await invoke(door, "unlockDoor");
            assert.equal(outcome.error, undefined, `unlockDoor failed: ${outcome}`);
            assert.deepEqual(await client.next(), {
                event: "command",
                data: { indigoDeviceId: FRONT_DOOR, command: "unlock", args: {} },
            });
        } finally {
            client.close();
            await server.close();
            await bridge.close();
        }
    });

    it("control: a lamp command with no client is still dropped, not failed", async () => {
        const storagePath = newStorage();
        await seedStorage(storagePath);
        const { bridge } = newBridge(storagePath);
        const logged: string[] = [];
        await bridge.start();
        const server = new BridgeWsServer({ port: 0, bridge, bridgeVersion: BRIDGE_VERSION, matterJsVersion, log: m => logged.push(m) });
        await server.listen();
        try {
            const lamp = childOf(bridge.server, LAMP);
            await lamp.act(agent => agent.get(OnOffServer).on());
            assert.ok(
                logged.some(l => /Dropping command event for device \d+ \(onOff\): no client is attached/.test(l)),
                `the lamp command was not logged as dropped:\n${logged.join("\n")}`,
            );
        } finally {
            await server.close();
            await bridge.close();
        }
    });
});

describe("a command before the protocol server exists (#422)", () => {
    it("with the server constructed before start(), a lock command in the start-up window is logged AND fails", async () => {
        const storagePath = newStorage();
        await seedStorage(storagePath);
        const { bridge, logged } = newBridge(storagePath);
        // main.ts order after the #422 fix: server constructed, NOT listening, node started afterwards.
        const server = new BridgeWsServer({ port: 0, bridge, bridgeVersion: BRIDGE_VERSION, matterJsVersion, log: m => logged.push(m) });
        await bridge.start();
        try {
            const door = childOf(bridge.server, FRONT_DOOR);
            const result = await invoke(door, "unlockDoor");
            assertFailed(result, /not connected/);
            assert.ok(logged.some(l => /Dropping command event .*\(unlock\): no client is attached/.test(l)), logged.join("\n"));
        } finally {
            await server.close();
            await bridge.close();
        }
    });

    it("with NO server constructed yet (the old window), a lock command fails and is not silent", async () => {
        const storagePath = newStorage();
        await seedStorage(storagePath);
        const { bridge, logged } = newBridge(storagePath);
        await bridge.start();
        try {
            const door = childOf(bridge.server, FRONT_DOOR);
            const before = lockStateOf(door);
            const result = await invoke(door, "unlockDoor");
            console.log(`#423 no-listener: unlockDoor -> ${result}; lockState ${before} -> ${lockStateOf(door)}`);
            assertFailed(result, /not connected/);
            assert.equal(lockStateOf(door), before);
            assert.ok(logged.some(l => /Dropping command event .*\(unlock\): no command listener is registered/.test(l)), logged.join("\n"));
        } finally {
            await bridge.close();
        }
    });

    it("main.ts constructs the protocol server before it starts the node", () => {
        // Ordering pin: main.ts is the one place this wiring lives and it has no
        // seam a test can drive a controller command through.
        const here = dirname(fileURLToPath(import.meta.url));
        // Comments stripped first, so prose that mentions either call cannot satisfy the pin.
        const source = readFileSync(join(here, "..", "..", "src", "main.ts"), "utf8")
            .replace(/\/\*[\s\S]*?\*\//g, "")
            .replace(/^\s*\/\/.*$/gm, "");
        const construct = source.indexOf("const server = new BridgeWsServer(");
        const start = source.indexOf("() => node.start()");
        assert.ok(construct > 0 && start > 0, "main.ts shape changed");
        assert.ok(construct < start, "BridgeWsServer must exist before node.start() so commands are never dropped silently");
    });
});

describe("UnlockWithTimeout (command 3) is refused, never run by stock matter.js", () => {
    /** Count LockOperation events so "no operation event" is asserted, not assumed. */
    function watchOperations(door: Endpoint): unknown[] {
        const seen: unknown[] = [];
        const events = door.eventsOf("doorLock") as unknown as Record<string, { on(l: (p: unknown) => void): void }>;
        events.lockOperation?.on(payload => seen.push(payload));
        return seen;
    }

    it("with a client attached: failed, lockState unchanged, no operation event, no command frame", async () => {
        const storagePath = newStorage();
        const { bridge, logged } = newBridge(storagePath);
        await bridge.start();
        const server = new BridgeWsServer({ port: 0, bridge, bridgeVersion: BRIDGE_VERSION, matterJsVersion, log: m => logged.push(m) });
        await server.listen();
        const client = await TestClient.connect(server.port);
        try {
            await client.next();
            const reply = await client.request({
                message_id: "a1",
                command: "attach",
                args: { protocolVersion: PROTOCOL_VERSION, pluginVersion: "2026.41.0", endpoints: [DOOR_SPEC] },
            });
            assert.equal(reply.error_code, undefined, JSON.stringify(reply));
            const door = childOf(bridge.server, FRONT_DOOR);
            const operations = watchOperations(door);
            const before = lockStateOf(door);
            const result = await invoke(door, "unlockWithTimeout");
            console.log(`#423 unlockWithTimeout attached: ${result}; lockState ${before} -> ${lockStateOf(door)}; operation events ${operations.length}`);
            assertFailed(result, /UnlockWithTimeout is not supported/);
            assert.equal(lockStateOf(door), before, "lockState moved on a command the plugin never heard");
            assert.equal(operations.length, 0, "a LockOperation event was raised for a command nothing executed");
            await assert.rejects(client.next(300), /./, "a command frame reached the plugin for a refused command");
            assert.ok(logged.some(l => /UnlockWithTimeout/.test(l) && /not supported/.test(l)), "no warning line");
        } finally {
            client.close();
            await server.close();
            await bridge.close();
        }
    });

    it("with no client attached: failed, lockState unchanged, no operation event", async () => {
        const storagePath = newStorage();
        await seedStorage(storagePath);
        const { bridge } = newBridge(storagePath);
        await bridge.start();
        const server = new BridgeWsServer({ port: 0, bridge, bridgeVersion: BRIDGE_VERSION, matterJsVersion, log: () => {} });
        await server.listen();
        try {
            const door = childOf(bridge.server, FRONT_DOOR);
            const operations = watchOperations(door);
            const before = lockStateOf(door);
            const result = await invoke(door, "unlockWithTimeout");
            console.log(`#423 unlockWithTimeout detached: ${result}; lockState ${before} -> ${lockStateOf(door)}; operation events ${operations.length}`);
            assertFailed(result, /UnlockWithTimeout is not supported/);
            assert.equal(lockStateOf(door), before);
            assert.equal(operations.length, 0);
        } finally {
            await server.close();
            await bridge.close();
        }
    });
});
