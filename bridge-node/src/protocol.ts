/**
 * Wire types for the plugin ⇄ bridge-node local protocol (BRIDGE_PROTOCOL.md).
 *
 * This module is deliberately free of matter.js imports: it is the contract,
 * and both the WebSocket server and its tests depend on it without dragging in
 * a Matter stack.
 */

/**
 * Protocol version this node speaks. Skew fails closed on both peers (§2).
 *
 * Bumped 1 → 2 alongside `EndpointSpec.publishedAs` first being sent
 * (issues #219/#240, PR5 design owner ruling 1): rather than gate `publishedAs` behind a
 * `bridgeVersion` capability check, the protocol simply requires v2. An old
 * (pre-#219/#240) node cannot silently ignore a `publishedAs` it does not
 * understand and publish a duplicate default-identity accessory, because it
 * never gets past the handshake with a v2-speaking plugin at all.
 */
export const PROTOCOL_VERSION = 2;

/** Seconds a connection may sit past the handshake without attaching (§2). */
export const UNATTACHED_TIMEOUT_MS = 10_000;

/**
 * #426 / ADR-0023 — how long a lock invoke waits for the plugin's `command_result` before it fails.
 * Measured from the moment the `command` event is written. Kept at least 3 s above
 * {@link COMMAND_BEGIN_WINDOW_MS}: those seconds are the plugin's time to act after it is given permission.
 */
export const COMMAND_RESULT_TIMEOUT_MS = 8_000;

/**
 * #426 / ADR-0023 — how long after the `command` event was written the node will still grant a
 * `command_begin`. Judged when the node HANDLES the begin, not when the frame arrived.
 */
export const COMMAND_BEGIN_WINDOW_MS = 5_000;

/**
 * Enhanced commissioning window bounds, in seconds (§3.8).
 *
 * Matter caps `CommissioningTimeout` at 900s and floors it at 180s. The cap is
 * ours to enforce: matter.js 0.17.8's `DeviceCommissioner` builds a
 * `STANDARD_COMMISSIONING_TIMEOUT` timer but never starts it, so nothing on the
 * Matter side would close a longer window.
 */
export const WINDOW_DURATION_MIN_SECONDS = 180;
export const WINDOW_DURATION_MAX_SECONDS = 900;
export const WINDOW_DURATION_DEFAULT_SECONDS = 900;

/** The complete `error_code` domain for protocol version 2 (§1.1). */
export const ErrorCode = {
    unknownCommand: "unknown_command",
    malformedArgs: "malformed_args",
    versionMismatch: "version_mismatch",
    notAttached: "not_attached",
    unknownDevice: "unknown_device",
    unknownRole: "unknown_role",
    roleChange: "role_change",
    massRemovalRefused: "mass_removal_refused",
    endpointMapInvalid: "endpoint_map_invalid",
    commissioningWindowFailed: "commissioning_window_failed",
    internal: "internal",
} as const;

export type ErrorCodeValue = (typeof ErrorCode)[keyof typeof ErrorCode];

/** The bare frame the node sends on every new connection, before `attach` (§2). */
export interface HandshakeFrame {
    protocolVersion: number;
    bridgeVersion: string;
    matterJsVersion: string;
}

/** plugin → node (§1). */
export interface RequestFrame {
    message_id: string;
    command: string;
    args?: Record<string, unknown>;
}

/** node → plugin, success (§1). */
export interface SuccessFrame {
    message_id: string;
    result: unknown;
}

/** node → plugin, failure (§1). */
export interface ErrorFrame {
    message_id: string;
    error_code: ErrorCodeValue;
    details: string;
}

/** §5 `window_closed` — why the enhanced commissioning window ended. */
export type WindowClosedReason = "expired" | "commissioned";

/**
 * The complete §5 event name domain. `window_closed` and `command` are emitted
 * today; the rest arrive with fabric/drift reporting. The whole set is declared
 * here so the fixture mirror can catch a misspelt name at compile time rather
 * than shipping an event the plugin logs as unknown and drops.
 */
export const EventName = {
    command: "command",
    fabricsChanged: "fabrics_changed",
    commissioned: "commissioned",
    decommissioned: "decommissioned",
    windowClosed: "window_closed",
    driftDetected: "drift_detected",
} as const;

export type EventNameValue = (typeof EventName)[keyof typeof EventName];

/** node → plugin, unsolicited (§1). */
export interface EventFrame {
    event: EventNameValue;
    data: Record<string, unknown>;
}

/**
 * The v1 role enum (§4.2) — the TypeScript mirror of `bridge_protocol.ROLES`.
 * Typing `EndpointSummary.role` as this rather than `string` is what makes a
 * typo in a golden frame or a summary a compile error on this side.
 */
export const Role = {
    onOffPlugInUnit: "onOffPlugInUnit",
    onOffLight: "onOffLight",
    dimmableLight: "dimmableLight",
    colorTemperatureLight: "colorTemperatureLight",
    extendedColorLight: "extendedColorLight",
    windowCovering: "windowCovering",
    doorLock: "doorLock",
    occupancySensor: "occupancySensor",
    contactSensor: "contactSensor",
    waterLeakDetector: "waterLeakDetector",
    waterFreezeDetector: "waterFreezeDetector",
    rainSensor: "rainSensor",
    smokeAlarm: "smokeAlarm",
    coAlarm: "coAlarm",
    temperatureSensor: "temperatureSensor",
    humiditySensor: "humiditySensor",
    lightSensor: "lightSensor",
    pressureSensor: "pressureSensor",
    flowSensor: "flowSensor",
    thermostat: "thermostat",
} as const;

export type RoleValue = (typeof Role)[keyof typeof Role];

/** Runtime membership test for the §4.2 role enum — the `unknown_role` gate. */
export function isRole(value: unknown): value is RoleValue {
    return typeof value === "string" && Object.prototype.hasOwnProperty.call(Role, value);
}

/**
 * The *published* accessory identity (issues #219/#240) — the one string
 * `Endpoint.id`, the bridged `UniqueID` and (with its prefix stripped) the
 * bridged `SerialNumber` are all derived from (`endpoints.ts`'s
 * `bridgedInfoFor`/`createEndpoint`). Lives here rather than in `endpoints.ts`
 * so this module can parse and validate it (`reconcile.ts`'s
 * `parseEndpointSpec`) without pulling matter.js into a module that is
 * deliberately free of it; `endpoints.ts` re-exports `uniqueIdFor`/
 * `endpointIdFor` as the generation-1 shorthand so nothing that does not care
 * about generations has to learn this vocabulary.
 *
 * Generation 1 (`indigo-<deviceId>`) is byte-identical to every published
 * identity this bridge has ever produced, which is why an ordinary export's
 * wire frame is unchanged. A generation ≥ 2 (`indigo-<deviceId>~<N>`) is
 * #240's role-change supersession; the plugin is the only peer that ever
 * bumps one (PR5 design §1.3), and the node only ever receives what it produces.
 */
const PUBLISHED_ID_PREFIX = "indigo-";

/** Matter's `UniqueID` cap (PR5 design F9, measured against matter.js 0.17.8). */
export const PUBLISHED_ID_MAX = 32;

/** `publishedIdFor(deviceId)` is `uniqueIdFor`/`endpointIdFor`'s generation-1 form. */
export function publishedIdFor(indigoDeviceId: number, generation = 1): string {
    return generation === 1
        ? `${PUBLISHED_ID_PREFIX}${indigoDeviceId}`
        : `${PUBLISHED_ID_PREFIX}${indigoDeviceId}~${generation}`;
}

/**
 * The inverse of {@link publishedIdFor}, or `undefined` for anything that is
 * not a lawful published identity — strict rather than forgiving, the same
 * way `indigoDeviceIdFrom` (`endpoints.ts`, which now delegates here) always
 * has been: `Number("indigo-1e3")`-style coercions would silently invent a
 * device id, and an invented id is a new accessory in every paired ecosystem.
 * The length cap is PR5 design F9's measured `UniqueID` limit, enforced here rather than
 * discovered as a matter.js `AggregateError` during an attach.
 */
export function parsePublishedId(value: string): { deviceId: number; generation: number } | undefined {
    if (value.length > PUBLISHED_ID_MAX) {
        return undefined;
    }
    const match = /^indigo-(-?\d+)(?:~(\d+))?$/.exec(value);
    if (match === null) {
        return undefined;
    }
    const deviceId = Number(match[1]);
    if (!Number.isSafeInteger(deviceId)) {
        return undefined;
    }
    if (match[2] === undefined) {
        return { deviceId, generation: 1 };
    }
    const generation = Number(match[2]);
    return generation >= 2 ? { deviceId, generation } : undefined;
}

/**
 * Is `newPublishedAs` the identity that SUPERSEDED `oldPublishedAs` — i.e. a
 * later generation of the same identity (issue #240's role change)?
 *
 * The narrow question, deliberately, because it is the only removal-plus-create
 * pair that retires an identity for good. A removal and a create for the same
 * `indigoDeviceId` is NOT enough on its own: migrating an accessory onto an
 * already-exported device (issue #246) is also one removal plus one create
 * for one device, and the identity it leaves behind is an ordinary orphan,
 * not a retired one. Only a generation bump means "this identity has been
 * replaced and its number is retired"; everything else means "this identity
 * is simply not live right now".
 */
export function supersedes(oldPublishedAs: string, newPublishedAs: string): boolean {
    const before = parsePublishedId(oldPublishedAs);
    const after = parsePublishedId(newPublishedAs);
    return (
        before !== undefined && after !== undefined &&
        before.deviceId === after.deviceId && after.generation > before.generation
    );
}

/**
 * §3.1's opt-in for a reconcile that would empty the live endpoint set. The
 * literal is named because both the guard and its refusal message quote it.
 */
export const INTENT_REPLACE_ALL = "replace_all";

/**
 * The only commands accepted while the node is in the `endpoint_map_invalid`
 * refuse-to-start state (§1.1).
 *
 * `attach` is deliberately *not* here. A node that cannot vouch for its own
 * endpoint numbers must not create endpoints — creating them is precisely how a
 * lost map duplicates every accessory in every paired ecosystem — so the
 * reconcile that would create them is refused like everything else. The three
 * that remain are the ones a user needs to see the damage (`get_status`), keep
 * pairing readable (`get_pairing`), and choose the way out (§3.11).
 *
 * **`factory_reset` is not here either, and that is a decision rather than an
 * oversight.** It is arguably a legitimate exit — `preserveEndpointNumbers:
 * false` would discard the corrupt map along with everything else — but it is
 * strictly the bigger hammer: it destroys every ecosystem pairing, which §3.11
 * does not, and §3.11 already exits every refusal state there is. Admitting a
 * pairing-wiping command *alongside* a non-destructive one that solves the same
 * problem invites a user staring at a scary error to reach for the wrong one.
 * It is not a dead end: once §3.11 has run the node serves normally and
 * `factory_reset` is available like any other command, so the sequence costs
 * one extra step and nothing else.
 */
export const RECOVERY_COMMANDS: ReadonlySet<string> = new Set([
    "get_status",
    "get_pairing",
    "rebuild_endpoint_map",
]);

/** The `details` tail every `endpoint_map_invalid` refusal carries (§1.1). */
export const ENDPOINT_MAP_INVALID_SUFFIX =
    "; only get_status, get_pairing and rebuild_endpoint_map are accepted";

/**
 * Why the node is refusing. Kept as distinct reasons rather than one string
 * because they need different remedies: an unreadable map is fixed by §3.11,
 * while lost fabric storage is fixed by restoring a backup — and §3.11 there
 * means "accept that the pairings are gone".
 */
export const RefuseReason = {
    /**
     * `endpoint-map.json` is present but not usable.
     *
     * There is deliberately **no** reason for a map that is merely *absent* on a
     * commissioned bridge: matter.js owns the numbers and this file is only the
     * witness, so a missing witness renumbers nothing — it is bootstrapped from
     * matter.js's own persisted allocation instead (see `refuseReasonFor`).
     * Every pre-E5 install is in that state, and refusing there would have taken
     * working exports offline on upgrade to fix a file that never existed.
     */
    mapUnreadable: "endpoint map is unreadable",
    /** The commissioning witness says paired; matter.js says no fabrics (PRD §7). */
    fabricStorageLost:
        "this bridge was commissioned but its Matter fabric storage is gone, so every endpoint " +
        "number would be reallocated",
    /** `identity.json` is present but unusable — a new one would change our serial. */
    identityUnreadable: "the bridge identity file is present but unreadable",
} as const;

export type RefuseReasonValue = (typeof RefuseReason)[keyof typeof RefuseReason];

/** The full `details` for an `endpoint_map_invalid` refusal. */
export function endpointMapInvalidDetails(reason: string): string {
    return `${reason}${ENDPOINT_MAP_INVALID_SUFFIX}`;
}

/** §4.1 — the desired state of one exported device, as the plugin declares it. */
export interface EndpointSpec {
    indigoDeviceId: number;
    role: RoleValue;
    label: string;
    /**
     * Issues #219/#240 — the accessory identity this device publishes as
     * (`Endpoint.id`/`UniqueID`/`SerialNumber`, see {@link publishedIdFor}).
     * Required here (like {@link reachable} and {@link battery}) because the
     * parser ({@link parseEndpointSpec}) is what defaults it — every other
     * `EndpointSpec` in memory has already made the decision one way or the
     * other. Defaults to `publishedIdFor(indigoDeviceId)`, today's derivation,
     * on every path in this PR: nothing yet sends a generation above 1.
     */
    publishedAs: string;
    reachable: boolean;
    /** Role-specific state keys (§4.2). Values are Indigo-natural units. */
    states: Record<string, unknown>;
    /** Role-specific extras (e.g. window-covering polarity). Unused by E3 roles. */
    options: Record<string, unknown>;
    /**
     * §4.1 issue #220 — "ensure this accessory publishes PowerSource". Absent
     * or `false` on the wire means "no evidence right now", never a removal
     * request: the live cluster set is monotonic, so a battery loss on an
     * existing endpoint is left alone (§4.1's own wording) rather than treated
     * as symmetrical with a gain. Required here (like {@link reachable}) because
     * the parser ({@link parseEndpointSpec}) is what defaults it — every other
     * `EndpointSpec` in memory has already made the decision one way or the
     * other.
     */
    battery: boolean;
}

/** §3.2 */
export interface UpsertResult {
    endpointNumber: number;
}

/** §3.3 */
export interface RemoveResult {
    removed: boolean;
}

/**
 * #355 — the phrase in an `internal` error's details that means "the endpoint
 * WAS created and is live, but the state it was exported with did not land".
 * The plugin matches on it to stop claiming nothing is exported
 * (`bridge_protocol.STATE_NOT_APPLIED_PHRASE`); a test pins the two together.
 */
export const STATE_NOT_APPLIED_PHRASE = "the endpoint is live, but its exported state could not be applied";

/**
 * #379 — the closed set of {@link FailedEndpoint.stage} values: which step of an
 * attach reconcile (or `upsert_endpoint`/`remove_endpoint`) a device failed at.
 * `bridge_protocol.FAILURE_STAGES` must name exactly these; a golden-frame test
 * on each side pins both.
 */
export const FailureStage = {
    /** Build, `aggregator.add`, zeroing a stale onTime, or wiring the command watcher failed. */
    create: "create",
    /** The endpoint was created, but its initial states did not apply. */
    state: "state",
    /** Label/reachable/states did not apply to an existing endpoint (also the tail of a rekey). */
    update: "update",
    /** The old endpoint was closed and the new one not built, or the removal half failed. */
    recreate: "recreate",
    /**
     * The re-key was not applied. Either the target device was still held by an endpoint that is not
     * leaving it, or the re-wiring failed: the identity stays with (or is put back under) the device it
     * drove before, `live` true, and a rekey that had landed in the same pass may have been rolled back
     * to make room (also `rekey`, `live` true). Only when no rollback can make room is the accessory
     * withdrawn like an un-export (`live` false; it returns at the next attach); if even that close fails
     * the entry says the accessory is still published but untracked (`live` true, in `reason`).
     * Also used when an accessory is published and tracked but its command watcher could not be
     * (re-)wired (`live` true, `reason` says its commands do not reach Indigo until it is re-wired); the
     * node retries that at every attach and `upsert_endpoint` that touches it, and the entry stays until
     * it works.
     */
    rekey: "rekey",
    /** `close()` failed; the endpoint is still published. */
    remove: "remove",
} as const;

export type FailureStageValue = (typeof FailureStage)[keyof typeof FailureStage];

/**
 * #379 — the start of the `warnings` entry raised for each failed device, so a
 * plugin that does not read `failedEndpoints` still hears about it.
 * `bridge_protocol.FAILED_ENDPOINT_WARNING_PREFIX` must equal it.
 */
export const FAILED_ENDPOINT_WARNING_PREFIX = "export failed for device";

/**
 * #379 §4.3 — one operation an attach reconcile could not (fully) apply, about
 * one accessory IDENTITY.
 *
 * `publishedAs`, `label` and `role` describe the identity the operation was
 * about; `indigoDeviceId` is the device the plugin asked for it under (for
 * `remove`: the device it was live under). A device can therefore have several
 * entries (a migrate onto an exported device whose old identity will not close
 * fails once per identity). `live` is whether the node still PUBLISHES this
 * identity, under any device; whether a given DEVICE has an endpoint is read
 * from {@link StatusReport.endpoints}, never from `live`. `code` is the protocol
 * error the failure used to abort the whole attach with; `reason` is prose for
 * logs and carries no stack.
 */
export interface FailedEndpoint {
    indigoDeviceId: number;
    label: string;
    role: RoleValue;
    publishedAs: string;
    stage: FailureStageValue;
    live: boolean;
    code: ErrorCodeValue;
    reason: string;
}

/**
 * #203 — the `reason` the node puts in the `args` of an `onOff` command it
 * raises ITSELF (not an ecosystem), to end a timed-on countdown a node restart
 * lost. Additive and ignorable: a plugin that does not read it just turns the
 * device off. BRIDGE_PROTOCOL §5.
 */
export const COUNTDOWN_LOST_REASON = "countdown_lost_on_restart";

/** §5 `command` — the `data` of an ecosystem-originated action. */
export interface CommandEventData extends Record<string, unknown> {
    indigoDeviceId: number;
    command: string;
    args: Record<string, unknown>;
}

/** #426 — how a lock invoke that waited for the plugin ended. */
export type CommandOutcome = { ok: true } | { ok: false; message: string };

/**
 * #426 / ADR-0023 — what a command listener returns when it has put a `command` event on the wire and the
 * invoke must now WAIT for the plugin's answer. `outcome` never rejects. `cancel` ends the wait in failure
 * (the endpoint was removed or recreated); it is a no-op once the wait has ended.
 */
export interface CommandWait {
    outcome: Promise<CommandOutcome>;
    cancel(reason: string): void;
}

/**
 * The §5 `command` sink. `false` = delivered to nobody (#423). A {@link CommandWait} is returned only when
 * `awaitResult` was true AND the attached socket asked for results; otherwise the command was just handed on.
 */
export type CommandListener = (data: CommandEventData, awaitResult?: boolean) => void | boolean | CommandWait;

/** §4.3 */
export interface FabricInfo {
    fabricIndex: number;
    label: string;
    vendorId: number;
}

/**
 * §3.9's answer — what the removal actually DID, not merely that it returned.
 *
 * `remove_fabric` used to answer `{}` whether it dropped a fabric or found
 * nothing at the index, and the plugin then told the user "that ecosystem has
 * been unpaired. Every accessory has been removed" over a node-side no-op. The
 * stale-index case is not an edge: the plugin's picker is built from a CACHED
 * fabric list, so an ecosystem that unpaired *us* between the last event and
 * the dialog opening is the designed way to land here.
 *
 * `remaining` is `null` — never a number — when the count could not be read.
 * The fabric set is legitimately mid-rebuild after a last-fabric leave
 * (matter.js factory-resets itself), and reporting a made-up `0` there would
 * be the same class of lie this type exists to end.
 */
export interface RemoveFabricResult {
    /** False when there was no fabric at that index: the request was already true. */
    removed: boolean;
    /** Fabrics the node holds now, or `null` when the count could not be read. */
    remaining: number | null;
}

/**
 * §4.3 — one controller peer the churn detector has over threshold (issue
 * #286). Peers are named individually because a fabric holds several and they
 * are not interchangeable: two Echoes on one Alexa fabric churn independently.
 */
export interface ChurnPeer {
    /** The peer node id in hex, as matter.js logs it. */
    peerNodeId: string;
    fabricIndex: number;
    liveSessions: number;
    /** Terminated-subscription deletions inside `windowMinutes`. */
    invalidDeletions: number;
    windowMinutes: number;
    /** ISO-8601 — when this peer first crossed a threshold, not when it last did. */
    since: string;
}

/**
 * §4.3 — controller subscription churn (issues #283/#286).
 *
 * `checked: false` means the detector could not observe session state at all,
 * which is NOT the healthy answer: `active: false` beside it says only that
 * nothing was seen, and nothing was being looked at. A client must gate on
 * `checked` before reading `active` as an all-clear — the same rule
 * {@link StatusReport.driftChecked} carries for `drift`.
 */
export interface SubscriptionChurn {
    checked: boolean;
    /** At least one peer is currently over threshold. */
    active: boolean;
    /** Over-threshold peers only; empty whenever `active` is false. */
    peers: ChurnPeer[];
}

/**
 * §4.3 — one peer's live CASE session count (issue #283 "Finding 2"
 * diagnostics, `session-hygiene.ts`).
 *
 * Unlike {@link ChurnPeer} this lists EVERY peer currently holding a CASE
 * session, not only ones over a churn threshold: it is issue #283's own
 * "diagnostic to run first when staleness recurs" (count live CASE sessions
 * per peer), surfaced so a human can see a pile *forming* — `subscriptionChurn`
 * already covers "act now".
 */
export interface SessionHygienePeer {
    peerNodeId: string;
    fabricIndex: number;
    liveSessions: number;
}

/**
 * §4.3 — sessions this node has force-closed since it started, by reason
 * (issue #283 "Finding 2"). From bridge 0.17.5 only `superseded` can be
 * non-zero (older 0.17.0–0.17.4 bridges may report non-zero `dead`/`rotated`).
 * Cumulative, never reset except by a restart — the same "never decreases
 * within a run" contract a counter earns just by being a count of things that
 * happened, not a snapshot of current state.
 */
export interface SessionHygieneClosed {
    /** Older sessions closed because the same peer opened a newer one. */
    superseded: number;
    /**
     * Always 0 from bridge 0.17.5 (older bridges may report non-zero). Quiet
     * subscription-free sessions used to be force-closed here; that sent the
     * peer no CloseSession and made a polling controller (Alexa) stall ~15 s
     * on its next command, so the close was removed. Kept on the wire only
     * so the frame shape is stable.
     */
    dead: number;
    /**
     * Always 0 from bridge 0.17.5 (older bridges may report non-zero).
     * Age-based (4 h) rotation of subscription-free sessions was removed for
     * the same reason as `dead`. Kept on the wire only so the frame shape is
     * stable.
     */
    rotated: number;
}

/**
 * §4.3 — app-level CASE session hygiene (issue #283 "Finding 2",
 * `session-hygiene.ts`). Additive, same precedent as `subscriptionChurn`: a
 * client that does not know the field ignores it, and one that does must
 * tolerate its absence from an older node by defaulting to
 * `{checked: false, peers: [], closed: {superseded: 0, dead: 0, rotated: 0}}`.
 */
export interface SessionHygiene {
    /**
     * Whether the hygiene machinery could observe/act on the session layer
     * at all. `false` is NOT "nothing to report" — it means the wiring never
     * attached, so no automatic superseded sweep is running and the counts below are
     * frozen at whatever they last were (0, on a node that never wired at
     * all). Same discipline `SubscriptionChurn.checked` uses, deliberately:
     * the two features share the same `SessionManager` dependency and fail
     * the same way if it is ever unreachable.
     */
    checked: boolean;
    peers: SessionHygienePeer[];
    closed: SessionHygieneClosed;
}

/** §4.3 */
export interface StatusReport {
    commissioned: boolean;
    fabrics: FabricInfo[];
    endpointCount: number;
    endpoints: EndpointSummary[];
    drift: DriftEntry[];
    /**
     * Whether `drift` is an answer or an absence.
     *
     * `drift: []` alone is ambiguous, and the two readings could not be further
     * apart: "checked, nothing has moved" versus "there is no persisted map to
     * check against yet". Since E5 this is `true` once the detector has run
     * against a persisted baseline, and `false` before — on a fresh install,
     * and on any status read before the first reconcile.
     */
    driftChecked: boolean;
    /**
     * Persistence failures the node has hit and cannot fix on its own.
     *
     * The node's only other channel is stdout, and in this milestone it is
     * **started by hand** — so stdout is a terminal that was closed hours ago.
     * A map that could not be written, a commissioning witness that could not
     * be cleared, an identity that could not be saved: each of those is exactly
     * the class of fault this milestone exists to make visible, and each would
     * otherwise be visible nowhere at all. `get_status` is polled by the
     * plugin's watchdog, so this is the one path to a user's log.
     *
     * Empty is the normal state. Entries are current, not historical: a warning
     * disappears the moment the operation it describes succeeds.
     *
     * Since 0.15.0 this also carries the issue #286 churn notice, which is not
     * a persistence failure but is exactly the same kind of thing: a fault the
     * node cannot fix on its own and the user would otherwise never hear about.
     */
    warnings: string[];
    /**
     * Controller subscription churn (issue #286) — the structured half of the
     * notice that rides {@link warnings}, so a client can drive a device state
     * from it instead of parsing prose.
     *
     * Additive since 0.15.0 with no `protocolVersion` bump, the precedent
     * `driftChecked` and `warnings` set: a client that does not know the field
     * ignores it, and a client that does must tolerate its absence from an
     * older node by defaulting to `{checked: false, active: false, peers: []}`
     * — the honest reading, since such a node never looked.
     */
    subscriptionChurn: SubscriptionChurn;
    /**
     * App-level CASE session hygiene (issue #283 "Finding 2"). Additive
     * since bridge-node 0.17.0 with no `protocolVersion` bump, the same
     * precedent `subscriptionChurn` set.
     */
    sessionHygiene: SessionHygiene;
    /**
     * Operations (one per accessory identity) the last reconcile could not apply (issue #379). Additive since
     * 0.19.0 with no `protocolVersion` bump, the precedent `sessionHygiene` set.
     * Always present, empty when none failed. Current, not historical: a
     * reconcile that reaches mutation replaces it (a refused attach leaves the
     * previous list), `upsert_endpoint` sets or clears the entry of the identity
     * it touched, `remove_endpoint` clears the entries of the device it removed.
     * One entry per failed operation, keyed on `publishedAs`. A client reading
     * an older node (key absent) must not take that as "none failed".
     */
    failedEndpoints: FailedEndpoint[];
}

export interface EndpointSummary {
    indigoDeviceId: number;
    endpointNumber: number;
    role: RoleValue;
    /** Issues #219/#240 — informational; see {@link EndpointSpec.publishedAs}. */
    publishedAs: string;
}

export interface DriftEntry {
    uniqueId: string;
    expected: number;
    actual: number;
}

/** §3.7 */
export interface PairingReport {
    commissioned: boolean;
    windowOpen: boolean;
    windowExpiresAt: string | null;
    manualPairingCode: string | null;
    qrPairingCode: string | null;
    fabrics: FabricInfo[];
}

/** §3.8 */
export interface CommissioningWindowResult {
    manualPairingCode: string;
    qrPairingCode: string;
    windowExpiresAt: string;
}

/**
 * The slice of bridge behaviour the protocol server needs. Keeping it an
 * interface is what lets the protocol tests run without a live Matter stack.
 */
export interface BridgeFacade {
    getStatus(): StatusReport;
    getPairing(): PairingReport;
    /**
     * §133 — what the `get_pairing` wire handler actually calls: a
     * bounded-retry wrapper around {@link getPairing} that tolerates
     * matter.js's transient "not initialized" window after the last fabric
     * leaves (`noteLastFabricGone`). See `node.ts`'s `settlePairingRead`.
     */
    getPairingSettled(): Promise<PairingReport>;
    openCommissioningWindow(durationSeconds: number): Promise<CommissioningWindowResult>;
    /**
     * §3.1's reconcile. `replaceAll` is the parsed `intent: "replace_all"`; the
     * mass-removal guard lives behind this seam because only the implementation
     * knows the live set.
     */
    reconcile(endpoints: readonly EndpointSpec[], replaceAll: boolean): Promise<StatusReport>;
    /**
     * #203 — the step that follows a SUCCESSFUL `attach` once its response is on
     * the wire: end any timed-on countdown a node restart lost. Separate from
     * {@link reconcile} so the commands it raises reach a plugin that has
     * finished attaching (see `EndpointRegistry.sweepCountdowns`). Never throws
     * into the connection; failures are reported through `warnings`.
     */
    afterAttach(): Promise<void>;
    /** §3.2 — create-or-update. Rejects a role change with `role_change` (§4.1). */
    upsertEndpoint(spec: EndpointSpec): Promise<UpsertResult>;
    /**
     * §3.3 — idempotent; `{removed: false}` for a device with no live endpoint.
     *
     * Destroys the endpoint-map record along with the live endpoint (issue
     * #274): the driving device has been deleted or deliberately un-exported,
     * and is not coming back.
     */
    removeEndpoint(indigoDeviceId: number): Promise<RemoveResult>;
    /** §3.4 — local (offline-context) writes, so they do not echo as `command`. */
    setState(indigoDeviceId: number, states: Record<string, unknown>): Promise<void>;
    /** §3.5 — Bridged Device Basic Information `Reachable`. */
    setReachable(indigoDeviceId: number, reachable: boolean): Promise<void>;
    /**
     * Register the sink for `window_closed` (§3.8/§5). One listener, last
     * registration wins — this seam is what lets the protocol server emit the
     * event without importing the Matter stack, and lets tests fire it.
     */
    onWindowClosed(listener: (reason: WindowClosedReason) => void): void;
    /** The same seam for §5 `command`, emitted when an ecosystem acts. */
    onCommand(listener: CommandListener): void;
    /** The same seam for §5 `drift_detected` (§4.3). */
    onDriftDetected(listener: (drift: DriftEntry[]) => void): void;
    /**
     * The same seam for §5 `fabrics_changed`. Fires on every pairing or
     * unpairing the Matter stack observes, including the ones §3.9 and §3.10
     * cause themselves — a fabric the *plugin* removed still changed the set,
     * and the plugin's readout has no other way to learn it landed.
     */
    onFabricsChanged(listener: (fabrics: FabricInfo[], change: string) => void): void;
    /** §5 `commissioned` — the fabric count went from zero to non-zero. */
    onCommissioned(listener: () => void): void;
    /** §5 `decommissioned` — the last fabric went (§3.9's final leave, §3.10). */
    onDecommissioned(listener: () => void): void;
    /**
     * The reason this node is refusing everything outside
     * {@link RECOVERY_COMMANDS}, or `undefined` when it is serving normally.
     *
     * A getter rather than a constructor flag because §3.11 clears it: the
     * protocol server reads it per frame, so the command that fixes the state
     * takes effect on the very next one.
     */
    endpointMapRefusal(): string | undefined;
    /** §3.9 — drop one ecosystem's fabric. */
    removeFabric(fabricIndex: number): Promise<RemoveFabricResult>;
    /** §3.10 — wipe commissioning credentials and advertise fresh. */
    factoryReset(preserveEndpointNumbers: boolean): Promise<void>;
    /** §3.11 — adopt the live endpoint numbers as the new persisted map. */
    rebuildEndpointMap(): Promise<StatusReport>;
}

/** A protocol-level failure a command handler can throw to shape its response. */
export class ProtocolError extends Error {
    constructor(
        readonly code: ErrorCodeValue,
        details: string,
    ) {
        super(details);
        this.name = "ProtocolError";
    }
}

/** The human-readable message for an unknown throwable — what `details` carries. */
export function describeError(error: unknown): string {
    return error instanceof Error ? error.message : String(error);
}

/** The same, with a stack when there is one — for the log, never for the wire. */
export function describeErrorWithStack(error: unknown): string {
    return error instanceof Error ? (error.stack ?? error.message) : String(error);
}
