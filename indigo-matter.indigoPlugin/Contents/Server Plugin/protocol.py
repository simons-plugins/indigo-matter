"""matter-server WebSocket protocol adapter — the rename firewall.

matter-server speaks a python-matter-server-compatible WebSocket protocol. The
docs disagree on exact field names (IMPLEMENTATION.md §2 uses
``device_command {node_id, endpoint, cluster, command, args}``; the canonical
python-matter-server doc uses ``{node_id, endpoint_id, cluster_id,
command_name, payload}`` and a single ``attribute_path`` string). **All of these
are assumed unverified until checked against the pinned matter-server release's
``docs/websockets_api.md`` at the start of M2.**

This module is the ONLY place that knows the wire field names. Everything else
(``matter_client``, ``device_sync``, the cluster handlers) deals only in
normalised :class:`MatterCommand` / :class:`MatterEvent` objects, so a
server-side rename is a one-line change to the constants below plus one
golden-frame fixture update — nothing else in the codebase moves.

No Indigo dependency — fully unit-testable in isolation.
"""
from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from typing import Any, Optional

# --------------------------------------------------------------------------
# Wire field names. VERIFIED against the matter-server v0.6.2 source on jarvis
# (@matter-server/ws-controller/src/server/WebSocketControllerHandler.ts):
#   - device_command args: node_id / endpoint_id / cluster_id / command_name /
#     payload  (server camelizes command_name, so "On"/"Off"/"Toggle" work).
#   - success response: {message_id, result}; error: {message_id, error_code,
#     details}; event: {event, data}.
#   - start_listening returns the node dump as its result AND turns on the event
#     firehose (no per-attribute subscription needed).
#   - server_info is pushed as a BARE object on connect (no event/message_id).
#   - attribute_updated data is [node_id, "ep/cl/at", value]; node_removed data
#     is a bare node_id; node_added/updated data is the node-details object.
#   - node_event data is a MatterNodeEvent object (verified from
#     @matter-server/ws-client/dist/esm/models/model.d.ts):
#       {node_id, endpoint_id, cluster_id, event_id, event_number,
#        priority, timestamp, timestamp_type, data}
#     The inner `data` payload is converted via convertMatterToWebSocketNameBased
#     (camelCase field names). For GenericSwitch cluster (0x003B):
#       InitialPress (0x01): data = {newPosition: int}
#       LongPress    (0x02): data = {newPosition: int}
#       ShortRelease (0x03): data = {previousPosition: int}
#       MultiPressComplete (0x06): data = {previousPosition: int,
#                                          totalNumberOfPressesCounted: int}
# If a future release changes these, this module is still the only place to edit.
# --------------------------------------------------------------------------

# Envelope
KEY_MESSAGE_ID = "message_id"
KEY_COMMAND = "command"
KEY_ARGS = "args"
KEY_RESULT = "result"
KEY_ERROR_CODE = "error_code"
KEY_ERROR_DETAILS = "details"
# Optional error-frame keys from matter-server 1.6.1 (issue #374): ``reason`` names why a
# commission_with_code failed (not-discovered, passcode-mismatch, invalid-payload,
# attestation-rejected, timeout, other); ``status``/``cluster_status`` are the device's
# Matter status when there was one. Absent on older servers.
KEY_ERROR_REASON = "reason"
KEY_ERROR_STATUS = "status"
KEY_ERROR_CLUSTER_STATUS = "cluster_status"
KEY_EVENT = "event"
KEY_DATA = "data"

# Commands the plugin sends
CMD_SERVER_INFO = "server_info"
CMD_GET_NODES = "get_nodes"
CMD_GET_NODE = "get_node"
CMD_COMMISSION = "commission_with_code"
CMD_OPEN_WINDOW = "open_commissioning_window"
CMD_INTERVIEW = "interview_node"
CMD_REMOVE_NODE = "remove_node"
CMD_READ_ATTR = "read_attribute"
CMD_WRITE_ATTR = "write_attribute"
CMD_DEVICE = "device_command"            # invoke a cluster command
CMD_START_LISTENING = "start_listening"
CMD_SET_FABRIC_LABEL = "set_default_fabric_label"  # persists + pushes UpdateFabricLabel to nodes
# No args; answers {"fabric_label": <str>}. Present on matter-server 1.2.2 (read in its source)
# and 1.6.1 (measured, #397); server_info lacks the fabric_label key on both, so this command
# is the only way to read the label back.
CMD_GET_FABRIC_LABEL = "get_fabric_label"
KEY_FABRIC_LABEL = "fabric_label"

# matter-server's ServerErrorCode. VERIFIED against ws-controller 1.2.2 and 1.6.1
# (@matter-server/ws-controller/src/types/WebSocketMessageTypes.ts: UnknownError 0,
# NodeCommissionFailed 1, NodeInterviewFailed 2, NodeNotReady 3, NodeNotResolving 4,
# NodeNotExists 5, VersionMismatch 6, SDKStackError 7, InvalidArguments 8,
# InvalidCommand 9, UpdateCheckError 10, UpdateError 11, IcdMultiAdmin 100; OtaUploadError
# 101 came in 1.4.0 and camera codes 102-106 in 1.5.0, none of which this plugin can trigger).
# Live-checked against 1.6.1 (issue #374): get_node, read_attribute, remove_node,
# device_command, write_attribute, interview_node and open_commissioning_window on a
# node that does not exist all answer {message_id, error_code: 5, details: "Node N
# does not exist"}. 1.6.1 may add optional status/cluster_status/reason keys to an
# error frame; nothing here reads them.
# Named codes are the ones that change a decision — everything else is handled
# generically. ERR_NODE_NOT_EXISTS: for remove_node, "the node is not in the
# fabric" is the DESIRED END STATE of a decommission, not a failure — see
# HttpApiMixin._decommission. ERR_NODE_NOT_READY/ERR_NODE_NOT_RESOLVING (issue
# #210): opening a commissioning window on a node matter-server cannot reach
# gets the same "device unreachable" wording the share menu's own pre-flight
# ``available`` check gives, rather than the generic "a window may already be
# open" guess every other refusal code gets.
ERR_NODE_NOT_EXISTS = 5
ERR_NODE_NOT_READY = 3
ERR_NODE_NOT_RESOLVING = 4
# InvalidCommand: what a server answers to a command it does not know. Measured on 1.6.1
# (#397): {"error_code": 9, "details": "Unknown command: <name>"}. Used only to tell
# "get_fabric_label unsupported" from every other failure. Both 1.2.2 and 1.6.1 have that
# command, so this path is for servers older than 1.2.2, whose answer was not observed.
ERR_INVALID_COMMAND = 9

# device_command argument keys (the most contested names — see module docstring)
ARG_NODE_ID = "node_id"
ARG_ENDPOINT = "endpoint_id"             # IMPLEMENTATION.md used "endpoint"
ARG_CLUSTER = "cluster_id"               # IMPLEMENTATION.md used "cluster"
ARG_COMMAND = "command_name"             # IMPLEMENTATION.md used "command"
ARG_PAYLOAD = "payload"                  # IMPLEMENTATION.md used "args"

# open_commissioning_window's one argument (issue #210). VERIFIED against
# matter-server v1.2.2 and v1.6.1 (@matter-server/ws-controller/src/server/
# WebSocketControllerHandler.ts): its name on the wire is "timeout", but it is
# the length of the commissioning window in SECONDS, not an RPC deadline —
# do not wire this to matter_client.request()'s same-named "timeout" kwarg,
# which means the opposite thing on the same call. Omitted entirely, the
# window defaults to 900s (matter.js's own default: PairedNode.openEnhancedCommissioningWindow
# in 1.2.2, CommissioningClient.openEnhancedCommissioningWindow in @matter/node for 1.6.1).
# 1.2.2's (and 1.6.1's) handler also accepts iteration/option/discriminator in
# its arg type, but has them commented out of the destructure, so every window
# this plugin opens is an Enhanced window — there is no basic-window toggle to
# build against this version.
ARG_WINDOW_DURATION = "timeout"

# open_commissioning_window's result keys (issue #210). VERIFIED against the
# same WebSocketControllerHandler.ts: the reply is snake_case
# {setup_pin_code, setup_manual_code, setup_qr_code} (1.6.1 adds discriminator,
# vendor_id, product_id and commissioning_timeout, unused here) — NOT the camelCase
# manualPairingCode/qrPairingCode our own bridge_protocol emits for the
# OUTBOUND bridge node (a different wire contract we own both ends of; this
# one we don't). parse_commissioning_window below still falls back to the
# camelCase names defensively — source-verified is not the same as
# wire-verified against whatever is actually running.
KEY_SETUP_PIN = "setup_pin_code"
KEY_SETUP_MANUAL = "setup_manual_code"
KEY_SETUP_QR = "setup_qr_code"

# Event names the plugin handles
EVT_NODE_ADDED = "node_added"
EVT_NODE_UPDATED = "node_updated"
EVT_NODE_REMOVED = "node_removed"
EVT_ATTRIBUTE_UPDATED = "attribute_updated"
EVT_SERVER_SHUTDOWN = "server_shutdown"
EVT_NODE_EVENT = "node_event"
# Bridge dynamic-endpoint events (verified against ws-controller v0.6.2):
#   @matter-server/ws-controller/src/server/WebSocketControllerHandler.ts
#   lines 288-309 (observers.on nodeEndpointAdded / nodeEndpointRemoved):
#     endpoint_added:   {event: "endpoint_added",   data: {node_id, endpoint_id}}
#     endpoint_removed: {event: "endpoint_removed",  data: {node_id, endpoint_id}}
#   Both ids are the raw TypeScript NodeId/EndpointNumber values (integers).
#   Ordering is version-dependent. Up to 1.4.0 (1.2.2 included) the node_updated
#   carrying the new endpoint was deferred (setImmediate) and so arrived AFTER
#   endpoint_added. From 1.5.0 (pinned 1.6.1) the server flushes that pending node_updated
#   BEFORE sending endpoint_added (ws-controller WebSocketControllerHandler.ts,
#   flushNodeUpdatedFor). Either way a node_updated with the full snapshot is
#   sent for the structure change, and that snapshot is what device_sync acts on;
#   endpoint_added itself is only logged, so the order does not matter here.
EVT_ENDPOINT_ADDED = "endpoint_added"
EVT_ENDPOINT_REMOVED = "endpoint_removed"

# endpoint_added / endpoint_removed data field names (wire-level rename firewall)
EVT_ENDPOINT_NODE_ID = "node_id"
EVT_ENDPOINT_ENDPOINT_ID = "endpoint_id"


@dataclass
class MatterCommand:
    """A Matter cluster command to send via matter-server.

    Cluster handlers emit these; ``Protocol.build_command`` turns them into the
    wire frame. ``cluster`` is the numeric cluster id; ``command`` is the Matter
    command name (e.g. ``"On"``); ``args`` is the command payload.
    """
    node_id: int
    endpoint: int
    cluster: int
    command: str
    args: dict = field(default_factory=dict)


@dataclass
class MatterWrite:
    """A Matter attribute write (e.g. a thermostat setpoint or mode).

    Some Matter operations are attribute writes, not cluster commands —
    thermostats set setpoints/modes by writing OccupiedHeatingSetpoint /
    SystemMode etc. rather than invoking a command.
    """
    node_id: int
    endpoint: int
    cluster: int
    attribute: int
    value: Any


@dataclass
class CommissioningWindow:
    """A normalised ``open_commissioning_window`` result (issue #210).

    ``manual_code`` is the only field a caller can rely on — see
    :func:`parse_commissioning_window`. ``qr_code``/``pin_code`` are whatever
    the server sent alongside it, or ``None`` if it didn't.
    """
    manual_code: str
    qr_code: Optional[str] = None
    pin_code: Optional[int] = None


def parse_commissioning_window(result: Any) -> CommissioningWindow:
    """Normalise an ``open_commissioning_window`` result to a
    :class:`CommissioningWindow`.

    Shaped on :func:`bridge_protocol.parse_commissioning_window` — same idea,
    different wire contract: that one is OUR OWN bridge node's, camelCase,
    and requires all three fields; this one is matter-server's, snake_case,
    and only ``setup_manual_code`` is required. A missing manual code is
    fatal (there is nothing to hand the user); a missing QR or pin code just
    means one fewer way to enter it, so those degrade to ``None`` instead of
    failing the whole share.

    Order: snake_case (verified — see the module header) first, camelCase
    fallback (defensive — source-verified is not wire-verified), then a
    :class:`ValueError` naming the raw payload so a shape drift is diagnosable
    from the log rather than a bare KeyError.
    """
    data = result if isinstance(result, dict) else {}
    manual = data.get(KEY_SETUP_MANUAL)
    if manual is None:
        manual = data.get("manualPairingCode")
    if manual is None:
        raise ValueError(f"open_commissioning_window result has no manual pairing code: {result!r}")
    qr = data.get(KEY_SETUP_QR)
    if qr is None:
        qr = data.get("qrPairingCode")
    pin = data.get(KEY_SETUP_PIN)
    if pin is None:
        pin = data.get("pinCode")
    return CommissioningWindow(
        manual_code=str(manual),
        qr_code=str(qr) if qr is not None else None,
        pin_code=opt_int(pin),
    )


def opt_int(value: Any) -> Optional[int]:
    """``int(value)``, or ``None`` for ``None``/unparseable — the one
    "optional int" coercion shared across this codebase (this module's own
    ``pin_code``, ``commission_jobs``' HTTP-request ints, ``matter_model``'s
    vendor/product ids). Lives here, not any of those, because they already
    import :mod:`protocol` and this module imports none of them — the
    dependency-free end of that chain. Not :func:`_to_int`: that one raises
    on anything it cannot parse (by design — a caller checking a specific
    error code needs to know parsing failed, not silently get 0 or None) and
    additionally understands hex strings, which no caller of this one needs.
    """
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


# node_event MatterNodeEvent object field names (wire-level; rename-firewall)
EVT_NODE_EVENT_NODE_ID     = "node_id"
EVT_NODE_EVENT_ENDPOINT_ID = "endpoint_id"
EVT_NODE_EVENT_CLUSTER_ID  = "cluster_id"
EVT_NODE_EVENT_EVENT_ID    = "event_id"
EVT_NODE_EVENT_DATA        = "data"


@dataclass
class MatterEvent:
    """A normalised inbound event from matter-server."""
    kind: str
    node_id: Optional[int] = None
    endpoint: Optional[int] = None
    cluster: Optional[int] = None
    attribute: Optional[int] = None
    value: Any = None
    # Populated for EVT_NODE_EVENT frames (cluster events — button presses,
    # lock operations, etc.) — None for all other event kinds.
    event_id: Optional[int] = None
    event_data: Any = None
    raw: dict = field(default_factory=dict)


class ProtocolError(Exception):
    """Raised when a response frame carries an error_code.

    ``reason``/``status``/``cluster_status`` are the optional 1.6.1 keys (see
    ``KEY_ERROR_REASON``); None when the server did not send them.
    """

    def __init__(self, code: Any, details: str = "", *, reason: Optional[str] = None,
                 status: Any = None, cluster_status: Any = None) -> None:
        # matter-server may attach the device's Matter status/cluster status to an error frame
        # (any request, not only commands); it is the most direct clue to why a request failed,
        # so print it when present (issue #401). Numbers only: there is no name table.
        shown = [f"{label} {value}" for label, value in
                 (("status", status), ("cluster status", cluster_status)) if value is not None]
        suffix = f" (Matter {', '.join(shown)})" if shown else ""
        super().__init__(f"matter-server error {code}: {details or reason or ''}{suffix}")
        self.code = code
        self.details = details
        self.reason = reason
        self.status = status
        self.cluster_status = cluster_status


WRITE_ACCEPTED, WRITE_REFUSED, WRITE_UNRECOGNISED = "accepted", "refused", "unrecognised"


def classify_write_result(result: Any) -> tuple[str, Optional[str]]:
    """Say what matter-server's answer to a write_attribute means (issues #395, #401).

    Returns ``(outcome, detail)``. matter-server answers a unicast write as a NORMAL
    result, a list with one ``{"Path": {...}, "Status": <int>, "ClusterStatus": <int,
    optional>}`` per path (ws-controller ``#handleWriteAttribute``; ``Status: status ?? 0``),
    and a device refusal arrives the same way, e.g. ``Status: 136`` for a read-only
    attribute (captured live from 1.6.1). Three outcomes:

    * accepted: a non-empty list whose every entry is a dict with ``Status`` int 0 and
      ``ClusterStatus`` absent, null or int 0 (a bool is not an int here);
    * refused: ANY entry (or a bare dict) with a non-zero int status, or a status that is
      present but not an int or bool (a string, a dict: safer called refused than accepted);
      every entry is scanned, so a refusal after an OK entry is caught;
    * unrecognised: anything else (None, [], entries with no Status, a bool status). We
      cannot tell whether the write worked, so the caller warns and leaves the flag alone.
    """
    entries = result if isinstance(result, list) else [result] if isinstance(result, dict) else []
    accepted = isinstance(result, list) and bool(result)
    for entry in entries:
        if not isinstance(entry, dict):
            accepted = False
            continue
        if "Status" not in entry:
            accepted = False
        for key in ("Status", "ClusterStatus"):
            if key not in entry or (key == "ClusterStatus" and entry[key] is None):
                continue
            status = entry[key]
            if isinstance(status, bool):
                accepted = False
            elif not isinstance(status, int) or status != 0:
                return WRITE_REFUSED, f"{key} {status!r}"
    return (WRITE_ACCEPTED if accepted else WRITE_UNRECOGNISED), None


def _to_int(value: Any) -> int:
    """Parse an int that may be decimal (optionally zero-padded) or a hex
    string like '0x0006'.

    Plain ``int(str(value))`` is tried first. Going straight to base-0
    (``int(x, 0)``) — the obvious one-liner — silently mis-parses a
    zero-padded decimal string: base-0 requires a leading zero to be followed
    by an "0x"/"0o"/"0b" prefix, so ``int("03", 0)`` RAISES rather than
    returning 3. Plain ``int("03")`` has no such restriction. Only when the
    plain parse fails (a hex-formatted string) does this fall back to base-0,
    which is what actually understands the "0x" prefix.
    """
    if isinstance(value, int):
        return value
    try:
        return int(str(value))
    except ValueError:
        return int(str(value), 0)


def is_node_not_exists(exc: Exception) -> bool:
    """True when matter-server refused a request because the node is not in the fabric.

    Lives here rather than at the call site because the numeric code is wire
    vocabulary, and because the coercion is not obvious: ``ProtocolError.code`` is
    whatever the JSON carried, so it may be an int or a string. Anything we cannot
    read as :data:`ERR_NODE_NOT_EXISTS` is deliberately False — misreading a real
    failure as "already gone" would let a decommission forget a node that is still
    commissioned, which is strictly worse than making the user retry.
    """
    code = getattr(exc, "code", None)
    if code is None:
        return False
    try:
        return _to_int(code) == ERR_NODE_NOT_EXISTS
    except (TypeError, ValueError):
        return False


def is_unknown_command(exc: Exception) -> bool:
    """True when matter-server answered a request with InvalidCommand (code 9).

    Same coercion discipline as :func:`is_node_not_exists`: a code we cannot read as
    :data:`ERR_INVALID_COMMAND` is deliberately False, so a transient failure is never
    mistaken for "this server does not have the command".
    """
    code = getattr(exc, "code", None)
    if code is None:
        return False
    try:
        return _to_int(code) == ERR_INVALID_COMMAND
    except (TypeError, ValueError):
        return False


def parse_fabric_label(result: Any) -> Optional[str]:
    """The label from a ``get_fabric_label`` answer, or None when the shape is unusable.

    None means "could not read" — a non-dict, a missing key, a null or non-string label —
    and must never be treated as "the label is empty/different".
    """
    if not isinstance(result, dict):
        return None
    label = result.get(KEY_FABRIC_LABEL)
    return label if isinstance(label, str) else None


def is_node_unreachable(exc: Exception) -> bool:
    """True when matter-server refused a request because the node could not be
    reached (NodeNotReady / NodeNotResolving) — issue #210's share menu uses
    this to give the same "device unreachable" wording its own pre-flight
    ``available`` check gives, rather than the generic guess every other
    refusal code gets.

    Same coercion discipline as :func:`is_node_not_exists`, for the same
    reason: anything we cannot read as one of the two named codes is
    deliberately False rather than a guess either way.
    """
    code = getattr(exc, "code", None)
    if code is None:
        return False
    try:
        return _to_int(code) in (ERR_NODE_NOT_READY, ERR_NODE_NOT_RESOLVING)
    except (TypeError, ValueError):
        return False


class Protocol:
    """Builds outbound frames and parses inbound ones."""

    def __init__(self) -> None:
        self._ids = itertools.count(1)

    def next_id(self) -> str:
        return str(next(self._ids))

    # ------------------------------------------------------------------
    # Outbound
    # ------------------------------------------------------------------
    def build_request(self, command: str, args: Optional[dict] = None,
                      message_id: Optional[str] = None) -> dict:
        return {
            KEY_MESSAGE_ID: message_id or self.next_id(),
            KEY_COMMAND: command,
            KEY_ARGS: dict(args) if args else {},
        }

    def build_command(self, cmd: MatterCommand, message_id: Optional[str] = None) -> dict:
        return self.build_request(
            CMD_DEVICE,
            {
                ARG_NODE_ID: cmd.node_id,
                ARG_ENDPOINT: cmd.endpoint,
                ARG_CLUSTER: cmd.cluster,
                ARG_COMMAND: cmd.command,
                ARG_PAYLOAD: dict(cmd.args),
            },
            message_id,
        )

    def build_write(self, write: MatterWrite, message_id: Optional[str] = None) -> dict:
        # write_attribute args: node_id + attribute_path ("ep/cluster/attribute") + value
        return self.build_request(
            CMD_WRITE_ATTR,
            {
                ARG_NODE_ID: write.node_id,
                "attribute_path": self.attr_key(write.endpoint, write.cluster, write.attribute),
                "value": write.value,
            },
            message_id,
        )

    @staticmethod
    def attr_key(endpoint: int, cluster: int, attribute: int) -> str:
        """The ``endpoint/cluster/attribute`` subscription/path key (decimal)."""
        return f"{int(endpoint)}/{int(cluster)}/{int(attribute)}"

    @staticmethod
    def parse_attr_key(key: str) -> tuple[int, int, int]:
        endpoint, cluster, attribute = key.split("/")
        return _to_int(endpoint), _to_int(cluster), _to_int(attribute)

    # ------------------------------------------------------------------
    # Inbound classification
    # ------------------------------------------------------------------
    @staticmethod
    def is_event(frame: dict) -> bool:
        return KEY_EVENT in frame

    @staticmethod
    def is_response(frame: dict) -> bool:
        return KEY_EVENT not in frame and KEY_MESSAGE_ID in frame

    @staticmethod
    def message_id_of(frame: dict) -> Optional[str]:
        return frame.get(KEY_MESSAGE_ID)

    # ------------------------------------------------------------------
    # Inbound parsing
    # ------------------------------------------------------------------
    def parse_result(self, frame: dict) -> Any:
        """Return the result payload, or raise :class:`ProtocolError`."""
        if KEY_ERROR_CODE in frame:
            raise ProtocolError(frame.get(KEY_ERROR_CODE), str(frame.get(KEY_ERROR_DETAILS, "")),
                                reason=frame.get(KEY_ERROR_REASON), status=frame.get(KEY_ERROR_STATUS),
                                cluster_status=frame.get(KEY_ERROR_CLUSTER_STATUS))
        return frame.get(KEY_RESULT)

    def parse_event(self, frame: dict) -> MatterEvent:
        """Normalise an inbound event to a :class:`MatterEvent`.

        Real matter-server v0.6.2 event ``data`` shapes:
          - attribute_updated: ``[node_id, "endpoint/cluster/attribute", value]``
          - node_removed:      bare ``node_id``
          - node_added / node_updated: the node-details object (has ``node_id``)
          - node_event:        MatterNodeEvent dict — see wire-shape comment block
                               at the top of this module for the verified shape.
          - endpoint_added / endpoint_removed: ``{node_id, endpoint_id}``
                               (verified vs. ws-controller v0.6.2 lines 288-309)
        """
        name = frame.get(KEY_EVENT, "")
        data = frame.get(KEY_DATA)
        node_id = endpoint = cluster = attribute = value = None
        event_id = event_data = None

        if name == EVT_ATTRIBUTE_UPDATED and isinstance(data, (list, tuple)) and len(data) >= 3:
            node_id = data[0]
            endpoint, cluster, attribute = self.parse_attr_key(str(data[1]))
            value = data[2]
        elif name == EVT_NODE_REMOVED:
            node_id = data if not isinstance(data, dict) else data.get("node_id")
        elif name in (EVT_ENDPOINT_ADDED, EVT_ENDPOINT_REMOVED) and isinstance(data, dict):
            # data = {node_id: int, endpoint_id: int} (verified vs. ws-controller v0.6.2)
            _raw_node_id  = data.get(EVT_ENDPOINT_NODE_ID)
            _raw_endpoint = data.get(EVT_ENDPOINT_ENDPOINT_ID)
            node_id  = _to_int(_raw_node_id)  if _raw_node_id  is not None else None
            endpoint = _to_int(_raw_endpoint) if _raw_endpoint is not None else None
        elif name == EVT_NODE_EVENT and isinstance(data, dict):
            # MatterNodeEvent: {node_id, endpoint_id, cluster_id, event_id, data, ...}
            # Wire field names are isolated to the EVT_NODE_EVENT_* constants above.
            # Coerce integer fields defensively through _to_int (None-safe) so that
            # hex-string ids ("0x003B") are tolerated everywhere, matching how the
            # attribute_updated branch coerces via parse_attr_key.
            _raw_node_id  = data.get(EVT_NODE_EVENT_NODE_ID)
            _raw_endpoint = data.get(EVT_NODE_EVENT_ENDPOINT_ID)
            _raw_cluster  = data.get(EVT_NODE_EVENT_CLUSTER_ID)
            _raw_event_id = data.get(EVT_NODE_EVENT_EVENT_ID)
            node_id   = _to_int(_raw_node_id)  if _raw_node_id  is not None else None
            endpoint  = _to_int(_raw_endpoint) if _raw_endpoint is not None else None
            cluster   = _to_int(_raw_cluster)  if _raw_cluster  is not None else None
            event_id  = _to_int(_raw_event_id) if _raw_event_id is not None else None
            event_data = data.get(EVT_NODE_EVENT_DATA)
        elif isinstance(data, dict):
            node_id = data.get("node_id")

        return MatterEvent(
            kind=name,
            node_id=node_id,
            endpoint=endpoint,
            cluster=cluster,
            attribute=attribute,
            value=value,
            event_id=event_id,
            event_data=event_data,
            raw=frame,
        )
