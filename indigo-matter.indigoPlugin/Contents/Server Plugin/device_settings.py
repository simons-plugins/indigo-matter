"""Edit Device dialog ↔ writable Matter settings (issue #186).

The machinery behind the Device Settings section of a Matter device's Edit
Device dialog: deciding which settings this particular unit can be offered,
seeding the dialog, validating what the user typed, and applying it — plus,
since #190, which of the type's declared device STATES this unit should be
given (:func:`unimplemented_states`, called from ``plugin.getDeviceStateList``).
That last one is not dialog machinery at all; it lives here because it answers
the same question from the same evidence, and the two answers must not drift.

Deliberately Indigo-free and matter-server-free. Everything here takes plain
dicts and injected lookups, so the whole flow — including the case that matters
most, a device that ACKs a write and ignores it — is unit-testable without a
Matter stack, an ``indigo`` module, or the one physical FP300 in the house.
``plugin.py`` holds the thin Indigo-facing callbacks that call in here.

**Why the dialog never reads live.** Opening an Edit Device dialog runs on the
Indigo UI thread, and a read from a sleepy Thread device is seconds (issue
#186). So the dialog is drawn from two cheap sources — the device's Indigo
*states* for current values (kept fresh by the subscription, so they also track
changes made from another ecosystem) and ``device_sync``'s cached limits for
ranges (firmware-fixed structure, which is exactly what a snapshot is good for).
A live read happens in one place only: verifying a write actually landed.
"""
from __future__ import annotations

import asyncio
import json
import threading
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Optional

from matter_client import ATTRIBUTE_TIMEOUT
from matter_handlers.settings import (
    NO_ANSWER,
    Bounds,
    FromAttribute,
    DeviceSetting,
    coerce_value,
    implements,
    settings_for_type,
    verify_write,
)
import protocol
from protocol import MatterWrite

__all__ = [
    "OfferedSetting", "PlannedWrite", "MARKER_YES", "MARKER_NO",
    "offered_settings", "unimplemented_states", "classify_states", "config_ui_values",
    "validate_settings", "planned_writes", "apply_setting",
    "RemovedStateLog", "PrimedLookup", "picker_rows", "edited_settings", "matches_seed", "candidate_edits", "NO_ATTRIBUTE_LIST_REASON",
    "UNREAD_OPTION_ID", "UNREAD_OPTION_LABEL",
]

#: Marker values for the ``hasX`` hidden ConfigUI fields that drive
#: ``visibleBindingValue``. That comparison is a CONTAINS match rather than
#: equality, so these two must never be substrings of one another.
MARKER_YES = "yes"
MARKER_NO = "no"


#: A limits lookup: ``(cluster, attribute) -> raw value or None``. Injected so
#: this module never has to know about device_sync or a node id.
LimitsLookup = Callable[[int, int], Any]

#: Has this device's reading of the setting ``key`` landed this run? A new Integer
#: state is initialised by Indigo to 0 (ADR-0003, #190), so until a reading has been
#: written the state's "0" is Indigo's default and NOT what the device holds. ``None``
#: (a caller that cannot say) means "treat everything as read" - the old behaviour.
PrimedLookup = Callable[[str], bool]


def _is_primed(primed: Optional[PrimedLookup], setting: DeviceSetting) -> bool:
    return True if primed is None else bool(primed(setting.key))


#: Start of the ``on_skip`` reason given when a device has no AttributeList cached for a
#: setting's cluster - which usually means "no reconcile yet", not a fault of the device.
NO_ATTRIBUTE_LIST_REASON = "the device has not reported an AttributeList"

#: The picker row an UNREAD choice setting leads with, and the id that means "leave
#: this alone". Not "" because Indigo rejects an empty list id ("UI dynamic list
#: function returned illegal ID string"; see ``getDeviceFolders``) - so a blank value
#: and this id are treated the same everywhere (:func:`_is_leave_alone`).
UNREAD_OPTION_ID = "unread"
UNREAD_OPTION_LABEL = "Not read from the device yet (leave unchanged)"


def picker_rows(offer: "OfferedSetting", primed: Optional[PrimedLookup],
                current: Any = None, state: Any = None) -> Optional[list]:
    """A choice setting's picker rows, with at most ONE special leading row.

    * unread (or the dialog was seeded with the unread row, even if a reading has
      landed since - the field's own value must always be one of its rows): the
      "not read yet (leave unchanged)" row leads;
    * read and holding the setting's null state (#360, "previous state"): that row
      leads, because it cannot be chosen but the seeded value must match a row;
    * read and holding 0/1/2: neither.

    Never both: a null is a device reading, so an unread setting is not "null". Both
    special rows mean "leave alone". None for a setting that is not a picker.
    """
    seeded_unread = str(current or "").strip() == UNREAD_OPTION_ID
    unread = not _is_primed(primed, offer.setting) or seeded_unread
    rows = offer.setting.option_rows(offer.bounds, None if unread else state)
    if rows is None:
        return None
    if unread:
        return [(UNREAD_OPTION_ID, UNREAD_OPTION_LABEL), *rows]
    return rows


@dataclass(frozen=True)
class OfferedSetting:
    """A setting this specific device can actually be shown, with its bounds."""

    setting: DeviceSetting
    bounds: Bounds


@dataclass(frozen=True)
class PlannedWrite:
    """A setting the user changed, and the value to send."""

    setting: DeviceSetting
    value: int
    previous: Optional[int]


def offered_settings(device_type_id: str, limits: LimitsLookup,
                     attribute_list: Optional[Callable] = None,
                     device_known: bool = True,
                     on_skip: Optional[Callable] = None) -> list[OfferedSetting]:
    """Which of the type's declared settings THIS unit actually offers.

    Two independent gates, and they answer different questions:

    * **Does the device implement the attribute?** Its own AttributeList says
      so. This is the honest capability check and it works for every setting,
      including ones whose bounds are fixed by the spec rather than reported by
      the device. Of four plugs on the dev fabric, two implement OnOff's
      Lighting attributes and two do not — this is what tells them apart.
    * **What values are permitted?** The setting's declared bounds strategy.
      Unresolvable bounds still mean "do not offer", because validating against
      a guessed range is the thing the whole design refuses to do.

    An AttributeList that is missing or unreadable yields *unknown*, not *no* —
    the setting then stands or falls on its bounds alone, which is exactly the
    behaviour that shipped before the list was consulted. Hiding a setting a
    device really has would be as wrong as offering one it lacks.

    ``device_known=False`` means there is no Matter node behind this Indigo
    device yet, and nothing is offered. That has to be explicit: it used to fall
    out of the bounds being unresolvable, which stopped being true the moment a
    setting could take spec-fixed bounds. ``StaticRange``/``EnumValues`` resolve
    with no device at all, so a never-reconciled relay was shown a fully
    populated settings section, could not be saved past validation, and threw
    on the way out.

    ``on_skip(setting, reason)`` receives every setting that was NOT offered and
    why. Without it the caller sees only survivors, so a setting that vanished
    because of a shape change or a partial interview looks exactly like a
    feature that was never built — the shape of both bugs that shipped on this
    branch. This module stays logger-free; the caller decides how loud to be.
    """
    offered: list[OfferedSetting] = []

    def skip(setting, reason):
        if on_skip is not None:
            on_skip(setting, reason)

    for setting in settings_for_type(device_type_id):
        if not device_known:
            skip(setting, "the device has no Matter node yet")
            continue
        listed = attribute_list(setting.cluster) if attribute_list is not None else None
        known = implements(listed, setting.attribute)
        if known is False:
            skip(setting, "the device's AttributeList says it does not implement "
                          f"attribute 0x{setting.attribute:04X}")
            continue
        if known is None and not isinstance(setting.bounds, FromAttribute):
            # No positive evidence from EITHER source. FromAttribute settings
            # still have the limits attribute as evidence, but spec-fixed bounds
            # resolve unconditionally, so "unknown" would silently become
            # "offer it to everything" — including the plugs that demonstrably
            # do not implement it.
            skip(setting, f"{NO_ATTRIBUTE_LIST_REASON} for cluster "
                          f"0x{setting.cluster:04X}, so there is no evidence it "
                          "implements this")
            continue
        bounds = setting.resolve_bounds(limits)
        if bounds is None:
            skip(setting, "its permitted values could not be determined "
                          "(limits attribute missing or unreadable)")
            continue
        offered.append(OfferedSetting(setting, bounds))
    return offered


def classify_states(device_type_id: str,
                    attribute_list: Optional[Callable] = None
                    ) -> tuple[list[DeviceSetting], list[DeviceSetting]]:
    """Classify every setting of the type in ONE pass: ``(absent, unknown)``.

    ``absent`` are the positive NOs (``implements`` is False), ``unknown`` the
    settings nobody could answer yet (cold cache, cluster not captured, list
    unparseable; ``implements`` is None). Unknown is never a reason to withdraw a
    state. A setting that is positively implemented is in neither list.

    Both answers come from ONE read: each cluster's AttributeList is fetched at
    most once for the call, and ``implements`` runs once per setting. The cache
    behind ``attribute_list`` is lock-free and a reconcile on the asyncio thread
    can fill it at any moment, so two separate passes could disagree (a setting
    "unknown" in one and "absent" in the other) and the caller would then
    forget a removal and re-create a state it had just withdrawn.
    """
    fetched: dict = {}

    def listed(cluster):
        if attribute_list is None:
            return None
        if cluster not in fetched:
            fetched[cluster] = attribute_list(cluster)
        return fetched[cluster]

    absent: list[DeviceSetting] = []
    unknown: list[DeviceSetting] = []
    for setting in settings_for_type(device_type_id):
        known = implements(listed(setting.cluster), setting.attribute)
        if known is False:
            absent.append(setting)
        elif known is None:
            unknown.append(setting)
    return absent, unknown


def unimplemented_states(device_type_id: str,
                         attribute_list: Optional[Callable] = None) -> list[DeviceSetting]:
    """Settings whose device state this unit should NOT be given (issue #190).

    Every setting's key doubles as the id of the Indigo state carrying its
    current value, so this answers "which of the type's declared states does
    THIS unit have no business owning?" — the input to ``getDeviceStateList``.

    **Deliberately a weaker test than :func:`offered_settings`, and the
    asymmetry is the point.** Offering a *field* on no evidence is recoverable —
    the user sees something they cannot save, and nothing else breaks. Removing
    a *state* is not: any trigger or control page bound to it breaks silently,
    and unlike a field a state is visible to the whole server. So a state is
    withdrawn only on a positive NO — the device's own AttributeList was read
    and the attribute is absent from it. ``implements`` returning None (never
    reconciled, cluster not captured, list unparseable) keeps the state.

    State lists are built at device start, while AttributeLists are cached at
    reconcile, so there is always a window where nothing is known. Treating that
    window as "absent" would withdraw states a device holds on every launch, so
    this function alone keeps them. It does NOT, by itself, stop a state a
    positive NO already withdrew from being re-created in that window: for that
    ``getDeviceStateList`` also consults :func:`classify_states` (the unknown half
    of the same answer) and the persisted :class:`RemovedStateLog` (issue #402), and declines to re-declare
    a state the device does not hold and a positive NO removed last time.
    """
    return classify_states(device_type_id, attribute_list)[0]


def config_ui_values(device_type_id: str, states: dict, limits: LimitsLookup,
                     values: Optional[dict] = None,
                     attribute_list: Optional[Callable] = None,
                     device_known: bool = True,
                     on_skip: Optional[Callable] = None,
                     primed: Optional[PrimedLookup] = None) -> dict:
    """Seed values for the dialog: markers, current values, range hints.

    Returns only the keys this module owns, for the caller to merge over the
    device's props — the props themselves are never the source of truth for a
    setting (the device is), so each open re-seeds from the live state rather
    than showing back whatever was typed last time.
    """
    out = dict(values or {})
    offered = offered_settings(device_type_id, limits, attribute_list,
                               device_known, on_skip)
    by_key = {o.setting.key: o for o in offered}

    for setting in settings_for_type(device_type_id):
        out[marker_field(setting)] = MARKER_YES if setting.key in by_key else MARKER_NO
        # EVERY setting field is set explicitly. ``values`` starts from the device's
        # saved props, so a field left unset here would carry a value saved by an
        # earlier dialog session straight into this Save - and into a write.
        out[setting.key] = ""
    out["hasAnySetting"] = MARKER_YES if offered else MARKER_NO

    for offer in offered:
        setting = offer.setting
        current = states.get(setting.key)
        if _is_primed(primed, setting):
            # A menu's value must be a string to match its option ids; a text field
            # is a string either way. An unknown current value leaves the field
            # blank rather than inventing a plausible one.
            out[setting.key] = _seed_value(current)
        else:
            # The state holds Indigo's default (0), which looks exactly like a real
            # value. A number field is blank; a picker leads with its "not read" row.
            out[setting.key] = UNREAD_OPTION_ID if setting.is_choice else ""
        if not setting.is_choice:
            out[f"{setting.key}Range"] = setting.describe_range(offer.bounds)
    return out


def _seed_value(current: Any) -> str:
    """Render a state for the dialog.

    Integral values are rendered as ints so that merely opening and saving an
    untouched dialog always revalidates: a float-valued state seeded as "10.0"
    would be rejected by its own numeric validator as "must be a whole number",
    blaming the user for the plugin's own formatting.
    """
    if current is None:
        return ""
    if isinstance(current, bool):
        return str(int(current))
    if isinstance(current, float) and current.is_integer():
        return str(int(current))
    return str(current)


def marker_field(setting: DeviceSetting) -> str:
    """The hidden ConfigUI field gating this setting's visibility.

    ``holdTime`` → ``hasHoldTime``. Mirrors the ids in Devices.xml; the two are
    kept in step by hand because Indigo builds ConfigUI from static XML and
    offers no runtime field injection.
    """
    if setting.key == "sensitivityLevel":
        return "hasSensitivity"  # predates the convention (issue #85's state id)
    return "has" + setting.key[0].upper() + setting.key[1:]


def _is_editing(setting, values: dict) -> bool:
    """Whether *values* carries a value for *setting* the caller should act on.

    False for a field the dialog never rendered, and false for a BLANK one —
    a blank means "leave this alone", never "you must fill this in".
    :func:`config_ui_values` deliberately seeds blank when the device has not
    reported the value yet, so rejecting blank made the Edit Device dialog
    unsavable on a freshly adopted device: the user could not even rename it,
    and the error blamed them for a value the plugin does not know either.

    Shared by :func:`validate_settings` and :func:`planned_writes` because the
    two must agree — a setting one of them skips and the other does not is
    either a value validated and never sent, or one sent and never validated.
    """
    if setting.key not in values:
        return False
    text = str(values.get(setting.key, "")).strip()
    # Blank and the "not read yet" row mean "leave alone"; so does the null row
    # ("previous state", #360): it can never be written, so it is neither validated
    # nor planned. Choosing a real value from it is a different string and IS a change.
    if is_leave_alone(text):
        return False
    return not (setting.null_state is not None and text == str(setting.null_state))


def is_leave_alone(raw: Any) -> bool:
    """Blank, or the "not read yet" picker row: neither is an edit."""
    text = str(raw if raw is not None else "").strip()
    return text in ("", UNREAD_OPTION_ID)


def validate_settings(device_type_id: str, values: dict, limits: LimitsLookup,
                      attribute_list: Optional[Callable] = None,
                      device_known: bool = True, *,
                      states: Optional[dict] = None,
                      primed: Optional[PrimedLookup] = None,
                      seeds: Optional[dict] = None) -> dict:
    """Bounds-check every offered setting. Returns ``{field_id: message}``.

    Synchronous and cheap by design: it runs when the user clicks Save, on the
    Indigo UI thread, and touches nothing but the cached bounds. The actual
    write — which can take seconds against a sleepy device — is deliberately not
    done here; see :func:`apply_setting`.

    A field equal to the value the dialog was seeded with (the device's own, read
    value) is "leave alone", not an edit, and is never rejected: a lock holding a
    value outside our range must not block a Save that changes something else.
    ``seeds`` is what the dialog was seeded with when it opened; a field equal to its
    seed is the user not touching it, even if the device's value has moved since.
    Without a remembered seed the comparison falls back to the current state.
    """
    errors: dict = {}
    for offer in offered_settings(device_type_id, limits, attribute_list, device_known):
        setting = offer.setting
        if not _is_editing(setting, values):
            continue
        if _is_seed(seeds, setting, values):
            continue
        if (seeds is None or setting.key not in seeds) and states is not None \
                and _is_primed(primed, setting) and _unchanged(
                    setting, values.get(setting.key), states.get(setting.key)):
            continue
        value, reason = coerce_value(setting, values.get(setting.key), offer.bounds)
        if value is None:
            errors[setting.key] = reason
    return errors


def planned_writes(device_type_id: str, values: dict, states: dict,
                   limits: LimitsLookup,
                   attribute_list: Optional[Callable] = None,
                   device_known: bool = True,
                   primed: Optional[PrimedLookup] = None,
                   seeds: Optional[dict] = None) -> list[PlannedWrite]:
    """The settings whose value the user actually CHANGED.

    Only changed settings are written. Re-sending an unchanged value on every
    Save would spend a multi-second round trip per setting against a
    battery-powered device to tell it what it already knows — and would turn a
    dialog opened to read a value into a write.
    """
    planned: list[PlannedWrite] = []
    for offer in offered_settings(device_type_id, limits, attribute_list, device_known):
        setting = offer.setting
        if not _is_editing(setting, values):
            continue
        value, _reason = coerce_value(setting, values.get(setting.key), offer.bounds)
        if value is None:
            continue  # validate_settings already refused this; never send it
        # An unread setting's state is Indigo's default, so "previous" is UNKNOWN:
        # any entered value - 0 included - is written and verified.
        if _is_seed(seeds, setting, values):
            continue            # untouched, whatever the device holds now
        previous = _as_int(states.get(setting.key)) if _is_primed(primed, setting) else None
        if (seeds is None or setting.key not in seeds) and previous is not None and previous == value:
            continue
        planned.append(PlannedWrite(setting, value, previous))
    return planned


def _is_seed(seeds: Optional[dict], setting: DeviceSetting, values: dict) -> bool:
    """Is the submitted field what the dialog was seeded with? Numerically for a
    number field ("030" is the seed "30"), by text for a picker."""
    if seeds is None or setting.key not in seeds:
        return False
    typed, seed = str(values.get(setting.key, "")).strip(), str(seeds[setting.key]).strip()
    if typed == seed:
        return True
    if setting.is_choice:
        return False
    typed_int, seed_int = _as_int(typed), _as_int(seed)
    return typed_int is not None and typed_int == seed_int


def matches_seed(setting: DeviceSetting, values: dict, seeds: dict) -> bool:
    """Is the submitted field equal to *seeds*' value for it (numerically for numbers)?"""
    return _is_seed(seeds, setting, values)


def candidate_edits(device_type_id: str, values: dict, limits: LimitsLookup,
                    attribute_list: Optional[Callable], device_known: bool, states: dict) -> list:
    """Offered settings whose submitted field is not blank/leave-alone AND differs from the
    device's CURRENT state value (numerically for numbers): what MIGHT be an edit when no
    seed says what the dialog opened with."""
    return [offer.setting
            for offer in offered_settings(device_type_id, limits, attribute_list, device_known)
            if _is_editing(offer.setting, values)
            and not _unchanged(offer.setting, values.get(offer.setting.key),
                               states.get(offer.setting.key))]


def edited_settings(device_type_id: str, values: dict, limits: LimitsLookup,
                    attribute_list: Optional[Callable] = None, device_known: bool = True,
                    seeds: Optional[dict] = None) -> list:
    """The offered settings the user has really EDITED: not blank, not a leave-alone
    row, and different from what the dialog was seeded with. With no seed nothing can
    be called an edit - the dialog's starting values are unknown."""
    if seeds is None:
        return []
    return [offer.setting
            for offer in offered_settings(device_type_id, limits, attribute_list, device_known)
            if _is_editing(offer.setting, values) and not _is_seed(seeds, offer.setting, values)]


def _unchanged(setting: DeviceSetting, typed: Any, current: Any) -> bool:
    """Is *typed* just the device's own current value, so not an edit at all?

    Numerically for a number field ("00" and " 0 " are the 0 the device holds), by
    text for a picker.
    """
    text = str(typed).strip()
    if text == _seed_value(current):
        return True
    if setting.is_choice:
        return False
    typed_int, current_int = _as_int(text), _as_int(current)
    return typed_int is not None and typed_int == current_int


def _as_int(value: Any) -> Optional[int]:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


async def apply_setting(client: Any, node_id: int, endpoint: int,
                        plan: PlannedWrite, *,
                        sleep: Callable = asyncio.sleep,
                        retry_delay: float = 2.0,
                        timeout: float = ATTRIBUTE_TIMEOUT,
                        on_observed: Optional[Callable] = None,
                        on_cause: Optional[Callable] = None,
                        bounds: Optional[Bounds] = None) -> tuple[bool, str]:
    """Write a setting and PROVE it landed. Returns ``(ok, message)``.

    Success means one thing only: a subsequent read returns the value we asked
    for. An ACK is not evidence — Aqara firmware acknowledges writes it then
    ignores — so this never reports success on the strength of the write alone.

    Both legs get one retry, because the failure being guarded against is a
    sleepy Thread device missing its poll window, not a device refusing. The
    write retry is safe to repeat: setting an attribute to a value is
    idempotent, so a write that timed out but actually landed costs nothing on
    the second attempt. A read that never answers is reported as a FAILURE with
    wording that says the outcome is unknown, rather than as a success — an
    unproven write reported as applied is the one outcome that makes the whole
    verification pointless.
    """
    setting = plan.setting
    write = MatterWrite(int(node_id), int(endpoint), setting.cluster,
                        setting.attribute, plan.value)

    # BOTH legs get the attribute timeout. The write used to fall through to
    # MatterClient.write's 5s default while only the read-back got 30s — on the
    # sleepy Thread device this feature targets (~9.5s poll interval) that
    # reported healthy hardware as "could not be sent", the exact false verdict
    # the whole design exists to prevent, and it returned before ever reading
    # back to find out the write had landed.
    last_error: Optional[Exception] = None
    refusal: Optional[str] = None
    check_fault: Optional[str] = None
    for attempt in (1, 2):
        try:
            refusal, check_fault = _refusal_detail(await client.write(write, timeout=timeout))
            last_error = None
            break
        except Exception as exc:  # pylint: disable=broad-except
            # retried below, reported if final
            #
            # Absorbing: any transport or timeout failure of the SEND. Safe —
            # structurally, not by luck — because a send error is not evidence
            # about device state (a timeout can land after the device accepted
            # the write), so it is kept in `last_error` and disclosed in the
            # final verdict, and success is only ever declared by the
            # read-back below. A swallowed write failure therefore cannot be
            # reported as applied.
            last_error = exc
            if attempt == 1:
                await sleep(retry_delay)
    # A failed write is NOT evidence the setting is unchanged. A timeout can
    # land after matter-server or the device accepted it — which is the same
    # argument that justifies the long timeout above, so returning "the setting
    # was not changed" here would contradict it and assert an outcome nothing
    # verified. Fall through to the read-back and let the device answer; if the
    # transport really is down the read fails too and it is reported as
    # unconfirmed, which is the honest verdict.

    read_back: Any = NO_ANSWER
    read_error: Optional[Exception] = None
    for attempt in (1, 2):
        try:
            read_back = await client.read(int(node_id), int(endpoint),
                                          setting.cluster, setting.attribute,
                                          timeout=timeout)
            read_error = None
            break
        except Exception as exc:  # pylint: disable=broad-except
            # an unreadable verify is a failure, below
            #
            # Absorbing: any failure of the verification READ. Safe because it
            # is stored in `read_error` and reported as an unconfirmed failure
            # naming it, while `read_back` stays the NO_ANSWER sentinel so
            # nothing downstream can mistake the absence for a value. An
            # unproven write reported as applied is the one outcome that would
            # make the whole verification pointless.
            read_back = NO_ANSWER
            read_error = exc
            if attempt == 1:
                await sleep(retry_delay)

    # Hand the caller what the device ACTUALLY holds, when it said anything
    # readable. On a mismatch this is the authoritative value, and recording it
    # is what stops the dialog re-seeding a value the device never adopted.
    if on_observed is not None and read_back is not NO_ANSWER:
        try:
            on_observed(None if read_back is None else int(read_back))
        except (TypeError, ValueError):
            pass  # unreadable: verify_write below reports it; nothing to record

    ok, reason = verify_write(setting, plan.value, read_back, bounds)
    if ok:
        if last_error is not None:
            # The send errored and the value is on the device anyway — exactly
            # the case that made "could not be sent" a lie.
            return True, (f"{setting.label} is now {setting.value_text(plan.value, bounds)} "
                          f"(the send reported an error — {last_error} — but the "
                          f"device holds the new value).")
        if refusal is not None:
            # The device already held the value, so the write's refusal changed nothing; say
            # so rather than hide it (issue #401). Mutually exclusive with `last_error`.
            return True, (f"{setting.label} is now {setting.value_text(plan.value, bounds)} (the device "
                          f"answered the write with a refusal, {refusal}; it already held this value).")
        return True, reason or f"{setting.label} is now {setting.value_text(plan.value, bounds)}."
    if on_cause is not None:
        on_cause(_short_cause(setting, plan.value, read_back, last_error, bounds, refusal))
    if refusal is not None and _is_plain_mismatch(read_back, plan.value):
        # The write was ANSWERED with a refusal and the device still holds its old value
        # (issue #401). The read-back stays the authority on success; this only says what
        # the device answered.
        reason = (f"{setting.label} was NOT applied - the device refused the write ({refusal}). "
                  f"It still reports {setting.value_text(int(read_back), bounds)} "
                  f"after being asked for {setting.value_text(plan.value, bounds)}.")
    elif refusal is not None:
        reason = f"{reason} The write itself was refused ({refusal})."
    if last_error is not None:
        if _is_plain_mismatch(read_back, plan.value) and not isinstance(
                last_error, (TimeoutError, asyncio.TimeoutError)):
            # The send FAILED (not merely timed out) AND the device still holds its
            # old value: that is a refusal, not firmware that acknowledges a write and ignores it.
            reason = (f"{setting.label} was NOT applied - the device refused the value: "
                      f"{last_error}. It still reports {setting.value_text(int(read_back), bounds)} "
                      f"after being asked for {setting.value_text(plan.value, bounds)}.")
        else:
            reason = f"{reason} The send also failed: {last_error}."
    if check_fault is not None:
        reason = f"{reason} The write's answer could not be checked ({check_fault})."
    if read_error is not None:
        # The write leg names its error; this one used to discard the exception
        # entirely, so a timeout, a dead socket and a protocol error all read as
        # one generic sentence. For a feature whose whole job is saying what
        # really happened, that is self-defeating.
        reason = f"{reason} (read-back failed: {read_error})"
    return False, reason


def _refusal_detail(result: Any) -> tuple[Optional[str], Optional[str]]:
    """``(refusal, check_fault)`` for a write's answer.

    ``refusal`` is what the answer says when it is a refusal (``"Status 136"``), else ``None``.
    ``check_fault`` is the text of an exception the classifier itself raised, else ``None``.
    The settings path's verdict comes from the read-back, so a fault in the classifier costs
    only extra wording, never the verdict; this module has no logger, so the fault is
    returned for the failure reason to carry rather than dropped.
    """
    try:
        outcome, detail = protocol.classify_write_result(result)
    except Exception as exc:  # pylint: disable=broad-except
        # Absorbing: a bug in our own classifier. Safe because success is only ever declared by
        # the read-back, and the exception text is returned to be shown in the failure reason.
        return None, str(exc) or type(exc).__name__
    return (detail if outcome == protocol.WRITE_REFUSED else None), None


def _short_cause(setting: DeviceSetting, intended: int, read_back: Any, send_error: Any,
                 bounds: Optional[Bounds] = None, refusal: Optional[str] = None) -> str:
    """One short phrase for why a write failed, for the ``settingsError`` state.

    No ``;`` (the state joins several failures with it) and no newlines.
    """
    if read_back is NO_ANSWER:
        cause = f"the device did not confirm {setting.value_text(intended, bounds)}"
    elif read_back is None:
        cause = f"the device answered with no value after {setting.value_text(intended, bounds)}"
    elif _is_plain_mismatch(read_back, intended):
        if refusal is not None:
            cause = f"the device rejected {setting.value_text(intended, bounds)} ({refusal})"
        elif send_error is not None and not isinstance(send_error, (TimeoutError, asyncio.TimeoutError)):
            cause = f"the device rejected {setting.value_text(intended, bounds)}"
        else:
            cause = f"the device ignored the change (still {setting.value_text(int(read_back), bounds)})"
    else:
        cause = f"the device answered with something unreadable after {setting.value_text(intended, bounds)}"
    if refusal is not None and not _is_plain_mismatch(read_back, intended):
        cause = f"{cause} (the write was refused: {refusal})"
    return cause.replace(";", ",").replace("\n", " ")


def _is_plain_mismatch(read_back: Any, intended: int) -> bool:
    """A readable, numeric read-back that differs from what was asked for."""
    if read_back is NO_ANSWER or read_back is None:
        return False
    try:
        return int(read_back) != intended
    except (TypeError, ValueError):
        return False


class RemovedStateLog:
    """Which device's state-removal ANSWER was last reported (issue #312).

    ``getDeviceStateList`` (``plugin.py``) filters a device's declared states
    down to what its AttributeList says it implements, and it is right to do
    that on EVERY rebuild — Indigo calls it as a filter each time, and the
    cache the answer is drawn from can have changed. Only the LOGGING should
    happen once per distinct answer, not once per evaluation: the first time a
    device's removed-set is seen, and again only if that set later changes.

    Same pluginPrefs-blob shape as ``settings_report.SurveyLog`` and
    ``device_sync.NodeDeviceTombstones`` (deliberately not unified with them —
    assessed and rejected in the 2026-08-25 refactor; see those two classes'
    docstrings). Keyed on the Indigo device id rather than a node/endpoint
    pair: ``getDeviceStateList`` is handed the Indigo device, and a device
    whose backing node/endpoint is reassigned is a new question anyway.

    **Keyed on the ANSWER, not just the device.** The stored value is a
    fingerprint of the removed-set (:meth:`fingerprint`), not a boolean
    "already logged" flag — so a device that later loses a DIFFERENT state
    still logs, exactly as a device losing its first state does.

    A blob that will not parse starts empty rather than raising, so a bad blob
    cannot stop a device building its state list. The cost of a wrong or unsaved
    log is one duplicate INFO line on the next rebuild AND, since issue #402, the
    entry also decides whether a state removed last run is re-created at a cold
    start: a lost entry also costs one re-creation of that state and a moved
    ``lastSuccessfulComm`` on the next restart.
    """

    def __init__(self, save: Optional[Callable[[str], None]] = None) -> None:
        self._last: dict[str, str] = {}
        self._save = save
        self._lock = threading.RLock()

    def load(self, blob: Any) -> None:
        """Replace the log from a stored JSON string (or anything unusable)."""
        parsed: dict[str, str] = {}
        if isinstance(blob, str) and blob.strip():
            try:
                raw = json.loads(blob)
                if isinstance(raw, dict):
                    parsed = {str(k): str(v) for k, v in raw.items()}
            except (TypeError, ValueError):
                parsed = {}
        with self._lock:
            self._last = parsed

    def to_json(self) -> str:
        with self._lock:
            return json.dumps(self._last, separators=(",", ":"), sort_keys=True)

    @staticmethod
    def fingerprint(removed: Iterable[str]) -> str:
        """A stable, order-independent answer for a removed-key set."""
        return ",".join(sorted(set(removed)))

    def last_removed(self, dev_id: Any) -> set[str]:
        """The removed keys last recorded for this device (issue #402).

        Empty when nothing is recorded or the stored fingerprint is unusable.
        """
        with self._lock:
            stored = self._last.get(str(int(dev_id)), "")
        return {key for key in str(stored).split(",") if key}

    def should_log(self, dev_id: Any, fingerprint: str) -> bool:
        """Has this device's removed-set changed since it was last logged?

        True the first time a device is asked about (nothing recorded yet),
        matching the issue #312 requirement that the first occurrence always
        logs.
        """
        with self._lock:
            return self._last.get(str(int(dev_id))) != fingerprint

    def record(self, dev_id: Any, fingerprint: str) -> None:
        """Remember that this answer has been logged, and persist."""
        with self._lock:
            self._last[str(int(dev_id))] = fingerprint
        self._persist()

    def forget(self, dev_id: Any) -> None:
        """Drop a device's entry.

        Called for a deleted device (``plugin.deviceDeleted``) and, since issue
        #402, for a live one whose every answer is known and nothing is removed
        (``plugin._forget_stale_removals``).

        Indigo device ids are not reused the way Matter node ids are, but
        without this every deleted device's entry would sit in ``pluginPrefs``
        forever — unbounded growth for bookkeeping about a device that no
        longer exists.
        """
        with self._lock:
            existed = self._last.pop(str(int(dev_id)), None) is not None
        if existed:
            self._persist()

    def _persist(self) -> None:
        if self._save is None:
            return
        try:
            self._save(self.to_json())
        except Exception:  # pylint: disable=broad-except
            # bookkeeping must never sink a device rebuild
            # Deliberately silent here, same reasoning as SurveyLog._persist
            # (issue #308): the caller supplies the save hook and logs there.
            # A failed save costs one repeated INFO line on the next rebuild
            # and, since issue #402, possibly one re-creation of a removed
            # state (and a moved lastSuccessfulComm) on the next restart,
            # which is still a better outcome than an exception escaping
            # into getDeviceStateList.
            pass
