"""M0 acceptance: the plugin module imports and its XML wiring is consistent.

Validates that every CallbackMethod referenced in Actions.xml / MenuItems.xml
exists on the Plugin class, and that all bundle XML is well-formed. This catches
the classic "renamed a handler but not the XML" breakage before it reaches Indigo.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

import device_settings

# Writes to a state Devices.xml does not declare fail here as they do on a live server (#391).
pytestmark = pytest.mark.usefixtures("strict_device_states")

BUNDLE = (
    Path(__file__).parent.parent
    / "indigo-matter.indigoPlugin"
    / "Contents"
)
SERVER_PLUGIN = BUNDLE / "Server Plugin"

XML_FILES = [
    BUNDLE / "Info.plist",
    SERVER_PLUGIN / "Devices.xml",
    SERVER_PLUGIN / "Actions.xml",
    SERVER_PLUGIN / "MenuItems.xml",
    SERVER_PLUGIN / "PluginConfig.xml",
    SERVER_PLUGIN / "Events.xml",
]


@pytest.fixture
def plugin_cls(mock_indigo_base):
    import importlib

    import plugin as plugin_module
    importlib.reload(plugin_module)
    return plugin_module.Plugin


@pytest.mark.parametrize("xml_path", XML_FILES, ids=lambda p: p.name)
def test_bundle_xml_is_well_formed(xml_path):
    assert xml_path.exists(), f"missing {xml_path}"
    ET.parse(xml_path)  # raises on malformed XML


def _callback_methods(xml_path: Path) -> list[str]:
    root = ET.parse(xml_path).getroot()
    return [el.text.strip() for el in root.iter("CallbackMethod") if el.text]


def test_action_callbacks_exist_on_plugin(plugin_cls):
    for method in _callback_methods(SERVER_PLUGIN / "Actions.xml"):
        assert hasattr(plugin_cls, method), f"Actions.xml references missing method {method}()"


def test_menu_callbacks_exist_on_plugin(plugin_cls):
    for method in _callback_methods(SERVER_PLUGIN / "MenuItems.xml"):
        assert hasattr(plugin_cls, method), f"MenuItems.xml references missing method {method}()"


def test_core_lifecycle_methods_present(plugin_cls):
    for method in (
        "startup", "shutdown", "runConcurrentThread",
        "deviceStartComm", "deviceStopComm",
        "actionControlDevice", "actionControlSensor", "actionControlThermostat",
        "closedPrefsConfigUi",
    ):
        assert hasattr(plugin_cls, method), f"Plugin missing lifecycle method {method}()"


def test_http_handlers_present(plugin_cls):
    for handler in ("http_status", "http_commission", "http_decommission", "http_diagnostics"):
        assert hasattr(plugin_cls, handler), f"Plugin missing IWS handler {handler}()"


def test_info_plist_bundle_id_and_version(plugin_cls):
    root = ET.parse(BUNDLE / "Info.plist").getroot()
    # plist: <dict> of alternating <key>/<value> — collect into a map
    d = root.find("dict")
    pairs = {}
    key = None
    for child in d:
        if child.tag == "key":
            key = child.text
        elif key is not None:
            pairs[key] = child.text
            key = None
    assert pairs["CFBundleIdentifier"] == "com.simons-plugins.indigo-matter"
    assert pairs["PluginVersion"]  # present and non-empty


def test_dynamic_list_methods_exist_on_plugin(plugin_cls):
    """<List class="self" method="..."> references are invisible to the
    CallbackMethod checks above; a renamed list method ships a silently
    empty picker. Validate them across all bundle XML."""
    checked = 0
    for xml_path in XML_FILES:
        if xml_path.suffix != ".xml":
            continue
        root = ET.parse(xml_path).getroot()
        for el in root.iter("List"):
            if el.get("class") == "self" and el.get("method"):
                checked += 1
                assert hasattr(plugin_cls, el.get("method")), \
                    f"{xml_path.name} references missing list method {el.get('method')}()"
    assert checked >= 2  # getFabricBackups + getMatterNodes at minimum


# ---------------------------------------------------------------------------
# issue #134 — the Plugins ▸ Matter menu's five sections
# ---------------------------------------------------------------------------

MENU_SECTIONS = [
    # 1 · Matter devices Indigo controls — the two read-only diagnostics
    # (issue #191) live here, beside the devices they describe, rather than
    # with the plumbing further down.
    ["Commission device by setup code (advanced)…",
     "Share a Matter device with another ecosystem…",
     "Decommission Matter device…",
     "Replace a Matter node…",
     "Report settable Matter settings…",
     "Explore Matter attributes (advanced)…",
     "Report Thread mesh…"],
    # 2 · Matter devices Indigo publishes
    ["Manage Matter Exports…",
     "Pair Matter Bridge…",
     "Unpair an Ecosystem…"],
    # 3 · the Matter controller (matter-server)
    ["Install/update the Matter controller (matter-server)",
     "Restart the Matter controller",
     "Reinstall the Matter controller (clean)…",
     "Open the Matter controller log…"],
    # 4 · the Matter bridge node
    ["Install/update the Matter bridge",
     "Reinstall the Matter bridge (clean)…",
     "Stop the Matter bridge…"],
    # 5 · backup and recovery
    ["Back up the Matter fabric…",
     "Restore a fabric backup…",
     "Rebuild Matter Endpoint Map…",
     "Migrate an exported accessory…",
     "Recreate Matter node devices…",
     "Reset Matter Bridge Pairings…"],
]


def _menu_items():
    return ET.parse(SERVER_PLUGIN / "MenuItems.xml").getroot().findall("MenuItem")


def _menu_sections() -> list[list[str]]:
    """MenuItems.xml split on its separators.

    A separator is an EMPTY, self-closing ``<MenuItem id="…"/>`` — undocumented
    (the canonical reference lists ``<Name>`` as required) but what Perceptive
    Automation's own bundled plugins use.
    """
    sections: list[list[str]] = [[]]
    for item in _menu_items():
        name = item.findtext("Name")
        if name is None:
            sections.append([])
        else:
            sections[-1].append(name)
    return sections


def test_menu_is_grouped_into_the_documented_sections():
    """The ORDER is the change (#134), so the order is what is asserted.

    A membership-only check would pass just as happily with all sixteen items
    back in one flat list, which is the state this exists to prevent.
    """
    assert _menu_sections() == MENU_SECTIONS


def test_the_two_install_items_are_separated():
    """#134: 'Install/update the Matter controller (matter-server)' and
    'Install/update the Matter bridge' sat eleven apart in one flat list and
    were clicked for one another live — reinstalling the inbound controller
    when the outbound bridge was meant. They are separately versioned,
    separately installed npm packages, so they must not share a section."""
    sections = _menu_sections()
    controller = next(i for i, s in enumerate(sections)
                       if "Install/update the Matter controller (matter-server)" in s)
    bridge = next(i for i, s in enumerate(sections)
                  if "Install/update the Matter bridge" in s)
    assert controller != bridge


def test_separators_carry_nothing_but_a_unique_id():
    """Give a separator a <Name> and it becomes a clickable item that does
    nothing; give it a CallbackMethod and the wiring test above starts
    demanding a method that should not exist."""
    separators = [i for i in _menu_items() if i.findtext("Name") is None]
    assert len(separators) == len(MENU_SECTIONS) - 1
    for sep in separators:
        assert sep.get("id"), "a separator still needs an id"
        assert list(sep) == [], f"separator {sep.get('id')} must be empty"


def test_every_menu_item_id_is_unique():
    ids = [i.get("id") for i in _menu_items()]
    assert len(ids) == len(set(ids)), f"duplicate MenuItem ids: {ids}"


def test_relay_devices_do_not_redefine_native_onoffstate():
    """onOffState is native to the relay base type — redefining it in <States>
    makes Indigo reject the device ("native state keys cannot be overriden").
    Scoped to type="relay" only: sensor types (motion/contact/smoke) legitimately
    declare a custom onOffState because they set no SupportsOnState."""
    root = ET.parse(SERVER_PLUGIN / "Devices.xml").getroot()
    offenders = [
        dev.get("id")
        for dev in root.iter("Device")
        if dev.get("type") == "relay"
        and any(s.get("id") == "onOffState" for s in dev.iter("State"))
    ]
    assert not offenders, f"relay-type devices must not redefine native onOffState: {offenders}"


# ---------------------------------------------------------------------------
# issue #204 / ADR-0008 — the synthetic matterNode device type
# ---------------------------------------------------------------------------

def _device_element(device_type_id):
    root = ET.parse(SERVER_PLUGIN / "Devices.xml").getroot()
    for device in root.findall("Device"):
        if device.get("id") == device_type_id:
            return device
    raise AssertionError(f"no <Device id={device_type_id!r}> in Devices.xml")


def test_matter_node_device_exists_as_custom_type():
    dev = _device_element("matterNode")
    assert dev.get("type") == "custom"


def test_matter_node_is_the_only_type_with_allowUserCreation_false():
    """Both carry ``allowUserCreation="false"`` for the same reason, on
    opposite directions of the plugin: ``matterNode`` is only ever created by
    ``device_sync`` (inbound — a user-created one would have no Matter node
    behind it, ADR-0008); ``matterBridgeHealth`` is only ever created by
    ``export_bridge`` (outbound — a user-created one would have no bridge
    node behind it, issue #286). No other type should ever gain this
    attribute without a matching "only the plugin creates this" story."""
    root = ET.parse(SERVER_PLUGIN / "Devices.xml").getroot()
    no_creation = [
        dev.get("id") for dev in root.findall("Device")
        if dev.get("allowUserCreation") == "false"
    ]
    assert no_creation == ["matterNode", "matterBridgeHealth"], (
        "expected only matterNode/matterBridgeHealth to carry "
        f"allowUserCreation=\"false\", got {no_creation}")


def test_every_endpoint_device_type_has_a_role_label():
    """Issue #204 stage 2: an endpoint device's name is "<base> - <Role>", and
    the bare base is the NODE device's name. A type missing from
    ``_ROLE_LABELS`` silently falls back to the bare base on a single-endpoint
    node and then collides with its own node device — so a new device class
    shipping without a label must fail here, not in the field.

    ``matterBridgeHealth`` is excluded alongside ``matterNode``: it is an
    OUTBOUND device (issue #286, created by ``export_bridge``), never part of
    ``device_sync``'s inbound node/endpoint reconciliation or its role-suffix
    naming scheme at all.
    """
    import device_sync
    root = ET.parse(SERVER_PLUGIN / "Devices.xml").getroot()
    declared = ({dev.get("id") for dev in root.findall("Device")}
                - {"matterNode", "matterBridgeHealth"})
    missing = sorted(declared - set(device_sync._ROLE_LABELS))
    assert not missing, f"device types with no role suffix in _ROLE_LABELS: {missing}"


def test_matter_node_configui_has_the_identity_fields():
    fields = _device_config_fields("matterNode")
    for field_id in ("nodeId", "endpointId", "vendorName", "productName", "softwareVersion"):
        assert field_id in fields, f"matterNode ConfigUI missing <Field id={field_id!r}>"
        assert fields[field_id].get("readonly") == "yes", f"{field_id} must be readonly"
    # vendorName/productName are creation-time props only, never states —
    # unlike softwareVersion, which is both.
    assert "nodeLabel" not in fields, "nodeLabel is state-only, not a ConfigUI field"


def test_matter_node_states_are_the_deliberately_short_list():
    """ADR-0007: a shipped State is permanent, so only values that CAN change
    are declared — vendorName/productName are NOT here (props only).
    curEnergyLevel/accumEnergyTotal joined once ep-0 energy attribution
    shipped (issue #204's final stage) — same ids matterEnergyMeter already
    declares, deliberately permanent for the same reason. The four Thread
    states (issue #334) are the trigger-worthy subset of ThreadNetworkDiagnostics
    — role, link RSSI, neighbour count, health verdict. Channel, network name
    and partition id were deliberately NOT declared: they belong on the mesh
    report/page, and the partition id in particular is the value matter-server's
    cache reported stale for sleepy devices, so a state would invite triggers on
    a wrong number. Written only for Thread nodes; blank on Wi-Fi nodes."""
    assert _device_state_ids("matterNode") == {
        "nodeLabel", "softwareVersion", "batteryLevel", "reachable",
        "curEnergyLevel", "accumEnergyTotal",
        "threadRole", "threadLinkRssi", "threadNeighbourCount", "threadHealth",
    }


def test_matter_node_battery_level_state_is_an_integer():
    """The reserved Indigo state name, used deliberately (ADR-0008) so a
    future group-root device inherits Indigo's native battery-property
    behaviour for free."""
    dev = _device_element("matterNode")
    states = {s.get("id"): s for s in dev.find("States").findall("State")}
    assert states["batteryLevel"].findtext("ValueType") == "Integer"


def test_matter_node_reachable_is_the_display_state():
    dev = _device_element("matterNode")
    assert dev.findtext("UiDisplayStateId") == "reachable"


def test_matter_node_has_no_declared_settings():
    """Node-level settings are future work (ADR-0008 correction to ADR-0002's
    aside) — this PR does not add any."""
    from matter_handlers.settings import settings_for_type
    assert settings_for_type("matterNode") == []


def test_matter_node_is_not_meter_capable():
    """curEnergyLevel/accumEnergyTotal are declared unconditionally (custom
    types get no auto states from Supports* props), so matterNode must NOT
    join _METER_CAPABLE_TYPES: that frozenset only gates whether
    _reassert_capability_props re-stamps SupportsPowerMeter/SupportsEnergyMeter
    props, and matterNode's declared state list is static — stamping those
    props on it would rebuild state lists pointlessly (issue #204's final
    stage)."""
    import device_sync
    assert "matterNode" not in device_sync._METER_CAPABLE_TYPES


def test_matter_node_configui_has_the_survey_summary_field():
    fields = _device_config_fields("matterNode")
    assert "lastSurveySummary" in fields
    assert fields["lastSurveySummary"].get("readonly") == "yes"


# ---------------------------------------------------------------------------
# issue #286 — the matterBridgeHealth device type
# ---------------------------------------------------------------------------

def test_bridge_health_device_exists_as_custom_type():
    dev = _device_element("matterBridgeHealth")
    assert dev.get("type") == "custom"


def test_bridge_health_states_match_what_export_bridge_actually_writes():
    """review finding 6b (extended by issue #288's fabric slots and issue #379's export states):
    `bridge_health.BridgeHealthReporter._write_health_state` writes `subscriptionHealth`/
    `churnDetail` plus the ten `fabric<N>Name`/`fabric<N>Health` slot keys, and
    `_apply_export_failures` writes `exportFailures`/`exportFailuresDetail` as its own, separate
    call. Devices.xml must declare exactly those fourteen: no more (ADR-0007: a shipped state is
    permanent) and no fewer (a key the code writes but Devices.xml never declared would not exist
    on the live device at all, and the write would be silently discarded)."""
    import export_bridge
    # issue #379: `BridgeHealthReporter._apply_export_failures` writes these two as its own call.
    expected = {"subscriptionHealth", "churnDetail", "exportFailures", "exportFailuresDetail"}
    for slot in range(1, export_bridge.FABRIC_SLOT_COUNT + 1):
        expected.add(export_bridge._fabric_slot_key(slot, "Name"))
        expected.add(export_bridge._fabric_slot_key(slot, "Health"))
    assert _device_state_ids("matterBridgeHealth") == expected


def test_export_failures_states_are_an_integer_count_and_a_string_detail():
    """#379: the count must be an Integer (a trigger compares it numerically) and carry a
    trigger prefix; the detail is read-along context only."""
    states = {el.get("id"): el for el in _device_element("matterBridgeHealth").iter("State")}
    assert states["exportFailures"].findtext("ValueType") == "Integer"
    assert states["exportFailures"].findtext("TriggerLabelPrefix")
    assert states["exportFailuresDetail"].findtext("ValueType") == "String"


def test_bridge_health_is_the_display_state():
    dev = _device_element("matterBridgeHealth")
    assert dev.findtext("UiDisplayStateId") == "subscriptionHealth"


# ---------------------------------------------------------------------------
# fix/#58 — type-edit guard
# ---------------------------------------------------------------------------

def _dev(props, type_id="matterTemperatureSensor"):
    from types import SimpleNamespace
    return SimpleNamespace(id=5, name="Landing Sensor", deviceTypeId=type_id,
                           pluginProps=props,
                           # Real Indigo devices always have this method
                           # (deviceStartComm calls it unconditionally); a
                           # no-op default here matches that, so a test only
                           # sees the review-finding-E warning path when it
                           # deliberately overrides this to raise, as
                           # `test_device_start_comm_warns_when_the_state_
                           # list_refresh_fails` does.
                           stateListOrDisplayStateIdChanged=lambda: None)


def test_validate_rejects_type_change(plugin_cls, mock_indigo_base):
    mock_indigo_base.devices = {5: _dev({"createdTypeId": "matterTemperatureSensor"})}
    ok, _values, errors = plugin_cls.validateDeviceConfigUi(None, {}, "matterRelay", 5)
    assert ok is False
    assert "cannot be changed" in errors["showAlertText"]


def test_validate_allows_unchanged_type(plugin_cls, mock_indigo_base):
    mock_indigo_base.devices = {5: _dev({"createdTypeId": "matterTemperatureSensor"})}
    result = plugin_cls.validateDeviceConfigUi(None, {}, "matterTemperatureSensor", 5)
    assert result[0] is True


def test_validate_allows_unstamped_device(plugin_cls, mock_indigo_base, mock_logger):
    # Pre-guard or manually created device — no stamp, no opinion. matterRelay
    # carries settings since #186, so this now runs the settings path too.
    mock_indigo_base.devices = {5: _dev({})}
    stub = _settings_stub(plugin_cls, mock_logger, limits={}, attr_lists={})
    result = _seeded_call("validateDeviceConfigUi", plugin_cls, stub, {}, "matterRelay", 5)
    assert result[0] is True


def test_validate_allows_unknown_device_id(plugin_cls, mock_indigo_base, mock_logger):
    mock_indigo_base.devices = {}
    stub = _settings_stub(plugin_cls, mock_logger, limits={}, attr_lists={})
    result = _seeded_call("validateDeviceConfigUi", plugin_cls, stub, {}, "matterRelay", 999)
    assert result[0] is True


def test_validate_matter_node_strips_last_survey_summary_before_save(
        plugin_cls, mock_indigo_base):
    """Indigo persists every ConfigUI field into pluginProps on Save, readonly
    included — left alone the display-only survey summary would become a
    stored (and stale, comm-restart-triggering) prop. validateDeviceConfigUi
    must strip it out of valuesDict before Save can persist it.

    valuesDict is an indigo.Dict at runtime, which has no `pop` (issue #366), so
    the stand-in is used rather than a plain dict."""
    mock_indigo_base.devices = {9: _dev({}, type_id="matterNode")}
    values = mock_indigo_base.Dict()
    values["lastSurveySummary"] = "3 settings confirmed."
    values["nodeId"] = "9"
    result = plugin_cls.validateDeviceConfigUi(None, values, "matterNode", 9)
    assert result[0] is True
    assert "lastSurveySummary" not in result[1]
    assert result[1]["nodeId"] == "9"  # only the survey field is stripped
    # an absent key must not raise either
    result = plugin_cls.validateDeviceConfigUi(None, mock_indigo_base.Dict(), "matterNode", 9)
    assert result[0] is True


def test_validate_other_types_keep_their_fields_untouched(plugin_cls, mock_indigo_base):
    """The strip is matterNode-specific — it must not touch any other device
    type's valuesDict, even one that happens to have a field of that name."""
    mock_indigo_base.devices = {5: _dev({"createdTypeId": "matterTemperatureSensor"})}
    values = {"lastSurveySummary": "should survive", "someField": "value"}
    result = plugin_cls.validateDeviceConfigUi(None, values, "matterTemperatureSensor", 5)
    assert result[0] is True
    assert result[1]["lastSurveySummary"] == "should survive"


def test_device_start_comm_warns_on_type_mismatch(plugin_cls, mock_logger):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    stub = SimpleNamespace(logger=mock_logger, device_sync=MagicMock(),
                           _prime_retired_on_time_state=MagicMock())
    dev = _dev({"createdTypeId": "matterTemperatureSensor"}, type_id="matterRelay")
    plugin_cls.deviceStartComm(stub, dev)
    assert mock_logger.warning.called
    fmt, *args = mock_logger.warning.call_args[0]
    message = fmt % tuple(args)
    assert "cannot be changed" in message and "Landing Sensor" in message
    stub.device_sync.note_device.assert_called_once_with(dev)


def test_device_start_comm_quiet_when_types_match(plugin_cls, mock_logger):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    stub = SimpleNamespace(logger=mock_logger, device_sync=MagicMock(),
                           _prime_retired_on_time_state=MagicMock())
    dev = _dev({"createdTypeId": "matterRelay"}, type_id="matterRelay")
    plugin_cls.deviceStartComm(stub, dev)
    assert not mock_logger.warning.called


def test_device_start_comm_refreshes_state_list(plugin_cls, mock_logger):
    # Indigo never re-reads Devices.xml for existing devices — deviceStartComm
    # must request the refresh so states added by upgrades exist (issue #60).
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    stub = SimpleNamespace(logger=mock_logger, device_sync=MagicMock(),
                           _prime_retired_on_time_state=MagicMock())
    dev = _dev({"createdTypeId": "matterRelay"}, type_id="matterRelay")
    dev.stateListOrDisplayStateIdChanged = MagicMock()
    plugin_cls.deviceStartComm(stub, dev)
    dev.stateListOrDisplayStateIdChanged.assert_called_once_with()


def test_an_existing_bridge_health_device_gains_the_379_states_on_start(plugin_cls, mock_logger):
    """#379: `exportFailures`/`exportFailuresDetail` reach fielded matterBridgeHealth devices
    only through deviceStartComm's refresh (the #288 fabric slots' precedent) — a write to a
    state the device does not have is silently discarded."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    stub = SimpleNamespace(logger=mock_logger, device_sync=MagicMock(),
                           _prime_retired_on_time_state=MagicMock())
    dev = _dev({}, type_id="matterBridgeHealth")
    dev.stateListOrDisplayStateIdChanged = MagicMock()
    plugin_cls.deviceStartComm(stub, dev)
    dev.stateListOrDisplayStateIdChanged.assert_called_once_with()


def test_device_start_comm_warns_when_the_state_list_refresh_fails(plugin_cls, mock_logger):
    """review finding E (issue #288): since the per-fabric slot states, a
    failed refresh can mean twelve of matterBridgeHealth's fourteen states are
    missing and the shared write stalls — including `subscriptionHealth`
    itself — until the device restarts cleanly. That is not something a
    user should only learn from a DEBUG line they were never tailing."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    stub = SimpleNamespace(logger=mock_logger, device_sync=MagicMock(),
                           _prime_retired_on_time_state=MagicMock())
    dev = _dev({"createdTypeId": "matterRelay"}, type_id="matterRelay")

    def _explode():
        raise RuntimeError("Indigo refused the rebuild")

    dev.stateListOrDisplayStateIdChanged = _explode
    plugin_cls.deviceStartComm(stub, dev)   # must not raise

    mock_logger.warning.assert_called_once()
    message = str(mock_logger.warning.call_args.args[0]) % mock_logger.warning.call_args.args[1:]
    assert "will be missing" in message
    assert "restarts cleanly" in message
    mock_logger.debug.assert_not_called()


def test_device_start_comm_primes_the_retired_on_time_state_for_relays(
        plugin_cls, mock_logger):
    """Every matterRelay start must flag ``onTime`` as unused — this is the
    seam that keeps the state from just sitting at Indigo's default 0 once
    ADR-0007 stops it from being withdrawn."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    stub = SimpleNamespace(logger=mock_logger, device_sync=MagicMock(),
                           _prime_retired_on_time_state=MagicMock())
    dev = _dev({"createdTypeId": "matterRelay"}, type_id="matterRelay")
    plugin_cls.deviceStartComm(stub, dev)
    stub._prime_retired_on_time_state.assert_called_once_with(dev)


def test_device_start_comm_does_not_prime_on_time_for_other_types(
        plugin_cls, mock_logger):
    """Only matterRelay ever declared this state — priming it on a dimmer or
    sensor would write a state that does not exist on their state list."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    stub = SimpleNamespace(logger=mock_logger, device_sync=MagicMock(),
                           _prime_retired_on_time_state=MagicMock())
    dev = _dev({"createdTypeId": "matterDimmer"}, type_id="matterDimmer")
    plugin_cls.deviceStartComm(stub, dev)
    stub._prime_retired_on_time_state.assert_not_called()


def test_prime_retired_on_time_state_writes_zero_and_unused_uivalue(plugin_cls):
    """The actual write — the whole point of keeping the state (#197,
    workspace ADR-0007) is that it must read '<unused>' in the UI, not a bare
    0 indistinguishable from a real reading (the #190 mistake ADR-0003 exists
    to avoid)."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    stub = SimpleNamespace(logger=MagicMock(), device_sync=MagicMock())
    dev = SimpleNamespace(id=42)
    plugin_cls._prime_retired_on_time_state(stub, dev)
    stub.device_sync.apply_states.assert_called_once_with(
        42, [{"key": "onTime", "value": 0, "uiValue": "<unused>"}], clear_error=False)


def test_prime_retired_on_time_state_never_raises(plugin_cls):
    """Cosmetic — a device_sync failure here must not stop device start."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    stub = SimpleNamespace(logger=MagicMock(), device_sync=MagicMock())
    stub.device_sync.apply_states.side_effect = RuntimeError("boom")
    dev = SimpleNamespace(id=42)
    plugin_cls._prime_retired_on_time_state(stub, dev)  # must not raise
    assert stub.logger.debug.called


# ---------------------------------------------------------------------------
# issue #204 review, fix E — phantom energy states on matterNode (ADR-0007)
# ---------------------------------------------------------------------------

def test_device_start_comm_primes_absent_node_energy_state_for_node_devices(
        plugin_cls, mock_logger):
    """Every matterNode start must flag curEnergyLevel/accumEnergyTotal as
    meterless — the seam that keeps them from just sitting at Indigo's
    plausible-looking default 0 (the #190 failure mode) when the node has no
    ep-0 energy measurement at all."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    stub = SimpleNamespace(logger=mock_logger, device_sync=MagicMock(),
                           _prime_absent_node_energy_state=MagicMock())
    dev = _dev({"createdTypeId": "matterNode"}, type_id="matterNode")
    plugin_cls.deviceStartComm(stub, dev)
    stub._prime_absent_node_energy_state.assert_called_once_with(dev)


def test_device_start_comm_does_not_prime_node_energy_for_other_types(
        plugin_cls, mock_logger):
    """Only matterNode ever declared these states — priming them on a relay
    or sensor would write states that do not exist on their state list."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    stub = SimpleNamespace(logger=mock_logger, device_sync=MagicMock(),
                           _prime_retired_on_time_state=MagicMock(),
                           _prime_absent_node_energy_state=MagicMock())
    dev = _dev({"createdTypeId": "matterRelay"}, type_id="matterRelay")
    plugin_cls.deviceStartComm(stub, dev)
    stub._prime_absent_node_energy_state.assert_not_called()


def test_prime_absent_node_energy_state_writes_zero_and_no_meter_uivalue(
        plugin_cls, mock_indigo_base):
    """The actual write — a FRESH node device (no ui reading yet) with no
    ep-0 meter must read '<no meter>' in the UI, not a bare 0
    indistinguishable from a real 0 W reading (the #190 mistake ADR-0003
    exists to avoid)."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    mock_indigo_base.devices = {42: SimpleNamespace(states={})}
    stub = SimpleNamespace(logger=MagicMock(), device_sync=MagicMock())
    dev = SimpleNamespace(id=42)
    plugin_cls._prime_absent_node_energy_state(stub, dev)
    stub.device_sync.apply_states.assert_called_once_with(
        42, [{"key": "curEnergyLevel", "value": 0, "uiValue": "<no meter>"},
             {"key": "accumEnergyTotal", "value": 0, "uiValue": "<no meter>"}],
        clear_error=False)


def test_prime_absent_node_energy_state_reprimes_an_already_flagged_device(
        plugin_cls, mock_indigo_base):
    """A device already carrying the '<no meter>' placeholder is exactly the
    'no real reading yet' case the evidence check must still pass through —
    re-priming it is a no-op in device_sync (issue #402: unchanged, so not written)
    and must not itself be mistaken for a real reading."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    mock_indigo_base.devices = {
        42: SimpleNamespace(states={"curEnergyLevel.ui": "<no meter>", "curEnergyLevel": 0}),
    }
    stub = SimpleNamespace(logger=MagicMock(), device_sync=MagicMock())
    dev = SimpleNamespace(id=42)
    plugin_cls._prime_absent_node_energy_state(stub, dev)
    stub.device_sync.apply_states.assert_called_once_with(
        42, [{"key": "curEnergyLevel", "value": 0, "uiValue": "<no meter>"},
             {"key": "accumEnergyTotal", "value": 0, "uiValue": "<no meter>"}],
        clear_error=False)


def test_prime_absent_node_energy_state_skips_a_device_with_a_real_reading(
        plugin_cls, mock_indigo_base):
    """The evidence check itself (issue #204 review, verifier confidence 88):
    ``deviceStartComm`` re-fires on EVERY prop change (nodeBaseName restamp,
    ``_reassert_capability_props``, any Edit-dialog Save — there is no
    ``didDeviceCommPropertyChange`` override to narrow it), not just first
    start. A node that already holds a real reading (reverse ordering: the
    real reading landed BEFORE this start-comm re-fire; a real reading carries
    no display text, so the evidence is the stored value, #417)
    must be left completely untouched — priming here would clobber it with 0,
    exactly the #190 'phantom zero' mistake this whole feature exists to
    avoid."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    mock_indigo_base.devices = {
        # What a real reading looks like on the server (#417): no handler sends a uiValue, and a
        # reading that differs from the stored value removes the display text, so ".ui" is absent.
        42: SimpleNamespace(states={"curEnergyLevel": 45.0, "accumEnergyTotal": 0}),
    }
    stub = SimpleNamespace(logger=MagicMock(), device_sync=MagicMock())
    dev = SimpleNamespace(id=42)
    plugin_cls._prime_absent_node_energy_state(stub, dev)
    stub.device_sync.apply_states.assert_not_called()


@pytest.mark.parametrize("states", [
    {"curEnergyLevel": 45.0, "accumEnergyTotal": 0},
    {"curEnergyLevel": 0, "accumEnergyTotal": 12.5},
    {"curEnergyLevel": 45.0, "curEnergyLevel.ui": "", "accumEnergyTotal": 12.5, "accumEnergyTotal.ui": ""},
    {"curEnergyLevel": -120.0, "accumEnergyTotal": 0},
    {"curEnergyLevel": None, "accumEnergyTotal": 0},
    {"curEnergyLevel": 0, "accumEnergyTotal": None},
], ids=["power-only", "energy-only", "both-blank-text", "negative-power", "none-power", "none-energy"])
def test_prime_absent_node_energy_state_keeps_a_non_zero_reading_with_blank_text(
        plugin_cls, mock_indigo_base, states):
    """#417: a real reading carries no display text, so blank text is not "no meter". A non-zero
    stored value on EITHER state is evidence of a meter, and the write must not even be attempted
    (the recorder is fatal AND records, since write paths catch exceptions)."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    mock_indigo_base.devices = {42: SimpleNamespace(states=dict(states))}
    calls = []

    def fatal(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("a write was attempted over a real reading")
    stub = SimpleNamespace(logger=MagicMock(), device_sync=SimpleNamespace(apply_states=fatal))
    plugin_cls._prime_absent_node_energy_state(stub, SimpleNamespace(id=42))
    assert calls == []


@pytest.mark.parametrize("states", [
    {},
    {"curEnergyLevel": 0, "accumEnergyTotal": 0},
    {"curEnergyLevel": 0, "curEnergyLevel.ui": "", "accumEnergyTotal": 0, "accumEnergyTotal.ui": ""},
], ids=["fresh", "bare-zeros", "zeros-blank-text"])
def test_prime_absent_node_energy_state_still_flags_a_meterless_node(plugin_cls, mock_indigo_base, states):
    """The other half of #417: with nothing but zeros and no text, the node is meterless as far as
    the plugin can tell, and still gets 0 / "<no meter>"."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    mock_indigo_base.devices = {42: SimpleNamespace(states=dict(states))}
    stub = SimpleNamespace(logger=MagicMock(), device_sync=MagicMock())
    plugin_cls._prime_absent_node_energy_state(stub, SimpleNamespace(id=42))
    stub.device_sync.apply_states.assert_called_once_with(
        42, [{"key": "curEnergyLevel", "value": 0, "uiValue": "<no meter>"},
             {"key": "accumEnergyTotal", "value": 0, "uiValue": "<no meter>"}],
        clear_error=False)


def test_prime_absent_node_energy_state_treats_any_unexpected_stored_value_as_evidence(
        plugin_cls, mock_indigo_base):
    """Only an exact zero (or nothing) is "no evidence". A stored value of any other kind, which a
    plain comparison cannot call zero, leaves the node alone: priming is the destructive half."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    mock_indigo_base.devices = {42: SimpleNamespace(states={"curEnergyLevel": object()})}
    calls = []

    def fatal(*args, **kwargs):
        calls.append(args)
        raise AssertionError("must not write")
    stub = SimpleNamespace(logger=MagicMock(), device_sync=SimpleNamespace(apply_states=fatal))
    plugin_cls._prime_absent_node_energy_state(stub, SimpleNamespace(id=42))
    assert calls == []


def test_prime_absent_node_energy_state_leaves_a_reading_shown_as_unknown_alone(
        plugin_cls, mock_indigo_base):
    """#397/ADR-0022: a node device whose energy reading was marked "unknown" for a null still
    HAS a meter, so the guard must not overwrite it with the '<no meter>' placeholder."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    mock_indigo_base.devices = {
        42: SimpleNamespace(states={"curEnergyLevel.ui": "unknown", "curEnergyLevel": 45.0}),
    }
    stub = SimpleNamespace(logger=MagicMock(), device_sync=MagicMock())
    plugin_cls._prime_absent_node_energy_state(stub, SimpleNamespace(id=42))
    stub.device_sync.apply_states.assert_not_called()


@pytest.mark.parametrize("states", [
    {"curEnergyLevel": 0, "curEnergyLevel.ui": "unknown", "accumEnergyTotal": 0},
    {"curEnergyLevel": 0, "accumEnergyTotal": 0, "accumEnergyTotal.ui": "unknown"},
], ids=["power-unknown", "energy-unknown"])
def test_prime_absent_node_energy_state_leaves_either_state_shown_as_unknown_alone(
        plugin_cls, mock_indigo_base, states):
    """The text of EITHER state counts (#397): both values are 0 here, so only the text check can
    protect the device, and it must look at both states. Write is fatal AND recorded."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    mock_indigo_base.devices = {42: SimpleNamespace(states=dict(states))}
    calls = []

    def fatal(*args, **kwargs):
        calls.append(args)
        raise AssertionError("must not write")
    stub = SimpleNamespace(logger=MagicMock(), device_sync=SimpleNamespace(apply_states=fatal))
    plugin_cls._prime_absent_node_energy_state(stub, SimpleNamespace(id=42))
    assert calls == []


def test_a_keyerror_while_evaluating_the_evidence_is_not_read_as_a_device_gone(
        plugin_cls, mock_indigo_base):
    """Only the lookup's KeyError means "absent" (which primes). A KeyError raised later, from the
    states object, is a failure to evaluate: no prime, and a warning that carries the traceback."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    class _States:
        def get(self, *_a, **_k):
            raise KeyError("curEnergyLevel")
    mock_indigo_base.devices = {42: SimpleNamespace(states=_States())}
    calls = []

    def fatal(*args, **kwargs):
        calls.append(args)
        raise AssertionError("must not write")
    stub = SimpleNamespace(logger=MagicMock(), device_sync=SimpleNamespace(apply_states=fatal))
    plugin_cls._prime_absent_node_energy_state(stub, SimpleNamespace(id=42))
    assert calls == []
    warning = stub.logger.warning.call_args
    assert "could not read or evaluate" in warning.args[0]
    assert warning.kwargs.get("exc_info") is True


def test_prime_absent_node_energy_state_never_raises(plugin_cls, mock_indigo_base):
    """Cosmetic — a device_sync failure here must not stop device start."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    mock_indigo_base.devices = {42: SimpleNamespace(states={})}
    stub = SimpleNamespace(logger=MagicMock(), device_sync=MagicMock())
    stub.device_sync.apply_states.side_effect = RuntimeError("boom")
    dev = SimpleNamespace(id=42)
    plugin_cls._prime_absent_node_energy_state(stub, dev)  # must not raise
    assert stub.logger.debug.called


def test_prime_absent_node_energy_state_primes_a_device_absent_from_indigo_devices(
        plugin_cls, mock_indigo_base):
    """Only a device ABSENT from indigo.devices (KeyError on the lookup) is primed: it holds
    no reading to protect, and must not be left at Indigo's plausible-looking 0 default.
    Any other failure to read or evaluate the evidence does not prime (see
    ``test_an_unreadable_energy_reading_does_not_prime_over_it``)."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    mock_indigo_base.devices = {}  # dev.id not present → KeyError on lookup
    stub = SimpleNamespace(logger=MagicMock(), device_sync=MagicMock())
    dev = SimpleNamespace(id=42)
    plugin_cls._prime_absent_node_energy_state(stub, dev)
    stub.device_sync.apply_states.assert_called_once_with(
        42, [{"key": "curEnergyLevel", "value": 0, "uiValue": "<no meter>"},
             {"key": "accumEnergyTotal", "value": 0, "uiValue": "<no meter>"}],
        clear_error=False)


def test_prime_absent_node_energy_state_is_overwritten_by_a_real_reading(
        plugin_cls, mock_indigo_base):
    """The 'let real readings overwrite' half of fix E's design: the
    placeholder write is not special — whichever apply_states call for a key
    happens LAST wins, same as any other state write. A node WITH ep-0
    energy gets the real value from device_sync's own priming pass (proven at
    that layer by test_ep0_energy_ambiguous_two_relay_lands_on_node_device in
    test_device_sync.py); this pins that the placeholder never re-asserts
    itself over a value written after it."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    mock_indigo_base.devices = {7: SimpleNamespace(states={})}
    states: dict = {}

    class _RecordingDeviceSync:
        def apply_states(self, dev_id, kv, **_kwargs):
            for item in kv:
                states[item["key"]] = item["value"]

    stub = SimpleNamespace(logger=MagicMock(), device_sync=_RecordingDeviceSync())
    dev = SimpleNamespace(id=7)
    plugin_cls._prime_absent_node_energy_state(stub, dev)
    assert states["curEnergyLevel"] == 0
    # A real reading landing afterwards (device_sync's own priming pass) must win.
    stub.device_sync.apply_states(dev.id, [{"key": "curEnergyLevel", "value": 42.0}])
    assert states["curEnergyLevel"] == 42.0


def test_action_control_device_sends_each_command_of_a_list(plugin_cls):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    stub = SimpleNamespace(device_sync=MagicMock(), _send_matter_command=MagicMock())
    stub._send_built_commands = lambda commands, dev: plugin_cls._send_built_commands(stub, commands, dev)
    pair = ["cmd-a", "cmd-b"]
    stub.device_sync.build_command.return_value = pair
    dev = SimpleNamespace(name="dev", pluginProps={"nodeId": "5", "endpointId": "1"})
    stub.logger = MagicMock()
    plugin_cls.actionControlDevice(stub, action=SimpleNamespace(), dev=dev)
    sent = [c[0][0] for c in stub._send_matter_command.call_args_list]
    assert sent == pair


# ---------------------------------------------------------------------------
# issue #85 — Set Sensitivity Level (the plugin's first custom device action)
# ---------------------------------------------------------------------------

def _sensitivity_dev(node_id="45", endpoint_id="1", states=None):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    dev = SimpleNamespace(
        id=5, name="Landing Presence",
        pluginProps={"nodeId": node_id, "endpointId": endpoint_id},
        # Real 0x0080-bearing devices carry the XML-declared state; the action
        # callback rejects devices without it (deviceFilter="self" fallback).
        states={"sensitivityLevel": 1} if states is None else states,
        updateStateOnServer=MagicMock(),
    )
    return dev


def test_action_set_sensitivity_level_rejects_device_without_state(plugin_cls, mock_logger):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    dev = _sensitivity_dev(states={})  # e.g. a relay picked via deviceFilter="self"
    stub = SimpleNamespace(
        device_sync=MagicMock(), logger=mock_logger,
        _send_matter_command=MagicMock(return_value=True),
    )
    plugin_cls.actionSetSensitivityLevel(stub, SimpleNamespace(props={"level": "1"}), dev)
    stub._send_matter_command.assert_not_called()
    dev.updateStateOnServer.assert_not_called()
    assert any("does not support sensitivity" in str(c) for c in mock_logger.error.call_args_list)


def test_get_sensitivity_levels_confirmed_three_gets_friendly_labels(plugin_cls, mock_indigo_base, mock_logger):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    dev = _sensitivity_dev()
    mock_indigo_base.devices = {5: dev}
    stub = SimpleNamespace(device_sync=MagicMock(), logger=mock_logger)
    stub.device_sync.sensitivity_levels_supported.return_value = 3
    options = plugin_cls.getSensitivityLevels(stub, targetId=5)
    assert options == [("0", "Low (0)"), ("1", "Standard (1)"), ("2", "High (2)")]
    stub.device_sync.sensitivity_levels_supported.assert_called_once_with(45, 1)


def test_get_sensitivity_levels_confirmed_other_count_gets_generic_labels(plugin_cls, mock_indigo_base, mock_logger):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    dev = _sensitivity_dev()
    mock_indigo_base.devices = {5: dev}
    stub = SimpleNamespace(device_sync=MagicMock(), logger=mock_logger)
    stub.device_sync.sensitivity_levels_supported.return_value = 5
    options = plugin_cls.getSensitivityLevels(stub, targetId=5)
    assert options == [("0", "Level 0"), ("1", "Level 1"), ("2", "Level 2"),
                        ("3", "Level 3"), ("4", "Level 4")]


def test_get_sensitivity_levels_unknown_count_falls_back_generic(plugin_cls, mock_indigo_base, mock_logger):
    """Unknown support (device not yet reconciled) must NOT presume the FP300's
    Low/Standard/High semantics even though the fallback also has 3 entries."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    dev = _sensitivity_dev()
    mock_indigo_base.devices = {5: dev}
    stub = SimpleNamespace(device_sync=MagicMock(), logger=mock_logger)
    stub.device_sync.sensitivity_levels_supported.return_value = None
    options = plugin_cls.getSensitivityLevels(stub, targetId=5)
    assert options == [("0", "Level 0"), ("1", "Level 1"), ("2", "Level 2")]


def test_get_sensitivity_levels_degrades_when_device_lookup_fails(plugin_cls, mock_indigo_base, mock_logger):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    mock_indigo_base.devices = {}  # targetId not found
    stub = SimpleNamespace(device_sync=MagicMock(), logger=mock_logger)
    options = plugin_cls.getSensitivityLevels(stub, targetId=999)
    assert options == [("0", "Level 0"), ("1", "Level 1"), ("2", "Level 2")]


def _action_stub(mock_logger, supported=3, runtime=None, matter=None):
    """Stand-in for the #85 action's Plugin. Since #186 the action submits a
    VERIFIED write onto the loop instead of calling _send_matter_command."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    stub = SimpleNamespace(
        device_sync=MagicMock(), logger=mock_logger,
        runtime=runtime if runtime is not None else MagicMock(),
        matter=matter if matter is not None else MagicMock(),
        _send_matter_command=MagicMock(return_value=True),
    )
    stub.device_sync.sensitivity_levels_supported.return_value = supported
    stub._apply_setting = MagicMock(return_value="coro")
    return stub


def test_action_set_sensitivity_level_submits_a_verified_write(plugin_cls, mock_logger):
    """Since #186 the action shares the dialog's write-and-verify path — ONE
    mechanism, two entry points."""
    from types import SimpleNamespace
    dev = _sensitivity_dev()
    stub = _action_stub(mock_logger)
    plugin_cls.actionSetSensitivityLevel(stub, SimpleNamespace(props={"level": "2"}), dev)

    assert stub.runtime.submit.call_count == 1
    node_id, endpoint_id, dev_id, plan = stub._apply_setting.call_args.args
    assert (node_id, endpoint_id, dev_id) == (45, 1, dev.id)
    assert (plan.setting.cluster, plan.setting.attribute) == (0x0080, 0x0000)
    assert (plan.value, plan.previous) == (2, 1)


def test_action_set_sensitivity_level_no_longer_echoes_optimistically(plugin_cls, mock_logger):
    """The echo was the #186 bug in miniature: a device that ACKs and ignores
    left Indigo reporting a sensitivity it never adopted. The state is now
    written only after the read-back proves it."""
    from types import SimpleNamespace
    dev = _sensitivity_dev()
    stub = _action_stub(mock_logger)
    plugin_cls.actionSetSensitivityLevel(stub, SimpleNamespace(props={"level": "1"}), dev)
    dev.updateStateOnServer.assert_not_called()


def test_action_set_sensitivity_level_reports_a_down_connection(plugin_cls, mock_logger):
    from types import SimpleNamespace
    dev = _sensitivity_dev()
    stub = _action_stub(mock_logger, runtime=None, matter=None)
    stub.runtime = None
    stub.matter = None
    plugin_cls.actionSetSensitivityLevel(stub, SimpleNamespace(props={"level": "1"}), dev)
    assert any("not running" in str(c) for c in mock_logger.error.call_args_list)


def test_action_set_sensitivity_level_rejects_out_of_range(plugin_cls, mock_logger):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    dev = _sensitivity_dev()
    stub = _action_stub(mock_logger)
    action = SimpleNamespace(props={"level": "5"})
    plugin_cls.actionSetSensitivityLevel(stub, action, dev)
    stub.runtime.submit.assert_not_called()
    dev.updateStateOnServer.assert_not_called()
    assert mock_logger.error.called


def test_action_set_sensitivity_level_rejects_invalid_level(plugin_cls, mock_logger):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    dev = _sensitivity_dev()
    stub = _action_stub(mock_logger)
    action = SimpleNamespace(props={"level": "not-a-number"})
    plugin_cls.actionSetSensitivityLevel(stub, action, dev)
    stub.runtime.submit.assert_not_called()
    assert mock_logger.error.called


def test_action_set_sensitivity_level_rejects_device_with_no_node(plugin_cls, mock_logger):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    dev = _sensitivity_dev(node_id="", endpoint_id="")
    stub = SimpleNamespace(device_sync=MagicMock(), logger=mock_logger,
                           _send_matter_command=MagicMock())
    action = SimpleNamespace(props={"level": "1"})
    plugin_cls.actionSetSensitivityLevel(stub, action, dev)
    stub._send_matter_command.assert_not_called()
    assert mock_logger.error.called


def test_action_set_sensitivity_level_allows_any_level_when_support_unknown(plugin_cls, mock_logger):
    """No confirmed SupportedSensitivityLevels yet — don't block the write;
    matter-server/the device is the final arbiter."""
    from types import SimpleNamespace
    dev = _sensitivity_dev()
    stub = _action_stub(mock_logger, supported=None)
    action = SimpleNamespace(props={"level": "9"})
    plugin_cls.actionSetSensitivityLevel(stub, action, dev)
    stub.runtime.submit.assert_called_once()


# ---------------------------------------------------------------------------
# issue #204 final stage — "Report this node's settable attributes" action
# ---------------------------------------------------------------------------

def _node_settings_dev(node_id="45"):
    from types import SimpleNamespace
    return SimpleNamespace(id=9, name="Landing Node", pluginProps={"nodeId": node_id})


def test_action_report_node_settings_reports_the_resolved_node(plugin_cls, mock_logger):
    """The device-targeted twin of DiagnosticsMenuMixin.menuReportSettings —
    same force=True path, scoped to the one node the matterNode device
    names."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    dev = _node_settings_dev()
    fake_node = SimpleNamespace(node_id=45)
    stub = SimpleNamespace(
        device_sync=MagicMock(), logger=mock_logger,
        _fetch_node=MagicMock(return_value=fake_node),
    )
    plugin_cls.actionReportNodeSettings(stub, SimpleNamespace(), dev)
    stub._fetch_node.assert_called_once_with(45)
    stub.device_sync.report_settable_attributes.assert_called_once_with(fake_node, force=True)


def test_action_report_node_settings_no_node_id_logs_error(plugin_cls, mock_logger):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    dev = _node_settings_dev(node_id="")
    stub = SimpleNamespace(device_sync=MagicMock(), logger=mock_logger,
                           _fetch_node=MagicMock())
    plugin_cls.actionReportNodeSettings(stub, SimpleNamespace(), dev)
    stub._fetch_node.assert_not_called()
    stub.device_sync.report_settable_attributes.assert_not_called()
    assert mock_logger.error.called


def test_action_report_node_settings_invalid_node_id_logs_error(plugin_cls, mock_logger):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    dev = _node_settings_dev(node_id="not-a-number")
    stub = SimpleNamespace(device_sync=MagicMock(), logger=mock_logger,
                           _fetch_node=MagicMock())
    plugin_cls.actionReportNodeSettings(stub, SimpleNamespace(), dev)
    stub.device_sync.report_settable_attributes.assert_not_called()
    assert mock_logger.error.called


def test_action_report_node_settings_matter_unavailable_logs_warning(plugin_cls, mock_logger):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    import plugin as plugin_module
    dev = _node_settings_dev()
    stub = SimpleNamespace(
        device_sync=MagicMock(), logger=mock_logger,
        _fetch_node=MagicMock(side_effect=plugin_module.MatterUnavailable("not connected")),
    )
    plugin_cls.actionReportNodeSettings(stub, SimpleNamespace(), dev)
    stub.device_sync.report_settable_attributes.assert_not_called()
    assert mock_logger.warning.called


def test_action_report_node_settings_unknown_node_logs_warning(plugin_cls, mock_logger):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    dev = _node_settings_dev()
    stub = SimpleNamespace(
        device_sync=MagicMock(), logger=mock_logger,
        _fetch_node=MagicMock(return_value=None),
    )
    plugin_cls.actionReportNodeSettings(stub, SimpleNamespace(), dev)
    stub.device_sync.report_settable_attributes.assert_not_called()
    assert mock_logger.warning.called


# ---------------------------------------------------------------------------
# issue #210 — "Share this device with another ecosystem" device action
# ---------------------------------------------------------------------------

def _share_dev(node_id="45"):
    from types import SimpleNamespace
    return SimpleNamespace(id=9, name="Landing Node", pluginProps={"nodeId": node_id})


def test_action_share_matter_node_delegates_to_share_node(plugin_cls, mock_logger):
    """The device-targeted twin of MatterServerMenuMixin.menuShareMatterNode — same
    _window_duration/_share_node core, scoped to the node this device names.

    Validation only, deliberately: the actual _share_node work now runs on a
    detached thread (issue #210 — see test_action_share_matter_node_
    schedules_run_share_node_on_a_daemon_thread below), so this checks only
    that duration validation ran and nothing was logged as an error yet —
    the delegation itself is pinned directly against _run_share_node in
    test_run_share_node_delegates_to_share_node.
    """
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    dev = _share_dev()
    stub = SimpleNamespace(
        logger=mock_logger,
        _window_duration=MagicMock(return_value=300),
        _run_share_node=MagicMock(),
    )
    action = SimpleNamespace(props={"duration": "300"})
    plugin_cls.actionShareMatterNode(stub, action, dev)
    assert stub._window_duration.call_args[0][0] == action.props
    assert not mock_logger.error.called


def test_action_share_matter_node_no_node_id_logs_error(plugin_cls, mock_logger):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    dev = _share_dev(node_id="")
    stub = SimpleNamespace(logger=mock_logger, _window_duration=MagicMock(), _share_node=MagicMock())
    plugin_cls.actionShareMatterNode(stub, SimpleNamespace(props={}), dev)
    stub._window_duration.assert_not_called()
    stub._share_node.assert_not_called()
    assert mock_logger.error.called


def test_action_share_matter_node_invalid_node_id_logs_error(plugin_cls, mock_logger):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    dev = _share_dev(node_id="not-a-number")
    stub = SimpleNamespace(logger=mock_logger, _window_duration=MagicMock(), _share_node=MagicMock())
    plugin_cls.actionShareMatterNode(stub, SimpleNamespace(props={}), dev)
    stub._share_node.assert_not_called()
    assert mock_logger.error.called


def test_action_share_matter_node_duration_out_of_band_logs_the_reused_validators_message(
        plugin_cls, mock_logger):
    """Pins the same cross-mixin _window_duration reuse the menu item uses —
    the validator writes errors["duration"], which this action reads back
    into the log since it has no dialog to show it in."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    def _invalid_duration(values_dict, errors):  # noqa: ARG001
        errors["duration"] = "Enter a whole number of seconds between 180 and 900."
        return None

    dev = _share_dev()
    stub = SimpleNamespace(
        logger=mock_logger,
        _window_duration=MagicMock(side_effect=_invalid_duration),
        _share_node=MagicMock(),
    )
    plugin_cls.actionShareMatterNode(stub, SimpleNamespace(props={"duration": "60"}), dev)
    stub._share_node.assert_not_called()
    logged = str(mock_logger.error.call_args)
    assert "180" in logged and "900" in logged


def test_action_share_matter_node_failure_logs_the_refusal_message(plugin_cls, mock_logger, monkeypatch):
    """End-to-end through the thread-scheduling seam (issue #210) — a
    _SyncThread stand-in (defined below) runs the target inline so the
    assertion is deterministic, with no sleeping/polling on a real
    background thread."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    import plugin as plugin_module

    monkeypatch.setattr(plugin_module.threading, "Thread", _SyncThread)

    dev = _share_dev()
    stub = SimpleNamespace(
        logger=mock_logger,
        _window_duration=MagicMock(return_value=900),
        _share_node=MagicMock(return_value=(False, "Not connected to matter-server — see the log.")),
    )
    stub._run_share_node = lambda *a: plugin_cls._run_share_node(stub, *a)
    plugin_cls.actionShareMatterNode(stub, SimpleNamespace(props={"duration": "900"}), dev)
    logged = str(mock_logger.error.call_args)
    assert "Not connected to matter-server" in logged


# ---------------------------------------------------------------------------
# issue #210 — _run_share_node (the detached-thread body) and the scheduling
# contract actionShareMatterNode hands it (queue-stall fix)
# ---------------------------------------------------------------------------

class _SyncThread:
    """threading.Thread stand-in that runs its target SYNCHRONOUSLY on
    .start() — keeps action-thread tests deterministic (no sleep/poll on a
    real background thread) while still exercising the real scheduling call."""

    def __init__(self, target=None, args=(), kwargs=None, name=None, daemon=None):  # noqa: ARG002
        self._target, self._args, self._kwargs = target, args, kwargs or {}

    def start(self):
        self._target(*self._args, **self._kwargs)


def test_run_share_node_delegates_to_share_node(plugin_cls, mock_logger):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    stub = SimpleNamespace(logger=mock_logger, _share_node=MagicMock(return_value=(True, "")))
    plugin_cls._run_share_node(stub, "Landing Node", 45, 300)
    stub._share_node.assert_called_once_with(45, 300)
    assert not mock_logger.error.called


def test_run_share_node_logs_the_refusal_message(plugin_cls, mock_logger):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    stub = SimpleNamespace(
        logger=mock_logger,
        _share_node=MagicMock(return_value=(False, "Not connected to matter-server — see the log.")),
    )
    plugin_cls._run_share_node(stub, "Landing Node", 45, 300)
    logged = str(mock_logger.error.call_args)
    assert "Landing Node" in logged and "Not connected to matter-server" in logged


def test_action_share_matter_node_schedules_run_share_node_on_a_daemon_thread(
        plugin_cls, mock_logger, monkeypatch):
    """The queue-stall fix itself (issue #210): _share_node's real work must
    be handed to a background thread, not run inline on the shared action
    queue that actionControlDevice/actionControlThermostat also use.

    threading.Thread is replaced with a spy that records its constructor
    arguments and does NOT run the target — this test is about what gets
    SCHEDULED, not what the target does once it runs (that is
    test_run_share_node_delegates_to_share_node's job).
    """
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    import plugin as plugin_module

    captured = {}

    class _CapturingThread:
        def __init__(self, target=None, args=(), kwargs=None, name=None, daemon=None):
            captured["target"] = target
            captured["args"] = args
            captured["name"] = name
            captured["daemon"] = daemon

        def start(self):
            captured["started"] = True

    monkeypatch.setattr(plugin_module.threading, "Thread", _CapturingThread)

    dev = _share_dev()
    stub = SimpleNamespace(
        logger=mock_logger,
        _window_duration=MagicMock(return_value=300),
        _run_share_node=MagicMock(),
    )
    plugin_cls.actionShareMatterNode(stub, SimpleNamespace(props={"duration": "300"}), dev)

    assert captured["target"] is stub._run_share_node
    assert captured["args"] == (dev.name, 45, 300)
    assert captured["daemon"] is True
    assert captured.get("started") is True
    stub._run_share_node.assert_not_called()  # the CAPTURING thread never actually ran it


def test_action_share_matter_node_defaults_duration_via_the_real_validator_when_props_is_empty(
        plugin_cls, mock_logger, monkeypatch):
    """Pins the trigger-without-ConfigUI path end-to-end (mutation-analysis
    finding #14): a trigger/schedule action carries an EMPTY props dict (no
    ConfigUI ran to seed a default), and the REAL, unmocked
    PairingMenuMixin._window_duration must still default to 900 — every
    other test here mocks _window_duration, which could not catch a
    regression in the validator's own default. Deterministic via
    _SyncThread, not a real background thread."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    import plugin as plugin_module
    from pairing_menu_mixin import PairingMenuMixin

    monkeypatch.setattr(plugin_module.threading, "Thread", _SyncThread)

    dev = _share_dev()
    stub = SimpleNamespace(
        logger=mock_logger,
        _window_duration=PairingMenuMixin._window_duration,
        _share_node=MagicMock(return_value=(True, "")),
    )
    stub._run_share_node = lambda *a: plugin_cls._run_share_node(stub, *a)
    plugin_cls.actionShareMatterNode(stub, SimpleNamespace(props={}), dev)
    stub._share_node.assert_called_once_with(45, 900)


# ---------------------------------------------------------------------------
# issue #210 — _on_late_matter_response fans out to BOTH late-response
# consumers (commission RPC via CommissionJobs, share RPC via MatterServerMenuMixin)
# ---------------------------------------------------------------------------

def test_on_late_matter_response_routes_to_both_consumers(plugin_cls, mock_logger):
    """A single MatterClient's on_late_response hook serves two different
    senders (commission_with_code, open_commissioning_window) — each claims
    only its own context via isinstance, so both run unconditionally rather
    than this method dispatching on type itself."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    stub = SimpleNamespace(
        jobs=MagicMock(), logger=mock_logger,
        _note_late_share_response=MagicMock(),
    )
    late = SimpleNamespace(context="whatever")
    plugin_cls._on_late_matter_response(stub, late)
    stub.jobs.note_late_response.assert_called_once_with(late)
    stub._note_late_share_response.assert_called_once_with(late)


def test_on_late_matter_response_still_notes_share_when_jobs_is_none(plugin_cls, mock_logger):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    stub = SimpleNamespace(jobs=None, logger=mock_logger, _note_late_share_response=MagicMock())
    late = SimpleNamespace(context="whatever")
    plugin_cls._on_late_matter_response(stub, late)
    stub._note_late_share_response.assert_called_once_with(late)


@pytest.fixture
def plugin_module(mock_indigo_base):
    import importlib
    import plugin as pm
    importlib.reload(pm)
    return pm


# ---------------------------------------------------------------------------
# issue #293's calibration extension — "Calibrate Colour-Temperature Bounds"
# action wiring (actionCalibrateCtBounds / getCtCalibrationScope). The sweep
# itself is unit-tested in tests/test_ct_calibration.py; this pins only that
# the action callback parses props correctly and delegates to the engine.
# ---------------------------------------------------------------------------
def test_action_calibrate_ct_bounds_all_scope_starts_the_engine_for_every_device(
        plugin_cls, plugin_module, mock_logger):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    stub = SimpleNamespace(
        logger=mock_logger, _ct_calibration=MagicMock(),
        _truthy=plugin_cls._truthy,
    )
    action = SimpleNamespace(props={"scope": plugin_module.ALL_OPTION_ID, "skipLit": True})
    plugin_cls.actionCalibrateCtBounds(stub, action)
    stub._ct_calibration.start.assert_called_once_with(device_ids=None, skip_lit=True)


def test_action_calibrate_ct_bounds_one_device_scope_starts_the_engine_for_that_id(
        plugin_cls, mock_logger):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    stub = SimpleNamespace(
        logger=mock_logger, _ct_calibration=MagicMock(),
        _truthy=plugin_cls._truthy,
    )
    # A scripted executeAction call can hand an int where the picker would
    # have handed a str — both must resolve to the same device id.
    action = SimpleNamespace(props={"scope": 123, "skipLit": False})
    plugin_cls.actionCalibrateCtBounds(stub, action)
    stub._ct_calibration.start.assert_called_once_with(device_ids=[123], skip_lit=False)


def test_action_calibrate_ct_bounds_missing_scope_defaults_to_all(
        plugin_cls, plugin_module, mock_logger):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    stub = SimpleNamespace(
        logger=mock_logger, _ct_calibration=MagicMock(),
        _truthy=plugin_cls._truthy,
    )
    action = SimpleNamespace(props={})  # no ConfigUI ran (trigger/schedule call)
    plugin_cls.actionCalibrateCtBounds(stub, action)
    stub._ct_calibration.start.assert_called_once_with(device_ids=None, skip_lit=True)


def test_action_calibrate_ct_bounds_invalid_device_scope_logs_error_and_does_not_start(
        plugin_cls, mock_logger):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    stub = SimpleNamespace(
        logger=mock_logger, _ct_calibration=MagicMock(),
        _truthy=plugin_cls._truthy,
    )
    action = SimpleNamespace(props={"scope": "not-a-device-id"})
    plugin_cls.actionCalibrateCtBounds(stub, action)
    stub._ct_calibration.start.assert_not_called()
    assert mock_logger.error.called


def test_action_calibrate_ct_bounds_before_startup_logs_error_and_does_not_raise(
        plugin_cls, plugin_module, mock_logger):
    from types import SimpleNamespace
    stub = SimpleNamespace(logger=mock_logger, _ct_calibration=None, _truthy=plugin_cls._truthy)
    action = SimpleNamespace(props={"scope": plugin_module.ALL_OPTION_ID})
    plugin_cls.actionCalibrateCtBounds(stub, action)  # must not raise
    assert mock_logger.error.called


def test_get_ct_calibration_scope_lists_all_then_ct_role_exports_only(plugin_cls, mock_logger):
    from types import SimpleNamespace

    class _FakeExports:
        def __init__(self, entries):
            self._entries = entries

        def all(self):
            return self._entries

    entry_ct = SimpleNamespace(indigo_device_id=800, role="colorTemperatureLight")
    entry_other = SimpleNamespace(indigo_device_id=801, role="onOffLight")
    stub = SimpleNamespace(
        logger=mock_logger,
        exports=_FakeExports([entry_ct, entry_other]),
        _indigo_device=lambda device_id: SimpleNamespace(name="CT Lamp") if device_id == 800 else None,
    )
    options = plugin_cls.getCtCalibrationScope(stub)
    assert options[0][0] == "all"
    assert ("800", "CT Lamp") in options
    assert not any(value == "801" for value, _label in options)


def test_get_ct_calibration_scope_before_startup_still_offers_all(plugin_cls, mock_logger):
    from types import SimpleNamespace
    stub = SimpleNamespace(logger=mock_logger, exports=None)
    options = plugin_cls.getCtCalibrationScope(stub)
    assert options == [("all", "All exported colour-temperature lights")]


class TestServerLocation:
    def test_explicit_local(self, plugin_module):
        assert plugin_module.server_location({"serverLocation": "local"}) == "local"

    def test_explicit_remote(self, plugin_module):
        assert plugin_module.server_location({"serverLocation": "remote"}) == "remote"

    def test_migrates_managed_to_local(self, plugin_module):
        # pre-2026.6 prefs: no serverLocation, LaunchAgent was managed
        assert plugin_module.server_location({"manageLaunchAgent": True}) == "local"

    def test_migrates_remote_host_to_remote(self, plugin_module):
        # pre-2026.6 prefs: not managed, host on another machine → connect-only
        assert plugin_module.server_location(
            {"manageLaunchAgent": False, "matterServerHost": "192.168.1.20"}) == "remote"

    def test_empty_prefs_default_local(self, plugin_module):
        # fresh install → turnkey local (matches PluginConfig.xml default)
        assert plugin_module.server_location({}) == "local"

    def test_loopback_self_run_is_local(self, plugin_module):
        # not managed but host is loopback → fold into turnkey local
        assert plugin_module.server_location(
            {"manageLaunchAgent": False, "matterServerHost": "localhost"}) == "local"


class TestSanitizeHost:
    def test_strips_scheme_and_embedded_port(self, plugin_module):
        # the exact paste from the field
        assert plugin_module.sanitize_host("http://jobs2.local:8176") == "jobs2.local"

    def test_strips_path(self, plugin_module):
        assert plugin_module.sanitize_host("jobs2.local/ws") == "jobs2.local"

    def test_plain_host_untouched(self, plugin_module):
        assert plugin_module.sanitize_host("192.168.1.20") == "192.168.1.20"

    def test_trims_whitespace(self, plugin_module):
        assert plugin_module.sanitize_host("  jobs2.local  ") == "jobs2.local"

    def test_ipv6_literal_preserved(self, plugin_module):
        # multiple colons → not treated as host:port
        assert plugin_module.sanitize_host("fd57::1") == "fd57::1"

    def test_blank_stays_blank(self, plugin_module):
        assert plugin_module.sanitize_host("") == ""


# ---------------------------------------------------------------------------
# Issue #147 — retired menu names must not survive anywhere a user reads
# ---------------------------------------------------------------------------

#: Menu names retired by the #147 terminology sweep. A message or doc that
#: still uses one sends the user to a menu item that no longer exists — and
#: the #147 review found exactly that, twice, in strings WRAPPED across
#: source lines, which no grep of the source text can see. Python strings are
#: therefore collected from the AST (adjacent literals concatenate) and docs
#: are scanned with newlines collapsed.
RETIRED_MENU_NAMES = [
    "Install/update matter-server",
    "Restart matter-server",
    "Reinstall matter-server (clean)…",
    "Open matter-server log…",
    "Install/update the Matter export bridge",
    "Reinstall the Matter export bridge (clean)…",
    "Stop the Matter export bridge…",
    "Reset Matter Export Pairings…",
]

#: Docs a user (or the next session) follows today. The PRDs are deliberately
#: absent: they are frozen planning records whose milestone tables name the
#: menus as they were when each milestone landed.
SCANNED_DOCS = [
    Path(__file__).parent.parent / "README.md",
    Path(__file__).parent.parent / "bridge-node" / "README.md",
    Path(__file__).parent.parent / "docs" / "INSTALL.md",
    Path(__file__).parent.parent / "docs" / "MATTER.md",
]


def _py_string_constants(path):
    import ast
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return [n.value for n in ast.walk(tree)
            if isinstance(n, ast.Constant) and isinstance(n.value, str)]


@pytest.mark.parametrize("retired", RETIRED_MENU_NAMES)
def test_no_python_string_names_a_retired_menu_item(retired):
    offenders = []
    for py in sorted(SERVER_PLUGIN.glob("*.py")):
        for value in _py_string_constants(py):
            if retired in value:
                offenders.append(py.name)
                break
    assert not offenders, (
        f"{offenders} still reference the retired menu name {retired!r} — "
        "the menu was renamed in #147; users cannot find the old name")


@pytest.mark.parametrize("doc", SCANNED_DOCS, ids=lambda p: p.name)
def test_no_current_doc_names_a_retired_menu_item(doc):
    # Newlines collapsed so a name wrapped across lines cannot hide — the
    # exact way both #147 review criticals escaped the original sweep.
    text = " ".join(doc.read_text(encoding="utf-8").split())
    hits = [name for name in RETIRED_MENU_NAMES if name in text]
    assert not hits, f"{doc.name} still references retired menu name(s): {hits}"


#: Matches `import plugin` / `from plugin import ...` but not `plugin_constants`
#: or any other `plugin_`-prefixed module — the trailing `\b` fails right after
#: "plugin" when the next character is the word-character `_`.
_BACK_IMPORT_RE = re.compile(r"^\s*(import plugin\b|from plugin\b\s+import)")


def test_no_mixin_module_imports_plugin():
    """The dependency arrows point away from plugin.py — a back-import would
    make the extraction a cycle waiting to happen (issue #146)."""
    for path in SERVER_PLUGIN.rglob("*.py"):
        if path.name == "plugin.py":
            continue
        src = path.read_text(encoding="utf-8")
        offenders = [line for line in src.splitlines() if _BACK_IMPORT_RE.match(line)]
        assert not offenders, f"{path.name} back-imports plugin: {offenders}"


def test_plugin_modules_eviction_tuple_matches_real_files():
    """conftest's ``_PLUGIN_MODULES`` eviction uses ``raising=False``, so a
    typo'd or renamed entry would silently no-op forever — pin each entry to a
    real module file (issue #146)."""
    from conftest import _PLUGIN_MODULES

    for name in _PLUGIN_MODULES:
        assert (SERVER_PLUGIN / f"{name}.py").is_file(), (
            f"conftest._PLUGIN_MODULES entry {name!r} has no matching Server Plugin file"
        )


def test_every_mixin_module_is_evicted_between_tests():
    """The OTHER direction, and the one that bites: a NEW mixin that nobody adds
    to ``_PLUGIN_MODULES`` is not evicted, so it caches the first test's indigo
    mock and every later test drives a stale module — green, and wrong (#146).

    The forward check above cannot see that: it only pins the entries that are
    already there. Adding ``diagnostics_menu_mixin`` (#191) hit exactly this.
    """
    from conftest import _PLUGIN_MODULES

    on_disk = {p.stem for p in SERVER_PLUGIN.glob("*_mixin.py")}
    missing = sorted(on_disk - set(_PLUGIN_MODULES))
    assert not missing, (
        f"mixin module(s) {missing} are not in conftest._PLUGIN_MODULES, so they keep "
        f"the first test's mocked indigo module for the rest of the session"
    )


# ---------------------------------------------------------------------------
# issue #186 — the Edit Device dialog's Device Settings section
#
# These exercise the Indigo-facing callbacks; the decision logic they delegate
# to is covered in test_device_settings.py.
# ---------------------------------------------------------------------------

async def _async_none(*_args, **_kwargs):
    return None


def _async_value(value):
    async def _read(*_args, **_kwargs):
        return value
    return _read


_FP300_LIMITS = {
    (0x0406, 0x0004): {"0": 1, "1": 300, "2": 10},   # real wire shape
    (0x0080, 0x0001): 3,
}

#: AttributeList (0xFFFB) per cluster, as the live FP300 reports it — the
#: capability gate. Occupancy carries HoldTime (3); BooleanStateConfiguration
#: carries CurrentSensitivityLevel (0).
_FP300_ATTR_LISTS = {
    0x0406: [0, 1, 2, 3, 4, 65528, 65529, 65531, 65532, 65533],
    0x0080: [0, 1, 2, 65528, 65529, 65531, 65532, 65533],
}


_UNSET = object()


def _seeded_call(method, plugin_cls, stub, valuesDict, *rest):
    """Call a Save-time callback the way Indigo does: the dialog was OPENED first, so a
    seed is remembered (without one, nothing can be called an edit - PR #388)."""
    type_id, dev_id = rest[-2], rest[-1]
    if dev_id not in vars(stub).get("_dialog_seeds", {}):
        plugin_cls.getDeviceConfigUiValues(
            stub, {k: valuesDict[k] for k in ("nodeId", "endpointId") if k in valuesDict}, type_id, dev_id)
    return getattr(plugin_cls, method)(stub, valuesDict, *rest)



def _settings_stub(plugin_cls, mock_logger, limits=None, runtime=None, matter=_UNSET,
                   attr_lists=None):
    """A Plugin stand-in wired to a limits table instead of a live node.

    ``_setting_limits_lookup`` is bound from the real class rather than mocked:
    it is the seam every settings callback goes through, so stubbing it would
    test nothing.
    """
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    table = _FP300_LIMITS if limits is None else limits
    device_sync = MagicMock()
    # Explicit, so a MagicMock's truthy auto-attribute can never silently mean "read".
    device_sync.setting_primed.return_value = True
    device_sync.setting_limits.side_effect = (
        lambda node, ep, cluster, attr: table.get((cluster, attr)))
    lists = _FP300_ATTR_LISTS if attr_lists is None else attr_lists
    device_sync.attribute_list.side_effect = (
        lambda node, ep, cluster: lists.get(cluster))
    if matter is _UNSET:
        matter = SimpleNamespace(connected=True)
    stub = SimpleNamespace(device_sync=device_sync, logger=mock_logger,
                           runtime=runtime, matter=matter)
    stub._setting_limits_lookup = (
        lambda props: plugin_cls._setting_limits_lookup(stub, props))
    stub._device_states = lambda dev_id: plugin_cls._device_states(stub, dev_id)
    stub._setting_attribute_list_lookup = (
        lambda props: plugin_cls._setting_attribute_list_lookup(stub, props))
    stub._has_matter_node = plugin_cls._has_matter_node
    stub._log_setting_skips = lambda dev_id: plugin_cls._log_setting_skips(stub, dev_id)
    stub._setting_primed_lookup = lambda dev_id: plugin_cls._setting_primed_lookup(stub, dev_id)
    stub._setting_unread_label_lookup = lambda dev_id: plugin_cls._setting_unread_label_lookup(stub, dev_id)
    stub._apply_setting = lambda *args: plugin_cls._apply_setting(stub, *args)
    return stub


def _fp300_dev(states=None):
    from types import SimpleNamespace
    return SimpleNamespace(
        id=5, name="Landing Presence", deviceTypeId="matterMotionSensor",
        pluginProps={"nodeId": "56", "endpointId": "1"},
        states={"holdTime": 10, "sensitivityLevel": 1} if states is None else states,
    )


def test_config_ui_values_seed_the_dialog_from_device_state(plugin_cls, mock_indigo_base, mock_logger):
    mock_indigo_base.devices = {5: _fp300_dev()}
    stub = _settings_stub(plugin_cls, mock_logger)
    values, _errors = plugin_cls.getDeviceConfigUiValues(
        stub, {"nodeId": "56", "endpointId": "1"}, "matterMotionSensor", 5)
    assert values["hasHoldTime"] == "yes"
    assert values["holdTime"] == "10"
    assert values["holdTimeRange"] == "1-300 seconds"


def test_config_ui_values_hide_settings_the_device_lacks(plugin_cls, mock_indigo_base, mock_logger):
    mock_indigo_base.devices = {5: _fp300_dev()}
    stub = _settings_stub(plugin_cls, mock_logger, limits={(0x0080, 0x0001): 3})
    values, _errors = plugin_cls.getDeviceConfigUiValues(
        stub, {"nodeId": "56", "endpointId": "1"}, "matterMotionSensor", 5)
    assert values["hasHoldTime"] == "no"
    assert values["hasSensitivity"] == "yes"


def test_config_ui_values_survive_a_device_that_has_no_node_yet(plugin_cls, mock_indigo_base, mock_logger):
    mock_indigo_base.devices = {}
    stub = _settings_stub(plugin_cls, mock_logger)
    values, _errors = plugin_cls.getDeviceConfigUiValues(stub, {}, "matterMotionSensor", 0)
    assert values["hasAnySetting"] == "no"


def test_config_ui_values_keep_the_dialog_alive_if_the_lookup_explodes(plugin_cls, mock_indigo_base, mock_logger):
    """A broken settings section must never stop a user opening the dialog."""
    from unittest.mock import MagicMock
    mock_indigo_base.devices = {5: _fp300_dev()}
    stub = _settings_stub(plugin_cls, mock_logger)
    stub.device_sync.setting_limits.side_effect = RuntimeError("boom")
    values, _errors = plugin_cls.getDeviceConfigUiValues(
        stub, {"nodeId": "56", "endpointId": "1"}, "matterMotionSensor", 5)
    assert values["nodeId"] == "56"          # the rest of the dialog is intact
    assert values["hasHoldTime"] == "no"     # and the settings simply hide


# ---------------------------------------------------------------------------
# issue #204 final stage — SurveyLog surfaced on the matterNode Edit Device
# dialog's read-only survey summary field
# ---------------------------------------------------------------------------

def _node_dev_stub(plugin_cls, mock_logger, device_sync=None):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    dev_sync = device_sync if device_sync is not None else MagicMock()
    stub = SimpleNamespace(device_sync=dev_sync, logger=mock_logger)
    stub._setting_limits_lookup = lambda props: plugin_cls._setting_limits_lookup(stub, props)
    stub._device_states = lambda dev_id: plugin_cls._device_states(stub, dev_id)
    stub._setting_attribute_list_lookup = (
        lambda props: plugin_cls._setting_attribute_list_lookup(stub, props))
    stub._has_matter_node = plugin_cls._has_matter_node
    stub._log_setting_skips = lambda dev_id: plugin_cls._log_setting_skips(stub, dev_id)
    stub._survey_summary_for = lambda props: plugin_cls._survey_summary_for(stub, props)
    stub._setting_primed_lookup = lambda dev_id: plugin_cls._setting_primed_lookup(stub, dev_id)
    stub._setting_unread_label_lookup = lambda dev_id: plugin_cls._setting_unread_label_lookup(stub, dev_id)
    return stub


def test_config_ui_values_matterNode_shows_the_survey_summary(plugin_cls, mock_indigo_base, mock_logger):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    node_dev = SimpleNamespace(id=9, name="Landing Node", deviceTypeId="matterNode",
                               pluginProps={"nodeId": "45"}, states={})
    mock_indigo_base.devices = {9: node_dev}
    device_sync = MagicMock()
    device_sync.survey_log.fingerprint_for.return_value = "1.2.3#[[1,40,5]]"
    stub = _node_dev_stub(plugin_cls, mock_logger, device_sync)
    values, _errors = plugin_cls.getDeviceConfigUiValues(stub, {"nodeId": "45"}, "matterNode", 9)
    device_sync.survey_log.fingerprint_for.assert_called_once_with(45)
    assert values["lastSurveySummary"] == "Last survey: 1 settable attribute not yet offered."


def test_config_ui_values_matterNode_defaults_to_not_yet_surveyed(plugin_cls, mock_indigo_base, mock_logger):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    node_dev = SimpleNamespace(id=9, name="Landing Node", deviceTypeId="matterNode",
                               pluginProps={"nodeId": "45"}, states={})
    mock_indigo_base.devices = {9: node_dev}
    device_sync = MagicMock()
    device_sync.survey_log.fingerprint_for.return_value = None
    stub = _node_dev_stub(plugin_cls, mock_logger, device_sync)
    values, _errors = plugin_cls.getDeviceConfigUiValues(stub, {"nodeId": "45"}, "matterNode", 9)
    assert values["lastSurveySummary"] == "Not yet surveyed."


def test_config_ui_values_matterNode_survives_no_survey_log(plugin_cls, mock_indigo_base, mock_logger):
    """device_sync.survey_log is only injected in plugin.startup — a dialog
    opened before that (or in a test) must not raise."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    node_dev = SimpleNamespace(id=9, name="Landing Node", deviceTypeId="matterNode",
                               pluginProps={"nodeId": "45"}, states={})
    mock_indigo_base.devices = {9: node_dev}
    device_sync = MagicMock()
    device_sync.survey_log = None
    stub = _node_dev_stub(plugin_cls, mock_logger, device_sync)
    values, _errors = plugin_cls.getDeviceConfigUiValues(stub, {"nodeId": "45"}, "matterNode", 9)
    assert values["lastSurveySummary"] == "Not yet surveyed."


def test_config_ui_values_matterNode_survey_summary_explosion_keeps_dialog_alive(
        plugin_cls, mock_indigo_base, mock_logger):
    """Fix C.1 (issue #204 review): ``_survey_summary_for`` must run INSIDE the
    settings section's 'never block the dialog' try/except. Before this fix an
    exception here escaped ``getDeviceConfigUiValues`` entirely, skipping the
    ``indigo.Dict(...)`` return and hitting the C++ bridge with nothing at all
    — the #186 failure mode."""
    from types import SimpleNamespace
    node_dev = SimpleNamespace(id=9, name="Landing Node", deviceTypeId="matterNode",
                               pluginProps={"nodeId": "45"}, states={})
    mock_indigo_base.devices = {9: node_dev}
    stub = _node_dev_stub(plugin_cls, mock_logger)
    stub._survey_summary_for = lambda props: (_ for _ in ()).throw(RuntimeError("boom"))
    values, _errors = plugin_cls.getDeviceConfigUiValues(stub, {"nodeId": "45"}, "matterNode", 9)
    assert values["nodeId"] == "45"          # the rest of the dialog is intact
    assert "lastSurveySummary" not in values  # the field itself just doesn't seed
    assert mock_logger.exception.called


def test_config_ui_values_non_node_types_get_no_survey_summary_field(plugin_cls, mock_indigo_base, mock_logger):
    mock_indigo_base.devices = {5: _fp300_dev()}
    stub = _settings_stub(plugin_cls, mock_logger)
    values, _errors = plugin_cls.getDeviceConfigUiValues(
        stub, {"nodeId": "56", "endpointId": "1"}, "matterMotionSensor", 5)
    assert "lastSurveySummary" not in values


def test_validate_rejects_an_out_of_range_hold_time(plugin_cls, mock_indigo_base, mock_logger):
    mock_indigo_base.devices = {5: _fp300_dev()}
    stub = _settings_stub(plugin_cls, mock_logger)
    ok, _values, errors = _seeded_call("validateDeviceConfigUi", plugin_cls, 
        stub, {"nodeId": "56", "endpointId": "1", "holdTime": "9999"},
        "matterMotionSensor", 5)
    assert ok is False
    assert "1 and 300" in errors["holdTime"]


def test_validate_accepts_an_in_range_hold_time(plugin_cls, mock_indigo_base, mock_logger):
    mock_indigo_base.devices = {5: _fp300_dev()}
    stub = _settings_stub(plugin_cls, mock_logger)
    result = _seeded_call("validateDeviceConfigUi", plugin_cls, 
        stub, {"nodeId": "56", "endpointId": "1", "holdTime": "45"},
        "matterMotionSensor", 5)
    assert result[0] is True


def test_settings_picker_offers_the_devices_own_level_count(plugin_cls, mock_indigo_base, mock_logger):
    mock_indigo_base.devices = {5: _fp300_dev()}
    stub = _settings_stub(plugin_cls, mock_logger)
    rows = plugin_cls.getSettingOptions(
        stub, filter="sensitivityLevel",
        valuesDict={"nodeId": "56", "endpointId": "1"},
        typeId="matterMotionSensor", targetId=5)
    assert [value for value, _label in rows] == ["0", "1", "2"]


def test_settings_picker_is_empty_when_the_device_does_not_support_it(plugin_cls, mock_indigo_base, mock_logger):
    """Unlike the #85 ACTION's picker, which must always offer something: this
    field is not shown at all unless the bounds are known, so there is nothing
    to guess about."""
    mock_indigo_base.devices = {5: _fp300_dev()}
    stub = _settings_stub(plugin_cls, mock_logger, limits={})
    rows = plugin_cls.getSettingOptions(
        stub, filter="sensitivityLevel",
        valuesDict={"nodeId": "56", "endpointId": "1"},
        typeId="matterMotionSensor", targetId=5)
    assert rows == []


def test_closing_the_dialog_submits_only_changed_settings(plugin_cls, mock_indigo_base, mock_logger):
    from unittest.mock import MagicMock
    mock_indigo_base.devices = {5: _fp300_dev()}
    runtime = MagicMock()
    stub = _settings_stub(plugin_cls, mock_logger, runtime=runtime, matter=MagicMock())
    stub._apply_setting = MagicMock(return_value="coro")
    _seeded_call("closedDeviceConfigUi", plugin_cls, 
        stub, {"nodeId": "56", "endpointId": "1", "holdTime": "30",
               "sensitivityLevel": "1"},
        False, "matterMotionSensor", 5)
    assert runtime.submit.call_count == 1
    plan = stub._apply_setting.call_args.args[3]
    assert (plan.setting.key, plan.value) == ("holdTime", 30)


def test_cancelling_the_dialog_writes_nothing(plugin_cls, mock_indigo_base, mock_logger):
    from unittest.mock import MagicMock
    mock_indigo_base.devices = {5: _fp300_dev()}
    runtime = MagicMock()
    stub = _settings_stub(plugin_cls, mock_logger, runtime=runtime, matter=MagicMock())
    _seeded_call("closedDeviceConfigUi", plugin_cls, 
        stub, {"nodeId": "56", "endpointId": "1", "holdTime": "30"},
        True, "matterMotionSensor", 5)
    runtime.submit.assert_not_called()


def test_saving_an_unchanged_dialog_writes_nothing(plugin_cls, mock_indigo_base, mock_logger):
    from unittest.mock import MagicMock
    mock_indigo_base.devices = {5: _fp300_dev()}
    runtime = MagicMock()
    stub = _settings_stub(plugin_cls, mock_logger, runtime=runtime, matter=MagicMock())
    _seeded_call("closedDeviceConfigUi", plugin_cls, 
        stub, {"nodeId": "56", "endpointId": "1", "holdTime": "10",
               "sensitivityLevel": "1"},
        False, "matterMotionSensor", 5)
    runtime.submit.assert_not_called()


def test_a_device_type_with_no_settings_never_touches_the_settings_path(plugin_cls, mock_indigo_base, mock_logger):
    from unittest.mock import MagicMock
    mock_indigo_base.devices = {}
    runtime = MagicMock()
    stub = _settings_stub(plugin_cls, mock_logger, runtime=runtime, matter=MagicMock())
    _seeded_call("closedDeviceConfigUi", plugin_cls, stub, {"nodeId": "56", "endpointId": "1"},
                                    False, "matterTemperatureSensor", 5)
    runtime.submit.assert_not_called()
    stub.device_sync.setting_limits.assert_not_called()


def test_settings_are_not_applied_while_the_connection_is_down(plugin_cls, mock_indigo_base, mock_logger):
    """Better an error naming the reason than a write silently dropped."""
    mock_indigo_base.devices = {5: _fp300_dev()}
    stub = _settings_stub(plugin_cls, mock_logger, runtime=None, matter=None)
    _seeded_call("closedDeviceConfigUi", plugin_cls, 
        stub, {"nodeId": "56", "endpointId": "1", "holdTime": "30"},
        False, "matterMotionSensor", 5)
    assert any("not running" in str(c) for c in mock_logger.error.call_args_list)


def _run_apply(plugin_cls, stub, plan, dev_id=5):
    import asyncio
    return asyncio.run(plugin_cls._apply_setting(stub, 56, 1, dev_id, plan))


def _hold_time_plan(value=30, previous=10):
    from matter_handlers.settings import settings_for_type
    from device_settings import PlannedWrite
    setting = next(s for s in settings_for_type("matterMotionSensor")
                   if s.key == "holdTime")
    return PlannedWrite(setting, value, previous)


def test_a_verified_setting_is_written_through_to_the_device_state(plugin_cls, mock_indigo_base, mock_logger):
    """Not an optimistic echo — the read-back already proved the value is on
    the device before this state write happens."""
    from unittest.mock import MagicMock
    mock_indigo_base.devices = {5: _fp300_dev()}
    stub = _settings_stub(plugin_cls, mock_logger, matter=MagicMock())
    stub.matter.write = _async_none
    stub.matter.read = _async_value(30)
    _run_apply(plugin_cls, stub, _hold_time_plan())
    stub.device_sync.apply_states.assert_called_once_with(
        5, [{"key": "holdTime", "value": 30}])
    assert mock_logger.info.called


def test_a_lying_device_leaves_the_state_alone_and_flags_the_device(plugin_cls, mock_indigo_base, mock_logger):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    dev = _fp300_dev()
    dev.setErrorStateOnServer = MagicMock()
    mock_indigo_base.devices = {5: dev}
    stub = _settings_stub(plugin_cls, mock_logger, matter=MagicMock())
    stub.matter.write = _async_none
    stub.matter.read = _async_value(10)     # ACKed the write, kept the old value
    _run_apply(plugin_cls, stub, _hold_time_plan())
    assert mock_logger.error.called
    dev.setErrorStateOnServer.assert_not_called()
    # The requested value is NEVER written — that would be the optimistic echo
    # this feature exists to kill. What IS written is what the read-back proved
    # the device actually holds, so the dialog (which re-seeds from state)
    # cannot show a value the device never adopted.
    stub.device_sync.apply_states.assert_called_once_with(
        5, [{"key": "holdTime", "value": 10}], clear_error=False)


def test_a_failed_flag_on_a_LIVE_device_warns_rather_than_going_quiet(
        plugin_cls, mock_indigo_base, mock_logger):
    """The write failure is already reported at ERROR; this is about the RECORD
    of it not sticking.

    The dialog re-seeds from state, so if the honest read-back value cannot be
    written the user is shown a setting the device never adopted — the exact
    divergence the write exists to prevent. That must not be a debug line
    indistinguishable from 'the device was deleted' (issue #310).
    """
    from unittest.mock import MagicMock
    dev = _fp300_dev()
    mock_indigo_base.devices = {5: dev}
    stub = _settings_stub(plugin_cls, mock_logger, matter=MagicMock())
    stub.device_sync.apply_states.side_effect = RuntimeError("server not answering")
    stub.matter.write = _async_none
    stub.matter.read = _async_value(10)          # ACKed the write, kept the old value
    _run_apply(plugin_cls, stub, _hold_time_plan())

    assert any("may show a value the device never adopted" in str(call.args)
               for call in mock_logger.warning.call_args_list), \
        "a failed record of a failed setting must say what the user will now see"


def test_a_device_deleted_mid_flight_is_not_warned_about(
        plugin_cls, mock_indigo_base, mock_logger):
    """The other half. _apply_setting runs on the loop seconds after the dialog
    closed, so the user deleting the device in between is routine — there is
    nothing left to flag and nothing to keep honest."""
    from unittest.mock import MagicMock
    mock_indigo_base.devices = {}                # a real dict: a real KeyError
    stub = _settings_stub(plugin_cls, mock_logger, matter=MagicMock())
    stub.matter.write = _async_none
    stub.matter.read = _async_value(10)
    _run_apply(plugin_cls, stub, _hold_time_plan())

    assert not any("may show a value the device never adopted" in str(call.args)
                   for call in mock_logger.warning.call_args_list)


# --- issue #360: the same dialog on dimmers and colour dimmers -------------

_DIMMER_ATTR_LISTS = {0x0006: [0, 16384, 16385, 16386, 16387, 65528, 65529, 65531, 65532, 65533]}
_DIMMER_TYPES = ["matterDimmer", "matterColorDimmer"]


def _dimmer_dev(type_id, states=None):
    from types import SimpleNamespace
    return SimpleNamespace(
        id=7, name="Lamp", deviceTypeId=type_id,
        pluginProps={"nodeId": "6", "endpointId": "1"},
        states={"onOffState": False, "startUpOnOff": 1} if states is None else states)


@pytest.mark.parametrize("type_id", _DIMMER_TYPES)
def test_a_dimmers_dialog_is_seeded_with_the_current_value(plugin_cls, mock_indigo_base,
                                                           mock_logger, type_id):
    mock_indigo_base.devices = {7: _dimmer_dev(type_id)}
    stub = _settings_stub(plugin_cls, mock_logger, limits={}, attr_lists=_DIMMER_ATTR_LISTS)
    values, _errors = plugin_cls.getDeviceConfigUiValues(
        stub, {"nodeId": "6", "endpointId": "1"}, type_id, 7)
    assert values["hasStartUpOnOff"] == "yes"
    assert values["startUpOnOff"] == "1"


@pytest.mark.parametrize("type_id", _DIMMER_TYPES)
def test_a_dimmer_lacking_the_attribute_gets_no_settings_section(plugin_cls, mock_indigo_base,
                                                                 mock_logger, type_id):
    mock_indigo_base.devices = {7: _dimmer_dev(type_id)}
    stub = _settings_stub(plugin_cls, mock_logger, limits={},
                          attr_lists={0x0006: [0, 65528, 65531]})
    values, _errors = plugin_cls.getDeviceConfigUiValues(
        stub, {"nodeId": "6", "endpointId": "1"}, type_id, 7)
    assert values["hasStartUpOnOff"] == "no" and values["hasAnySetting"] == "no"


@pytest.mark.parametrize("type_id", _DIMMER_TYPES)
def test_a_dimmers_picker_offers_the_three_spec_values(plugin_cls, mock_indigo_base,
                                                       mock_logger, type_id):
    mock_indigo_base.devices = {7: _dimmer_dev(type_id)}
    stub = _settings_stub(plugin_cls, mock_logger, limits={}, attr_lists=_DIMMER_ATTR_LISTS)
    rows = plugin_cls.getSettingOptions(
        stub, filter="startUpOnOff", valuesDict={"nodeId": "6", "endpointId": "1"},
        typeId=type_id, targetId=7)
    # the three spec values, behind #441's always-listed "Previous state" row
    assert [value for value, _label in rows] == ["255", "0", "1", "2"]


@pytest.mark.parametrize("type_id", _DIMMER_TYPES)
def test_closing_a_dimmers_dialog_submits_the_changed_setting(plugin_cls, mock_indigo_base,
                                                              mock_logger, type_id):
    from unittest.mock import MagicMock
    mock_indigo_base.devices = {7: _dimmer_dev(type_id)}
    runtime = MagicMock()
    stub = _settings_stub(plugin_cls, mock_logger, limits={}, runtime=runtime,
                          matter=MagicMock(), attr_lists=_DIMMER_ATTR_LISTS)
    stub._apply_setting = MagicMock(return_value="coro")
    _seeded_call("closedDeviceConfigUi", plugin_cls, 
        stub, {"nodeId": "6", "endpointId": "1", "startUpOnOff": "2"}, False, type_id, 7)
    assert runtime.submit.call_count == 1
    node_id, endpoint_id, dev_id, plan = stub._apply_setting.call_args.args
    assert (node_id, endpoint_id, dev_id) == (6, 1, 7)
    assert (plan.setting.cluster, plan.setting.attribute, plan.value) == (0x0006, 0x4003, 2)


@pytest.mark.parametrize("type_id", _DIMMER_TYPES)
def test_a_dimmer_write_the_device_ignores_flags_the_device_and_keeps_the_real_value(
        plugin_cls, mock_indigo_base, mock_logger, type_id):
    """The existing failure surface, on a dimmer: ERROR line, error state, and
    the state is set to what the device holds — never to the asked-for value."""
    from unittest.mock import MagicMock
    from matter_handlers.settings import settings_for_type
    from device_settings import PlannedWrite
    dev = _dimmer_dev(type_id)
    dev.setErrorStateOnServer = MagicMock()
    mock_indigo_base.devices = {7: dev}
    stub = _settings_stub(plugin_cls, mock_logger, matter=MagicMock())
    stub.matter.write = _async_none
    stub.matter.read = _async_value(1)          # ACKed, kept the old value
    plan = PlannedWrite(settings_for_type(type_id)[0], 2, 1)
    _run_apply(plugin_cls, stub, plan, dev_id=7)
    assert mock_logger.error.called
    dev.setErrorStateOnServer.assert_not_called()
    stub.device_sync.apply_states.assert_called_once_with(
        7, [{"key": "startUpOnOff", "value": 1}], clear_error=False)


@pytest.mark.parametrize("type_id", _DIMMER_TYPES)
def test_a_dimmer_write_that_cannot_be_sent_or_read_never_touches_state(
        plugin_cls, mock_indigo_base, mock_logger, monkeypatch, type_id):
    import functools
    from unittest.mock import MagicMock
    import device_settings
    from matter_handlers.settings import settings_for_type
    dev = _dimmer_dev(type_id)
    dev.setErrorStateOnServer = MagicMock()
    mock_indigo_base.devices = {7: dev}
    stub = _settings_stub(plugin_cls, mock_logger, matter=MagicMock())

    async def boom(*_args, **_kwargs):
        raise TimeoutError("no answer")

    monkeypatch.setattr(device_settings, "apply_setting",
                        functools.partial(device_settings.apply_setting, sleep=_async_none))
    stub.matter.write = boom
    stub.matter.read = boom
    plan = device_settings.PlannedWrite(settings_for_type(type_id)[0], 2, 1)
    _run_apply(plugin_cls, stub, plan, dev_id=7)
    assert mock_logger.error.called
    dev.setErrorStateOnServer.assert_not_called()
    stub.device_sync.apply_states.assert_not_called()   # state not falsely updated


@pytest.mark.parametrize("type_id", _DIMMER_TYPES)
def test_a_dimmer_state_list_follows_its_own_attribute_list(plugin_cls, mock_indigo_base,
                                                            mock_logger, type_id):
    """#190 on a dimmer: gone on a positive NO, kept with the attribute, kept
    while unknown."""
    from types import SimpleNamespace
    dev = SimpleNamespace(id=7, name="Lamp", deviceTypeId=type_id,
                          pluginProps={"nodeId": "6", "endpointId": "1"})

    def keys(lists):
        plugin = _state_list_plugin(plugin_cls, mock_indigo_base, mock_logger, lists)
        # onOffState is native to the dimmer base type; startUpOnOff must be in
        # the type's own <States> (asserted against Devices.xml elsewhere).
        plugin.base_state_lists[type_id] = _relay_states()
        return [s["Key"] for s in plugin.getDeviceStateList(dev)]

    assert keys(_PLAIN_PLUG_LISTS) == ["onOffState"]
    assert keys(_LIGHTING_PLUG_LISTS) == ["onOffState", "startUpOnOff"]
    assert keys({}) == ["onOffState", "startUpOnOff"]


def test_the_test_fake_agrees_with_devices_xml_on_declared_states():
    """tests/indigo_fakes.py mirrors Devices.xml's <States> by hand, and the
    handlers' 'is this state on this device?' guard is only exercised if it does.

    Both directions: every state the fake invents must exist in the XML for that
    type, and every SETTING state the XML declares must be in the fake. (Not
    every XML state is expected in the fake: Supports*-driven built-ins are
    modelled separately.)
    """
    from indigo_fakes import _STATIC_DEVICE_TYPE_STATES
    for type_id, fake_states in _STATIC_DEVICE_TYPE_STATES.items():
        assert fake_states <= _device_state_ids(type_id), \
            f"the fake gives {type_id} states Devices.xml does not declare: " \
            f"{fake_states - _device_state_ids(type_id)}"
    setting_keys = {s.key for s in _declared_settings()}
    for setting in _declared_settings():
        for type_id in setting.device_types:
            assert setting.key in _STATIC_DEVICE_TYPE_STATES.get(type_id, set())
    for type_id in {t for s in _declared_settings() for t in s.device_types}:
        xml_settings = _device_state_ids(type_id) & setting_keys
        assert xml_settings <= _STATIC_DEVICE_TYPE_STATES.get(type_id, set())


# --- null ("previous state") at the callback level --------------------------

_NULL_ROW = ("255", "Previous state")


@pytest.mark.parametrize("type_id", _DIMMER_TYPES)
def test_the_picker_always_offers_the_previous_state_row_first(
        plugin_cls, mock_indigo_base, mock_logger, type_id):
    def rows_for(state):
        mock_indigo_base.devices = {7: _dimmer_dev(type_id, {"startUpOnOff": state})}
        stub = _settings_stub(plugin_cls, mock_logger, limits={}, attr_lists=_DIMMER_ATTR_LISTS)
        return plugin_cls.getSettingOptions(
            stub, filter="startUpOnOff", valuesDict={"nodeId": "6", "endpointId": "1"},
            typeId=type_id, targetId=7)

    # #441: previous is a real choice, so the row is listed whatever the device holds
    assert rows_for(255)[0] == _NULL_ROW and len(rows_for(255)) == 4
    for state in (0, 1, 2):
        assert rows_for(state)[0] == _NULL_ROW
        assert [v for v, _ in rows_for(state)] == ["255", "0", "1", "2"]


@pytest.mark.parametrize("type_id", _DIMMER_TYPES)
@pytest.mark.parametrize("state", [255, 0, 1, 2])
@pytest.mark.parametrize("other_edit", [False, True])
def test_an_untouched_startup_setting_never_validates_into_a_write(
        plugin_cls, mock_indigo_base, mock_logger, type_id, state, other_edit):
    """Whatever the device holds (including null), saving the dialog without
    touching the setting — even while editing another field — validates and
    submits nothing, and never reaches _apply_setting."""
    from unittest.mock import MagicMock
    dev = _dimmer_dev(type_id, {"onOffState": False, "startUpOnOff": state})
    mock_indigo_base.devices = {7: dev}
    runtime = MagicMock()
    stub = _settings_stub(plugin_cls, mock_logger, limits={}, runtime=runtime,
                          matter=MagicMock(), attr_lists=_DIMMER_ATTR_LISTS)

    def touched(*_a, **_k):
        raise AssertionError("_apply_setting must not be reached")

    stub._apply_setting = touched
    values, _ = plugin_cls.getDeviceConfigUiValues(
        stub, {"nodeId": "6", "endpointId": "1"}, type_id, 7)
    values = dict(values)
    if other_edit:
        values["nodeId"] = "6"
        values["vendorName"] = "Edited"
    ok = _seeded_call("validateDeviceConfigUi", plugin_cls, stub, dict(values), type_id, 7)
    assert ok[0] is True
    _seeded_call("closedDeviceConfigUi", plugin_cls, stub, dict(values), False, type_id, 7)
    runtime.submit.assert_not_called()


@pytest.mark.parametrize("type_id", _DIMMER_TYPES)
def test_validate_rejects_an_out_of_enum_value_on_a_dimmer_with_a_field_error(
        plugin_cls, mock_indigo_base, mock_logger, type_id):
    mock_indigo_base.devices = {7: _dimmer_dev(type_id)}
    stub = _settings_stub(plugin_cls, mock_logger, limits={}, attr_lists=_DIMMER_ATTR_LISTS)
    result = _seeded_call("validateDeviceConfigUi", plugin_cls, 
        stub, {"nodeId": "6", "endpointId": "1", "startUpOnOff": "7"}, type_id, 7)
    assert result[0] is False and "startUpOnOff" in result[2]


@pytest.mark.parametrize("type_id", _DIMMER_TYPES)
def test_picking_off_while_the_device_holds_null_submits_a_write_of_zero(
        plugin_cls, mock_indigo_base, mock_logger, type_id):
    from unittest.mock import MagicMock
    mock_indigo_base.devices = {7: _dimmer_dev(type_id, {"startUpOnOff": 255})}
    runtime = MagicMock()
    stub = _settings_stub(plugin_cls, mock_logger, limits={}, runtime=runtime,
                          matter=MagicMock(), attr_lists=_DIMMER_ATTR_LISTS)
    stub._apply_setting = MagicMock(return_value="coro")
    _seeded_call("closedDeviceConfigUi", plugin_cls, 
        stub, {"nodeId": "6", "endpointId": "1", "startUpOnOff": "0"}, False, type_id, 7)
    assert runtime.submit.call_count == 1
    plan = stub._apply_setting.call_args.args[3]
    assert (plan.value, plan.previous) == (0, 255)


@pytest.mark.parametrize("type_id", _DIMMER_TYPES)
def test_a_failed_write_whose_readback_is_null_records_the_null_value(
        plugin_cls, mock_indigo_base, mock_logger, type_id):
    """Neither stale (1) nor the requested value (0): what the device holds."""
    from unittest.mock import MagicMock
    from matter_handlers.settings import settings_for_type
    from device_settings import PlannedWrite
    dev = _dimmer_dev(type_id, {"startUpOnOff": 255})
    dev.setErrorStateOnServer = MagicMock()
    mock_indigo_base.devices = {7: dev}
    stub = _settings_stub(plugin_cls, mock_logger, matter=MagicMock())
    stub.matter.write = _async_none
    stub.matter.read = _async_value(None)
    _run_apply(plugin_cls, stub, PlannedWrite(settings_for_type(type_id)[0], 0, 255), dev_id=7)
    assert mock_logger.error.called
    stub.device_sync.apply_states.assert_called_once_with(
        7, [{"key": "startUpOnOff", "value": 255, "uiValue": "previous state"}],
        clear_error=False)


def test_a_crash_in_the_write_path_never_kills_the_loop(plugin_cls, mock_indigo_base,
                                                        mock_logger, monkeypatch):
    import functools
    from unittest.mock import MagicMock
    import device_settings
    mock_indigo_base.devices = {5: _fp300_dev()}
    stub = _settings_stub(plugin_cls, mock_logger, matter=MagicMock())

    async def boom(*_args, **_kwargs):
        raise RuntimeError("nope")

    # Skip the real retry backoff — this test is about the failure being
    # reported rather than escaping, not about how long we wait first.
    monkeypatch.setattr(device_settings, "apply_setting",
                        functools.partial(device_settings.apply_setting, sleep=_async_none))
    stub.matter.write = boom
    stub.matter.read = boom
    _run_apply(plugin_cls, stub, _hold_time_plan())
    assert mock_logger.exception.called or mock_logger.error.called
    stub.device_sync.apply_states.assert_not_called()


def test_device_config_ui_callbacks_have_snake_case_aliases(plugin_cls):
    """Indigo 2025.2's PluginBase carries both spellings and does not document
    which it dispatches on. camelCase is what this build calls, so these aliases
    guard against a future build preferring the other spelling."""
    for camel, snake in (
        ("getDeviceConfigUiValues", "get_device_config_ui_values"),
        ("validateDeviceConfigUi", "validate_device_config_ui"),
        ("closedDeviceConfigUi", "closed_device_config_ui"),
    ):
        assert hasattr(plugin_cls, camel), f"missing {camel}"
        assert hasattr(plugin_cls, snake), f"missing snake_case alias {snake}"


def test_config_ui_values_are_returned_as_an_indigo_dict(plugin_cls, mock_indigo_base, mock_logger):
    """Regression, found live on jarvis (#186): returning a plain dict fails
    inside Indigo's C++ bridge —

        Error in plugin execution UiGetValues2: No registered converter was able
        to extract a C++ reference to type CXmlDict from this Python object of
        type dict

    — and seeds NOTHING, so a section gated on hidden marker fields never
    appears and the only clue names an internal symbol, not this method."""
    import indigo
    mock_indigo_base.devices = {5: _fp300_dev()}
    stub = _settings_stub(plugin_cls, mock_logger)
    result = plugin_cls.getDeviceConfigUiValues(
        stub, {"nodeId": "56", "endpointId": "1"}, "matterMotionSensor", 5)
    assert isinstance(result, tuple) and len(result) == 2
    for part in result:
        assert isinstance(part, indigo.Dict)


def test_the_snake_case_alias_seeds_the_same_values(plugin_cls, mock_indigo_base, mock_logger):
    mock_indigo_base.devices = {5: _fp300_dev()}
    stub = _settings_stub(plugin_cls, mock_logger)
    stub.getDeviceConfigUiValues = (
        lambda props, type_id, dev_id: plugin_cls.getDeviceConfigUiValues(
            stub, props, type_id, dev_id))
    values, _errors = plugin_cls.get_device_config_ui_values(
        stub, {"nodeId": "56", "endpointId": "1"}, "matterMotionSensor", 5)
    assert values["hasHoldTime"] == "yes"
    assert values["holdTime"] == "10"


# ---------------------------------------------------------------------------
# Registry ↔ Devices.xml parity (issue #186)
#
# Indigo builds ConfigUI from static XML per device type with no runtime field
# injection, so the registry and the XML are kept in step BY HAND. Nothing
# checked that until now — which is how a renamed picker method shipped, and
# what settings.py's "the registry can never promise a field the XML does not
# have" was asserting without enforcing.
# ---------------------------------------------------------------------------

def _device_config_fields(device_type_id):
    """{field id: <Field> element} for one <Device>'s ConfigUI."""
    root = ET.parse(SERVER_PLUGIN / "Devices.xml").getroot()
    for device in root.findall("Device"):
        if device.get("id") != device_type_id:
            continue
        config = device.find("ConfigUI")
        return {f.get("id"): f for f in (config.findall("Field") if config is not None else [])}
    raise AssertionError(f"no <Device id={device_type_id!r}> in Devices.xml")


def _device_state_ids(device_type_id):
    root = ET.parse(SERVER_PLUGIN / "Devices.xml").getroot()
    for device in root.findall("Device"):
        if device.get("id") != device_type_id:
            continue
        states = device.find("States")
        return {s.get("id") for s in (states.findall("State") if states is not None else [])}
    raise AssertionError(f"no <Device id={device_type_id!r}> in Devices.xml")


def _declared_settings():
    from matter_handlers.settings import SETTINGS
    return SETTINGS


def test_every_declared_setting_has_its_configui_field(plugin_cls):
    from device_settings import marker_field, mode_field, MODE_VALUE
    for setting in _declared_settings():
        for type_id in sorted(setting.device_types):
            fields = _device_config_fields(type_id)
            assert setting.key in fields, \
                f"{type_id} declares setting {setting.key!r} with no <Field id={setting.key!r}>"
            marker = marker_field(setting)
            assert marker in fields, \
                f"{type_id}: setting {setting.key!r} needs its hidden marker <Field id={marker!r}>"
            if setting.has_mode:
                # #441: marker -> Mode menu -> typed field (Indigo binds a field to ONE other).
                mode = mode_field(setting)
                assert mode in fields and fields[mode].get("type") == "menu", \
                    f"{type_id}: {setting.key!r} needs a <Field id={mode!r} type=menu>"
                assert fields[mode].get("visibleBindingId") == marker, \
                    f"{type_id}: {mode!r} must be gated on {marker!r}"
                assert fields[setting.key].get("visibleBindingId") == mode and \
                    fields[setting.key].get("visibleBindingValue") == MODE_VALUE, \
                    f"{type_id}: {setting.key!r} must be shown only for Mode {MODE_VALUE!r}"
                rng = fields[f"{setting.key}Range"]
                assert rng.get("visibleBindingId") == mode and rng.get("visibleBindingValue") == MODE_VALUE, \
                    f"{type_id}: {setting.key}Range must follow the Mode menu too"
                lst = fields[mode].find("List")
                assert lst is not None and lst.get("filter") == mode, \
                    f"{mode}'s <List> must carry filter={mode!r}"
                continue
            assert fields[setting.key].get("visibleBindingId") == marker, \
                f"{type_id}: {setting.key!r} must be gated on {marker!r}"


def test_every_declared_setting_has_its_state(plugin_cls):
    """The dialog seeds current values from device STATE, so a setting with no
    state can never show what the device holds."""
    for setting in _declared_settings():
        for type_id in sorted(setting.device_types):
            assert setting.key in _device_state_ids(type_id), \
                f"{type_id} declares setting {setting.key!r} but no <State id={setting.key!r}>"


def test_numeric_settings_have_a_range_field_and_choices_have_a_picker(plugin_cls):
    for setting in _declared_settings():
        for type_id in sorted(setting.device_types):
            fields = _device_config_fields(type_id)
            if setting.is_choice:
                field = fields[setting.key]
                assert field.get("type") == "menu", f"{setting.key} should be a menu"
                lst = field.find("List")
                assert lst is not None and lst.get("filter") == setting.key, \
                    f"{setting.key}'s <List> must carry filter={setting.key!r}"
            else:
                assert f"{setting.key}Range" in fields, \
                    f"{type_id}: numeric setting {setting.key!r} needs a {setting.key}Range field"


def test_no_orphan_setting_fields_in_the_xml(plugin_cls):
    """The other direction: an XML field with no declaration behind it renders
    as a control that does nothing."""
    from device_settings import marker_field, mode_field
    declared = {}
    for setting in _declared_settings():
        for type_id in setting.device_types:
            declared.setdefault(type_id, set()).update(
                {setting.key, marker_field(setting)})
            if not setting.is_choice:
                declared[type_id].add(f"{setting.key}Range")
            if setting.has_mode:
                declared[type_id].add(mode_field(setting))
    for type_id, keys in declared.items():
        fields = set(_device_config_fields(type_id))
        settings_fields = {f for f in fields
                           if f.startswith("has") or f in keys or f.endswith("Range")
                           or f.endswith("Mode")}
        orphans = settings_fields - keys - {"hasAnySetting"}
        assert not orphans, f"{type_id} has settings fields with no declaration: {orphans}"


#: Setting keys this plugin once declared and has since withdrawn from the
#: ConfigUI. APPEND-ONLY — a key here must never reappear as a <Field>.
#:
#: `onTime` is the whole of it so far: shipped in v2026.10.1 as "Auto-off after",
#: retired by #197 once it turned out to be a parameter of a command the plugin
#: does not send.
RETIRED_SETTING_KEYS = frozenset({"onTime"})

#: Retired setting keys whose <State> workspace ADR-0007 deliberately KEEPS,
#: flagged, rather than withdraws — {device_type_id: state_key}. A capability
#: a unit lacks (#190) is withdrawn per device, because a state never offered
#: cannot have a doomed trigger built on it. A setting retired EVERYWHERE
#: (#197) is the opposite case: there is nothing left to *prevent*, only
#: bindings that already exist to protect, and a live experiment (ADR-0006's
#: Confirmation) found withdrawal leaves a bound trigger enabled, silent, and
#: quietly repointed at a different, real state in its own dialog — worse
#: than a state that simply stops moving.
FLAGGED_RETIRED_STATES = {"matterRelay": "onTime"}


def test_no_retired_setting_leaves_a_configui_field_behind(plugin_cls):
    """The direction the parity tests above do not run.

    Every check here goes registry→XML, and `test_no_orphan_setting_fields_in_the_xml`
    covers ConfigUI <Field> only in the other direction (declared setting →
    field must exist). This is the field half of the old combined test — the
    <State> half now has its own test below, because the two now have
    opposite expectations (see `FLAGGED_RETIRED_STATES`).
    """
    root = ET.parse(SERVER_PLUGIN / "Devices.xml").getroot()
    for device in root.findall("Device"):
        type_id = device.get("id")
        leftover_fields = set(_device_config_fields(type_id)) & RETIRED_SETTING_KEYS
        assert not leftover_fields, (
            f"{type_id} declares a ConfigUI field for retired setting(s) {leftover_fields}")


def test_a_flagged_retired_state_is_present_not_withdrawn(plugin_cls):
    """The opposite assertion the old combined test made for <State> —
    corrected by workspace ADR-0007 after a live experiment (ADR-0006's
    Confirmation, 2026-08-11) showed withdrawing a state a trigger is bound to
    is worse than keeping one that never updates: the trigger stays enabled,
    Indigo logs nothing, and its own dialog silently repoints at a different,
    real state in place of the one that vanished.

    So `onTime` must be PRESENT on `matterRelay` — not absent, and not
    reduced to a bare marker; `plugin._prime_retired_on_time_state` is what
    flags it dead (uiValue="<unused>") at runtime, not the XML. Every OTHER
    device type must still have none of it: this state was only ever
    declared for the relay, and nothing about ADR-0007 licenses it spreading.
    """
    root = ET.parse(SERVER_PLUGIN / "Devices.xml").getroot()
    for device in root.findall("Device"):
        type_id = device.get("id")
        expected = FLAGGED_RETIRED_STATES.get(type_id)
        states = _device_state_ids(type_id)
        if expected:
            assert expected in states, (
                f"{type_id} must keep <State id={expected!r}> — workspace ADR-0007 "
                "flags a retired-everywhere setting's state rather than withdrawing it")
        else:
            leftover = states & set(FLAGGED_RETIRED_STATES.values())
            assert not leftover, (
                f"{type_id} declares flagged-retired state(s) {leftover} it never had")


# ===========================================================================
# issue #190 — getDeviceStateList follows the device's own AttributeList
# ===========================================================================

#: The two OnOff AttributeLists from the dev fabric, as the plugs really report.
_LIGHTING_PLUG_LISTS = {0x0006: [0, 16384, 16385, 16386, 16387,
                                 65528, 65529, 65531, 65532, 65533]}
_PLAIN_PLUG_LISTS = {0x0006: [0, 65528, 65529, 65531, 65532, 65533]}


def _relay_states():
    """matterRelay's <States> as Devices.xml declares them."""
    return [{"Key": key, "StateLabel": key, "TriggerLabel": key}
            for key in ("onOffState", "startUpOnOff")]


def _state_list_plugin(plugin_cls, mock_indigo_base, mock_logger, attr_lists):
    """A real Plugin INSTANCE (so ``super()`` resolves) without running __init__.

    ``getDeviceStateList`` chains up to ``indigo.PluginBase``, which the stub
    dispatch in _settings_stub cannot model — super() needs a genuine instance.

    ``attr_lists`` is keyed ``(node, endpoint, cluster)`` when a test cares about
    which device is asking, or by cluster alone for the single-device tests. The
    node/endpoint form matters: the lookup reads them out of the device's OWN
    pluginProps, and a stub that ignores them cannot catch a device being given
    its neighbour's answer.
    """
    from unittest.mock import MagicMock
    plugin = plugin_cls.__new__(plugin_cls)
    plugin.logger = mock_logger
    device_sync = MagicMock()

    def lookup(node, ep, cluster):
        if (node, ep, cluster) in attr_lists:
            return attr_lists[(node, ep, cluster)]
        return attr_lists.get(cluster)

    device_sync.attribute_list.side_effect = lookup
    plugin.device_sync = device_sync
    plugin.base_state_lists = {"matterRelay": _relay_states(),
                               "matterMotionSensor": _motion_states()}
    plugin.removed_state_log = device_settings.RemovedStateLog()
    return plugin


def _relay_dev(dev_id=7, name="Grillplats socket", node="52", endpoint="1"):
    from types import SimpleNamespace
    return SimpleNamespace(id=dev_id, name=name, deviceTypeId="matterRelay",
                           pluginProps={"nodeId": node, "endpointId": endpoint})


def _motion_states():
    """matterMotionSensor's <States> as Devices.xml declares them.

    The only handled type left with TWO settings, which is what the
    one-line-per-device test needs — matterRelay dropped to one when #197
    retired onTime.
    """
    return [{"Key": key, "StateLabel": key, "TriggerLabel": key}
            for key in ("onOffState", "batteryLevel", "holdTime", "sensitivityLevel")]


def _motion_dev(dev_id=11, name="Kitchen motion", node="56", endpoint="1"):
    from types import SimpleNamespace
    return SimpleNamespace(id=dev_id, name=name, deviceTypeId="matterMotionSensor",
                           pluginProps={"nodeId": node, "endpointId": endpoint})


def test_a_plug_without_the_lighting_feature_loses_those_states(
        plugin_cls, mock_indigo_base, mock_logger):
    plugin = _state_list_plugin(plugin_cls, mock_indigo_base, mock_logger, _PLAIN_PLUG_LISTS)
    keys = [state["Key"] for state in plugin.getDeviceStateList(_relay_dev())]
    assert keys == ["onOffState"], "startUpOnOff is not this device's to own"


def test_a_plug_with_the_lighting_feature_keeps_them(
        plugin_cls, mock_indigo_base, mock_logger):
    plugin = _state_list_plugin(plugin_cls, mock_indigo_base, mock_logger, _LIGHTING_PLUG_LISTS)
    keys = [state["Key"] for state in plugin.getDeviceStateList(_relay_dev())]
    assert keys == ["onOffState", "startUpOnOff"]


def test_an_unknown_attribute_list_keeps_every_state(
        plugin_cls, mock_indigo_base, mock_logger):
    """Device start runs before the first reconcile, so 'unknown' is the normal
    state of the world at exactly the moment this is called."""
    plugin = _state_list_plugin(plugin_cls, mock_indigo_base, mock_logger, {})
    keys = [state["Key"] for state in plugin.getDeviceStateList(_relay_dev())]
    assert keys == ["onOffState", "startUpOnOff"]


def test_the_parents_live_list_is_never_mutated(
        plugin_cls, mock_indigo_base, mock_logger):
    """Indigo returns its internal per-type cache, not a copy. Filtering it in
    place would corrupt every later call and eventually the XML serialiser."""
    plugin = _state_list_plugin(plugin_cls, mock_indigo_base, mock_logger, _PLAIN_PLUG_LISTS)
    parent = plugin.base_state_lists["matterRelay"]
    before = [dict(state) for state in parent]
    plugin.getDeviceStateList(_relay_dev())
    plugin.getDeviceStateList(_relay_dev())
    assert parent == before


def test_the_filtered_list_is_an_indigo_list(plugin_cls, mock_indigo_base, mock_logger):
    """A plain list dies in Indigo's C++ bridge the same way a plain dict does
    in the ConfigUI path."""
    import indigo
    plugin = _state_list_plugin(plugin_cls, mock_indigo_base, mock_logger, _PLAIN_PLUG_LISTS)
    assert isinstance(plugin.getDeviceStateList(_relay_dev()), indigo.List)


def test_removing_a_state_says_so_in_the_log(plugin_cls, mock_indigo_base, mock_logger):
    """A state vanishing breaks any trigger bound to it with nothing in the log
    to connect the two."""
    plugin = _state_list_plugin(plugin_cls, mock_indigo_base, mock_logger, _PLAIN_PLUG_LISTS)
    plugin.getDeviceStateList(_relay_dev())
    logged = " ".join(str(call[0]) for call in mock_logger.info.call_args_list)
    assert "startUpOnOff" in logged


def test_keeping_every_state_logs_nothing(plugin_cls, mock_indigo_base, mock_logger):
    plugin = _state_list_plugin(plugin_cls, mock_indigo_base, mock_logger, _LIGHTING_PLUG_LISTS)
    plugin.getDeviceStateList(_relay_dev())
    assert not mock_logger.info.call_args_list


def test_a_broken_capability_lookup_keeps_the_whole_state_list(
        plugin_cls, mock_indigo_base, mock_logger):
    """A device that fails to build its states is far worse than a spurious 0."""
    plugin = _state_list_plugin(plugin_cls, mock_indigo_base, mock_logger, _PLAIN_PLUG_LISTS)
    dev = _relay_dev()
    del dev.pluginProps            # any shape the gate did not expect
    keys = [state["Key"] for state in plugin.getDeviceStateList(dev)]
    assert keys == ["onOffState", "startUpOnOff"]
    assert mock_logger.exception.called, (
        "nothing expected can reach that handler, so silence would hide a real defect")


def test_a_device_sync_that_raises_keeps_the_whole_state_list(
        plugin_cls, mock_indigo_base, mock_logger):
    """The realistic version of the above — the cache lookup itself failing,
    which takes a DIFFERENT path: the inner handler in
    _setting_attribute_list_lookup swallows it and answers 'unknown', so the
    states are kept without the outer handler ever running."""
    plugin = _state_list_plugin(plugin_cls, mock_indigo_base, mock_logger, _PLAIN_PLUG_LISTS)
    plugin.device_sync.attribute_list.side_effect = RuntimeError("cache exploded")
    keys = [state["Key"] for state in plugin.getDeviceStateList(_relay_dev())]
    assert keys == ["onOffState", "startUpOnOff"]


def test_two_relays_share_one_parent_list_without_contaminating_each_other(
        plugin_cls, mock_indigo_base, mock_logger):
    """The real corruption case in #190: the GRILLPLATS and the Shelly 1PM on one
    server share Indigo's single cached <States> list for matterRelay. An
    in-place filter passes the single-device test and fails this one."""
    plugin = _state_list_plugin(plugin_cls, mock_indigo_base, mock_logger, {
        (52, 1, 0x0006): _PLAIN_PLUG_LISTS[0x0006],       # no Lighting feature
        (53, 1, 0x0006): _LIGHTING_PLUG_LISTS[0x0006],    # has it
    })
    plain = plugin.getDeviceStateList(_relay_dev(dev_id=7, node="52"))
    lighting = plugin.getDeviceStateList(
        _relay_dev(dev_id=8, name="Shelly 1PM", node="53"))
    assert [s["Key"] for s in plain] == ["onOffState"]
    assert [s["Key"] for s in lighting] == ["onOffState", "startUpOnOff"]


def test_a_device_is_gated_on_its_OWN_endpoint(plugin_cls, mock_indigo_base, mock_logger):
    """Two relays on one node, one endpoint each — issue #82 was this same
    cross-endpoint mistake on another cache."""
    plugin = _state_list_plugin(plugin_cls, mock_indigo_base, mock_logger, {
        (64, 1, 0x0006): _LIGHTING_PLUG_LISTS[0x0006],
        (64, 2, 0x0006): _PLAIN_PLUG_LISTS[0x0006],
    })
    ep1 = plugin.getDeviceStateList(_relay_dev(dev_id=7, node="64", endpoint="1"))
    ep2 = plugin.getDeviceStateList(_relay_dev(dev_id=8, node="64", endpoint="2"))
    assert [s["Key"] for s in ep1] == ["onOffState", "startUpOnOff"]
    assert [s["Key"] for s in ep2] == ["onOffState"]


def test_one_log_line_per_device_not_per_removed_state(
        plugin_cls, mock_indigo_base, mock_logger):
    """A sensor implementing neither setting drops two states; a bridge of ten
    would have printed twenty lines. One line naming both is the same
    information without the wall.

    A motion sensor rather than a plug because the property needs a device that
    can drop MORE than one state, and matterRelay stopped being one when #197
    retired onTime — with a single removable state, "one line per device" and
    "one line per state" are indistinguishable and the test proves nothing.
    """
    plugin = _state_list_plugin(plugin_cls, mock_indigo_base, mock_logger, {
        0x0406: [0, 65528, 65529, 65531, 65532, 65533],  # OccupancySensing, no HoldTime
        0x0080: [65528, 65529, 65531, 65532, 65533],     # BooleanStateConfig, no sensitivity
    })
    plugin.getDeviceStateList(_motion_dev())
    assert len(mock_logger.info.call_args_list) == 1
    line = str(mock_logger.info.call_args_list[0])
    assert "holdTime" in line and "sensitivityLevel" in line


def test_a_device_type_with_no_settings_is_passed_straight_through(
        plugin_cls, mock_indigo_base, mock_logger):
    from types import SimpleNamespace
    plugin = _state_list_plugin(plugin_cls, mock_indigo_base, mock_logger, _PLAIN_PLUG_LISTS)
    plugin.base_state_lists["matterTemperatureSensor"] = [{"Key": "sensorValue"}]
    dev = SimpleNamespace(id=9, name="Hall Temp", deviceTypeId="matterTemperatureSensor",
                          pluginProps={"nodeId": "52", "endpointId": "1"})
    assert [s["Key"] for s in plugin.getDeviceStateList(dev)] == ["sensorValue"]


# ===========================================================================
# issue #312 — the removed-state INFO logs once per distinct answer, not once
# per evaluation. The filtering itself does not change (proven above); only
# how often it is announced.
# ===========================================================================

def test_the_first_evaluation_logs(plugin_cls, mock_indigo_base, mock_logger):
    """No prior fingerprint recorded — the answer is new, so it must log."""
    plugin = _state_list_plugin(plugin_cls, mock_indigo_base, mock_logger, _PLAIN_PLUG_LISTS)
    plugin.getDeviceStateList(_relay_dev())
    assert mock_logger.info.call_count == 1


def test_an_identical_re_evaluation_does_not_log_again(
        plugin_cls, mock_indigo_base, mock_logger):
    """The bug in #312: Indigo rebuilds a device's state list on every dialog
    dismiss and every plugin start, and the filter is right to re-run every
    time — but re-announcing the SAME answer is the noise being fixed."""
    plugin = _state_list_plugin(plugin_cls, mock_indigo_base, mock_logger, _PLAIN_PLUG_LISTS)
    plugin.getDeviceStateList(_relay_dev())
    plugin.getDeviceStateList(_relay_dev())
    plugin.getDeviceStateList(_relay_dev())
    assert mock_logger.info.call_count == 1


def test_a_changed_removed_set_logs_again(plugin_cls, mock_indigo_base, mock_logger):
    """Keyed on the ANSWER, not just the device: a device that first drops one
    state and later drops a DIFFERENT one must log the second time too — a
    boolean "already logged this device" latch would wrongly suppress it."""
    plugin = _state_list_plugin(plugin_cls, mock_indigo_base, mock_logger, {
        0x0406: [0, 65528, 65529, 65531, 65532, 65533],   # no HoldTime
        0x0080: [0, 65528, 65529, 65531, 65532, 65533],   # HAS sensitivityLevel
    })
    plugin.getDeviceStateList(_motion_dev())  # drops holdTime only
    plugin.device_sync.attribute_list.side_effect = lambda node, ep, cluster: {
        0x0406: [0, 65528, 65529, 65531, 65532, 65533],   # still no HoldTime
        0x0080: [65528, 65529, 65531, 65532, 65533],      # NOW also loses sensitivityLevel
    }.get(cluster)
    plugin.getDeviceStateList(_motion_dev())  # drops holdTime AND sensitivityLevel
    assert mock_logger.info.call_count == 2
    second = str(mock_logger.info.call_args_list[1])
    assert "sensitivityLevel" in second


def test_the_same_answer_on_two_different_devices_logs_for_each(
        plugin_cls, mock_indigo_base, mock_logger):
    """The fingerprint is keyed per device id — two devices dropping the exact
    same state must not be treated as the same "already logged" answer."""
    plugin = _state_list_plugin(plugin_cls, mock_indigo_base, mock_logger, _PLAIN_PLUG_LISTS)
    plugin.getDeviceStateList(_relay_dev(dev_id=7, node="52"))
    plugin.getDeviceStateList(_relay_dev(dev_id=8, name="Second plug", node="53"))
    assert mock_logger.info.call_count == 2


def test_a_save_failure_does_not_raise_into_getDeviceStateList(
        plugin_cls, mock_indigo_base, mock_logger):
    """To assert the swallow lives in RemovedStateLog._persist and not in
    getDeviceStateList's own exception handling, make the save hook fatal and
    confirm the state list still builds — if this needed the OUTER handler to
    catch it, `.exception` would fire, which the assertion below rules out."""
    plugin = _state_list_plugin(plugin_cls, mock_indigo_base, mock_logger, _PLAIN_PLUG_LISTS)

    def boom(_blob):
        raise OSError("prefs are gone")

    plugin.removed_state_log = device_settings.RemovedStateLog(save=boom)
    keys = [state["Key"] for state in plugin.getDeviceStateList(_relay_dev())]
    assert keys == ["onOffState"]
    assert not mock_logger.exception.called


def test_a_device_with_no_removed_state_log_wired_fails_open_to_logging_every_time(
        plugin_cls, mock_indigo_base, mock_logger):
    """Defensive fallback for the (only theoretical) case getDeviceStateList
    runs before startup wires removed_state_log: better to over-log than to
    raise or silently drop the #190 warning altogether."""
    plugin = _state_list_plugin(plugin_cls, mock_indigo_base, mock_logger, _PLAIN_PLUG_LISTS)
    del plugin.removed_state_log
    plugin.getDeviceStateList(_relay_dev())
    plugin.getDeviceStateList(_relay_dev())
    assert mock_logger.info.call_count == 2


def test_a_deleted_device_is_forgotten_by_the_removed_state_log(
        plugin_cls, mock_indigo_base, mock_logger):
    """Wired to plugin.deviceDeleted (issue #312): otherwise a deleted device's
    fingerprint entry sits in pluginPrefs forever, unbounded, for a device that
    no longer exists — and if the id were ever reused, a new device could
    silently inherit a stale "already logged" answer."""
    import plugin as plugin_module
    plugin = plugin_module.Plugin.__new__(plugin_module.Plugin)
    plugin.logger = mock_logger
    plugin.removed_state_log = device_settings.RemovedStateLog()
    plugin.removed_state_log.record(7, "startUpOnOff")
    assert not plugin.removed_state_log.should_log(7, "startUpOnOff")

    dev = _relay_dev(dev_id=7)
    dev.pluginProps = {}  # not a matterNode, no export bookkeeping to touch
    plugin._exported_ids = set()
    plugin.exports = None
    plugin.device_sync = None
    plugin.deviceDeleted(dev)

    assert plugin.removed_state_log.should_log(7, "startUpOnOff")


# ===========================================================================
# issue #402 follow-up — a state a positive NO already withdrew is not
# re-created while the answer is unknown (cold cache at device start).
# ===========================================================================

def _held(dev, *keys):
    """Give a stand-in device the states it currently holds on the server."""
    dev.states = {key: 0 for key in keys}
    return dev


def _log_blob(plugin):
    return plugin.removed_state_log.to_json()


def _cold_plugin(plugin_cls, mock_indigo_base, mock_logger, persisted=("startUpOnOff",), dev_id=7):
    """Nothing known (cold AttributeList cache) and a persisted earlier NO."""
    plugin = _state_list_plugin(plugin_cls, mock_indigo_base, mock_logger, {})
    if persisted:
        plugin.removed_state_log.record(
            dev_id, device_settings.RemovedStateLog.fingerprint(persisted))
    return plugin


def test_cold_cache_does_not_recreate_a_state_a_positive_no_withdrew(
        plugin_cls, mock_indigo_base, mock_logger):
    plugin = _cold_plugin(plugin_cls, mock_indigo_base, mock_logger)
    before = _log_blob(plugin)
    keys = [s["Key"] for s in plugin.getDeviceStateList(_held(_relay_dev(), "onOffState"))]
    assert keys == ["onOffState"]
    assert not mock_logger.info.called, "a carried-over key is not a fresh answer"
    assert _log_blob(plugin) == before


def test_cold_cache_never_withdraws_a_state_the_device_holds(
        plugin_cls, mock_indigo_base, mock_logger):
    """ADR-0003: only a positive NO withdraws; unknown keeps what is held."""
    plugin = _cold_plugin(plugin_cls, mock_indigo_base, mock_logger)
    dev = _held(_relay_dev(), "onOffState", "startUpOnOff")
    keys = [s["Key"] for s in plugin.getDeviceStateList(dev)]
    assert keys == ["onOffState", "startUpOnOff"]
    assert not mock_logger.info.called


def test_cold_cache_with_no_persisted_entry_keeps_the_state(
        plugin_cls, mock_indigo_base, mock_logger):
    plugin = _cold_plugin(plugin_cls, mock_indigo_base, mock_logger, persisted=())
    keys = [s["Key"] for s in plugin.getDeviceStateList(_held(_relay_dev(), "onOffState"))]
    assert keys == ["onOffState", "startUpOnOff"]


def test_a_persisted_entry_for_another_device_is_not_carried(
        plugin_cls, mock_indigo_base, mock_logger):
    plugin = _cold_plugin(plugin_cls, mock_indigo_base, mock_logger, dev_id=8)
    keys = [s["Key"] for s in plugin.getDeviceStateList(_held(_relay_dev(dev_id=7), "onOffState"))]
    assert keys == ["onOffState", "startUpOnOff"]


def test_a_raising_log_lookup_keeps_the_state(plugin_cls, mock_indigo_base, mock_logger):
    plugin = _cold_plugin(plugin_cls, mock_indigo_base, mock_logger)

    def boom(_dev_id):
        raise RuntimeError("log lookup failed")

    plugin.removed_state_log.last_removed = boom
    keys = [s["Key"] for s in plugin.getDeviceStateList(_held(_relay_dev(), "onOffState"))]
    assert keys == ["onOffState", "startUpOnOff"]


def test_no_removed_state_log_keeps_the_state(plugin_cls, mock_indigo_base, mock_logger):
    plugin = _cold_plugin(plugin_cls, mock_indigo_base, mock_logger)
    plugin.removed_state_log = None
    keys = [s["Key"] for s in plugin.getDeviceStateList(_held(_relay_dev(), "onOffState"))]
    assert keys == ["onOffState", "startUpOnOff"]


def test_unreadable_device_states_keep_the_state(plugin_cls, mock_indigo_base, mock_logger):
    plugin = _cold_plugin(plugin_cls, mock_indigo_base, mock_logger)

    class _Unreadable:
        def __contains__(self, _key):
            raise RuntimeError("states unreadable")

    dev = _relay_dev()
    dev.states = _Unreadable()
    keys = [s["Key"] for s in plugin.getDeviceStateList(dev)]
    assert keys == ["onOffState", "startUpOnOff"]
    dev2 = _relay_dev()          # no .states attribute at all
    assert [s["Key"] for s in plugin.getDeviceStateList(dev2)] == ["onOffState", "startUpOnOff"]


def test_a_positive_no_still_removes_and_records(plugin_cls, mock_indigo_base, mock_logger):
    plugin = _state_list_plugin(plugin_cls, mock_indigo_base, mock_logger, _PLAIN_PLUG_LISTS)
    keys = [s["Key"] for s in plugin.getDeviceStateList(_held(_relay_dev(), "onOffState", "startUpOnOff"))]
    assert keys == ["onOffState"]
    assert mock_logger.info.call_count == 1
    assert "startUpOnOff" in _log_blob(plugin)


def test_a_stale_entry_is_forgotten_once_every_answer_is_known(
        plugin_cls, mock_indigo_base, mock_logger):
    """A unit that gains the attribute (firmware update) must not have the state
    suppressed at every start for ever."""
    plugin = _cold_plugin(plugin_cls, mock_indigo_base, mock_logger)
    plugin.device_sync.attribute_list.side_effect = lambda node, ep, cluster: \
        _LIGHTING_PLUG_LISTS.get(cluster)
    dev = _held(_relay_dev(), "onOffState")
    keys = [s["Key"] for s in plugin.getDeviceStateList(dev)]
    assert keys == ["onOffState", "startUpOnOff"]
    assert _log_blob(plugin) == "{}"
    # ... and a later cold start now declares the state again
    plugin.device_sync.attribute_list.side_effect = lambda node, ep, cluster: None
    keys = [s["Key"] for s in plugin.getDeviceStateList(dev)]
    assert keys == ["onOffState", "startUpOnOff"]


def test_a_known_yes_is_declared_even_if_the_stale_log_names_it(
        plugin_cls, mock_indigo_base, mock_logger):
    """Partial knowledge on a two-setting type: BooleanStateConfiguration is known
    (and implements sensitivityLevel); OccupancySensing is not yet known."""
    plugin = _state_list_plugin(plugin_cls, mock_indigo_base, mock_logger, {
        0x0080: [0, 65528, 65529, 65531, 65532, 65533]})
    plugin.removed_state_log.record(
        11, device_settings.RemovedStateLog.fingerprint(["holdTime", "sensitivityLevel"]))
    dev = _held(_motion_dev(), "onOffState", "batteryLevel")
    keys = [s["Key"] for s in plugin.getDeviceStateList(dev)]
    assert "sensitivityLevel" in keys, "answered YES by the device itself"
    assert "holdTime" not in keys, "unknown, named by the log and not held"
    assert not mock_logger.info.called


def test_a_fresh_removal_alongside_a_carried_key_keeps_the_carried_key_recorded(
        plugin_cls, mock_indigo_base, mock_logger):
    """holdTime is unknown (carried), sensitivityLevel is a positive NO. The INFO
    line names only the evidence-based removal, and the record still holds both so
    the next cold start carries holdTime again."""
    plugin = _state_list_plugin(plugin_cls, mock_indigo_base, mock_logger, {
        0x0080: [65528, 65529, 65531, 65532, 65533]})   # no sensitivity attribute
    plugin.removed_state_log.record(
        11, device_settings.RemovedStateLog.fingerprint(["holdTime"]))
    dev = _held(_motion_dev(), "onOffState", "batteryLevel", "sensitivityLevel")
    keys = [s["Key"] for s in plugin.getDeviceStateList(dev)]
    assert "holdTime" not in keys and "sensitivityLevel" not in keys
    assert mock_logger.info.call_count == 1
    line = str(mock_logger.info.call_args_list[0])
    assert "sensitivityLevel" in line and "holdTime" not in line
    assert plugin.removed_state_log.last_removed(11) == {"holdTime", "sensitivityLevel"}


def test_an_unknown_unheld_setting_the_log_does_not_name_is_still_declared(
        plugin_cls, mock_indigo_base, mock_logger):
    """Cold cache, two settings, the log names only holdTime: sensitivityLevel is declared."""
    plugin = _state_list_plugin(plugin_cls, mock_indigo_base, mock_logger, {})
    plugin.removed_state_log.record(
        11, device_settings.RemovedStateLog.fingerprint(["holdTime"]))
    keys = [s["Key"] for s in plugin.getDeviceStateList(
        _held(_motion_dev(), "onOffState", "batteryLevel"))]
    assert "sensitivityLevel" in keys
    assert "holdTime" not in keys


def test_a_reconcile_between_two_reads_cannot_make_the_answers_disagree(
        plugin_cls, mock_indigo_base, mock_logger):
    """The cache answers cold on its first read and a positive NO afterwards (a reconcile
    landing between two reads). Two reads would see 'not unknown' on the second and
    re-create the state; one read is consistent and the state stays carried."""
    plugin = _cold_plugin(plugin_cls, mock_indigo_base, mock_logger)
    calls = []

    def lookup(_node, _ep, cluster):
        calls.append(cluster)
        return None if len(calls) == 1 else _PLAIN_PLUG_LISTS[0x0006]

    plugin.device_sync.attribute_list.side_effect = lookup
    keys = [s["Key"] for s in plugin.getDeviceStateList(_held(_relay_dev(), "onOffState"))]
    assert keys == ["onOffState"]
    assert len(calls) == 1
    assert plugin.removed_state_log.last_removed(7) == {"startUpOnOff"}


def test_a_raising_forget_does_not_break_the_state_list(
        plugin_cls, mock_indigo_base, mock_logger):
    plugin = _state_list_plugin(plugin_cls, mock_indigo_base, mock_logger, _LIGHTING_PLUG_LISTS)

    def boom(_dev_id):
        raise RuntimeError("forget failed")

    plugin.removed_state_log.forget = boom
    keys = [s["Key"] for s in plugin.getDeviceStateList(_held(_relay_dev(), "onOffState"))]
    assert keys == ["onOffState", "startUpOnOff"]


def test_carrying_a_removal_never_mutates_the_parents_list(
        plugin_cls, mock_indigo_base, mock_logger):
    plugin = _cold_plugin(plugin_cls, mock_indigo_base, mock_logger)
    parent = plugin.base_state_lists["matterRelay"]
    before = [dict(state) for state in parent]
    plugin.getDeviceStateList(_held(_relay_dev(), "onOffState"))
    assert parent == before


class _UnreadableDevices:
    """An ``indigo.devices`` whose subscript fails the way a sick server fails.

    A dict already raises ``KeyError`` for "no such device"; this is the OTHER
    failure, the one that used to be indistinguishable from it.
    """

    def __init__(self, exc=None):
        self._exc = exc or RuntimeError("the Indigo server is not answering")

    def __getitem__(self, _dev_id):
        raise self._exc


def test_an_unreadable_energy_reading_does_not_prime_over_it(plugin_cls, mock_indigo_base):
    """The guard is the only thing between an unguarded prime and a real ep-0
    reading, and deviceStartComm re-fires on every prop change. If the guard
    cannot be EVALUATED, priming anyway is the one outcome that can destroy
    data — accumEnergyTotal moves slowly enough that SQL Logger would log a
    huge negative delta and then an equally huge positive one. Not priming
    costs a bare 0 in the display until _prime_states runs on the next
    connect."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    mock_indigo_base.devices = _UnreadableDevices()
    stub = SimpleNamespace(logger=MagicMock(), device_sync=MagicMock())
    plugin_cls._prime_absent_node_energy_state(stub, SimpleNamespace(id=42))

    stub.device_sync.apply_states.assert_not_called()
    assert any("could not overwrite a real reading" in str(call.args)
               or "overwrite a real reading" in str(call.args)
               for call in stub.logger.warning.call_args_list), \
        "a skipped prime must say why, or it looks like the state was simply never flagged"


def test_the_two_read_failures_are_not_treated_the_same(plugin_cls, mock_indigo_base):
    """The distinction this fix exists for, asserted as a pair so neither half
    can be changed without noticing the other.

    A device ABSENT from indigo.devices (KeyError) cannot be holding a reading
    the guard would protect, so it still primes — leaving the state at
    Indigo's plausible-looking bare 0 is the #190 mistake. A lookup that FAILS
    means the device most likely still exists, so it must not.
    """
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    absent = SimpleNamespace(logger=MagicMock(), device_sync=MagicMock())
    mock_indigo_base.devices = {}          # a real dict: a real KeyError
    plugin_cls._prime_absent_node_energy_state(absent, SimpleNamespace(id=42))
    absent.device_sync.apply_states.assert_called_once()

    unreadable = SimpleNamespace(logger=MagicMock(), device_sync=MagicMock())
    mock_indigo_base.devices = _UnreadableDevices()
    plugin_cls._prime_absent_node_energy_state(unreadable, SimpleNamespace(id=42))
    unreadable.device_sync.apply_states.assert_not_called()


# ----------------------------------------------------------------------
# diagnostics: 503 means "no answer", not "any failure" (issue #310)
# ----------------------------------------------------------------------

def _diagnostics_stub(mock_logger, get_node):
    from types import SimpleNamespace
    return SimpleNamespace(matter=SimpleNamespace(get_node=get_node), logger=mock_logger)


def _run_diagnostics(plugin_cls, stub, node_id=42):
    import asyncio
    return asyncio.run(plugin_cls._diagnostics(stub, node_id))


def test_a_dead_socket_is_still_unreachable(plugin_cls, mock_logger):
    """503 is right here: the server did not answer, and API.md tells the
    client to prompt a retry — which will work once the socket is back."""
    from http_api_mixin import MatterUnavailable

    async def dead(_node_id):
        raise ConnectionError("matter-server not connected")

    with pytest.raises(MatterUnavailable):
        _run_diagnostics(plugin_cls, _diagnostics_stub(mock_logger, dead))


def test_a_timed_out_read_is_still_unreachable(plugin_cls, mock_logger):
    """And the one a narrower catch would have broken. TimeoutError is a
    SIBLING of ConnectionError under OSError, not a subclass, so catching
    ConnectionError alone would silently turn every timeout into a 500."""
    from http_api_mixin import MatterUnavailable

    async def slow(_node_id):
        raise TimeoutError("no response in 10s")

    with pytest.raises(MatterUnavailable):
        _run_diagnostics(plugin_cls, _diagnostics_stub(mock_logger, slow))


def test_a_protocol_error_is_NOT_reported_as_unreachable(plugin_cls, mock_logger):
    """The change (#310). matter-server answered — it just answered with an
    error — so telling the client to retry sent it back against a server that
    was up, over a fault that would recur every attempt. It now propagates to
    the handler's 500, which API.md says not to auto-retry."""
    import protocol
    from http_api_mixin import MatterUnavailable

    async def refused(_node_id):
        raise protocol.ProtocolError(7, "unsupported")

    with pytest.raises(protocol.ProtocolError):
        _run_diagnostics(plugin_cls, _diagnostics_stub(mock_logger, refused))

    # ...and specifically NOT as the unreachable exception, which is the whole
    # point: MatterUnavailable is what the handler turns into a 503.
    try:
        _run_diagnostics(plugin_cls, _diagnostics_stub(mock_logger, refused))
    except MatterUnavailable:  # pragma: no cover - only on regression
        raise AssertionError("a protocol error must not be reported as unreachable")
    except protocol.ProtocolError:
        pass


# ===========================================================================
# DoorLock settings in the Edit Device dialog — issue #368
# ===========================================================================

_LOCK_ATTR_LISTS = {0x0101: [0, 1, 2, 3, 0x23, 0x25, 0x30, 0x31, 0x33,
                             65528, 65529, 65531, 65532, 65533]}
_LOCK_PROPS = {"nodeId": "57", "endpointId": "1"}


def _lock_dev(states=None):
    from types import SimpleNamespace
    return SimpleNamespace(
        id=9, name="Side Gate", deviceTypeId="matterLock", pluginProps=dict(_LOCK_PROPS),
        states={"autoRelockTime": 30, "wrongCodeEntryLimit": 5,
                "userCodeTemporaryDisableTime": 60} if states is None else states,
    )


def _lock_stub(plugin_cls, mock_logger, attr_lists=None, **kwargs):
    return _settings_stub(plugin_cls, mock_logger, limits={},
                          attr_lists=_LOCK_ATTR_LISTS if attr_lists is None else attr_lists,
                          **kwargs)


def test_a_lock_dialog_is_seeded_with_every_implemented_setting(plugin_cls, mock_indigo_base, mock_logger):
    from indigo import Dict
    mock_indigo_base.devices = {9: _lock_dev()}
    values, _errors = plugin_cls.getDeviceConfigUiValues(
        _lock_stub(plugin_cls, mock_logger), dict(_LOCK_PROPS), "matterLock", 9)
    assert isinstance(values, Dict)          # ConfigUI pre-population must be an indigo.Dict
    assert [values[k] for k in ("hasAutoRelockTime", "hasWrongCodeEntryLimit",
                                "hasUserCodeTemporaryDisableTime")] == ["yes"] * 3
    assert values["autoRelockTime"] == "30"
    assert values["wrongCodeEntryLimitRange"] == "1-255 attempts"
    assert values["userCodeTemporaryDisableTimeRange"] == "1-255 seconds"


def test_a_lock_lacking_an_attribute_is_not_offered_that_setting(plugin_cls, mock_indigo_base, mock_logger):
    mock_indigo_base.devices = {9: _lock_dev()}
    stub = _lock_stub(plugin_cls, mock_logger,
                      attr_lists={0x0101: [0, 1, 0x30, 65528, 65529, 65531, 65532, 65533]})
    values, _errors = plugin_cls.getDeviceConfigUiValues(
        stub, dict(_LOCK_PROPS), "matterLock", 9)
    assert values["hasWrongCodeEntryLimit"] == "yes"
    assert values["hasAutoRelockTime"] == "no"
    assert values["hasUserCodeTemporaryDisableTime"] == "no"


def test_a_lock_with_no_capability_data_yet_is_offered_nothing(plugin_cls, mock_indigo_base, mock_logger):
    mock_indigo_base.devices = {9: _lock_dev()}
    stub = _lock_stub(plugin_cls, mock_logger, attr_lists={})
    values, _errors = plugin_cls.getDeviceConfigUiValues(
        stub, dict(_LOCK_PROPS), "matterLock", 9)
    assert values["hasAnySetting"] == "no"


def test_a_bad_lock_value_blocks_the_save_with_a_field_error(plugin_cls, mock_indigo_base, mock_logger):
    mock_indigo_base.devices = {9: _lock_dev()}
    stub = _lock_stub(plugin_cls, mock_logger)
    for field, bad in (("wrongCodeEntryLimit", "0"), ("userCodeTemporaryDisableTime", "999"),
                       ("autoRelockTime", "soon")):
        result = _seeded_call("validateDeviceConfigUi", plugin_cls, 
            stub, {**_LOCK_PROPS, field: bad}, "matterLock", 9)
        assert result[0] is False
        assert field in result[2]


def test_a_good_lock_value_passes_validation(plugin_cls, mock_indigo_base, mock_logger):
    mock_indigo_base.devices = {9: _lock_dev()}
    result = _seeded_call("validateDeviceConfigUi", plugin_cls, 
        _lock_stub(plugin_cls, mock_logger),
        {**_LOCK_PROPS, "autoRelockTime": "0", "wrongCodeEntryLimit": "255"}, "matterLock", 9)
    assert result[0] is True


def test_closing_the_lock_dialog_submits_only_the_changed_setting(plugin_cls, mock_indigo_base, mock_logger):
    from unittest.mock import MagicMock
    mock_indigo_base.devices = {9: _lock_dev()}
    runtime = MagicMock()
    stub = _lock_stub(plugin_cls, mock_logger, runtime=runtime, matter=MagicMock())
    stub._apply_setting = MagicMock(return_value="coro")
    _seeded_call("closedDeviceConfigUi", plugin_cls, 
        stub, {**_LOCK_PROPS, "autoRelockTime": "30", "wrongCodeEntryLimit": "3",
               "userCodeTemporaryDisableTime": "60"},
        False, "matterLock", 9)
    assert runtime.submit.call_count == 1
    plan = stub._apply_setting.call_args.args[3]
    assert (plan.setting.key, plan.setting.cluster, plan.setting.attribute, plan.value) == (
        "wrongCodeEntryLimit", 0x0101, 0x0030, 3)


def _lock_plan(key="autoRelockTime", value=45, previous=30):
    from matter_handlers.settings import settings_for_type
    from device_settings import PlannedWrite
    return PlannedWrite(next(s for s in settings_for_type("matterLock") if s.key == key),
                        value, previous)


def _run_lock_apply(plugin_cls, stub, plan):
    import asyncio
    return asyncio.run(plugin_cls._apply_setting(stub, 57, 1, 9, plan))


def test_a_verified_lock_setting_is_written_through_to_its_state(plugin_cls, mock_indigo_base, mock_logger):
    from unittest.mock import MagicMock
    mock_indigo_base.devices = {9: _lock_dev()}
    stub = _lock_stub(plugin_cls, mock_logger, matter=MagicMock())
    stub.matter.write = _async_none
    stub.matter.read = _async_value(45)
    _run_lock_apply(plugin_cls, stub, _lock_plan())
    stub.device_sync.apply_states.assert_called_once_with(
        9, [{"key": "autoRelockTime", "value": 45}])


def test_a_failed_lock_write_is_an_error_and_never_shows_the_requested_value(
        plugin_cls, mock_indigo_base, mock_logger):
    from unittest.mock import MagicMock
    dev = _lock_dev()
    dev.setErrorStateOnServer = MagicMock()
    mock_indigo_base.devices = {9: dev}
    stub = _lock_stub(plugin_cls, mock_logger, matter=MagicMock())

    from protocol import ProtocolError

    async def refuse(*_args, **_kwargs):
        # What matter-server answers a write it refuses: its own error code and a
        # detail naming the Matter Interaction Model status (0x88 UnsupportedWrite).
        raise ProtocolError(136, "Write failed: UnsupportedWrite (Matter status 0x88)")

    stub.matter.write = refuse
    stub.matter.read = _async_value(30)        # the lock still holds the old value
    _run_lock_apply(plugin_cls, stub, _lock_plan())
    assert mock_logger.error.called
    assert "UnsupportedWrite" in str(mock_logger.error.call_args)
    assert "0x88" in str(mock_logger.error.call_args)
    dev.setErrorStateOnServer.assert_not_called()
    stub.device_sync.apply_states.assert_called_once_with(
        9, [{"key": "autoRelockTime", "value": 30}], clear_error=False)   # what the lock holds, not 45


def test_getDeviceStateList_gives_a_lock_only_the_states_it_implements(plugin_cls, mock_indigo_base, mock_logger):
    from types import SimpleNamespace
    plugin = _state_list_plugin(
        plugin_cls, mock_indigo_base, mock_logger,
        {0x0101: [0, 1, 0x23, 65528, 65529, 65531, 65532, 65533]})
    plugin.base_state_lists["matterLock"] = [
        {"Key": key, "StateLabel": key, "TriggerLabel": key}
        for key in ("onOffState", "lockState", "autoRelockTime",
                    "wrongCodeEntryLimit", "userCodeTemporaryDisableTime")]
    dev = SimpleNamespace(id=9, name="Side Gate", deviceTypeId="matterLock",
                          pluginProps=dict(_LOCK_PROPS))
    keys = [state["Key"] for state in plugin.getDeviceStateList(dev)]
    assert keys == ["onOffState", "lockState", "autoRelockTime"]


def test_getDeviceStateList_keeps_every_lock_state_while_the_list_is_unknown(
        plugin_cls, mock_indigo_base, mock_logger):
    from types import SimpleNamespace
    plugin = _state_list_plugin(plugin_cls, mock_indigo_base, mock_logger, {})
    plugin.base_state_lists["matterLock"] = [
        {"Key": key, "StateLabel": key, "TriggerLabel": key}
        for key in ("onOffState", "autoRelockTime")]
    dev = SimpleNamespace(id=9, name="Side Gate", deviceTypeId="matterLock",
                          pluginProps=dict(_LOCK_PROPS))
    assert [s["Key"] for s in plugin.getDeviceStateList(dev)] == ["onOffState", "autoRelockTime"]


def test_the_lock_dialog_seeds_blank_for_settings_not_yet_read(plugin_cls, mock_indigo_base, mock_logger):
    """Indigo's bare 0 must not read as the lock's value."""
    mock_indigo_base.devices = {9: _lock_dev({"autoRelockTime": 0, "wrongCodeEntryLimit": 0,
                                              "userCodeTemporaryDisableTime": 0})}
    stub = _lock_stub(plugin_cls, mock_logger)
    stub.device_sync.setting_primed.side_effect = lambda dev_id, key: key == "wrongCodeEntryLimit"
    values, _errors = plugin_cls.getDeviceConfigUiValues(
        stub, dict(_LOCK_PROPS), "matterLock", 9)
    assert (values["autoRelockTime"], values["wrongCodeEntryLimit"],
            values["userCodeTemporaryDisableTime"]) == ("", "0", "")


def test_a_lock_holding_a_value_outside_our_range_still_saves_the_dialog(
        plugin_cls, mock_indigo_base, mock_logger):
    mock_indigo_base.devices = {9: _lock_dev({"autoRelockTime": 100000, "wrongCodeEntryLimit": 0,
                                              "userCodeTemporaryDisableTime": 60})}
    stub = _lock_stub(plugin_cls, mock_logger)
    result = _seeded_call("validateDeviceConfigUi", plugin_cls, 
        stub, {**_LOCK_PROPS, "autoRelockTime": "100000", "wrongCodeEntryLimit": "0",
               "userCodeTemporaryDisableTime": "60"}, "matterLock", 9)
    assert result[0] is True


def test_dialog_save_to_wire_for_a_lock(plugin_cls, mock_indigo_base, mock_logger):
    """Real closedDeviceConfigUi -> real _apply_setting -> a recording matter.write."""
    import asyncio
    from unittest.mock import MagicMock
    mock_indigo_base.devices = {9: _lock_dev()}
    wire = []

    class _Matter:
        connected = True

        async def write(self, write, timeout=None):
            wire.append(write)

        async def read(self, node_id, endpoint, cluster, attribute, timeout=None):
            return wire[-1].value

    runtime = MagicMock()
    runtime.submit.side_effect = lambda coro: asyncio.run(coro)
    stub = _lock_stub(plugin_cls, mock_logger, runtime=runtime, matter=_Matter())
    _seeded_call("closedDeviceConfigUi", plugin_cls, 
        stub, {**_LOCK_PROPS, "autoRelockTime": "30", "wrongCodeEntryLimit": "5",
               "userCodeTemporaryDisableTime": "90"},
        False, "matterLock", 9)
    assert len(wire) == 1
    write = wire[0]
    assert (write.node_id, write.endpoint, write.cluster, write.attribute, write.value) == (
        57, 1, 0x0101, 0x0031, 90)
    stub.device_sync.apply_states.assert_called_once_with(
        9, [{"key": "userCodeTemporaryDisableTime", "value": 90}])


def test_a_write_whose_read_back_got_no_answer_makes_the_setting_unread(
        plugin_cls, mock_indigo_base, mock_logger):
    from unittest.mock import MagicMock
    dev = _lock_dev()
    dev.setErrorStateOnServer = MagicMock()
    mock_indigo_base.devices = {9: dev}
    stub = _lock_stub(plugin_cls, mock_logger, matter=MagicMock())
    stub.matter.write = _async_none

    async def silent(*_args, **_kwargs):
        raise TimeoutError("no answer")

    stub.matter.read = silent
    import device_settings
    original = device_settings.apply_setting

    async def no_sleep_apply(*args, **kwargs):
        return await original(*args, sleep=_async_none, **kwargs)

    device_settings.apply_setting = no_sleep_apply
    try:
        _run_lock_apply(plugin_cls, stub, _lock_plan())
    finally:
        device_settings.apply_setting = original
    assert mock_logger.error.called
    dev.setErrorStateOnServer.assert_not_called()        # reachability only
    stub.device_sync.mark_setting_unread.assert_called_once_with(9, "autoRelockTime")
    stub.device_sync.apply_states.assert_not_called()
