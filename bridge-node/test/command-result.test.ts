/**
 * #426 / ADR-0023 — a lock command is answered only after the plugin reports its outcome.
 *
 * Part 1 drives the real ws-server against the stubbed facade (protocol rules: ids, begin/result, who is waited
 * on, when a wait ends). Part 2 drives a real `BridgeNode` and a real matter.js lock invoke (the invoke fails or
 * succeeds as the plugin answers, and `set_state` does not deadlock behind it). Timers and the permission-window
 * clock are injected, so nothing sleeps for the real 8 s / 5 s.
 *
 * To assert something did NOT happen, the tests make it fatal where they can: a sink that throws if called.
 */

import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, describe, it } from "node:test";

import { type Agent, type Endpoint, Logger, type ServerNode } from "@matter/main";
import { LocalActorContext } from "@matter/main";
import { DoorLockServer } from "@matter/main/behaviors/door-lock";
import { FabricIndex, Status, StatusResponseError } from "@matter/main/types";

import { uniqueIdFor, watchCommands } from "../src/endpoints.js";
import { BridgeNode, matterJsVersion } from "../src/node.js";
import {
    COMMAND_BEGIN_WINDOW_MS,
    COMMAND_RESULT_TIMEOUT_MS,
    type CommandEventData,
    type CommandOutcome,
    type CommandWait,
    ErrorCode,
    PROTOCOL_VERSION,
} from "../src/protocol.js";
import { BridgeWsServer, CommandIdGenerator } from "../src/ws-server.js";
import { TestClient } from "./client.js";
import { closeSharedMdns, LOOPBACK, settleMatterWrites } from "./loopback.js";
import { golden, StubBridge } from "./stub-bridge.js";

Logger.level = "fatal";

const BRIDGE_VERSION = "0.1.0-test";
const FRONT_DOOR = 323456789;
const LOCK_COMMAND: CommandEventData = { indigoDeviceId: FRONT_DOOR, command: "lock", args: {} };
const UNLOCK_COMMAND: CommandEventData = { indigoDeviceId: FRONT_DOOR, command: "unlock", args: {} };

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

// ---------------------------------------------------------------------------
// Part 1: the protocol, against the stubbed facade
// ---------------------------------------------------------------------------

interface Rig {
    bridge: StubBridge;
    server: BridgeWsServer;
    logged: string[];
    /** The node's injected clock; `advance` moves it. */
    clock: { now: number };
    connect(): Promise<TestClient>;
    /** Connect and attach, with or without `commandResults`. */
    attached(commandResults: boolean | undefined): Promise<TestClient>;
    close(): Promise<void>;
}

async function newRig(options: { commandResultTimeoutMs?: number; bridge?: StubBridge } = {}): Promise<Rig> {
    const bridge = options.bridge ?? new StubBridge();
    const logged: string[] = [];
    const clock = { now: 1_000_000 };
    const server = new BridgeWsServer({
        port: 0,
        bridge,
        bridgeVersion: BRIDGE_VERSION,
        matterJsVersion,
        log: message => logged.push(message),
        // A long default: the tests that are not about the timeout must never meet it.
        commandResultTimeoutMs: options.commandResultTimeoutMs ?? 30_000,
        now: () => clock.now,
    });
    await server.listen();
    const clients: TestClient[] = [];
    const connect = async (): Promise<TestClient> => {
        const client = await TestClient.connect(server.port);
        clients.push(client);
        await client.next(); // handshake
        return client;
    };
    return {
        bridge,
        server,
        logged,
        clock,
        connect,
        attached: async commandResults => {
            const client = await connect();
            const reply = await client.request(attachFrame(commandResults));
            assert.equal(reply.error_code, undefined, JSON.stringify(reply));
            return client;
        },
        close: async () => {
            for (const client of clients) {
                client.close();
            }
            await server.close();
        },
    };
}

let nextId = 0;
const mid = (): string => `t${++nextId}`;

function attachFrame(commandResults: boolean | undefined): Record<string, unknown> {
    const args: Record<string, unknown> = { protocolVersion: PROTOCOL_VERSION, pluginVersion: "t", endpoints: [] };
    if (commandResults !== undefined) {
        args.commandResults = commandResults;
    }
    return { message_id: mid(), command: "attach", args };
}

/** Emit a lock command through the facade the way the lock behaviour does, expecting a wait back. */
function waitFor(bridge: StubBridge, data: CommandEventData = LOCK_COMMAND): CommandWait {
    const handedOn = bridge.emitCommand(data, true);
    assert.ok(typeof handedOn === "object" && handedOn !== null, `no wait was started: ${String(handedOn)}`);
    return handedOn;
}

/** Wait outcomes never reject; racing against a timer is how a test says "not settled yet". */
async function settledWithin(outcome: Promise<CommandOutcome>, ms: number): Promise<CommandOutcome | undefined> {
    return Promise.race([outcome, new Promise<undefined>(resolve => setTimeout(() => resolve(undefined), ms))]);
}

/** The `commandId` of the event the client was just sent, after checking the rest of it is the golden frame. */
async function nextCommandId(client: TestClient): Promise<string> {
    const frame = (await client.next()) as { event: string; data: Record<string, unknown> };
    const commandId = frame.data.commandId;
    assert.equal(typeof commandId, "string");
    // Shape-for-shape the golden event; the device id is the rig's own.
    assert.deepEqual(frame, {
        event: "command",
        data: { ...golden.command_lock_with_command_id.data, indigoDeviceId: LOCK_COMMAND.indigoDeviceId, commandId },
    });
    return commandId as string;
}

const begin = (commandId: string): Record<string, unknown> => ({
    message_id: mid(),
    command: "command_begin",
    args: { commandId },
});
const result = (commandId: string, ok: boolean, reason?: string): Record<string, unknown> => ({
    message_id: mid(),
    command: "command_result",
    args: reason === undefined ? { commandId, ok } : { commandId, ok, reason },
});
const resultOf = (reply: Record<string, unknown>): unknown => reply.result;

describe("#426 the frames", () => {
    it("protocolVersion stays 2", () => {
        assert.equal(PROTOCOL_VERSION, 2);
    });

    it("the golden attach with commandResults is answered like any attach", async () => {
        const rig = await newRig();
        try {
            const client = await rig.connect();
            assert.deepEqual(
                await client.request(golden.attach_command_results.request),
                golden.attach_command_results.response,
            );
        } finally {
            await rig.close();
        }
    });

    it("a lock command to a socket that attached with commandResults carries a commandId, and nothing else changes", async () => {
        const rig = await newRig();
        try {
            const client = await rig.attached(true);
            const wait = waitFor(rig.bridge);
            const commandId = await nextCommandId(client);
            assert.match(commandId, /^[0-9a-f]{16}-1$/);
            wait.cancel("test over");
        } finally {
            await rig.close();
        }
    });

    it("the golden command_begin / command_result exchanges, for an unknown id, get the golden refusals", async () => {
        const rig = await newRig();
        try {
            const client = await rig.attached(true);
            for (const name of ["command_begin_refused", "command_result_refused"] as const) {
                const exchange = golden[name];
                assert.deepEqual(await client.request(exchange.request), exchange.response, name);
            }
        } finally {
            await rig.close();
        }
    });

    it("the golden accepted and failure exchanges are what a live wait answers", async () => {
        const rig = await newRig();
        try {
            const client = await rig.attached(true);
            const fixtures: [string, "command_begin_accepted" | "command_result_accepted" | "command_result_failure_accepted"][] = [
                ["begin", "command_begin_accepted"],
                ["result ok", "command_result_accepted"],
            ];
            for (const [, name] of fixtures) {
                const wait = waitFor(rig.bridge);
                const commandId = await nextCommandId(client);
                const exchange = golden[name];
                const request = { ...exchange.request, args: { ...(exchange.request.args as object), commandId } };
                if (name === "command_result_accepted") {
                    // An ok:true is only valid after an accepted begin.
                    assert.deepEqual(resultOf(await client.request(begin(commandId))), { accepted: true });
                }
                assert.deepEqual(await client.request(request), exchange.response, name);
                wait.cancel("next");
            }
            const wait = waitFor(rig.bridge);
            const commandId = await nextCommandId(client);
            const exchange = golden.command_result_failure_accepted;
            const request = { ...exchange.request, args: { ...(exchange.request.args as object), commandId } };
            assert.deepEqual(await client.request(request), exchange.response);
            assert.deepEqual(await wait.outcome, {
                ok: false,
                message: "the Indigo plugin could not carry it out (device not found)",
            });
        } finally {
            await rig.close();
        }
    });
});

describe("#426 command ids", () => {
    it("two node processes issue different ids; one process never repeats", () => {
        const first = new CommandIdGenerator();
        const second = new CommandIdGenerator();
        const a = [first.next(), first.next()];
        const b = [second.next(), second.next()];
        assert.notEqual(a[0], a[1]);
        assert.deepEqual(new Set([...a, ...b]).size, 4, `ids repeated: ${[...a, ...b].join(", ")}`);
        // The random part differs between "processes", the counter part restarts: it is the prefix that keeps them apart.
        assert.notEqual(a[0]?.split("-")[0], b[0]?.split("-")[0]);
        assert.equal(a[0]?.split("-")[1], b[0]?.split("-")[1]);
    });
});

describe("#426 the wait", () => {
    it("success: ok:true ends the wait with success and answers accepted:true", async () => {
        const rig = await newRig();
        try {
            const client = await rig.attached(true);
            const wait = waitFor(rig.bridge);
            const commandId = await nextCommandId(client);
            assert.equal(await settledWithin(wait.outcome, 50), undefined, "settled before the plugin answered");
            assert.deepEqual(resultOf(await client.request(begin(commandId))), { accepted: true });
            assert.deepEqual(resultOf(await client.request(result(commandId, true))), { accepted: true });
            assert.deepEqual(await wait.outcome, { ok: true });
        } finally {
            await rig.close();
        }
    });

    it("explicit failure: ok:false fails the wait and logs the reason once", async () => {
        const rig = await newRig();
        try {
            const client = await rig.attached(true);
            const wait = waitFor(rig.bridge);
            const commandId = await nextCommandId(client);
            assert.deepEqual(resultOf(await client.request(result(commandId, false, "device gone"))), { accepted: true });
            const outcome = await wait.outcome;
            assert.equal(outcome.ok, false);
            assert.match((outcome as { message: string }).message, /device gone/);
            assert.equal(rig.logged.filter(l => /device gone/.test(l)).length, 1, rig.logged.join("\n"));
        } finally {
            await rig.close();
        }
    });

    it("timeout: no result in time fails the wait with one log line saying the plugin did not answer", async () => {
        const rig = await newRig({ commandResultTimeoutMs: 80 });
        try {
            const client = await rig.attached(true);
            const wait = waitFor(rig.bridge);
            await nextCommandId(client);
            const outcome = await wait.outcome;
            assert.equal(outcome.ok, false);
            assert.equal(rig.logged.filter(l => /did not answer/.test(l)).length, 1, rig.logged.join("\n"));
            const line = rig.logged.find(l => /did not answer/.test(l)) ?? "";
            assert.match(line, /within 0\.08 seconds/, "the timeout is reported in seconds");
            assert.ok(!/\dms/.test(line), line);
        } finally {
            await rig.close();
        }
    });

    it("the 8 s and 5 s defaults are the ADR's, with the 3 s margin between them", () => {
        assert.equal(COMMAND_RESULT_TIMEOUT_MS, 8_000);
        assert.equal(COMMAND_BEGIN_WINDOW_MS, 5_000);
    });

    it("socket closed while waiting fails the wait", async () => {
        const rig = await newRig();
        try {
            const client = await rig.attached(true);
            const wait = waitFor(rig.bridge);
            await nextCommandId(client);
            client.close();
            const outcome = await wait.outcome;
            assert.equal(outcome.ok, false);
            assert.match((outcome as { message: string }).message, /connection closed/);
        } finally {
            await rig.close();
        }
    });

    it("a new client attaching while a wait is pending fails it, and the new client's answer for it is refused", async () => {
        const rig = await newRig();
        try {
            const old = await rig.attached(true);
            const wait = waitFor(rig.bridge);
            const commandId = await nextCommandId(old);
            const fresh = await rig.attached(true);
            const outcome = await wait.outcome;
            assert.equal(outcome.ok, false);
            assert.match((outcome as { message: string }).message, /superseded/);
            // Another socket answering for an id that is not its own: refused, not an error response.
            assert.deepEqual(resultOf(await fresh.request(begin(commandId))), { accepted: false });
            assert.deepEqual(resultOf(await fresh.request(result(commandId, true))), { accepted: false });
        } finally {
            await rig.close();
        }
    });

    it("an old client (no flag) attaching after a new one gets no commandId and no wait", async () => {
        const rig = await newRig();
        try {
            await rig.attached(true);
            const old = await rig.attached(undefined);
            const handedOn = rig.bridge.emitCommand(LOCK_COMMAND, true);
            assert.equal(handedOn, true, "an old client was made to wait");
            assert.deepEqual(await old.next(), { event: "command", data: LOCK_COMMAND });
        } finally {
            await rig.close();
        }
    });

    it("a client that sent commandResults:false is treated as an old client", async () => {
        const rig = await newRig();
        try {
            const client = await rig.attached(false);
            assert.equal(rig.bridge.emitCommand(LOCK_COMMAND, true), true);
            assert.deepEqual(await client.next(), { event: "command", data: LOCK_COMMAND });
        } finally {
            await rig.close();
        }
    });

    it("a command that did not ask to wait (any other role) never gets a commandId, even on a new client", async () => {
        const rig = await newRig();
        try {
            const client = await rig.attached(true);
            assert.equal(rig.bridge.emitCommand(golden.command_on_off.data as CommandEventData), true);
            assert.deepEqual(await client.next(), golden.command_on_off);
        } finally {
            await rig.close();
        }
    });

    it("no client attached stays as #423 made it: not delivered, no wait", async () => {
        const rig = await newRig();
        try {
            assert.equal(rig.bridge.emitCommand(LOCK_COMMAND, true), false);
            assert.ok(rig.logged.some(l => /no client is attached/.test(l)));
        } finally {
            await rig.close();
        }
    });

    it("the flag is stored before the attach reconcile starts", async () => {
        // A lock command raised while the reconcile runs is judged by what this client said in its attach.
        let duringReconcile: unknown;
        class ProbingBridge extends StubBridge {
            override async reconcile(...args: Parameters<StubBridge["reconcile"]>): ReturnType<StubBridge["reconcile"]> {
                duringReconcile = this.emitCommand(LOCK_COMMAND, true);
                return super.reconcile(...args);
            }
        }
        const rig = await newRig({ bridge: new ProbingBridge() });
        try {
            const client = await rig.connect();
            const reply = await client.request(attachFrame(true));
            assert.equal(reply.error_code, undefined, JSON.stringify(reply));
            assert.ok(typeof duringReconcile === "object" && duringReconcile !== null, "no wait during the reconcile");
            (duringReconcile as CommandWait).cancel("test over");
        } finally {
            await rig.close();
        }
    });

    it("a wait is failed when the endpoint is cancelled (removed or recreated)", async () => {
        const rig = await newRig();
        try {
            const client = await rig.attached(true);
            const wait = waitFor(rig.bridge);
            const commandId = await nextCommandId(client);
            wait.cancel("the endpoint was removed");
            assert.deepEqual(await wait.outcome, { ok: false, message: "the endpoint was removed" });
            assert.deepEqual(resultOf(await client.request(begin(commandId))), { accepted: false });
        } finally {
            await rig.close();
        }
    });

    it("a cancelled wait (endpoint removed or recreated) logs one line, and only once", async () => {
        const rig = await newRig();
        try {
            const client = await rig.attached(true);
            const wait = waitFor(rig.bridge);
            const commandId = await nextCommandId(client);
            wait.cancel("the endpoint was recreated");
            wait.cancel("the endpoint was recreated");
            await wait.outcome;
            const lines = rig.logged.filter(l => /the endpoint was recreated/.test(l));
            assert.equal(lines.length, 1, rig.logged.join("\n"));
            assert.match(lines[0] ?? "", new RegExp(`lock for device ${FRONT_DOOR} \\(command ${commandId}\\)`));
        } finally {
            await rig.close();
        }
    });

    it("a re-attach on the SAME socket while a wait is live does not fail it", async () => {
        const rig = await newRig();
        try {
            const client = await rig.attached(true);
            const wait = waitFor(rig.bridge);
            const commandId = await nextCommandId(client);
            const reattach = await client.request(attachFrame(true));
            assert.equal(reattach.error_code, undefined, JSON.stringify(reattach));
            assert.equal(await settledWithin(wait.outcome, 100), undefined, "the re-attach failed the wait");
            assert.deepEqual(resultOf(await client.request(begin(commandId))), { accepted: true });
            assert.deepEqual(resultOf(await client.request(result(commandId, true))), { accepted: true });
            assert.deepEqual(await wait.outcome, { ok: true });
        } finally {
            await rig.close();
        }
    });

    it("an ok:true with no accepted begin is a protocol violation: logged, the wait fails, accepted:false", async () => {
        const rig = await newRig();
        try {
            const client = await rig.attached(true);
            const wait = waitFor(rig.bridge);
            const commandId = await nextCommandId(client);
            assert.deepEqual(resultOf(await client.request(result(commandId, true))), { accepted: false });
            const outcome = await wait.outcome;
            assert.equal(outcome.ok, false);
            assert.match((outcome as { message: string }).message, /without permission/);
            assert.equal(rig.logged.filter(l => /without having been given permission/.test(l)).length, 1, rig.logged.join("\n"));
        } finally {
            await rig.close();
        }
    });

    it("an ok:true after a REFUSED begin is the same violation", async () => {
        const rig = await newRig();
        try {
            const client = await rig.attached(true);
            const wait = waitFor(rig.bridge);
            const commandId = await nextCommandId(client);
            rig.clock.now += COMMAND_BEGIN_WINDOW_MS + 1; // the begin comes too late
            assert.deepEqual(resultOf(await client.request(begin(commandId))), { accepted: false });
            assert.deepEqual(resultOf(await client.request(result(commandId, true))), { accepted: false });
            assert.equal((await wait.outcome).ok, false);
        } finally {
            await rig.close();
        }
    });

    it("an ok:false with no begin stays valid: accepted, and it fails the wait with the reason", async () => {
        const rig = await newRig();
        try {
            const client = await rig.attached(true);
            const wait = waitFor(rig.bridge);
            const commandId = await nextCommandId(client);
            assert.deepEqual(resultOf(await client.request(result(commandId, false, "device not found"))), { accepted: true });
            const outcome = await wait.outcome;
            assert.equal(outcome.ok, false);
            assert.match((outcome as { message: string }).message, /device not found/);
            assert.equal(rig.logged.filter(l => /without having been given permission/.test(l)).length, 0);
        } finally {
            await rig.close();
        }
    });

    it("the node shutting down fails the wait", async () => {
        const rig = await newRig();
        const client = await rig.attached(true);
        const wait = waitFor(rig.bridge);
        await nextCommandId(client);
        await rig.close();
        const outcome = await wait.outcome;
        assert.equal(outcome.ok, false);
        assert.match((outcome as { message: string }).message, /shutting down/);
    });

    it("two lock commands for one endpoint in flight each get their own id and their own answer", async () => {
        const rig = await newRig();
        try {
            const client = await rig.attached(true);
            const first = waitFor(rig.bridge, LOCK_COMMAND);
            const second = waitFor(rig.bridge, UNLOCK_COMMAND);
            const firstId = (((await client.next()) as { data: Record<string, unknown> }).data.commandId) as string;
            const secondId = (((await client.next()) as { data: Record<string, unknown> }).data.commandId) as string;
            assert.notEqual(firstId, secondId);
            // Answer them in the opposite order: neither answer may settle the other wait.
            await client.request(result(secondId, false, "no"));
            assert.equal((await second.outcome).ok, false);
            assert.equal(await settledWithin(first.outcome, 50), undefined, "the first wait ended with the second's answer");
            await client.request(begin(firstId));
            await client.request(result(firstId, true));
            assert.deepEqual(await first.outcome, { ok: true });
        } finally {
            await rig.close();
        }
    });
});

describe("#426 late and duplicate results", () => {
    it("a result after a FAILED wait is refused, and ok:true is logged once as 'success after told failed'", async () => {
        const rig = await newRig({ commandResultTimeoutMs: 60 });
        try {
            const client = await rig.attached(true);
            const wait = waitFor(rig.bridge);
            const commandId = await nextCommandId(client);
            assert.equal((await wait.outcome).ok, false);
            assert.deepEqual(resultOf(await client.request(result(commandId, true))), { accepted: false });
            const lines = rig.logged.filter(l => /reported success/.test(l) && /told "failed"/.test(l));
            assert.equal(lines.length, 1, rig.logged.join("\n"));
            assert.ok(!/completed/.test(lines[0] ?? ""), "the line claims when the Indigo call completed");
            assert.match(lines[0] ?? "", new RegExp(`lock for device ${FRONT_DOOR} \\(command ${commandId}\\)`));
        } finally {
            await rig.close();
        }
    });

    it("a late ok:false after a failed wait is refused and not logged as a success", async () => {
        const rig = await newRig({ commandResultTimeoutMs: 60 });
        try {
            const client = await rig.attached(true);
            const wait = waitFor(rig.bridge);
            const commandId = await nextCommandId(client);
            await wait.outcome;
            assert.deepEqual(resultOf(await client.request(result(commandId, false, "late"))), { accepted: false });
            assert.equal(rig.logged.filter(l => /reported success/.test(l)).length, 0);
        } finally {
            await rig.close();
        }
    });

    it("the late-success log is per socket: a result on another socket for an id that ended elsewhere says nothing", async () => {
        const rig = await newRig({ commandResultTimeoutMs: 60 });
        try {
            const old = await rig.attached(true);
            const wait = waitFor(rig.bridge);
            const commandId = await nextCommandId(old);
            assert.equal((await wait.outcome).ok, false);
            const fresh = await rig.attached(true);
            assert.deepEqual(resultOf(await fresh.request(result(commandId, true))), { accepted: false });
            assert.equal(rig.logged.filter(l => /reported success/.test(l)).length, 0, rig.logged.join("\n"));
        } finally {
            await rig.close();
        }
    });

    it("a duplicate result after a SUCCESS is refused and not logged as a failure", async () => {
        const rig = await newRig();
        try {
            const client = await rig.attached(true);
            const wait = waitFor(rig.bridge);
            const commandId = await nextCommandId(client);
            assert.deepEqual(resultOf(await client.request(begin(commandId))), { accepted: true });
            assert.deepEqual(resultOf(await client.request(result(commandId, true))), { accepted: true });
            assert.deepEqual(await wait.outcome, { ok: true });
            assert.deepEqual(resultOf(await client.request(result(commandId, true))), { accepted: false });
            assert.deepEqual(resultOf(await client.request(result(commandId, false, "x"))), { accepted: false });
            assert.equal(
                rig.logged.filter(l => /reported success|told "failed"|could not carry out/.test(l)).length,
                0,
                rig.logged.join("\n"),
            );
        } finally {
            await rig.close();
        }
    });

    it("a re-attach on the same live socket holding the result past the deadline: Failure, then the late-result log", async () => {
        const slow = new StubBridge();
        slow.delayOpenWindowMs = 250;
        const rig = await newRig({ commandResultTimeoutMs: 80, bridge: slow });
        try {
            const client = await rig.attached(true);
            const wait = waitFor(rig.bridge);
            const commandId = await nextCommandId(client);
            // In order on one socket: the re-attach (handled while the wait is live), a slow request that holds
            // everything behind it past the deadline, and only then the plugin's result.
            client.send(attachFrame(true));
            client.send({ message_id: mid(), command: "open_commissioning_window", args: { durationSeconds: 300 } });
            client.send(result(commandId, true));
            const outcome = await wait.outcome;
            assert.equal(outcome.ok, false, "the wait should have ended at its deadline");
            // It is the deadline that failed it. Were the same-socket re-attach to fail waits, the reason would
            // be the re-attach's, and this test (which sends one) would catch it.
            assert.match((outcome as { message: string }).message, /did not answer in time/);
            await client.next(); // attach
            await client.next(); // open_commissioning_window
            const late = (await client.next()) as { result?: unknown };
            assert.deepEqual(late.result, { accepted: false });
            assert.equal(rig.logged.filter(l => /reported success/.test(l)).length, 1, rig.logged.join("\n"));
        } finally {
            await rig.close();
        }
    });
});

describe("#426 command_begin", () => {
    it("inside 5 s: accepted; repeated: refused", async () => {
        const rig = await newRig();
        try {
            const client = await rig.attached(true);
            const wait = waitFor(rig.bridge);
            const commandId = await nextCommandId(client);
            rig.clock.now += COMMAND_BEGIN_WINDOW_MS; // exactly 5 s is still inside
            assert.deepEqual(resultOf(await client.request(begin(commandId))), { accepted: true });
            assert.deepEqual(resultOf(await client.request(begin(commandId))), { accepted: false });
            wait.cancel("test over");
        } finally {
            await rig.close();
        }
    });

    it("after 5 s: refused, and the wait goes on for the ok:false that follows", async () => {
        const rig = await newRig();
        try {
            const client = await rig.attached(true);
            const wait = waitFor(rig.bridge);
            const commandId = await nextCommandId(client);
            rig.clock.now += COMMAND_BEGIN_WINDOW_MS + 1;
            assert.deepEqual(resultOf(await client.request(begin(commandId))), { accepted: false });
            assert.equal(await settledWithin(wait.outcome, 50), undefined, "a refused begin ended the wait");
            await client.request(result(commandId, false, "refused"));
            assert.equal((await wait.outcome).ok, false);
        } finally {
            await rig.close();
        }
    });

    it("after the wait ended: refused", async () => {
        const rig = await newRig();
        try {
            const client = await rig.attached(true);
            const wait = waitFor(rig.bridge);
            const commandId = await nextCommandId(client);
            await client.request(result(commandId, true));
            await wait.outcome;
            assert.deepEqual(resultOf(await client.request(begin(commandId))), { accepted: false });
        } finally {
            await rig.close();
        }
    });

    it("on another socket: refused", async () => {
        const rig = await newRig();
        try {
            const owner = await rig.attached(true);
            const wait = waitFor(rig.bridge);
            const commandId = await nextCommandId(owner);
            // A second socket that is connected but not attached gets the usual gate, which the plugin reads as a refusal.
            const bystander = await rig.connect();
            const gated = await bystander.request(begin(commandId));
            assert.equal(gated.error_code, ErrorCode.notAttached);
            // The wait is untouched by the attempt.
            assert.deepEqual(resultOf(await owner.request(begin(commandId))), { accepted: true });
            wait.cancel("test over");
        } finally {
            await rig.close();
        }
    });

    it("received inside 5 s but handled after them, behind a slow request: refused", async () => {
        const slow = new StubBridge();
        slow.delayOpenWindowMs = 200;
        const rig = await newRig({ bridge: slow });
        try {
            const client = await rig.attached(true);
            const wait = waitFor(rig.bridge);
            const commandId = await nextCommandId(client);
            // The clock moves inside the slow request's handler, i.e. after the begin has certainly ARRIVED (it was
            // sent right behind the request, and the handler runs for 200 ms) but before it is HANDLED. A begin
            // judged at arrival would pass this test; one judged when handled must refuse.
            slow.afterOpenWindowDelay = () => {
                rig.clock.now += COMMAND_BEGIN_WINDOW_MS + 1_000;
            };
            client.send({ message_id: mid(), command: "open_commissioning_window", args: { durationSeconds: 300 } });
            client.send(begin(commandId));
            await client.next(); // open_commissioning_window
            const reply = (await client.next()) as { result?: unknown };
            assert.deepEqual(reply.result, { accepted: false });
            wait.cancel("test over");
        } finally {
            await rig.close();
        }
    });

    it("a begin accepted and then ok:false fails the wait at once", async () => {
        const rig = await newRig();
        try {
            const client = await rig.attached(true);
            const wait = waitFor(rig.bridge);
            const commandId = await nextCommandId(client);
            assert.deepEqual(resultOf(await client.request(begin(commandId))), { accepted: true });
            await client.request(result(commandId, false, "device lookup raised"));
            // The wait's own deadline is 30 s in this rig: settling now means it was the result that ended it.
            const outcome = await settledWithin(wait.outcome, 1_000);
            assert.ok(outcome !== undefined && !outcome.ok, "the wait did not end at once");
        } finally {
            await rig.close();
        }
    });
});

describe("#426 malformed arguments", () => {
    it("command_begin and command_result answer malformed_args like any other request", async () => {
        const rig = await newRig();
        try {
            const client = await rig.attached(true);
            const bad: Record<string, unknown>[] = [
                { message_id: mid(), command: "command_begin", args: {} },
                { message_id: mid(), command: "command_begin", args: { commandId: 7 } },
                { message_id: mid(), command: "command_begin", args: { commandId: "" } },
                { message_id: mid(), command: "command_result", args: { commandId: "x" } },
                { message_id: mid(), command: "command_result", args: { commandId: "x", ok: "yes" } },
                { message_id: mid(), command: "command_result", args: { ok: true } },
                { message_id: mid(), command: "command_result", args: { commandId: "x", ok: false, reason: 5 } },
            ];
            for (const frame of bad) {
                const reply = await client.request(frame);
                assert.equal(reply.error_code, ErrorCode.malformedArgs, JSON.stringify(frame));
            }
            const attach = await client.request({
                message_id: mid(),
                command: "attach",
                args: { protocolVersion: PROTOCOL_VERSION, pluginVersion: "t", endpoints: [], commandResults: "yes" },
            });
            assert.equal(attach.error_code, ErrorCode.malformedArgs);
        } finally {
            await rig.close();
        }
    });

    it("a request before attach is gated like every other", async () => {
        const rig = await newRig();
        try {
            const client = await rig.connect();
            assert.equal((await client.request(begin("x"))).error_code, ErrorCode.notAttached);
            assert.equal((await client.request(result("x", true))).error_code, ErrorCode.notAttached);
        } finally {
            await rig.close();
        }
    });
});

// ---------------------------------------------------------------------------
// Part 2: a real node and a real matter.js lock invoke
// ---------------------------------------------------------------------------

const IDENTITY = { installId: "lockresult00001", passcode: 20202021, discriminator: 3842 };
const DOOR_SPEC = {
    indigoDeviceId: FRONT_DOOR,
    role: "doorLock",
    label: "Front Door",
    reachable: true,
    states: { locked: true },
    options: {},
};

interface NodeRig {
    bridge: BridgeNode;
    server: BridgeWsServer;
    client: TestClient;
    logged: string[];
    door(): Endpoint;
    close(): Promise<void>;
}

async function newNodeRig(options: { commandResults?: boolean; commandResultTimeoutMs?: number } = {}): Promise<NodeRig> {
    const dir = mkdtempSync(join(SCRATCH_ROOT, "indigo-matter-lockresult-"));
    scratch.push(dir);
    const logged: string[] = [];
    const bridge = new BridgeNode(
        { storagePath: dir, matterPort: 0, wsPort: 0, mdnsInterface: LOOPBACK },
        { ...IDENTITY },
        BRIDGE_VERSION,
        message => logged.push(message),
    );
    await bridge.start();
    const server = new BridgeWsServer({
        port: 0,
        bridge,
        bridgeVersion: BRIDGE_VERSION,
        matterJsVersion,
        log: message => logged.push(message),
        commandResultTimeoutMs: options.commandResultTimeoutMs ?? 20_000,
    });
    await server.listen();
    const client = await TestClient.connect(server.port);
    await client.next();
    const args: Record<string, unknown> = { protocolVersion: PROTOCOL_VERSION, pluginVersion: "t", endpoints: [DOOR_SPEC] };
    if (options.commandResults !== false) {
        args.commandResults = true;
    }
    const reply = await client.request({ message_id: mid(), command: "attach", args });
    assert.equal(reply.error_code, undefined, JSON.stringify(reply));
    return {
        bridge,
        server,
        client,
        logged,
        door: () => childOf(bridge.server),
        close: async () => {
            client.close();
            await server.close();
            await bridge.close();
        },
    };
}

function childOf(server: ServerNode): Endpoint {
    for (const part of server.parts) {
        if (part.id === "aggregator") {
            const found = [...part.parts].find(child => child.id === uniqueIdFor(FRONT_DOOR));
            assert.ok(found !== undefined, "no endpoint for the front door");
            return found;
        }
    }
    throw new Error("no aggregator");
}

const lockStateOf = (endpoint: Endpoint): unknown => (endpoint.stateOf("doorLock") as Record<string, unknown>).lockState;

/**
 * Run `fn` the way a REMOTE invoke arrives: a fabric in the acting context, and matter.js's own automatic locking.
 *
 * `ProtocolService.invokeCommand` locks the behaviour's state for the whole of the handler's promise when its class has
 * `lockOnInvoke` set (the default). A bare `agent.get(...).lockDoor()` skips that, which would make the set_state
 * test pass whatever `IndigoDoorLockServer.lockOnInvoke` says. So this repeats that one step, reading the class's
 * own flag, and the test goes red if the flag is removed.
 */
async function asController(endpoint: Endpoint, which: "lockDoor" | "unlockDoor"): Promise<unknown> {
    return LocalActorContext.act("controller-invoke", async context => {
        const remote = Object.create(context, { fabric: { value: FabricIndex(1) } });
        const agent: Agent = endpoint.agentFor(remote as never);
        const behavior = agent.get(DoorLockServer);
        if ((behavior.constructor as unknown as { lockOnInvoke: boolean }).lockOnInvoke) {
            const tx = context.transaction;
            tx.addResourcesSync(behavior);
            tx.beginSync();
        }
        return behavior[which]({});
    });
}

type Settled = { error?: unknown } | undefined;

/** Start an invoke and return its eventual outcome, without awaiting it: the tests answer it from the plugin side. */
function startInvoke(endpoint: Endpoint, which: "lockDoor" | "unlockDoor"): Promise<{ error?: unknown }> {
    return asController(endpoint, which).then(
        () => ({}),
        (error: unknown) => ({ error }),
    );
}

async function pendingFor(promise: Promise<{ error?: unknown }>, ms: number): Promise<Settled> {
    return Promise.race([promise, new Promise<undefined>(resolve => setTimeout(() => resolve(undefined), ms))]);
}

function assertFailure(outcome: { error?: unknown }, pattern: RegExp): void {
    assert.ok(outcome.error !== undefined, "the invoke reported success; wanted a Failure");
    assert.ok(outcome.error instanceof StatusResponseError, `not a StatusResponseError: ${String(outcome.error)}`);
    assert.equal(outcome.error.code, Status.Failure);
    assert.match(outcome.error.message, pattern);
}

async function nextEventCommandId(client: TestClient): Promise<string> {
    const frame = (await client.next()) as { event?: string; data?: Record<string, unknown> };
    assert.equal(frame.event, "command", JSON.stringify(frame));
    assert.equal(typeof frame.data?.commandId, "string");
    return frame.data?.commandId as string;
}

describe("#426 a real lock invoke", () => {
    it("success: the invoke is held open until the plugin says ok, then succeeds; lockState is not moved", async () => {
        const rig = await newNodeRig();
        try {
            const door = rig.door();
            const before = lockStateOf(door);
            const invoke = startInvoke(door, "unlockDoor");
            const commandId = await nextEventCommandId(rig.client);
            assert.equal(await pendingFor(invoke, 150), undefined, "the invoke finished before the plugin answered");
            assert.deepEqual(resultOf(await rig.client.request(begin(commandId))), { accepted: true });
            assert.deepEqual(resultOf(await rig.client.request(result(commandId, true))), { accepted: true });
            assert.equal((await invoke).error, undefined);
            assert.equal(lockStateOf(door), before, "command_result moved lockState");
        } finally {
            await rig.close();
        }
    });

    it("explicit failure: ok:false fails the invoke with Failure, and the reason is logged", async () => {
        const rig = await newNodeRig();
        try {
            const invoke = startInvoke(rig.door(), "lockDoor");
            const commandId = await nextEventCommandId(rig.client);
            await rig.client.request(result(commandId, false, "device not found"));
            assertFailure(await invoke, /device not found/);
            assert.ok(rig.logged.some(l => /device not found/.test(l)), rig.logged.join("\n"));
        } finally {
            await rig.close();
        }
    });

    it("timeout: no answer fails the invoke with Failure", async () => {
        const rig = await newNodeRig({ commandResultTimeoutMs: 150 });
        try {
            const invoke = startInvoke(rig.door(), "lockDoor");
            await nextEventCommandId(rig.client);
            assertFailure(await invoke, /did not answer/);
        } finally {
            await rig.close();
        }
    });

    it("socket closed while waiting fails the invoke", async () => {
        const rig = await newNodeRig();
        try {
            const invoke = startInvoke(rig.door(), "lockDoor");
            await nextEventCommandId(rig.client);
            rig.client.close();
            assertFailure(await invoke, /connection closed/);
        } finally {
            await rig.close();
        }
    });

    it("the endpoint removed during the wait fails the invoke; the late result is refused", async () => {
        const rig = await newNodeRig();
        try {
            const invoke = startInvoke(rig.door(), "lockDoor");
            const commandId = await nextEventCommandId(rig.client);
            const removed = await rig.client.request({
                message_id: mid(),
                command: "remove_endpoint",
                args: { indigoDeviceId: FRONT_DOOR },
            });
            assert.equal(removed.error_code, undefined, JSON.stringify(removed));
            assertFailure(await invoke, /endpoint was removed/);
            assert.deepEqual(resultOf(await rig.client.request(result(commandId, true))), { accepted: false });
        } finally {
            await rig.close();
        }
    });

    it("a role-change recreate during the wait fails the invoke (through the old watcher's teardown); the late result is refused", async () => {
        const rig = await newNodeRig();
        try {
            const invoke = startInvoke(rig.door(), "lockDoor");
            const commandId = await nextEventCommandId(rig.client);
            // A role change is a remove-and-create inside one reconcile (a plain upsert refuses it).
            const reattach = await rig.client.request({
                message_id: mid(),
                command: "attach",
                args: {
                    protocolVersion: PROTOCOL_VERSION,
                    pluginVersion: "t",
                    commandResults: true,
                    endpoints: [{ ...DOOR_SPEC, role: "onOffLight", states: { onOff: true } }],
                },
            });
            assert.equal(reattach.error_code, undefined, JSON.stringify(reattach));
            assertFailure(await invoke, /endpoint was removed/);
            assert.ok(rig.logged.some(l => /Failing .*endpoint was removed/.test(l)), rig.logged.join("\n"));
            assert.deepEqual(resultOf(await rig.client.request(result(commandId, true))), { accepted: false });
        } finally {
            await rig.close();
        }
    });

    it("a command watcher registered over a live sink for the same endpoint fails the old sink's waiting invokes as recreated", async () => {
        // Every real recreate unwatches first (the teardown reports "removed"), so this is the one way to reach the
        // `watchCommands` safety net: a second registration while the first sink is still in place.
        const rig = await newNodeRig();
        let unwatch: (() => void) | undefined;
        try {
            const invoke = startInvoke(rig.door(), "lockDoor");
            const commandId = await nextEventCommandId(rig.client);
            unwatch = watchCommands(
                rig.door(),
                { indigoDeviceId: FRONT_DOOR, role: "doorLock", publishedAs: uniqueIdFor(FRONT_DOOR) },
                () => true,
            );
            assertFailure(await invoke, /endpoint was recreated/);
            assert.deepEqual(resultOf(await rig.client.request(result(commandId, true))), { accepted: false });
        } finally {
            unwatch?.();
            await rig.close();
        }
    });

    it("a send that fails for a socket that asked for results fails the invoke at once and leaves no wait behind", async () => {
        const rig = await newNodeRig({ commandResultTimeoutMs: 150 });
        try {
            const server = rig.server as unknown as { send: (socket: unknown, frame: { event?: string }) => boolean };
            const realSend = server.send.bind(rig.server);
            server.send = (socket, frame) => (frame.event === "command" ? false : realSend(socket, frame));
            const outcome = await pendingFor(startInvoke(rig.door(), "lockDoor"), 100);
            assert.ok(outcome !== undefined, "the invoke waited for a result that could never come");
            assertFailure(outcome, /not connected/);
            await new Promise(resolve => setTimeout(resolve, 300)); // past the 150 ms wait deadline
            assert.equal(rig.logged.filter(l => /did not answer/.test(l)).length, 0, rig.logged.join("\n"));
        } finally {
            await rig.close();
        }
    });

    it("two lock commands for one endpoint in flight: each invoke gets its own answer", async () => {
        const rig = await newNodeRig();
        try {
            const door = rig.door();
            const first = startInvoke(door, "lockDoor");
            const firstId = await nextEventCommandId(rig.client);
            const second = startInvoke(door, "unlockDoor");
            const secondId = await nextEventCommandId(rig.client);
            assert.notEqual(firstId, secondId);
            await rig.client.request(result(secondId, false, "second refused"));
            assertFailure(await second, /second refused/);
            assert.equal(await pendingFor(first, 100), undefined, "the first invoke ended with the second's answer");
            await rig.client.request(begin(firstId));
            await rig.client.request(result(firstId, true));
            assert.equal((await first).error, undefined);
        } finally {
            await rig.close();
        }
    });

    it("an old client (no commandResults): no commandId, no wait, the invoke succeeds at once", async () => {
        const rig = await newNodeRig({ commandResults: false });
        try {
            const outcome = await pendingFor(startInvoke(rig.door(), "lockDoor"), 2_000);
            assert.ok(outcome !== undefined, "the invoke waited for a plugin that never asked to be waited on");
            assert.equal(outcome.error, undefined);
            assert.deepEqual(await rig.client.next(), { event: "command", data: LOCK_COMMAND });
        } finally {
            await rig.close();
        }
    });

    it("a set_state for the lock sent BEFORE its command_result applies at once and does not delay the result", async () => {
        // The lockOnInvoke test. With matter.js's default (lock held for the whole invoke) the set_state below waits
        // on the invoke, the command_result queued behind it never gets handled, and the invoke fails at its deadline.
        const rig = await newNodeRig({ commandResultTimeoutMs: 6_000 });
        try {
            const door = rig.door();
            const invoke = startInvoke(door, "unlockDoor");
            const commandId = await nextEventCommandId(rig.client);
            assert.deepEqual(resultOf(await rig.client.request(begin(commandId))), { accepted: true });
            const started = Date.now();
            rig.client.send({
                message_id: mid(),
                command: "set_state",
                args: { indigoDeviceId: FRONT_DOOR, states: { locked: false } },
            });
            rig.client.send(result(commandId, true));
            const setState = (await rig.client.next(4_000)) as { error_code?: string; result?: unknown };
            assert.equal(setState.error_code, undefined, JSON.stringify(setState));
            const answer = (await rig.client.next(4_000)) as { result?: unknown };
            assert.deepEqual(answer.result, { accepted: true });
            assert.ok(Date.now() - started < 3_000, `set_state and the result took ${Date.now() - started} ms`);
            assert.equal((await invoke).error, undefined, "the invoke should have succeeded");
            assert.notEqual(lockStateOf(door), undefined);
            assert.equal(lockStateOf(door), 2, "set_state {locked:false} did not move lockState to Unlocked");
        } finally {
            await rig.close();
        }
    });
});
