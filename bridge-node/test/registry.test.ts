/**
 * Endpoint CRUD against a **real, un-commissioned** matter.js ServerNode.
 *
 * The protocol tests deliberately stub the Matter stack out; these do not,
 * because the things E3 has to get right — that each role's device type builds
 * at all, that `Endpoint.id` fixes the number, that a local `set_state` write
 * arrives in an offline context — are all properties of matter.js 0.17.8 and of
 * nothing we wrote. A double would only ever confirm our own assumptions.
 *
 * Each node gets its own {@link Environment} and its own scratch storage
 * directory: matter.js takes an exclusive lock per storage path, and
 * `Environment.default` is a process-wide singleton whose `storage.path` the
 * nodes would otherwise fight over.
 */

import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, describe, it, mock } from "node:test";

import { Endpoint, type EndpointType, Environment, Logger, LocalActorContext, LogLevel, ServerNode, VendorId } from "@matter/main";
import { BasicInformationServer } from "@matter/main/behaviors/basic-information";
import { BridgedDeviceBasicInformationServer } from "@matter/main/behaviors/bridged-device-basic-information";
import { ColorControlServer } from "@matter/main/behaviors/color-control";
import { DoorLockServer } from "@matter/main/behaviors/door-lock";
import { LevelControlServer } from "@matter/main/behaviors/level-control";
import { OnOffServer } from "@matter/main/behaviors/on-off";
import { PowerSourceServer } from "@matter/main/behaviors/power-source";
import { SmokeCoAlarmServer } from "@matter/main/behaviors/smoke-co-alarm";
import { WindowCoveringServer } from "@matter/main/behaviors/window-covering";
import { ColorControl } from "@matter/main/clusters/color-control";
import { DoorLock } from "@matter/main/clusters/door-lock";
import { LevelControl } from "@matter/main/clusters/level-control";
import { ColorTemperatureLightDevice } from "@matter/main/devices/color-temperature-light";
import { DimmableLightDevice } from "@matter/main/devices/dimmable-light";
import { ExtendedColorLightDevice } from "@matter/main/devices/extended-color-light";
import { OnOffLightDevice } from "@matter/main/devices/on-off-light";
import { SmokeCoAlarmDevice } from "@matter/main/devices/smoke-co-alarm";
import { AggregatorEndpoint } from "@matter/main/endpoints/aggregator";
import { DeviceTypeConformanceService } from "@matter/main/node";
import { FabricIndex, Status, StatusResponseError } from "@matter/main/types";

import { COUNTDOWNS_FILE, CountdownStore } from "../src/countdowns.js";
import { EndpointMapStore } from "../src/endpoint-map.js";
import {
    applyStates,
    endpointIdFor,
    IndigoOnOffServer,
    MIREDS_MAX,
    MIREDS_MIN,
    percentToBatteryRemaining,
    percentToCurrentLevel,
    rejectedStateKeys,
    SUPPORTED_ROLES,
    uniqueIdFor,
    watchCommands,
} from "../src/endpoints.js";
import {
    type CommandEventData,
    type EndpointSpec,
    ErrorCode,
    FAILED_ENDPOINT_WARNING_PREFIX,
    ProtocolError,
    Role,
    type RoleValue,
    STATE_NOT_APPLIED_PHRASE,
} from "../src/protocol.js";
import { EndpointRegistry } from "../src/registry.js";
import { golden } from "./stub-bridge.js";
import { closeSharedMdns, LOOPBACK, settleMatterWrites } from "./loopback.js";

const PRODUCT_NAME = "Indigo Matter Bridge";

/**
 * The bridge identity every child endpoint publishes, as node.ts builds it.
 * Spelled out here rather than imported from node.ts so these tests keep their
 * distance from the ServerNode wiring.
 *
 * **This literal pins nothing about node.ts, and used to claim it did.** It is a
 * hand-written copy, so it and `node.ts`'s `bridgedIdentity` agreed with each
 * other and with nothing else — publishing Apple's vendor id on every bridged
 * accessory left this suite green. What these tests actually pin is that the
 * registry PROPAGATES whatever identity it is given; that the identity is the
 * root node's own is pinned in `integration.test.ts`, against a real ServerNode.
 */
const BRIDGE_IDENTITY = {
    vendorName: "simons-plugins",
    vendorId: 0xfff1,
    productName: PRODUCT_NAME,
    hardwareVersion: 1,
    hardwareVersionString: "1",
    softwareVersion: 500,
    softwareVersionString: "0.5.0",
};
const scratchRoots: string[] = [];

/**
 * Scratch storage root. Honour the harness-provided scratchpad when the runner
 * sets one; otherwise a temp directory, so `npm test` works anywhere.
 */
const SCRATCH_ROOT = process.env.INDIGO_MATTER_TEST_SCRATCH ?? tmpdir();
mkdirSync(SCRATCH_ROOT, { recursive: true });

// matter.js logs a screenful per endpoint at its default level, which buries the
// TAP output. Fatal keeps a genuine stack visible without the narration.
Logger.level = "fatal";

// #330: the mDNS responder is a service on the shared Environment, so no
// node close disposes it — without this the runner cannot exit.
after(closeSharedMdns);
after(settleMatterWrites);

after(() => {
    for (const root of scratchRoots) {
        rmSync(root, { recursive: true, force: true });
    }
});

interface Harness {
    registry: EndpointRegistry;
    aggregator: Endpoint;
    node: ServerNode;
    commands: CommandEventData[];
    logs: string[];
    storagePath: string;
    map: EndpointMapStore;
    /** #203 — the real marker store (`countdowns.json`), loaded from `storagePath`. */
    countdowns: CountdownStore;
    /** #203 — the registry's wall clock; set `clock.now` to move it. */
    clock: { now: number };
    /** #203 — the §4.3 warnings the registry has raised, by key. */
    warnings: Map<string, string>;
    /** Record the live endpoints in the map, as the node's drift check does after every reconcile. */
    recordIdentities: () => void;
    close: () => Promise<void>;
}

/**
 * Build a live node. The Matter port is 0 — matter.js binds an ephemeral one,
 * so a parallel run cannot collide — and the node is never started, because
 * nothing here needs the network: endpoint numbers, state and change events are
 * all assigned at `add()` time.
 */
async function harness(
    options: {
        storagePath?: string;
        removalPacingMs?: number;
        emitThrows?: boolean;
        emitThrowsFor?: number;
        /** #203 — drop every command, as `ws-server`'s `sendEvent` does with no client attached. */
        emitDrops?: boolean;
    } = {},
): Promise<Harness> {
    const storagePath = options.storagePath ?? mkdtempSync(join(SCRATCH_ROOT, "indigo-matter-registry-"));
    if (options.storagePath === undefined) {
        scratchRoots.push(storagePath);
    }

    const environment = new Environment("test", Environment.default);
    environment.vars.set("storage.path", storagePath);
    environment.vars.set("runtime.signals", false);
    // #330: keep the responder off every other interface — see loopback.ts.
    if (LOOPBACK !== undefined) {
        environment.vars.set("mdns.networkInterface", LOOPBACK);
    }

    const node = await ServerNode.create({
        id: "indigo-matter-bridge",
        environment,
        network: { port: 0 },
        commissioning: { passcode: 20202021, discriminator: 3840 },
        productDescription: { name: PRODUCT_NAME, deviceType: AggregatorEndpoint.deviceType },
        basicInformation: {
            vendorName: "simons-plugins",
            vendorId: VendorId(0xfff1),
            productName: PRODUCT_NAME,
            productId: 0x8000,
            serialNumber: "testserial000001",
            uniqueId: "testuniqueid00000000000000000001",
        },
    });
    const aggregator = new Endpoint(AggregatorEndpoint, { id: "aggregator" });
    await node.add(aggregator);

    const commands: CommandEventData[] = [];
    const logs: string[] = [];
    const map = new EndpointMapStore(storagePath);
    map.load();
    const countdowns = new CountdownStore(storagePath);
    countdowns.load();
    const clock = { now: 1_000_000_000 };
    const warnings = new Map<string, string>();
    const registry = new EndpointRegistry({
        aggregator,
        bridgeIdentity: BRIDGE_IDENTITY,
        countdowns,
        now: () => clock.now,
        warn: (key, message) => (message === undefined ? warnings.delete(key) : warnings.set(key, message)),
        emit: data => {
            if (options.emitDrops === true) {
                return;
            }
            commands.push(data);
            if (options.emitThrows === true || options.emitThrowsFor === data.indigoDeviceId) {
                throw new Error("the command sink blew up");
            }
        },
        log: message => logs.push(message),
        removalPacingMs: options.removalPacingMs ?? 0,
        // The real wiring from node.ts, not a counter: the point of testing it
        // here is that matter.js accepts the call at all.
        onConfigurationChange: async () => {
            await node.act(agent => agent.get(BasicInformationServer).increaseConfigurationVersion());
        },
    });

    return {
        registry,
        aggregator,
        node,
        commands,
        logs,
        storagePath,
        map,
        countdowns,
        clock,
        warnings,
        recordIdentities: () => {
            map.check(
                registry.identities().map(identity => ({
                    uniqueId: identity.publishedAs,
                    endpointNumber: identity.endpointNumber,
                    role: identity.role,
                    label: identity.label,
                    battery: identity.battery,
                    deviceId: identity.indigoDeviceId,
                })),
            );
        },
        close: async () => {
            registry.close();
            await node.close();
        },
    };
}

function spec(indigoDeviceId: number, role: RoleValue, overrides: Partial<EndpointSpec> = {}): EndpointSpec {
    return {
        indigoDeviceId,
        role,
        label: `Device ${indigoDeviceId}`,
        reachable: true,
        states: {},
        options: {},
        battery: false,
        // Today's default derivation (issues #219/#240) — a test that cares
        // about a different published identity overrides it explicitly.
        publishedAs: uniqueIdFor(indigoDeviceId),
        ...overrides,
    };
}

/**
 * A role that is in no version of the §4.2 enum.
 *
 * E4 completed the v1 table, so there is no longer a *lawful* role the node
 * cannot build — but the refusal path is not dead code: PM-B deliberately keeps
 * an old bridge node alive across plugin reloads, so "a role this build has
 * never heard of" is exactly what a newer plugin sends an older node. The cast
 * is the only way to express that from inside the current typings, and it is
 * what the refusal tests below use in place of the E4 roles they used to name.
 */
const FUTURE_ROLE = "waterValve" as RoleValue;

async function rejects(run: () => Promise<unknown>, code: string): Promise<ProtocolError> {
    try {
        await run();
    } catch (error) {
        assert.ok(error instanceof ProtocolError, `expected a ProtocolError, got ${String(error)}`);
        assert.equal(error.code, code);
        return error;
    }
    throw new Error(`expected a ${code} refusal`);
}

describe("role factory", () => {
    it("builds every E3 role with bridged info and its own clusters", async () => {
        const h = await harness();
        try {
            const roles: RoleValue[] = [
                Role.onOffPlugInUnit,
                Role.onOffLight,
                Role.dimmableLight,
                Role.colorTemperatureLight,
                Role.extendedColorLight,
            ];
            await h.registry.reconcile(
                roles.map((role, index) => spec(900_001 + index, role, { label: `L${index}` })),
                false,
            );

            const byRole = new Map(h.registry.summaries().map(s => [s.role, s]));
            assert.deepEqual([...byRole.keys()].sort(), [...roles].sort());

            for (const [index, role] of roles.entries()) {
                const id = 900_001 + index;
                const endpoint = [...h.aggregator.parts].find(part => part.id === endpointIdFor(id));
                assert.ok(endpoint !== undefined, `${role} endpoint missing`);

                const info = endpoint.stateOf("bridgedDeviceBasicInformation") as Record<string, unknown>;
                assert.equal(info.nodeLabel, `L${index}`);
                assert.equal(info.uniqueId, uniqueIdFor(id));
                assert.equal(info.reachable, true);
                // Matter rejects a UniqueID equal to the SerialNumber.
                assert.notEqual(info.uniqueId, info.serialNumber);
                // ConfigurationVersion must be seeded or matter.js refuses to
                // increment it later.
                assert.equal(info.configurationVersion, 1);

                const behaviors = Object.keys(endpoint.state);
                assert.ok(behaviors.includes("onOff"), `${role} has no OnOff`);
                const needsLevel = role !== Role.onOffPlugInUnit && role !== Role.onOffLight;
                assert.equal(behaviors.includes("levelControl"), needsLevel, `${role} levelControl`);
                const needsColor = role === Role.colorTemperatureLight || role === Role.extendedColorLight;
                assert.equal(behaviors.includes("colorControl"), needsColor, `${role} colorControl`);
            }
        } finally {
            await h.close();
        }
    });

    it("gives extendedColorLight the HueSaturation feature matter.js omits", async () => {
        // matter.js 0.17.8 builds ExtendedColorLightDevice with Xy+ColorTemperature
        // only, so without the override §4.2's hue/saturation vocabulary would
        // have no attributes to write.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.extendedColorLight)], false);
            const endpoint = [...h.aggregator.parts][0];
            assert.ok(endpoint !== undefined);
            const features = endpoint.featuresOf("colorControl") as Record<string, boolean>;
            assert.equal(features.hueSaturation, true);
            assert.equal(features.colorTemperature, true);
            const color = endpoint.stateOf("colorControl") as Record<string, unknown>;
            assert.equal(typeof color.currentHue, "number");
            assert.equal(typeof color.currentSaturation, "number");
        } finally {
            await h.close();
        }
    });

    it("builds a role whose spec already carries its full initial state", async () => {
        // A plain object spread would replace the whole colorControl patch here,
        // dropping the mandatory attributes matter.js needs, and the endpoint
        // would fail construction with a bare "Behaviors have errors". Every
        // other test in this file passes `states: {}`, which is why this one
        // exists: the failure only shows when a spec supplies colour state.
        const h = await harness();
        try {
            await h.registry.reconcile(
                [
                    spec(1, Role.dimmableLight, { states: { onOff: true, level: 60 } }),
                    spec(2, Role.colorTemperatureLight, { states: { onOff: true, level: 30, colorTempMireds: 250 } }),
                    spec(3, Role.extendedColorLight, {
                        states: { onOff: true, level: 100, colorTempMireds: 320, hue: 210, saturation: 80 },
                    }),
                ],
                false,
            );
            assert.equal(h.registry.size, 3);

            const ext = [...h.aggregator.parts].find(part => part.id === endpointIdFor(3));
            const color = ext?.stateOf("colorControl") as Record<string, unknown>;
            assert.equal(color.currentHue, 148);
            assert.equal(color.currentSaturation, 203);
            assert.equal(color.colorTempPhysicalMinMireds, 153);
            assert.equal(color.colorTempPhysicalMaxMireds, 500);
            assert.equal((ext?.stateOf("levelControl") as Record<string, unknown>).currentLevel, 254);
        } finally {
            await h.close();
        }
    });

    it("refuses a role this bridge version cannot build", async () => {
        const h = await harness();
        try {
            const error = await rejects(
                () => h.registry.reconcile([spec(1, FUTURE_ROLE)], false),
                ErrorCode.internal,
            );
            assert.match(error.message, /not implemented by this bridge version/);
            // A role refusal is decided from the plan alone, so it is a genuine
            // gate — nothing was touched. (Failures *after* mutation starts get
            // no such promise; see the partial-reconcile test below.)
            assert.equal(h.registry.size, 0);
        } finally {
            await h.close();
        }
    });
});

describe("reconcile (§3.1)", () => {
    it("creates, updates and removes in one pass", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight), spec(2, Role.onOffLight)], false);
            assert.deepEqual(h.registry.summaries().map(s => [s.indigoDeviceId, s.endpointNumber]), [
                [1, 2],
                [2, 3],
            ]);

            await h.registry.reconcile(
                [spec(1, Role.onOffLight, { label: "Renamed", reachable: false }), spec(3, Role.dimmableLight)],
                false,
            );
            assert.deepEqual(h.registry.summaries().map(s => s.indigoDeviceId), [1, 3]);

            const renamed = [...h.aggregator.parts].find(part => part.id === endpointIdFor(1));
            const info = renamed?.stateOf("bridgedDeviceBasicInformation") as Record<string, unknown>;
            assert.equal(info.nodeLabel, "Renamed");
            assert.equal(info.reachable, false);
        } finally {
            await h.close();
        }
    });

    it("refuses to empty a non-empty live set, and changes nothing when it does", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight), spec(2, Role.onOffLight)], false);
            const error = await rejects(() => h.registry.reconcile([], false), ErrorCode.massRemovalRefused);
            assert.equal(error.message, "attach would remove all 2 live endpoints without intent: replace_all");
            assert.equal(h.registry.size, 2);
            assert.equal([...h.aggregator.parts].length, 2);
        } finally {
            await h.close();
        }
    });

    it("empties it when the client asks for replace_all", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight), spec(2, Role.onOffLight)], false);
            await h.registry.reconcile([], true);
            assert.equal(h.registry.size, 0);
            assert.equal([...h.aggregator.parts].length, 0);
        } finally {
            await h.close();
        }
    });

    it("recreates an endpoint whose role changed", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight), spec(2, Role.onOffLight)], false);
            await h.registry.reconcile([spec(1, Role.dimmableLight), spec(2, Role.onOffLight)], false);

            assert.deepEqual(h.registry.summaries().map(s => [s.indigoDeviceId, s.role]), [
                [1, Role.dimmableLight],
                [2, Role.onOffLight],
            ]);
            assert.ok(h.logs.some(line => line.includes("Recreating endpoint 1")));
            // The id is the identity, so the recreated endpoint keeps its number.
            assert.equal(h.registry.summaries()[0]?.endpointNumber, 2);
        } finally {
            await h.close();
        }
    });

    it("refuses a mixed set whole, leaving even the planned removals in place", async () => {
        // The dangerous shape: one supported role and one unbuildable role,
        // against a POPULATED live set. If the role check ever moved after planning — or
        // worse, into the per-spec loop — the removals would run first and the
        // user would lose accessories to a request that was refused anyway.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight), spec(2, Role.dimmableLight)], false);
            const before = h.registry.summaries();

            await rejects(
                // 2 is dropped from the desired set, so it is a planned removal;
                // 3 is a role this build cannot construct.
                () => h.registry.reconcile([spec(1, Role.onOffLight), spec(3, FUTURE_ROLE)], false),
                ErrorCode.internal,
            );

            assert.deepEqual(h.registry.summaries(), before, "the live set moved under a refused reconcile");
            assert.equal([...h.aggregator.parts].length, 2, "the Matter tree moved under a refused reconcile");
        } finally {
            await h.close();
        }
    });

    it("refuses an upsert of an unbuildable role without touching the live set", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight)], false);
            const before = h.registry.summaries();
            await rejects(() => h.registry.upsert(spec(2, FUTURE_ROLE)), ErrorCode.internal);
            assert.deepEqual(h.registry.summaries(), before);
            assert.equal([...h.aggregator.parts].length, 1);
        } finally {
            await h.close();
        }
    });

    it("accounts for a reconcile that fails after it has started mutating", async () => {
        // Once matter.js has been asked to add or close anything there is no
        // transaction to roll back to. Since #379 the reconcile RESOLVES and the
        // failure rides `failedEndpoints`; ConfigurationVersion still moves,
        // once, because the bridged-node set really did change.
        const h = await harness();
        const version = (): number =>
            (h.node.state.basicInformation as { configurationVersion?: number }).configurationVersion ?? 0;
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight), spec(2, Role.onOffLight)], false);
            const start = version();

            // 2 is removed (mutation happens), then 3 is created with states no
            // onOffLight can consume — a failure with the batch half-applied.
            await h.registry.reconcile(
                [spec(1, Role.onOffLight), spec(3, Role.onOffLight, { states: { level: 50 } })],
                false,
            );

            assert.deepEqual(h.registry.summaries().map(s => s.indigoDeviceId), [1]);
            assert.equal(version(), start + 1, "a part-applied reconcile still changed the bridged-node set");
            const failed = h.registry.failedEndpoints();
            assert.equal(failed.length, 1);
            assert.equal(failed[0]!.indigoDeviceId, 3);
            assert.equal(failed[0]!.stage, "create");
            assert.equal(failed[0]!.live, false);
            assert.equal(failed[0]!.code, ErrorCode.malformedArgs);
            assert.ok(h.logs.some(line => line.includes("1 failed")), h.logs.join("\n"));
        } finally {
            await h.close();
        }
    });

    it("paces bulk removals, and the pacing is injectable", async () => {
        const h = await harness({ removalPacingMs: 20 });
        try {
            await h.registry.reconcile([1, 2, 3].map(id => spec(id, Role.onOffLight)), false);
            const started = Date.now();
            await h.registry.reconcile([], true);
            // Three removals, two gaps. Asserted as a floor only: the point is
            // that the delay exists and is the injected one, not its precision.
            assert.ok(Date.now() - started >= 30, `bulk removal took ${Date.now() - started}ms`);
        } finally {
            await h.close();
        }
    });
});

describe("upsert / remove (§3.2, §3.3)", () => {
    it("creates when absent and returns the live endpoint number", async () => {
        const h = await harness();
        try {
            assert.deepEqual(await h.registry.upsert(spec(1, Role.onOffLight)), { endpointNumber: 2 });
            assert.deepEqual(await h.registry.upsert(spec(1, Role.onOffLight, { label: "Again" })), {
                endpointNumber: 2,
            });
        } finally {
            await h.close();
        }
    });

    it("rejects a role change with role_change (§4.1)", async () => {
        const h = await harness();
        try {
            await h.registry.upsert(spec(123456789, Role.onOffLight));
            const error = await rejects(
                () => h.registry.upsert(spec(123456789, Role.dimmableLight)),
                ErrorCode.roleChange,
            );
            assert.equal(error.message, "endpoint 123456789 is onOffLight; remove and re-add to change role");
            // Unchanged: the refusal must not half-apply the new role.
            assert.equal(h.registry.summaries()[0]?.role, Role.onOffLight);
        } finally {
            await h.close();
        }
    });

    it("removes idempotently", async () => {
        const h = await harness();
        try {
            await h.registry.upsert(spec(1, Role.onOffLight));
            assert.deepEqual(await h.registry.remove(1), { removed: true });
            assert.deepEqual(await h.registry.remove(1), { removed: false });
            assert.deepEqual(await h.registry.remove(999), { removed: false });
        } finally {
            await h.close();
        }
    });

    it("reports unknown_device for set_state and set_reachable", async () => {
        const h = await harness();
        try {
            const error = await rejects(() => h.registry.setState(123456791, { onOff: true }), ErrorCode.unknownDevice);
            assert.equal(error.message, "no live endpoint for indigoDeviceId 123456791");
            await rejects(() => h.registry.setReachable(123456791, false), ErrorCode.unknownDevice);
        } finally {
            await h.close();
        }
    });
});

/** Make one endpoint's `close()` fail, and return the switch that stops it. */
function breakClose(endpoint: Endpoint): { restore: () => void } {
    const real = endpoint.close.bind(endpoint);
    let broken = true;
    (endpoint as unknown as { close: () => Promise<void> }).close = async () => {
        if (broken) {
            throw new Error("matter.js refused to close the endpoint");
        }
        await real();
    };
    return {
        restore: () => {
            broken = false;
        },
    };
}

describe("a close that fails (§3.3)", () => {
    it("keeps the endpoint rather than orphaning it in the Matter tree", async () => {
        // The zombie this prevents: evict-then-close meant a throwing close left
        // an accessory that every paired ecosystem still shows and still routes
        // taps to, while the registry denied it existed — so its commands went
        // nowhere and the plugin's retry got `{removed: false}`, which §3.3
        // defines as *success*. Nothing anywhere would ever have reported it.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight)], false);
            const endpoint = [...h.aggregator.parts][0];
            assert.ok(endpoint !== undefined);
            const close = breakClose(endpoint);

            const error = await rejects(() => h.registry.remove(1), ErrorCode.internal);
            assert.match(error.message, /endpoint 1 failed to close/);
            assert.ok(
                h.logs.some(line => line.includes("registry and Matter tree may disagree")),
                h.logs.join("\n"),
            );

            // Still known, so a retry is an honest retry rather than a lie.
            assert.equal(h.registry.size, 1);
            // And still listening: the accessory is live in the ecosystem, so
            // the commands it produces must still reach the plugin.
            ecosystemWrite(endpoint, "onOff", "onOff", true, false);
            assert.deepEqual(h.commands, [{ indigoDeviceId: 1, command: "onOff", args: { value: true } }]);

            close.restore();
            assert.deepEqual(await h.registry.remove(1), { removed: true });
            assert.equal(h.registry.size, 0);
        } finally {
            await h.close();
        }
    });

    it("carries on past a close that fails, reporting it and removing the rest of the batch", async () => {
        const h = await harness({ removalPacingMs: 0 });
        try {
            await h.registry.reconcile([1, 2, 3].map(id => spec(id, Role.onOffLight)), false);
            const second = [...h.aggregator.parts].find(part => part.id === endpointIdFor(2));
            assert.ok(second !== undefined);
            breakClose(second);

            await h.registry.reconcile([], true);

            // 1 and 3 were removed, 2 failed and stayed: before #379 3 was never attempted.
            assert.deepEqual(h.registry.summaries().map(s => s.indigoDeviceId), [2]);
            assert.deepEqual(
                h.registry.failedEndpoints().map(f => [f.indigoDeviceId, f.stage, f.live]),
                [[2, "remove", true]],
            );
            assert.ok(h.logs.some(line => line.includes("1 failed")), h.logs.join("\n"));
        } finally {
            await h.close();
        }
    });
});

describe("one mutation at a time (§3.1)", () => {
    it("makes a second reconcile wait for the one in flight", async () => {
        // The real window: a plugin crash leaves a half-open socket, launchd
        // restarts the plugin, and its attach lands on a new socket while the
        // incumbent's paced reconcile is still seconds from finishing. Both
        // then diff and mutate the same live set. Asserted by log order,
        // because that is what shows the second one genuinely waited rather
        // than interleaving into a set that happens to look right at the end.
        const h = await harness({ removalPacingMs: 25 });
        try {
            await h.registry.reconcile([1, 2, 3].map(id => spec(id, Role.onOffLight)), false);
            h.logs.length = 0;

            const first = h.registry.reconcile([spec(1, Role.onOffLight)], false);
            const second = h.registry.reconcile(
                [spec(1, Role.onOffLight), spec(4, Role.dimmableLight)],
                false,
            );
            await Promise.all([first, second]);

            assert.deepEqual(h.registry.summaries().map(s => s.indigoDeviceId), [1, 4]);
            assert.ok(
                h.logs.some(line => line === "reconcile is waiting for an unfinished reconcile to release the registry"),
                h.logs.join("\n"),
            );

            const firstDone = h.logs.findIndex(line => line.startsWith("Reconciled endpoints:"));
            const secondStarted = h.logs.findIndex(line => line.startsWith("Endpoint 4 (dimmableLight) added"));
            assert.ok(firstDone >= 0 && secondStarted >= 0, h.logs.join("\n"));
            assert.ok(
                firstDone < secondStarted,
                `the second reconcile mutated before the first finished:\n${h.logs.join("\n")}`,
            );
        } finally {
            await h.close();
        }
    });

    it("queues set_state and remove behind an in-flight reconcile", async () => {
        const h = await harness({ removalPacingMs: 25 });
        try {
            await h.registry.reconcile([1, 2, 3].map(id => spec(id, Role.dimmableLight)), false);
            h.logs.length = 0;

            const reconcile = h.registry.reconcile([spec(1, Role.dimmableLight)], false);
            // 2 is about to be removed by the reconcile above. Without the
            // queue this races it; with it, the removal is simply already done
            // and §3.3 answers the idempotent `false`.
            const removal = h.registry.remove(2);
            const write = h.registry.setState(1, { level: 40 });
            await reconcile;
            assert.deepEqual(await removal, { removed: false });
            await write;

            const dim = [...h.aggregator.parts].find(part => part.id === endpointIdFor(1));
            assert.equal((dim?.stateOf("levelControl") as Record<string, unknown>).currentLevel, 102);
            assert.equal(
                h.logs.filter(line => line.includes("waiting for an unfinished reconcile")).length,
                2,
                h.logs.join("\n"),
            );
        } finally {
            await h.close();
        }
    });
});

describe("set_state (§3.4)", () => {
    it("writes each role's state keys through its converter", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile(
                [spec(1, Role.dimmableLight), spec(2, Role.extendedColorLight)],
                false,
            );
            await h.registry.setState(1, { onOff: true, level: 60 });
            await h.registry.setState(2, { onOff: true, level: 100, colorTempMireds: 9999, hue: 210, saturation: 80 });

            const dim = [...h.aggregator.parts].find(part => part.id === endpointIdFor(1));
            assert.equal((dim?.stateOf("onOff") as Record<string, unknown>).onOff, true);
            // 60% → round(60 × 254 / 100) = 152.
            assert.equal((dim?.stateOf("levelControl") as Record<string, unknown>).currentLevel, 152);

            const ext = [...h.aggregator.parts].find(part => part.id === endpointIdFor(2));
            const color = ext?.stateOf("colorControl") as Record<string, unknown>;
            assert.equal(color.colorTemperatureMireds, 500, "mireds should clamp to the physical maximum");
            assert.equal(color.currentHue, 148); // 210° → round(210 × 254 / 360)
            assert.equal(color.currentSaturation, 203); // 80% → round(80 × 254 / 100)
            // Hue and saturation win over a colour temperature sent alongside.
            assert.equal(color.colorMode, 0);
        } finally {
            await h.close();
        }
    });

    it("switches colorMode to mireds when a colour temperature arrives ALONE (issue #285)", async () => {
        // The other half of the test above. An ecosystem reads `colorMode` to
        // decide which attributes to believe, so a CT-only write that left the
        // mode on hue/saturation would move `colorTemperatureMireds` and be
        // ignored — the bulb stays whatever colour the last hue write made it.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(2, Role.extendedColorLight)], false);
            await h.registry.setState(2, { onOff: true, hue: 210, saturation: 80 });
            await h.registry.setState(2, { colorTempMireds: 320 });

            const ext = [...h.aggregator.parts].find(part => part.id === endpointIdFor(2));
            const color = ext?.stateOf("colorControl") as Record<string, unknown>;
            assert.equal(color.colorTemperatureMireds, 320);
            assert.equal(color.colorMode, ColorControl.ColorMode.ColorTemperatureMireds);
        } finally {
            await h.close();
        }
    });

    it("refuses a set_state whose keys the role does not speak", async () => {
        // This used to answer success. An onOffLight has no LevelControl, so
        // `{level: 50}` produced an empty patch, `applyStates` returned early
        // and §3.4 replied `{}` — and because the plugin does not await
        // `set_state`, a whole role's worth of writes could go nowhere with
        // nothing anywhere saying so. The symptom (ecosystem shows stale state)
        // is identical to the bridge being down.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight)], false);
            for (const states of [
                { level: 50, occupied: true }, // another role's vocabulary
                { level: 55 }, // the golden set_state_bad_keys frame
                { onOf: true }, // misspelt
                { onOff: "true" }, // right key, wrong type
            ]) {
                const error = await rejects(() => h.registry.setState(1, states), ErrorCode.malformedArgs);
                for (const key of Object.keys(states)) {
                    assert.ok(error.message.includes(key), `${error.message} should name ${key}`);
                }
            }
            assert.deepEqual(h.commands, []);
        } finally {
            await h.close();
        }
    });

    it("produces the golden set_state_bad_keys details verbatim (§7)", async () => {
        // The golden file carries this refusal for both suites; the string in
        // it has to be the one the node really builds.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(123456789, Role.onOffLight)], false);
            const error = await rejects(
                () => h.registry.setState(123456789, { level: 55 }),
                ErrorCode.malformedArgs,
            );
            assert.equal(
                error.message,
                "role onOffLight consumed none of the states given; rejected key(s): level (§4.2)",
            );
        } finally {
            await h.close();
        }
    });

    it("still accepts an empty states, and a partly-understood one", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.dimmableLight)], false);
            // §3.4 with nothing to say is a lawful no-op, not a refusal.
            await h.registry.setState(1, {});
            // Version skew: a newer plugin may send a key this bridge does not
            // know yet. The keys it does know must still be applied.
            await h.registry.setState(1, { onOff: true, futureKey: 1 });
            const dim = [...h.aggregator.parts][0];
            assert.equal((dim?.stateOf("onOff") as Record<string, unknown>).onOff, true);
        } finally {
            await h.close();
        }
    });

    it("publishes the FULL bridged-accessory identity on every child", async () => {
        // Every one of these is optional in the cluster (@matter/types 0.17.8:
        // only `reachable` is mandatory), so nothing enforces their presence
        // except this test — and left off, an ecosystem's accessory-detail pane
        // reads blank or "Unknown" for a bridge that does know the answers.
        // Pinned as a SET so the list cannot silently shrink.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight, { label: "Kitchen Lamp" })], false);
            const endpoint = [...h.aggregator.parts][0];
            const info = endpoint?.stateOf("bridgedDeviceBasicInformation") as Record<string, unknown>;

            // Per-accessory: from the spec.
            assert.equal(info.nodeLabel, "Kitchen Lamp");
            assert.equal(info.productLabel, "Kitchen Lamp");
            assert.equal(info.uniqueId, uniqueIdFor(1));
            assert.equal(info.reachable, true);
            assert.equal(typeof info.serialNumber, "string");

            // Bridge-wide: from the identity, and identical to what the root
            // node's BasicInformation carries.
            assert.equal(info.vendorName, BRIDGE_IDENTITY.vendorName);
            assert.equal(Number(info.vendorId), BRIDGE_IDENTITY.vendorId);
            assert.equal(info.productName, BRIDGE_IDENTITY.productName);
            assert.equal(info.hardwareVersion, BRIDGE_IDENTITY.hardwareVersion);
            assert.equal(info.hardwareVersionString, BRIDGE_IDENTITY.hardwareVersionString);
            assert.equal(info.softwareVersion, BRIDGE_IDENTITY.softwareVersion);
            assert.equal(info.softwareVersionString, BRIDGE_IDENTITY.softwareVersionString);

            // Seeded so `increaseConfigurationVersion` has something to bump.
            assert.equal(info.configurationVersion, 1);
        } finally {
            await h.close();
        }
    });

    it("matter.js RESTORES a bridged accessory's ConfigurationVersion across a restart", async () => {
        // Pins a matter.js 0.17.8 behaviour that the data model actively
        // suggests is false, so nobody re-derives the wrong answer from it.
        //
        // The bridged cluster's ConfigurationVersion carries NO data-model
        // quality (`bridged-device-basic-information.element.js`), unlike the
        // root's `quality: "N"`, and `BridgedDeviceBasicInformationServer`
        // extends only `uniqueId` to be persistent. Read that way, the seed in
        // `bridgedInfoFor` would be the live value on every start and every
        // accessory would reset to 1 on every restart — a backwards jump on an
        // attribute Matter defines as monotonic, and one matter.js guards
        // against only on the root.
        //
        // It does not happen. matter.js writes the value into its own store as
        // `root.parts.aggregator.parts.<id>.bridgedDeviceBasicInformation.configurationVersion`
        // (measured) and restores it OVER the constructor seed, so the seed
        // applies only the first time an endpoint id is created. Nothing needs
        // to persist it alongside the endpoint numbers.
        const storagePath = mkdtempSync(join(SCRATCH_ROOT, "indigo-matter-configver-"));
        scratchRoots.push(storagePath);
        const readVersion = (h: Harness): number => {
            const endpoint = [...h.aggregator.parts][0];
            const info = endpoint?.stateOf("bridgedDeviceBasicInformation") as Record<string, unknown>;
            return info.configurationVersion as number;
        };

        let raised: number;
        const first = await harness({ storagePath });
        try {
            await first.registry.reconcile([spec(1, Role.onOffLight)], false);
            assert.equal(readVersion(first), 1, "a brand-new accessory starts at the seed");
            // Drive it up through matter.js's own API, which is the only thing
            // that may change it (the value is read-only over the wire).
            await [...first.aggregator.parts][0]!.act(agent =>
                agent.get(BridgedDeviceBasicInformationServer).increaseConfigurationVersion(),
            );
            raised = readVersion(first);
            assert.ok(raised > 1, `expected the version to climb, got ${raised}`);
        } finally {
            await first.close();
        }

        // A genuinely new node and a new storage lock on the same directory.
        const second = await harness({ storagePath });
        try {
            await second.registry.reconcile([spec(1, Role.onOffLight)], false);
            assert.equal(readVersion(second), raised,
                "matter.js must restore the persisted version over the seed");
        } finally {
            await second.close();
        }
    });

    it("applies §3.5 reachability to Bridged Device Basic Information", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight)], false);
            await h.registry.setReachable(1, false);
            const endpoint = [...h.aggregator.parts][0];
            const info = endpoint?.stateOf("bridgedDeviceBasicInformation") as Record<string, unknown>;
            assert.equal(info.reachable, false);
        } finally {
            await h.close();
        }
    });
});

/**
 * #353 — a pushed `level: 0` never writes `currentLevel` (ADR-0017's rule
 * a); see {@link retainLevelWhileOff}'s doc in `src/endpoints.ts` for the
 * rule and the Alexa/HAMH#880 evidence. There is no on/off test any more —
 * an earlier rule (b) withheld the write only while the device read off, and
 * was replaced after it was measured to re-open #353 for a split-frame push
 * (see ADR-0017's "Rejected variant"); (c) and (d) below pin what changed.
 * Each test is named for the case it is adversarial against — "when could
 * this retain/lose the level and be wrong?" — not just "does retention
 * work".
 */
describe("currentLevel retention while off (#353)", () => {
    it("(a) an on-then-off push in the SAME frame retains the pre-off level, not the minimum", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.dimmableLight)], false);
            await h.registry.setState(1, { onOff: true, level: 20 });
            const dim = only(h);
            // 20% → round(20 × 254 / 100) = 51.
            assert.equal((dim.stateOf("levelControl") as Record<string, unknown>).currentLevel, 51);

            await h.registry.setState(1, { onOff: false, level: 0 });
            assert.equal(
                (dim.stateOf("levelControl") as Record<string, unknown>).currentLevel,
                51,
                "currentLevel must not collapse to the Lighting minimum in the same push that turns the light off",
            );
            assert.equal((dim.stateOf("onOff") as Record<string, unknown>).onOff, false);
        } finally {
            await h.close();
        }
    });

    it("(b) a BARE level:0 (no onOff key) retains the level regardless of what OnOff currently reads", async () => {
        // Off by construction (no onOff in the initial states), pre-seeded at
        // a known non-minimum level so retention is observable rather than
        // coincidental. Rule a never reads the OnOff attribute at all — this
        // is retention working from `rest.level === 0` alone, not from any
        // fallback onto the live attribute.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.dimmableLight, { states: { level: 40 } })], false);
            const dim = only(h);
            const before = (dim.stateOf("levelControl") as Record<string, unknown>).currentLevel;
            assert.notEqual(before, 1, "fixture setup: currentLevel must start non-minimum");
            assert.equal((dim.stateOf("onOff") as Record<string, unknown>).onOff, false, "fixture setup: must start off");

            await h.registry.setState(1, { level: 0 });
            assert.equal(
                (dim.stateOf("levelControl") as Record<string, unknown>).currentLevel,
                before,
                "a bare level:0 must retain the prior level unconditionally",
            );
        } finally {
            await h.close();
        }
    });

    it("(c) a bare level:0 retains the prior level even while OnOff still reads ON — rule a never inspects it", async () => {
        // Under rule b this was "writes 0% as currentLevel 1 when the device
        // reads ON (#353's conservative pin)" — the owner's deliberate
        // exception for "level 0 while on", which rule a removes entirely:
        // there is no on/off test left to except FROM. See (d) below for the
        // one shape that still floors to the minimum: onOff:true and level:0
        // arriving together in the SAME push.
        const h = await harness();
        try {
            await h.registry.reconcile(
                [spec(1, Role.dimmableLight, { states: { onOff: true, level: 100 } })],
                false,
            );
            const dim = only(h);
            // 100% → round(100 × 254 / 100) = 254.
            assert.equal((dim.stateOf("levelControl") as Record<string, unknown>).currentLevel, 254);

            await h.registry.setState(1, { level: 0 });
            assert.equal(
                (dim.stateOf("levelControl") as Record<string, unknown>).currentLevel,
                254,
                "a bare level:0 must retain the prior level even while the attribute reads ON",
            );
            assert.equal((dim.stateOf("onOff") as Record<string, unknown>).onOff, true, "onOff is untouched by a bare level push");
        } finally {
            await h.close();
        }
    });

    it("(d) onOff:true and level:0 in the SAME push now RETAINS the prior level (accepted cost, ADR-0017)", async () => {
        // Under rule b this floored to the minimum on the reasoning that "on
        // at level 0" should still be visible as off-like. Rule a drops that
        // exception: the owner confirmed Indigo never actually reports on at
        // brightness 0, so this combination is judged unreachable in
        // practice, and retaining here costs nothing real — pinned so a
        // future change to this behaviour is a decision, not an accident.
        const h = await harness();
        try {
            await h.registry.reconcile(
                [spec(1, Role.dimmableLight, { states: { onOff: true, level: 50 } })],
                false,
            );
            const dim = only(h);
            // 50% → round(50 × 254 / 100) = 127.
            assert.equal((dim.stateOf("levelControl") as Record<string, unknown>).currentLevel, 127);

            await h.registry.setState(1, { onOff: true, level: 0 });
            assert.equal(
                (dim.stateOf("levelControl") as Record<string, unknown>).currentLevel,
                127,
                "onOff:true and level:0 together now retains, it does not floor to the minimum",
            );
            assert.equal((dim.stateOf("onOff") as Record<string, unknown>).onOff, true);
        } finally {
            await h.close();
        }
    });

    it("(R3) a split off-push arriving LEVEL-FIRST retains at every step — the split-frame case rule a exists to fix", async () => {
        // The Indigo plugin pushes one diff per callback with no coalescing
        // of its own, so an off can arrive as two frames instead of one, in
        // either order, depending on which plugin owns the device. Under the
        // OLD attribute-gated rule (rule b), this EXACT sequence ended at
        // currentLevel 1: `{level: 0}` arrived while the OnOff attribute
        // still read on (from the prior frame), so rule b wrote the minimum
        // right there — before the following `{onOff: false}` frame ever
        // ran. This is the measured re-opening of #353 recorded in
        // ADR-0017's "Rejected variant" section. Rule a never inspects onOff
        // at all, so it retains through both frames regardless of order.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.dimmableLight)], false);
            await h.registry.setState(1, { onOff: true, level: 20 });
            const dim = only(h);
            // 20% → round(20 × 254 / 100) = 51.
            assert.equal((dim.stateOf("levelControl") as Record<string, unknown>).currentLevel, 51);

            await h.registry.setState(1, { level: 0 });
            assert.equal(
                (dim.stateOf("levelControl") as Record<string, unknown>).currentLevel,
                51,
                "currentLevel must retain immediately after the level-only frame, before onOff:false ever arrives",
            );

            await h.registry.setState(1, { onOff: false });
            assert.equal(
                (dim.stateOf("levelControl") as Record<string, unknown>).currentLevel,
                51,
                "currentLevel must still be retained once the device is confirmed off",
            );
            assert.equal((dim.stateOf("onOff") as Record<string, unknown>).onOff, false);
        } finally {
            await h.close();
        }
    });

    it("(R4) a split off-push arriving ONOFF-FIRST also retains at every step", async () => {
        // The other frame order. Rule b already handled this order correctly
        // (by the time `{level: 0}` arrived, the attribute already read
        // off), so this is not the failing case — it is here so both orders
        // are pinned side by side and neither can regress independently.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.dimmableLight)], false);
            await h.registry.setState(1, { onOff: true, level: 20 });
            const dim = only(h);
            assert.equal((dim.stateOf("levelControl") as Record<string, unknown>).currentLevel, 51);

            await h.registry.setState(1, { onOff: false });
            assert.equal(
                (dim.stateOf("levelControl") as Record<string, unknown>).currentLevel,
                51,
                "currentLevel must be untouched by an onOff-only frame",
            );

            await h.registry.setState(1, { level: 0 });
            assert.equal(
                (dim.stateOf("levelControl") as Record<string, unknown>).currentLevel,
                51,
                "currentLevel must still be retained once the trailing level:0 frame lands",
            );
            assert.equal((dim.stateOf("onOff") as Record<string, unknown>).onOff, false);
        } finally {
            await h.close();
        }
    });

    it("(e) level:0 is ALWAYS a consumed, successful key — never refused, on, off, or turning off, including once the strip empties the whole patch", async () => {
        // The trap this guards: a levelPatch that could answer {} for
        // level:0 would make rejectedStateKeys call it unconsumed for
        // reporting purposes — but statePatchOrRefuse only actually refuses
        // when the WHOLE patch comes back empty. {onOff:false, level:0}
        // would still yield a non-empty patch from onOff alone, so it is
        // never at risk; the only push a `{}` levelPatch could get wrongly
        // refused is a BARE {level:0}, which is exactly what this test goes
        // on to exercise once the device is off and retainLevelWhileOff
        // strips level back out, leaving nothing else in the patch either.
        assert.deepEqual(rejectedStateKeys(Role.dimmableLight, { level: 0 }), []);

        const h = await harness();
        try {
            await h.registry.reconcile(
                [spec(1, Role.dimmableLight, { states: { onOff: true, level: 50 } })],
                false,
            );
            // Every onOff/level:0 combination below must SUCCEED (no throw).
            await h.registry.setState(1, { level: 0 });
            await h.registry.setState(1, { onOff: true, level: 0 });
            await h.registry.setState(1, { onOff: false, level: 0 });

            // Now off. A bare level:0 has nothing left in the patch once
            // retainLevelWhileOff strips currentLevel back out — the empty
            // patch must still be a lawful no-op, not a refusal.
            await h.registry.setState(1, { level: 0 });
            // A repeated {onOff:false, level:0} while already off must also
            // succeed — onOff alone keeps the patch non-empty.
            await h.registry.setState(1, { onOff: false, level: 0 });

            // A wrong-typed level is a different key entirely and must still
            // be refused exactly as before this change.
            await rejects(() => h.registry.setState(1, { level: "0" }), ErrorCode.malformedArgs);
        } finally {
            await h.close();
        }
    });

    it("(mutation kill, #357) a bare level:0 and a routine off never reach endpoint.set() — pins retainLevelWhileOff's own emptied-key deletion", async () => {
        // A mutant that skips `delete patch[LEVEL_CONTROL]` once levelControl
        // is left empty survives the behavioural tests in this block: the patch
        // still comes back as {levelControl: {}} instead of {}, so
        // applyStates' own empty-patch early return never fires and a
        // pointless `endpoint.set({levelControl: {}})` goes out per off push
        // instead of the lawful no-op (e) pins. Benign on matter.js 0.17.8,
        // but a real transaction per off dimmer per attach replay — and if
        // the onOff half's act() throws, the error would say it "applied the
        // residual attributes" when the residual was empty and there was
        // nothing to apply.
        // The onOff half goes through endpoint.act(), a separate call path
        // from endpoint.set() (see applyStates), so shadowing `set` alone
        // isolates the level half this pins.
        const h = await harness();
        try {
            await h.registry.reconcile(
                [spec(1, Role.dimmableLight, { states: { onOff: true, level: 20 } })],
                false,
            );
            const dim = only(h);
            const dimWithSet = dim as unknown as { set: (...args: unknown[]) => Promise<unknown> };
            const originalSet = dimWithSet.set;
            let setCalls = 0;
            dimWithSet.set = function (...args: unknown[]) {
                setCalls++;
                return originalSet.apply(dim, args);
            };
            try {
                await h.registry.setState(1, { onOff: false, level: 0 });
                assert.equal(setCalls, 0, "onOff:false + level:0 must not reach endpoint.set()");
                await h.registry.setState(1, { level: 0 });
                assert.equal(setCalls, 0, "a bare level:0, already off, must not reach endpoint.set()");
            } finally {
                dimWithSet.set = originalSet;
            }
        } finally {
            await h.close();
        }
    });

    it("(f) a later on-push with a real level overwrites a retained value normally", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.dimmableLight)], false);
            await h.registry.setState(1, { onOff: true, level: 20 }); // currentLevel 51
            await h.registry.setState(1, { onOff: false, level: 0 }); // retained at 51
            await h.registry.setState(1, { onOff: true, level: 35 });
            const dim = only(h);
            // 35% → round(35 × 254 / 100) = 89.
            assert.equal((dim.stateOf("levelControl") as Record<string, unknown>).currentLevel, 89);
        } finally {
            await h.close();
        }
    });

    it("(g) a replayed full state set (registry.update / re-attach) retains the level, not just a bare setState", async () => {
        // `registry.ts#update` (reached by reconciling the SAME
        // indigoDeviceId again with an unchanged role/battery) replays the
        // FULL spec.states through applyStates on every attach — exactly
        // what a plugin restart's reconcile does. If retention only worked
        // for setState's direct path, a restart replay would still floor the
        // level to 1 (the Lighting minimum) from under a light that never
        // actually changed.
        const h = await harness();
        try {
            await h.registry.reconcile(
                [spec(1, Role.dimmableLight, { states: { onOff: true, level: 20 } })],
                false,
            );
            const dim = only(h);
            assert.equal((dim.stateOf("levelControl") as Record<string, unknown>).currentLevel, 51);

            await h.registry.reconcile(
                [spec(1, Role.dimmableLight, { states: { onOff: false, level: 0 } })],
                false,
            );
            assert.equal(
                (dim.stateOf("levelControl") as Record<string, unknown>).currentLevel,
                51,
                "a replayed off+level:0 must retain, not reset, the level",
            );
            assert.equal((dim.stateOf("onOff") as Record<string, unknown>).onOff, false);
        } finally {
            await h.close();
        }
    });

    it("(h) a FRESH endpoint created off with level:0 keeps the Lighting minimum — known limit until its first turn-on", async () => {
        // No prior on-level exists anywhere to retain: createEndpoint does
        // not call retainLevelWhileOff (see that function's own "known
        // limits" doc), so LEVEL_CONTROL_INITIAL's default (1) is what
        // construction keeps. This is one of two known-limit shapes #353
        // does not fix — the other is an accessory that already existed and
        // was off before this fix was installed, whose persisted
        // currentLevel was already at the same minimum; both self-heal on
        // that accessory's first turn-on, which this test does not need to
        // drive since it is the fresh-endpoint half specifically.
        const h = await harness();
        try {
            await h.registry.reconcile(
                [spec(1, Role.dimmableLight, { states: { onOff: false, level: 0 } })],
                false,
            );
            const dim = only(h);
            assert.equal((dim.stateOf("levelControl") as Record<string, unknown>).currentLevel, 1);
        } finally {
            await h.close();
        }
    });

    it("(i) the retention rule holds on every level-bearing role", async () => {
        for (const role of [Role.dimmableLight, Role.colorTemperatureLight, Role.extendedColorLight] as const) {
            const h = await harness();
            try {
                await h.registry.reconcile([spec(1, role)], false);
                await h.registry.setState(1, { onOff: true, level: 20 });
                const dim = only(h);
                assert.equal((dim.stateOf("levelControl") as Record<string, unknown>).currentLevel, 51, role);

                await h.registry.setState(1, { onOff: false, level: 0 });
                assert.equal(
                    (dim.stateOf("levelControl") as Record<string, unknown>).currentLevel,
                    51,
                    `${role}: currentLevel must not collapse while off`,
                );
            } finally {
                await h.close();
            }
        }
    });

    it("(j) a level command issued while off computes its target against the RETAINED level, not the minimum", async () => {
        // Pins the read side of retention: there is no stepLogic override —
        // stock matter.js's own stepLogic reads `currentLevel` off the live
        // endpoint, adds the step to it, and hands the sum to
        // IndigoLevelControlServer's overridden transition(), so a retained
        // 51 (not the old floor-to-1 behaviour) must be what a step's target
        // is computed from. executeIfOff (LEVEL_CONTROL_INITIAL) is what lets
        // this plain command reach the override at all while the attribute
        // reads off — see the executeIfOff tests below for that half on its
        // own.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.dimmableLight)], false);
            await h.registry.setState(1, { onOff: true, level: 20 }); // currentLevel 51
            await h.registry.setState(1, { onOff: false, level: 0 }); // retained at 51
            const endpoint = only(h);
            assert.equal((endpoint.stateOf("levelControl") as Record<string, unknown>).currentLevel, 51);

            await endpoint.act(agent =>
                agent.get(LevelLighting).step({
                    stepMode: LevelControl.StepMode.Up,
                    stepSize: 10,
                    transitionTime: null,
                    optionsMask: {},
                    optionsOverride: {},
                }),
            );
            // 51 + 10 = 61 → round(61 × 100 / 254) = 24. A pre-#353 bridge
            // would have stepped from 1, reporting setLevel 4 instead.
            assert.deepEqual(h.commands, [{ indigoDeviceId: 1, command: "setLevel", args: { level: 24 } }]);
        } finally {
            await h.close();
        }
    });

    it("(mutation kill) the off strip removes ONLY currentLevel, not the rest of the patch — colorTempMireds rides along on a colorTemperatureLight", async () => {
        // Adversarial against a strip that deletes every non-onOff cluster
        // key instead of just `currentLevel`: every plugin restart replays
        // exactly this shape (a full state replay) for every off colour
        // light, so a strip that is too broad would silently drop the
        // colour temperature on every one of them.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.colorTemperatureLight)], false);
            await h.registry.setState(1, { onOff: true, level: 20, colorTempMireds: 300 });
            const dim = only(h);
            assert.equal((dim.stateOf("levelControl") as Record<string, unknown>).currentLevel, 51);
            assert.equal(
                (dim.stateOf("colorControl") as Record<string, unknown>).colorTemperatureMireds,
                300,
            );

            await h.registry.setState(1, { onOff: false, level: 0, colorTempMireds: 400 });
            assert.equal(
                (dim.stateOf("levelControl") as Record<string, unknown>).currentLevel,
                51,
                "currentLevel must still be retained",
            );
            assert.equal(
                (dim.stateOf("colorControl") as Record<string, unknown>).colorTemperatureMireds,
                400,
                "colorTemperatureMireds riding alongside the stripped level must still be written",
            );
            assert.equal((dim.stateOf("onOff") as Record<string, unknown>).onOff, false);
        } finally {
            await h.close();
        }
    });

    it("(mutation kill) the off strip removes ONLY currentLevel, not the rest of the patch — hue/saturation ride along on an extendedColorLight", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.extendedColorLight)], false);
            await h.registry.setState(1, { onOff: true, level: 20, hue: 180, saturation: 50 });
            const dim = only(h);
            assert.equal((dim.stateOf("levelControl") as Record<string, unknown>).currentLevel, 51);
            const before = dim.stateOf("colorControl") as Record<string, unknown>;
            assert.equal(before.currentHue, 127); // 180° → round(180 × 254 / 360)
            assert.equal(before.currentSaturation, 127); // 50% → round(50 × 254 / 100)

            await h.registry.setState(1, { onOff: false, level: 0, hue: 210, saturation: 80 });
            assert.equal(
                (dim.stateOf("levelControl") as Record<string, unknown>).currentLevel,
                51,
                "currentLevel must still be retained",
            );
            const after = dim.stateOf("colorControl") as Record<string, unknown>;
            assert.equal(after.currentHue, 148, "hue riding alongside the stripped level must still be written"); // 210° → round(210 × 254 / 360)
            assert.equal(
                after.currentSaturation,
                203,
                "saturation riding alongside the stripped level must still be written",
            ); // 80% → round(80 × 254 / 100)
            assert.equal((dim.stateOf("onOff") as Record<string, unknown>).onOff, false);
        } finally {
            await h.close();
        }
    });

    it("(mutation kill) only an EXACT level:0 is withheld while off — 35% and 1% both write normally", async () => {
        // Adversarial against a retention guard broadened to `level <= 1` (or
        // any other near-zero band): the rule is "exactly 0", nothing else.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.dimmableLight)], false);
            await h.registry.setState(1, { onOff: true, level: 20 }); // currentLevel 51
            await h.registry.setState(1, { onOff: false, level: 0 }); // retained at 51
            const dim = only(h);
            assert.equal((dim.stateOf("levelControl") as Record<string, unknown>).currentLevel, 51);

            // A bare, non-zero level while off is NOT retention — it writes
            // normally, exactly like it would while on.
            await h.registry.setState(1, { level: 35 });
            assert.equal(
                (dim.stateOf("levelControl") as Record<string, unknown>).currentLevel,
                89, // 35% → round(35 × 254 / 100)
                "level:35 while off must write normally, not be retained",
            );

            // level:1 is not level:0 either — it is the ordinary Lighting
            // minimum write, not a retention case.
            await h.registry.setState(1, { onOff: false, level: 1 });
            assert.equal(
                (dim.stateOf("levelControl") as Record<string, unknown>).currentLevel,
                3, // 1% → round(1 × 254 / 100)
                "level:1 while off must write normally, not be retained",
            );
        } finally {
            await h.close();
        }
    });

    it("(mutation kill) retention still strips currentLevel when the SAME push also carries batteryLevel", async () => {
        // Adversarial against retention being gated on `battery === undefined`
        // (the branch `applyStates` uses to pick statePatch vs.
        // statePatchOrRefuse) instead of running unconditionally after it.
        const h = await harness();
        try {
            await h.registry.reconcile(
                [spec(1, Role.dimmableLight, { battery: true, states: { onOff: true, level: 20 } })],
                false,
            );
            const dim = only(h);
            assert.equal((dim.stateOf("levelControl") as Record<string, unknown>).currentLevel, 51);

            await h.registry.setState(1, { onOff: false, level: 0, batteryLevel: 48 });
            assert.equal(
                (dim.stateOf("levelControl") as Record<string, unknown>).currentLevel,
                51,
                "currentLevel must still be retained alongside a batteryLevel write",
            );
            assert.equal(
                (dim.stateOf("powerSource") as Record<string, unknown>).batPercentRemaining,
                96, // 48% → 48 × 2
            );

            // A later bare level:0 + batteryLevel push, still off, must also
            // retain rather than floor to the minimum.
            await h.registry.setState(1, { level: 0, batteryLevel: 40 });
            assert.equal(
                (dim.stateOf("levelControl") as Record<string, unknown>).currentLevel,
                51,
                "currentLevel must still be retained on a bare level:0 + batteryLevel push",
            );
            assert.equal(
                (dim.stateOf("powerSource") as Record<string, unknown>).batPercentRemaining,
                80, // 40% → 40 × 2
            );
        } finally {
            await h.close();
        }
    });

    it("(create-path persistence, issue #355) a fresh Registry against old storage keeps the persisted currentLevel under a level:0 create (ADR-0017 holds through create-time applyStates)", async () => {
        // NOT the normal bridge-node restart. That path is `restore.test.ts`'s
        // "issue #353: currentLevel retention over a REAL node restart" test:
        // a real `BridgeNode` restart runs `restoreEndpoints()` (issue #141)
        // BEFORE the plugin's attach, so the endpoint is already LIVE by the
        // time attach arrives and `registry.reconcile()` takes the UPDATE
        // branch — `applyStates`, where `retainLevelWhileOff` (#353) actually
        // runs.
        //
        // This test instead drives a brand-new `Registry` instance straight
        // against old matter.js storage — `#live` is in-memory and starts
        // empty on ANY fresh `Registry`, storage or not, so this second
        // `reconcile()` always takes the CREATE branch, never UPDATE.
        // Production reaches this specific shape only for an endpoint
        // `restoreEndpoints()` did not rebuild while matter.js itself still
        // holds persisted state for it — a narrower, unverified-end-to-end
        // gap tracked separately as issue #355. Since #355's fix `create()`
        // runs `applyStates` on this path, so `retainLevelWhileOff` (#353 /
        // ADR-0017) IS exercised here: `createEndpoint`'s construction patch
        // carries `currentLevel: 1`, matter.js's own restore beats it, and
        // the create-time `level: 0` push must then leave that restored
        // value alone. (Before #355's fix this test passed on matter.js's
        // restore alone.)
        const storagePath = mkdtempSync(join(SCRATCH_ROOT, "indigo-matter-353-restart-"));
        scratchRoots.push(storagePath);

        const first = await harness({ storagePath });
        try {
            await first.registry.reconcile([spec(1, Role.dimmableLight)], false);
            await first.registry.setState(1, { onOff: true, level: 20 }); // currentLevel 51
            // Deliberately `{onOff: false}` alone, NOT `{onOff: false,
            // level: 0}` — a level:0 push here would run through
            // retainLevelWhileOff (#353) and exercise the very fix this
            // test's own comment says is not exercised. Omitting level
            // leaves currentLevel at 51 regardless of that fix.
            await first.registry.setState(1, { onOff: false });
            assert.equal(
                (only(first).stateOf("levelControl") as Record<string, unknown>).currentLevel,
                51,
            );
        } finally {
            await first.close();
        }

        // A genuinely new Registry, same storage lock — mirrors the
        // ConfigurationVersion-restart test above and "gives an id the same
        // number across a node restart", NOT `restoreEndpoints()`.
        const second = await harness({ storagePath });
        try {
            // create()'s construction states, as this would-be attach spec
            // would carry them — level:0 included.
            await second.registry.reconcile(
                [spec(1, Role.dimmableLight, { states: { onOff: false, level: 0 } })],
                false,
            );
            const dim = only(second);
            assert.equal(
                (dim.stateOf("levelControl") as Record<string, unknown>).currentLevel,
                51,
                "matter.js's own restore must not lose the persisted level under a fresh Registry's create",
            );
            assert.equal((dim.stateOf("onOff") as Record<string, unknown>).onOff, false);
            // Same reasoning as the endpoint-number restart test: rebuilding
            // from persisted state must stay silent on the wire.
            assert.deepEqual(second.commands, [], "a create from persisted storage sprayed command events");
        } finally {
            await second.close();
        }
    });

    // (k), the matter.js scene quirk (a scene recall to exactly the retained
    // level while off is skipped by #applySceneValues's own equality guard —
    // see IndigoLevelControlServer's class doc for the guard itself) is not
    // pinned here: it needs a commissioned ScenesManagement fixture this
    // harness does not otherwise build, and the guard itself is pre-existing,
    // not introduced by this change. Noted as a known limit in ADR-0017 and
    // DEVICE-NOTES.md instead of sunk into a bespoke harness for one
    // adversarial case.
});

/** A matter.js `$Changed` observable, as much of it as these tests drive. */
interface ChangeObservable {
    emit(value: unknown, oldValue: unknown, context: unknown): void;
}

/** A matter.js cluster *event* observable, as much of it as these tests drive. */
interface EventObservable {
    on(handler: (payload: Record<string, unknown>) => void): void;
}

/**
 * Stand in for a controller writing an attribute.
 *
 * A real remote write needs a commissioned fabric and a session, which is a
 * disproportionate amount of machinery for what is being checked: that our
 * handler is on the *real* observable and reads the context matter.js passes
 * it. Emitting on that observable with a non-offline context exercises exactly
 * that path — `RemoteActorContext` declares `offline?: false`.
 */
function ecosystemWrite(
    endpoint: Endpoint,
    behavior: string,
    attribute: string,
    value: unknown,
    previous: unknown,
): void {
    const events = endpoint.eventsOf(behavior) as unknown as Record<string, ChangeObservable | undefined>;
    const observable = events[`${attribute}$Changed`];
    assert.ok(observable !== undefined, `${behavior}.${attribute}$Changed does not exist`);
    observable.emit(value, previous, { offline: false });
}

describe("command events and the echo guard (§4.2, §6.4)", () => {
    it("emits no command event for our own set_state writes", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.extendedColorLight)], false);
            await h.registry.setState(1, { onOff: true, level: 60, colorTempMireds: 320 });
            await h.registry.setState(1, { hue: 210, saturation: 80 });
            await h.registry.setState(1, { onOff: false });
            assert.deepEqual(h.commands, [], "a local write echoed back as a command event");
        } finally {
            await h.close();
        }
    });

    it("emits no command event for a plain onOff role's set_state (#143 twin)", async () => {
        // The extendedColorLight test above already pins this for a role whose
        // onOff cluster is a side effect of the colour/level clusters; this pins
        // it for the roles whose *only* cluster is OnOff, since #143 changes
        // exactly how those roles' pushes reach the attribute.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight)], false);
            await h.registry.setState(1, { onOff: true });
            await h.registry.setState(1, { onOff: false });
            assert.deepEqual(h.commands, [], "a local onOff write echoed back as a command event");
        } finally {
            await h.close();
        }
    });

    it("emits the §4.2 payload for each attribute an ecosystem changes (WATCH_* backstop pin)", async () => {
        // Since #143, onOff/currentLevel/colorTemperatureMireds/currentHue
        // are no longer written by any code path this bridge controls — the
        // command-conversion overrides never write an attribute, so under
        // normal operation none of these observables ever fires. They stay
        // wired anyway as backstops (see WATCH_LEVEL's own doc): this test
        // pins that IF something ever did write one of these attributes in a
        // remote context again — a matter.js upgrade, a code path this PR
        // did not anticipate — the watcher would still turn it into the
        // right §4.2 frame, rather than the change vanishing silently.
        // ecosystemWrite() simulates that "something", since a real
        // invocation cannot any more (the overrides intercept it first).
        const h = await harness();
        try {
            await h.registry.reconcile([spec(7, Role.extendedColorLight)], false);
            const endpoint = [...h.aggregator.parts][0];
            assert.ok(endpoint !== undefined);
            // Seed hue/saturation locally so the paired reads have known values.
            await h.registry.setState(7, { hue: 210, saturation: 80 });
            h.commands.length = 0;

            ecosystemWrite(endpoint, "onOff", "onOff", true, false);
            ecosystemWrite(endpoint, "levelControl", "currentLevel", 152, 1);
            ecosystemWrite(endpoint, "colorControl", "colorTemperatureMireds", 320, 153);
            ecosystemWrite(endpoint, "colorControl", "currentHue", 148, 0);
            // WATCH_SATURATION is the one backstop the rows above never
            // exercised — it pairs with hue from state the same way
            // WATCH_HUE pairs with saturation from state.
            ecosystemWrite(endpoint, "colorControl", "currentSaturation", 127, 203);

            assert.deepEqual(h.commands, [
                { indigoDeviceId: 7, command: "onOff", args: { value: true } },
                { indigoDeviceId: 7, command: "setLevel", args: { level: 60 } },
                { indigoDeviceId: 7, command: "setColorTemp", args: { colorTempMireds: 320 } },
                // setColor carries both halves; the saturation comes from state.
                { indigoDeviceId: 7, command: "setColor", args: { hue: 210, saturation: 80 } },
                // setColor carries both halves; the hue comes from state.
                { indigoDeviceId: 7, command: "setColor", args: { hue: 210, saturation: 50 } },
            ]);
        } finally {
            await h.close();
        }
    });

    it("a real moveToLevelWithOnOff emits both frames and moves NEITHER attribute (#143 boundary fence)", async () => {
        // Before #143, LevelControlServer.couple() (LevelControlServer.js:
        // 363-398) wrote `agent.get(OnOffServer).state.onOff` DIRECTLY when a
        // *WithOnOff command turned the light on or off — it never called
        // on()/off(), so it reached Indigo purely through WATCH_ON_OFF, and a
        // real invocation could not exercise it (endpoint.act() always opens
        // an offline LocalActorContext, which the echo guard would have
        // swallowed). #143's override never calls couple() at all — the
        // whole method body is replaced — so this is now a REAL invocation,
        // and the assertion is stronger than the old fence's: not just that
        // both frames arrive, but that neither attribute moves. Both facts
        // are the direct consequence of never calling couple() or writing
        // `this.state.currentLevel`/`agent.get(OnOffServer).state.onOff`.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.dimmableLight, { states: { onOff: false } })], false);
            const endpoint = only(h);

            await endpoint.act(agent =>
                agent.get(LevelLighting).moveToLevelWithOnOff({
                    level: 128,
                    transitionTime: null,
                    optionsMask: {},
                    optionsOverride: {},
                }),
            );

            // setLevel ALONE for the up direction (#239): Indigo's
            // turn-on-to-level does the turn-on, and the leading onOff frame
            // was live-observed racing the level command's Z-Wave reports.
            assert.deepEqual(h.commands, [
                { indigoDeviceId: 1, command: "setLevel", args: { level: 50 } },
            ]);
            assert.equal(
                (endpoint.stateOf("onOff") as Record<string, unknown>).onOff,
                false,
                "the invocation must not have moved onOff",
            );
            assert.equal(
                (endpoint.stateOf("levelControl") as Record<string, unknown>).currentLevel,
                1,
                "the invocation must not have moved currentLevel",
            );
        } finally {
            await h.close();
        }
    });

    it("stops listening once the endpoint is removed", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight)], false);
            const endpoint = [...h.aggregator.parts][0];
            assert.ok(endpoint !== undefined);

            ecosystemWrite(endpoint, "onOff", "onOff", true, false);
            assert.equal(h.commands.length, 1, "the listener should be live before removal");

            await h.registry.remove(1);
            assert.equal(h.registry.size, 0);

            // The endpoint object survives in this test's hand; the listener must
            // not, or a removed export would keep talking to the plugin.
            ecosystemWrite(endpoint, "onOff", "onOff", false, true);
            assert.equal(h.commands.length, 1, "a removed endpoint still emitted");

            // #143: `remove()` closes the underlying matter.js endpoint (unlike
            // `registry.close()`, which only unwatches), so an invocation on it
            // is refused by matter.js's own construction lifecycle before it
            // ever reaches COMMAND_SINKS — the same guarantee the door lock's
            // "refuses an invocation on a removed endpoint outright" test pins.
            await assert.rejects(async () => endpoint.act(agent => agent.get(OnOffServer).on()));
            assert.equal(h.commands.length, 1, "a removed endpoint still reported an invocation");
        } finally {
            await h.close();
        }
    });

    it("stops listening when the registry closes", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight)], false);
            const endpoint = [...h.aggregator.parts][0];
            assert.ok(endpoint !== undefined);
            h.registry.close();
            ecosystemWrite(endpoint, "onOff", "onOff", true, false);
            assert.deepEqual(h.commands, []);
        } finally {
            await h.close();
        }
    });
});

describe("listener wiring is not allowed to fail quietly (§4.2)", () => {
    it("throws at construction when a watched observable is missing", async () => {
        // Simulates the regression the throw exists for: matter.js renames an
        // attribute, or drops one with a feature, and the observable this role
        // subscribes to is simply not there. Skipping it — which is what the
        // code used to do — leaves the accessory fully controllable in the
        // ecosystem with its entire `setLevel` family silently disconnected,
        // and nothing in any log to say why Indigo stopped responding.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.dimmableLight)], false);
            const endpoint = [...h.aggregator.parts][0];
            assert.ok(endpoint !== undefined);

            // A Proxy, not a spread: matter.js serves these observables from the
            // prototype, so a spread would drop *all* of them and the test would
            // pass for the wrong reason (on the first watch, not the one meant).
            const realEventsOf = endpoint.eventsOf.bind(endpoint);
            (endpoint as unknown as { eventsOf: (behavior: string) => unknown }).eventsOf = (behavior: string) => {
                const events = realEventsOf(behavior) as Record<string, unknown>;
                if (behavior !== "levelControl") {
                    return events;
                }
                return new Proxy(events, {
                    get: (target, property, receiver) =>
                        property === "currentLevel$Changed" ? undefined : Reflect.get(target, property, receiver),
                });
            };

            assert.throws(
                () => watchCommands(
                    endpoint, { indigoDeviceId: 1, role: Role.dimmableLight, publishedAs: uniqueIdFor(1) }, () => {},
                ),
                (error: unknown) => {
                    assert.ok(error instanceof ProtocolError);
                    assert.equal(error.code, ErrorCode.internal);
                    assert.match(error.message, /endpoint 1 \(dimmableLight\)/);
                    assert.match(error.message, /levelControl\.currentLevel\$Changed/);
                    return true;
                },
            );
        } finally {
            await h.close();
        }
    });

    it("contains a throwing command sink instead of taking the process down", async () => {
        // The handler runs inside matter.js's observable, inside the commit of
        // a remote write. An escaping throw becomes an unhandled rejection, and
        // this process exits on those — one bad payload would take the bridge
        // and every exported accessory with it.
        const h = await harness({ emitThrows: true });
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight)], false);
            const endpoint = [...h.aggregator.parts][0];
            assert.ok(endpoint !== undefined);

            assert.doesNotThrow(() => ecosystemWrite(endpoint, "onOff", "onOff", true, false));

            const dropped = h.logs.filter(line => line.includes("Dropped a onOff.onOff change for endpoint 1"));
            assert.equal(dropped.length, 1, h.logs.join("\n"));
            // The stack, not just the message: this is a node-side bug report.
            assert.match(dropped[0] ?? "", /the command sink blew up/);
            assert.match(dropped[0] ?? "", /at /);

            // And the endpoint is still usable afterwards.
            assert.doesNotThrow(() => ecosystemWrite(endpoint, "onOff", "onOff", false, true));
            assert.equal(h.commands.length, 2);
        } finally {
            await h.close();
        }
    });
});

describe("LevelControl transition handling (§6.4)", () => {
    it("pins managedTransitionTimeHandling off on every level-bearing role", async () => {
        // With managed transitions on, matter.js drives a moveToLevel in steps
        // of its own — written offline — and the echo guard would eat every one
        // of them, so an ecosystem dimming a lamp would never reach Indigo.
        // 0.17.8 already defaults this off; the pin is what stops a future
        // default flip severing the whole setLevel family in silence.
        const h = await harness();
        try {
            const roles = [Role.dimmableLight, Role.colorTemperatureLight, Role.extendedColorLight];
            await h.registry.reconcile(
                roles.map((role, index) => spec(700_001 + index, role)),
                false,
            );
            for (const [index, role] of roles.entries()) {
                const endpoint = [...h.aggregator.parts].find(part => part.id === endpointIdFor(700_001 + index));
                const level = endpoint?.stateOf("levelControl") as Record<string, unknown>;
                assert.equal(level.managedTransitionTimeHandling, false, `${role} manages transitions`);
            }
        } finally {
            await h.close();
        }
    });
});

describe("ConfigurationVersion (PRD §5.3)", () => {
    it("bumps the bridge's version when the endpoint set changes, and not otherwise", async () => {
        const h = await harness();
        const version = (): number =>
            (h.node.state.basicInformation as { configurationVersion?: number }).configurationVersion ?? 0;
        try {
            const start = version();
            await h.registry.reconcile([spec(1, Role.onOffLight)], false);
            assert.equal(version(), start + 1, "an added endpoint is a configuration change");

            // A label/state update is not a configuration change: the bridged
            // node set is the same, and controllers do not need to re-read it.
            await h.registry.reconcile([spec(1, Role.onOffLight, { label: "Renamed" })], false);
            assert.equal(version(), start + 1);

            await h.registry.remove(1);
            assert.equal(version(), start + 2, "a removed endpoint is a configuration change");
        } finally {
            await h.close();
        }
    });
});

describe("endpoint-number stability (PRD §4.3 / XAC5)", () => {
    it("gives an id the same number across a node restart", async () => {
        const storagePath = mkdtempSync(join(SCRATCH_ROOT, "indigo-matter-restart-"));
        scratchRoots.push(storagePath);

        const first = await harness({ storagePath });
        let before: [number, number][];
        try {
            await first.registry.reconcile([1, 2, 3].map(id => spec(id, Role.onOffLight)), false);
            before = first.registry.summaries().map(s => [s.indigoDeviceId, s.endpointNumber]);
        } finally {
            await first.close();
        }

        const second = await harness({ storagePath });
        try {
            // Deliberately a different creation order: if numbers came from
            // iteration order rather than from the persisted id map, this is
            // where the accessories would swap identities.
            await second.registry.reconcile([3, 1, 2].map(id => spec(id, Role.onOffLight)), false);
            assert.deepEqual(
                second.registry.summaries().map(s => [s.indigoDeviceId, s.endpointNumber]),
                before,
            );
            // Nothing on the wire from a restart. Rebuilding the endpoints
            // writes their initial state, and if any of those writes reached
            // the plugin as a `command` the bridge would replay the whole
            // export back at Indigo on every node restart — every exported
            // device commanded to whatever the node happened to have persisted.
            assert.deepEqual(second.commands, [], "a restart sprayed command events");
        } finally {
            await second.close();
        }
    });
});

/** A migrated identity's new driving device: drives identity `indigo-1`, is not 1. */
const REPLACEMENT_DEVICE = 700_000_001;

describe("supersede & published identity (issue #240)", () => {
    it("publishes the OLD UniqueID and SerialNumber for a migrated identity", async () => {
        // The PR5 design F7/F8 pin: the only identity a controller can see is
        // the endpoint number plus the bridged Basic Information attributes,
        // and matter.js does NOT persist `uniqueId`/`serialNumber` —
        // whatever is declared at construction is what is published. A
        // migrated accessory is therefore only "the same accessory" to Apple
        // Home if BOTH are derived from `publishedAs` rather than from the
        // device now driving it; derive either from `indigoDeviceId` and
        // every paired ecosystem sees a brand-new accessory, room and scenes
        // gone.
        const h = await harness();
        try {
            await h.registry.reconcile(
                [spec(REPLACEMENT_DEVICE, Role.onOffLight, { publishedAs: uniqueIdFor(1) })], false,
            );
            const endpoint = only(h);
            assert.equal(endpoint.id, uniqueIdFor(1), "Endpoint.id IS the published identity");

            const info = endpoint.stateOf("bridgedDeviceBasicInformation") as Record<string, unknown>;
            assert.equal(info.uniqueId, uniqueIdFor(1), "the OLD identity, not indigo-<driving device>");
            assert.equal(info.serialNumber, "1", "stripped from the PUBLISHED identity, not the device id");
            assert.notEqual(info.uniqueId, info.serialNumber, "Matter rejects a UniqueID equal to the SerialNumber");
        } finally {
            await h.close();
        }
    });

    it("routes a command from a migrated accessory to the NEW Indigo device", async () => {
        // The COMMAND_SINKS indirection (owner decision 2). The sink is keyed
        // on `Endpoint.id` — which IS `publishedAs` — while the value carries
        // the driving `indigoDeviceId`. Key it on `indigo-<indigoDeviceId>`
        // instead and an ecosystem-originated command on a migrated
        // accessory finds no sink at all: Apple Home says the accessory did
        // not respond, for ever, and nothing in Indigo moves.
        const h = await harness();
        try {
            await h.registry.reconcile(
                [spec(REPLACEMENT_DEVICE, Role.onOffLight, { publishedAs: uniqueIdFor(1) })], false,
            );
            const endpoint = only(h);
            h.commands.length = 0;

            await endpoint.act(agent => agent.get(OnOffLighting).on());

            assert.deepEqual(
                h.commands,
                [{ indigoDeviceId: REPLACEMENT_DEVICE, command: "onOff", args: { value: true } }],
                "the command must reach the device driving the accessory NOW, not the one its identity names",
            );
        } finally {
            await h.close();
        }
    });

    it("a role change takes a fresh endpoint number and never reuses the retired one", async () => {
        // The PR5 design F1 pin, at registry level: a role change that bumps the
        // generation (an up-to-date plugin) is a supersede, not an in-place
        // recreate — the new `Endpoint.id` gets a number matter.js has never
        // handed out before, and the retired one stays retired.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight)], false);
            const before = h.registry.summaries()[0]?.endpointNumber;
            assert.ok(before !== undefined);

            await h.registry.reconcile([spec(1, Role.dimmableLight, { publishedAs: "indigo-1~2" })], false);
            const after = h.registry.summaries()[0];
            assert.equal(after?.publishedAs, "indigo-1~2");
            assert.notEqual(after?.endpointNumber, before, "the new identity must not reuse the retired number");
            assert.ok(
                h.logs.some(line => line.startsWith("Superseding endpoint 1: role onOffLight → dimmableLight.")),
                h.logs.join("\n"),
            );
            assert.ok(h.logs.some(line => line.includes("issue #240")));
            assert.ok(h.logs.some(line => line.includes("The retired number is never reused.")));

            // A brand-new device added in the same batch must not be handed
            // the number the supersede just retired either (PR5 design F1: the allocator
            // never reuses anything, regardless of who is asking).
            await h.registry.reconcile(
                [spec(1, Role.dimmableLight, { publishedAs: "indigo-1~2" }), spec(2, Role.onOffLight)], false,
            );
            const newDevice = h.registry.summaries().find(s => s.indigoDeviceId === 2);
            assert.notEqual(newDevice?.endpointNumber, before);
        } finally {
            await h.close();
        }
    });

    it("does not call this shape a supersession, or print role X → X (comment-analyzer C2)", async () => {
        // ONE device, ONE removal, ONE create, and the identity left behind
        // is an ORDINARY orphan. The broad "removal + create for the same
        // device" rule logged "identity … is being retired … never reused"
        // about it — the opposite of what the map does — and printed "role
        // onOffLight → onOffLight", which reads as a role change nobody
        // asked for.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight)], false);
            h.logs.length = 0;

            // Device 1 stops publishing indigo-1 and starts publishing
            // indigo-99 — not a generation bump of its own identity.
            await h.registry.reconcile(
                [spec(1, Role.onOffLight, { publishedAs: uniqueIdFor(99) })], false,
            );

            assert.ok(
                !h.logs.some(line => line.startsWith("Superseding endpoint")),
                `not a supersession: ${h.logs.join("\n")}`,
            );
            assert.ok(
                !h.logs.some(line => line.includes("The retired number is never reused.")),
                `the old identity stays an ordinary orphan and keeps its number: ${h.logs.join("\n")}`,
            );
            assert.ok(
                h.logs.some(
                    line =>
                        line.includes(`moving from accessory identity ${uniqueIdFor(1)}`) &&
                        line.includes(`to ${uniqueIdFor(99)}`) &&
                        line.includes("ordinary left-behind accessory"),
                ),
                `expected the identity-move line, got ${h.logs.join("\n")}`,
            );
        } finally {
            await h.close();
        }
    });

    it("a battery gain keeps the same endpoint number", async () => {
        // Guards the existing behaviour: owner decision 4 (§9) — only a role
        // change supersedes, and only when the plugin bumps the generation. A
        // battery gain is always the in-place recreate, identity unmoved.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight, { battery: false })], false);
            const before = h.registry.summaries()[0]?.endpointNumber;

            await h.registry.reconcile([spec(1, Role.onOffLight, { battery: true })], false);
            const after = h.registry.summaries()[0];
            assert.equal(after?.publishedAs, "indigo-1");
            assert.equal(after?.endpointNumber, before);
        } finally {
            await h.close();
        }
    });

    it("refuses an upsert that would move a live endpoint's published identity", async () => {
        const h = await harness();
        try {
            await h.registry.upsert(spec(1, Role.onOffLight));
            const error = await rejects(
                () => h.registry.upsert(spec(1, Role.onOffLight, { publishedAs: "indigo-1~2" })),
                ErrorCode.roleChange,
            );
            assert.match(error.message, /supersession/);
            // Unchanged: the refusal must not half-apply the new identity —
            // only the plugin's remove-then-add `replace()` may retire one.
            assert.equal(h.registry.summaries()[0]?.publishedAs, "indigo-1");
        } finally {
            await h.close();
        }
    });
});

// ---------------------------------------------------------------------------
// E4: the roles that complete the v1 §4.2 table
// ---------------------------------------------------------------------------

/** The §4.2 roles E4 added, with the behaviour each one must carry. */
const E4_BEHAVIORS: [RoleValue, string][] = [
    [Role.occupancySensor, "occupancySensing"],
    [Role.contactSensor, "booleanState"],
    [Role.temperatureSensor, "temperatureMeasurement"],
    [Role.humiditySensor, "relativeHumidityMeasurement"],
    [Role.lightSensor, "illuminanceMeasurement"],
    [Role.pressureSensor, "pressureMeasurement"],
    [Role.flowSensor, "flowMeasurement"],
    [Role.thermostat, "thermostat"],
    [Role.doorLock, "doorLock"],
    [Role.windowCovering, "windowCovering"],
];

/**
 * The covering behaviour as the bridge builds it. `goToLiftPercentage` only
 * exists on the position-aware variant, so `agent.get()` needs the same
 * `.with()` the role factory used — the bare `WindowCoveringServer` type does
 * not carry the command.
 */
const PositionAwareCovering = WindowCoveringServer.with("Lift", "PositionAwareLift");

/**
 * The OnOff behaviour as every onOff-bearing role builds it. `onTime`/
 * `offWaitTime`/`onWithTimedOff` only exist with the Lighting feature, so
 * `agent.get()` needs the same `.with()` the role factory used — mirrors
 * {@link PositionAwareCovering}.
 */
const OnOffLighting = OnOffServer.with("Lighting");

/**
 * The LevelControl behaviour as every level-bearing role builds it, post-#143.
 * `agent.get()` needs the exact `.with()` the role factory used — mirrors
 * {@link OnOffLighting}/{@link PositionAwareCovering}.
 */
const LevelLighting = LevelControlServer.with("Lighting", "OnOff");

/**
 * The ColorControl behaviour as `extendedColorLight`/`colorTemperatureLight`
 * build it, post-#143. Mirrors {@link LevelLighting}.
 */
const ColorFull = ColorControlServer.with("HueSaturation", "Xy", "ColorTemperature");
const ColorCt = ColorControlServer.with("ColorTemperature");

/**
 * Poll until `check` passes (or the cap expires — the following assertion then
 * reports the real shortfall). The countdown tests used to sleep a fixed 400ms
 * against ~200ms timer deadlines, which a loaded CI runner can blow through;
 * polling keeps them fast when healthy and honest when not.
 */
async function waitFor(check: () => boolean, capMs = 1500): Promise<void> {
    const deadline = Date.now() + capMs;
    while (!check() && Date.now() < deadline) {
        await new Promise(resolve => setTimeout(resolve, 25));
    }
}

/** The one endpoint a single-spec reconcile produced. */
function only(h: Harness): Endpoint {
    const endpoint = [...h.aggregator.parts][0];
    assert.ok(endpoint !== undefined, "the reconcile built no endpoint");
    return endpoint;
}

/**
 * `extractCtBounds`'s one warn line goes through matter.js's own `Logger`,
 * not `h.logs` — this file's `Logger.level = "fatal"` (above) keeps that
 * quiet for every OTHER destination, so a dedicated destination with its own
 * `level` (the legacy `addLogger` `defaultLogLevel` option sets it directly
 * rather than inheriting the process-wide default) is what actually observes
 * it.
 */
function captureWarnLogs(): { lines: string[]; stop: () => void } {
    const lines: string[] = [];
    const id = `ct-bounds-registry-test-${Math.random().toString(36).slice(2)}`;
    Logger.addLogger(id, (_level, formattedLog) => lines.push(formattedLog), { defaultLogLevel: LogLevel.WARN });
    return { lines, stop: () => Logger.removeLogger(id) };
}

/** A single endpoint's own `BridgedDeviceBasicInformation.ConfigurationVersion`. */
function childVersion(endpoint: Endpoint): number {
    return (endpoint.stateOf("bridgedDeviceBasicInformation") as { configurationVersion?: number })
        .configurationVersion as number;
}

describe("driving-device rekey (issue #246/ADR-0011)", () => {
    it("moves the identity to the new device without touching the endpoint number", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight)], false);
            const before = h.registry.summaries()[0]?.endpointNumber;
            assert.ok(before !== undefined);

            // Device 2 takes over the identity device 1 was publishing —
            // same role, no battery gain: the migrate shape.
            await h.registry.reconcile([spec(2, Role.onOffLight, { publishedAs: "indigo-1" })], false);
            const after = h.registry.summaries()[0];
            assert.equal(after?.indigoDeviceId, 2);
            assert.equal(after?.publishedAs, "indigo-1");
            assert.equal(after?.endpointNumber, before, "a rekey must not reallocate the endpoint number");
        } finally {
            await h.close();
        }
    });

    it("re-keys #live: the old device id is unknown, the new one is live", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight)], false);
            await h.registry.reconcile([spec(2, Role.onOffLight, { publishedAs: "indigo-1" })], false);

            const error = await rejects(() => h.registry.setState(1, { onOff: true }), ErrorCode.unknownDevice);
            assert.equal(error.message, "no live endpoint for indigoDeviceId 1");
            // The new device id is fully live, not just present in `summaries()`.
            await h.registry.setState(2, { onOff: true });
        } finally {
            await h.close();
        }
    });

    it("routes a command raised after a rekey to the NEW device id", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight)], false);
            await h.registry.reconcile([spec(2, Role.onOffLight, { publishedAs: "indigo-1" })], false);
            const endpoint = only(h);
            h.commands.length = 0;

            await endpoint.act(agent => agent.get(OnOffLighting).on());

            assert.deepEqual(
                h.commands,
                [{ indigoDeviceId: 2, command: "onOff", args: { value: true } }],
                "a command raised after a rekey must reach the device now driving the accessory",
            );
        } finally {
            await h.close();
        }
    });

    it("applies the new label without bumping ConfigurationVersion", async () => {
        const h = await harness();
        const version = (): number =>
            (h.node.state.basicInformation as { configurationVersion?: number }).configurationVersion ?? 0;
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight)], false);
            const start = version();

            await h.registry.reconcile(
                [spec(2, Role.onOffLight, { label: "Renamed", publishedAs: "indigo-1" })], false,
            );

            assert.equal(version(), start, "no paired ecosystem needs to re-read PartsList for a rekey");
            const endpoint = only(h);
            const info = endpoint.stateOf("bridgedDeviceBasicInformation") as Record<string, unknown>;
            assert.equal(info.nodeLabel, "Renamed");
            assert.ok(
                h.logs.some(
                    line =>
                        line.includes("Endpoint 2 now drives accessory identity indigo-1") &&
                        line.includes("replacing device 1") &&
                        line.includes("no paired ecosystem sees any change"),
                ),
                h.logs.join("\n"),
            );
        } finally {
            await h.close();
        }
    });

    it("a rekey does not trip the mass-removal guard on a single-export bridge", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight)], false);
            // Without the rekey bucket this would plan an ordinary `update`
            // against device 2 (unknown to `#live`) and throw `unknown_device`
            // — or, if it were miscounted as a removal, `mass_removal_refused`.
            await h.registry.reconcile([spec(2, Role.onOffLight, { publishedAs: "indigo-1" })], false);
            assert.equal(h.registry.size, 1);
        } finally {
            await h.close();
        }
    });

    it("refuses the whole attach when two rekeys claim the same source identity, before mutating anything", async () => {
        // Two desired specs racing for the SAME identity — a shape
        // `parseEndpointSpecs` refuses at the wire layer, constructed here
        // directly against `reconcile()` to reach the registry's own runtime
        // guard: both plan as a rekey from `fromDeviceId: 1` off the SAME
        // pre-mutation snapshot, so the second one finds `#live` already
        // moved by the first. This USED to log and skip — the plugin's
        // `attach` reported `told=True` over a rekey that never landed
        // (finding #246/ADR-0011); it must now abort the whole reconcile.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight)], false);

            const error = await rejects(
                () =>
                    h.registry.reconcile(
                        [
                            spec(2, Role.onOffLight, { publishedAs: "indigo-1" }),
                            spec(3, Role.onOffLight, { publishedAs: "indigo-1" }),
                        ],
                        false,
                    ),
                ErrorCode.internal,
            );
            assert.ok(
                error.message.includes("indigo-1") &&
                    error.message.includes("device 3") &&
                    error.message.includes("device 1") &&
                    error.message.includes("disagree"),
                error.message,
            );
            // A broken invariant is a whole-attach failure BEFORE any mutation:
            // device 1 is still live under its own key and nothing moved.
            assert.deepEqual(h.registry.summaries().map(s => s.indigoDeviceId), [1]);
            assert.deepEqual(h.registry.failedEndpoints(), []);
            await h.registry.setState(1, { onOff: true });
        } finally {
            await h.close();
        }
    });

    it("combines a rekey with a real removal — the ● migrate-onto-an-exported-target case", async () => {
        const h = await harness();
        const version = (): number =>
            (h.node.state.basicInformation as { configurationVersion?: number }).configurationVersion ?? 0;
        try {
            await h.registry.reconcile(
                [spec(1, Role.onOffLight), spec(106, Role.onOffLight)],
                false,
            );
            const before = h.registry.summaries().find(s => s.indigoDeviceId === 1)?.endpointNumber;
            assert.ok(before !== undefined);
            const startVersion = version();

            // Device 106 already has its own accessory ("indigo-106") and now
            // migrates onto device 1's identity ("indigo-1") — the ●-target
            // convention: device 106's OWN accessory is removed, and the
            // migrated identity takes its place, driven by 106.
            await h.registry.reconcile([spec(106, Role.onOffLight, { publishedAs: "indigo-1" })], false);

            assert.equal(h.registry.size, 1, "exactly one endpoint must survive");
            const after = h.registry.summaries()[0];
            assert.equal(after?.indigoDeviceId, 106);
            assert.equal(after?.publishedAs, "indigo-1");
            assert.equal(after?.endpointNumber, before, "the surviving endpoint keeps indigo-1's ORIGINAL number");
            assert.equal([...h.aggregator.parts].length, 1, "indigo-106's endpoint must be closed");

            h.commands.length = 0;
            const endpoint = only(h);
            await endpoint.act(agent => agent.get(OnOffLighting).on());
            assert.deepEqual(
                h.commands,
                [{ indigoDeviceId: 106, command: "onOff", args: { value: true } }],
                "the surviving endpoint must be driven by 106, not the retired device 1",
            );

            // The removal is real wire activity; the rekey adds nothing on
            // top of it — exactly one bump, not two.
            assert.equal(version(), startVersion + 1, "ConfigurationVersion must bump EXACTLY once");
        } finally {
            await h.close();
        }
    });

    it("swaps two drivers without corrupting #live (a hand-edited .indiPref shape)", async () => {
        const h = await harness();
        const version = (): number =>
            (h.node.state.basicInformation as { configurationVersion?: number }).configurationVersion ?? 0;
        try {
            await h.registry.reconcile(
                [spec(1, Role.onOffLight), spec(106, Role.onOffLight)],
                false,
            );
            const before1 = h.registry.summaries().find(s => s.indigoDeviceId === 1)?.endpointNumber;
            const before106 = h.registry.summaries().find(s => s.indigoDeviceId === 106)?.endpointNumber;
            assert.ok(before1 !== undefined && before106 !== undefined);
            const startVersion = version();

            // `parseEndpointSpecs` accepts this — no duplicate device id or
            // identity — and sequential (non-two-phase) rekey processing
            // would corrupt it: the first rekey's `#live.set()` would
            // overwrite the entry the second one still needs to read.
            await h.registry.reconcile(
                [
                    spec(1, Role.onOffLight, { publishedAs: "indigo-106" }),
                    spec(106, Role.onOffLight, { publishedAs: "indigo-1" }),
                ],
                false,
            );

            assert.equal(h.registry.size, 2, "both endpoints must survive a swap cycle");
            const summaries = new Map(h.registry.summaries().map(s => [s.indigoDeviceId, s]));
            assert.equal(summaries.get(1)?.publishedAs, "indigo-106");
            assert.equal(summaries.get(1)?.endpointNumber, before106, "1 now drives what 106 used to drive");
            assert.equal(summaries.get(106)?.publishedAs, "indigo-1");
            assert.equal(summaries.get(106)?.endpointNumber, before1, "106 now drives what 1 used to drive");
            assert.equal(version(), startVersion, "a pure rekey pair bumps nothing — no wire activity at all");

            const endpointIndigo1 = [...h.aggregator.parts].find(part => part.id === "indigo-1");
            const endpointIndigo106 = [...h.aggregator.parts].find(part => part.id === "indigo-106");
            assert.ok(endpointIndigo1 !== undefined && endpointIndigo106 !== undefined);

            h.commands.length = 0;
            await endpointIndigo1?.act(agent => agent.get(OnOffLighting).on());
            await endpointIndigo106?.act(agent => agent.get(OnOffLighting).on());
            assert.deepEqual(
                h.commands,
                [
                    { indigoDeviceId: 106, command: "onOff", args: { value: true } },
                    { indigoDeviceId: 1, command: "onOff", args: { value: true } },
                ],
                "commands must route to the EXCHANGED device ids after a swap",
            );
        } finally {
            await h.close();
        }
    });

    it("(R5, #353/ADR-0017) rekey carry-over: the migrated identity keeps the OLD device's retained level, kept deliberately", async () => {
        // For the NEW physical device this is a level it never itself
        // confirmed — retained purely on the strength of the OLD device's
        // history. Kept on purpose (not closed as a gap): ADR-0011 treats a
        // migrate as the same logical accessory, and resetting the level on
        // rekey would expose the migrated accessory to exactly the
        // first-turn-on 100% override ADR-0017 exists to prevent. It heals
        // the moment device 2 is itself turned on for real. See ADR-0017's
        // "Consequences" (the rekey bullet) for the same ruling in prose.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.dimmableLight)], false);
            await h.registry.setState(1, { onOff: true, level: 80 }); // 80% → round(80 × 254 / 100) = 203
            await h.registry.setState(1, { onOff: false, level: 0 }); // retained at 203
            const before = only(h);
            assert.equal((before.stateOf("levelControl") as Record<string, unknown>).currentLevel, 203);

            h.commands.length = 0;
            // Device 2 takes over the identity device 1 was publishing — same
            // role, off with its own fresh level:0 — a real rekey, not a
            // remove+add.
            await h.registry.reconcile(
                [spec(2, Role.dimmableLight, { publishedAs: "indigo-1", states: { onOff: false, level: 0 } })],
                false,
            );

            const after = only(h);
            assert.equal(after, before, "a rekey reuses the SAME Endpoint object, not a new one");
            assert.equal(h.registry.summaries()[0]?.indigoDeviceId, 2, "the identity is now driven by device 2");
            assert.equal(
                (after.stateOf("levelControl") as Record<string, unknown>).currentLevel,
                203,
                "the migrated identity keeps device 1's retained level, not device 2's own unconfirmed minimum",
            );
            assert.equal((after.stateOf("onOff") as Record<string, unknown>).onOff, false);
            assert.deepEqual(h.commands, [], "a rekey must not emit any command events");
        } finally {
            await h.close();
        }
    });
});

describe("upsert claimed-identity refusal (issue #246/ADR-0011)", () => {
    it("refuses an upsert whose OWN device is not live but whose identity is live on another", async () => {
        const h = await harness();
        try {
            await h.registry.upsert(spec(1, Role.onOffLight));
            const error = await rejects(
                () => h.registry.upsert(spec(2, Role.onOffLight, { publishedAs: "indigo-1" })),
                ErrorCode.roleChange,
            );
            assert.equal(
                error.message,
                "accessory identity indigo-1 is live on device 1; upsert_endpoint cannot move it to device 2 — " +
                    "a driving-device change must go through a full attach reconcile (the plugin's migrate flow), " +
                    "not upsert_endpoint",
            );
            // Refused, not half-applied: device 2 was never created, device 1
            // still drives the identity.
            assert.equal(h.registry.size, 1);
            assert.equal(h.registry.summaries()[0]?.indigoDeviceId, 1);
        } finally {
            await h.close();
        }
    });
});

describe("recreate removal resolved by publishedAs (issue #246)", () => {
    it("removes the LIVE endpoint even when a recreate also changes the driving device", async () => {
        // The pre-#240 version-skew fallback (role change at an unchanged
        // identity), combined with a device-id change — the one shape
        // `planReconcile` refuses to treat as a rekey and falls back to
        // `recreate` for. `spec.indigoDeviceId` (2) is the device taking
        // over, NOT the one whose endpoint must be closed (1) — resolving
        // the removal by `spec.indigoDeviceId` would leave device 1's
        // endpoint behind and then fail `create()` on a duplicate
        // `Endpoint.id`.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight)], false);
            const before = h.registry.summaries()[0]?.endpointNumber;

            await h.registry.reconcile(
                [spec(2, Role.dimmableLight, { publishedAs: "indigo-1" })], false,
            );

            assert.deepEqual(h.registry.summaries().map(s => s.indigoDeviceId), [2]);
            assert.equal(h.registry.summaries()[0]?.role, Role.dimmableLight);
            assert.equal([...h.aggregator.parts].length, 1, "device 1's endpoint must not survive the recreate");
            // Same `Endpoint.id` ("indigo-1" both before and after), so — like
            // any other in-place recreate — matter.js hands back the SAME
            // persisted number, not a fresh one.
            assert.ok(before !== undefined);
            assert.equal(h.registry.summaries()[0]?.endpointNumber, before);
        } finally {
            await h.close();
        }
    });
});

describe("role factory (E4)", () => {
    it("supports every role in the §4.2 enum", () => {
        // The E4 completion criterion, asserted rather than described: the
        // table and the enum are now the same set, so an enum addition without
        // a factory fails here first.
        assert.deepEqual([...SUPPORTED_ROLES].sort(), [...(Object.values(Role) as RoleValue[])].sort());
    });

    it("builds each E4 role with bridged info and exactly its own cluster", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile(
                E4_BEHAVIORS.map(([role], index) => spec(910_001 + index, role, { label: `E4-${index}` })),
                false,
            );
            assert.equal(h.registry.size, E4_BEHAVIORS.length);

            for (const [index, [role, behavior]] of E4_BEHAVIORS.entries()) {
                const id = 910_001 + index;
                const endpoint = [...h.aggregator.parts].find(part => part.id === endpointIdFor(id));
                assert.ok(endpoint !== undefined, `${role} endpoint missing`);

                const info = endpoint.stateOf("bridgedDeviceBasicInformation") as Record<string, unknown>;
                assert.equal(info.nodeLabel, `E4-${index}`);
                assert.equal(info.uniqueId, uniqueIdFor(id));
                assert.notEqual(info.uniqueId, info.serialNumber);
                assert.equal(info.configurationVersion, 1);

                const behaviors = Object.keys(endpoint.state);
                assert.ok(behaviors.includes(behavior), `${role} has no ${behavior}`);
                // None of the E4 roles is a light: an accidental OnOff would
                // mean the device type was picked wrong.
                assert.ok(!behaviors.includes("onOff"), `${role} unexpectedly has OnOff`);
            }
        } finally {
            await h.close();
        }
    });

    it("builds every E4 role from a spec that already carries its full state", async () => {
        // The colour-state construction bug in reverse: thermostat and doorLock
        // both supply mandatory attributes through `initialState`, and a spec's
        // own `states` has to merge with those rather than replace them.
        const h = await harness();
        try {
            await h.registry.reconcile(
                [
                    spec(1, Role.thermostat, {
                        states: {
                            localTemperatureC: 20.5,
                            heatingSetpointC: 21,
                            coolingSetpointC: 24,
                            systemMode: "heat",
                        },
                    }),
                    spec(2, Role.doorLock, { states: { locked: true } }),
                    spec(3, Role.windowCovering, { states: { position: 70 } }),
                ],
                false,
            );
            assert.equal(h.registry.size, 3);

            const thermostat = [...h.aggregator.parts].find(part => part.id === endpointIdFor(1));
            const state = thermostat?.stateOf("thermostat") as Record<string, unknown>;
            assert.equal(state.localTemperature, 2050);
            assert.equal(state.occupiedHeatingSetpoint, 2100);
            assert.equal(state.occupiedCoolingSetpoint, 2400);
            assert.equal(state.systemMode, 4, "SystemMode.Heat");
            // Supplied by initialState and NOT clobbered by the spec's states.
            assert.equal(state.controlSequenceOfOperation, 4, "ControlSequenceOfOperation.CoolingAndHeating");

            const lock = [...h.aggregator.parts].find(part => part.id === endpointIdFor(2));
            const lockState = lock?.stateOf("doorLock") as Record<string, unknown>;
            assert.equal(lockState.lockState, 1, "LockState.Locked");
            assert.equal(lockState.operatingMode, 0, "OperatingMode.Normal — from initialState");

            const covering = [...h.aggregator.parts].find(part => part.id === endpointIdFor(3));
            const position = covering?.stateOf("windowCovering") as Record<string, unknown>;
            // 70 % open is 30 % closed. This is the inversion, on a real endpoint.
            assert.equal(position.currentPositionLiftPercent100ths, 3000);
            assert.equal(position.targetPositionLiftPercent100ths, 3000);
        } finally {
            await h.close();
        }
    });
});

describe("sensor set_state (§3.4, E4)", () => {
    /** role → the §4.2 states to push, and the `measuredValue` they must produce. */
    const CASES: [RoleValue, string, Record<string, unknown>, unknown][] = [
        [Role.temperatureSensor, "temperatureMeasurement", { temperatureC: 21.5 }, 2150],
        [Role.humiditySensor, "relativeHumidityMeasurement", { humidityPct: 48 }, 4800],
        [Role.lightSensor, "illuminanceMeasurement", { lux: 100 }, 20_001],
        // 0.1 kPa, not kPa — the conversion most likely to be wrong by 10x.
        [Role.pressureSensor, "pressureMeasurement", { pressureKPa: 101.3 }, 1013],
        [Role.flowSensor, "flowMeasurement", { flowM3h: 1.25 }, 13],
    ];

    for (const [role, behavior, states, expected] of CASES) {
        it(`writes ${role} on the cluster's own scale`, async () => {
            const h = await harness();
            try {
                await h.registry.reconcile([spec(1, role)], false);
                await h.registry.setState(1, states);
                assert.equal((only(h).stateOf(behavior) as Record<string, unknown>).measuredValue, expected);
                assert.deepEqual(h.commands, [], "a sensor emitted a command");
            } finally {
                await h.close();
            }
        });
    }

    it("writes the occupancy bitmap, not a bare boolean", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.occupancySensor)], false);
            await h.registry.setState(1, { occupied: true });
            // matter.js models the attribute as an `Occupancy` bitmap instance
            // whose bit 0 is the whole meaning, so the field is read rather
            // than the object compared — a deepEqual against a plain object
            // fails on the class, not on the value.
            const occupancy = (): unknown =>
                ((only(h).stateOf("occupancySensing") as Record<string, unknown>).occupancy as { occupied: boolean })
                    .occupied;
            assert.equal(occupancy(), true);
            await h.registry.setState(1, { occupied: false });
            assert.equal(occupancy(), false);
        } finally {
            await h.close();
        }
    });

    it("emits OccupancyChanged when — and only when — a push moves occupancy (#276)", async () => {
        // The event, not the attribute, is what event-driven ecosystems act
        // on — confirmed live post-fix (#276); pre-fix this was inference
        // only, since the event never existed to observe directly: Alexa
        // subscribes events wildcard, was never seen reading the
        // `occupancy` attribute, and ignored the attribute reports the
        // bridge did deliver. The sensor roles that DO emit an event
        // (contactSensor, waterLeakDetector — matter.js's stock
        // BooleanStateServer ships ChangeEvent unconditionally) update fine
        // in Alexa; occupancySensor, the one role that emitted none, was the
        // one that never updated. An attribute-only test passes with the
        // OccupancyEvent feature missing, which is exactly the bug: the
        // accessory attaches and the attribute is correct, but nothing
        // downstream ever moves.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.occupancySensor, { states: { occupied: false } })], false);
            const features = only(h).featuresOf("occupancySensing") as Record<string, boolean>;
            assert.equal(features.passiveInfrared, true);
            assert.equal(features.occupancyEvent, true, "occupancySensing exposes no occupancyEvent feature");

            const events: Record<string, unknown>[] = [];
            const observable = (only(h).eventsOf("occupancySensing") as unknown as Record<string, EventObservable>)
                .occupancyChanged;
            assert.ok(observable !== undefined, "occupancySensing exposes no occupancyChanged event");
            observable.on(payload => events.push(payload));

            await h.registry.setState(1, { occupied: true });
            assert.equal(events.length, 1, "occupancy becoming true raised no OccupancyChanged");
            assert.deepEqual(events[0]?.occupancy, { occupied: true });

            // A push that repeats what occupancy already says is not a change.
            await h.registry.setState(1, { occupied: true });
            assert.equal(events.length, 1, "an unchanged occupancy raised an OccupancyChanged");

            await h.registry.setState(1, { occupied: false });
            assert.equal(events.length, 2);
            assert.deepEqual(events[1]?.occupancy, { occupied: false });
        } finally {
            await h.close();
        }
    });

    it("does not phantom-emit OccupancyChanged for a seeded initial state (#276)", async () => {
        // `occupied: true` here is baked into the endpoint's CONSTRUCTOR
        // options (createEndpoint's initial patch), not written as a change
        // from some prior value — there is no "prior value" at construction.
        // A push that repeats that seeded baseline must therefore raise
        // nothing, the same as any other unchanged push. If initial-state
        // application ever stopped seeding the real attribute (e.g. wrote it
        // through a path matter.js treats as a transition from `undefined`),
        // this would start phantom-emitting motion to every ecosystem on
        // every bridge restart, for a sensor that never actually moved.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.occupancySensor, { states: { occupied: true } })], false);
            const events: Record<string, unknown>[] = [];
            const observable = (only(h).eventsOf("occupancySensing") as unknown as Record<string, EventObservable>)
                .occupancyChanged;
            assert.ok(observable !== undefined, "occupancySensing exposes no occupancyChanged event");
            observable.on(payload => events.push(payload));

            await h.registry.setState(1, { occupied: true });
            assert.equal(events.length, 0, "a push repeating the seeded initial state raised an OccupancyChanged");
        } finally {
            await h.close();
        }
    });

    it("writes contact with no inversion — both sides call true 'closed'", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.contactSensor)], false);
            await h.registry.setState(1, { contact: true });
            assert.equal((only(h).stateOf("booleanState") as Record<string, unknown>).stateValue, true);
            await h.registry.setState(1, { contact: false });
            assert.equal((only(h).stateOf("booleanState") as Record<string, unknown>).stateValue, false);
        } finally {
            await h.close();
        }
    });

    it("refuses a sensor state key belonging to another sensor", async () => {
        // Every sensor writes `measuredValue`, so a mixed-up role would look
        // like it worked; the §4.2 key is the only thing that distinguishes them.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.temperatureSensor)], false);
            const error = await rejects(() => h.registry.setState(1, { humidityPct: 48 }), ErrorCode.malformedArgs);
            assert.match(error.message, /humidityPct/);
        } finally {
            await h.close();
        }
    });
});

describe("thermostat commands (§4.2, E4)", () => {
    it("reports each ecosystem setpoint and mode write as its §4.2 command", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(5, Role.thermostat)], false);
            const endpoint = only(h);

            // Ecosystems drive a thermostat by writing the attributes, so one
            // watcher per attribute covers the whole command family.
            ecosystemWrite(endpoint, "thermostat", "occupiedHeatingSetpoint", 2150, 2000);
            ecosystemWrite(endpoint, "thermostat", "occupiedCoolingSetpoint", 2400, 2600);
            ecosystemWrite(endpoint, "thermostat", "systemMode", 3, 4);

            assert.deepEqual(h.commands, [
                { indigoDeviceId: 5, command: "setHeatingSetpoint", args: { valueC: 21.5 } },
                { indigoDeviceId: 5, command: "setCoolingSetpoint", args: { valueC: 24 } },
                { indigoDeviceId: 5, command: "setSystemMode", args: { mode: "cool" } },
            ]);
        } finally {
            await h.close();
        }
    });

    it("says nothing about a mode outside §4.2's four values", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(5, Role.thermostat)], false);
            // EmergencyHeat. Legal Matter, no §4.2 spelling — reporting the
            // nearest guess would have Indigo act on something nobody asked for.
            ecosystemWrite(only(h), "thermostat", "systemMode", 5, 4);
            assert.deepEqual(h.commands, []);
        } finally {
            await h.close();
        }
    });

    it("does not echo its own set_state back as a command", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(5, Role.thermostat)], false);
            await h.registry.setState(5, { localTemperatureC: 19, heatingSetpointC: 21, systemMode: "auto" });
            assert.deepEqual(h.commands, [], "a local thermostat write echoed back");
        } finally {
            await h.close();
        }
    });

    it("accepts the setpoints a real house uses, which matter.js's defaults reject", async () => {
        // PR #125 C2. Un-seeded, matter.js enforces its own 7-30 °C heating and
        // 16-32 °C cooling limits and answers CONSTRAINT_ERROR (status 135) to
        // both of these — 5 °C frost protection, and the literal 0 Indigo
        // reports for `coolSetpoint` on a heat-only thermostat. The write threw,
        // Indigo did not change, so the next deviceUpdated computed the same
        // diff and pushed the same rejected value again, forever.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(5, Role.thermostat)], false);
            await h.registry.setState(5, { heatingSetpointC: 5 });
            assert.equal((only(h).stateOf("thermostat") as Record<string, unknown>).occupiedHeatingSetpoint, 500);

            await h.registry.setState(5, { coolingSetpointC: 0 });
            assert.equal((only(h).stateOf("thermostat") as Record<string, unknown>).occupiedCoolingSetpoint, 0);
        } finally {
            await h.close();
        }
    });

    it("holds both setpoints exactly as pushed — no deadband rewrite", async () => {
        // PR #125 C3. `minSetpointDeadBand` defaults to 2 °C and the spec says
        // the server *adjusts the other setpoint* rather than refusing: heat 21
        // / cool 21 left the node holding heat 19. That is an offline write, so
        // it raises no `command` event, so the plugin never learned and never
        // corrected — the ecosystem showed a setpoint two degrees out, silently
        // and permanently.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(5, Role.thermostat)], false);
            await h.registry.setState(5, { heatingSetpointC: 21, coolingSetpointC: 21 });
            const state = only(h).stateOf("thermostat") as Record<string, unknown>;
            assert.equal(state.occupiedHeatingSetpoint, 2100, "the deadband rewrote the heating setpoint");
            assert.equal(state.occupiedCoolingSetpoint, 2100, "the deadband rewrote the cooling setpoint");
            assert.deepEqual(h.commands, [], "a deadband adjustment must not look like an ecosystem write");
        } finally {
            await h.close();
        }
    });
});

describe("door lock commands (§4.2, §7, E4)", () => {
    it("reports lock and unlock invocations", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(9, Role.doorLock)], false);
            const endpoint = only(h);
            await endpoint.act(agent => agent.get(DoorLockServer).unlockDoor({}));
            await endpoint.act(agent => agent.get(DoorLockServer).lockDoor({}));
            assert.deepEqual(h.commands, [
                { indigoDeviceId: 9, command: "unlock", args: {} },
                { indigoDeviceId: 9, command: "lock", args: {} },
            ]);
        } finally {
            await h.close();
        }
    });

    it("NEVER auto-confirms: lockState does not move on the ecosystem's say-so", async () => {
        // PRD §7. matter.js's stock lockDoor/unlockDoor set lockState themselves,
        // which for a bridge means the ecosystem shows the door locked the
        // instant it asks — before Indigo, the mesh or the bolt agree. The
        // overrides exist for this assertion.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(9, Role.doorLock, { states: { locked: false } })], false);
            const endpoint = only(h);
            assert.equal((endpoint.stateOf("doorLock") as Record<string, unknown>).lockState, 2, "Unlocked");

            await endpoint.act(agent => agent.get(DoorLockServer).lockDoor({}));
            assert.equal(
                (endpoint.stateOf("doorLock") as Record<string, unknown>).lockState,
                2,
                "the ecosystem's lockDoor moved lockState by itself",
            );

            // It moves when — and only when — Indigo says the bolt actually did.
            await h.registry.setState(9, { locked: true });
            assert.equal((endpoint.stateOf("doorLock") as Record<string, unknown>).lockState, 1, "Locked");
        } finally {
            await h.close();
        }
    });

    it("does not echo the confirming set_state back as a lock command", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(9, Role.doorLock)], false);
            await h.registry.setState(9, { locked: true });
            await h.registry.setState(9, { locked: false });
            assert.deepEqual(h.commands, []);
        } finally {
            await h.close();
        }
    });

    it("stops reporting once the registry lets the endpoint go, and FAILS the invocation", async () => {
        // The invocation roles have no observables, so the COMMAND_SINKS entry
        // is the only thing between a forgotten lock and a command for a device
        // the plugin no longer exports. `close()` rather than `remove()`
        // because a removed endpoint is *closed* and cannot be invoked at all —
        // which is its own guarantee, but tests matter.js, not the teardown.
        //
        // PR #125 H2: a lock whose command reaches nothing must *fail*. It used
        // to warn and return success, so Home showed "Unlocked", the user
        // walked away, and the bolt had never moved. There is no protocol frame
        // for "your command was dropped", so the invocation itself is the only
        // channel back to the person at the door.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(9, Role.doorLock)], false);
            const endpoint = only(h);
            await endpoint.act(agent => agent.get(DoorLockServer).lockDoor({}));
            assert.equal(h.commands.length, 1, "the sink should be live beforehand");

            h.registry.close();
            await assert.rejects(
                async () => endpoint.act(agent => agent.get(DoorLockServer).unlockDoor({})),
                /not connected/,
                "an undeliverable unlock reported success",
            );
            assert.equal(h.commands.length, 1, "a released lock still reported");
        } finally {
            await h.close();
        }
    });

    it("leaves the other roles warning-and-returning, not failing", async () => {
        // PR #125 H2 is doorLock-only, deliberately. A lamp whose command
        // reaches nothing is recovered by the next attach pushing the truth
        // back, and nobody was misled about anything that matters — so an
        // ecosystem error there would be noise. This is the control case for
        // the assertion above.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight)], false);
            const endpoint = only(h);
            h.registry.close();
            await endpoint.act(agent => agent.get(OnOffServer).on());
            assert.deepEqual(h.commands, [], "a released light still reported");
        } finally {
            await h.close();
        }
    });

    it("emits LockOperation when — and only when — a push moves the bolt", async () => {
        // PR #125 H3. The event is spec-mandatory and is what an ecosystem's
        // activity history and lock notifications are built on.
        // IndigoDoorLockServer removed matter.js's emission along with its
        // auto-confirmation, which was right (the stock server fires it when the
        // *command* arrives, before Indigo or the bolt agree) but left the
        // bridge silent. It is raised on the plugin's set_state instead, which
        // is when the bolt is known to have actually moved.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(9, Role.doorLock, { states: { locked: false } })], false);
            const events: Record<string, unknown>[] = [];
            const observable = (only(h).eventsOf("doorLock") as unknown as Record<string, EventObservable>)
                .lockOperation;
            assert.ok(observable !== undefined, "doorLock exposes no lockOperation event");
            observable.on(payload => events.push(payload));

            await h.registry.setState(9, { locked: true });
            assert.equal(events.length, 1, "locking the bolt raised no LockOperation");
            assert.equal(events[0]?.lockOperationType, DoorLock.LockOperationType.Lock);
            // Unspecified, not Manual or Remote: by the time Indigo reports a
            // lock state change, what caused it has been flattened to a boolean.
            assert.equal(events[0]?.operationSource, DoorLock.OperationSource.Unspecified);
            assert.equal(events[0]?.fabricIndex, null);
            assert.equal(events[0]?.sourceNode, null);

            // A push that repeats what the bolt already says is not an operation.
            await h.registry.setState(9, { locked: true });
            assert.equal(events.length, 1, "an unchanged lockState raised a LockOperation");

            await h.registry.setState(9, { locked: false });
            assert.equal(events.length, 2);
            assert.equal(events[1]?.lockOperationType, DoorLock.LockOperationType.Unlock);
        } finally {
            await h.close();
        }
    });

    it("refuses an invocation on a removed endpoint outright (PRD §7 race row)", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(9, Role.doorLock)], false);
            const endpoint = only(h);
            await h.registry.remove(9);
            await assert.rejects(async () => endpoint.act(agent => agent.get(DoorLockServer).lockDoor({})));
            assert.deepEqual(h.commands, []);
        } finally {
            await h.close();
        }
    });
});

describe("onOff commands (§4.2, §7, #143, #201)", () => {
    it("an invocation matching current state still emits, exactly once", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight)], false);
            const endpoint = only(h);
            await h.registry.setState(1, { onOff: true });
            h.commands.length = 0;

            await endpoint.act(agent => agent.get(OnOffLighting).on());
            assert.deepEqual(h.commands, [{ indigoDeviceId: 1, command: "onOff", args: { value: true } }]);
        } finally {
            await h.close();
        }
    });

    it("an invocation differing from current state emits exactly once, not twice", async () => {
        // The fence against a watcher+sink double-emit: onOff is watched
        // (WATCH_ON_OFF, for LevelControl's coupling) AND invocation-driven
        // now, and applyIndigoOnOff/the overrides must not trip both.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight, { states: { onOff: false } })], false);
            const endpoint = only(h);
            await endpoint.act(agent => agent.get(OnOffLighting).on());
            assert.equal(h.commands.length, 1, "the invocation must not also echo through the attribute watcher");
        } finally {
            await h.close();
        }
    });

    it("NEVER auto-confirms: onOff does not move on the ecosystem's say-so (PRD §7)", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight, { states: { onOff: false } })], false);
            const endpoint = only(h);
            await endpoint.act(agent => agent.get(OnOffLighting).on());
            assert.equal(
                (endpoint.stateOf("onOff") as Record<string, unknown>).onOff,
                false,
                "the ecosystem's on() moved onOff by itself",
            );

            // It moves when — and only when — Indigo says the device actually did.
            await h.registry.setState(1, { onOff: true });
            assert.equal((endpoint.stateOf("onOff") as Record<string, unknown>).onOff, true);
        } finally {
            await h.close();
        }
    });

    it("toggle and offWithEffect funnel through the same override, unmoved and single-emit", async () => {
        // matter.js's own class doc: "it is enough to override on() and off()
        // with custom control logic" — toggle/offWithEffect are deliberately
        // left stock, and both dispatch to our off() virtually.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight)], false);
            const endpoint = only(h);
            await h.registry.setState(1, { onOff: true });
            h.commands.length = 0;

            await endpoint.act(agent => agent.get(OnOffLighting).toggle());
            assert.deepEqual(h.commands, [{ indigoDeviceId: 1, command: "onOff", args: { value: false } }]);

            h.commands.length = 0;
            await endpoint.act(agent =>
                agent.get(OnOffLighting).offWithEffect({ effectIdentifier: 0, effectVariant: 0 }),
            );
            assert.deepEqual(h.commands, [{ indigoDeviceId: 1, command: "onOff", args: { value: false } }]);
            assert.equal(
                (endpoint.stateOf("onOff") as Record<string, unknown>).onOff,
                true,
                "offWithEffect must not move the attribute either",
            );
        } finally {
            await h.close();
        }
    });

    it("a running countdown's own expiry emits off exactly once (#201)", async () => {
        // #timedOnTick's own `await this.off()` runs with the timer's bare
        // reactor context (our periodicReactorTimer, #404; stock used
        // this.callback at OnOffServer.js:163; either way no trailing context argument),
        // which is why on()/off() cannot be guarded on isEcosystemChange —
        // see the IndigoOnOffServer class doc.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight)], false);
            const endpoint = only(h);
            await h.registry.setState(1, { onOff: true });
            h.commands.length = 0;

            await endpoint.act(agent =>
                agent
                    .get(OnOffLighting)
                    .onWithTimedOff({ onOffControl: { acceptOnlyWhenOn: false }, onTime: 2, offWaitTime: 0 }),
            );
            assert.deepEqual(h.commands, [{ indigoDeviceId: 1, command: "onOff", args: { value: true } }]);

            await waitFor(() => h.commands.length >= 2);
            assert.deepEqual(h.commands, [
                { indigoDeviceId: 1, command: "onOff", args: { value: true } },
                { indigoDeviceId: 1, command: "onOff", args: { value: false } },
            ]);
            // No auto-confirm: the attribute only ever moves from Indigo's own
            // push, never from the countdown's own expiry.
            assert.equal((endpoint.stateOf("onOff") as Record<string, unknown>).onOff, true);
            assert.equal((endpoint.stateOf("onOff") as Record<string, unknown>).onTime, 0);
        } finally {
            await h.close();
        }
    });

    it("Indigo turning the device off during a countdown cancels it (#201)", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight)], false);
            const endpoint = only(h);
            await h.registry.setState(1, { onOff: true });

            await endpoint.act(agent =>
                agent
                    .get(OnOffLighting)
                    .onWithTimedOff({ onOffControl: { acceptOnlyWhenOn: false }, onTime: 5, offWaitTime: 0 }),
            );
            h.commands.length = 0;

            // Indigo reports the device off mid-countdown. super.off() stops
            // timedOnTimer unconditionally (OnOffServer.js:85-87) — from
            // matter.js's own code, not a special case here.
            await h.registry.setState(1, { onOff: false });
            assert.equal(
                (endpoint.stateOf("onOff") as Record<string, unknown>).onTime,
                0,
                "the countdown must be cancelled",
            );

            // Push it back on: super.on()'s own cleanup (OnOffServer.js:67-72)
            // leaves no stray delayedOffTimer/offWaitTime behind either.
            await h.registry.setState(1, { onOff: true });

            // If the cancellation had not taken (a #201 regression), the
            // original countdown would still fire an off around its ~500ms mark.
            await new Promise(resolve => setTimeout(resolve, 700));
            assert.deepEqual(h.commands, [], "a cancelled countdown fired anyway, past its original deadline");
        } finally {
            await h.close();
        }
    });

    it("an off push landing at any point in a running countdown always lands (#338)", async () => {
        // `timedOnTick` is a `{lock: true}` callback: every 100 ms it holds the
        // `onOff.state` lock across an ASYNC commit of `onTime`. The plugin's
        // push used to write synchronously, and a synchronous write that meets
        // a held lock throws `SynchronousTransactionConflictError` instead of
        // waiting — Indigo then showed off while the ecosystem still showed on.
        // The race is timing-dependent (measured ~16% of random offsets), so
        // sweep many offsets across several tick periods: the odds of a
        // pre-fix run passing every one are vanishing.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight)], false);
            const endpoint = only(h);
            await h.registry.setState(1, { onOff: true });
            const failures: string[] = [];
            for (let i = 0; i < 150; i++) {
                // The test's own setup takes the lock asynchronously, so a
                // leftover tick from a failed iteration cannot fail the SETUP
                // and mask which push actually lost the race.
                await endpoint.act(async agent => {
                    const behavior = agent.get(OnOffLighting);
                    await agent.context.transaction.addResources(behavior);
                    await agent.context.transaction.begin();
                    await behavior.onWithTimedOff({
                        onOffControl: { acceptOnlyWhenOn: false },
                        onTime: 6000,
                        offWaitTime: 0,
                    });
                });
                // 0..~99 ms into a tick, stepping by a prime so offsets spread.
                await new Promise(resolve => setTimeout(resolve, (i * 37) % 100));
                try {
                    await h.registry.setState(1, { onOff: false });
                } catch (error) {
                    failures.push(`#${i}: ${String(error)}`);
                }
                const state = endpoint.stateOf("onOff") as Record<string, unknown>;
                if (state.onOff !== false) {
                    failures.push(`#${i}: attribute still ${String(state.onOff)} after the off push`);
                }
                await h.registry.setState(1, { onOff: true });
            }
            assert.deepEqual(failures, [], "an off push lost the race against the countdown's tick lock");
        } finally {
            await h.close();
        }
    });

    it("an ON push landing during a countdown the attribute has not yet confirmed also lands (#338)", async () => {
        // The ON direction contends too: under no-auto-confirm an ecosystem
        // `OnWithTimedOff` starts the timer while the attribute still reads
        // false (the ON is only emitted), so Indigo's confirming ON push is a
        // write racing the same `{lock: true}` tick.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight)], false);
            const endpoint = only(h);
            const failures: string[] = [];
            for (let i = 0; i < 100; i++) {
                await endpoint.act(async agent => {
                    const behavior = agent.get(OnOffLighting);
                    await agent.context.transaction.addResources(behavior);
                    await agent.context.transaction.begin();
                    await behavior.onWithTimedOff({
                        onOffControl: { acceptOnlyWhenOn: false },
                        onTime: 6000,
                        offWaitTime: 0,
                    });
                });
                await new Promise(resolve => setTimeout(resolve, (i * 37) % 100));
                try {
                    await h.registry.setState(1, { onOff: true });
                } catch (error) {
                    failures.push(`#${i}: ${String(error)}`);
                }
                if ((endpoint.stateOf("onOff") as Record<string, unknown>).onOff !== true) {
                    failures.push(`#${i}: attribute still false after the on push`);
                }
                try {
                    await h.registry.setState(1, { onOff: false }); // the reset can lose the same race
                } catch (error) {
                    failures.push(`#${i} (reset): ${String(error)}`);
                }
            }
            assert.deepEqual(failures, [], "an on push lost the race against the countdown's tick lock");
        } finally {
            await h.close();
        }
    });

    /** Hold the onOff lock in another transaction until `release()` is called. */
    async function holdOnOffLock(endpoint: Endpoint): Promise<{ release: () => void; done: Promise<void> }> {
        let release!: () => void;
        const held = new Promise<void>(resolve => (release = resolve));
        let locked!: () => void;
        const lockTaken = new Promise<void>(resolve => (locked = resolve));
        const done = endpoint.act(async agent => {
            const behavior = agent.get(OnOffLighting);
            await agent.context.transaction.addResources(behavior);
            await agent.context.transaction.begin();
            locked();
            await held;
        }) as Promise<void>;
        await lockTaken;
        return { release, done };
    }

    for (const target of [false, true]) {
        it(`deterministic: ${target ? "an on" : "an off"} push while another transaction holds the onOff lock waits, then lands (#338)`, async () => {
            const h = await harness();
            try {
                await h.registry.reconcile([spec(1, Role.onOffLight)], false);
                const endpoint = only(h);
                await h.registry.setState(1, { onOff: !target });
                const lock = await holdOnOffLock(endpoint);
                const push = h.registry.setState(1, { onOff: target });
                let settled = false;
                push.then(() => (settled = true), () => (settled = true));
                await new Promise(resolve => setTimeout(resolve, 50));
                assert.equal(settled, false, "the push must wait for the lock, not resolve or reject while it is held");
                lock.release();
                await lock.done;
                await push;
                assert.equal((endpoint.stateOf("onOff") as Record<string, unknown>).onOff, target);
            } finally {
                await h.close();
            }
        });
    }

    it("a redundant push does not kill a live countdown (§7.3)", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight)], false);
            const endpoint = only(h);
            await endpoint.act(agent =>
                agent
                    .get(OnOffLighting)
                    .onWithTimedOff({ onOffControl: { acceptOnlyWhenOn: false }, onTime: 2, offWaitTime: 0 }),
            );
            h.commands.length = 0;

            // The attribute never moved — our on() only emits, it never writes
            // state.onOff — so this "off" push targets an already-false
            // attribute. Without the §7.3 guard, applyIndigoOnOff would call
            // super.off(), which stops timedOnTimer unconditionally and would
            // kill a countdown a genuine race (a plugin restart landing before
            // its own confirming push) must not be able to cancel.
            await h.registry.setState(1, { onOff: false });
            assert.deepEqual(h.commands, [], "the redundant push itself must not emit");

            await waitFor(() => h.commands.length >= 1);
            assert.deepEqual(
                h.commands,
                [{ indigoDeviceId: 1, command: "onOff", args: { value: false } }],
                "the countdown must still have expired and reported off",
            );
        } finally {
            await h.close();
        }
    });

    it("every OnOff-bearing role reports invocations through the sink (five-role fence)", async () => {
        // Dropping IndigoOnOffServer from any role's deviceType().with() is a
        // SILENT regression everywhere else: agent.get resolves by behaviour
        // id, so the stock server answers, auto-confirms the attribute, and
        // emits nothing — and no other test in this file exercises an
        // invocation on the plug or the two colour roles.
        const roles = [
            Role.onOffPlugInUnit,
            Role.onOffLight,
            Role.dimmableLight,
            Role.colorTemperatureLight,
            Role.extendedColorLight,
        ];
        for (const role of roles) {
            const h = await harness();
            try {
                await h.registry.reconcile([spec(1, role)], false);
                const endpoint = only(h);
                await endpoint.act(agent => agent.get(OnOffLighting).on());
                assert.deepEqual(
                    h.commands,
                    [{ indigoDeviceId: 1, command: "onOff", args: { value: true } }],
                    `role ${role}: the invocation must emit through the sink, exactly once`,
                );
                assert.equal(
                    (endpoint.stateOf("onOff") as Record<string, unknown>).onOff,
                    false,
                    `role ${role}: the invocation must not move the attribute`,
                );
            } finally {
                await h.close();
            }
        }
    });

    it("acceptOnlyWhenOn discards the command while the attribute is unconfirmed (accepted stock quirk)", async () => {
        // Stock onWithTimedOff answers acceptOnlyWhenOn from the ATTRIBUTE
        // (OnOffServer.js:138-140), which under no-auto-confirm stays false
        // for the whole tap-to-Indigo-confirmation window — so an "on, then
        // timed-off-if-on" pair sent quickly loses its countdown, silently,
        // with success reported to the controller. Accepted (see the
        // IndigoOnOffServer class doc's stock-quirks block); this test exists
        // so any change to that behaviour is noticed, not to endorse it.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight)], false);
            const endpoint = only(h);
            await endpoint.act(agent =>
                agent
                    .get(OnOffLighting)
                    .onWithTimedOff({ onOffControl: { acceptOnlyWhenOn: true }, onTime: 100, offWaitTime: 0 }),
            );
            assert.deepEqual(h.commands, [], "the discarded command must not emit");
            assert.equal(
                (endpoint.stateOf("onOff") as Record<string, unknown>).onTime,
                0,
                "the countdown must never have started",
            );
        } finally {
            await h.close();
        }
    });

    it("a second onWithTimedOff during a live countdown extends it and still emits", async () => {
        // Stock extension path: onTime = Math.max(requested, remaining)
        // (OnOffServer.js:148), then this.on() — which must still reach our
        // override and the sink.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight)], false);
            const endpoint = only(h);
            await endpoint.act(agent =>
                agent
                    .get(OnOffLighting)
                    .onWithTimedOff({ onOffControl: { acceptOnlyWhenOn: false }, onTime: 50, offWaitTime: 0 }),
            );
            await h.registry.setState(1, { onOff: true });
            h.commands.length = 0;

            await endpoint.act(agent =>
                agent
                    .get(OnOffLighting)
                    .onWithTimedOff({ onOffControl: { acceptOnlyWhenOn: false }, onTime: 100, offWaitTime: 0 }),
            );
            assert.deepEqual(
                h.commands,
                [{ indigoDeviceId: 1, command: "onOff", args: { value: true } }],
                "the extending command must still be forwarded",
            );
            assert.equal(
                (endpoint.stateOf("onOff") as Record<string, unknown>).onTime,
                100,
                "the countdown must have extended to the larger onTime",
            );
        } finally {
            await h.close();
        }
    });

    it("onWithRecallGlobalScene funnels through on() once, then no-ops once the flag is set", async () => {
        // Stock (OnOffServer.js:119-131): early-return only when
        // globalSceneControl is already true. In this composition it starts
        // false, so the first recall skips the fabric-scene lookup (offline
        // context, no fabric), flips the flag true, and funnels into
        // this.on() — one emission through our override, attribute unmoved.
        // The second recall then hits the early return: nothing at all.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight)], false);
            const endpoint = only(h);
            await endpoint.act(agent => agent.get(OnOffLighting).onWithRecallGlobalScene());
            assert.deepEqual(
                h.commands,
                [{ indigoDeviceId: 1, command: "onOff", args: { value: true } }],
                "the first recall must forward exactly one on",
            );
            assert.equal(
                (endpoint.stateOf("onOff") as Record<string, unknown>).onOff,
                false,
                "the recall must not move the attribute",
            );

            h.commands.length = 0;
            await endpoint.act(agent => agent.get(OnOffLighting).onWithRecallGlobalScene());
            assert.deepEqual(h.commands, [], "with globalSceneControl now true, the recall must no-op");
        } finally {
            await h.close();
        }
    });

    it("a combined push still applies the level half when the onOff half is a no-op", async () => {
        // The §7.3 same-value guard lives INSIDE applyIndigoOnOff, per
        // endpoint — fencing the refactor that hoists it into applyStates and
        // early-returns the whole push, which would eat the level half of the
        // full-state replay Indigo sends on every attach.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.dimmableLight)], false);
            const endpoint = only(h);
            await h.registry.setState(1, { onOff: true, level: 60 });
            await h.registry.setState(1, { onOff: true, level: 80 });
            const level = (endpoint.stateOf("levelControl") as Record<string, unknown>).currentLevel;
            assert.equal(level, percentToCurrentLevel(80), "the level half of a no-op-onOff push must still apply");
        } finally {
            await h.close();
        }
    });

    it("a failed onOff half does not stop the residual set, and the error names the half (half-apply)", async () => {
        // applyStates runs the onOff act and the residual set as two
        // transactions; a failure in the first must not silently strand the
        // second (stale brightness until the next push, indefinitely for an
        // untouched lamp). Stub the endpoint's act to fail — the cleanest
        // seam the harness offers, since a real act failure needs a closing
        // endpoint mid-push.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.dimmableLight)], false);
            const endpoint = only(h);
            // Shadow act with an instance property that fails the FIRST call
            // only: applyStates' onOff act must fail, but Endpoint.set()
            // itself routes through act too (Endpoint.js:229-230), so a
            // blanket stub would take the residual half down with it and turn
            // this into the both-halves AggregateError case. Restore before
            // close, which needs the real thing.
            const endpointWithAct = endpoint as unknown as { act: (...args: unknown[]) => Promise<unknown> };
            const originalAct = endpointWithAct.act;
            let firstCall = true;
            endpointWithAct.act = function (...args: unknown[]) {
                if (firstCall) {
                    firstCall = false;
                    return Promise.reject(new Error("boom"));
                }
                return originalAct.apply(endpoint, args);
            };
            try {
                await assert.rejects(
                    async () => applyStates(endpoint, Role.dimmableLight, { onOff: true, level: 80 }, false, 1),
                    (error: Error) => /onOff half failed/.test(error.message),
                    "the error must name the failed half",
                );
            } finally {
                endpointWithAct.act = originalAct;
            }
            const level = (endpoint.stateOf("levelControl") as Record<string, unknown>).currentLevel;
            assert.equal(
                level,
                percentToCurrentLevel(80),
                "the residual set must still have applied despite the onOff failure",
            );
        } finally {
            await h.close();
        }
    });
});

describe("a countdown across a node restart (issue #203)", () => {
    const REASON = "countdown_lost_on_restart";
    const OFF_WITH_REASON = (indigoDeviceId: number): CommandEventData => ({
        indigoDeviceId,
        command: "onOff",
        args: { value: false, reason: REASON },
    });
    const onTimeOf = (endpoint: Endpoint): unknown => (endpoint.stateOf("onOff") as Record<string, unknown>).onTime;
    const markerOf = (h: Harness, deviceId: number): number | undefined =>
        h.countdowns.countdownDeadline(uniqueIdFor(deviceId));
    const on = (id: number): EndpointSpec => spec(id, Role.onOffLight, { states: { onOff: true } });
    const off = (id: number): EndpointSpec => spec(id, Role.onOffLight, { states: { onOff: false } });

    /** An ecosystem's OnWithTimedOff, as matter.js would invoke it. */
    async function startCountdown(endpoint: Endpoint, onTime: number): Promise<void> {
        await endpoint.act(agent =>
            agent.get(OnOffLighting).onWithTimedOff({ onOffControl: { acceptOnlyWhenOn: false }, onTime, offWaitTime: 0 }),
        );
    }

    const part = (h: Harness, deviceId: number): Endpoint => {
        const found = [...h.aggregator.parts].find(candidate => candidate.id === uniqueIdFor(deviceId));
        assert.ok(found !== undefined, `device ${deviceId} is live`);
        return found;
    };

    /**
     * Boot on `storagePath` the way the real node does after a restart:
     * `restore()` the endpoints from the map (which must NOT clear a marker),
     * then the attach's reconcile. The sweep is NOT run — the caller does, as
     * the post-attach step.
     */
    async function reboot(storagePath: string, specs: EndpointSpec[], options: Parameters<typeof harness>[0] = {}) {
        const h = await harness({ ...options, storagePath });
        await h.registry.restore(specs.map(entry => ({ ...entry, reachable: false, states: {} })));
        await h.registry.reconcile(specs, false);
        h.recordIdentities();
        return h;
    }

    /** Export the lamps ON (a persisted on), start a countdown on each, then close the node: a restart mid-countdown. */
    async function restartMidCountdown(deviceIds: number[] = [1], onTime = 30): Promise<string> {
        const storagePath = mkdtempSync(join(SCRATCH_ROOT, "indigo-matter-203-"));
        scratchRoots.push(storagePath);
        const first = await harness({ storagePath });
        try {
            await first.registry.reconcile(deviceIds.map(id => spec(id, Role.onOffLight)), false);
            first.recordIdentities();
            for (const id of deviceIds) {
                await first.registry.setState(id, { onOff: true });
                await startCountdown(part(first, id), onTime);
                assert.equal(markerOf(first, id), first.clock.now + onTime * 100, "the countdown must leave a marker");
            }
        } finally {
            await first.close();
        }
        return storagePath;
    }

    it("a real lost countdown is ended by exactly one off, sent by the sweep, carrying its reason", async () => {
        const storagePath = await restartMidCountdown();
        const second = await reboot(storagePath, [on(1)]);
        try {
            assert.deepEqual(second.commands, [], "the attach reconcile itself sends nothing — the sweep runs after the response");
            second.clock.now += 5000; // the deadline has passed
            await second.registry.sweepCountdowns();
            assert.deepEqual(second.commands, [OFF_WITH_REASON(1)]);
            assert.ok(
                second.logs.some(line => /^Endpoint 1:/.test(line) && /countdown/i.test(line)),
                "the node log says why",
            );
        } finally {
            await second.close();
        }
    });

    it("an off that was sent but never confirmed stays stranded: the next attach sends it again", async () => {
        const storagePath = await restartMidCountdown();
        const second = await reboot(storagePath, [on(1)]);
        try {
            second.clock.now += 5000;
            await second.registry.sweepCountdowns();
            assert.equal(second.commands.length, 1);
            assert.ok(markerOf(second, 1) !== undefined, "an unconfirmed off must not clear the marker");
            assert.ok((onTimeOf(part(second, 1)) as number) > 0, "an unconfirmed off must not zero onTime");

            second.commands.length = 0;
            await second.registry.reconcile([on(1)], false); // a plugin-only reattach
            await second.registry.sweepCountdowns();
            assert.deepEqual(second.commands, [OFF_WITH_REASON(1)], "retried at the next attach");
        } finally {
            await second.close();
        }
    });

    it("once Indigo confirms the off, the next attach and the next restart send nothing", async () => {
        const storagePath = await restartMidCountdown();
        const second = await reboot(storagePath, [on(1)]);
        try {
            second.clock.now += 5000;
            await second.registry.sweepCountdowns();
            assert.equal(second.commands.length, 1);
            await second.registry.setState(1, { onOff: false }); // the confirming push
            assert.equal(onTimeOf(part(second, 1)), 0, "super.off() zeroes onTime");
            assert.equal(markerOf(second, 1), undefined, "and the marker clears with it");

            second.commands.length = 0;
            await second.registry.reconcile([off(1)], false);
            await second.registry.sweepCountdowns();
            assert.deepEqual(second.commands, [], "next attach");
        } finally {
            await second.close();
        }
        const third = await reboot(storagePath, [off(1)]);
        try {
            third.clock.now += 5000;
            await third.registry.sweepCountdowns();
            assert.deepEqual(third.commands, [], "next restart");
        } finally {
            await third.close();
        }
    });

    it("a controller writing OnTime on a lit light never creates a countdown: a plugin reattach sends nothing", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([on(1)], false);
            h.recordIdentities();
            await h.registry.setState(1, { onOff: true });
            await part(h, 1).set({ onOff: { onTime: 50 } } as never); // a controller's attribute write: no timer starts
            assert.equal(markerOf(h, 1), undefined);
            await h.registry.reconcile([on(1)], false);
            await h.registry.sweepCountdowns();
            h.clock.now += 3_600_000;
            await h.registry.sweepCountdowns();
            assert.deepEqual(h.commands, [], "the OnTime write alone must never switch the light off");
        } finally {
            await h.close();
        }
    });

    it("un-exporting during a countdown, then a restart, then re-exporting the lamp on sends no off and reads onTime 0", async () => {
        const storagePath = await restartMidCountdown();
        // The un-export, on the same storage, before the restart.
        const middle = await reboot(storagePath, [on(1)]);
        try {
            await middle.registry.remove(1); // ADR-0016: the endpoint and its marker go
            assert.equal(markerOf(middle, 1), undefined, "removal drops the marker");
        } finally {
            await middle.close();
        }
        const last = await harness({ storagePath });
        try {
            // matter.js kept the old `onTime` in its own storage (only the map record is destroyed).
            await last.registry.reconcile([on(1)], false); // the re-export, lamp on
            assert.equal(onTimeOf(part(last, 1)), 0, "a fresh export has no countdown to keep");
            last.clock.now += 5000;
            await last.registry.sweepCountdowns();
            assert.deepEqual(last.commands, []);
        } finally {
            await last.close();
        }
    });

    it("a plugin-only reattach while the countdown timer is still running sends nothing and leaves it running", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([on(1)], false);
            h.recordIdentities();
            await h.registry.setState(1, { onOff: true });
            await startCountdown(part(h, 1), 50);
            h.commands.length = 0;
            await h.registry.reconcile([on(1)], false);
            h.clock.now += 3_600_000;
            await h.registry.sweepCountdowns();
            assert.deepEqual(h.commands, [], "the timer is running: nothing is stranded");
            assert.ok((onTimeOf(part(h, 1)) as number) > 0);
            await waitFor(() => h.commands.length > 0, 6000);
            assert.deepEqual(h.commands, [{ indigoDeviceId: 1, command: "onOff", args: { value: false } }], "the real expiry, no reason");
            assert.equal(markerOf(h, 1), undefined, "a natural end clears the marker");
        } finally {
            await h.close();
        }
    });

    // #404 — matter.js queues a countdown tick that fires while an earlier one is still running or waiting
    // for the onOff lock, and (stock) runs it after the expiring tick has already stopped the timer. That
    // late tick read onTime 0 and called off() again; ours emits to Indigo on every off(), so Indigo got the
    // turn-off more than once. Holding the lock across the expiry makes the queueing deterministic.
    describe("a countdown ending while the node is held up (#404)", () => {
        const pause = (ms: number): Promise<void> => new Promise(resolve => setTimeout(resolve, ms));

        /** Hold the onOff behaviour's transaction lock for `ms`, as any other transaction on it would. */
        async function holdOnOffLock(h: Harness, endpoint: Endpoint, ms: number): Promise<void> {
            await endpoint.act(async agent => {
                const behavior = agent.get(OnOffLighting);
                await behavior.context.transaction.lock(behavior as never);
                // Guard against a vacuous pass: the countdown must not have expired before we got the
                // lock (a stalled runner could let the 100 ms tick run first), or nothing is being tested.
                assert.equal(
                    onTimeOf(endpoint),
                    1,
                    "the lock was taken only after the countdown had already ticked: the run tests nothing",
                );
                assert.deepEqual(h.commands, [], "an off was already sent before the lock was taken: the run tests nothing");
                await pause(ms);
            });
        }

        for (const holdMs of [250, 600]) {
            it(`sends Indigo exactly one off when the lock is held ${holdMs} ms across the expiry`, async () => {
                const h = await harness();
                try {
                    await h.registry.reconcile([on(1)], false);
                    h.recordIdentities();
                    await h.registry.setState(1, { onOff: true });
                    await startCountdown(part(h, 1), 1); // one tick, 100 ms
                    h.commands.length = 0;
                    await holdOnOffLock(h, part(h, 1), holdMs);
                    await waitFor(() => h.commands.length > 0, 3000);
                    // Any late tick has had its chance by now (~500 ms is five timer intervals).
                    await pause(500);
                    assert.deepEqual(
                        h.commands,
                        [{ indigoDeviceId: 1, command: "onOff", args: { value: false } }],
                        "one turn-off for one countdown, however many ticks were queued behind the lock",
                    );
                    assert.equal(markerOf(h, 1), undefined, "a natural end clears the marker");
                } finally {
                    await h.close();
                }
            });
        }

        // The tests below start the countdown while the onOff ATTRIBUTE still reads off (the timer running
        // before Indigo has confirmed the on). That is the only state in which stock `#stopHeldTimer`
        // does not mask a mistake in the copied tick body.
        const offsSent = (h: Harness): number =>
            h.commands.filter(c => c.command === "onOff" && (c.args as { value?: unknown }).value === false).length;

        it("expiry with the attribute still off sends exactly one off and stops the timer", async () => {
            const h = await harness();
            try {
                await h.registry.reconcile([off(1)], false);
                h.recordIdentities();
                await startCountdown(part(h, 1), 1);
                await waitFor(() => offsSent(h) > 0, 3000);
                await pause(500); // five timer intervals: a timer left running would have ticked again
                assert.equal(offsSent(h), 1, "one turn-off for one countdown");
            } finally {
                await h.close();
            }
        });

        it("a controller writing OnTime 0xFFFF during such a countdown holds: no off is sent", async () => {
            const h = await harness();
            try {
                await h.registry.reconcile([off(1)], false);
                h.recordIdentities();
                await startCountdown(part(h, 1), 20);
                await part(h, 1).set({ onOff: { onTime: 0xffff } } as never);
                await pause(400);
                assert.equal(onTimeOf(part(h, 1)), 0xffff, "a hold stays a hold");
                assert.equal(offsSent(h), 0, "a held light is never switched off");
            } finally {
                await h.close();
            }
        });

        it("expiry resets offWaitTime to 0 when the countdown started with a non-zero offWaitTime", async () => {
            const h = await harness();
            try {
                await h.registry.reconcile([off(1)], false);
                h.recordIdentities();
                await part(h, 1).act(agent =>
                    agent
                        .get(OnOffLighting)
                        .onWithTimedOff({ onOffControl: { acceptOnlyWhenOn: false }, onTime: 2, offWaitTime: 50 }),
                );
                await waitFor(() => offsSent(h) > 0, 3000);
                assert.equal(offsSent(h), 1);
                assert.equal((part(h, 1).stateOf("onOff") as Record<string, unknown>).offWaitTime, 0);
            } finally {
                await h.close();
            }
        });

        it("closing the node mid-countdown sends nothing afterwards", async () => {
            const h = await harness();
            await h.registry.reconcile([on(1)], false);
            h.recordIdentities();
            await h.registry.setState(1, { onOff: true });
            await startCountdown(part(h, 1), 5); // 500 ms
            h.commands.length = 0;
            await h.close();
            await pause(900); // well past the would-be expiry
            assert.deepEqual(h.commands, [], "a closed endpoint's timer must not fire");
        });
    });

    describe("a controller writing OnTime mid-countdown (I1)", () => {
        // A write stops matter.js's timer for 0 and 0xFFFF (`#stopHeldTimer`) and re-targets a running one
        // for any other value. Either way the marker must follow, or a later reattach/restart acts on a
        // deadline that is no longer true. The reattach case needs no restart at all.
        const cases: { name: string; onTime: number; marker: (h: Harness) => number | undefined }[] = [
            { name: "0xFFFF (hold on)", onTime: 0xffff, marker: () => undefined },
            { name: "0 (cancel, stay on)", onTime: 0, marker: () => undefined },
            { name: "a larger value", onTime: 1200, marker: h => h.clock.now + 120_000 },
            { name: "a smaller value", onTime: 300, marker: h => h.clock.now + 30_000 },
        ];
        for (const { name, onTime, marker } of cases) {
            it(`${name}: the marker follows, so a plain reattach sends nothing`, async () => {
                const h = await harness();
                try {
                    await h.registry.reconcile([on(1)], false);
                    h.recordIdentities();
                    await h.registry.setState(1, { onOff: true });
                    await startCountdown(part(h, 1), 600);
                    assert.equal(markerOf(h, 1), h.clock.now + 60_000);
                    h.commands.length = 0;
                    await part(h, 1).set({ onOff: { onTime } } as never);
                    await waitFor(() => markerOf(h, 1) === marker(h), 2000);
                    assert.equal(markerOf(h, 1), marker(h), "the marker followed the controller's write");
                    h.clock.now += 3_600_000; // far past every deadline involved
                    await h.registry.reconcile([on(1)], false);
                    await h.registry.sweepCountdowns();
                    assert.deepEqual(h.commands, [], "no unprompted off at the old deadline");
                } finally {
                    await h.close();
                }
            });

            it(`${name}: the marker follows, so a restart acts on the new deadline`, async () => {
                const storagePath = mkdtempSync(join(SCRATCH_ROOT, "indigo-matter-203-"));
                scratchRoots.push(storagePath);
                const first = await harness({ storagePath });
                try {
                    await first.registry.reconcile([on(1)], false);
                    first.recordIdentities();
                    await first.registry.setState(1, { onOff: true });
                    await startCountdown(part(first, 1), 600); // old deadline t0 + 60 s
                    await part(first, 1).set({ onOff: { onTime } } as never);
                    await waitFor(() => markerOf(first, 1) === marker(first), 2000);
                    assert.equal(markerOf(first, 1), marker(first), "the marker followed the controller's write");
                } finally {
                    await first.close();
                }
                const second = await reboot(storagePath, [on(1)]);
                try {
                    if (onTime === 300) {
                        second.clock.now += 45_000; // past the NEW 30 s deadline, before the old 60 s one
                        await second.registry.sweepCountdowns();
                        assert.deepEqual(second.commands, [OFF_WITH_REASON(1)], "the shorter countdown really ended");
                    } else if (onTime === 1200) {
                        second.clock.now += 90_000; // past the OLD deadline, before the new 120 s one
                        await second.registry.sweepCountdowns();
                        assert.deepEqual(second.commands, [], "the extended countdown has not ended");
                    } else {
                        second.clock.now += 3_600_000;
                        await second.registry.sweepCountdowns();
                        assert.deepEqual(second.commands, [], "a cancelled / held countdown is never ended");
                    }
                } finally {
                    await second.close();
                }
            });
        }
    });

    it("an Indigo push does not clear a marker while the countdown it is replaying is genuinely running (S1)", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([off(1)], false);
            h.recordIdentities();
            // An ecosystem OnWithTimedOff: attribute still off (Indigo has not confirmed), timer running, marker set.
            await startCountdown(part(h, 1), 600);
            const marked = markerOf(h, 1);
            assert.ok(marked !== undefined);
            await h.registry.setState(1, { onOff: false }); // the replayed off, equal to the attribute
            assert.equal(markerOf(h, 1), marked, "a replayed off must not drop the marker of a running countdown");
            await h.registry.setState(1, { onOff: true }); // Indigo confirms the ON
            assert.equal(markerOf(h, 1), marked, "confirming ON leaves it alone");
            await h.registry.setState(1, { onOff: false }); // Indigo off ends it
            assert.equal(markerOf(h, 1), undefined);
        } finally {
            await h.close();
        }
    });

    it("a deadline further out than a countdown can last is discarded with a warning, never turned into an off (S2)", async () => {
        const storagePath = await restartMidCountdown();
        const second = await reboot(storagePath, [on(1)]);
        try {
            second.countdowns.setCountdown(uniqueIdFor(1), second.clock.now + 40 * 24 * 3600 * 1000);
            await second.registry.sweepCountdowns();
            await new Promise(resolve => setTimeout(resolve, 200));
            assert.deepEqual(second.commands, [], "an overflowing setTimeout would have fired an off after 1 ms");
            assert.equal(markerOf(second, 1), undefined, "discarded");
            assert.ok(second.logs.some(line => /^Endpoint 1:/.test(line) && /implausible/.test(line)));
        } finally {
            await second.close();
        }
    });

    it("a re-sent off says it is retrying (S4)", async () => {
        const storagePath = await restartMidCountdown();
        const second = await reboot(storagePath, [on(1)]);
        try {
            second.clock.now += 5000;
            await second.registry.sweepCountdowns();
            assert.ok(!second.logs.some(line => /retrying/.test(line)), "the first send is not a retry");
            await second.registry.reconcile([on(1)], false);
            await second.registry.sweepCountdowns();
            assert.ok(second.logs.some(line => /^Endpoint 1:/.test(line) && /retrying/.test(line)));
        } finally {
            await second.close();
        }
    });

    it("a deadline still in the future at restart sends nothing until it passes, then one off", async () => {
        const storagePath = await restartMidCountdown([1], 10); // marker = t0 + 1000ms
        const second = await reboot(storagePath, [on(1)]);
        try {
            second.clock.now += 300; // 700ms still to run
            await second.registry.sweepCountdowns();
            assert.deepEqual(second.commands, [], "not yet");
            await waitFor(() => second.commands.length > 0, 3000);
            assert.deepEqual(second.commands, [OFF_WITH_REASON(1)]);
            await new Promise(resolve => setTimeout(resolve, 150));
            assert.equal(second.commands.length, 1, "exactly one");
        } finally {
            await second.close();
        }
    });

    it("a deadline still in the future sends nothing at all if Indigo turned the device off first", async () => {
        const storagePath = await restartMidCountdown([1], 10);
        const second = await reboot(storagePath, [on(1)]);
        try {
            second.clock.now += 300;
            await second.registry.sweepCountdowns();
            await second.registry.setState(1, { onOff: false });
            await new Promise(resolve => setTimeout(resolve, 1000));
            assert.deepEqual(second.commands, [], "the pending off was cancelled with the countdown");
        } finally {
            await second.close();
        }
    });

    it("a pending off is cancelled when the endpoint is removed", async () => {
        const storagePath = await restartMidCountdown([1], 10);
        const second = await reboot(storagePath, [on(1)]);
        try {
            second.clock.now += 300;
            await second.registry.sweepCountdowns();
            await second.registry.remove(1);
            await new Promise(resolve => setTimeout(resolve, 1000));
            assert.deepEqual(second.commands, []);
        } finally {
            await second.close();
        }
    });

    it("closing the registry cancels a pending off", async () => {
        const storagePath = await restartMidCountdown([1], 10);
        const second = await reboot(storagePath, [on(1)]);
        second.clock.now += 300;
        await second.registry.sweepCountdowns();
        second.registry.close();
        await new Promise(resolve => setTimeout(resolve, 1000));
        assert.deepEqual(second.commands, []);
        await second.close();
    });

    it("storage written before the marker existed (no marker) is never treated as a lost countdown", async () => {
        const storagePath = await restartMidCountdown();
        rmSync(join(storagePath, COUNTDOWNS_FILE)); // what a pre-upgrade install looks like
        const second = await reboot(storagePath, [on(1)]);
        try {
            assert.ok((onTimeOf(part(second, 1)) as number) > 0, "precondition: a stale onTime IS on disk");
            second.clock.now += 5000;
            await second.registry.sweepCountdowns();
            assert.deepEqual(second.commands, []);
        } finally {
            await second.close();
        }
    });

    it("an off dropped because no client was attached leaves the marker, so the next attach sends it", async () => {
        const storagePath = await restartMidCountdown();
        const second = await reboot(storagePath, [on(1)], { emitDrops: true });
        try {
            second.clock.now += 5000;
            await second.registry.sweepCountdowns(); // the emit goes nowhere, as sendEvent does with no client
            assert.ok(markerOf(second, 1) !== undefined, "the marker must survive an off nobody received");
            assert.ok((onTimeOf(part(second, 1)) as number) > 0);
        } finally {
            await second.close();
        }
    });

    it("the markers follow the countdown: set by OnWithTimedOff, cleared by expiry, an ecosystem off, an Indigo off and an indefinite hold", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([on(1)], false);
            h.recordIdentities();
            await h.registry.setState(1, { onOff: true });
            const endpoint = part(h, 1);

            await startCountdown(endpoint, 50);
            assert.equal(markerOf(h, 1), h.clock.now + 5000);
            await h.registry.setState(1, { onOff: false });
            assert.equal(markerOf(h, 1), undefined, "Indigo off");

            await h.registry.setState(1, { onOff: true });
            await startCountdown(endpoint, 50);
            await endpoint.act(agent => agent.get(OnOffLighting).off()); // an ecosystem Off command
            assert.equal(markerOf(h, 1), undefined, "ecosystem off");

            await h.registry.setState(1, { onOff: false });
            await h.registry.setState(1, { onOff: true });
            await startCountdown(endpoint, 0xffff);
            assert.equal(markerOf(h, 1), undefined, "an indefinite hold is not a countdown");

            await h.registry.setState(1, { onOff: false });
            await h.registry.setState(1, { onOff: true });
            await startCountdown(endpoint, 3);
            assert.ok(markerOf(h, 1) !== undefined);
            await waitFor(() => markerOf(h, 1) === undefined, 3000);
            assert.equal(markerOf(h, 1), undefined, "expiry");
        } finally {
            await h.close();
        }
    });

    it("a leftover onTime on an endpoint that reads off is cleared with one INFO line, but never while a timer is running", async () => {
        const storagePath = mkdtempSync(join(SCRATCH_ROOT, "indigo-matter-203-"));
        scratchRoots.push(storagePath);
        const first = await harness({ storagePath });
        try {
            await first.registry.reconcile([off(1)], false);
            await part(first, 1).set({ onOff: { onTime: 40 } } as never);
        } finally {
            await first.close();
        }
        const second = await reboot(storagePath, [off(1)]);
        try {
            assert.equal(onTimeOf(part(second, 1)), 40);
            await second.registry.sweepCountdowns();
            assert.equal(onTimeOf(part(second, 1)), 0);
            assert.deepEqual(second.commands, []);
            assert.equal(second.logs.filter(line => /^Endpoint 1:/.test(line) && /leftover onTime/.test(line)).length, 1);

            // A countdown whose ON Indigo has not confirmed yet: attribute off, timer RUNNING, onTime counting.
            await startCountdown(part(second, 1), 100);
            await second.registry.sweepCountdowns();
            assert.ok((onTimeOf(part(second, 1)) as number) > 0, "a running countdown must never be zeroed");
        } finally {
            await second.close();
        }
    });

    it("a sweep failure on one endpoint reaches the warnings channel, the others are still recovered, and a later success withdraws it", async () => {
        const storagePath = await restartMidCountdown([1, 2]);
        const second = await reboot(storagePath, [on(1), on(2)]);
        const proto = Endpoint.prototype as unknown as { act: (...args: unknown[]) => Promise<unknown> };
        const originalAct = proto.act;
        try {
            second.clock.now += 5000;
            proto.act = function (this: Endpoint, ...args: unknown[]): Promise<unknown> {
                if (this.id === uniqueIdFor(1)) {
                    return Promise.reject(new Error("storage refused the read"));
                }
                return originalAct.apply(this, args);
            };
            await second.registry.sweepCountdowns();
        } finally {
            proto.act = originalAct;
        }
        try {
            assert.deepEqual(second.commands, [OFF_WITH_REASON(2)], "the healthy endpoint is still recovered");
            assert.equal(second.warnings.size, 1);
            const [warning] = [...second.warnings.values()];
            assert.match(warning!, /device 1/);
            assert.match(warning!, /storage refused the read/);
            assert.match(warning!, /next attach/i);
            await second.registry.sweepCountdowns();
            assert.equal(second.warnings.size, 0, "withdrawn once the endpoint sweeps cleanly");
            assert.deepEqual(
                second.commands.map(command => command.indigoDeviceId).sort(),
                [1, 2, 2],
                "device 1 is now recovered; device 2 is still unconfirmed so it is re-sent",
            );
        } finally {
            await second.close();
        }
    });
});

describe("a create-time applyStates failure (issue #355)", () => {
    it("names the device and role, says the endpoint is live but its state was not applied, and leaves it live", async () => {
        const h = await harness();
        const proto = IndigoOnOffServer.prototype;
        const original = proto.applyIndigoOnOff;
        try {
            proto.applyIndigoOnOff = function (): Promise<void> {
                return Promise.reject(new Error("storage refused the write"));
            };
            const error = await rejects(
                () => h.registry.upsert(spec(7, Role.onOffLight, { states: { onOff: true } })),
                ErrorCode.internal,
            );
            assert.match(error.message, /device 7/);
            assert.match(error.message, /onOffLight/);
            assert.match(error.message, /live/);
            assert.match(error.message, /could not be applied/);
            assert.match(error.message, /storage refused the write/);
            assert.equal(h.registry.size, 1, "the endpoint stays live — the message must not claim otherwise");
        } finally {
            proto.applyIndigoOnOff = original;
            await h.close();
        }
    });

    it("a create whose states cannot be applied is reported as `state`, stays live, and bumps ConfigurationVersion", async () => {
        const h = await harness();
        const version = (): number =>
            (h.node.state.basicInformation as { configurationVersion?: number }).configurationVersion ?? 0;
        const proto = Endpoint.prototype as unknown as { set: (...args: unknown[]) => Promise<void> };
        const originalSet = proto.set;
        try {
            const start = version();
            proto.set = function (this: Endpoint, ...args: unknown[]): Promise<void> {
                const values = args[0] as Record<string, unknown> | undefined;
                if (this.id === uniqueIdFor(7) && values?.levelControl !== undefined) {
                    return Promise.reject(new Error("storage refused the create-time level"));
                }
                return originalSet.apply(this, args);
            };
            await h.registry.reconcile([spec(7, Role.dimmableLight, { states: { onOff: true, level: 60 } })], false);
            proto.set = originalSet;
            const [failed] = h.registry.failedEndpoints();
            assert.ok(failed !== undefined);
            assert.equal(failed.stage, "state");
            assert.equal(failed.live, true);
            assert.match(failed.reason, /device 7/);
            assert.match(failed.reason, /storage refused the create-time level/);
            assert.equal([...h.aggregator.parts].length, 1, "the endpoint stays registered for the next update to retry");
            assert.ok(version() > start, `ConfigurationVersion must move: ${start} -> ${version()}`);
        } finally {
            proto.set = originalSet;
            await h.close();
        }
    });

    it("re-exporting every role over different persisted states emits no command (create-time applyStates is local)", async () => {
        const storagePath = mkdtempSync(join(SCRATCH_ROOT, "indigo-matter-355all-"));
        scratchRoots.push(storagePath);
        const specs = (golden.attach_all_roles.request.args as { endpoints: EndpointSpec[] }).endpoints.map(entry => ({
            ...spec(entry.indigoDeviceId, entry.role),
            states: entry.states,
            battery: entry.battery ?? false,
            options: entry.options ?? {},
        }));
        const ids = new Set(specs.map(entry => entry.indigoDeviceId));
        const pushes = Object.entries(golden as unknown as Record<string, unknown>)
            .filter(([name]) => name.startsWith("set_state_"))
            .map(
                ([, example]) =>
                    (example as { request: { args: { indigoDeviceId: number; states: Record<string, unknown> } } })
                        .request.args,
            )
            .filter(args => ids.has(args.indigoDeviceId));
        assert.ok(specs.length >= 20 && pushes.length > 0, `precondition: ${specs.length} roles, ${pushes.length} pushes`);
        const first = await harness({ storagePath });
        try {
            await first.registry.reconcile(specs, false);
            for (const args of pushes) {
                await first.registry.setState(args.indigoDeviceId, args.states);
            }
            for (const entry of specs) {
                await first.registry.remove(entry.indigoDeviceId);
            }
        } finally {
            await first.close();
        }
        const second = await harness({ storagePath });
        try {
            await second.registry.reconcile(specs, false);
            await new Promise(resolve => setTimeout(resolve, 300));
            assert.deepEqual(second.commands, [], "create-time applyStates echoed a command to the plugin");
        } finally {
            await second.close();
        }
    });
});

describe("LevelControl command conversion (§4.2, #143)", () => {
    /**
     * One row per LevelControl command variant. `run` performs the real
     * invocation (never a synthetic `ecosystemWrite` — the whole point of
     * #143 is that these commands no longer write an attribute at all, so
     * only a genuine `agent.get().command()` call proves it), and `expect`
     * is the exact `command` frame array the invocation must produce.
     *
     * The `WithOnOff` boundary (both orders) is deliberately in the same
     * table as the plain commands (T1+T2 combined): every row is the same
     * assertion — one frame array, one unmoved attribute — so splitting the
     * boundary cases into their own test would only duplicate the harness
     * setup.
     */
    it("converts every level command to setLevel/onOff, clamped, in the measured order", async () => {
        type Run = (lc: InstanceType<typeof LevelLighting>) => unknown;
        const CASES: [string, Run, CommandEventData[]][] = [
            [
                "moveToLevel(152, tt=40)",
                lc => lc.moveToLevel({ level: 152, transitionTime: 40, optionsMask: {}, optionsOverride: {} }),
                [{ indigoDeviceId: 1, command: "setLevel", args: { level: 60 } }],
            ],
            [
                "moveToLevel(254)",
                lc => lc.moveToLevel({ level: 254, transitionTime: null, optionsMask: {}, optionsOverride: {} }),
                [{ indigoDeviceId: 1, command: "setLevel", args: { level: 100 } }],
            ],
            [
                "move(Up, null) — the +Infinity target clamps to maxLevel",
                lc => lc.move({ moveMode: LevelControl.MoveMode.Up, rate: null, optionsMask: {}, optionsOverride: {} }),
                [{ indigoDeviceId: 1, command: "setLevel", args: { level: 100 } }],
            ],
            [
                "move(Down, 20) — the -Infinity target clamps to minLevel",
                lc => lc.move({ moveMode: LevelControl.MoveMode.Down, rate: 20, optionsMask: {}, optionsOverride: {} }),
                [{ indigoDeviceId: 1, command: "setLevel", args: { level: 0 } }],
            ],
            [
                "moveToLevelWithOnOff(1) — the minLevel boundary emits level THEN off",
                lc => lc.moveToLevelWithOnOff({ level: 1, transitionTime: null, optionsMask: {}, optionsOverride: {} }),
                [
                    { indigoDeviceId: 1, command: "setLevel", args: { level: 0 } },
                    { indigoDeviceId: 1, command: "onOff", args: { value: false } },
                ],
            ],
            [
                "moveToLevelWithOnOff(152) — any other level emits setLevel ONLY (#239)",
                // No onOff frame at all: Indigo's turn-on-to-level semantics
                // do the turn-on, and a leading turnOn's stale Z-Wave report
                // (stored level 0 after a slider-to-zero) was live-observed
                // landing Indigo's brightness state at 0 — then mirrored back
                // out to every ecosystem. Simon's ruling on #239.
                lc => lc.moveToLevelWithOnOff({ level: 152, transitionTime: null, optionsMask: {}, optionsOverride: {} }),
                [{ indigoDeviceId: 1, command: "setLevel", args: { level: 60 } }],
            ],
            [
                "moveWithOnOff(Down, 10) — clamped-target boundary, not stock's -Infinity!==minLevel bug",
                lc => lc.moveWithOnOff({ moveMode: LevelControl.MoveMode.Down, rate: 10, optionsMask: {}, optionsOverride: {} }),
                [
                    { indigoDeviceId: 1, command: "setLevel", args: { level: 0 } },
                    { indigoDeviceId: 1, command: "onOff", args: { value: false } },
                ],
            ],
            [
                "stepWithOnOff(Down, 254) — a step past minLevel still clamps to the boundary",
                lc => lc.stepWithOnOff({
                    stepMode: LevelControl.StepMode.Down,
                    stepSize: 254,
                    transitionTime: null,
                    optionsMask: {},
                    optionsOverride: {},
                }),
                [
                    { indigoDeviceId: 1, command: "setLevel", args: { level: 0 } },
                    { indigoDeviceId: 1, command: "onOff", args: { value: false } },
                ],
            ],
            [
                "stop() — never reaches transition(), stays stock, emits nothing",
                lc => lc.stop({ optionsMask: {}, optionsOverride: {} }),
                [],
            ],
            [
                "stopWithOnOff() — same as stop(), never reaches transition(), emits nothing",
                lc => lc.stopWithOnOff({ optionsMask: {}, optionsOverride: {} }),
                [],
            ],
            [
                "step(Up, 300) — a step past maxLevel still clamps to the boundary",
                lc =>
                    lc.step({
                        stepMode: LevelControl.StepMode.Up,
                        stepSize: 300,
                        transitionTime: null,
                        optionsMask: {},
                        optionsOverride: {},
                    }),
                [{ indigoDeviceId: 1, command: "setLevel", args: { level: 100 } }],
            ],
            [
                "moveToLevel(0) — below minLevel clamps UP to the boundary (stock's own cropValueRange)",
                lc => lc.moveToLevel({ level: 0, transitionTime: null, optionsMask: {}, optionsOverride: {} }),
                [{ indigoDeviceId: 1, command: "setLevel", args: { level: 0 } }],
            ],
        ];

        for (const [label, run, expected] of CASES) {
            const h = await harness();
            try {
                await h.registry.reconcile([spec(1, Role.dimmableLight)], false);
                const endpoint = only(h);
                await endpoint.act(agent => run(agent.get(LevelLighting)));
                assert.deepEqual(h.commands, expected, label);
                assert.equal(
                    (endpoint.stateOf("levelControl") as Record<string, unknown>).currentLevel,
                    1,
                    `${label}: currentLevel must not have moved`,
                );
            } finally {
                await h.close();
            }
        }
    });

    it("step(Up, 10, tt=10) clamps against the endpoint's actual current level", async () => {
        // The one row the table above cannot express without seeding state:
        // stepLogic's target is `currentLevel + stepSize`, so this proves the
        // override reads the REAL current level, not a hard-coded one.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.dimmableLight)], false);
            const endpoint = only(h);
            // A plain attribute write, not a command invocation — seeds state,
            // does not exercise the override under test.
            await endpoint.set({ levelControl: { currentLevel: 128 } } as never);

            await endpoint.act(agent =>
                agent.get(LevelLighting).step({
                    stepMode: LevelControl.StepMode.Up,
                    stepSize: 10,
                    transitionTime: 10,
                    optionsMask: {},
                    optionsOverride: {},
                }),
            );
            assert.deepEqual(h.commands, [{ indigoDeviceId: 1, command: "setLevel", args: { level: 54 } }]);
        } finally {
            await h.close();
        }
    });

    it("the onOff half emits even when the attribute already agrees with the target", async () => {
        // A frequency change is still a report — the same reasoning
        // IndigoOnOffServer's own class doc and BRIDGE_PROTOCOL §4.2 make for
        // the plain onOff commands. Starting the attribute at `false` and
        // then hitting the minLevel boundary (which ALSO means "off") must
        // still emit the onOff half, not skip it as a no-op.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.dimmableLight, { states: { onOff: false } })], false);
            const endpoint = only(h);
            await endpoint.act(agent =>
                agent
                    .get(LevelLighting)
                    .moveToLevelWithOnOff({ level: 1, transitionTime: null, optionsMask: {}, optionsOverride: {} }),
            );
            assert.deepEqual(h.commands, [
                { indigoDeviceId: 1, command: "setLevel", args: { level: 0 } },
                { indigoDeviceId: 1, command: "onOff", args: { value: false } },
            ]);
        } finally {
            await h.close();
        }
    });

    it("executeIfOff lets a plain moveToLevel reach the override while the attribute reads off", async () => {
        // LevelControlServer.js:443-445's #optionsAllowExecution gate answers
        // from the OnOff ATTRIBUTE, which under no-auto-confirm is Indigo's
        // last confirmation, not the device's real state (#230). Without the
        // executeIfOff seed on LEVEL_CONTROL_INITIAL, this command would be
        // dropped before ever reaching transition() and h.commands would stay
        // empty — the assertion IS the seed.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.dimmableLight, { states: { onOff: false } })], false);
            const endpoint = only(h);
            await endpoint.act(agent =>
                agent
                    .get(LevelLighting)
                    .moveToLevel({ level: 152, transitionTime: null, optionsMask: {}, optionsOverride: {} }),
            );
            assert.deepEqual(h.commands, [{ indigoDeviceId: 1, command: "setLevel", args: { level: 60 } }]);
        } finally {
            await h.close();
        }
    });

    it("executeIfOff is itself writable, and a plain moveToLevel is gated once it is written false", async () => {
        // KNOWN LIMITS in LEVEL_CONTROL_INITIAL's own doc: `options` is a
        // writable attribute, so an ecosystem could in principle turn the
        // seed back off. This is a genuine attribute write (not
        // ecosystemWrite(), which only fires the change observable and would
        // never actually flip what #optionsAllowExecution reads) — the gate
        // reads `this.state.options` directly (LevelControlServer.js:437),
        // so only a real write can move it.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.dimmableLight, { states: { onOff: false } })], false);
            const endpoint = only(h);
            await endpoint.set({
                levelControl: { options: { executeIfOff: false, coupleColorTempToLevel: false } },
            } as never);

            await endpoint.act(agent =>
                agent
                    .get(LevelLighting)
                    .moveToLevel({ level: 152, transitionTime: null, optionsMask: {}, optionsOverride: {} }),
            );
            assert.deepEqual(h.commands, [], "a plain moveToLevel must be dropped once executeIfOff reads false");

            // WithOnOff never depended on the gate in the first place — see
            // the class doc's "KNOWN LIMITS" paragraph.
            await endpoint.act(agent =>
                agent.get(LevelLighting).moveToLevelWithOnOff({
                    level: 152,
                    transitionTime: null,
                    optionsMask: {},
                    optionsOverride: {},
                }),
            );
            assert.deepEqual(h.commands, [
                { indigoDeviceId: 1, command: "setLevel", args: { level: 60 } },
            ]);
        } finally {
            await h.close();
        }
    });

    it("closes the ghost-timer chain: a WithOnOff at min no longer moves onOff (PR#230 review)", async () => {
        // The exact scenario PR#230's review described: a dimmer command
        // carrying WithOnOff while a timed-on countdown is running. Stock
        // `couple()` would have written `onOff` to `false` directly here,
        // stranding the timer between IndigoOnOffServer's "replay" and
        // "ghost" cases (see that class's own doc). #143 never calls
        // `couple()` at all — the override replaces `transition()` outright
        // — so nothing about the countdown is touched by this command.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.dimmableLight)], false);
            const endpoint = only(h);
            await h.registry.setState(1, { onOff: true });

            await endpoint.act(agent =>
                agent
                    .get(OnOffLighting)
                    .onWithTimedOff({ onOffControl: { acceptOnlyWhenOn: false }, onTime: 6000, offWaitTime: 0 }),
            );
            h.commands.length = 0;

            await endpoint.act(agent =>
                agent
                    .get(LevelLighting)
                    .moveToLevelWithOnOff({ level: 1, transitionTime: null, optionsMask: {}, optionsOverride: {} }),
            );
            assert.deepEqual(h.commands, [
                { indigoDeviceId: 1, command: "setLevel", args: { level: 0 } },
                { indigoDeviceId: 1, command: "onOff", args: { value: false } },
            ]);
            assert.equal(
                (endpoint.stateOf("onOff") as Record<string, unknown>).onOff,
                true,
                "the dimmer command must not have moved onOff by itself — the countdown must not be strandable",
            );
            assert.ok(
                ((endpoint.stateOf("onOff") as Record<string, unknown>).onTime as number) > 0,
                "the countdown must still be running, untouched by the dimmer command",
            );

            // Indigo's own confirmation is what closes the countdown for real.
            await h.registry.setState(1, { onOff: false });
            assert.equal((endpoint.stateOf("onOff") as Record<string, unknown>).onOff, false);
            assert.equal(
                (endpoint.stateOf("onOff") as Record<string, unknown>).onTime,
                0,
                "super.off() must have stopped the real countdown",
            );
        } finally {
            await h.close();
        }
    });

    it("every level-bearing role reports LevelControl invocations through the sink (level fence)", async () => {
        // Dropping IndigoLevelControlServer from any role's deviceType().with()
        // is a SILENT regression on that role alone: agent.get() resolves by
        // behaviour id, so the stock server would answer, write the attribute
        // itself, and emit nothing — and no other test exercises a level
        // invocation on colorTemperatureLight. Mirrors the OnOff five-role
        // fence.
        const roles = [Role.dimmableLight, Role.colorTemperatureLight, Role.extendedColorLight];
        for (const role of roles) {
            const h = await harness();
            try {
                await h.registry.reconcile([spec(1, role)], false);
                const endpoint = only(h);
                await endpoint.act(agent =>
                    agent
                        .get(LevelLighting)
                        .moveToLevel({ level: 152, transitionTime: null, optionsMask: {}, optionsOverride: {} }),
                );
                assert.deepEqual(
                    h.commands,
                    [{ indigoDeviceId: 1, command: "setLevel", args: { level: 60 } }],
                    `role ${role}: the invocation must emit through the sink`,
                );
                assert.equal(
                    (endpoint.stateOf("levelControl") as Record<string, unknown>).currentLevel,
                    1,
                    `role ${role}: the invocation must not move the attribute`,
                );
            } finally {
                await h.close();
            }
        }
    });

    it("a level invocation does not also trigger WATCH_LEVEL (no double emission)", async () => {
        // The override never writes `currentLevel`, so the backstop watcher
        // must see nothing — a regression here would be a second, spurious
        // setLevel frame for every real command.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.dimmableLight)], false);
            const endpoint = only(h);
            await endpoint.act(agent =>
                agent.get(LevelLighting).moveToLevel({
                    level: 152,
                    transitionTime: null,
                    optionsMask: {},
                    optionsOverride: {},
                }),
            );
            assert.equal(h.commands.length, 1, "a level invocation emitted more than one frame");
        } finally {
            await h.close();
        }
    });
});

describe("ColorControl command conversion (§4.2, #143)", () => {
    /**
     * One row per hue/saturation/colour-temperature command on
     * `extendedColorLight`. `seed` is a plain attribute write (not a command
     * invocation) that puts the endpoint in the state the row's math assumes;
     * `run` is the real invocation under test.
     */
    it("converts every hue/saturation/CT command to setColor/setColorTemp, clamped", async () => {
        type Seed = (endpoint: Endpoint) => Promise<void>;
        type Run = (cc: InstanceType<typeof ColorFull>) => unknown;
        const CASES: [string, Seed, Run, CommandEventData][] = [
            [
                "moveToHue(148, Shortest)",
                async endpoint => endpoint.set({ colorControl: { currentSaturation: 203 } } as never),
                cc =>
                    cc.moveToHue({
                        hue: 148,
                        direction: ColorControl.Direction.Shortest,
                        transitionTime: 10,
                        optionsMask: {},
                        optionsOverride: {},
                    }),
                { indigoDeviceId: 1, command: "setColor", args: { hue: 210, saturation: 80 } },
            ],
            [
                "stepHue(Up, 100) — cyclic wraparound past 254",
                async endpoint =>
                    endpoint.set({ colorControl: { currentHue: 200, currentSaturation: 203 } } as never),
                cc =>
                    cc.stepHue({
                        stepMode: ColorControl.StepMode.Up,
                        stepSize: 100,
                        transitionTime: 10,
                        optionsMask: {},
                        optionsOverride: {},
                    }),
                { indigoDeviceId: 1, command: "setColor", args: { hue: 65, saturation: 80 } },
            ],
            [
                "moveToSaturation(100)",
                async endpoint => endpoint.set({ colorControl: { currentHue: 148 } } as never),
                cc => cc.moveToSaturation({ saturation: 100, transitionTime: 10, optionsMask: {}, optionsOverride: {} }),
                { indigoDeviceId: 1, command: "setColor", args: { hue: 210, saturation: 39 } },
            ],
            [
                "stepSaturation(Down, 50)",
                async endpoint =>
                    endpoint.set({ colorControl: { currentHue: 148, currentSaturation: 203 } } as never),
                cc =>
                    cc.stepSaturation({
                        stepMode: ColorControl.StepMode.Down,
                        stepSize: 50,
                        transitionTime: 10,
                        optionsMask: {},
                        optionsOverride: {},
                    }),
                { indigoDeviceId: 1, command: "setColor", args: { hue: 210, saturation: 60 } },
            ],
            [
                "moveToColorTemperature(320)",
                async () => {},
                cc =>
                    cc.moveToColorTemperature({
                        colorTemperatureMireds: 320,
                        transitionTime: 10,
                        optionsMask: {},
                        optionsOverride: {},
                    }),
                { indigoDeviceId: 1, command: "setColorTemp", args: { colorTempMireds: 320 } },
            ],
            [
                "moveColorTemperature(Up, min=200, max=400)",
                async () => {},
                cc =>
                    cc.moveColorTemperature({
                        moveMode: ColorControl.MoveMode.Up,
                        rate: 10,
                        colorTemperatureMinimumMireds: 200,
                        colorTemperatureMaximumMireds: 400,
                        optionsMask: {},
                        optionsOverride: {},
                    }),
                { indigoDeviceId: 1, command: "setColorTemp", args: { colorTempMireds: 400 } },
            ],
            [
                "stepColorTemperature(Down, 50) — from a seeded 300 mireds",
                async endpoint => endpoint.set({ colorControl: { colorTemperatureMireds: 300 } } as never),
                cc =>
                    cc.stepColorTemperature({
                        stepMode: ColorControl.StepMode.Down,
                        stepSize: 50,
                        transitionTime: 10,
                        colorTemperatureMinimumMireds: 0,
                        colorTemperatureMaximumMireds: 0,
                        optionsMask: {},
                        optionsOverride: {},
                    }),
                { indigoDeviceId: 1, command: "setColorTemp", args: { colorTempMireds: 250 } },
            ],
        ];

        for (const [label, seed, run, expected] of CASES) {
            const h = await harness();
            try {
                await h.registry.reconcile([spec(1, Role.extendedColorLight)], false);
                // The on-state is incidental (#235: colour forwards while off
                // too — colorControlDefaults seeds executeIfOff, like level).
                // Confirmed on anyway so these rows read as the common case;
                // the while-off forward has its own dedicated pin below.
                await h.registry.setState(1, { onOff: true });
                const endpoint = only(h);
                await seed(endpoint);
                h.commands.length = 0;
                const before = endpoint.stateOf("colorControl") as Record<string, unknown>;
                const beforeSnapshot = {
                    currentHue: before.currentHue,
                    currentSaturation: before.currentSaturation,
                    colorTemperatureMireds: before.colorTemperatureMireds,
                };
                await endpoint.act(agent => run(agent.get(ColorFull)));
                assert.deepEqual(h.commands, [expected], label);
                // The core #143 invariant: the override reports the command,
                // it never writes the attribute.
                const after = endpoint.stateOf("colorControl") as Record<string, unknown>;
                assert.deepEqual(
                    {
                        currentHue: after.currentHue,
                        currentSaturation: after.currentSaturation,
                        colorTemperatureMireds: after.colorTemperatureMireds,
                    },
                    beforeSnapshot,
                    `${label}: colour attributes must not have moved`,
                );
            } finally {
                await h.close();
            }
        }
    });

    it("carries the CT commands on colorTemperatureLight too, via the CT-only twin class", async () => {
        // Same math as the matrix above's three CT rows, proving
        // IndigoColorTemperatureControlServer (not just the full class) is
        // wired in and overrides its own three *Logic methods.
        type Run = (cc: InstanceType<typeof ColorCt>) => unknown;
        const CASES: [string, Run, CommandEventData][] = [
            [
                "moveToColorTemperature(320)",
                cc =>
                    cc.moveToColorTemperature({
                        colorTemperatureMireds: 320,
                        transitionTime: 10,
                        optionsMask: {},
                        optionsOverride: {},
                    }),
                { indigoDeviceId: 1, command: "setColorTemp", args: { colorTempMireds: 320 } },
            ],
            [
                "moveColorTemperature(Up, min=200, max=400)",
                cc =>
                    cc.moveColorTemperature({
                        moveMode: ColorControl.MoveMode.Up,
                        rate: 10,
                        colorTemperatureMinimumMireds: 200,
                        colorTemperatureMaximumMireds: 400,
                        optionsMask: {},
                        optionsOverride: {},
                    }),
                { indigoDeviceId: 1, command: "setColorTemp", args: { colorTempMireds: 400 } },
            ],
        ];
        for (const [label, run, expected] of CASES) {
            const h = await harness();
            try {
                await h.registry.reconcile([spec(1, Role.colorTemperatureLight)], false);
                // See the matrix above: colour commands are gated while
                // unconfirmed-off (commit 1).
                await h.registry.setState(1, { onOff: true });
                const endpoint = only(h);
                const before = (endpoint.stateOf("colorControl") as Record<string, unknown>).colorTemperatureMireds;
                await endpoint.act(agent => run(agent.get(ColorCt)));
                assert.deepEqual(h.commands, [expected], label);
                assert.equal(
                    (endpoint.stateOf("colorControl") as Record<string, unknown>).colorTemperatureMireds,
                    before,
                    `${label}: colorTemperatureMireds must not have moved`,
                );
            } finally {
                await h.close();
            }
        }
    });

    it("a plain moveToHue emits while off — colour forwards exactly like level (#235)", async () => {
        // Simon's #235 ruling (see colorControlDefaults' doc): the bridge
        // sends, Indigo decides — withholding the command loses the colour
        // for nothing, and whatever an RGB driver does with a colour write on
        // an off lamp is Indigo/driver semantics, not the bridge's to
        // second-guess. colorControlDefaults() seeds executeIfOff: true, so
        // Matter's #optionsAllowExecution gate (ColorControlServer.js:
        // 1444-1446) — whose premise broke under no-auto-confirm, where the
        // attribute means "Indigo's last confirmation" — lets the command
        // through to moveToHueLogic, same as the level test of this shape.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.extendedColorLight, { states: { onOff: false } })], false);
            const endpoint = only(h);
            await endpoint.act(agent =>
                agent.get(ColorFull).moveToHue({
                    hue: 148,
                    direction: ColorControl.Direction.Shortest,
                    transitionTime: 10,
                    optionsMask: {},
                    optionsOverride: {},
                }),
            );
            assert.deepEqual(h.commands, [
                { indigoDeviceId: 1, command: "setColor", args: { hue: 210, saturation: 0 } },
            ]);
        } finally {
            await h.close();
        }
    });

    it("moveToColorTemperature emits while off on the CT-only role — the twin gets the seed too (#235)", async () => {
        // colorControlDefaults(false) — the hueSaturation-free path
        // IndigoColorTemperatureControlServer's role uses — must carry the
        // same executeIfOff seed, or CT-while-off silently reverts to the
        // stock drop on colorTemperatureLight alone while the docs (§4.2,
        // CHANGELOG 2026.20.0) promise the forward for both colour roles.
        const h = await harness();
        try {
            await h.registry.reconcile(
                [spec(1, Role.colorTemperatureLight, { states: { onOff: false } })],
                false,
            );
            const endpoint = only(h);
            await endpoint.act(agent =>
                agent.get(ColorCt).moveToColorTemperature({
                    colorTemperatureMireds: 320,
                    transitionTime: 0,
                    optionsMask: {},
                    optionsOverride: {},
                }),
            );
            assert.deepEqual(h.commands, [
                { indigoDeviceId: 1, command: "setColorTemp", args: { colorTempMireds: 320 } },
            ]);
        } finally {
            await h.close();
        }
    });

    it("moveToHueAndSaturation emits ONE frame carrying BOTH requested values", async () => {
        // Regression fence: stock composes moveToHueLogic + moveToSaturationLogic
        // (ColorControlServer.js:577-582), which — now that neither writes an
        // attribute — would emit the new hue paired with the STALE saturation
        // still sitting in state. The override reports both requested values
        // in one frame instead.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.extendedColorLight)], false);
            // The on-state is incidental here (#235: colour forwards while off too).
            await h.registry.setState(1, { onOff: true });
            const endpoint = only(h);
            // A stale saturation the composed-stock bug would have leaked.
            await endpoint.set({ colorControl: { currentSaturation: 10 } } as never);

            await endpoint.act(agent =>
                agent.get(ColorFull).moveToHueAndSaturation({
                    hue: 100,
                    saturation: 200,
                    transitionTime: 10,
                    optionsMask: {},
                    optionsOverride: {},
                }),
            );
            assert.deepEqual(h.commands, [{ indigoDeviceId: 1, command: "setColor", args: { hue: 142, saturation: 79 } }]);
            const after = endpoint.stateOf("colorControl") as Record<string, unknown>;
            assert.equal(after.currentHue, 0, "the invocation must not have moved currentHue");
            assert.equal(after.currentSaturation, 10, "the invocation must not have moved currentSaturation");
        } finally {
            await h.close();
        }
    });

    it("switchColorMode is a no-op — the 0.17.8 hsvToXy/xyToHsv mixup never corrupts currentSaturation", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.extendedColorLight)], false);
            const endpoint = only(h);
            // The on-state is incidental here (#235: colour forwards while off too).
            await h.registry.setState(1, { onOff: true, hue: 210, saturation: 80 });
            const before = (endpoint.stateOf("colorControl") as Record<string, unknown>).currentSaturation;
            h.commands.length = 0;

            // HS -> XY. moveToColorLogic is converted (commit 6) and emits
            // its own setColor from the xy target — it never reads or writes
            // currentHue/currentSaturation, so it cannot be the mechanism
            // under test either way.
            await endpoint.act(agent =>
                agent
                    .get(ColorFull)
                    .moveToColor({ colorX: 20000, colorY: 20000, transitionTime: 10, optionsMask: {}, optionsOverride: {} }),
            );
            // XY -> HS. This is the buggy direction in stock 0.17.8 (calls
            // hsvToXy where xyToHsv is needed) — measured to move
            // currentSaturation from 200 to 82 in the design's own probe.
            await endpoint.act(agent =>
                agent.get(ColorFull).moveToHue({
                    hue: 148,
                    direction: ColorControl.Direction.Shortest,
                    transitionTime: 10,
                    optionsMask: {},
                    optionsOverride: {},
                }),
            );

            assert.equal(
                (endpoint.stateOf("colorControl") as Record<string, unknown>).currentSaturation,
                before,
                "switchColorMode must not have touched currentSaturation in either direction",
            );
            // Both calls now emit: moveToColorLogic reports the xy target
            // converted through xyToHsv, and moveToHueLogic reports its own
            // target paired with currentSaturation — which is still the
            // SEEDED value (203 → 80%), proving switchColorMode never
            // touched it in between.
            assert.deepEqual(h.commands, [
                { indigoDeviceId: 1, command: "setColor", args: { hue: 235, saturation: 9 } },
                { indigoDeviceId: 1, command: "setColor", args: { hue: 210, saturation: 80 } },
            ]);
        } finally {
            await h.close();
        }
    });

    it("stepColor writes nothing — probe-confirmed to write silently in stock, so it is an info-logged no-op", async () => {
        // HR-6: stepColorLogic is the one continuous colour command that
        // contradicts the "move*/step* with no target write nothing" pattern
        // (moveColorLogic genuinely writes nothing and is left stock). A
        // silent write nothing here watches is not acceptable, so it is
        // overridden to no-op + info log (0.17.3) instead of left stock.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.extendedColorLight)], false);
            // The on-state is incidental here (#235: colour forwards while off) — the
            // lamp must be on for this to reach the override under test rather
            // than being dropped at the gate first.
            await h.registry.setState(1, { onOff: true });
            const endpoint = only(h);
            const before = endpoint.stateOf("colorControl") as { currentX: number; currentY: number };

            await endpoint.act(agent =>
                agent
                    .get(ColorFull)
                    .stepColor({ stepX: 500, stepY: 500, transitionTime: 10, optionsMask: {}, optionsOverride: {} }),
            );

            assert.deepEqual(h.commands, []);
            const after = endpoint.stateOf("colorControl") as { currentX: number; currentY: number };
            assert.equal(after.currentX, before.currentX, "stepColor must not move currentX");
            assert.equal(after.currentY, before.currentY, "stepColor must not move currentY");
        } finally {
            await h.close();
        }
    });

    it("moveToColor converts CIE xy to setColor via the stock xyToHsv conversion", async () => {
        // #143 commit 6. 0.35/0.35 is the design's own probe value: xyToHsv
        // resolves it to ~39.4° hue and ~12.6% saturation, rounding to the
        // exact figures pinned below — matter.js's own conversion, not a
        // second one this file maintains.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.extendedColorLight)], false);
            // The on-state is incidental here (#235: colour forwards while off too).
            await h.registry.setState(1, { onOff: true });
            const endpoint = only(h);
            const before = endpoint.stateOf("colorControl") as Record<string, unknown>;
            await endpoint.act(agent =>
                agent.get(ColorFull).moveToColor({
                    colorX: Math.round(0.35 * 65536),
                    colorY: Math.round(0.35 * 65536),
                    transitionTime: 10,
                    optionsMask: {},
                    optionsOverride: {},
                }),
            );
            assert.deepEqual(h.commands, [{ indigoDeviceId: 1, command: "setColor", args: { hue: 39, saturation: 13 } }]);
            const after = endpoint.stateOf("colorControl") as Record<string, unknown>;
            assert.equal(after.currentHue, before.currentHue, "the invocation must not have moved currentHue");
            assert.equal(
                after.currentSaturation,
                before.currentSaturation,
                "the invocation must not have moved currentSaturation",
            );
            assert.equal(
                after.colorTemperatureMireds,
                before.colorTemperatureMireds,
                "the invocation must not have moved colorTemperatureMireds",
            );
        } finally {
            await h.close();
        }
    });

    it("moveColor still writes and emits nothing — stock's own no-target-value transition", async () => {
        // Confirms the class doc's claim for the one continuous xy command
        // that is NOT stepColor: no targetValue means Transitions.start
        // returns before writing anything (probe-confirmed, unlike stepColor).
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.extendedColorLight)], false);
            // The on-state is incidental here (#235: colour forwards while off) — the
            // lamp must be on for this to reach stock's own transition logic
            // rather than being dropped at the gate first.
            await h.registry.setState(1, { onOff: true });
            const endpoint = only(h);
            const before = endpoint.stateOf("colorControl") as { currentX: number; currentY: number };
            await endpoint.act(agent =>
                agent.get(ColorFull).moveColor({ rateX: 500, rateY: 500, optionsMask: {}, optionsOverride: {} }),
            );
            assert.deepEqual(h.commands, []);
            const after = endpoint.stateOf("colorControl") as { currentX: number; currentY: number };
            assert.equal(after.currentX, before.currentX, "moveColor must not move currentX");
            assert.equal(after.currentY, before.currentY, "moveColor must not move currentY");
        } finally {
            await h.close();
        }
    });

    it("every colour-bearing role reports ColorControl invocations through the sink (colour fence)", async () => {
        // Mirrors the LevelControl fence: dropping IndigoColorControlServer/
        // IndigoColorTemperatureControlServer from a role's deviceType() is a
        // silent regression on that role alone.
        const h1 = await harness();
        try {
            await h1.registry.reconcile([spec(1, Role.extendedColorLight)], false);
            // The on-state is incidental here (#235: colour forwards while off too).
            await h1.registry.setState(1, { onOff: true });
            const endpoint = only(h1);
            await endpoint.act(agent =>
                agent.get(ColorFull).moveToColorTemperature({
                    colorTemperatureMireds: 320,
                    transitionTime: 10,
                    optionsMask: {},
                    optionsOverride: {},
                }),
            );
            assert.deepEqual(h1.commands, [
                { indigoDeviceId: 1, command: "setColorTemp", args: { colorTempMireds: 320 } },
            ]);
        } finally {
            await h1.close();
        }

        const h2 = await harness();
        try {
            await h2.registry.reconcile([spec(1, Role.colorTemperatureLight)], false);
            await h2.registry.setState(1, { onOff: true });
            const endpoint = only(h2);
            await endpoint.act(agent =>
                agent.get(ColorCt).moveToColorTemperature({
                    colorTemperatureMireds: 320,
                    transitionTime: 10,
                    optionsMask: {},
                    optionsOverride: {},
                }),
            );
            assert.deepEqual(h2.commands, [
                { indigoDeviceId: 1, command: "setColorTemp", args: { colorTempMireds: 320 } },
            ]);
        } finally {
            await h2.close();
        }
    });

    it("a colour invocation does not also trigger WATCH_COLOR_TEMP/WATCH_HUE/WATCH_SATURATION (no double emission)", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.extendedColorLight)], false);
            // The on-state is incidental here (#235: colour forwards while off too).
            await h.registry.setState(1, { onOff: true });
            const endpoint = only(h);
            await endpoint.act(agent =>
                agent.get(ColorFull).moveToColorTemperature({
                    colorTemperatureMireds: 320,
                    transitionTime: 10,
                    optionsMask: {},
                    optionsOverride: {},
                }),
            );
            assert.equal(h.commands.length, 1, "a colour invocation emitted more than one frame");
        } finally {
            await h.close();
        }
    });
});

describe("CT physical bounds (issue #293)", () => {
    const CT_ROLES: RoleValue[] = [Role.colorTemperatureLight, Role.extendedColorLight];

    /**
     * Confirms the platform fact that motivates every clamp in this feature:
     * matter.js 0.17.8 refuses to construct a ColorControl behaviour whose
     * seeded `colorTemperatureMireds` sits outside
     * `colorTempPhysicalMinMireds`/`MaxMireds` — a bare stock endpoint, no
     * Indigo overrides, so the refusal is provably the platform's, not
     * something `createEndpoint` introduced. A refused construction takes the
     * WHOLE endpoint down (`aggregator.add` rejects), which is exactly why
     * {@link ctBoundsOverride}-equivalent clamping in `createEndpoint` cannot
     * be optional.
     */
    it("matter.js 0.17.8 refuses ColorControl construction when colorTemperatureMireds sits outside the physical bounds (measured)", async () => {
        const h = await harness();
        try {
            const bad = new Endpoint(ColorTemperatureLightDevice.with(BridgedDeviceBasicInformationServer) as never, {
                id: "ct-bounds-probe",
                bridgedDeviceBasicInformation: {
                    nodeLabel: "probe",
                    reachable: true,
                    uniqueId: "ct-bounds-probe-unique",
                    configurationVersion: 1,
                },
                levelControl: { currentLevel: 1 },
                colorControl: {
                    colorMode: ColorControl.ColorMode.ColorTemperatureMireds,
                    enhancedColorMode: ColorControl.EnhancedColorMode.ColorTemperatureMireds,
                    colorCapabilities: { colorTemperature: true, xy: true, hueSaturation: false },
                    colorTempPhysicalMinMireds: 300,
                    colorTempPhysicalMaxMireds: 400,
                    coupleColorTempToLevelMinMireds: 300,
                    startUpColorTemperatureMireds: null,
                    options: { executeIfOff: true },
                    colorTemperatureMireds: 200, // outside [300, 400] — the probe
                },
            } as never);
            await assert.rejects(
                () => h.aggregator.add(bad),
                /colorTemperatureMireds|Constraint|Behaviors have errors/,
            );
        } finally {
            await h.close();
        }
    });

    it("construction with usable bounds publishes them and clamps the generic default CT into range", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile(
                [
                    spec(1, Role.colorTemperatureLight, { options: { ctMinMireds: 300, ctMaxMireds: 400 } }),
                    spec(2, Role.extendedColorLight, { options: { ctMinMireds: 300, ctMaxMireds: 400 } }),
                ],
                false,
            );
            for (const id of [1, 2]) {
                const endpoint = [...h.aggregator.parts].find(part => part.id === endpointIdFor(id));
                const color = endpoint?.stateOf("colorControl") as Record<string, unknown>;
                assert.equal(color.colorTempPhysicalMinMireds, 300, `device ${id}`);
                assert.equal(color.colorTempPhysicalMaxMireds, 400, `device ${id}`);
                assert.equal(color.coupleColorTempToLevelMinMireds, 300, `device ${id}`);
                // MIREDS_MIN (153) is the generic default and sits below 300 —
                // clamped up to the new floor, not left outside it.
                assert.equal(color.colorTemperatureMireds, 300, `device ${id}`);
            }
        } finally {
            await h.close();
        }
    });

    it("construction with an out-of-bounds initial CT does not throw, in either direction", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile(
                [
                    spec(1, Role.extendedColorLight, {
                        options: { ctMinMireds: 300, ctMaxMireds: 400 },
                        states: { colorTempMireds: 153 }, // below the new floor
                    }),
                    spec(2, Role.extendedColorLight, {
                        options: { ctMinMireds: 300, ctMaxMireds: 400 },
                        states: { colorTempMireds: 500 }, // above the new ceiling
                    }),
                ],
                false,
            );
            const below = [...h.aggregator.parts].find(part => part.id === endpointIdFor(1));
            const above = [...h.aggregator.parts].find(part => part.id === endpointIdFor(2));
            assert.equal((below?.stateOf("colorControl") as Record<string, unknown>).colorTemperatureMireds, 300);
            assert.equal((above?.stateOf("colorControl") as Record<string, unknown>).colorTemperatureMireds, 400);
        } finally {
            await h.close();
        }
    });

    /**
     * Adversarial per the repo's degradation-path convention: an unusable
     * pair must be indistinguishable from "no seed at all" (generic 153-500,
     * warned once) and — the real claim here — must NEVER take the rest of
     * the SAME reconcile batch down with it. A construction-time refusal on
     * device 1 would, per §3.1, abort the whole `attach` and leave device 2
     * unexported too.
     */
    for (const role of CT_ROLES) {
        it(`${role}: an unusable ctMinMireds/ctMaxMireds pair falls back to generic bounds without failing the attach`, async () => {
            const h = await harness();
            const capture = captureWarnLogs();
            try {
                await h.registry.reconcile(
                    [
                        spec(1, role, { options: { ctMinMireds: 300 } }), // max missing — unusable
                        spec(2, Role.onOffLight), // must NOT be caught in the blast radius
                    ],
                    false,
                );
                assert.equal(h.registry.size, 2, "the malformed pair must not have aborted the whole attach");
                const endpoint1 = [...h.aggregator.parts].find(part => part.id === endpointIdFor(1));
                const state = endpoint1?.stateOf("colorControl") as Record<string, unknown>;
                assert.equal(state.colorTempPhysicalMinMireds, MIREDS_MIN);
                assert.equal(state.colorTempPhysicalMaxMireds, MIREDS_MAX);
                assert.equal(capture.lines.length, 1, capture.lines.join("\n"));
                assert.match(capture.lines[0]!, /1\b/);
            } finally {
                capture.stop();
                await h.close();
            }
        });
    }

    it("live update: new bounds are applied, the live CT is reclamped, and the CHILD's own ConfigurationVersion bumps exactly once", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile(
                [spec(1, Role.extendedColorLight, { states: { colorTempMireds: 200 } })],
                false,
            );
            const endpoint = only(h);
            assert.equal((endpoint.stateOf("colorControl") as Record<string, unknown>).colorTemperatureMireds, 200);
            const startVersion = childVersion(endpoint);
            assert.equal(startVersion, 1);

            await h.registry.reconcile(
                [spec(1, Role.extendedColorLight, { options: { ctMinMireds: 250, ctMaxMireds: 300 } })],
                false,
            );

            const color = endpoint.stateOf("colorControl") as Record<string, unknown>;
            assert.equal(color.colorTempPhysicalMinMireds, 250);
            assert.equal(color.colorTempPhysicalMaxMireds, 300);
            assert.equal(color.coupleColorTempToLevelMinMireds, 250);
            assert.equal(color.colorTemperatureMireds, 250, "200 was below the new floor");
            assert.equal(childVersion(endpoint), startVersion + 1, "ConfigurationVersion must bump EXACTLY once");
        } finally {
            await h.close();
        }
    });

    it("orders colorTemperatureMireds before coupleColorTempToLevelMinMireds", async () => {
        // Issue #293 review — measured against matter.js 0.17.8:
        // `endpoint.set()` applies a patch's keys IN ORDER, validating each
        // key against whatever the OTHER referenced fields hold at THAT
        // point in the sequence, not against the patch's final merged
        // state. `applyCtBoundsUpdate` (endpoints.ts) relies on
        // `colorTemperatureMireds` landing before
        // `coupleColorTempToLevelMinMireds` in its patch object; reversed,
        // the couple write is validated against the STALE (pre-reclamp)
        // colour temperature and throws a `CONSTRAINT_ERROR` even though
        // the two keys are perfectly consistent once both have landed.
        //
        // This scenario pins it directly: the live CT (200) sits BELOW the
        // new floor (250), so the new `coupleColorTempToLevelMinMireds`
        // (250) exceeds the STALE `colorTemperatureMireds` (200) — exactly
        // the shape that throws if the two keys were ever reordered.
        const h = await harness();
        try {
            await h.registry.reconcile(
                [spec(1, Role.extendedColorLight, { states: { colorTempMireds: 200 } })],
                false,
            );
            const endpoint = only(h);
            assert.equal((endpoint.stateOf("colorControl") as Record<string, unknown>).colorTemperatureMireds, 200);

            await assert.doesNotReject(
                h.registry.reconcile(
                    [spec(1, Role.extendedColorLight, { options: { ctMinMireds: 250, ctMaxMireds: 300 } })],
                    false,
                ),
            );

            const color = endpoint.stateOf("colorControl") as Record<string, unknown>;
            assert.equal(color.coupleColorTempToLevelMinMireds, 250);
            assert.equal(color.colorTemperatureMireds, 250, "reclamped before couple was validated against it");
        } finally {
            await h.close();
        }
    });

    it("live update: bounds already matching the live pair is a true no-op (no write, no bump)", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile(
                [spec(1, Role.extendedColorLight, { options: { ctMinMireds: 250, ctMaxMireds: 300 } })],
                false,
            );
            const endpoint = only(h);
            const startVersion = childVersion(endpoint);

            await h.registry.reconcile(
                [spec(1, Role.extendedColorLight, { options: { ctMinMireds: 250, ctMaxMireds: 300 } })],
                false,
            );

            assert.equal(childVersion(endpoint), startVersion, "identical bounds must not bump ConfigurationVersion");
        } finally {
            await h.close();
        }
    });

    it("live update: absent bounds leave the live pair untouched (never resets to generic)", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile(
                [spec(1, Role.extendedColorLight, { options: { ctMinMireds: 250, ctMaxMireds: 300 } })],
                false,
            );
            const endpoint = only(h);
            const startVersion = childVersion(endpoint);

            // A later reconcile that never mentions ctMinMireds/ctMaxMireds —
            // e.g. the export dialog re-saved with the fields left blank —
            // must not silently widen the device back to 153-500.
            await h.registry.reconcile([spec(1, Role.extendedColorLight, { label: "Renamed" })], false);

            const color = endpoint.stateOf("colorControl") as Record<string, unknown>;
            assert.equal(color.colorTempPhysicalMinMireds, 250);
            assert.equal(color.colorTempPhysicalMaxMireds, 300);
            assert.equal(childVersion(endpoint), startVersion, "no bounds change means no bump");
        } finally {
            await h.close();
        }
    });

    it("live update: an unusable pair also leaves the live pair untouched, and warns once", async () => {
        const h = await harness();
        const capture = captureWarnLogs();
        try {
            await h.registry.reconcile(
                [spec(1, Role.extendedColorLight, { options: { ctMinMireds: 250, ctMaxMireds: 300 } })],
                false,
            );
            const endpoint = only(h);
            const startVersion = childVersion(endpoint);
            capture.lines.length = 0; // discard anything the first reconcile logged

            await h.registry.reconcile(
                [spec(1, Role.extendedColorLight, { options: { ctMinMireds: 500, ctMaxMireds: 300 } })], // inverted
                false,
            );

            const color = endpoint.stateOf("colorControl") as Record<string, unknown>;
            assert.equal(color.colorTempPhysicalMinMireds, 250, "must not fall back to generic on an update");
            assert.equal(color.colorTempPhysicalMaxMireds, 300);
            assert.equal(childVersion(endpoint), startVersion);
            assert.equal(capture.lines.length, 1, capture.lines.join("\n"));
        } finally {
            capture.stop();
            await h.close();
        }
    });

    it("rekey applies new bounds too — the update path rekeyOne funnels through is the SAME helper", async () => {
        // issue #246/ADR-0011 migrate: device 2 takes over device 1's
        // published identity. `rekeyOne` ends by calling the very `update()`
        // the plain-update tests above exercise, so this pins that there is
        // no second copy of the bounds logic for the rekey path to drift from.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.extendedColorLight)], false);
            const before = only(h);
            assert.equal((before.stateOf("colorControl") as Record<string, unknown>).colorTempPhysicalMinMireds, MIREDS_MIN);

            await h.registry.reconcile(
                [
                    spec(2, Role.extendedColorLight, {
                        publishedAs: "indigo-1",
                        options: { ctMinMireds: 300, ctMaxMireds: 400 },
                    }),
                ],
                false,
            );

            assert.equal(h.registry.size, 1);
            const after = only(h);
            assert.equal(after, before, "a rekey reuses the SAME Endpoint object, not a new one");
            const color = after.stateOf("colorControl") as Record<string, unknown>;
            assert.equal(color.colorTempPhysicalMinMireds, 300);
            assert.equal(color.colorTempPhysicalMaxMireds, 400);
        } finally {
            await h.close();
        }
    });

    it("a failed CT bounds update does not stop the state push, and names the device (#294 review)", async () => {
        // registry.ts#update wraps applyCtBoundsUpdate in its own try/catch:
        // bounds are advisory (ADR-0014 — "a refused attach takes every
        // export offline over one bad option" applies to a live update too),
        // and `applyStates` already clamps CT to the endpoint's LIVE bounds,
        // so continuing past a bounds-write failure is safe. Left uncaught,
        // this failure would both lose THIS device's real state push (the
        // catch never reaches it) and abort the WHOLE reconcile batch (the
        // `plan.update` loop in `reconcileNow` has no per-spec catch).
        //
        // Stubs `endpoint.set` to fail only the CT-bounds patch (identified
        // by its own `colorTempPhysicalMinMireds` key) — the same
        // shadow-the-instance seam "a failed onOff half..." above uses —
        // rather than a blanket stub, which would also take down the
        // `reachable`/state writes this test needs to prove survived.
        const h = await harness();
        try {
            await h.registry.reconcile(
                [spec(1, Role.extendedColorLight, { states: { colorTempMireds: 200 } })],
                false,
            );
            const endpoint = only(h);
            const startLogCount = h.logs.length; // discard whatever the first reconcile logged
            const endpointWithSet = endpoint as unknown as { set: (...args: unknown[]) => Promise<unknown> };
            const originalSet = endpointWithSet.set;
            endpointWithSet.set = function (...args: unknown[]) {
                const patch = args[0] as Record<string, unknown>;
                const color = patch["colorControl"] as Record<string, unknown> | undefined;
                if (color?.["colorTempPhysicalMinMireds"] !== undefined) {
                    return Promise.reject(new Error("boom"));
                }
                return originalSet.apply(endpoint, args);
            };
            try {
                await assert.doesNotReject(
                    h.registry.reconcile(
                        [
                            spec(1, Role.extendedColorLight, {
                                options: { ctMinMireds: 250, ctMaxMireds: 300 },
                                states: { level: 80 },
                            }),
                        ],
                        false,
                    ),
                );
            } finally {
                endpointWithSet.set = originalSet;
            }
            const level = (endpoint.stateOf("levelControl") as Record<string, unknown>).currentLevel;
            assert.equal(
                level,
                percentToCurrentLevel(80),
                "the state push must still have applied despite the bounds-write failure",
            );
            const newLogs = h.logs.slice(startLogCount);
            const boundsFailure = newLogs.filter(line => line.includes("CT bounds update failed"));
            assert.equal(boundsFailure.length, 1, newLogs.join("\n"));
            assert.match(boundsFailure[0]!, /\b1\b/, "the log line must name the failing device id");
            assert.match(boundsFailure[0]!, /boom/, "the log line must carry the underlying error");
        } finally {
            await h.close();
        }
    });

    it("set_state: a colorTempMireds write clamps to the endpoint's LIVE bounds, not the generic 153-500", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile(
                [spec(1, Role.extendedColorLight, { options: { ctMinMireds: 300, ctMaxMireds: 400 } })],
                false,
            );
            const endpoint = only(h);

            // 150 is inside the generic band (would clamp to itself under
            // clampMireds alone) but below the live floor.
            await h.registry.setState(1, { colorTempMireds: 150 });
            assert.equal((endpoint.stateOf("colorControl") as Record<string, unknown>).colorTemperatureMireds, 300);

            // 450 is inside the generic band but above the live ceiling.
            await h.registry.setState(1, { colorTempMireds: 450 });
            assert.equal((endpoint.stateOf("colorControl") as Record<string, unknown>).colorTemperatureMireds, 400);

            // A value already within the live bounds passes through exactly.
            await h.registry.setState(1, { colorTempMireds: 350 });
            assert.equal((endpoint.stateOf("colorControl") as Record<string, unknown>).colorTemperatureMireds, 350);
        } finally {
            await h.close();
        }
    });

    it("upsert_endpoint (§3.2) also runs the bounds update, not just reconcile (§3.1)", async () => {
        // `upsert`'s plain-update branch calls the same `update()` a
        // reconcile does — this pins that entry point too, since it is the
        // one `set_state`-adjacent RPC a client can call standalone.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.colorTemperatureLight)], false);
            const endpoint = only(h);
            await h.registry.upsert(spec(1, Role.colorTemperatureLight, { options: { ctMinMireds: 260, ctMaxMireds: 280 } }));
            const color = endpoint.stateOf("colorControl") as Record<string, unknown>;
            assert.equal(color.colorTempPhysicalMinMireds, 260);
            assert.equal(color.colorTempPhysicalMaxMireds, 280);
        } finally {
            await h.close();
        }
    });
});

describe("cluster composition is unchanged from stock (HR-1)", () => {
    /**
     * Per converting role: build the Indigo endpoint via the ordinary
     * registry path, then build a bare STOCK endpoint — same `.with()`
     * feature set, no `Indigo*Server` overrides — seeded with the Indigo
     * endpoint's own already-valid state (sidesteps re-deriving matter.js's
     * mandatory-conformance seed values by hand, and can never disagree with
     * what {@link createEndpoint} actually produces). Then diff the two on
     * exactly what a controller can see: `attributeList`/
     * `acceptedCommandList`/`featureMap` per behaviour, and the descriptor's
     * `serverList`/`deviceTypeList`. Equal here is HR-1 made a test: nothing
     * about a converting role's `.with()` feature composition changed, only
     * its command HANDLING did — no accessory recreation, no migration.
     */
    const CASES: [string, RoleValue, () => EndpointType, string[]][] = [
        [
            "dimmableLight",
            Role.dimmableLight,
            () => DimmableLightDevice.with(BridgedDeviceBasicInformationServer),
            ["onOff", "levelControl"],
        ],
        [
            "colorTemperatureLight",
            Role.colorTemperatureLight,
            () => ColorTemperatureLightDevice.with(BridgedDeviceBasicInformationServer),
            ["onOff", "levelControl", "colorControl"],
        ],
        [
            "extendedColorLight",
            Role.extendedColorLight,
            // The baseline used to be the SAME expression as production
            // (self-referential — it could never catch production drifting
            // from stock). It is rebuilt from a genuinely bare stock
            // ColorControlServer, `.alter()`-ed identically to
            // IndigoColorControlServer's own composition, so the fence's
            // real claim holds: the Indigo* override class is
            // composition-neutral against an EQUIVALENTLY-CONFIGURED stock
            // server, not against a copy of itself. The `HueSaturation`
            // deviation from bare stock is deliberate and already documented
            // at IndigoColorControlServer's own class doc.
            () =>
                ExtendedColorLightDevice.with(
                    BridgedDeviceBasicInformationServer,
                    ColorControlServer.with("HueSaturation", "Xy", "ColorTemperature").alter({
                        attributes: { remainingTime: { optional: false } },
                    }),
                ),
            ["onOff", "levelControl", "colorControl"],
        ],
    ];

    for (const [label, role, stockDeviceType, behaviors] of CASES) {
        it(`${label}: attributeList/acceptedCommandList/featureMap and serverList/deviceTypeList match stock`, async () => {
            const h = await harness();
            try {
                await h.registry.reconcile([spec(1, role)], false);
                const indigo = only(h);

                const initial: Record<string, unknown> = {
                    bridgedDeviceBasicInformation: {
                        ...(indigo.stateOf("bridgedDeviceBasicInformation") as Record<string, unknown>),
                        uniqueId: "stock-twin-unique-id",
                        serialNumber: "stock-twin-serial",
                    },
                };
                for (const behavior of behaviors) {
                    initial[behavior] = { ...(indigo.stateOf(behavior) as Record<string, unknown>) };
                }
                const stock = new Endpoint(stockDeviceType() as never, { id: "stock-twin", ...initial } as never);
                await h.aggregator.add(stock);

                for (const behavior of behaviors) {
                    const indigoState = indigo.stateOf(behavior) as {
                        attributeList: number[];
                        acceptedCommandList: number[];
                    };
                    const stockState = stock.stateOf(behavior) as {
                        attributeList: number[];
                        acceptedCommandList: number[];
                    };
                    assert.deepEqual(
                        [...indigoState.attributeList].sort(),
                        [...stockState.attributeList].sort(),
                        `${label}.${behavior}: attributeList differs from stock`,
                    );
                    assert.deepEqual(
                        [...indigoState.acceptedCommandList].sort(),
                        [...stockState.acceptedCommandList].sort(),
                        `${label}.${behavior}: acceptedCommandList differs from stock`,
                    );
                    assert.deepEqual(
                        indigo.featuresOf(behavior),
                        stock.featuresOf(behavior),
                        `${label}.${behavior}: featureMap differs from stock`,
                    );
                }

                const indigoDescriptor = indigo.stateOf("descriptor") as {
                    serverList: unknown[];
                    deviceTypeList: unknown;
                };
                const stockDescriptor = stock.stateOf("descriptor") as {
                    serverList: unknown[];
                    deviceTypeList: unknown;
                };
                assert.deepEqual(
                    [...indigoDescriptor.serverList].map(Number).sort(),
                    [...stockDescriptor.serverList].map(Number).sort(),
                    `${label}: descriptor.serverList differs from stock`,
                );
                assert.deepEqual(
                    indigoDescriptor.deviceTypeList,
                    stockDescriptor.deviceTypeList,
                    `${label}: descriptor.deviceTypeList differs from stock`,
                );
            } finally {
                await h.close();
            }
        });
    }
});

describe("window covering commands (§4.2, E4)", () => {
    it("maps every movement command to a §4.2 position, inverted", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(6, Role.windowCovering, { states: { position: 100 } })], false);
            const endpoint = only(h);

            // 3000 percent100ths is 30 % CLOSED, i.e. §4.2 position 70.
            await endpoint.act(agent =>
                agent.get(PositionAwareCovering).goToLiftPercentage({ liftPercent100thsValue: 3000 }),
            );
            await endpoint.act(agent => agent.get(PositionAwareCovering).downOrClose());
            await endpoint.act(agent => agent.get(PositionAwareCovering).upOrOpen());

            assert.deepEqual(h.commands, [
                { indigoDeviceId: 6, command: "goToPosition", args: { position: 70 } },
                { indigoDeviceId: 6, command: "goToPosition", args: { position: 0 } },
                { indigoDeviceId: 6, command: "goToPosition", args: { position: 100 } },
            ]);
        } finally {
            await h.close();
        }
    });

    it("reports a stop, and settles the ecosystem's in-motion rendering", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(6, Role.windowCovering, { states: { position: 100 } })], false);
            const endpoint = only(h);
            await endpoint.act(agent =>
                agent.get(PositionAwareCovering).goToLiftPercentage({ liftPercent100thsValue: 5000 }),
            );
            h.commands.length = 0;

            await endpoint.act(agent => agent.get(PositionAwareCovering).stopMotion());
            assert.deepEqual(h.commands, [{ indigoDeviceId: 6, command: "stopMotion", args: {} }]);
            // super.handleStopMovement() settles target onto current, so the
            // accessory stops animating. It is a statement about the request,
            // not a claim about where the blind ended up.
            const state = endpoint.stateOf("windowCovering") as Record<string, number>;
            assert.equal(state.targetPositionLiftPercent100ths, state.currentPositionLiftPercent100ths);
        } finally {
            await h.close();
        }
    });

    it("does not move the position itself — matter.js's instant snap is overridden", async () => {
        // PRD §5.2: "Must implement handleMovement() — matter.js's default snaps
        // to target instantly". A bridge that snapped would tell every ecosystem
        // the blind had arrived before Indigo had even been asked.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(6, Role.windowCovering, { states: { position: 100 } })], false);
            const endpoint = only(h);
            await endpoint.act(agent =>
                agent.get(PositionAwareCovering).goToLiftPercentage({ liftPercent100thsValue: 8000 }),
            );
            assert.equal(
                (endpoint.stateOf("windowCovering") as Record<string, unknown>).currentPositionLiftPercent100ths,
                0,
                "the covering snapped to target without Indigo",
            );

            // Indigo reports the blind arrived; only now does the position move.
            await h.registry.setState(6, { position: 20 });
            assert.equal(
                (endpoint.stateOf("windowCovering") as Record<string, unknown>).currentPositionLiftPercent100ths,
                8000,
            );
        } finally {
            await h.close();
        }
    });

    it("does not echo its own position push back as a goToPosition", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(6, Role.windowCovering)], false);
            await h.registry.setState(6, { position: 40 });
            await h.registry.setState(6, { position: 0 });
            assert.deepEqual(h.commands, []);
        } finally {
            await h.close();
        }
    });
});

// ---------------------------------------------------------------------------
// Issue #380: a smoke/CO alarm needs a PowerSource even with no battery
// ---------------------------------------------------------------------------

const ALARM_ROLES = [Role.smokeAlarm, Role.coAlarm] as const;

/**
 * matter.js 0.18's own device-type verdict on one endpoint, narrowed to the
 * Power Source requirement. The Smoke CO Alarm device type lists Power Source
 * (0x0011) as a MANDATORY component device type with `min 1`; the wording
 * "PowerSource requires min 1 endpoint" is a DEVICE-TYPE composition rule, met
 * when the endpoint itself lists device type 0x0011 (Power Source is a Utility
 * device type), which adding a PowerSource cluster does.
 */
function powerSourceViolations(h: Harness, endpoint: Endpoint): string[] {
    const service = h.node.env.get(DeviceTypeConformanceService);
    // `validate` judges afresh; `violationsOf` would only echo what the
    // add-time pass happened to record.
    return [...service.validate(endpoint, { refuse: false }).values()]
        .flat()
        .map(violation => `${violation.requirement}: ${violation.detail}`)
        .filter(text => /PowerSource|Power Source/i.test(text));
}

describe("smoke/CO alarm without a battery carries a wired PowerSource (issue #380)", () => {
    for (const role of ALARM_ROLES) {
        it(`${role}: no battery -> PowerSource cluster, device type 0x0011, and no conformance violation`, async () => {
            const h = await harness();
            try {
                await h.registry.reconcile([spec(1, role, { battery: false })], false);
                const endpoint = only(h);
                const descriptor = descriptorOf(endpoint);
                assert.ok(descriptor.serverList.map(Number).includes(47), "PowerSource (47) missing from serverList");
                assert.ok(
                    descriptor.deviceTypeList.some(dt => Number(dt.deviceType) === 17),
                    "device type 0x0011 missing from deviceTypeList",
                );
                assert.deepEqual(powerSourceViolations(h, endpoint), []);
            } finally {
                await h.close();
            }
        });

        it(`${role}: the wired PowerSource is mains, active, and not a battery`, async () => {
            const h = await harness();
            try {
                await h.registry.reconcile([spec(1, role, { battery: false })], false);
                const endpoint = only(h);
                const power = endpoint.stateOf("powerSource") as Record<string, unknown> & { attributeList: unknown[] };
                assert.equal(power.status, 1, "status must be Active: this IS the supply");
                assert.deepEqual(
                    (power.endpointList as unknown[]).map(Number),
                    [Number(endpoint.number)],
                    "an empty endpointList would claim this alarm powers the ENTIRE bridge",
                );
                assert.equal(power.wiredCurrentType, 0, "AC");
                assert.equal(power.order, 0);
                assert.equal(power.description, "Mains power");
                const attributes = power.attributeList.map(Number);
                // Mandatory for the Wired feature: Status 0, Order 1, Description 2, WiredCurrentType 5,
                // plus EndpointList 0x1F which every PowerSource carries.
                for (const id of [0, 1, 2, 5, 0x1f]) {
                    assert.ok(attributes.includes(id), `attribute ${id} missing from ${JSON.stringify(attributes)}`);
                }
                assert.ok(!attributes.includes(12), "a mains alarm must not advertise batPercentRemaining");
                assert.ok(!attributes.includes(14), "a mains alarm must not advertise batChargeLevel");
            } finally {
                await h.close();
            }
        });
    }

    it("the control: matter.js DID flag an alarm of either role built with no PowerSource at all", async () => {
        // Pins the premise. If a matter.js upgrade stops flagging this,
        // `powerSourceViolations() == []` above would pass vacuously.
        const h = await harness();
        try {
            for (const feature of ["SmokeAlarm", "CoAlarm"] as const) {
                const bare = new Endpoint(
                    SmokeCoAlarmDevice.with(BridgedDeviceBasicInformationServer, SmokeCoAlarmServer.with(feature)),
                    { id: `bare-${feature}`, bridgedDeviceBasicInformation: { reachable: true } } as never,
                );
                await h.aggregator.add(bare);
                assert.ok(powerSourceViolations(h, bare).length >= 1, `${feature} was not flagged`);
            }
        } finally {
            await h.close();
        }
    });

    for (const role of ALARM_ROLES) {
        for (const battery of [false, true]) {
            it(`${role} ${battery ? "with" : "without"} a battery: matter.js finds NO violation of any kind`, async () => {
                const h = await harness();
                try {
                    await h.registry.reconcile([spec(1, role, { battery })], false);
                    const endpoint = only(h);
                    const all = [...h.node.env.get(DeviceTypeConformanceService).validate(endpoint, { refuse: false }).values()]
                        .flat()
                        .map(violation => `${violation.requirement}: ${violation.detail}`);
                    assert.deepEqual(all, []);
                } finally {
                    await h.close();
                }
            });
        }
    }

    it("a failing endpointList write is logged and the alarm stays live, on create AND restore (not a failed endpoint)", async () => {
        const realSet = Endpoint.prototype.set;
        const failing = mock.method(Endpoint.prototype, "set", function (this: Endpoint, ...args: unknown[]) {
            const patch = args[0] as { powerSource?: { endpointList?: unknown } } | undefined;
            if (patch?.powerSource?.endpointList !== undefined) {
                return Promise.reject(new Error("injected endpointList failure"));
            }
            return (realSet as (...a: unknown[]) => Promise<unknown>).apply(this, args);
        });
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.smokeAlarm, { battery: false })], false);
            assert.equal(h.registry.size, 1, "the created alarm must stay live");
            await h.registry.restore([spec(2, Role.coAlarm, { battery: false, reachable: false })]);
            assert.equal(h.registry.size, 2, "the restored alarm must stay live");
            assert.deepEqual(h.registry.failedEndpoints(), [], "a cosmetic attribute is not a failed endpoint");
            const lines = h.logs.filter(line => /endpointList left empty: the source reads as powering the whole node/.test(line));
            assert.equal(lines.length, 2, h.logs.join("\n"));
            assert.ok(lines[0]!.includes("endpoint 1 ") && lines[1]!.includes("endpoint 2 "), "each names its device id");
        } finally {
            failing.mock.restore();
            await h.close();
        }
    });

    it("an attach (reconcile) that adds a battery to a wired alarm recreates it as a battery alarm, number kept", async () => {
        // The reconcile twin of the upsert test below: `planReconcile`'s battery-gain rule, for alarms.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.coAlarm, { battery: false })], false);
            const number = Number(only(h).number);
            const logsBefore = h.logs.length;
            await h.registry.reconcile([spec(1, Role.coAlarm, { battery: true })], false);
            assert.equal(Number(only(h).number), number);
            assert.ok(h.logs.slice(logsBefore).some(line => /Recreating/.test(line)), "a battery gain must recreate");
            const power = only(h).stateOf("powerSource") as Record<string, unknown> & { attributeList: unknown[] };
            assert.equal(power.description, "Battery power");
            assert.ok(!power.attributeList.map(Number).includes(5), "no wiredCurrentType once it has a battery");
            assert.deepEqual(powerSourceViolations(h, only(h)), []);
        } finally {
            await h.close();
        }
    });

    it("an alarm with a battery that later reports none stays a battery alarm: no wired source, no recreate", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.smokeAlarm, { battery: true })], false);
            const number = Number(only(h).number);
            const logsBefore = h.logs.length;
            for (const apply of [
                () => h.registry.reconcile([spec(1, Role.smokeAlarm, { battery: false })], false),
                () => h.registry.upsert(spec(1, Role.smokeAlarm, { battery: false })),
            ]) {
                await apply();
                assert.equal(Number(only(h).number), number);
                const power = only(h).stateOf("powerSource") as Record<string, unknown> & { attributeList: unknown[] };
                assert.equal(power.description, "Battery power");
                assert.ok(!power.attributeList.map(Number).includes(5), "a battery loss must not add the wired source");
                assert.deepEqual(powerSourceViolations(h, only(h)), []);
            }
            assert.ok(!h.logs.slice(logsBefore).some(line => /Recreating/.test(line)), "a battery LOSS never recreates");
        } finally {
            await h.close();
        }
    });

    it("a smoke alarm WITH a battery keeps its battery PowerSource, unchanged, and is conformant", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.smokeAlarm, { battery: true, states: { batteryLevel: 48 } })], false);
            const endpoint = only(h);
            const power = endpoint.stateOf("powerSource") as Record<string, unknown> & { attributeList: unknown[] };
            assert.equal(power.batPercentRemaining, 96);
            assert.equal(power.description, "Battery power");
            assert.ok(power.attributeList.map(Number).includes(12));
            assert.ok(!power.attributeList.map(Number).includes(5), "no wiredCurrentType alongside a battery");
            assert.deepEqual(powerSourceViolations(h, endpoint), []);
        } finally {
            await h.close();
        }
    });

    it("a mains alarm still refuses batteryLevel: wired is not a battery", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.smokeAlarm, { battery: false })], false);
            await rejects(() => h.registry.setState(1, { batteryLevel: 50 }), ErrorCode.malformedArgs);
        } finally {
            await h.close();
        }
    });

    it("the restart path builds the same wired shape (restore of an entry saved with no battery)", async () => {
        // An alarm exported by 0.19.0 is in the endpoint map as role smokeAlarm,
        // battery absent. The boot-time restore builds it from that entry alone,
        // so the wired PowerSource has to come from the ROLE, not from a flag the
        // old entry never had.
        const h = await harness();
        try {
            await h.registry.restore([spec(1, Role.coAlarm, { battery: false, reachable: false })]);
            const endpoint = only(h);
            assert.ok(descriptorOf(endpoint).serverList.map(Number).includes(47));
            assert.deepEqual(powerSourceViolations(h, endpoint), []);
            // ...and the very next attach with the same spec is an ordinary update: no recreate.
            assert.equal(h.registry.liveComposition().get(uniqueIdFor(1))?.battery, false);
        } finally {
            await h.close();
        }
    });

    it("an attach over a restored mains alarm is an update, not a remove-and-re-add", async () => {
        const h = await harness();
        try {
            await h.registry.restore([spec(1, Role.smokeAlarm, { battery: false, reachable: false })]);
            const before = Number(only(h).number);
            const logsBefore = h.logs.length;
            await h.registry.reconcile([spec(1, Role.smokeAlarm, { battery: false })], false);
            assert.equal(Number(only(h).number), before);
            assert.ok(
                !h.logs.slice(logsBefore).some(line => /Recreating/.test(line)),
                `unexpected recreate: ${h.logs.slice(logsBefore).join(" | ")}`,
            );
        } finally {
            await h.close();
        }
    });

    it("a wired alarm that later reports a battery is recreated as a battery alarm, keeping its number", async () => {
        const h = await harness();
        try {
            const created = await h.registry.upsert(spec(1, Role.smokeAlarm, { battery: false }));
            const upserted = await h.registry.upsert(spec(1, Role.smokeAlarm, { battery: true }));
            assert.equal(upserted.endpointNumber, created.endpointNumber);
            const power = only(h).stateOf("powerSource") as Record<string, unknown>;
            assert.equal(power.description, "Battery power");
            assert.deepEqual(powerSourceViolations(h, only(h)), []);
        } finally {
            await h.close();
        }
    });

    it("every OTHER role without a battery still has no PowerSource (the fix is smoke/CO only)", async () => {
        const h = await harness();
        try {
            const others = SUPPORTED_ROLES.filter(r => !(ALARM_ROLES as readonly string[]).includes(r));
            const specs = others.map((role, index) => spec(index + 1, role, { battery: false }));
            await h.registry.reconcile(specs, false);
            const parts = [...h.aggregator.parts];
            assert.equal(parts.length, others.length);
            for (const endpoint of parts) {
                assert.ok(
                    !descriptorOf(endpoint).serverList.map(Number).includes(47),
                    `${endpoint.id} gained a PowerSource it never had`,
                );
                assert.deepEqual(powerSourceViolations(h, endpoint), [], `${endpoint.id}`);
            }
        } finally {
            await h.close();
        }
    });
});

// ---------------------------------------------------------------------------
// Issue #220: PowerSource / battery
// ---------------------------------------------------------------------------

/** The Descriptor cluster's own account of what an endpoint carries. */
function descriptorOf(endpoint: Endpoint): { deviceTypeList: Array<{ deviceType: unknown }>; serverList: unknown[] } {
    return endpoint.stateOf("descriptor") as {
        deviceTypeList: Array<{ deviceType: unknown }>;
        serverList: unknown[];
    };
}

describe("PowerSource / battery (issue #220)", () => {
    it("adds PowerSource (cluster 47) and device type 0x0011 to every role when battery: true", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile(
                [
                    spec(1, Role.contactSensor, { battery: true }),
                    spec(2, Role.onOffLight, { battery: true }),
                    spec(3, Role.thermostat, { battery: true, states: { systemMode: "off" } }),
                ],
                false,
            );
            for (const id of [1, 2, 3]) {
                const endpoint = [...h.aggregator.parts].find(part => part.id === endpointIdFor(id));
                assert.ok(endpoint !== undefined, `device ${id} missing`);
                const descriptor = descriptorOf(endpoint);
                assert.ok(
                    descriptor.serverList.map(Number).includes(47),
                    `device ${id} serverList ${JSON.stringify(descriptor.serverList)} missing PowerSource (47)`,
                );
                assert.ok(
                    descriptor.deviceTypeList.some(dt => Number(dt.deviceType) === 17),
                    `device ${id} deviceTypeList missing PowerSource device type (17/0x0011)`,
                );
                assert.equal(Object.keys(endpoint.state).includes("powerSource"), true);
            }
        } finally {
            await h.close();
        }
    });

    it("carries no PowerSource at all when battery: false", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight, { battery: false })], false);
            const endpoint = only(h);
            const descriptor = descriptorOf(endpoint);
            assert.ok(!descriptor.serverList.map(Number).includes(47));
            assert.equal(Object.keys(endpoint.state).includes("powerSource"), false);
        } finally {
            await h.close();
        }
    });

    it("REGRESSION (measured trap, §0): seeds batPercentRemaining null even with no batteryLevel in states", async () => {
        // The whole feature ships dead without this: an endpoint built without
        // `batPercentRemaining` in its initial state never gets attribute 12
        // into `attributeList` at all, so a LATER write succeeds silently into
        // an attribute no controller can ever read.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.contactSensor, { battery: true })], false);
            const endpoint = only(h);
            const power = endpoint.stateOf("powerSource") as { batPercentRemaining: unknown; attributeList?: unknown[] };
            assert.equal(power.batPercentRemaining, null);
            // Unconditional, not an if-guard: an if-guard here would pass
            // vacuously the moment a matter.js upgrade stopped exposing
            // `attributeList` at all, which is exactly the kind of silent
            // regression this REGRESSION test exists to catch.
            assert.ok(power.attributeList !== undefined, "attributeList must exist to check for batPercentRemaining");
            assert.ok(
                power.attributeList.map(Number).includes(12),
                `attributeList ${JSON.stringify(power.attributeList)} missing batPercentRemaining (12)`,
            );
        } finally {
            await h.close();
        }
    });

    it("TRAP (measured, §0): an endpoint built WITHOUT batPercentRemaining never gets attribute 12", async () => {
        // The negative direction of the REGRESSION test above, pinned against
        // matter.js directly rather than through `createEndpoint` (which
        // always seeds `BATTERY_INITIAL`) — this is the mechanism itself, so
        // a future matter.js upgrade that changes it fails loudly here rather
        // than silently stop mattering.
        const h = await harness();
        try {
            const trap = new Endpoint(
                OnOffLightDevice.with(BridgedDeviceBasicInformationServer, PowerSourceServer.with("Battery")),
                { id: "trap-test", bridgedDeviceBasicInformation: { reachable: true } } as never,
            );
            await h.aggregator.add(trap);
            const power = trap.stateOf("powerSource") as { attributeList?: unknown[] };
            assert.ok(power.attributeList !== undefined, "attributeList must exist to check for batPercentRemaining");
            assert.ok(
                !power.attributeList.map(Number).includes(12),
                `attributeList ${JSON.stringify(power.attributeList)} unexpectedly HAS batPercentRemaining ` +
                    "without ever seeding it — the trap this test pins has changed",
            );
            // The other half of the trap: a later write still succeeds
            // silently, with no thrown error to say the attribute was never
            // declared.
            await trap.set({ powerSource: { batPercentRemaining: 48 } } as never);
            assert.equal((trap.stateOf("powerSource") as { batPercentRemaining: unknown }).batPercentRemaining, 48);
        } finally {
            await h.close();
        }
    });

    it("converts batteryLevel via set_state at the documented boundaries", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.contactSensor, { battery: true })], false);
            const endpoint = only(h);
            const read = (): unknown => (endpoint.stateOf("powerSource") as { batPercentRemaining: unknown }).batPercentRemaining;
            for (const [percent, expected] of [[1, 2], [24, 48], [77, 154], [100, 200]] as const) {
                await h.registry.setState(1, { batteryLevel: percent });
                assert.equal(read(), expected, `${percent}% should be ${expected}`);
            }
        } finally {
            await h.close();
        }
    });

    it("clamps an out-of-range batteryLevel rather than throwing", async () => {
        assert.equal(percentToBatteryRemaining(150), 200);

        // The integration claim the name makes, not only the pure conversion:
        // a live battery endpoint must accept the same out-of-range push.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight, { battery: true })], false);
            await h.registry.setState(1, { batteryLevel: 150 });
            const endpoint = only(h);
            assert.equal((endpoint.stateOf("powerSource") as Record<string, unknown>).batPercentRemaining, 200);
        } finally {
            await h.close();
        }
    });

    it("applies a batteryLevel-only set_state on a battery endpoint of every role, no refusal", async () => {
        const h = await harness();
        try {
            const roles = Object.values(Role) as RoleValue[];
            await h.registry.reconcile(
                roles.map((role, index) => spec(920_000 + index, role, { battery: true })),
                false,
            );
            for (const [index, role] of roles.entries()) {
                const id = 920_000 + index;
                await h.registry.setState(id, { batteryLevel: 55 });
                const endpoint = [...h.aggregator.parts].find(part => part.id === endpointIdFor(id));
                assert.equal(
                    (endpoint?.stateOf("powerSource") as Record<string, unknown>).batPercentRemaining,
                    110,
                    `${role} batteryLevel push`,
                );
            }
        } finally {
            await h.close();
        }
    });

    it("lands onOff AND batteryLevel from the same set_state on a battery onOffLight (no #201 regression)", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight, { battery: true })], false);
            await h.registry.setState(1, { onOff: true, batteryLevel: 48 });
            const endpoint = only(h);
            assert.equal((endpoint.stateOf("onOff") as Record<string, unknown>).onOff, true);
            assert.equal((endpoint.stateOf("powerSource") as Record<string, unknown>).batPercentRemaining, 96);
        } finally {
            await h.close();
        }
    });

    it("a failed onOff half still lets batteryLevel land via the residual set (half-apply, battery)", async () => {
        // The battery twin of the plain half-apply test in the onOff commands
        // describe block below: `applyStates` runs the onOff act and the
        // residual set (which now carries `powerSource`) as two transactions,
        // and a failure in the first must not strand the second.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight, { battery: true })], false);
            const endpoint = only(h);
            const endpointWithAct = endpoint as unknown as { act: (...args: unknown[]) => Promise<unknown> };
            const originalAct = endpointWithAct.act;
            let firstCall = true;
            endpointWithAct.act = function (...args: unknown[]) {
                if (firstCall) {
                    firstCall = false;
                    return Promise.reject(new Error("boom"));
                }
                return originalAct.apply(endpoint, args);
            };
            try {
                await assert.rejects(
                    async () => applyStates(endpoint, Role.onOffLight, { onOff: true, batteryLevel: 48 }, true, 1),
                    (error: Error) => /onOff half failed/.test(error.message),
                    "the error must name the failed half",
                );
            } finally {
                endpointWithAct.act = originalAct;
            }
            const power = (endpoint.stateOf("powerSource") as Record<string, unknown>).batPercentRemaining;
            assert.equal(power, 96, "the battery half must still have applied despite the onOff failure");
        } finally {
            await h.close();
        }
    });

    it("refuses batteryLevel on a non-battery endpoint, and writes nothing", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(123456789, Role.onOffLight, { battery: false })], false);
            const error = await rejects(
                () => h.registry.setState(123456789, { batteryLevel: 77 }),
                ErrorCode.malformedArgs,
            );
            assert.equal(
                error.message,
                "endpoint 123456789 was not created with a battery, so batteryLevel cannot be " +
                    "published; re-export the device (§4.1)",
            );
            const endpoint = only(h);
            assert.equal(Object.keys(endpoint.state).includes("powerSource"), false);
        } finally {
            await h.close();
        }
    });

    it("still refuses a key the role does not speak — the split did not widen acceptance", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight, { battery: true })], false);
            await rejects(() => h.registry.setState(1, { level: 55 }), ErrorCode.malformedArgs);
        } finally {
            await h.close();
        }
    });

    it("a consumed batteryLevel keeps a stranger key from refusing the whole push (skew tolerance)", async () => {
        // The version-skew case `applyStates`' own doc describes: a battery
        // reading this bridge understood must not be thrown away just because
        // it arrived alongside a key this build has never heard of.
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight, { battery: true })], false);
            await h.registry.setState(1, { batteryLevel: 48, bogus: 1 });
            const endpoint = only(h);
            assert.equal((endpoint.stateOf("powerSource") as Record<string, unknown>).batPercentRemaining, 96);
        } finally {
            await h.close();
        }
    });

    it("a stranger key ALONE (no consumable battery) is still refused wholesale", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight, { battery: true })], false);
            await rejects(() => h.registry.setState(1, { bogus: 1 }), ErrorCode.malformedArgs);
        } finally {
            await h.close();
        }
    });

    it("the same skew tolerance applies to createEndpoint's initial states", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile(
                [spec(1, Role.onOffLight, { battery: true, states: { batteryLevel: 48, bogus: 1 } })],
                false,
            );
            const endpoint = only(h);
            assert.equal((endpoint.stateOf("powerSource") as Record<string, unknown>).batPercentRemaining, 96);
        } finally {
            await h.close();
        }
    });

    it("upsert: a battery GAIN keeps the endpoint number, adds the cluster, and bumps ConfigurationVersion", async () => {
        const h = await harness();
        const version = (): number =>
            (h.node.state.basicInformation as { configurationVersion?: number }).configurationVersion ?? 0;
        try {
            const created = await h.registry.upsert(spec(1, Role.onOffLight, { battery: false }));
            const before = version();

            const upserted = await h.registry.upsert(spec(1, Role.onOffLight, { battery: true }));

            assert.equal(upserted.endpointNumber, created.endpointNumber, "the endpoint number must survive");
            assert.equal(version(), before + 1, "a battery gain is a configuration change");
            const endpoint = only(h);
            assert.ok(descriptorOf(endpoint).serverList.map(Number).includes(47));
        } finally {
            await h.close();
        }
    });

    it("upsert: bumps ConfigurationVersion even when the battery-gain recreate's create() fails", async () => {
        // `closeOne` succeeds (the old endpoint really is gone) but `create`
        // throws on a state key `onOffLight` cannot consume — the exact
        // half-applied shape `reconcileNow`'s own catch handles, now pinned on
        // the `upsert` path too.
        const h = await harness();
        const version = (): number =>
            (h.node.state.basicInformation as { configurationVersion?: number }).configurationVersion ?? 0;
        try {
            await h.registry.upsert(spec(1, Role.onOffLight, { battery: false }));
            const before = version();

            await rejects(
                () =>
                    h.registry.upsert(spec(1, Role.onOffLight, { battery: true, states: { level: 50 } })),
                ErrorCode.malformedArgs,
            );

            assert.equal(version(), before + 1, "the set changed even though create failed, so the bump must fire");
            assert.equal(h.registry.size, 0, "the old endpoint is gone and the new one never landed");
        } finally {
            await h.close();
        }
    });

    it("upsert: a role change over a battery gain is refused as role_change (check order)", async () => {
        // Pins the check ORDERING: the role refusal must sit above the
        // battery-gain branch, or a role change riding a battery gain would
        // recreate under the new role instead of being refused outright.
        const h = await harness();
        try {
            await h.registry.upsert(spec(1, Role.onOffLight, { battery: false }));
            await rejects(
                () => h.registry.upsert(spec(1, Role.dimmableLight, { battery: true })),
                ErrorCode.roleChange,
            );
            assert.equal(h.registry.summaries()[0]?.role, Role.onOffLight, "nothing moved under a refused upsert");
        } finally {
            await h.close();
        }
    });

    it("upsert: a battery LOSS does not recreate, keeps the cluster, and does not bump", async () => {
        const h = await harness();
        const version = (): number =>
            (h.node.state.basicInformation as { configurationVersion?: number }).configurationVersion ?? 0;
        try {
            const created = await h.registry.upsert(spec(1, Role.onOffLight, { battery: true }));
            const before = version();

            const upserted = await h.registry.upsert(spec(1, Role.onOffLight, { battery: false }));

            assert.equal(upserted.endpointNumber, created.endpointNumber);
            assert.equal(version(), before, "a battery loss alone is not a configuration change");
            const endpoint = only(h);
            // §4.1: the cluster set is monotonic — a battery LOSS is "no
            // evidence right now", never a removal.
            assert.ok(descriptorOf(endpoint).serverList.map(Number).includes(47));
        } finally {
            await h.close();
        }
    });
});

describe("an attach reconcile attempts every device and reports the ones that failed (issue #379)", () => {
    type Patchable = { add: (...args: unknown[]) => Promise<unknown> };
    const version = (h: Harness): number =>
        (h.node.state.basicInformation as { configurationVersion?: number }).configurationVersion ?? 0;
    const treeIds = (h: Harness): string[] => [...h.aggregator.parts].map(part => part.id).sort();
    const idsOf = (...ids: number[]): string[] => ids.map(endpointIdFor).sort();
    const numbers = (h: Harness): Record<number, number> =>
        Object.fromEntries(h.registry.summaries().map(s => [s.indigoDeviceId, s.endpointNumber]));
    const summary = (h: Harness): [number, string, boolean][] =>
        h.registry.failedEndpoints().map(f => [f.indigoDeviceId, f.stage, f.live]);
    const detail = (h: Harness): [string, number, string, boolean][] =>
        h.registry.failedEndpoints().map(f => [f.publishedAs, f.indigoDeviceId, f.stage, f.live]);
    const labelOf = (h: Harness, id: number): string | undefined =>
        (
            [...h.aggregator.parts]
                .find(part => part.id === endpointIdFor(id))
                ?.stateOf("bridgedDeviceBasicInformation") as { nodeLabel?: string } | undefined
        )?.nodeLabel;

    /** Make `aggregator.add` throw for one device id until the returned function is called. */
    function failAdd(h: Harness, id: number): () => void {
        const aggregator = h.aggregator as unknown as Patchable;
        const real = aggregator.add.bind(h.aggregator);
        aggregator.add = (...args: unknown[]): Promise<unknown> => {
            if ((args[0] as Endpoint).id === endpointIdFor(id)) {
                return Promise.reject(new Error("matter.js refused to add the endpoint"));
            }
            return real(...args);
        };
        return () => {
            aggregator.add = real;
        };
    }

    /** Make `Endpoint.prototype.set` reject writes touching `cluster` on one endpoint id. */
    function failSet(endpointId: string, cluster: string, message: string): () => void {
        const proto = Endpoint.prototype as unknown as { set: (...args: unknown[]) => Promise<void> };
        const original = proto.set;
        proto.set = function (this: Endpoint, ...args: unknown[]): Promise<void> {
            const values = args[0] as Record<string, unknown> | undefined;
            if (this.id === endpointId && values?.[cluster] !== undefined) {
                return Promise.reject(new Error(message));
            }
            return original.apply(this, args);
        };
        return () => {
            proto.set = original;
        };
    }

    it("1. an add that throws for device 2 of 3 resolves, names only 2, and a retry creates it without moving the others", async () => {
        const h = await harness();
        try {
            const start = version(h);
            const unpatch = failAdd(h, 2);
            await h.registry.reconcile([1, 2, 3].map(id => spec(id, Role.onOffLight)), false);

            assert.deepEqual(summary(h), [[2, "create", false]]);
            assert.equal(h.registry.failedEndpoints()[0]!.code, ErrorCode.internal);
            assert.deepEqual(treeIds(h), idsOf(1, 3), "2 is absent from the Matter tree, 1 and 3 present");
            assert.deepEqual(h.registry.summaries().map(s => s.indigoDeviceId), [1, 3]);
            assert.equal(version(h), start + 1, "ConfigurationVersion moves once, whatever else failed");
            assert.ok(
                [...h.warnings.keys()].includes(`export-failed:${uniqueIdFor(2)}`) &&
                    h.warnings.get(`export-failed:${uniqueIdFor(2)}`)!.startsWith(FAILED_ENDPOINT_WARNING_PREFIX),
            );
            h.recordIdentities();
            const before = numbers(h);

            // The same device on retry: closing the half-added endpoint must have freed its id.
            unpatch();
            await h.registry.reconcile([1, 2, 3].map(id => spec(id, Role.onOffLight)), false);
            assert.deepEqual(h.registry.failedEndpoints(), []);
            assert.deepEqual(treeIds(h), idsOf(1, 2, 3));
            const after = numbers(h);
            assert.equal(after[1], before[1]);
            assert.equal(after[3], before[3]);
            assert.deepEqual(
                h.map.check(
                    h.registry.identities().map(identity => ({
                        uniqueId: identity.publishedAs,
                        endpointNumber: identity.endpointNumber,
                        role: identity.role,
                        label: identity.label,
                        battery: identity.battery,
                        deviceId: identity.indigoDeviceId,
                    })),
                ),
                [],
                "no drift",
            );
            assert.equal(h.warnings.has(`export-failed:${uniqueIdFor(2)}`), false);
        } finally {
            await h.close();
        }
    });

    it("1b. an add that really adds the endpoint and THEN throws leaves nothing in the tree, and the retry succeeds", async () => {
        // Test 1 rejects before matter.js sees the endpoint, so it cannot show that closing a
        // half-added endpoint frees its `Endpoint.id`. This one lets the real `add` finish first.
        const h = await harness();
        const aggregator = h.aggregator as unknown as Patchable;
        const real = aggregator.add.bind(h.aggregator);
        try {
            aggregator.add = async (...args: unknown[]): Promise<unknown> => {
                const added = await real(...args);
                if ((args[0] as Endpoint).id === endpointIdFor(2)) {
                    throw new Error("failed after the endpoint was added");
                }
                return added;
            };
            await h.registry.reconcile([1, 2, 3].map(id => spec(id, Role.onOffLight)), false);
            assert.deepEqual(summary(h), [[2, "create", false]]);
            assert.deepEqual(treeIds(h), idsOf(1, 3), "the half-added endpoint was taken back out of the tree");

            aggregator.add = real;
            await h.registry.reconcile([1, 2, 3].map(id => spec(id, Role.onOffLight)), false);
            assert.deepEqual(h.registry.failedEndpoints(), []);
            assert.deepEqual(treeIds(h), idsOf(1, 2, 3), "its id was free for the retry");
        } finally {
            aggregator.add = real;
            await h.close();
        }
    });

    it("2. an initial-state failure is `state`, the endpoint is live and in the tree, and the others have their states", async () => {
        const h = await harness();
        const restore = failSet(uniqueIdFor(2), "levelControl", "storage refused the create-time level");
        try {
            await h.registry.reconcile(
                [1, 2, 3].map(id => spec(id, Role.dimmableLight, { states: { onOff: true, level: 40 + id } })),
                false,
            );
            restore();
            assert.deepEqual(summary(h), [[2, "state", true]]);
            assert.equal(h.registry.failedEndpoints()[0]!.code, ErrorCode.internal);
            assert.match(h.registry.failedEndpoints()[0]!.reason, new RegExp(STATE_NOT_APPLIED_PHRASE));
            assert.deepEqual(treeIds(h), idsOf(1, 2, 3));
            for (const id of [1, 3]) {
                const part = [...h.aggregator.parts].find(p => p.id === endpointIdFor(id));
                assert.equal(part!.stateOf("onOff").onOff, true);
                assert.equal(part!.stateOf("levelControl").currentLevel, Math.round(((40 + id) / 100) * 254));
            }
        } finally {
            restore();
            await h.close();
        }
    });

    it("3. an update that throws is `update`, live, and the other devices are still renamed", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([1, 2, 3].map(id => spec(id, Role.onOffLight)), false);
            const restore = failSet(endpointIdFor(2), "bridgedDeviceBasicInformation", "storage refused the rename");
            await h.registry.reconcile(
                [1, 2, 3].map(id => spec(id, Role.onOffLight, { label: `Renamed ${id}` })),
                false,
            );
            restore();
            assert.deepEqual(summary(h), [[2, "update", true]]);
            assert.equal(labelOf(h, 1), "Renamed 1");
            assert.equal(labelOf(h, 3), "Renamed 3");
            assert.deepEqual(treeIds(h), idsOf(1, 2, 3));
        } finally {
            await h.close();
        }
    });

    it("4. a recreate whose new endpoint cannot be built is `recreate`, not live, absent from the tree, and keeps its number", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([1, 2, 3].map(id => spec(id, Role.onOffLight)), false);
            h.recordIdentities();
            const before = numbers(h);
            const unpatch = failAdd(h, 2);
            // Same accessory identity, new role: the pre-#240 recreate-in-place path.
            await h.registry.reconcile(
                [spec(1, Role.onOffLight), spec(2, Role.dimmableLight), spec(3, Role.onOffLight)],
                false,
            );
            assert.deepEqual(summary(h), [[2, "recreate", false]]);
            assert.deepEqual(treeIds(h), idsOf(1, 3), "the old endpoint was closed and the new one never built");
            assert.deepEqual(h.registry.summaries().map(s => s.indigoDeviceId), [1, 3]);
            assert.equal(h.map.numberFor(uniqueIdFor(2)), before[2], "the map still holds its number");

            unpatch();
            await h.registry.reconcile(
                [spec(1, Role.onOffLight), spec(2, Role.dimmableLight), spec(3, Role.onOffLight)],
                false,
            );
            assert.deepEqual(h.registry.failedEndpoints(), []);
            assert.equal(numbers(h)[2], before[2], "the same number once it can be built");
        } finally {
            await h.close();
        }
    });

    it("4b. a recreate whose removal half fails skips the create: reported `recreate`, still live with its old role", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight), spec(2, Role.onOffLight)], false);
            const old = [...h.aggregator.parts].find(part => part.id === endpointIdFor(1))!;
            breakClose(old);
            await h.registry.reconcile([spec(1, Role.dimmableLight), spec(2, Role.onOffLight)], false);
            assert.deepEqual(summary(h), [[1, "recreate", true]]);
            const [entry] = h.registry.failedEndpoints();
            assert.equal(entry!.role, Role.dimmableLight, "the entry describes the identity the operation was about");
            assert.match(entry!.reason, /refused to close/, "and its reason names the close failure");
            assert.deepEqual(treeIds(h), idsOf(1, 2), "no duplicate endpoint id was added");
            assert.deepEqual(h.registry.summaries().map(s => s.role), [Role.onOffLight, Role.onOffLight]);
        } finally {
            await h.close();
        }
    });

    it("5. a close that throws for an un-exported device is `remove`, still in the tree, and the other creates and updates land", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([1, 2, 3].map(id => spec(id, Role.onOffLight)), false);
            const victim = [...h.aggregator.parts].find(part => part.id === endpointIdFor(1))!;
            breakClose(victim);
            await h.registry.reconcile(
                [spec(3, Role.onOffLight, { label: "Renamed 3" }), spec(4, Role.onOffLight)],
                false,
            );
            assert.deepEqual(summary(h), [[1, "remove", true]]);
            assert.deepEqual(treeIds(h), idsOf(1, 3, 4), "1 is still published, 2 is gone, 4 was created");
            assert.equal(labelOf(h, 3), "Renamed 3");
        } finally {
            await h.close();
        }
    });

    /** Make the NEXT command-watcher wiring on `endpoint` throw once (the restore after it works). */
    function failWatchOnce(endpoint: Endpoint): void {
        const real = endpoint.eventsOf.bind(endpoint);
        let armed = true;
        (endpoint as unknown as { eventsOf: unknown }).eventsOf = (...args: unknown[]) => {
            if (armed) {
                armed = false;
                throw new Error("could not wire the command watcher");
            }
            return (real as (...a: unknown[]) => unknown)(...args);
        };
    }

    it("6. a rekey whose watcher wiring throws is `rekey`, restored under its old id, and a second rekey still applies", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight), spec(2, Role.onOffLight)], false);
            const first = [...h.aggregator.parts].find(part => part.id === endpointIdFor(1))!;
            failWatchOnce(first);
            await h.registry.reconcile(
                [
                    spec(101, Role.onOffLight, { publishedAs: uniqueIdFor(1) }),
                    spec(102, Role.onOffLight, { publishedAs: uniqueIdFor(2) }),
                ],
                false,
            );
            // `live` is per IDENTITY: it is back under device 1 and still published.
            assert.deepEqual(detail(h), [[uniqueIdFor(1), 101, "rekey", true]]);
            assert.deepEqual(
                h.registry.summaries().map(s => [s.indigoDeviceId, s.publishedAs]),
                [
                    [1, uniqueIdFor(1)],
                    [102, uniqueIdFor(2)],
                ],
                "restored under the old id; the second rekey applied",
            );
            assert.deepEqual(treeIds(h), idsOf(1, 2));
            await h.registry.setState(1, { onOff: true });
            h.commands.length = 0;
            await first.act(agent => agent.get(OnOffLighting).off());
            await first.act(agent => agent.get(OnOffLighting).on());
            assert.ok(h.commands.some(c => c.indigoDeviceId === 1), "its commands still reach the device it drove");
        } finally {
            await h.close();
        }
    });

    it("6b. a rekey whose trailing update fails is `update`, live under the NEW id", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight)], false);
            const restore = failSet(endpointIdFor(1), "bridgedDeviceBasicInformation", "storage refused the rename");
            await h.registry.reconcile(
                [spec(101, Role.onOffLight, { publishedAs: uniqueIdFor(1), label: "Moved" })],
                false,
            );
            restore();
            assert.deepEqual(summary(h), [[101, "update", true]]);
            assert.deepEqual(h.registry.summaries().map(s => s.indigoDeviceId), [101], "the rekey stands");
            assert.deepEqual(treeIds(h), idsOf(1), "and nothing was added or removed in the tree");
        } finally {
            await h.close();
        }
    });

    it("7. checks made before any mutation still fail the whole attach and change nothing", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([1, 2, 3].map(id => spec(id, Role.onOffLight)), false);
            const start = version(h);
            // An unsupported role anywhere in the set: refused before 1's update is attempted.
            await rejects(
                () =>
                    h.registry.reconcile(
                        [spec(1, Role.onOffLight, { label: "New name" }), spec(4, "notARole" as RoleValue)],
                        false,
                    ),
                ErrorCode.internal,
            );
            // The mass-removal guard: an empty desired set without replace_all.
            await rejects(() => h.registry.reconcile([], false), ErrorCode.massRemovalRefused);
            assert.deepEqual(h.registry.summaries().map(s => s.indigoDeviceId), [1, 2, 3]);
            assert.equal(labelOf(h, 1), "Device 1");
            assert.equal(version(h), start);
            assert.deepEqual(h.registry.failedEndpoints(), []);
        } finally {
            await h.close();
        }
    });

    it("8. the failure list is current: a later reconcile without the device drops it; upsert sets and clears; remove clears", async () => {
        const h = await harness();
        try {
            let unpatch = failAdd(h, 2);
            await h.registry.reconcile([1, 2].map(id => spec(id, Role.onOffLight)), false);
            assert.deepEqual(summary(h), [[2, "create", false]]);
            unpatch();

            // A reconcile that no longer asks for the device drops its entry (and its warning).
            await h.registry.reconcile([spec(1, Role.onOffLight)], false);
            assert.deepEqual(h.registry.failedEndpoints(), []);
            assert.equal(h.warnings.has(`export-failed:${uniqueIdFor(2)}`), false);

            // A failed upsert sets it, a successful one clears it.
            unpatch = failAdd(h, 5);
            await assert.rejects(() => h.registry.upsert(spec(5, Role.onOffLight)), /refused to add/);
            assert.deepEqual(summary(h), [[5, "create", false]]);
            assert.ok(h.warnings.has(`export-failed:${uniqueIdFor(5)}`));
            unpatch();
            await h.registry.upsert(spec(5, Role.onOffLight));
            assert.deepEqual(h.registry.failedEndpoints(), []);
            assert.equal(h.warnings.has(`export-failed:${uniqueIdFor(5)}`), false);

            // An upsert whose state fails keeps `internal` + the phrase, and records `state`.
            const restore = failSet(uniqueIdFor(6), "levelControl", "no level");
            const error = await rejects(
                () => h.registry.upsert(spec(6, Role.dimmableLight, { states: { onOff: true, level: 50 } })),
                ErrorCode.internal,
            );
            restore();
            assert.ok(error.message.includes(STATE_NOT_APPLIED_PHRASE), error.message);
            assert.deepEqual(summary(h), [[6, "state", true]]);

            // remove_endpoint clears it.
            await h.registry.remove(6);
            assert.deepEqual(h.registry.failedEndpoints(), []);
            assert.equal(h.warnings.has(`export-failed:${uniqueIdFor(6)}`), false);
        } finally {
            await h.close();
        }
    });

    it("9. the prefixed warning is raised on failure and withdrawn on recovery", async () => {
        const h = await harness();
        try {
            const unpatch = failAdd(h, 2);
            await h.registry.reconcile([1, 2].map(id => spec(id, Role.onOffLight)), false);
            const warning = h.warnings.get(`export-failed:${uniqueIdFor(2)}`);
            assert.ok(warning?.startsWith(FAILED_ENDPOINT_WARNING_PREFIX), String(warning));
            assert.match(warning!, /device 2 \(Device 2\)/);
            assert.equal(h.warnings.has(`export-failed:${uniqueIdFor(1)}`), false);
            unpatch();
            await h.registry.reconcile([1, 2].map(id => spec(id, Role.onOffLight)), false);
            assert.equal(h.warnings.has(`export-failed:${uniqueIdFor(2)}`), false);
        } finally {
            await h.close();
        }
    });

    it("10. when EVERY operation of a reconcile fails it is a whole-attach error, not N broken devices", async () => {
        const h = await harness();
        const aggregator = h.aggregator as unknown as Patchable;
        const real = aggregator.add.bind(h.aggregator);
        try {
            aggregator.add = () => Promise.reject(new Error("matter.js is unwell"));
            const error = await rejects(
                () => h.registry.reconcile([1, 2, 3].map(id => spec(id, Role.onOffLight)), false),
                ErrorCode.internal,
            );
            assert.match(error.message, /all 3 operations failed; first: matter\.js is unwell/);
            assert.equal(h.registry.size, 0);
            assert.deepEqual(treeIds(h), []);
        } finally {
            aggregator.add = real;
            await h.close();
        }
    });

    it("10b. ONE device failing alone is still a success with one entry", async () => {
        const h = await harness();
        try {
            failAdd(h, 1);
            await h.registry.reconcile([spec(1, Role.onOffLight)], false);
            assert.deepEqual(summary(h), [[1, "create", false]]);
            assert.equal(h.registry.size, 0);
        } finally {
            await h.close();
        }
    });

    it("10d. two state-apply failures on endpoints that WERE created still resolve: nothing is refused while devices are live", async () => {
        const h = await harness();
        const restore1 = failSet(uniqueIdFor(1), "levelControl", "no level");
        const restore2 = failSet(uniqueIdFor(2), "levelControl", "no level");
        try {
            await h.registry.reconcile(
                [1, 2].map(id => spec(id, Role.dimmableLight, { states: { onOff: true, level: 50 } })),
                false,
            );
            restore1();
            restore2();
            assert.deepEqual(summary(h), [[1, "state", true], [2, "state", true]]);
            assert.equal(h.registry.size, 2);
        } finally {
            restore1();
            restore2();
            await h.close();
        }
    });

    it("10c. an unhealthy aggregator fails the whole attach, naming the cause, even when not every operation failed", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight)], false);
            await h.aggregator.close();
            // 1 is an update and 2 and 3 are creates: not every operation need fail for the verdict.
            const error = await rejects(
                () => h.registry.reconcile([1, 2, 3].map(id => spec(id, Role.onOffLight)), false),
                ErrorCode.internal,
            );
            assert.match(error.message, /the bridge cannot take endpoints: the aggregator endpoint is gone/);
        } finally {
            await h.close();
        }
    });
});

describe("failures are per accessory identity, and a rekey never leaves an untracked endpoint (issue #379 review)", () => {
    type Patchable = { add: (...args: unknown[]) => Promise<unknown> };
    const treeIds = (h: Harness): string[] => [...h.aggregator.parts].map(part => part.id).sort();
    const idsOf = (...ids: (number | string)[]): string[] =>
        ids.map(id => (typeof id === "number" ? endpointIdFor(id) : id)).sort();
    const detail = (h: Harness): [string, number, string, boolean][] =>
        h.registry.failedEndpoints().map(f => [f.publishedAs, f.indigoDeviceId, f.stage, f.live]);
    const partOf = (h: Harness, id: string): Endpoint => [...h.aggregator.parts].find(part => part.id === id)!;
    const labelOf = (h: Harness, id: number): string | undefined =>
        (partOf(h, endpointIdFor(id))?.stateOf("bridgedDeviceBasicInformation") as { nodeLabel?: string } | undefined)
            ?.nodeLabel;

    function failAdd(h: Harness, id: number): () => void {
        const aggregator = h.aggregator as unknown as Patchable;
        const real = aggregator.add.bind(h.aggregator);
        aggregator.add = (...args: unknown[]): Promise<unknown> =>
            (args[0] as Endpoint).id === endpointIdFor(id)
                ? Promise.reject(new Error("matter.js refused to add the endpoint"))
                : real(...args);
        return () => {
            aggregator.add = real;
        };
    }

    function failSet(endpointId: string, cluster: string, message: string): () => void {
        const proto = Endpoint.prototype as unknown as { set: (...args: unknown[]) => Promise<void> };
        const original = proto.set;
        proto.set = function (this: Endpoint, ...args: unknown[]): Promise<void> {
            const values = args[0] as Record<string, unknown> | undefined;
            if (this.id === endpointId && values?.[cluster] !== undefined) {
                return Promise.reject(new Error(message));
            }
            return original.apply(this, args);
        };
        return () => {
            proto.set = original;
        };
    }

    /** Every `eventsOf` on the endpoint with this id throws until restored — i.e. the command watcher cannot be wired. */
    function failWatch(endpointId: string): () => void {
        const proto = Endpoint.prototype as unknown as { eventsOf: (...args: unknown[]) => unknown };
        const original = proto.eventsOf;
        proto.eventsOf = function (this: Endpoint, ...args: unknown[]): unknown {
            if (this.id === endpointId) {
                throw new Error("could not wire the command watcher");
            }
            return original.apply(this, args);
        };
        return () => {
            proto.eventsOf = original;
        };
    }

    it("1. a migrate whose old identity will not close: one endpoint in the tree, a `remove` for the old and a `create` for the new identity", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([5, 6].map(id => spec(id, Role.onOffLight)), false);
            breakClose(partOf(h, endpointIdFor(5)));
            const next = `${uniqueIdFor(5)}~2`;
            await h.registry.reconcile(
                [
                    spec(5, Role.onOffLight, { publishedAs: next }),
                    spec(6, Role.onOffLight, { label: "Renamed 6" }),
                    spec(7, Role.onOffLight),
                ],
                false,
            );
            assert.deepEqual(treeIds(h), idsOf(5, 6, 7), "exactly one endpoint for device 5, and it is the OLD identity");
            assert.deepEqual(
                detail(h),
                [
                    [uniqueIdFor(5), 5, "remove", true],
                    [next, 5, "create", false],
                ],
                "each entry names its own identity",
            );
            const created = h.registry.failedEndpoints().find(f => f.publishedAs === next)!;
            assert.match(created.reason, new RegExp(uniqueIdFor(5)), "the reason names the identity that blocks it");
            assert.equal(labelOf(h, 6), "Renamed 6", "the rest of the batch applied");
            assert.deepEqual(h.registry.summaries().map(s => s.publishedAs), [uniqueIdFor(5), uniqueIdFor(6), uniqueIdFor(7)]);
        } finally {
            await h.close();
        }
    });

    it("2. a rekey into a key whose removal failed: the identity stays live under its old device and both entries name their own identity", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([1, 101].map(id => spec(id, Role.onOffLight)), false);
            breakClose(partOf(h, endpointIdFor(101)));
            // Nothing but the blocked rekey and the stuck removal: both fail, yet endpoints are live,
            // so the attach resolves with the entries.
            await h.registry.reconcile([spec(101, Role.onOffLight, { publishedAs: uniqueIdFor(1) })], false);
            assert.deepEqual(
                h.registry.summaries().map(s => [s.indigoDeviceId, s.publishedAs]),
                [
                    [1, uniqueIdFor(1)],
                    [101, uniqueIdFor(101)],
                ],
                "nothing moved",
            );
            await h.registry.setState(1, { onOff: true });
            assert.deepEqual(
                detail(h),
                [
                    [uniqueIdFor(1), 101, "rekey", true],
                    [uniqueIdFor(101), 101, "remove", true],
                ].sort((a, b) => (a[0] as string).localeCompare(b[0] as string)).sort((a, b) => (a[1] as number) - (b[1] as number)),
            );
            assert.deepEqual(treeIds(h), idsOf(1, 101));
        } finally {
            await h.close();
        }
    });

    /**
     * Fail chosen command-watcher WIRINGS (1-based ordinal per endpoint id, counted from the call
     * to this function). `eventsOf` is called once per watched behaviour, so a wiring is
     * `perWiring` calls; learn it with {@link probeWiring} on a fresh endpoint first.
     */
    function failWiringOrdinals(
        plan: Record<string, number[]>,
        perWiring: number,
        onFail: () => void = () => {},
    ): () => void {
        const proto = Endpoint.prototype as unknown as { eventsOf: (...args: unknown[]) => unknown };
        const original = proto.eventsOf;
        const calls = new Map<string, number>();
        proto.eventsOf = function (this: Endpoint, ...args: unknown[]): unknown {
            const wanted = plan[this.id];
            if (wanted !== undefined) {
                const n = (calls.get(this.id) ?? 0) + 1;
                calls.set(this.id, n);
                const ordinal = Math.floor((n - 1) / perWiring) + 1;
                if (wanted.includes(ordinal)) {
                    // The throw aborts the rest of this wiring's calls: count them as made.
                    calls.set(this.id, ordinal * perWiring);
                    onFail();
                    throw new Error("could not wire the command watcher");
                }
            }
            return original.apply(this, args);
        };
        return () => {
            proto.eventsOf = original;
        };
    }

    /** How many `eventsOf` calls one command-watcher wiring of an onOffLight makes (measured on a successful rekey). */
    async function probeWiring(): Promise<number> {
        const h = await harness();
        const proto = Endpoint.prototype as unknown as { eventsOf: (...args: unknown[]) => unknown };
        const original = proto.eventsOf;
        let n = 0;
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight)], false);
            proto.eventsOf = function (this: Endpoint, ...args: unknown[]): unknown {
                n += 1;
                return original.apply(this, args);
            };
            await h.registry.reconcile([spec(2, Role.onOffLight, { publishedAs: uniqueIdFor(1) })], false);
            return n;
        } finally {
            proto.eventsOf = original;
            await h.close();
        }
    }

    /** Ecosystem turns the endpoint on: the commands that reach the plugin, by device id. */
    async function commandsFrom(h: Harness, ...ids: string[]): Promise<number[]> {
        h.commands.length = 0;
        for (const id of ids) {
            await partOf(h, id).act(agent => agent.get(OnOffLighting).on());
        }
        return h.commands.map(c => c.indigoDeviceId);
    }

    const swap = [
        spec(1, Role.onOffLight, { publishedAs: uniqueIdFor(106) }),
        spec(106, Role.onOffLight, { publishedAs: uniqueIdFor(1) }),
    ];

    it("3. a swap cycle whose second rekey cannot be wired is rolled back, not withdrawn: both identities stay with their ORIGINAL devices", async () => {
        const per = await probeWiring();
        const h = await harness();
        try {
            await h.registry.reconcile([1, 106].map(id => spec(id, Role.onOffLight)), false);
            const before = h.registry.summaries().map(s => [s.indigoDeviceId, s.publishedAs, s.endpointNumber]);
            const restore = failWiringOrdinals({ [uniqueIdFor(1)]: [1] }, per);
            await h.registry.reconcile(swap, false);
            restore();
            assert.deepEqual(h.registry.summaries().map(s => [s.indigoDeviceId, s.publishedAs, s.endpointNumber]), before);
            assert.deepEqual(treeIds(h), idsOf(1, 106), "nothing was withdrawn");
            assert.deepEqual(detail(h), [
                [uniqueIdFor(1), 106, "rekey", true],
                [uniqueIdFor(106), 1, "rekey", true],
            ].sort((a, b) => (a[1] as number) - (b[1] as number)));
            assert.match(
                h.registry.failedEndpoints().find(f => f.publishedAs === uniqueIdFor(106))!.reason,
                /rolled back to device 106/,
            );
            assert.deepEqual(await commandsFrom(h, uniqueIdFor(1), uniqueIdFor(106)), [1, 106], "each routed once, to its own device");
        } finally {
            await h.close();
        }
    });

    it("3b. a three-cycle with ONE watcher failure ends with all three identities under their original devices and nothing withdrawn", async () => {
        const per = await probeWiring();
        const h = await harness();
        try {
            await h.registry.reconcile([1, 2, 3].map(id => spec(id, Role.onOffLight)), false);
            const before = h.registry.summaries().map(s => [s.indigoDeviceId, s.publishedAs, s.endpointNumber]);
            const restore = failWiringOrdinals({ [uniqueIdFor(1)]: [1] }, per);
            await h.registry.reconcile(
                [
                    spec(2, Role.onOffLight, { publishedAs: uniqueIdFor(1) }),
                    spec(3, Role.onOffLight, { publishedAs: uniqueIdFor(2) }),
                    spec(1, Role.onOffLight, { publishedAs: uniqueIdFor(3) }),
                ],
                false,
            );
            restore();
            assert.deepEqual(h.registry.summaries().map(s => [s.indigoDeviceId, s.publishedAs, s.endpointNumber]), before);
            assert.deepEqual(treeIds(h), idsOf(1, 2, 3), "tree unchanged");
            assert.equal(h.registry.failedEndpoints().length, 3, JSON.stringify(detail(h)));
            assert.ok(h.registry.failedEndpoints().every(f => f.stage === "rekey" && f.live));
            assert.deepEqual(
                await commandsFrom(h, uniqueIdFor(1), uniqueIdFor(2), uniqueIdFor(3)),
                [1, 2, 3],
                "commands for each device routed exactly once",
            );
        } finally {
            await h.close();
        }
    });

    it("3c. if the rollback's own re-wiring fails too, the accessory is withdrawn (last resort), nothing is left untracked", async () => {
        const per = await probeWiring();
        const h = await harness();
        try {
            await h.registry.reconcile([1, 106].map(id => spec(id, Role.onOffLight)), false);
            // indigo-106 lands (wiring 1); indigo-1 then fails its wiring and needs indigo-106 rolled back, but that re-wiring (2) fails too.
            const restore = failWiringOrdinals({ [uniqueIdFor(1)]: [1], [uniqueIdFor(106)]: [2] }, per);
            await h.registry.reconcile(swap, false);
            restore();
            assert.deepEqual(treeIds(h), idsOf(106), "the withdrawn endpoint is not left in the Matter tree");
            assert.deepEqual(
                h.registry.summaries().map(s => [s.indigoDeviceId, s.publishedAs]),
                [[1, uniqueIdFor(106)]],
                "and every endpoint in the tree is tracked",
            );
            const entry = h.registry.failedEndpoints().find(f => f.publishedAs === uniqueIdFor(1))!;
            assert.deepEqual([entry.stage, entry.live], ["rekey", false]);
            assert.match(entry.reason, /withdrawn/);
            assert.deepEqual(await commandsFrom(h, uniqueIdFor(106)), [1], "the survivor is single-wired to its new device");

            // The next attach brings the withdrawn identity back under the same number.
            await h.registry.reconcile(swap, false);
            assert.deepEqual(h.registry.failedEndpoints(), []);
            assert.equal(h.registry.summaries().find(s => s.publishedAs === uniqueIdFor(1))!.indigoDeviceId, 106);
        } finally {
            await h.close();
        }
    });

    it("3d. if the withdrawal itself fails the entry says the accessory is still published and untracked", async () => {
        const per = await probeWiring();
        const h = await harness();
        try {
            await h.registry.reconcile([1, 106].map(id => spec(id, Role.onOffLight)), false);
            breakClose(partOf(h, uniqueIdFor(1)));
            const restore = failWiringOrdinals({ [uniqueIdFor(1)]: [1], [uniqueIdFor(106)]: [2] }, per);
            await h.registry.reconcile(swap, false);
            restore();
            const entry = h.registry.failedEndpoints().find(f => f.publishedAs === uniqueIdFor(1))!;
            assert.equal(entry.stage, "rekey");
            assert.equal(entry.live, true);
            assert.match(entry.reason, /still published, but the node no longer tracks it/);
            assert.ok(h.logs.some(line => line.includes("could not be put back and could not be withdrawn")));
        } finally {
            await h.close();
        }
    });

    it("3e. a chain into a blocked target withdraws nothing, whatever the order of the desired list", async () => {
        for (const order of ["forward", "reverse"] as const) {
            const h = await harness();
            try {
                await h.registry.reconcile([1, 2, 3, 5].map(id => spec(id, Role.onOffLight)), false);
                breakClose(partOf(h, uniqueIdFor(3)));
                const specs = [
                    spec(1, Role.onOffLight, { publishedAs: uniqueIdFor(2), label: "Moved 2" }),
                    spec(3, Role.onOffLight, { publishedAs: uniqueIdFor(1), label: "Moved 1" }),
                    spec(5, Role.onOffLight, { label: "Renamed 5" }),
                ];
                await h.registry.reconcile(order === "forward" ? specs : [...specs].reverse(), false);
                assert.deepEqual(treeIds(h), idsOf(1, 2, 3, 5), `${order}: nothing withdrawn`);
                assert.deepEqual(
                    h.registry.summaries().map(s => [s.indigoDeviceId, s.publishedAs]),
                    [1, 2, 3, 5].map(id => [id, uniqueIdFor(id)]),
                    `${order}: I1 stays under 1, I2 under 2`,
                );
                assert.equal(labelOf(h, 5), "Renamed 5", `${order}: the rest of the batch applied`);
                assert.deepEqual(
                    [labelOf(h, 1), labelOf(h, 2)],
                    ["Device 1", "Device 2"],
                    `${order}: a blocked rekey mutates nothing (no label written, nothing to roll back)`,
                );
                assert.deepEqual(
                    detail(h).sort(),
                    [
                        [uniqueIdFor(1), 3, "rekey", true],
                        [uniqueIdFor(2), 1, "rekey", true],
                        [uniqueIdFor(3), 3, "remove", true],
                    ].sort(),
                    `${order}: both rekeys blocked, I3's remove reported`,
                );
            } finally {
                await h.close();
            }
        }
    });

    it("3f. a whole-bridge verdict thrown inside the rekey phase leaves every endpoint in the tree tracked", async () => {
        const per = await probeWiring();
        const h = await harness();
        try {
            await h.registry.reconcile([1, 2, 3].map(id => spec(id, Role.onOffLight)), false);
            let gone = false;
            Object.defineProperty(h.aggregator.lifecycle, "isGone", { get: () => gone, configurable: true });
            const restore = failWiringOrdinals({ [uniqueIdFor(1)]: [1] }, per, () => {
                gone = true; // the aggregator reports gone at the first rekey failure
            });
            await rejects(
                () =>
                    h.registry.reconcile(
                        [
                            spec(2, Role.onOffLight, { publishedAs: uniqueIdFor(1) }),
                            spec(3, Role.onOffLight, { publishedAs: uniqueIdFor(2) }),
                            spec(1, Role.onOffLight, { publishedAs: uniqueIdFor(3) }),
                        ],
                        false,
                    ),
                ErrorCode.internal,
            );
            restore();
            assert.deepEqual(
                h.registry.summaries().map(s => [s.indigoDeviceId, s.publishedAs]),
                [1, 2, 3].map(id => [id, uniqueIdFor(id)]),
                "every endpoint in the tree is still in the live map",
            );
            assert.deepEqual(treeIds(h), idsOf(1, 2, 3));
        } finally {
            await h.close();
        }
    });

    it("4. a recreate whose driving device changed and whose close fails names that identity and stays live", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight)], false);
            breakClose(partOf(h, uniqueIdFor(1)));
            await h.registry.reconcile([spec(2, Role.dimmableLight, { publishedAs: uniqueIdFor(1) })], false);
            assert.deepEqual(detail(h), [[uniqueIdFor(1), 2, "recreate", true]]);
            assert.deepEqual(h.registry.summaries().map(s => [s.indigoDeviceId, s.role]), [[1, Role.onOffLight]]);
            assert.deepEqual(treeIds(h), idsOf(1));
        } finally {
            await h.close();
        }
    });

    it("5a. upsert: a battery-gain recreate whose close fails records `recreate`; one whose create fails records `recreate` too, not `create`", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight)], false);
            const close = breakClose(partOf(h, endpointIdFor(1)));
            await rejects(() => h.registry.upsert(spec(1, Role.onOffLight, { battery: true })), ErrorCode.internal);
            assert.deepEqual(detail(h), [[uniqueIdFor(1), 1, "recreate", true]]);
            close.restore();

            const unpatch = failAdd(h, 1);
            await assert.rejects(() => h.registry.upsert(spec(1, Role.onOffLight, { battery: true })), /refused to add/);
            unpatch();
            assert.deepEqual(detail(h), [[uniqueIdFor(1), 1, "recreate", false]]);
            await h.registry.upsert(spec(1, Role.onOffLight, { battery: true }));
            assert.deepEqual(h.registry.failedEndpoints(), []);
        } finally {
            await h.close();
        }
    });

    it("5b. upsert: an update-path failure records `update`, and a later success clears it", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight)], false);
            const restore = failSet(endpointIdFor(1), "bridgedDeviceBasicInformation", "storage refused the rename");
            await assert.rejects(() => h.registry.upsert(spec(1, Role.onOffLight, { label: "New" })), /refused the rename/);
            restore();
            assert.deepEqual(detail(h), [[uniqueIdFor(1), 1, "update", true]]);
            await h.registry.upsert(spec(1, Role.onOffLight, { label: "New" }));
            assert.deepEqual(h.registry.failedEndpoints(), []);
            assert.equal(h.warnings.has(`export-failed:${uniqueIdFor(1)}`), false);
        } finally {
            await h.close();
        }
    });

    it("5c. remove_endpoint: a failed close records `remove` and still throws; a device that is not live clears its entries", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight)], false);
            const close = breakClose(partOf(h, endpointIdFor(1)));
            await rejects(() => h.registry.remove(1), ErrorCode.internal);
            assert.deepEqual(detail(h), [[uniqueIdFor(1), 1, "remove", true]]);
            close.restore();
            assert.deepEqual(await h.registry.remove(1), { removed: true });
            assert.deepEqual(h.registry.failedEndpoints(), [], "a successful removal clears the device's entries");

            const unpatch = failAdd(h, 5);
            await h.registry.reconcile([spec(5, Role.onOffLight)], false);
            unpatch();
            assert.deepEqual(detail(h), [[uniqueIdFor(5), 5, "create", false]]);
            assert.deepEqual(await h.registry.remove(5), { removed: false });
            assert.deepEqual(h.registry.failedEndpoints(), [], "removing a device that is not live clears its failed create");
            assert.equal(h.warnings.size, 0);
        } finally {
            await h.close();
        }
    });

    it("6. a command watcher that cannot be wired during create is `create`, not live, absent from the tree, and the rest of the batch applies", async () => {
        const h = await harness();
        const restore = failWatch(endpointIdFor(2));
        try {
            await h.registry.reconcile([1, 2, 3].map(id => spec(id, Role.onOffLight)), false);
            restore();
            assert.deepEqual(detail(h), [[uniqueIdFor(2), 2, "create", false]]);
            assert.deepEqual(treeIds(h), idsOf(1, 3), "the endpoint was taken back out of the tree");
            assert.deepEqual(h.registry.summaries().map(s => s.indigoDeviceId), [1, 3]);
        } finally {
            restore();
            await h.close();
        }
    });

    it("7. a close that fails while cleaning up a failed add is reported in the reason, not swallowed", async () => {
        const h = await harness();
        const aggregator = h.aggregator as unknown as Patchable;
        const real = aggregator.add.bind(h.aggregator);
        try {
            aggregator.add = async (...args: unknown[]): Promise<unknown> => {
                const added = await real(...args);
                const endpoint = args[0] as Endpoint;
                if (endpoint.id === endpointIdFor(2)) {
                    breakClose(endpoint);
                    throw new Error("failed after the endpoint was added");
                }
                return added;
            };
            await h.registry.reconcile([1, 2, 3].map(id => spec(id, Role.onOffLight)), false);
            const [entry] = h.registry.failedEndpoints();
            assert.equal(entry!.stage, "create");
            assert.match(entry!.reason, /failed after the endpoint was added/);
            assert.match(entry!.reason, /close the half-added endpoint failed: matter\.js refused to close/);
            assert.ok(h.logs.some(line => line.startsWith("Cleanup after a failed add")), h.logs.join("\n"));
        } finally {
            aggregator.add = real;
            await h.close();
        }
    });

    it("8. a rekey whose source is not live (planner and live set disagree) fails the whole attach before mutating anything", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight), spec(5, Role.onOffLight)], false);
            const registry = h.registry as unknown as { liveComposition: () => Map<string, unknown> };
            const real = registry.liveComposition.bind(h.registry);
            // The planner is told identity indigo-1 is live under device 99, which `#live` has never heard of.
            registry.liveComposition = () => {
                const composition = real();
                composition.set(uniqueIdFor(1), { indigoDeviceId: 99, role: Role.onOffLight, battery: false });
                return composition;
            };
            const error = await rejects(
                () =>
                    h.registry.reconcile(
                        [spec(2, Role.onOffLight, { publishedAs: uniqueIdFor(1) }), spec(5, Role.onOffLight, { label: "x" })],
                        false,
                    ),
                ErrorCode.internal,
            );
            registry.liveComposition = real;
            assert.match(error.message, /under device 99/);
            assert.match(error.message, /disagree/);
            assert.deepEqual(h.registry.summaries().map(s => s.indigoDeviceId), [1, 5], "the live map is untouched");
            assert.equal(labelOf(h, 5), "Device 5", "nothing was applied");
            assert.deepEqual(h.registry.failedEndpoints(), []);
        } finally {
            await h.close();
        }
    });
});

describe("rekey chains, rollbacks and unwired accessories (issue #379 review, adversarial)", () => {
    const treeIds = (h: Harness): string[] => [...h.aggregator.parts].map(part => part.id).sort();
    const partOf = (h: Harness, id: string): Endpoint => [...h.aggregator.parts].find(part => part.id === id)!;
    const labelOfId = (h: Harness, id: string): string | undefined =>
        (partOf(h, id)?.stateOf("bridgedDeviceBasicInformation") as { nodeLabel?: string } | undefined)?.nodeLabel;
    const U = uniqueIdFor;
    const cfg = (h: Harness): number =>
        (h.node.state.basicInformation as { configurationVersion?: number }).configurationVersion ?? 0;
    const mv = (to: number, from: number, extra: Partial<EndpointSpec> = {}) =>
        spec(to, Role.onOffLight, { publishedAs: U(from), ...extra });

    function failWiringOrdinals(plan: Record<string, number[]>, perWiring: number, onFail: (id: string, ord: number) => void = () => {}): () => void {
        const proto = Endpoint.prototype as unknown as { eventsOf: (...args: unknown[]) => unknown };
        const original = proto.eventsOf;
        const calls = new Map<string, number>();
        proto.eventsOf = function (this: Endpoint, ...args: unknown[]): unknown {
            const wanted = plan[this.id];
            if (wanted !== undefined) {
                const n = (calls.get(this.id) ?? 0) + 1;
                calls.set(this.id, n);
                const ordinal = Math.floor((n - 1) / perWiring) + 1;
                if (wanted.includes(ordinal)) {
                    calls.set(this.id, ordinal * perWiring);
                    onFail(this.id, ordinal);
                    throw new Error("could not wire the command watcher");
                }
            }
            return original.apply(this, args);
        };
        return () => {
            proto.eventsOf = original;
        };
    }
    let perCache: number | undefined;
    async function probeWiring(): Promise<number> {
        if (perCache !== undefined) return perCache;
        const h = await harness();
        const proto = Endpoint.prototype as unknown as { eventsOf: (...args: unknown[]) => unknown };
        const original = proto.eventsOf;
        let n = 0;
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight)], false);
            proto.eventsOf = function (this: Endpoint, ...args: unknown[]): unknown {
                n += 1;
                return original.apply(this, args);
            };
            await h.registry.reconcile([spec(2, Role.onOffLight, { publishedAs: uniqueIdFor(1) })], false);
            perCache = n;
            return n;
        } finally {
            proto.eventsOf = original;
            await h.close();
        }
    }
    function failSet(endpointId: string, cluster: string, message: string): () => void {
        const proto = Endpoint.prototype as unknown as { set: (...args: unknown[]) => Promise<void> };
        const original = proto.set;
        proto.set = function (this: Endpoint, ...args: unknown[]): Promise<void> {
            const values = args[0] as Record<string, unknown> | undefined;
            if (this.id === endpointId && values?.[cluster] !== undefined) {
                return Promise.reject(new Error(message));
            }
            return original.apply(this, args);
        };
        return () => {
            proto.set = original;
        };
    }

    /** Invariants. `untracked`: identities expected published-but-untracked. */
    async function inv(h: Harness, desired: EndpointSpec[], tag: string, untracked: string[] = []): Promise<void> {
        const sums = h.registry.summaries();
        const tracked = sums.map(s => s.publishedAs);
        assert.equal(new Set(tracked).size, tracked.length, `${tag}: identity under two device ids ${JSON.stringify(sums)}`);
        assert.deepEqual(treeIds(h), [...tracked, ...untracked].sort(), `${tag}: tree vs live map`);
        // watcher: each tracked endpoint emits once under its filed device
        for (const s of sums) {
            h.commands.length = 0;
            await partOf(h, s.publishedAs).act(agent => agent.get(OnOffLighting).on());
            await partOf(h, s.publishedAs).act(agent => agent.get(OnOffLighting).off());
            assert.deepEqual(
                h.commands.map(c => c.indigoDeviceId),
                [s.indigoDeviceId, s.indigoDeviceId],
                `${tag}: watcher of ${s.publishedAs} filed under ${s.indigoDeviceId}`,
            );
        }
        h.commands.length = 0;
        const failures = h.registry.failedEndpoints();
        for (const f of failures) {
            const isLive = tracked.includes(f.publishedAs) || untracked.includes(f.publishedAs);
            assert.equal(f.live, isLive, `${tag}: live flag of ${f.publishedAs} ${JSON.stringify(f)}`);
        }
        for (const d of desired) {
            const at = sums.find(s => s.publishedAs === d.publishedAs);
            if (at === undefined || at.indigoDeviceId !== d.indigoDeviceId) {
                assert.ok(
                    failures.some(f => f.publishedAs === d.publishedAs),
                    `${tag}: ${d.publishedAs} wanted at ${d.indigoDeviceId}, is at ${at?.indigoDeviceId}, not reported: ${JSON.stringify(failures)}`,
                );
            }
        }
    }

    async function converge(h: Harness, desired: EndpointSpec[], numbers: Map<string, number>, tag: string): Promise<void> {
        await h.registry.reconcile(desired, false);
        assert.deepEqual(h.registry.failedEndpoints(), [], `${tag}: converge failures`);
        const sums = h.registry.summaries();
        for (const d of desired) {
            const at = sums.find(s => s.publishedAs === d.publishedAs);
            assert.equal(at?.indigoDeviceId, d.indigoDeviceId, `${tag}: converge ${d.publishedAs}`);
            const was = numbers.get(d.publishedAs);
            if (was !== undefined) assert.equal(at!.endpointNumber, was, `${tag}: number of ${d.publishedAs}`);
            assert.equal(labelOfId(h, d.publishedAs), d.label, `${tag}: label of ${d.publishedAs}`);
        }
        assert.equal(sums.length, desired.length, `${tag}: converge size`);
        await inv(h, desired, `${tag}/converged`);
    }
    const numbersOf = (h: Harness) => new Map(h.registry.summaries().map(s => [s.publishedAs, s.endpointNumber]));
    function perms<T>(xs: T[]): T[][] {
        if (xs.length <= 1) return [xs];
        return xs.flatMap((x, i) => perms([...xs.slice(0, i), ...xs.slice(i + 1)]).map(p => [x, ...p]));
    }

    it("ADV1 a chain of 3 into a blocked target beside an independent swap and a create gives the same result in several orders", async () => {
        for (const [pi, order] of perms([0, 1, 2, 3, 4, 5]).filter((_, i) => i % 120 === 0).entries()) {
            const h = await harness();
            try {
                await h.registry.reconcile([1, 2, 3, 9, 20, 21].map(id => spec(id, Role.onOffLight)), false);
                const nums = numbersOf(h);
                const br = breakClose(partOf(h, U(9)));
                const desired = [mv(2, 1), mv(3, 2), mv(9, 3), mv(21, 20), mv(20, 21), spec(4, Role.onOffLight)];
                const d = order.map(i => desired[i]!);
                const v0 = cfg(h);
                await h.registry.reconcile(d, false);
                const tag = `ADV1 p${pi}`;
                await inv(h, d, tag);
                assert.deepEqual(
                    h.registry.summaries().map(s => [s.indigoDeviceId, s.publishedAs]),
                    [[1, U(1)], [2, U(2)], [3, U(3)], [4, U(4)], [9, U(9)], [20, U(21)], [21, U(20)]],
                    tag,
                );
                assert.ok(cfg(h) > v0, `${tag}: the add of 4 bumps ConfigurationVersion`);
                br.restore();
                await converge(h, d, nums, tag);
            } finally {
                await h.close();
            }
        }
    });

    for (const failing of [1, 2, 3]) {
        for (const [pi, order] of perms([0, 1, 2]).filter((_, i) => i % 2 === 0).entries()) {
            it(`ADV2 3-cycle, wiring of I${failing} fails, order p${pi}: everything tracked, wired once, converges`, async () => {
                const per = await probeWiring();
                const h = await harness();
                try {
                    await h.registry.reconcile([1, 2, 3].map(id => spec(id, Role.onOffLight)), false);
                    const nums = numbersOf(h);
                    const desired = [mv(2, 1), mv(3, 2), mv(1, 3)];
                    const d = order.map(i => desired[i]!);
                    const v0 = cfg(h);
                    const restore = failWiringOrdinals({ [U(failing)]: [1] }, per);
                    await h.registry.reconcile(d, false);
                    restore();
                    await inv(h, d, `ADV2 I${failing} p${pi}`);
                    assert.equal(cfg(h), v0, "no add or close: no ConfigurationVersion bump");
                    await converge(h, d, nums, `ADV2 I${failing} p${pi}`);
                } finally {
                    await h.close();
                }
            });
        }
    }

    it("ADV3 two swaps and a 4-cycle with four wiring failures in one pass stay consistent and converge", async () => {
        const per = await probeWiring();
        const h = await harness();
        try {
            await h.registry.reconcile([1, 2, 3, 4, 10, 11, 12, 13].map(id => spec(id, Role.onOffLight)), false);
            const nums = numbersOf(h);
            const d = [mv(2, 1), mv(1, 2), mv(4, 3), mv(3, 4), mv(11, 10), mv(12, 11), mv(13, 12), mv(10, 13)];
            const v0 = cfg(h);
            const restore = failWiringOrdinals({ [U(2)]: [1], [U(4)]: [1], [U(11)]: [1], [U(13)]: [1] }, per);
            await h.registry.reconcile(d, false);
            restore();
            await inv(h, d, "ADV3");
            assert.equal(cfg(h), v0);
            await converge(h, d, nums, "ADV3");
        } finally {
            await h.close();
        }
    });

    it("ADV4 a 4-cycle whose last rekey fails and whose rollback fails part-way: nothing untracked, every affected identity reported", async () => {
        // A re-wiring that fails part-way into a rollback chain cannot be predicted, so I1 is rolled back
        // although I4 is then withdrawn anyway (withdrawal needs two independent wiring failures).
        const per = await probeWiring();
        const h = await harness();
        try {
            await h.registry.reconcile([1, 2, 3, 4].map(id => spec(id, Role.onOffLight)), false);
            const nums = numbersOf(h);
            const d = [mv(2, 1), mv(3, 2), mv(4, 3), mv(1, 4)];
            const restore = failWiringOrdinals({ [U(4)]: [1], [U(2)]: [2] }, per);
            await h.registry.reconcile(d, false);
            restore();
            await inv(h, d, "ADV4");
            const byId = new Map(h.registry.failedEndpoints().map(f => [f.publishedAs, f]));
            assert.equal(byId.get(U(4))?.live, false, "I4 was withdrawn");
            assert.match(byId.get(U(4))!.reason, /withdrawn/);
            assert.match(byId.get(U(1))!.reason, /rolled back/, "I1 was undone, and says why");
            await converge(h, d, nums, "ADV4");
        } finally {
            await h.close();
        }
    });

    it("ADV5 a rollback whose re-wiring AND restore both fail leaves the accessory published but unwired: reported, and the next attach re-wires it", async () => {
        const per = await probeWiring();
        const h = await harness();
        try {
            await h.registry.reconcile([1, 2, 3].map(id => spec(id, Role.onOffLight)), false);
            const d = [mv(2, 1), mv(3, 2), mv(1, 3)];
            const restore = failWiringOrdinals({ [U(3)]: [1], [U(2)]: [2, 3] }, per);
            await h.registry.reconcile(d, false);
            restore();
            const entry = h.registry.failedEndpoints().find(f => f.publishedAs === U(2));
            assert.ok(entry !== undefined, `no entry names the deaf accessory: ${JSON.stringify(h.registry.failedEndpoints())}`);
            assert.deepEqual([entry.stage, entry.live], ["rekey", true]);
            assert.match(entry.reason, /command watcher is not wired/);
            // It sits where the desired list wants it, so only a deliberate re-wire can fix it.
            await h.registry.reconcile(d, false);
            assert.deepEqual(h.registry.failedEndpoints(), [], "re-wired, so the entry is gone");
            h.commands.length = 0;
            await partOf(h, U(2)).act(agent => agent.get(OnOffLighting).on());
            await partOf(h, U(2)).act(agent => agent.get(OnOffLighting).off());
            assert.deepEqual(h.commands.map(c => [c.indigoDeviceId, (c.args as { value: boolean }).value]), [[3, true], [3, false]]);
            await inv(h, d, "ADV5 after");
        } finally {
            await h.close();
        }
    });

    it("ADV5b an unwired accessory stays reported while its watcher still cannot be wired, and upsert_endpoint re-wires it first", async () => {
        const per = await probeWiring();
        const h = await harness();
        try {
            await h.registry.reconcile([1, 2, 3].map(id => spec(id, Role.onOffLight)), false);
            const d = [mv(2, 1), mv(3, 2), mv(1, 3)];
            let restore = failWiringOrdinals({ [U(3)]: [1], [U(2)]: [2, 3] }, per);
            await h.registry.reconcile(d, false);
            restore();
            // The next attach cannot wire it either: the entry must NOT be cleared by the start-of-reconcile reset.
            restore = failWiringOrdinals({ [U(2)]: [1] }, per);
            await h.registry.reconcile(d, false);
            restore();
            assert.ok(h.registry.failedEndpoints().some(f => f.publishedAs === U(2) && /not wired/.test(f.reason)));
            // An upsert that touches it re-wires it (no injection now) and clears the entry.
            await h.registry.upsert(mv(3, 2));
            assert.equal(h.registry.failedEndpoints().some(f => f.publishedAs === U(2)), false);
            h.commands.length = 0;
            await partOf(h, U(2)).act(agent => agent.get(OnOffLighting).on());
            assert.deepEqual(h.commands.map(c => c.indigoDeviceId), [3]);
        } finally {
            await h.close();
        }
    });

    /** Leave identity I2 published, tracked under device 3 and unwired (every later wiring of it keeps failing). */
    async function deafI2(h: Harness, per: number): Promise<{ d: EndpointSpec[]; restore: () => void }> {
        await h.registry.reconcile([1, 2, 3].map(id => spec(id, Role.onOffLight)), false);
        const d = [mv(2, 1), mv(3, 2), mv(1, 3)];
        const first = failWiringOrdinals({ [U(3)]: [1], [U(2)]: [2, 3] }, per);
        await h.registry.reconcile(d, false);
        first();
        const manyOrdinals = Array.from({ length: 40 }, (_, i) => i + 1);
        return { d, restore: failWiringOrdinals({ [U(2)]: manyOrdinals }, per) };
    }
    const entryOf = (h: Harness, id: string) => h.registry.failedEndpoints().find(f => f.publishedAs === id)!;
    const afters = (reason: string): number => reason.split("(after:").length - 1;

    it("ADV5c repeated upserts and reconciles while an accessory stays unwired never chain the reason or re-raise the warning", async () => {
        const per = await probeWiring();
        const h = await harness();
        let restore = (): void => {};
        try {
            const deaf = await deafI2(h, per);
            restore = deaf.restore;
            const key = `export-failed:${U(2)}`;
            const reasons: string[] = [entryOf(h, U(2)).reason];
            const raised = (): number => h.logs.filter(line => line.startsWith(`Accessory ${U(2)} `)).length;
            const warning = h.warnings.get(key);
            const raisedBefore = raised();
            for (let i = 0; i < 3; i++) {
                await h.registry.upsert(mv(3, 2));
                reasons.push(entryOf(h, U(2)).reason);
            }
            for (let i = 0; i < 2; i++) {
                await h.registry.reconcile(deaf.d, false);
                reasons.push(entryOf(h, U(2)).reason);
            }
            assert.ok(reasons.every(r => r === reasons[0]), `the reason changed: ${JSON.stringify(reasons)}`);
            assert.ok(afters(reasons[0]!) <= 1, reasons[0]);
            assert.match(reasons[0]!, /not wired/);
            assert.equal(h.warnings.get(key), warning, "the warning text did not grow");
            assert.equal(raised(), raisedBefore, "and nothing was re-recorded when nothing changed");
        } finally {
            restore();
            await h.close();
        }
    });

    it("ADV5d an upsert whose update fails on an unwired accessory still says it is unwired", async () => {
        const per = await probeWiring();
        const h = await harness();
        let restore = (): void => {};
        let restoreSet = (): void => {};
        try {
            restore = (await deafI2(h, per)).restore;
            restoreSet = failSet(U(2), "bridgedDeviceBasicInformation", "storage refused the rename");
            await assert.rejects(() => h.registry.upsert(mv(3, 2, { label: "Renamed" })), /refused the rename/);
            const entry = entryOf(h, U(2));
            assert.deepEqual([entry.stage, entry.live], ["rekey", true]);
            assert.match(entry.reason, /not wired/);
            assert.match(entry.reason, /after: .*refused the rename/);
            assert.equal(afters(entry.reason), 1);
        } finally {
            restoreSet();
            restore();
            await h.close();
        }
    });

    it("ADV5e a remove_endpoint whose close fails and whose restore re-wire also fails says the endpoint is unwired", async () => {
        const per = await probeWiring();
        const h = await harness();
        let restore = (): void => {};
        try {
            restore = (await deafI2(h, per)).restore;
            breakClose(partOf(h, U(2)));
            await rejects(() => h.registry.remove(3), ErrorCode.internal);
            const entry = entryOf(h, U(2));
            assert.match(entry.reason, /not wired/);
            assert.match(entry.reason, /after: .*failed to close/);
            assert.equal(entry.live, true);
        } finally {
            restore();
            await h.close();
        }
    });

    it("ADV6 a landed rekey whose trailing update failed, rolled back by a later failure, converges", async () => {
        const per = await probeWiring();
        const h = await harness();
        try {
            await h.registry.reconcile([1, 106].map(id => spec(id, Role.onOffLight)), false);
            const nums = numbersOf(h);
            const d = [
                spec(106, Role.onOffLight, { publishedAs: U(1), label: "New 106", states: { onOff: true } }),
                spec(1, Role.onOffLight, { publishedAs: U(106), label: "New 1", states: { onOff: true } }),
            ];
            const r1 = failSet(U(1), "onOff", "state refused");
            const r2 = failWiringOrdinals({ [U(106)]: [1] }, per);
            await h.registry.reconcile(d, false);
            r1();
            r2();
            await inv(h, d, "ADV6");
            await converge(h, d, nums, "ADV6");
        } finally {
            await h.close();
        }
    });

    it("ADV6b the same, then the plugin reverts: the label written by the rolled-back update is corrected", async () => {
        const per = await probeWiring();
        const h = await harness();
        try {
            await h.registry.reconcile([1, 106].map(id => spec(id, Role.onOffLight)), false);
            const nums = numbersOf(h);
            const d = [
                spec(106, Role.onOffLight, { publishedAs: U(1), label: "New 106", states: { onOff: true } }),
                spec(1, Role.onOffLight, { publishedAs: U(106), label: "New 1", states: { onOff: true } }),
            ];
            const r1 = failSet(U(1), "onOff", "state refused");
            const r2 = failWiringOrdinals({ [U(106)]: [1] }, per);
            await h.registry.reconcile(d, false);
            r1();
            r2();
            await converge(h, [1, 106].map(id => spec(id, Role.onOffLight)), nums, "ADV6b revert");
        } finally {
            await h.close();
        }
    });

    it("ADV7 a failed rekey beside a create for the vacated device id, a remove at the target and a battery recreate", async () => {
        const per = await probeWiring();
        const h = await harness();
        try {
            await h.registry.reconcile([1, 2, 3, 5].map(id => spec(id, Role.onOffLight)), false);
            const nums = numbersOf(h);
            const d = [
                mv(2, 1),
                spec(1, Role.onOffLight, { publishedAs: U(7) }),
                spec(3, Role.onOffLight),
                spec(5, Role.onOffLight, { battery: true }),
            ];
            const v0 = cfg(h);
            const restore = failWiringOrdinals({ [U(1)]: [1] }, per);
            await h.registry.reconcile(d, false);
            restore();
            await inv(h, d, "ADV7");
            assert.ok(cfg(h) > v0);
            await converge(h, d, nums, "ADV7");
        } finally {
            await h.close();
        }
    });

    for (const at of [1, 2, 3]) {
        it(`ADV8 a whole-bridge throw at rekey #${at} of a 3-cycle leaves every endpoint tracked and the next attach converges`, async () => {
            const per = await probeWiring();
            const h = await harness();
            try {
                await h.registry.reconcile([1, 2, 3].map(id => spec(id, Role.onOffLight)), false);
                const nums = numbersOf(h);
                let gone = false;
                Object.defineProperty(h.aggregator.lifecycle, "isGone", { get: () => gone, configurable: true });
                const d = [mv(2, 1), mv(3, 2), mv(1, 3)];
                const v0 = cfg(h);
                const restore = failWiringOrdinals({ [U(at)]: [1] }, per, () => {
                    gone = true;
                });
                await rejects(() => h.registry.reconcile(d, false), ErrorCode.internal);
                restore();
                gone = false;
                await inv(h, [], `ADV8 #${at}`);
                assert.equal(cfg(h), v0);
                assert.deepEqual(h.registry.summaries().map(s => [s.indigoDeviceId, s.publishedAs]), [1, 2, 3].map(i => [i, U(i)]));
                await converge(h, d, nums, `ADV8 #${at}`);
            } finally {
                await h.close();
            }
        });
    }

    it("ADV9 a whole-bridge verdict thrown after placeBack withdrew an endpoint still bumps ConfigurationVersion", async () => {
        const per = await probeWiring();
        const h = await harness();
        try {
            await h.registry.reconcile([1, 2, 3, 4].map(id => spec(id, Role.onOffLight)), false);
            let gone = false;
            Object.defineProperty(h.aggregator.lifecycle, "isGone", { get: () => gone, configurable: true });
            const d = [mv(2, 1), mv(3, 2), mv(4, 3), mv(1, 4)];
            const v0 = cfg(h);
            const restore = failWiringOrdinals({ [U(4)]: [1], [U(2)]: [2] }, per, id => {
                if (id === U(2)) {
                    gone = true;
                }
            });
            await rejects(() => h.registry.reconcile(d, false), ErrorCode.internal);
            restore();
            gone = false;
            assert.ok(!treeIds(h).includes(U(4)), "I4 was withdrawn (closed)");
            assert.ok(cfg(h) > v0, "a close succeeded, so ConfigurationVersion must be bumped");
        } finally {
            await h.close();
        }
    });

    it("ADV11 a rekey whose wiring AND restore wiring both fail is reported as unwired, and the next attach re-wires it", async () => {
        const per = await probeWiring();
        const h = await harness();
        try {
            await h.registry.reconcile([1, 2].map(id => spec(id, Role.onOffLight)), false);
            const d = [mv(5, 1), spec(2, Role.onOffLight)];
            const restore = failWiringOrdinals({ [U(1)]: [1, 2] }, per);
            await h.registry.reconcile(d, false);
            restore();
            const entry = h.registry.failedEndpoints().find(f => f.publishedAs === U(1))!;
            assert.deepEqual([entry.stage, entry.live], ["rekey", true]);
            assert.match(entry.reason, /command watcher is not wired/);
            assert.match(entry.reason, /failed to re-key/, "and keeps the reason the rekey failed");
            await h.registry.reconcile(d, false);
            assert.deepEqual(h.registry.failedEndpoints(), []);
            h.commands.length = 0;
            await partOf(h, U(1)).act(agent => agent.get(OnOffLighting).on());
            await partOf(h, U(1)).act(agent => agent.get(OnOffLighting).off());
            assert.deepEqual(h.commands.map(c => c.indigoDeviceId), [5, 5]);
        } finally {
            await h.close();
        }
    });
});

// ---------------------------------------------------------------------------
// Issue #427: a door lock's OperatingMode is not writable to anything but Normal
// ---------------------------------------------------------------------------

describe("door lock OperatingMode (issue #427)", () => {
    const NON_NORMAL = [
        ["Vacation", DoorLock.OperatingMode.Vacation],
        ["Privacy", DoorLock.OperatingMode.Privacy],
        ["NoRemoteLockUnlock", DoorLock.OperatingMode.NoRemoteLockUnlock],
        ["Passage", DoorLock.OperatingMode.Passage],
    ] as const;

    /** A controller-style attribute write (fabric in the acting context), as the stock `$Changing` guard sees it. */
    async function writeMode(endpoint: Endpoint, mode: number): Promise<unknown> {
        try {
            await LocalActorContext.act("controller-write", async context => {
                const remote = Object.create(context, { fabric: { value: FabricIndex(1) } });
                endpoint.agentFor(remote as never).get(DoorLockServer).state.operatingMode = mode;
            });
            return undefined;
        } catch (error) {
            return error;
        }
    }

    const doorLock = (endpoint: Endpoint) => endpoint.stateOf("doorLock") as Record<string, unknown>;

    for (const [name, mode] of NON_NORMAL) {
        it(`a write of ${name} is rejected with ConstraintError; the mode reads back Normal and lockState is untouched`, async () => {
            const h = await harness();
            try {
                await h.registry.reconcile([spec(9, Role.doorLock, { states: { locked: true } })], false);
                const endpoint = only(h);
                const lockBefore = doorLock(endpoint).lockState;
                const error = await writeMode(endpoint, mode);
                assert.ok(error instanceof StatusResponseError, `not rejected (${String(error)})`);
                assert.equal(error.code, Status.ConstraintError);
                assert.equal(doorLock(endpoint).operatingMode, DoorLock.OperatingMode.Normal, "stored mode moved");
                assert.equal(doorLock(endpoint).lockState, lockBefore, "lockState moved");
                assert.deepEqual(h.commands, [], "a mode write must not reach the plugin");
            } finally {
                await h.close();
            }
        });
    }

    it("a write of Normal is accepted and reads back Normal", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(9, Role.doorLock, { states: { locked: true } })], false);
            const endpoint = only(h);
            const lockBefore = doorLock(endpoint).lockState;
            assert.equal(await writeMode(endpoint, DoorLock.OperatingMode.Normal), undefined);
            assert.equal(doorLock(endpoint).operatingMode, DoorLock.OperatingMode.Normal);
            assert.equal(doorLock(endpoint).lockState, lockBefore);
        } finally {
            await h.close();
        }
    });

    it("SupportedOperatingModes tells a controller the truth: only Normal is supported (every other bit set, alwaysSet 2047)", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(9, Role.doorLock)], false);
            // A matter.js bitmap object, not a plain one: compare field by field.
            const supported = doorLock(only(h)).supportedOperatingModes as Record<string, unknown>;
            const expected = { normal: false, vacation: true, privacy: true, noRemoteLockUnlock: true, passage: true, alwaysSet: 2047 };
            for (const [field, value] of Object.entries(expected)) {
                assert.equal(supported[field], value, `supportedOperatingModes.${field}`);
            }
        } finally {
            await h.close();
        }
    });

    it("lockState is unaffected by a rejected write followed by the plugin's own set_state", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(9, Role.doorLock, { states: { locked: true } })], false);
            const endpoint = only(h);
            await writeMode(endpoint, DoorLock.OperatingMode.Privacy);
            await h.registry.setState(9, { locked: false });
            assert.equal(doorLock(endpoint).lockState, DoorLock.LockState.Unlocked);
            assert.equal(doorLock(endpoint).operatingMode, DoorLock.OperatingMode.Normal);
        } finally {
            await h.close();
        }
    });

    it("a lock built before this fix, with a non-Normal mode in its storage, restores as Normal", async () => {
        const storagePath = mkdtempSync(join(SCRATCH_ROOT, "indigo-matter-427-restore-"));
        scratchRoots.push(storagePath);
        const first = await harness({ storagePath });
        try {
            await first.registry.reconcile([spec(9, Role.doorLock, { states: { locked: true } })], false);
            first.recordIdentities();
        } finally {
            await first.close();
        }
        // Plant what an unfixed bridge persisted: the fixed one refuses this write on the wire, so write the
        // endpoint's storage file directly (the node is closed). The file holds the JSON value.
        const file = join(storagePath, "indigo-matter-bridge", "root.parts.aggregator.parts.indigo-9.doorLock.operatingMode");
        const stored = (): string => readFileSync(file, "utf8").trim();
        writeFileSync(file, String(DoorLock.OperatingMode.NoRemoteLockUnlock));
        assert.equal(stored(), "3", "the planted value is in storage before restart");
        const second = await harness({ storagePath });
        try {
            await second.registry.restore([spec(9, Role.doorLock, { reachable: false })]);
            assert.equal(doorLock(only(second)).operatingMode, DoorLock.OperatingMode.Normal);
        } finally {
            await second.close();
        }
        // The stale 3 was actually loaded and then reset (a wrong path would also read Normal): the file is rewritten.
        assert.equal(stored(), "0", "the planted 3 was read and reset to Normal in storage");
    });
});

// ---------------------------------------------------------------------------
// Issue #428: a battery PowerSource lists its own endpoint
// ---------------------------------------------------------------------------

describe("battery PowerSource endpointList (issue #428)", () => {
    const endpointListOf = (endpoint: Endpoint): number[] =>
        ((endpoint.stateOf("powerSource") as { endpointList: unknown[] }).endpointList).map(Number);

    it("a created battery endpoint lists ITSELF, not the whole node", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.contactSensor, { battery: true, states: { batteryLevel: 48 } })], false);
            const endpoint = only(h);
            assert.deepEqual(endpointListOf(endpoint), [Number(endpoint.number)]);
        } finally {
            await h.close();
        }
    });

    it("a battery endpoint with no reading yet (batPercentRemaining null) still lists itself", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.onOffLight, { battery: true })], false);
            const endpoint = only(h);
            assert.deepEqual(endpointListOf(endpoint), [Number(endpoint.number)]);
        } finally {
            await h.close();
        }
    });

    it("a restored battery endpoint lists itself, with the same number it had", async () => {
        const storagePath = mkdtempSync(join(SCRATCH_ROOT, "indigo-matter-428-restore-"));
        scratchRoots.push(storagePath);
        const first = await harness({ storagePath });
        let number: number;
        try {
            await first.registry.reconcile([spec(1, Role.contactSensor, { battery: true })], false);
            first.recordIdentities();
            number = Number(only(first).number);
        } finally {
            await first.close();
        }
        const second = await harness({ storagePath });
        try {
            await second.registry.restore([spec(1, Role.contactSensor, { battery: true, reachable: false })]);
            assert.equal(Number(only(second).number), number);
            assert.deepEqual(endpointListOf(only(second)), [number]);
        } finally {
            await second.close();
        }
    });

    it("a later battery push does not clobber the list", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.contactSensor, { battery: true })], false);
            const endpoint = only(h);
            await h.registry.setState(1, { batteryLevel: 40 });
            assert.equal((endpoint.stateOf("powerSource") as Record<string, unknown>).batPercentRemaining, 80);
            assert.deepEqual(endpointListOf(endpoint), [Number(endpoint.number)]);
        } finally {
            await h.close();
        }
    });

    it("a wired alarm is unchanged: its PowerSource still lists itself", async () => {
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.smokeAlarm, { battery: false })], false);
            assert.deepEqual(endpointListOf(only(h)), [Number(only(h).number)]);
        } finally {
            await h.close();
        }
    });

    it("a failing endpointList write on a battery endpoint is logged and the endpoint stays live, on create AND restore", async () => {
        const realSet = Endpoint.prototype.set;
        const failing = mock.method(Endpoint.prototype, "set", function (this: Endpoint, ...args: unknown[]) {
            const patch = args[0] as { powerSource?: { endpointList?: unknown } } | undefined;
            if (patch?.powerSource?.endpointList !== undefined) {
                return Promise.reject(new Error("injected endpointList failure"));
            }
            return (realSet as (...a: unknown[]) => Promise<unknown>).apply(this, args);
        });
        const h = await harness();
        try {
            await h.registry.reconcile([spec(1, Role.contactSensor, { battery: true })], false);
            await h.registry.restore([spec(2, Role.onOffLight, { battery: true, reachable: false })]);
            assert.equal(h.registry.size, 2, "both battery endpoints must stay live");
            assert.deepEqual(h.registry.failedEndpoints(), [], "a cosmetic attribute is not a failed endpoint");
            const lines = h.logs.filter(line =>
                /could not set the PowerSource's endpointList \(.*injected endpointList failure\)/.test(line),
            );
            assert.equal(lines.length, 2, h.logs.join("\n"));
            assert.ok(lines[0]!.includes("endpoint 1 ") && lines[1]!.includes("endpoint 2 "), "each names its device id");
        } finally {
            failing.mock.restore();
            await h.close();
        }
    });
});
