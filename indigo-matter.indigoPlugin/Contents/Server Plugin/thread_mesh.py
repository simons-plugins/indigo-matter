"""Thread mesh model: parse ThreadNetworkDiagnostics (cluster 0x0035) into a mesh (#334).

Thread devices commissioned through Indigo/Domio are invisible to Apple's own Thread
tooling (Thread Doctor only lists HomeKit accessories), and matter-server already
caches every node's ThreadNetworkDiagnostics attributes. This module turns that cache
into roles, neighbour/route links, the leader, foreign routers and health flags —
pure data in, pure data out. No ``indigo`` import, no matter-server import, no I/O.

Two decisions here are not obvious from the Matter spec, and were reached against
real hardware on 2026-09-01 (fixture: ``tests/fixtures/thread_mesh/nodes.json``, 7
nodes):

1. **Nodes and routers are keyed by RLOC16 / router id, never by ExtAddress.**
   matter-server serialises a Thread ExtAddress (a uint64) as a JS ``Number``, which
   silently loses low bits above 2**53 — every real ext address in the 2026-09-01
   fixture is above that limit. Live data from 2026-12 carried them as exact
   integers, and a node's General Diagnostics hardware address equalled the ext
   address other nodes' rows gave for it — but older data rounds them to JSON INTS
   that look exact and are not, so a row's ext is never trusted to be intact.
   :func:`build_mesh` uses it only as an exact-equality key for recognising an OWNED
   device's child row (#386): rows are claimed by identity (never by RLOC16 value),
   and a float, a rounded int or a degenerate value (0 / all ones) simply never
   matches. An owned device that claims none of its current parent router's child
   rows while that router still has unclaimed ones is named in a warning, because
   both would then be drawn. RLOC16 (and the router id folded into it,
   ``rloc16 >> 10``) is a 16-bit field carried intact, and is what every other
   node's tables reference ROUTERS by, so it is the only reliable key for routers.
   ExtAddress is shown only as informational hex text, flagged "≈" past the
   precision limit (:func:`format_ext_address`).
2. **A cached value is not a live one, and this module says so rather than concludes
   from it.** ``matter-server``'s ``get_node`` is a snapshot; for sleepy devices it
   can be hours stale. On 2026-09-01, two nodes' cached ``PartitionId`` disagreed with
   the other five — this looked exactly like a partition split until a live read
   disproved it. So every :class:`NodeDiag` carries ``source`` ("cache" or "live"),
   :func:`build_mesh` records disagreeing partitions in ``Mesh.disagreements``
   instead of asserting a split, and :func:`health_flags` emits an info-level
   ``stale`` note for any cached sleepy-device reading — never a conclusion.

Two more things worth stating because they are not obvious from re-reading the code
later. First, a router's own self-entry in its RouteTable is the row with
``NextHop == INVALID_ROUTER_ID and PathCost == 0 and Allocated and not LinkEstablished``
— a node is never its own radio neighbour, so its self-entry is the one candidate
*without* an established link, and this only makes sense for a Router/Leader (role
gate): a REED's RouteTable can otherwise contain a row shaped exactly like a
self-entry that actually describes a neighbouring router. 0x34 in the fixture has
two rows shaped like ``NextHop==63, PathCost==0, Allocated`` before that last
condition — its own entry (router 62, LinkEstablished False) and its neighbour 0x3F's
entry (router 23, LinkEstablished True) — and only the LinkEstablished check tells
them apart. :attr:`NodeDiag.router_id` still returns ``None`` (with a note in
``parse_warnings``, and — since #334's post-review pass — a ``router_id_unknown``
health flag) on the — now theoretical — case where more than one candidate remains
even after both the role gate and the link check, because a wrong guess would
silently merge two different routers under one key in :func:`build_mesh`.

Second, the "representative" RSSI used for the ``weak_link`` health check is the
WORSE of AverageRssi and LastRssi (either may be null), and the flag message names
which one tripped it — a real parent link in the fixture averages -21 dBm but last
read -95 dBm, and a check that only looked at one of the two could miss it depending
on which. :attr:`Neighbour.rssi`, used for *display* (``summary_states``'
``threadLinkRssi``), stays LastRssi-preferred: the most recent reading is what an
operator watching the state wants, whereas the health check's job is to catch
whichever reading is worse — a deliberately different convention from the health
check's, not the same one restated (see the property's own docstring).

**Absent is not empty (#334 post-review, finding B2.1).** matter-server reporting
``None`` for NeighborTable (never subscribed/read) and matter-server reporting some
non-list garbage both used to collapse silently to "no neighbours" — indistinguishable
from a router that genuinely has none, and specifically wrong: an un-cached table is
"we don't know", not "there is nothing there". :attr:`NodeDiag.neighbours_known`
carries that distinction; :func:`health_flags` and :func:`summary_states` both
consult it before drawing any conclusion from ``neighbours``/``parent``.
"""
from __future__ import annotations

import base64
import binascii
import re
import textwrap
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Literal, Mapping, Optional

__all__ = [
    "CLUSTER_THREAD_DIAG", "ROLE_NAMES", "INVALID_ROUTER_ID",
    "RSSI_WEAK", "RSSI_BAD", "FRAME_ERROR_HIGH", "PATH_COST_FAR", "PARENT_CHANGES_HIGH",
    "Neighbour", "Route", "NodeDiag", "HealthFlag", "MeshNode", "MeshLink", "Mesh",
    "parse_node_diag", "health_flags", "build_mesh", "summary_states", "render_report",
    "format_ext_address", "rloc_label", "partition_header_text",
    "humanise_age", "freshness_text",
]

# ThreadNetworkDiagnostics cluster, always read on endpoint 0.
CLUSTER_THREAD_DIAG = 0x0035
#: General Diagnostics (0x33) NetworkInterfaces (attribute 0): its Thread entry's
#: HardwareAddress is the node's Thread extended address (#386).
CLUSTER_GENERAL_DIAG = 0x0033
ATTR_NETWORK_INTERFACES = 0
INTERFACE_TYPE_THREAD = 4

ATTR_CHANNEL = 0
ATTR_ROUTING_ROLE = 1
ATTR_NETWORK_NAME = 2
ATTR_PAN_ID = 3
ATTR_EXTENDED_PAN_ID = 4
ATTR_NEIGHBOR_TABLE = 7
ATTR_ROUTE_TABLE = 8
ATTR_PARTITION_ID = 9
ATTR_LEADER_ROUTER_ID = 13
ATTR_DETACHED_ROLE_COUNT = 14
ATTR_CHILD_ROLE_COUNT = 15
ATTR_ROUTER_ROLE_COUNT = 16
ATTR_LEADER_ROLE_COUNT = 17
ATTR_ATTACH_ATTEMPT_COUNT = 18
ATTR_PARTITION_ID_CHANGE_COUNT = 19
ATTR_BETTER_PARTITION_ATTACH_ATTEMPT_COUNT = 20
ATTR_PARENT_CHANGE_COUNT = 21
#: Provisional attributes. No node we have ever seen implements them (ground truth,
#: 2026-09-01) — never rely on a reading; only trust them if listed in AttributeList.
ATTR_EXT_ADDRESS = 0x3F
ATTR_RLOC16 = 0x40
#: Global AttributeList (0xFFFB) — the ADR-0003 capability authority. The MLECNT
#: counters (14-21) are spec-optional and gated on this, not on a raw reading.
ATTR_ATTRIBUTE_LIST = 65531

ROLE_UNSPECIFIED = 0
ROLE_UNASSIGNED = 1
ROLE_SED = 2
ROLE_ED = 3
ROLE_REED = 4
ROLE_ROUTER = 5
ROLE_LEADER = 6

ROLE_NAMES: dict[int, str] = {
    ROLE_UNSPECIFIED: "Unspecified",
    ROLE_UNASSIGNED: "Unassigned",
    ROLE_SED: "SleepyEndDevice",
    ROLE_ED: "EndDevice",
    ROLE_REED: "Reed",
    ROLE_ROUTER: "Router",
    ROLE_LEADER: "Leader",
}

#: RouteTableStruct NextHop sentinel meaning "no route" / "this row is the reader's
#: own entry, not a route via another router". Also the ceiling on real router ids
#: (0-62 are valid).
INVALID_ROUTER_ID = 63

RSSI_WEAK = -80
RSSI_BAD = -90
FRAME_ERROR_HIGH = 20
PATH_COST_FAR = 3
PARENT_CHANGES_HIGH = 5

_EXT_ADDRESS_PRECISION_LIMIT = 2 ** 53
_EXT_ALL_ONES = 2 ** 64 - 1

#: MLECNT-gated counter attributes -> the NodeDiag.counters key each becomes.
_COUNTER_ATTRS: dict[int, str] = {
    ATTR_DETACHED_ROLE_COUNT: "detached_role",
    ATTR_CHILD_ROLE_COUNT: "child_role",
    ATTR_ROUTER_ROLE_COUNT: "router_role",
    ATTR_LEADER_ROLE_COUNT: "leader_role",
    ATTR_ATTACH_ATTEMPT_COUNT: "attach_attempts",
    ATTR_PARTITION_ID_CHANGE_COUNT: "partition_changes",
    ATTR_BETTER_PARTITION_ATTACH_ATTEMPT_COUNT: "better_partition_attach_attempts",
    ATTR_PARENT_CHANGE_COUNT: "parent_changes",
}

_MISSING = object()


def format_ext_address(ext_address: Optional[int]) -> str:
    """Render a Thread ExtAddress as hex text, flagged "≈" past the JS-Number
    precision limit (2**53) that matter-server's serialisation loses bits above."""
    if ext_address is None:
        return "unknown"
    prefix = "≈" if ext_address >= _EXT_ADDRESS_PRECISION_LIMIT else ""
    return f"{prefix}0x{ext_address:016X}"


def humanise_age(seconds: float) -> str:
    """The largest single unit an age fits in — ``"6d"``, ``"2h"``, ``"45m"`` —
    for the #344 cache-age display. Under a minute is ``"just now"`` rather
    than ``"0m"``: no caller of this needs sub-minute precision. A negative
    input also maps to ``"just now"`` here — that part of the function's
    behaviour is unchanged — but #344 review found that on its own this let a
    MATERIALLY future timestamp (clock skew worth caring about, not sub-
    minute jitter) render as "just now ago": the most-fresh possible wording
    for data that is actually unknown. Deciding THAT is not this function's
    job any more — see :func:`_age_phrase`, the gate every display caller
    goes through before ever reaching here. Deliberately a single unit, never
    a compound one like "1d 2h" — this is a diagnostic glance, not a duration
    formatter."""
    if seconds < 60:
        return "just now"
    minutes = seconds / 60
    if minutes < 60:
        return f"{int(minutes)}m"
    hours = minutes / 60
    if hours < 24:
        return f"{int(hours)}h"
    return f"{int(hours / 24)}d"


def _aware(value: datetime) -> datetime:
    """Normalise a naive ``datetime`` to UTC-aware (#344 review, C4).

    :mod:`thread_survey`'s ``_parse_timestamp`` is the only PRODUCTION writer
    of :attr:`NodeDiag.date_commissioned`/``last_interview`` and always hands
    back an aware datetime already — this exists for DIRECT writers (tests
    setting ``diag.last_interview = datetime(...)`` with no ``tzinfo``),
    where a naive-vs-aware subtraction would raise ``TypeError`` instead of
    degrading to a sensible age, breaking :func:`health_flags`' own "never
    raises" contract."""
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _age_phrase(seconds: float) -> Optional[str]:
    """The single place that decides how a possibly-negative age reads to a
    person (#344 review, finding A2 / comment-review #7) — ``humanise_age``
    itself no longer is it.

    * ``seconds < -120`` — materially in the future (clock skew past ordinary
      jitter): the timestamp cannot be trusted as an age at all, so this
      returns ``None`` (the same "unknown" callers already render as ``—``),
      rather than let ``humanise_age`` turn it into "just now ago" — the
      most-fresh possible wording for data that is actually unreadable.
    * ``-120 <= seconds < 60`` — ordinary jitter (a live event racing the
      ``now`` this was computed against) or a genuinely tiny positive age:
      ``"just now"``, with no trailing "ago" — "just now ago" is not English.
    * otherwise — :func:`humanise_age` plus ``" ago"``, the wording every
      caller used before this helper existed.
    """
    if seconds < -120:
        return None
    if seconds < 60:
        return "just now"
    return f"{humanise_age(seconds)} ago"


def freshness_text(diag: "NodeDiag", now: datetime) -> str:
    """The cache-age line shared by the event-log report and the IWS page
    (#344): ``"interviewed 6d ago · last 0x35 update 2h ago"``, with an em
    dash for whichever half is unknown OR unreadable (a materially future
    timestamp — see :func:`_age_phrase`) — never a fake age. One function,
    one wording, so the report and the page can never say this differently."""
    if diag.last_interview is not None:
        interviewed = _age_phrase((now - _aware(diag.last_interview)).total_seconds()) or "—"
    else:
        interviewed = "—"
    if diag.last_event_seen is not None:
        event = _age_phrase(now.timestamp() - diag.last_event_seen) or "—"
    else:
        event = "—"
    return f"interviewed {interviewed} · last 0x35 update {event}"


def _opt_int(value: Any) -> Optional[int]:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _attr(attributes: Mapping, attr_id: int, cluster: int = CLUSTER_THREAD_DIAG, endpoint: int = 0) -> Any:
    """Read one attribute, accepting both key shapes callers hand this module:
    matter-server's raw ``get_node`` ("0/53/7" strings) and ``matter_model.NodeInfo``
    ((0, 0x35, 7) tuples)."""
    value = attributes.get((endpoint, cluster, attr_id), _MISSING)
    if value is not _MISSING:
        return value
    return attributes.get(f"{endpoint}/{cluster}/{attr_id}")


def _has_thread_cluster_data(attributes: Mapping) -> bool:
    """Whether ``attributes`` carries ANY cluster-0x35 key at all (either key
    shape), regardless of whether RoutingRole itself parsed. Distinguishes a
    genuine Wi-Fi node (no Thread cluster present — :func:`parse_node_diag`
    correctly returns ``None``) from a Thread node whose RoutingRole came back
    unparseable (#334 finding B2.3) — the latter must still surface as an
    unreadable :class:`NodeDiag`, not vanish silently."""
    for key in attributes:
        if isinstance(key, tuple) and len(key) == 3 and key[1] == CLUSTER_THREAD_DIAG:
            return True
        if isinstance(key, str):
            parts = key.split("/")
            if len(parts) == 3 and parts[1] == str(CLUSTER_THREAD_DIAG):
                return True
    return False


@dataclass(frozen=True)
class Neighbour:
    """One row of NeighborTable (attribute 7): a node this reader can hear directly."""

    ext_address: int
    age_s: int
    rloc16: int
    lqi: int
    avg_rssi: Optional[int]
    last_rssi: Optional[int]
    frame_error_pct: int
    message_error_pct: int
    rx_on_when_idle: bool
    full_thread_device: bool
    is_child: bool
    #: False when the row's ext address arrived as a float: never compared for
    #: identity (#386). (A rounded value that is still a JSON int cannot be told
    #: from an exact one here; it simply fails to match.)
    ext_is_exact: bool = True

    @property
    def router_id(self) -> int:
        return self.rloc16 >> 10

    @property
    def rssi(self) -> Optional[int]:
        """The representative rssi for DISPLAY (``summary_states``'
        ``threadLinkRssi``): LastRssi-preferred, because an operator watching this
        state wants the most-recent reading. This is deliberately NOT the health
        check's convention — :func:`_worst_reading` picks whichever of avg/last is
        the WORSE one, because catching a weak link is its job, whereas showing the
        current reading is this property's — AverageRssi is used only when no
        LastRssi exists."""
        return self.last_rssi if self.last_rssi is not None else self.avg_rssi


@dataclass(frozen=True)
class Route:
    """One row of RouteTable (attribute 8): a known router and how to reach it."""

    ext_address: int
    rloc16: int
    router_id: int
    next_hop: int
    path_cost: int
    lqi_in: int
    lqi_out: int
    age_s: int
    allocated: bool
    link_established: bool

    @property
    def is_self(self) -> bool:
        """Shaped like the reader's own RouteTable entry: no next hop needed, no
        path cost, allocated — AND not an established link, because a node is
        never its own radio neighbour. That last condition is what disambiguates
        it from a directly-linked neighbour router recorded with the same shape
        (verified against 0x34 in the fixture; see the module docstring)."""
        return (
            self.next_hop == INVALID_ROUTER_ID
            and self.path_cost == 0
            and self.allocated
            and not self.link_established
        )

    @property
    def reachable(self) -> bool:
        return self.link_established or self.next_hop != INVALID_ROUTER_ID


def _parse_neighbours(raw: Any) -> tuple[list[Neighbour], list[str], bool]:
    """``(neighbours, warnings, known)`` — ``known`` is False when ``raw`` is
    ``None`` (matter-server never cached this attribute) or not a list at all
    (malformed), as opposed to a genuinely empty ``[]`` (known, and means "no
    neighbours"). See the module docstring's "Absent is not empty" note (#334
    finding B2.1) — callers must not draw a health conclusion from an unknown
    table the way they safely can from a known-empty one."""
    if raw is None:
        return [], ["NeighborTable absent"], False
    if not isinstance(raw, list):
        return [], [f"NeighborTable malformed ({type(raw).__name__})"], False
    warnings: list[str] = []
    out: list[Neighbour] = []
    for index, entry in enumerate(raw):
        try:
            out.append(Neighbour(
                ext_address=int(entry["0"]),
                age_s=int(entry["1"]),
                rloc16=int(entry["2"]),
                lqi=int(entry["5"]),
                avg_rssi=_opt_int(entry.get("6")),
                last_rssi=_opt_int(entry.get("7")),
                frame_error_pct=int(entry["8"]),
                message_error_pct=int(entry["9"]),
                rx_on_when_idle=bool(entry["10"]),
                full_thread_device=bool(entry["11"]),
                is_child=bool(entry["13"]),
                ext_is_exact=isinstance(entry["0"], int) and not isinstance(entry["0"], bool),
            ))
        except (TypeError, ValueError, KeyError):
            warnings.append(f"neighbour[{index}]: malformed struct, skipped")
    return out, warnings, True


def _parse_routes(raw: Any) -> tuple[list[Route], list[str]]:
    """``(routes, warnings)`` — same absent-vs-malformed distinction as
    :func:`_parse_neighbours`, named for RouteTable. Unlike the neighbour table,
    nothing downstream needs a ``routes_known`` bool: an absent RouteTable already
    surfaces as ``NodeDiag.router_id is None`` (the ``router_id_unknown`` flag) for
    a router, and as a normal (if route-table-empty) diag for anything else."""
    if raw is None:
        return [], ["RouteTable absent"]
    if not isinstance(raw, list):
        return [], [f"RouteTable malformed ({type(raw).__name__})"]
    warnings: list[str] = []
    out: list[Route] = []
    for index, entry in enumerate(raw):
        try:
            out.append(Route(
                ext_address=int(entry["0"]),
                rloc16=int(entry["1"]),
                router_id=int(entry["2"]),
                next_hop=int(entry["3"]),
                path_cost=int(entry["4"]),
                lqi_in=int(entry["5"]),
                lqi_out=int(entry["6"]),
                age_s=int(entry["7"]),
                allocated=bool(entry["8"]),
                link_established=bool(entry["9"]),
            ))
        except (TypeError, ValueError, KeyError):
            warnings.append(f"route[{index}]: malformed struct, skipped")
    return out, warnings


@dataclass  # pylint: disable=too-many-instance-attributes
class NodeDiag:  # pylint: disable=too-many-instance-attributes
    """One node's ThreadNetworkDiagnostics, parsed from cache or a live read.

    ``read_error`` is only ever set while ``source == "cache"``; a successful live
    read clears it (:mod:`thread_survey`'s ``_live_refresh`` only flips ``source``
    to ``"live"`` on the success path, and every failure path it takes — timeout,
    read error, a re-parse exception — leaves ``source`` at ``"cache"`` instead).
    """

    node_id: int
    name: str
    available: bool
    role: int
    channel: Optional[int]
    network_name: str
    pan_id: Optional[int]
    ext_pan_id: Optional[int]
    partition_id: Optional[int]
    leader_router_id: Optional[int]
    neighbours: list[Neighbour]
    routes: list[Route]
    #: Only the keys actually present on this node (ADR-0003: AttributeList decides;
    #: a rev-2 IKEA node with FeatureMap 0 has none of these).
    counters: dict[str, int]
    source: Literal["cache", "live"] = "cache"
    read_error: Optional[str] = None
    parse_warnings: list[str] = field(default_factory=list)
    #: False when NeighborTable was never cached (None) or came back malformed —
    #: "we don't know", never conflated with a known-empty table (#334, B2.1).
    neighbours_known: bool = True
    #: matter-server's own per-node commissioning/interview timestamps (#344) —
    #: the cache's baseline age. Defaulted so every existing constructor call
    #: (including the handler's) is untouched; populated by
    #: :mod:`thread_survey` from the raw node's own top-level keys, AFTER its
    #: live-refresh pass (see :func:`thread_survey.survey_thread_nodes`'s
    #: docstring for why the order matters: a per-field copy from a
    #: freshly-parsed live diag would otherwise wipe these back to ``None``).
    #: ``thread_survey._parse_timestamp`` is the only PRODUCTION writer and
    #: always returns an aware datetime; :func:`_aware` exists only for
    #: direct writers (tests) that might hand this a naive one (#344 review,
    #: C4). ``date_commissioned`` itself stays parsed-but-unrendered
    #: (issue #344's own scope said "parse both") — deliberate groundwork,
    #: not an oversight.
    date_commissioned: Optional[datetime] = None
    last_interview: Optional[datetime] = None
    #: Unix epoch seconds of the last LIVE (never a priming replay — see
    #: ``device_sync.DeviceSync._on_attribute``) cluster-0x35 attribute_updated
    #: event this plugin has itself observed for this node. In-memory only,
    #: never persisted across a reload (#344).
    last_event_seen: Optional[float] = None
    #: This node's OWN RLOC16, read from the provisional RLOC16 attribute (0x40) and
    #: only when the node's AttributeList advertises it (ADR-0003). No node seen so
    #: far implements it (fixture, 2026-09-01), so this is ``None`` on real data
    #: today — and ``None`` means "unknown", never "no match". It is the FALLBACK
    #: key :func:`build_mesh` uses to recognise an owned device among its router's
    #: child rows (#386), only when no ext-address row was claimed for it:
    #: ``parent.rloc16`` is the PARENT's address and can never equal a child row's.
    own_rloc16: Optional[int] = None
    #: This node's own Thread extended address, from General Diagnostics
    #: NetworkInterfaces' single Thread entry (#386). ``None`` = unknown; any
    #: ambiguity (two Thread entries, wrong length, undecodable) is ``None``.
    own_ext_address: Optional[int] = None

    @property
    def role_name(self) -> str:
        return ROLE_NAMES.get(self.role, f"Unknown({self.role})")

    @property
    def is_router(self) -> bool:
        return self.role in (ROLE_ROUTER, ROLE_LEADER)

    @property
    def router_id(self) -> Optional[int]:
        """This node's own router id, from its RouteTable self-entry.

        Only meaningful for a Router/Leader — a SED/ED/REED has no self-entry, and
        (verified against 0x40 in the fixture, a REED) its RouteTable can otherwise
        contain a row shaped exactly like one, describing a NEIGHBOUR router, not
        itself — hence the role gate. ``Route.is_self`` already requires
        ``not link_established`` (a node is never its own radio neighbour), which
        resolves the one genuine ambiguity seen live (0x34: two rows matched before
        that condition, one of them its own). If candidates still disagree after
        both, this returns ``None`` rather than guess, because a wrong guess would
        merge two different routers under one key in :func:`build_mesh` — and
        :func:`health_flags` emits a ``router_id_unknown`` warning for exactly this
        case, so it is never silent.
        """
        if not self.is_router:
            return None
        candidates = _self_entry_router_ids(self.routes)
        return candidates.pop() if len(candidates) == 1 else None

    @property
    def rloc16(self) -> Optional[int]:
        router_id = self.router_id
        return None if router_id is None else router_id << 10

    @property
    def parent(self) -> Optional[Neighbour]:
        """The neighbour that is this (non-router) node's parent: a full-thread,
        radio-on-when-idle neighbour, preferring one that is not itself our child,
        and — if several remain — the one with the best AverageRssi."""
        preferred = self.parent_candidates
        if not preferred:
            return None
        return max(preferred, key=lambda n: n.avg_rssi if n.avg_rssi is not None else -1000)

    @property
    def parent_candidates(self) -> list[Neighbour]:
        """Every neighbour :attr:`parent` chooses between (same criteria). A sleepy
        device has exactly one; a node that keeps its radio on (REED, MED/FED) hears
        several routers, and then :attr:`parent` is only the best-RSSI guess."""
        if self.is_router:
            return []
        candidates = [n for n in self.neighbours if n.rx_on_when_idle and n.full_thread_device]
        return [n for n in candidates if not n.is_child] or candidates

    @property
    def children(self) -> list[Neighbour]:
        return [n for n in self.neighbours if n.is_child]

    @property
    def best_rssi(self) -> Optional[int]:
        values = [n.rssi for n in self.neighbours if n.rssi is not None]
        return max(values) if values else None


def _path_cost_to_leader(diag: NodeDiag) -> Optional[int]:
    if diag.leader_router_id is None:
        return None
    for route in diag.routes:
        if route.router_id == diag.leader_router_id:
            return route.path_cost
    return None


def _self_entry_router_ids(routes: list[Route]) -> set[int]:
    """Router ids whose RouteTable row is shaped like a self-entry
    (:attr:`Route.is_self`). Shared between :attr:`NodeDiag.router_id` and
    :func:`parse_node_diag`'s ambiguity warning so the two never disagree."""
    return {route.router_id for route in routes if route.is_self}


def _own_ext_address(attributes: Mapping) -> Optional[int]:
    """The node's Thread extended address from General Diagnostics
    NetworkInterfaces (``0/51/0``): the one entry of type 4 (Thread), its
    HardwareAddress (key ``4``, base64 of exactly 8 bytes) read big-endian. Anything
    else — no entry, two Thread entries, wrong length, undecodable — is ``None``;
    this never guesses and never raises (#386)."""
    raw = _attr(attributes, ATTR_NETWORK_INTERFACES, cluster=CLUSTER_GENERAL_DIAG)
    if not isinstance(raw, list):
        return None
    thread = [e for e in raw if isinstance(e, Mapping) and e.get("7") == INTERFACE_TYPE_THREAD]
    if len(thread) != 1:
        return None
    value = thread[0].get("4")
    if not isinstance(value, str):
        return None
    try:
        decoded = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        return None
    if len(decoded) != 8:
        return None
    ext = int.from_bytes(decoded, "big")
    return None if ext in (0, _EXT_ALL_ONES) else ext  # all-zero / all-0xFF: not an identity


def parse_node_diag(  # pylint: disable=too-many-locals
        node_id: int, name: str, available: bool, attributes: Mapping) -> Optional[NodeDiag]:
    """Parse one node's ThreadNetworkDiagnostics attributes into a :class:`NodeDiag`.

    Accepts both key shapes: matter-server's raw "0/53/7" strings and
    ``matter_model.NodeInfo``'s ``(0, 0x35, 7)`` tuples. Returns ``None`` only when
    NO cluster-0x35 key is present at all — a genuine Wi-Fi node, not a Thread node
    whose RoutingRole simply failed to parse (#334 finding B2.3): when any 0x35 key
    exists but RoutingRole itself is missing/unparseable, this still returns a
    :class:`NodeDiag` — role :data:`ROLE_UNSPECIFIED`, ``read_error`` naming the
    problem, so it lands in :attr:`Mesh.unreadable` instead of vanishing. Tolerates
    missing/``None``/malformed fields elsewhere: a malformed neighbour or route
    struct is skipped and noted in ``NodeDiag.parse_warnings`` rather than raising.
    """
    role = _opt_int(_attr(attributes, ATTR_ROUTING_ROLE))
    role_unreadable = False
    if role is None:
        if not _has_thread_cluster_data(attributes):
            return None
        role = ROLE_UNSPECIFIED
        role_unreadable = True

    neighbours, warnings, neighbours_known = _parse_neighbours(_attr(attributes, ATTR_NEIGHBOR_TABLE))
    routes, route_warnings = _parse_routes(_attr(attributes, ATTR_ROUTE_TABLE))
    warnings.extend(route_warnings)

    attribute_list = _attr(attributes, ATTR_ATTRIBUTE_LIST)
    counters: dict[str, int] = {}
    if isinstance(attribute_list, list):
        for attr_id, counter_name in _COUNTER_ATTRS.items():
            if attr_id in attribute_list:
                value = _opt_int(_attr(attributes, attr_id))
                if value is not None:
                    counters[counter_name] = value

    own_rloc16: Optional[int] = None
    if isinstance(attribute_list, list) and ATTR_RLOC16 in attribute_list:
        raw_rloc16 = _attr(attributes, ATTR_RLOC16)
        # A real integer only: ``True`` must not become 1.
        if isinstance(raw_rloc16, int) and not isinstance(raw_rloc16, bool):
            own_rloc16 = raw_rloc16

    if role in (ROLE_ROUTER, ROLE_LEADER):
        self_candidates = _self_entry_router_ids(routes)
        if len(self_candidates) > 1:
            warnings.append(
                f"self-entry ambiguous: router ids {sorted(self_candidates)} all match "
                "NextHop=invalid/PathCost=0/Allocated/LinkEstablished=False"
            )

    return NodeDiag(
        node_id=int(node_id),
        name=name,
        available=bool(available),
        role=role,
        channel=_opt_int(_attr(attributes, ATTR_CHANNEL)),
        network_name=str(_attr(attributes, ATTR_NETWORK_NAME) or ""),
        pan_id=_opt_int(_attr(attributes, ATTR_PAN_ID)),
        ext_pan_id=_opt_int(_attr(attributes, ATTR_EXTENDED_PAN_ID)),
        partition_id=_opt_int(_attr(attributes, ATTR_PARTITION_ID)),
        leader_router_id=_opt_int(_attr(attributes, ATTR_LEADER_ROUTER_ID)),
        neighbours=neighbours,
        routes=routes,
        counters=counters,
        read_error="RoutingRole unreadable" if role_unreadable else None,
        parse_warnings=warnings,
        neighbours_known=neighbours_known,
        own_rloc16=own_rloc16,
        own_ext_address=_own_ext_address(attributes),
    )


@dataclass(frozen=True)
class HealthFlag:
    """One diagnostic finding about a node — never a write, only an observation."""

    node_key: str
    severity: Literal["info", "warn", "bad"]
    code: str
    message: str


def _mesh_key(diag: NodeDiag) -> str:
    return f"node:0x{diag.node_id:X}"


def _router_key(router_id: int) -> str:
    """The mesh key for a router this plugin does not own — a foreign
    ``MeshNode`` created only from what a neighbour/route table says about it."""
    return f"rid:{router_id}"


def _child_key(rloc16: int) -> str:
    """NOTE: the key has no router or row index, so two unclaimed rows with the same
    RLOC16 share a key (and overlap on the page) — pre-existing, left alone.

    The mesh key for an anonymous child identified by its own RLOC16 (only
    used when NONE of a router's children are already attributed to an owned
    device — see :func:`build_mesh`'s ``identified == 0`` branch, B5.2)."""
    return f"child:0x{rloc16:04X}"


def _worst_reading(neighbour: Neighbour) -> tuple[Optional[int], Optional[str]]:
    """The worse (more negative, i.e. weaker) of a neighbour's AverageRssi and
    LastRssi, and which field it came from — used only by the ``weak_link`` health
    check, which needs to catch whichever of the two readings is bad. Either may be
    null; both null returns ``(None, None)``. See the module docstring: this is
    deliberately NOT the same convention as :attr:`Neighbour.rssi` (display)."""
    avg, last = neighbour.avg_rssi, neighbour.last_rssi
    if avg is None and last is None:
        return None, None
    if avg is None:
        return last, "last"
    if last is None:
        return avg, "avg"
    return (last, "last") if last <= avg else (avg, "avg")


def _worst_link_reading(diag: NodeDiag) -> tuple[Optional[int], Optional[str]]:
    """The rssi (and which field) the ``weak_link`` check should judge: the best
    neighbour's worst reading for a router (any one decent link is fine), the
    parent's worst reading for a non-router."""
    if diag.is_router:
        readings = [_worst_reading(n) for n in diag.neighbours]
        readings = [r for r in readings if r[0] is not None]
        return max(readings, key=lambda r: r[0]) if readings else (None, None)
    parent = diag.parent
    return _worst_reading(parent) if parent is not None else (None, None)


_STALE_CACHE_NOTE = (
    "matter-server's cache can be hours stale; a router's neighbour and route tables are never "
    "refreshed by subscription"
)


def health_flags(  # pylint: disable=too-many-branches
        diag: NodeDiag, now: Optional[datetime] = None) -> list[HealthFlag]:
    """Derive health flags for one node. Never raises: every check degrades to
    "no data, no flag" rather than assuming the worst or the best.

    ``now`` (#344) only feeds the ``stale`` flag's age — resolved to the real
    wall clock when omitted (never guessed at write time). :func:`build_mesh`
    threads ``now`` through explicitly; :func:`summary_states` omits it, but
    that is safe only because it then filters out every ``info``-level flag
    (``stale`` is one), so the wall-clock default is never actually
    observable through it — if ``summary_states`` ever stops filtering info
    flags, it must start passing ``now`` too (#344 review, B2).

    Two gates worth calling out (#334 post-review):

    * ``neighbours_known`` (B2.1) — when NeighborTable was never cached or came
      back malformed, this emits ONE ``info`` flag ("neighbour table not yet
      available") instead of ``weak_link``/``single_neighbour``/``no_parent``,
      because "we don't know" and "there is nothing there" must never look the
      same to whoever reads these flags.
    * Non-router with no parent (B5.1 — CRITICAL, previously unreachable: the
      zero-neighbour check lived only inside the router branch) — a SED/ED/REED
      whose NeighborTable is known but empty (or has no full-thread,
      radio-on-when-idle candidate) cannot reach the mesh at all, and used to
      report clean silence rather than ``bad``.
    """
    key = _mesh_key(diag)
    flags: list[HealthFlag] = []

    # Three different facts, three different flags (#369). ``detached`` is a Thread
    # statement: the node's own RoutingRole says it is not attached to a network.
    # Role Unspecified is a different fact — "RoutingRole could not be read" — and
    # gets ``role_unknown`` instead of being mislabelled detached. It stays "bad", the
    # severity the old detached flag gave it, because dropping it would let
    # summary_states report threadHealth "ok" for a node whose role nobody knows.
    if diag.role == ROLE_UNASSIGNED:
        flags.append(HealthFlag(
            key, "bad", "detached",
            f"{diag.name}: detached (Thread role {diag.role_name}) — not attached to the Thread network",
        ))
    if diag.role == ROLE_UNSPECIFIED:
        flags.append(HealthFlag(
            key, "bad", "role_unknown",
            f"{diag.name}: Thread role could not be read / is unspecified — its mesh state is unknown",
        ))
    # ``unreachable`` is a controller statement: matter-server has no working session
    # to the node. It says nothing about Thread attachment, and the Thread data shown
    # for the node is matter-server's cache. Severity stays "bad" — the severity the
    # old detached flag gave an unavailable node — because summary_states turns it
    # into the user-bound ``threadHealth`` state (ADR-0008) and downgrading it would
    # silently stop triggers that watch for "bad"; the code and wording carry the fix.
    if not diag.available:
        # Say only what is known: matter-server's own flag says unavailable. What the
        # Thread data is depends on THIS survey — the #369 reporter saw successful
        # reads while the flag fired, so "the data is cached" is only true for a node
        # that was not live-read.
        if diag.source == "live":
            data_note = "a live read in this survey succeeded anyway"
        else:
            data_note = "the Thread data shown for it is matter-server's cache"
        flags.append(HealthFlag(
            key, "bad", "unreachable",
            f"{diag.name}: unreachable — matter-server marks this node unavailable "
            f"(its controller-side flag, not Thread attachment); {data_note}",
        ))

    if diag.is_router and diag.router_id is None:
        flags.append(HealthFlag(
            key, "warn", "router_id_unknown",
            f"{diag.name}: its router id could not be resolved from its route table; "
            "a 'Router N' box on the map may be this device",
        ))

    if not diag.neighbours_known:
        flags.append(HealthFlag(
            key, "info", "neighbours_unknown", f"{diag.name}: neighbour table not yet available",
        ))
    else:
        rssi, which = _worst_link_reading(diag)
        if rssi is not None:
            label = f"{which}Rssi" if which else "rssi"
            if rssi < RSSI_BAD:
                flags.append(HealthFlag(key, "bad", "weak_link", f"{diag.name}: link at {rssi} dBm ({label})"))
            elif rssi < RSSI_WEAK:
                flags.append(HealthFlag(key, "warn", "weak_link", f"{diag.name}: link at {rssi} dBm ({label})"))

        for neighbour in diag.neighbours:
            if neighbour.frame_error_pct > FRAME_ERROR_HIGH:
                flags.append(HealthFlag(
                    key, "warn", "high_frame_error",
                    f"{diag.name}: {neighbour.frame_error_pct}% frame errors to 0x{neighbour.rloc16:04X}",
                ))

        if diag.is_router:
            neighbour_count = len(diag.neighbours)
            if neighbour_count == 0:
                flags.append(HealthFlag(key, "bad", "single_neighbour", f"{diag.name}: no neighbours"))
            elif neighbour_count == 1:
                flags.append(HealthFlag(key, "warn", "single_neighbour", f"{diag.name}: only one neighbour"))
        elif diag.parent is None:
            flags.append(HealthFlag(
                key, "bad", "no_parent", f"{diag.name}: no parent router — the device cannot reach the mesh",
            ))

    path_cost = _path_cost_to_leader(diag)
    if path_cost is not None and path_cost >= PATH_COST_FAR:
        flags.append(HealthFlag(
            key, "warn", "far_from_leader", f"{diag.name}: {path_cost} hops from the leader",
        ))

    parent_changes = diag.counters.get("parent_changes")
    if parent_changes is not None and parent_changes >= PARENT_CHANGES_HIGH:
        flags.append(HealthFlag(
            key, "warn", "unstable_parent", f"{diag.name}: {parent_changes} parent changes",
        ))

    # Every CACHED node gets the note (#348 review): a sleepy device's snapshot can be
    # hours old, and a router's NeighborTable/RouteTable are changes-omitted, so no
    # subscription ever refreshes them either. A router whose live read FAILED gets
    # wording that says so. Info-level, so summary_states (which drops info flags) —
    # and with it the trigger-bound threadHealth state — is untouched.
    if diag.source == "cache":
        phrase = None
        if diag.last_interview is not None and not diag.is_router:
            # #344 (issue body): the baseline is a LOWER bound, never
            # "accurate as of" — a stale PartitionId has been observed to
            # survive a later interview, so this names when the interview
            # happened, not how fresh the data actually is.
            seconds = ((now or datetime.now(timezone.utc)) - _aware(diag.last_interview)).total_seconds()
            # #344 review, A2: a materially FUTURE interview (clock skew) is
            # unreadable as an age — _age_phrase returns None for it — so this
            # falls back to the no-age wording below rather than claim one.
            phrase = _age_phrase(seconds)
        if diag.is_router and diag.read_error is not None:
            message = (
                f"{diag.name}: cached — the live read failed ({diag.read_error}); its neighbour and route "
                "tables are matter-server's cache, which is not refreshed by subscription and can be stale"
            )
        elif phrase is not None:
            message = f"{diag.name}: cached — baseline interview {phrase}; {_STALE_CACHE_NOTE}"
        else:
            message = f"{diag.name}: cached — {_STALE_CACHE_NOTE}"
        flags.append(HealthFlag(key, "info", "stale", message))

    return flags


@dataclass(frozen=True)
class MeshNode:  # pylint: disable=too-many-instance-attributes
    """One vertex of the mesh: an owned node, a foreign router, or an anonymous
    unidentified child. ``key`` namespaces which: ``node:0x..``, ``rid:N``,
    ``child:0x..`` or ``child:node:0x..#unattributed`` — see the module
    docstring's decision 1 and :func:`build_mesh`'s B5.2 note."""

    key: str
    node_id: Optional[int]
    name: str
    role_name: str
    router_id: Optional[int]
    rloc16: Optional[int]
    foreign: bool
    is_leader: bool
    partition_id: Optional[int]
    children_count: int


@dataclass(frozen=True)
class MeshLink:  # pylint: disable=too-many-instance-attributes
    """One edge of the mesh, from the reporting node's own point of view."""

    a: str
    b: str
    kind: Literal["parent", "router", "child"]
    avg_rssi: Optional[int]
    last_rssi: Optional[int]
    lqi: int
    frame_error_pct: int
    seen_from: str


@dataclass(frozen=True)
class Mesh:  # pylint: disable=too-many-instance-attributes
    """The whole fabric's Thread picture, assembled by :func:`build_mesh`."""

    network_name: str
    channel: Optional[int]
    pan_id: Optional[int]
    #: Sorted distinct non-None partition ids reported by ANY diag (cache or
    #: live) — display-only ("Partition(s)" row); the majority/consensus
    #: reading is ``majority_partition`` below (#334 finding B1.3).
    partition_ids: list[int]
    #: The consensus PartitionId, computed once from the live pool when any
    #: diag is live-sourced, else from all diags — ``None`` on an outright tie
    #: (no majority), never guessed (B1.3 + B3.4).
    majority_partition: Optional[int]
    #: The consensus LeaderRouterId across all diags — ``None`` on a tie.
    majority_leader: Optional[int]
    nodes: list[MeshNode]
    links: list[MeshLink]
    flags: list[HealthFlag]
    unreadable: list[tuple[int, str]]
    disagreements: list[str]
    #: (node_id, message) — per-node parse warnings (B2.5) plus mesh-level notes
    #: with no single owning node_id of their own, e.g. the unattributed-children
    #: note (B5.2), keyed to the reporting router's node_id.
    warnings: list[tuple[int, str]]


def _majority(values: Iterable[int]) -> Optional[int]:
    """The most common value, or ``None`` on an empty input OR an outright tie.

    ``Counter.most_common``'s own tie-break is first-seen order, which would
    silently pick a "winner" that is not one — returning ``None`` here forces
    every caller to say "no majority" instead of asserting a winner that does
    not exist (#334 finding B3.4)."""
    counted = Counter(values)
    if not counted:
        return None
    common = counted.most_common()
    if len(common) > 1 and common[0][1] == common[1][1]:
        return None
    return common[0][0]


def rloc_label(mesh: Mesh, rloc16: int) -> Optional[str]:
    """A human name for ``rloc16`` if some :class:`MeshNode` in ``mesh`` claims
    it, else ``None`` so the caller can fall back to the bare hex (#334 finding
    A2): "to 0x3800" means nothing to a human reading a report or a flag message;
    "to Router 14 (0x3800)" does. The raw rloc is always kept in the caller's own
    formatting, in parentheses — this function only supplies the name half.

    Trimmed at the first " (" — a foreign leader's :attr:`MeshNode.name` already
    carries a "(leader — probably your border router)" suffix, which belongs on
    that node's OWN line (the report's "Foreign routers" section, the page's node
    box) but would blow a 120-char report line's budget repeated on every inline
    mention of it.
    """
    for node in mesh.nodes:
        if node.rloc16 == rloc16:
            return node.name.split(" (", 1)[0]
    return None


_RLOC_TO_PATTERN = re.compile(r"to (0x[0-9A-Fa-f]{4})\b")


def _resolve_rloc_mentions(message: str, nodes: list[MeshNode]) -> str:
    """Rewrite every "to 0xRLOC" in a health-flag message to "to NAME (0xRLOC)"
    when the mesh can name that rloc (#334 finding A2) — post-processed here,
    once the mesh's nodes exist, rather than inside :func:`health_flags` itself,
    which runs per-diag before any mesh (and therefore any name) exists."""
    by_rloc = {node.rloc16: node.name.split(" (", 1)[0] for node in nodes if node.rloc16 is not None}

    def _sub(match: "re.Match[str]") -> str:
        hex_text = match.group(1)
        name = by_rloc.get(int(hex_text, 16))
        return f"to {name} ({hex_text})" if name else match.group(0)

    return _RLOC_TO_PATTERN.sub(_sub, message)


def _worst_of(children: list[Neighbour]) -> Neighbour:
    """The representative child for an aggregated unattributed-children group's
    single displayed link (B5.2): the WORST individual reading among them, so the
    link's colour/label are order-independent — the same result regardless of
    NeighborTable iteration order, unlike picking "whichever came first". Falls
    back to sorting by rloc16 (still deterministic, if arbitrary) when none of
    the excess children has any rssi reading at all."""
    with_reading = [(child, _worst_reading(child)[0]) for child in children]
    have_reading = [(child, value) for child, value in with_reading if value is not None]
    if have_reading:
        return min(have_reading, key=lambda pair: pair[1])[0]
    return min(children, key=lambda child: child.rloc16)


def build_mesh(diags: Iterable[NodeDiag], now: Optional[datetime] = None) -> Mesh:
    # pylint: disable=too-many-locals,too-many-branches,too-many-statements
    """Assemble owned + foreign routers, links, health flags and partition
    disagreements from a set of parsed nodes. Never raises on a partial/degraded
    node — an unresolvable router id, an empty neighbour table or a cache/live
    mismatch all resolve to a flag or a disagreement, never a crash.

    ``now`` (#344) is resolved ONCE here and threaded to every
    :func:`health_flags` call, so every node's ``stale`` age in one report
    agrees with the others — never guessed per-node."""
    diags = list(diags)
    resolved_now = now or datetime.now(timezone.utc)

    network_name, channel, pan_id = "", None, None
    for diag in diags:
        network_name = network_name or diag.network_name
        channel = channel if channel is not None else diag.channel
        pan_id = pan_id if pan_id is not None else diag.pan_id

    live = [d for d in diags if d.source == "live"]
    partition_pool = live or diags
    partition_ids = sorted({d.partition_id for d in diags if d.partition_id is not None})
    majority_partition = _majority(d.partition_id for d in partition_pool if d.partition_id is not None)
    majority_leader = _majority(d.leader_router_id for d in diags if d.leader_router_id is not None)

    owned_key_by_router_id: dict[int, str] = {}
    for diag in diags:
        if diag.router_id is not None:
            owned_key_by_router_id[diag.router_id] = _mesh_key(diag)

    foreign_ids: set[int] = set()
    for diag in diags:
        for neighbour in diag.neighbours:
            if neighbour.router_id not in owned_key_by_router_id:
                foreign_ids.add(neighbour.router_id)
        for route in diag.routes:
            if route.allocated and route.router_id not in owned_key_by_router_id:
                foreign_ids.add(route.router_id)

    def target_key(router_id: int) -> str:
        return owned_key_by_router_id.get(router_id, _router_key(router_id))

    # #386: which of a router's child rows is an owned non-router? Rows are claimed by
    # IDENTITY — (router key, index in that router's ``children``) — never by RLOC16
    # value, so claiming one row can never hide a different row that happens to share
    # its RLOC16. Two keys, strongest first:
    #  1. its own Thread extended address == the row's ext address (exact int
    #     equality; a float or a degenerate 0 / all-ones value never matches; an ext
    #     two owned devices share identifies neither). Claims EVERY row carrying it,
    #     on whichever router lists it — a stale row on an old parent is still it.
    #  2. its own RLOC16 (only if no ext row matched), claiming the ONE row on its
    #     parent router with that RLOC16; two such rows => claim neither.
    # Nothing is claimed on a guess. Whatever stays unclaimed is drawn, and a device
    # that claimed nothing on its CURRENT parent router while that router still has
    # unclaimed rows is reported (see the anonymous-children block).
    router_children = {_mesh_key(d): d.children for d in diags if d.is_router}
    ext_counts = Counter(d.own_ext_address for d in diags if not d.is_router and d.own_ext_address is not None)
    ext_owner = {d.own_ext_address: d for d in diags
                 if not d.is_router and d.own_ext_address is not None and ext_counts[d.own_ext_address] == 1}
    claimed_rows: set[tuple[str, int]] = set()
    node_claims: dict[int, set[tuple[str, int]]] = {}
    for router_key, rows in router_children.items():
        for index, row in enumerate(rows):
            owner = ext_owner.get(row.ext_address) if row.ext_is_exact else None
            if owner is not None:
                claimed_rows.add((router_key, index))
                node_claims.setdefault(owner.node_id, set()).add((router_key, index))
    for diag in diags:
        parent = None if diag.is_router else diag.parent
        if parent is None or diag.own_rloc16 is None or diag.node_id in node_claims:
            continue
        if diag.own_rloc16 >> 10 != parent.router_id:
            continue  # stale own address from before a re-attach: claims nothing
        parent_key = target_key(parent.router_id)
        matches = [i for i, row in enumerate(router_children.get(parent_key, []))
                   if row.rloc16 == diag.own_rloc16]
        if len(matches) == 1:
            claimed_rows.add((parent_key, matches[0]))
            node_claims.setdefault(diag.node_id, set()).add((parent_key, matches[0]))

    links: list[MeshLink] = []
    #: router mesh key -> owned non-router devices attached to it that claimed none of
    #: its rows (#386); reported when the router still has unclaimed rows.
    unmatched_owned: dict[str, list[str]] = {}
    for diag in diags:
        own_key = _mesh_key(diag)
        if diag.is_router:
            for neighbour in diag.neighbours:
                if neighbour.is_child:
                    continue
                links.append(MeshLink(
                    a=own_key, b=target_key(neighbour.router_id), kind="router",
                    avg_rssi=neighbour.avg_rssi, last_rssi=neighbour.last_rssi,
                    lqi=neighbour.lqi, frame_error_pct=neighbour.frame_error_pct, seen_from=own_key,
                ))
        else:
            parent = diag.parent
            if parent is not None:
                parent_key = target_key(parent.router_id)
                links.append(MeshLink(
                    a=own_key, b=parent_key, kind="parent",
                    avg_rssi=parent.avg_rssi, last_rssi=parent.last_rssi,
                    lqi=parent.lqi, frame_error_pct=parent.frame_error_pct, seen_from=own_key,
                ))
                candidates = diag.parent_candidates
                if len(candidates) <= 1:
                    # Unambiguous parent (every sleepy device): it must have claimed a
                    # row on THAT router.
                    if not any(key == parent_key for key, _index in node_claims.get(diag.node_id, ())):
                        unmatched_owned.setdefault(parent_key, []).append(diag.name)
                elif not node_claims.get(diag.node_id):
                    # A device that keeps its radio on hears several routers, so its
                    # parent is only a guess: with no claim anywhere it could belong
                    # to any of them — name it under each candidate router.
                    for candidate_key in dict.fromkeys(target_key(c.router_id) for c in candidates):
                        unmatched_owned.setdefault(candidate_key, []).append(diag.name)

    # Children a router's own NeighborTable reports that no owned SED/ED claims as
    # its parent become anonymous nodes for the excess only — never phantom nodes
    # for children we can already attribute to a real owned device. Excess is
    # computed by row identity (``claimed_rows`` above), not by slicing
    # the first N entries off the list: a positional slice would make "which
    # children count as identified" depend on NeighborTable iteration order,
    # exactly the coin flip this fix exists to remove. Which RLOC becomes which
    # individual "child:0x.." node is only safe to show when NONE of this
    # router's children are attributed yet (identified == 0): the moment even
    # one is, the rest are collapsed into one "N unattributed child(ren)"
    # placeholder instead, because which specific RLOC a future survey matches
    # next is not something this module can promise ahead of time (B5.2).
    anonymous_nodes: list[MeshNode] = []
    mesh_warnings: list[tuple[int, str]] = []
    for diag in diags:
        if not diag.is_router or not diag.children:
            continue
        own_key = _mesh_key(diag)
        claimed_idx = {index for key, index in claimed_rows if key == own_key}
        identified = len(claimed_idx)
        excess = [child for index, child in enumerate(router_children[own_key]) if index not in claimed_idx]
        if not excess:
            continue
        unmatched_names = unmatched_owned.get(own_key, [])
        if unmatched_names:
            mesh_warnings.append((diag.node_id, (
                f"{', '.join(unmatched_names)} attach(es) to this router but could not be told apart from "
                "its child entries by their own address, so may also be drawn once more as an anonymous "
                f"child of {diag.name}"
            )))
        if identified == 0:
            for child in excess:
                child_key = _child_key(child.rloc16)
                anonymous_nodes.append(MeshNode(
                    key=child_key, node_id=None, name=f"Child 0x{child.rloc16:04X}", role_name="Child",
                    router_id=None, rloc16=child.rloc16, foreign=False, is_leader=False,
                    partition_id=None, children_count=0,
                ))
                links.append(MeshLink(
                    a=child_key, b=own_key, kind="child",
                    avg_rssi=child.avg_rssi, last_rssi=child.last_rssi,
                    lqi=child.lqi, frame_error_pct=child.frame_error_pct, seen_from=own_key,
                ))
        else:
            group_key = f"child:{own_key}#unattributed"
            anonymous_nodes.append(MeshNode(
                key=group_key, node_id=None, name=f"{len(excess)} unattributed child(ren)",
                role_name="Child", router_id=None, rloc16=None, foreign=False, is_leader=False,
                partition_id=None, children_count=0,
            ))
            worst = _worst_of(excess)
            links.append(MeshLink(
                a=group_key, b=own_key, kind="child",
                avg_rssi=worst.avg_rssi, last_rssi=worst.last_rssi,
                lqi=worst.lqi, frame_error_pct=worst.frame_error_pct, seen_from=own_key,
            ))
            router_text = diag.router_id if diag.router_id is not None else "?"
            mesh_warnings.append((diag.node_id, (
                f"router {router_text}: {len(excess)} of {len(diag.children)} child entries could not "
                "be matched to an Indigo device; RLOCs not shown because they may belong to a device "
                "already listed"
            )))

    def children_count(key: str) -> int:
        return sum(1 for link in links if link.kind in ("parent", "child") and link.b == key)

    nodes: list[MeshNode] = []
    for diag in diags:
        own_key = _mesh_key(diag)
        router_id = diag.router_id
        nodes.append(MeshNode(
            key=own_key, node_id=diag.node_id, name=diag.name, role_name=diag.role_name,
            router_id=router_id, rloc16=diag.rloc16, foreign=False,
            is_leader=(router_id is not None and router_id == majority_leader),
            partition_id=diag.partition_id, children_count=children_count(own_key),
        ))

    for router_id in sorted(foreign_ids):
        key = _router_key(router_id)
        is_leader = router_id == majority_leader
        suffix = " (leader — probably your border router)" if is_leader else ""
        nodes.append(MeshNode(
            key=key, node_id=None, name=f"Router {router_id}{suffix}", role_name="Router",
            router_id=router_id, rloc16=router_id << 10, foreign=True, is_leader=is_leader,
            partition_id=None, children_count=children_count(key),
        ))

    nodes.extend(anonymous_nodes)

    flags: list[HealthFlag] = []
    for diag in diags:
        flags.extend(health_flags(diag, resolved_now))
    # A2: resolve RLOC mentions in flag messages to names now that ``nodes``
    # exists — health_flags itself runs per-diag before any mesh does.
    flags = [
        HealthFlag(f.node_key, f.severity, f.code, _resolve_rloc_mentions(f.message, nodes))
        for f in flags
    ]

    disagreements: list[str] = []
    if majority_partition is not None:
        for diag in diags:
            if diag.partition_id is not None and diag.partition_id != majority_partition:
                label = "live" if diag.source == "live" else "cached"
                disagreements.append(
                    f"0x{diag.node_id:X} reports partition {diag.partition_id} ({label}); "
                    f"majority is {majority_partition}"
                )
    elif len(partition_ids) > 1:
        # No majority at all (a tie) — every node's reading is listed, since
        # there is no majority for any of them to be an "outlier" from (B3.4).
        for diag in diags:
            if diag.partition_id is not None:
                label = "live" if diag.source == "live" else "cached"
                disagreements.append(f"0x{diag.node_id:X} reports partition {diag.partition_id} ({label})")

    unreadable = [(d.node_id, d.read_error) for d in diags if d.read_error]

    warnings: list[tuple[int, str]] = []
    for diag in diags:
        for parse_warning in diag.parse_warnings:
            warnings.append((diag.node_id, parse_warning))
    warnings.extend(mesh_warnings)

    return Mesh(
        network_name=network_name, channel=channel, pan_id=pan_id,
        partition_ids=partition_ids, majority_partition=majority_partition, majority_leader=majority_leader,
        nodes=nodes, links=links, flags=flags, unreadable=unreadable, disagreements=disagreements,
        warnings=warnings,
    )


def summary_states(diag: NodeDiag) -> dict[str, Any]:
    """The ``matterNode`` Thread states (ADR-0008 — only what a trigger would
    bind to; channel/network/partition live on the mesh report and page instead).

    When :attr:`NodeDiag.neighbours_known` is False, returns ONLY ``threadRole``
    — writing ``threadHealth``/``threadNeighbourCount``/``threadLinkRssi`` from
    an unknown neighbour table would either invent "0 neighbours" or invent
    "ok", and both are worse than leaving the state untouched until priming
    catches up (#334 finding B2.1). Likewise ``threadLinkRssi`` is omitted
    (never written as a sentinel) whenever no rssi reading exists at all, known
    table or not (B2.9) — a magic ``-128`` used to trip numeric triggers.
    """
    if not diag.neighbours_known:
        return {"threadRole": diag.role_name}

    flags = [f for f in health_flags(diag) if f.severity != "info"]
    if any(f.severity == "bad" for f in flags):
        health = "bad"
    elif any(f.severity == "warn" for f in flags):
        health = "warn"
    else:
        health = "ok"

    if diag.is_router:
        rssi = diag.best_rssi
    else:
        parent = diag.parent
        rssi = parent.rssi if parent else None

    states: dict[str, Any] = {
        "threadRole": diag.role_name,
        "threadNeighbourCount": len(diag.neighbours),
        "threadHealth": health,
    }
    if rssi is not None:
        states["threadLinkRssi"] = rssi
    return states


def partition_header_text(mesh: Mesh, diags: Iterable[NodeDiag]) -> str:
    """The "Partition(s)" summary line shared by the event-log report and the
    IWS page (#334 finding A1). The OLD text listed every partition id ever
    seen, which reads as a three-way split even when six of seven nodes agree
    and the outliers are simply stale cache — the exact misreading a live read
    disproved on 2026-09-01. Says "split" only when the disagreement is real:
    either no majority exists at all (a tie), or two-plus LIVE-read nodes
    themselves disagree; a cached node contradicting a live majority is
    staleness, not a split, and is reported as a count instead.
    """
    diags = list(diags)
    live_partition_ids = sorted({
        d.partition_id for d in diags if d.source == "live" and d.partition_id is not None
    })

    if mesh.majority_partition is None:
        if not mesh.partition_ids:
            return "Partition(s): unknown"
        ids = ", ".join(str(p) for p in mesh.partition_ids)
        return (f'Partition(s): split — no majority among {len(mesh.partition_ids)} partitions: {ids}, '
                f'see "Unreadable / stale"')
    if len(live_partition_ids) >= 2:
        ids = ", ".join(str(p) for p in live_partition_ids)
        return (f'Partition(s): split — {len(live_partition_ids)} live-read partitions disagree: {ids}, '
                f'see "Unreadable / stale"')

    leader_text = f"leader router {mesh.majority_leader}" if mesh.majority_leader is not None else "leader unknown"
    disagreement_count = len(mesh.disagreements)
    if disagreement_count:
        return (f"Partition {mesh.majority_partition} ({leader_text}) — {disagreement_count} cached node(s) "
                f'report a different partition, see "Unreadable / stale"')
    return f"Partition {mesh.majority_partition} ({leader_text})"


def _node_lines(diag: NodeDiag, mesh: Mesh, now: datetime) -> list[str]:
    lines = [f"-- {diag.name} (0x{diag.node_id:X}) -- role={diag.role_name} available={diag.available}"]
    # #344 review, B5: named "freshness", not "cache" — the line applies to a
    # LIVE diag too (a live-refreshed non-router still shows its interview
    # baseline), so a bare "cache:" label was wrong for exactly the rows a
    # reader most wants to trust. Same source-word convention as the page's
    # own freshness cell (thread_page._freshness_cell).
    source_word = "live" if diag.source == "live" else "cached"
    lines.append(f"   freshness: {source_word} · {freshness_text(diag, now)}")
    if diag.router_id is not None:
        lines.append(f"   router_id={diag.router_id} rloc16=0x{diag.rloc16:04X}")
    lines.append(f"   partition={diag.partition_id} leader_router_id={diag.leader_router_id}")
    if diag.counters:
        for name, value in sorted(diag.counters.items()):
            lines.append(f"   counter {name}={value}")
    for neighbour in diag.neighbours:
        role = "child" if neighbour.is_child else "peer"
        ext = format_ext_address(neighbour.ext_address)
        name = rloc_label(mesh, neighbour.rloc16)
        target = f"{name} (0x{neighbour.rloc16:04X})" if name else f"0x{neighbour.rloc16:04X}"
        lines.append(
            f"   neighbour {target} ({role}): rssi={neighbour.rssi} lqi={neighbour.lqi} "
            f"frame_err={neighbour.frame_error_pct}% age={neighbour.age_s}s ext={ext}"
        )
    if not diag.neighbours:
        lines.append("   neighbour table: empty" if diag.neighbours_known else "   neighbour table: unknown")
    for warning in diag.parse_warnings:
        lines.extend(_wrapped(f"   ! {warning}", continuation="     "))
    return lines


_REPORT_WIDTH = 120


def _wrapped(text: str, *, continuation: str) -> list[str]:
    """``text`` wrapped to the report's 120-char budget (never truncated); the
    continuation lines carry ``continuation`` as their indent."""
    return textwrap.wrap(text, width=_REPORT_WIDTH, subsequent_indent=continuation,
                         break_long_words=False, break_on_hyphens=False) or [text]


def render_report(mesh: Mesh, diags: list[NodeDiag], *, page_url: Optional[str] = None,
                   now: Optional[datetime] = None) -> list[str]:
    """Event-log lines: header, one block per owned node, foreign routers, then
    FLAGS, then UNREADABLE, then (#339) an optional footer linking the visual
    map. Fixed-width, no colour, kept to <=120 chars/line.

    ``page_url`` is passed in rather than resolved here, keeping this module
    pure (no ``indigo`` import, no I/O — its own module docstring's whole
    point). The only caller is ``diagnostics_menu_mixin.menuReportThreadMesh``
    (via ``HttpApiMixin._iws_page_url``); the IWS Thread page never calls this
    function at all — it renders its own HTML (``thread_page.py``) — so
    omitting ``page_url`` (``None``, the default) is what every other test of
    this function already does, and simply omits the footer line.

    ``now`` (#344) is resolved once, at render time (ages are computed when
    printed, not when surveyed), and threaded to every node block's
    :func:`freshness_text` line.
    """
    resolved_now = now or datetime.now(timezone.utc)
    lines = [
        f"Thread mesh: {mesh.network_name or 'unknown'}  "
        f"channel {mesh.channel if mesh.channel is not None else '?'}  "
        f"PAN {f'0x{mesh.pan_id:04X}' if mesh.pan_id is not None else '?'}",
        partition_header_text(mesh, diags),
    ]

    for diag in diags:
        lines.append("")
        lines.extend(_node_lines(diag, mesh, resolved_now))

    foreign = [n for n in mesh.nodes if n.foreign]
    if foreign:
        lines.append("")
        lines.append("-- Foreign routers --")
        for node in foreign:
            lines.append(f"   {node.name} (router_id={node.router_id}) children={node.children_count}")

    lines.append("")
    lines.append("-- Flags --")
    if mesh.flags:
        for flag in sorted(mesh.flags, key=lambda f: {"bad": 0, "warn": 1, "info": 2}.get(f.severity, 3)):
            lines.extend(_wrapped(f"   [{flag.severity.upper():4s}] {flag.code}: {flag.message}",
                                  continuation="          "))
    else:
        lines.append("   none")

    if mesh.disagreements:
        lines.append("")
        lines.append("-- Partition disagreements --")
        for disagreement in mesh.disagreements:
            lines.append(f"   {disagreement}")

    if mesh.unreadable:
        lines.append("")
        lines.append("-- Unreadable --")
        for node_id, reason in mesh.unreadable:
            lines.extend(_wrapped(f"   0x{node_id:X}: {reason}", continuation="        "))

    if page_url:
        lines.append("")
        lines.append(f"Visual map: {page_url}  (add ?live=1 for a live refresh)")

    return lines
