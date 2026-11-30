"""Issue #77: matter-server host / port / path checks, remote mode only.

``validatePrefsConfigUi`` must refuse a bad port and a pasted URL (naming what
was removed, never dropping it silently), and ``MatterClient`` must build a valid
URI even from prefs that never went through the dialog. Local mode ignores all
three fields and must stay completely untouched.
"""
from __future__ import annotations

import importlib

import pytest

from protocol import Protocol
from matter_client import MatterClient


@pytest.fixture
def plugin_cls(mock_indigo_base):
    import plugin as plugin_module
    importlib.reload(plugin_module)
    return plugin_module.Plugin


def _validate(plugin_cls, **fields):
    values = {"serverLocation": "remote", "matterServerHost": "192.168.1.20",
              "matterServerPort": "5580", "matterServerPath": "/ws"}
    values.update(fields)
    result = plugin_cls.validatePrefsConfigUi(None, values)
    return result[0], result[1], (result[2] if len(result) > 2 else {})


# --- validator: remote mode ---------------------------------------------------
def test_clean_remote_prefs_pass(plugin_cls):
    ok, values, _ = _validate(plugin_cls)
    assert ok and values["matterServerHost"] == "192.168.1.20"


@pytest.mark.parametrize("port", ["abc", "0", "65536", "-1", "55.80", "5580 5", "٥٥٨٠", "99999999999", "80a"])
def test_bad_port_is_rejected_on_the_port_field(plugin_cls, port):
    ok, _values, errors = _validate(plugin_cls, matterServerPort=port)
    assert not ok and "matterServerPort" in errors and "matterServerHost" not in errors


@pytest.mark.parametrize("port", ["1", "5580", "65535", " 8176 ", ""])
def test_good_or_blank_port_passes(plugin_cls, port):
    # Blank falls back to the 5580 default at connect time (pref_str), so it is not an error.
    assert _validate(plugin_cls, matterServerPort=port)[0] is True


def test_path_without_leading_slash_gets_one(plugin_cls):
    ok, values, _ = _validate(plugin_cls, matterServerPath="ws")
    assert ok and values["matterServerPath"] == "/ws"


def test_path_with_slash_is_left_alone(plugin_cls):
    assert _validate(plugin_cls, matterServerPath="/ws")[1]["matterServerPath"] == "/ws"


def test_pasted_url_is_refused_naming_what_was_removed_and_cleaned_value_restored(plugin_cls):
    ok, values, errors = _validate(plugin_cls, matterServerHost="http://jobs2.local:8176")
    assert not ok
    assert values["matterServerHost"] == "jobs2.local"          # cleaned value is back in the field
    message = errors["matterServerHost"]
    assert '"http://"' in message and '":8176"' in message      # nothing dropped silently
    # a second save with the cleaned value passes
    assert _validate(plugin_cls, matterServerHost=values["matterServerHost"])[0] is True


def test_pasted_path_is_named(plugin_cls):
    ok, values, errors = _validate(plugin_cls, matterServerHost="jobs2.local/ws")
    assert not ok and values["matterServerHost"] == "jobs2.local" and '"/ws"' in errors["matterServerHost"]


def test_whitespace_alone_is_not_an_error(plugin_cls):
    ok, values, _ = _validate(plugin_cls, matterServerHost="  jobs2.local  ")
    assert ok and values["matterServerHost"] == "jobs2.local"


def test_server_location_is_case_insensitive(plugin_cls):
    ok, _values, errors = _validate(plugin_cls, serverLocation="Remote", matterServerPort="abc")
    assert not ok and "matterServerPort" in errors


def test_blank_host_still_rejected(plugin_cls):
    ok, _values, errors = _validate(plugin_cls, matterServerHost="http://")
    assert not ok and "matterServerHost" in errors


@pytest.mark.parametrize("host", ["fd57::1", "[fd57::1]"])
def test_ipv6_literal_host_is_accepted_unchanged(plugin_cls, host):
    ok, values, _ = _validate(plugin_cls, matterServerHost=host)
    assert ok and values["matterServerHost"] == host


def test_bracketed_ipv6_with_port_is_refused_and_cleaned(plugin_cls):
    ok, values, errors = _validate(plugin_cls, matterServerHost="[fd57::1]:8176")
    assert not ok and values["matterServerHost"] == "[fd57::1]" and '":8176"' in errors["matterServerHost"]


def test_host_and_port_errors_are_reported_together(plugin_cls):
    ok, _values, errors = _validate(plugin_cls, matterServerHost="http://h:1", matterServerPort="x")
    assert not ok and {"matterServerHost", "matterServerPort"} <= set(errors)
    assert errors["matterServerHost"].endswith('Removed "http://" and ":1"; check the port '
                                               'and path fields below, then save again.')


@pytest.mark.parametrize("raw, host, removed", [
    ("http://h:1", "h", '"http://" and ":1"'),             # host text also inside the scheme
    ("http://tt:80/x", "tt", '"http://" and ":80/x"'),
    ("http://http:8176", "http", '"http://" and ":8176"'),
    ("https://h", "h", '"https://"'),
    ("[fd57::1]:8176/ws", "[fd57::1]", '":8176/ws"'),
    ("h", "h", ""),
])
def test_removed_text_is_located_after_the_scheme(raw, host, removed):
    from plugin_constants import removed_from_host, sanitize_host
    assert sanitize_host(raw) == host and removed_from_host(raw) == removed


@pytest.mark.parametrize("raw, removed", [
    ("http://h:1", '"http://" and ":1"'),
    ("http://tt:80/x", '"http://" and ":80/x"'),
    ("http://http:8176", '"http://" and ":8176"'),
])
def test_validator_message_names_exactly_what_was_removed(plugin_cls, raw, removed):
    _ok, _values, errors = _validate(plugin_cls, matterServerHost=raw)
    assert errors["matterServerHost"] == (
        f"The host field takes only a hostname or IP. Removed {removed}; check the port and path "
        "fields below, then save again.")


@pytest.mark.parametrize("host", [
    "host:notaport", "host:", "localhost:5580:", "[::1", "http://user:pw@host:5580", "user@host",
    "host:8176:1", "[host]", "[fd57::1]x", "my host", "[1.2.3.4]",
])
def test_a_host_that_can_never_connect_is_refused_on_the_host_field(plugin_cls, host):
    ok, _values, errors = _validate(plugin_cls, matterServerHost=host)
    assert not ok and "matterServerHost" in errors and "matterServerPort" not in errors


@pytest.mark.parametrize("host", ["jobs2.local", "192.168.1.20", "jobs2.local.", "fd57::1", "[fd57::1]",
                                  "::ffff:192.168.0.2", "fe80::1%en0", "localhost"])
def test_hosts_that_can_connect_are_accepted(plugin_cls, host):
    ok, values, _ = _validate(plugin_cls, matterServerHost=host)
    assert ok and values["matterServerHost"] == host


def test_the_host_error_texts(plugin_cls):
    msg = lambda h: _validate(plugin_cls, matterServerHost=h)[2]["matterServerHost"]  # noqa: E731
    assert msg("user@host") == ('The host "user@host" cannot work: it contains "@" (a username or '
                                'password is not supported). Enter only the hostname or IP.')
    assert msg("host:abc") == ('The host "host:abc" cannot work: it contains ":" but is not an IPv6 '
                               'address (the port goes in the port field). Enter only the hostname or IP.')


# --- validator: local mode is untouched --------------------------------------
class _FatalRemoteFields(dict):
    """Local mode must not so much as read the remote fields."""

    def _boom(self, key):
        if str(key).startswith("matterServer"):
            raise AssertionError(f"local mode read {key!r}")

    def get(self, key, default=None):
        self._boom(key)
        return super().get(key, default)

    def __getitem__(self, key):
        self._boom(key)
        return super().__getitem__(key)

    def __setitem__(self, key, value):
        self._boom(key)
        super().__setitem__(key, value)


def test_local_mode_is_not_validated_or_rewritten(plugin_cls):
    values = _FatalRemoteFields(serverLocation="local")
    dict.__setitem__(values, "matterServerHost", "http://junk:99999/x")
    dict.__setitem__(values, "matterServerPort", "abc")
    dict.__setitem__(values, "matterServerPath", "no-slash")
    assert plugin_cls.validatePrefsConfigUi(None, values) == (True, values)
    assert dict(values) == {"serverLocation": "local", "matterServerHost": "http://junk:99999/x",
                            "matterServerPort": "abc", "matterServerPath": "no-slash"}


# --- client URI ----------------------------------------------------------------
def _uri(mock_logger, **prefs):
    return MatterClient(Protocol(), mock_logger, {"serverLocation": "remote", **prefs}).uri


@pytest.mark.parametrize("host, expected", [
    ("192.168.1.20", "ws://192.168.1.20:5580/ws"),
    ("fd57::1", "ws://[fd57::1]:5580/ws"),
    ("[fd57::1]", "ws://[fd57::1]:5580/ws"),               # already bracketed: not doubled
    ("http://jobs2.local:8176", "ws://jobs2.local:5580/ws"),   # unsanitised host from old prefs
    ("jobs2.local/ws", "ws://jobs2.local:5580/ws"),
    ("[fd57::1]:8176", "ws://[fd57::1]:5580/ws"),
])
def test_client_builds_a_valid_uri_from_unsanitised_prefs(mock_logger, host, expected):
    assert _uri(mock_logger, matterServerHost=host) == expected


def test_client_prefixes_a_missing_path_slash(mock_logger):
    assert _uri(mock_logger, matterServerHost="h", matterServerPath="ws") == "ws://h:5580/ws"


def _logged(mock_logger, level):
    return [call.args[0] % call.args[1:] for call in getattr(mock_logger, level).call_args_list]


@pytest.mark.parametrize("host", ["http://", "", "   ", "/ws"])
def test_client_with_no_usable_host_never_dials_localhost_and_says_so(mock_logger, host):
    uri = _uri(mock_logger, matterServerHost=host)
    assert uri == "ws://remote-host-not-set.invalid:5580/ws"
    (message,) = _logged(mock_logger, "error")
    assert "remote matter-server host setting" in message and "Open Configure" in message
    mock_logger.warning.assert_not_called()


def test_client_warns_once_naming_saved_value_ignored_text_and_uri(mock_logger):
    assert _uri(mock_logger, matterServerHost="http://jobs2.local:8176") == "ws://jobs2.local:5580/ws"
    (message,) = _logged(mock_logger, "warning")
    assert message == ('The saved remote matter-server host "http://jobs2.local:8176" is not a bare '
                       'hostname or IP: ignoring "http://" and ":8176" and dialling '
                       "ws://jobs2.local:5580/ws. Open Configure and save to correct it.")
    mock_logger.error.assert_not_called()


@pytest.mark.parametrize("host", ["jobs2.local", "fd57::1", "[fd57::1]", " jobs2.local "])
def test_client_is_silent_when_nothing_was_ignored(mock_logger, host):
    # bracketing a valid IPv6 literal, trimming whitespace and the path slash are not changes of meaning
    _uri(mock_logger, matterServerHost=host, matterServerPath="ws")
    mock_logger.warning.assert_not_called()
    mock_logger.error.assert_not_called()


@pytest.mark.parametrize("host", ["host:abc", "user@host", "localhost:5580:", "[::1"])
def test_client_names_a_legacy_host_that_can_never_connect(mock_logger, host):
    uri = _uri(mock_logger, matterServerHost=host)
    assert uri == f"ws://{host}:5580/ws"          # dialled as saved, not bracketed into validity
    (message,) = _logged(mock_logger, "error")
    assert f'"{host}" cannot work' in message and uri in message


def test_client_server_location_is_case_insensitive(mock_logger):
    prefs = {"serverLocation": "Local", "matterServerHost": "x.local"}
    assert MatterClient(Protocol(), mock_logger, prefs).uri == "ws://localhost:5580/ws"


def test_client_local_mode_ignores_remote_prefs(mock_logger):
    prefs = {"serverLocation": "local", "matterServerHost": "fd57::1", "matterServerPort": "1",
             "matterServerPath": "x"}
    assert MatterClient(Protocol(), mock_logger, prefs).uri == "ws://localhost:5580/ws"
