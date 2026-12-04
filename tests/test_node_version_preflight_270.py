"""Issue #270: the resolved node is version-checked, not only a ``nodeBinDir`` pin.

Before the fix only a pin was checked against ``MIN_NODE_VERSION``. The node that
auto-detect falls back to, and the node ``preflight()`` approves, were never checked,
so a machine whose resolved node was too old saw "connection lost" forever.

The promise under test has two halves, and the second is the dangerous one:

* a node we READ as too old is refused, loudly, and a healthy node later in the
  search order is preferred over it;
* a node we could not read tells us NOTHING, and must never be refused on that
  ground — failing preflight uninstalls the plist and would stop a server that
  may be working.
"""
from __future__ import annotations

import os
import subprocess
from unittest.mock import Mock

import pytest

from bridge_agent import BridgeProcess
from node_resolver import NPX_CANDIDATES
from server_process import ServerProcess

from test_bridge_agent import _bridge
from test_server_process import (
    ExitOneNodeRunner, FakeRunner, HangingNodeRunner, NodeVersionRunner, PerPathNodeRunner,
    UnrunnableNodeRunner, _make_entry, _make_nvm, _real_exists,
)

PREFS = {"matterServerPort": "5580", "primaryInterface": "en0",
         "storagePath": "~/Library/Application Support/com.simons-plugins.indigo-matter/matter-server"}


def _sp(tmp_path, mock_logger, runner):
    """A ServerProcess with node, npx and the package present; only the probe varies."""
    home = tmp_path / "home"
    (home / "bin").mkdir(parents=True)
    npx = home / "bin" / "npx"
    npx.write_text("#!/bin/sh\n")
    (home / "bin" / "node").write_text("#!/bin/sh\n")
    _make_entry(home)
    return ServerProcess(dict(PREFS), mock_logger, home=str(home), npx_path=str(npx), runner=runner)


def _all_log_text(logger):
    out = []
    for level in ("debug", "info", "warning", "error", "exception"):
        for call in getattr(logger, level).call_args_list:
            out.append(str(call.args[0]) % call.args[1:] if call.args[1:] else str(call.args[0]))
    return " ".join(out)


def _said(logger, level):
    return " ".join(str(c.args[0]) % c.args[1:] for c in getattr(logger, level).call_args_list)


class _Touched(AssertionError):
    pass


# ---------------------------------------------------------------------------
# preflight: too old is fatal, and says why
# ---------------------------------------------------------------------------

def test_preflight_refuses_a_resolved_node_below_the_minimum(tmp_path, mock_logger):
    sp = _sp(tmp_path, mock_logger, NodeVersionRunner("v20.11.1"))
    problem = sp.preflight()
    assert problem is not None
    assert sp.node_path in problem, "names the node path"
    assert "v20.11.1" in problem, "names the version found"
    assert "22.13" in problem, "names the minimum"
    assert "Node bin directory" in problem and "brew install node" in problem, "names the remedy"


def test_ensure_installed_refuses_and_logs_the_minimum_for_node_20(tmp_path, mock_logger):
    sp = _sp(tmp_path, mock_logger, NodeVersionRunner("v20.11.1"))
    assert sp.ensure_installed() is None
    assert not os.path.exists(sp.plist_path), "no crash-looping job written"
    error = _said(mock_logger, "error")
    assert "22.13" in error and "v20.11.1" in error and sp.node_path in error


def test_the_refusal_repeats_on_every_start_attempt_not_only_at_construction(tmp_path, mock_logger):
    sp = _sp(tmp_path, mock_logger, NodeVersionRunner("v20.11.1"))
    sp.ensure_installed()
    sp.ensure_installed()
    sp.ensure_installed()
    assert mock_logger.error.call_count == 3


def test_a_too_old_node_tears_down_a_stale_plist(tmp_path, mock_logger):
    """The existing preflight-failure behaviour, now reached for a too-old node:
    a running crash-loop is stopped rather than left respawning."""
    runner = NodeVersionRunner("v22.18.0")
    sp = _sp(tmp_path, mock_logger, runner)
    assert sp.ensure_installed() is True
    assert os.path.exists(sp.plist_path)
    runner.version = "v20.11.1"                 # the node is downgraded under us
    assert sp.ensure_installed() is None
    assert not os.path.exists(sp.plist_path)


@pytest.mark.parametrize("version, ok", [("v22.13.0", True), ("v22.12.9", False), ("v23.0.0", True)])
def test_preflight_boundary(tmp_path, mock_logger, version, ok):
    sp = _sp(tmp_path, mock_logger, NodeVersionRunner(version))
    assert (sp.preflight() is None) is ok


def test_the_bridge_node_is_covered_by_the_same_preflight(tmp_path, mock_logger):
    bridge = _bridge(tmp_path, mock_logger)
    bridge._run = bridge._node._run = NodeVersionRunner("v20.11.1")
    problem = bridge.preflight()
    assert problem is not None and "v20.11.1" in problem and "22.13" in problem
    assert "indigo-matter-bridge" in problem, "names the package it would have started"
    assert bridge.ensure_installed() is None


def test_a_healthy_bridge_node_still_passes(tmp_path, mock_logger):
    bridge = _bridge(tmp_path, mock_logger)
    bridge._node._run = NodeVersionRunner("v22.18.0")
    assert isinstance(bridge, BridgeProcess)
    assert bridge.preflight() is None


# ---------------------------------------------------------------------------
# preflight: "could not tell" is NOT "too old"
# ---------------------------------------------------------------------------

class _RaisingRunner(FakeRunner):
    def __init__(self, exc):
        super().__init__()
        self.exc = exc

    def __call__(self, cmd, **kwargs):
        if len(cmd) >= 2 and cmd[0].endswith("node") and cmd[1] == "--version":
            raise self.exc
        return super().__call__(cmd, **kwargs)


_UNREADABLE = [
    pytest.param(HangingNodeRunner(), "did not respond within", id="timeout"),
    pytest.param(UnrunnableNodeRunner(), "Exec format error", id="oserror"),
    pytest.param(ExitOneNodeRunner(), "exited 1", id="nonzero-exit"),
    pytest.param(NodeVersionRunner(""), "reported no version", id="empty-output"),
    pytest.param(_RaisingRunner(subprocess.SubprocessError("boom")), "SubprocessError", id="subprocess-error"),
]
_UNPARSEABLE = [
    pytest.param(NodeVersionRunner("banana"), "banana", id="unparseable"),
    pytest.param(NodeVersionRunner("v25.0.0-nightly20260101"), "v25.0.0-nightly20260101", id="prerelease"),
]


@pytest.mark.parametrize("runner, _detail", _UNREADABLE + _UNPARSEABLE)
def test_an_inconclusive_probe_does_not_block(tmp_path, mock_logger, runner, _detail):
    sp = _sp(tmp_path, mock_logger, runner)
    assert sp.preflight() is None


@pytest.mark.parametrize("runner, detail", _UNREADABLE)
def test_an_unreadable_node_is_warned_about_with_path_and_reason_but_still_starts(
        tmp_path, mock_logger, runner, detail):
    """#270 review: "could not tell" must not be silent. Never blocks, but the user is told
    which node, why we could not read it, and that the start is going ahead anyway."""
    sp = _sp(tmp_path, mock_logger, runner)
    mock_logger.reset_mock()
    assert sp.ensure_installed() is not None
    warned = _said(mock_logger, "warning")
    assert sp.node_path in warned and detail in warned, warned
    assert "anyway" in warned
    assert not mock_logger.error.called


@pytest.mark.parametrize("runner, raw", _UNPARSEABLE)
def test_an_unparseable_version_is_logged_at_info_with_the_raw_text(tmp_path, mock_logger, runner, raw):
    sp = _sp(tmp_path, mock_logger, runner)
    mock_logger.reset_mock()
    assert sp.ensure_installed() is not None
    assert raw in _said(mock_logger, "info") and sp.node_path in _said(mock_logger, "info")
    assert not mock_logger.warning.called and not mock_logger.error.called


def test_preflight_itself_stays_silent_when_it_cannot_tell(tmp_path, mock_logger):
    sp = _sp(tmp_path, mock_logger, UnrunnableNodeRunner())
    mock_logger.reset_mock()
    assert sp.preflight() is None
    assert not (mock_logger.warning.called or mock_logger.info.called or mock_logger.error.called)


@pytest.mark.parametrize("runner", [
    pytest.param(HangingNodeRunner(), id="timeout"),
    pytest.param(UnrunnableNodeRunner(), id="oserror"),
    pytest.param(NodeVersionRunner("banana"), id="unparseable"),
])
def test_an_inconclusive_probe_never_uninstalls_the_plist(tmp_path, mock_logger, runner, monkeypatch):
    """To assert the plist is NOT torn down, make tearing it down fatal."""
    sp = _sp(tmp_path, mock_logger, runner)

    def _boom():
        raise _Touched("uninstall() must not run when the probe could not tell")

    monkeypatch.setattr(sp, "uninstall", _boom)
    assert sp.ensure_installed() is True        # written + bootstrapped, not refused
    assert sp.ensure_installed() is not None    # and again: never refused
    assert os.path.exists(sp.plist_path)
    assert "cannot start" not in _said(mock_logger, "error")


def _homebrew_arm_plus_tmp(path):
    """exists(): the fake Homebrew arm64 npx, plus real files OUTSIDE the system node dirs.

    Without the exclusion a machine that really has /usr/local/bin/npx (the CI runner does)
    leaks its own node into auto-detect and the test resolves that instead of the fixture.
    """
    if path == "/opt/homebrew/bin/npx":
        return True
    if path.startswith(("/opt/homebrew/", "/usr/local/bin/")):
        return False
    return _real_exists(path)


# ---------------------------------------------------------------------------
# Healthy node: silence
# ---------------------------------------------------------------------------

def test_a_healthy_node_adds_no_log_lines_at_all(tmp_path, mock_logger):
    sp = _sp(tmp_path, mock_logger, NodeVersionRunner("v22.18.0"))
    mock_logger.reset_mock()
    assert sp.preflight() is None
    assert not (mock_logger.debug.called or mock_logger.info.called or mock_logger.warning.called
                or mock_logger.error.called or mock_logger.exception.called), _all_log_text(mock_logger)


def test_a_healthy_resolved_node_logs_no_warning_or_error_at_construction(tmp_path, mock_logger,
                                                                          monkeypatch):
    monkeypatch.setattr("server_process.os.path.exists",
                        lambda p: p == "/opt/homebrew/bin/npx")
    home = tmp_path / "home"
    home.mkdir()
    ServerProcess(dict(PREFS), mock_logger, home=str(home), runner=NodeVersionRunner("v22.18.0"))
    assert not (mock_logger.warning.called or mock_logger.error.called), _all_log_text(mock_logger)


# ---------------------------------------------------------------------------
# Auto-detect: skip a too-old candidate, prefer a healthy one later in the order
# ---------------------------------------------------------------------------

def test_autodetect_skips_an_old_homebrew_node_and_picks_nvm(tmp_path, mock_logger, monkeypatch):
    monkeypatch.setattr("server_process.os.path.exists",
                        _homebrew_arm_plus_tmp)
    home = tmp_path / "home"
    home.mkdir()
    want = _make_nvm(home, "v22.18.0", default_alias="v22")
    sp = ServerProcess(dict(PREFS), mock_logger, home=str(home),
                       runner=PerPathNodeRunner({"/opt/homebrew/bin": "v20.11.1"}))
    assert sp.npx_path == str(want)
    assert not mock_logger.error.called
    warned = _said(mock_logger, "warning")
    assert "/opt/homebrew/bin" in warned and "v20.11.1" in warned and str(want) in warned
    assert "22.13" in warned


def test_autodetect_keeps_the_first_candidate_when_it_is_healthy(tmp_path, mock_logger, monkeypatch):
    monkeypatch.setattr("server_process.os.path.exists",
                        _homebrew_arm_plus_tmp)
    home = tmp_path / "home"
    home.mkdir()
    _make_nvm(home, "v22.18.0", default_alias="v22")
    sp = ServerProcess(dict(PREFS), mock_logger, home=str(home), runner=NodeVersionRunner("v22.18.0"))
    assert sp.npx_path == "/opt/homebrew/bin/npx"
    assert not mock_logger.warning.called


@pytest.mark.parametrize("runner", [
    pytest.param(HangingNodeRunner(), id="timeout"),
    pytest.param(UnrunnableNodeRunner(), id="oserror"),
    pytest.param(ExitOneNodeRunner(), id="nonzero-exit"),
    pytest.param(NodeVersionRunner("banana"), id="unparseable"),
])
def test_autodetect_does_not_reject_a_candidate_it_could_not_read(tmp_path, mock_logger, monkeypatch,
                                                                  runner):
    """Resolving elsewhere because we could not READ a version would swap a possibly
    working node for another on no evidence."""
    monkeypatch.setattr("server_process.os.path.exists",
                        _homebrew_arm_plus_tmp)
    home = tmp_path / "home"
    home.mkdir()
    _make_nvm(home, "v22.18.0", default_alias="v22")
    sp = ServerProcess(dict(PREFS), mock_logger, home=str(home), runner=runner)
    assert sp.npx_path == "/opt/homebrew/bin/npx"
    assert not mock_logger.error.called


def test_every_candidate_too_old_keeps_the_last_resort_and_logs_one_error(tmp_path, mock_logger,
                                                                          monkeypatch):
    monkeypatch.setattr("server_process.os.path.exists",
                        _homebrew_arm_plus_tmp)
    monkeypatch.setattr("launch_agent.shutil.which", lambda _name: None)
    home = tmp_path / "home"
    home.mkdir()
    _make_nvm(home, "v20.11.1", default_alias="v20")
    sp = ServerProcess(dict(PREFS), mock_logger, home=str(home), runner=NodeVersionRunner("v20.11.1"))
    assert sp.npx_path == NPX_CANDIDATES[0], "same return as before the fix"
    assert mock_logger.error.call_count == 1
    error = _said(mock_logger, "error")
    assert "22.13" in error and "v20.11.1" in error
    assert "brew install node" in error or "Node bin directory" in error
    # and the start-up refusal still names the version, per attempt
    assert mock_logger.warning.call_count == 0


def test_every_candidate_too_old_still_returns_a_node_that_exists(tmp_path, mock_logger, monkeypatch):
    """Only /usr/local has a node, and it is too old: resolving to the non-existent
    Homebrew path would make preflight say "node not found" and hide the real cause."""
    monkeypatch.setattr("server_process.os.path.exists", lambda p: p == "/usr/local/bin/npx")
    monkeypatch.setattr("launch_agent.shutil.which", lambda _name: None)
    home = tmp_path / "home"
    home.mkdir()
    sp = ServerProcess(dict(PREFS), mock_logger, home=str(home), runner=NodeVersionRunner("v18.20.4"))
    assert sp.npx_path == "/usr/local/bin/npx"
    assert mock_logger.error.call_count == 1


def test_a_node_that_is_not_there_at_all_still_gets_the_old_warning_not_the_new_error(
        tmp_path, mock_logger, monkeypatch):
    monkeypatch.setattr("server_process.os.path.exists", lambda p: False)
    monkeypatch.setattr("launch_agent.shutil.which", lambda _name: None)
    home = tmp_path / "home"
    home.mkdir()
    ServerProcess(dict(PREFS), mock_logger, home=str(home), runner=NodeVersionRunner("v18.20.4"))
    assert not mock_logger.error.called
    assert "Could not locate npx" in _said(mock_logger, "warning")


# ---------------------------------------------------------------------------
# Pin behaviour is unchanged
# ---------------------------------------------------------------------------

class _PathRunner(FakeRunner):
    """`node --version` answered per node-path prefix: a version string, "oserror" or "timeout"."""

    def __init__(self, answers: dict, default: str = "v22.18.0"):
        super().__init__()
        self.answers = answers
        self.default = default

    def __call__(self, cmd, **kwargs):
        if len(cmd) >= 2 and cmd[0].endswith("node") and cmd[1] == "--version":
            self.calls.append(cmd)
            answer = next((a for prefix, a in self.answers.items() if cmd[0].startswith(prefix)),
                          self.default)
            if answer == "oserror":
                raise OSError(8, "Exec format error")
            if answer == "timeout":
                raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout", 0))
            return subprocess.CompletedProcess(cmd, 0, stdout=answer + "\n", stderr="")
        return super().__call__(cmd, **kwargs)


def _pinned_home(tmp_path):
    home = tmp_path / "home"
    pinned = home / "pinned" / "bin"
    pinned.mkdir(parents=True)
    (pinned / "npx").write_text("#!/bin/sh\n")
    (pinned / "node").write_text("#!/bin/sh\n")
    return home, pinned


def test_a_pin_that_will_not_run_is_still_rejected_in_favour_of_a_healthy_fallback(
        tmp_path, mock_logger, monkeypatch):
    monkeypatch.setattr("server_process.os.path.exists",
                        _homebrew_arm_plus_tmp)
    home, pinned = _pinned_home(tmp_path)
    sp = ServerProcess(dict(PREFS, nodeBinDir=str(pinned)), mock_logger, home=str(home),
                       runner=_PathRunner({str(pinned): "oserror"}))      # Homebrew stays healthy
    assert sp.npx_path == "/opt/homebrew/bin/npx"
    assert "could not be run" in _said(mock_logger, "warning")
    assert not mock_logger.error.called


def test_a_pin_that_will_not_run_with_a_fallback_that_also_will_not_run_keeps_the_pin(
        tmp_path, mock_logger, monkeypatch):
    """Both unreadable: no evidence against the fallback, so it is still chosen (an
    unreadable auto-detect candidate is never rejected) — the pin is not kept."""
    monkeypatch.setattr("server_process.os.path.exists",
                        _homebrew_arm_plus_tmp)
    home, pinned = _pinned_home(tmp_path)
    sp = ServerProcess(dict(PREFS, nodeBinDir=str(pinned)), mock_logger, home=str(home),
                       runner=UnrunnableNodeRunner())
    assert sp.npx_path == "/opt/homebrew/bin/npx"
    assert not mock_logger.error.called


def test_a_rejected_pin_with_only_too_old_candidates_after_exclusion(tmp_path, mock_logger, monkeypatch):
    """exclude_dir + every other candidate too old: nothing usable, so the pin is kept."""
    monkeypatch.setattr("server_process.os.path.exists", lambda p: p == "/usr/local/bin/npx"
                        or p == "/opt/homebrew/bin/npx")
    monkeypatch.setattr("launch_agent.shutil.which", lambda _name: None)
    home = tmp_path / "home"
    home.mkdir()
    sp = ServerProcess(dict(PREFS, nodeBinDir="/usr/local/bin"), mock_logger, home=str(home),
                       runner=NodeVersionRunner("v18.20.4"))
    assert sp.npx_path == "/usr/local/bin/npx"
    assert "IGNORING" not in _said(mock_logger, "warning")


# ---------------------------------------------------------------------------
# #270 review round: rejected pin + fallback facts (E)
# ---------------------------------------------------------------------------

def test_pin_too_old_and_fallback_too_old_says_so_instead_of_found_no_other_node(
        tmp_path, mock_logger, monkeypatch):
    """Issue acceptance criterion 2, previously untested: every node too old, pin included."""
    monkeypatch.setattr("server_process.os.path.exists",
                        _homebrew_arm_plus_tmp)
    monkeypatch.setattr("launch_agent.shutil.which", lambda _name: None)
    home, pinned = _pinned_home(tmp_path)
    sp = ServerProcess(dict(PREFS, nodeBinDir=str(pinned)), mock_logger, home=str(home),
                       runner=NodeVersionRunner("v18.20.4"))
    assert sp.npx_path == str(pinned / "npx"), "continues with the pin"
    said = _said(mock_logger, "error") + _said(mock_logger, "warning")
    assert "found no other node" not in said
    assert "/opt/homebrew/bin" in said and "v18.20.4" in said and "22.13" in said
    assert mock_logger.error.call_count == 1


def test_pin_unrunnable_and_fallback_known_too_old_ends_with_an_error_naming_the_fallback(
        tmp_path, mock_logger, monkeypatch):
    monkeypatch.setattr("server_process.os.path.exists",
                        _homebrew_arm_plus_tmp)
    monkeypatch.setattr("launch_agent.shutil.which", lambda _name: None)
    home, pinned = _pinned_home(tmp_path)
    sp = ServerProcess(dict(PREFS, nodeBinDir=str(pinned)), mock_logger, home=str(home),
                       runner=_PathRunner({str(pinned): "oserror", "/opt/homebrew": "v18.20.4"}))
    assert sp.npx_path == str(pinned / "npx")
    error = _said(mock_logger, "error")
    assert "/opt/homebrew/bin" in error and "v18.20.4" in error and "22.13" in error
    assert "could not be run" in error, "and what is wrong with the pin"


def test_a_pin_with_no_alternative_at_all_still_says_found_no_other_node(tmp_path, mock_logger, monkeypatch):
    monkeypatch.setattr("server_process.os.path.exists", lambda p: p == "/usr/local/bin/npx")
    monkeypatch.setattr("launch_agent.shutil.which", lambda _name: None)
    home = tmp_path / "home"
    home.mkdir()
    ServerProcess(dict(PREFS, nodeBinDir="/usr/local/bin"), mock_logger, home=str(home),
                  runner=NodeVersionRunner("v18.20.4"))
    assert "found no other node" in _said(mock_logger, "warning")
    assert not mock_logger.error.called


def test_skip_warning_only_claims_a_node_when_the_chosen_one_was_read(tmp_path, mock_logger, monkeypatch):
    monkeypatch.setattr("server_process.os.path.exists",
                        _homebrew_arm_plus_tmp)
    home = tmp_path / "home"
    home.mkdir()
    want = _make_nvm(home, "v22.18.0", default_alias="v22")
    ServerProcess(dict(PREFS), mock_logger, home=str(home),
                  runner=_PathRunner({"/opt/homebrew": "v20.11.1"}))
    warned = _said(mock_logger, "warning")
    assert f"Using {want} instead" in warned
    assert "Node bin directory" in warned, "says how to silence it"


def test_skip_warning_does_not_imply_a_working_node_when_the_chosen_one_was_unreadable(
        tmp_path, mock_logger, monkeypatch):
    monkeypatch.setattr("server_process.os.path.exists",
                        _homebrew_arm_plus_tmp)
    home = tmp_path / "home"
    home.mkdir()
    want = _make_nvm(home, "v22.18.0", default_alias="v22")
    sp = ServerProcess(dict(PREFS), mock_logger, home=str(home),
                       runner=_PathRunner({"/opt/homebrew": "v20.11.1", str(home / ".nvm"): "oserror"}))
    assert sp.npx_path == str(want), "an unreadable candidate is still not rejected"
    warned = _said(mock_logger, "warning")
    assert "instead" not in warned
    assert "could not be read" in warned and "Exec format error" in warned
    assert "Node bin directory" in warned


def test_accepting_an_unreadable_autodetect_candidate_leaves_a_debug_line(tmp_path, mock_logger, monkeypatch):
    monkeypatch.setattr("server_process.os.path.exists",
                        _homebrew_arm_plus_tmp)
    home = tmp_path / "home"
    home.mkdir()
    ServerProcess(dict(PREFS), mock_logger, home=str(home), runner=UnrunnableNodeRunner())
    debug = _said(mock_logger, "debug")
    assert "/opt/homebrew/bin/node" in debug and "Exec format error" in debug


# ---------------------------------------------------------------------------
# F: once per process
# ---------------------------------------------------------------------------

def test_the_skip_warning_is_logged_once_per_process_not_per_construction(tmp_path, mock_logger, monkeypatch):
    monkeypatch.setattr("server_process.os.path.exists",
                        _homebrew_arm_plus_tmp)
    home = tmp_path / "home"
    home.mkdir()
    _make_nvm(home, "v22.18.0", default_alias="v22")
    for _ in range(3):
        ServerProcess(dict(PREFS), mock_logger, home=str(home),
                      runner=_PathRunner({"/opt/homebrew": "v20.11.1"}))
    assert mock_logger.warning.call_count == 1


def test_the_all_too_old_error_is_logged_once_per_process(tmp_path, mock_logger, monkeypatch):
    monkeypatch.setattr("server_process.os.path.exists",
                        _homebrew_arm_plus_tmp)
    monkeypatch.setattr("launch_agent.shutil.which", lambda _name: None)
    home = tmp_path / "home"
    home.mkdir()
    for _ in range(3):
        ServerProcess(dict(PREFS), mock_logger, home=str(home), runner=NodeVersionRunner("v18.20.4"))
    assert mock_logger.error.call_count == 1


def test_a_different_message_is_not_swallowed_by_the_once_set(tmp_path, mock_logger, monkeypatch):
    monkeypatch.setattr("server_process.os.path.exists",
                        _homebrew_arm_plus_tmp)
    monkeypatch.setattr("launch_agent.shutil.which", lambda _name: None)
    home = tmp_path / "home"
    home.mkdir()
    ServerProcess(dict(PREFS), mock_logger, home=str(home), runner=NodeVersionRunner("v18.20.4"))
    ServerProcess(dict(PREFS), mock_logger, home=str(home), runner=NodeVersionRunner("v19.0.0"))
    assert mock_logger.error.call_count == 2


# ---------------------------------------------------------------------------
# A: a too-old node must not stop a job that is working
# ---------------------------------------------------------------------------

class _JobRunner(FakeRunner):
    """launchctl + node in one fake. ``print`` text is configurable so a job can be
    healthy (pid, no restart record) or crash-looping (no pid, spawn scheduled)."""

    def __init__(self, version="v22.18.0", print_text=None):
        super().__init__()
        self.version = version
        self.print_text = print_text

    def __call__(self, cmd, **kwargs):
        if len(cmd) >= 2 and cmd[0].endswith("node") and cmd[1] == "--version":
            self.calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout=self.version + "\n", stderr="")
        if (self.print_text is not None and len(cmd) >= 2 and cmd[0] == "launchctl" and cmd[1] == "print"):
            self.calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout=self.print_text, stderr="")
        return super().__call__(cmd, **kwargs)


def _boom(*_a, **_k):
    raise _Touched("must not be touched")


def test_a_healthy_running_job_on_a_too_old_node_is_warned_about_and_left_alone(
        tmp_path, mock_logger, monkeypatch):
    runner = _JobRunner()
    sp = _sp(tmp_path, mock_logger, runner)
    assert sp.ensure_installed() is True                     # healthy start: plist + digest recorded
    before = open(sp.plist_path, "rb").read()
    runner.version = "v20.11.1"                              # the node is now too old
    mock_logger.reset_mock()
    monkeypatch.setattr(sp, "uninstall", _boom)               # tearing it down is fatal
    monkeypatch.setattr(sp, "_apply_plist", _boom)            # and so is re-applying it
    assert sp.ensure_installed() is False
    assert open(sp.plist_path, "rb").read() == before, "plist not rewritten"
    assert mock_logger.warning.call_count == 1 and not mock_logger.error.called
    warned = _said(mock_logger, "warning")
    assert sp.node_path in warned and "v20.11.1" in warned and "22.13" in warned
    assert "running anyway" in warned and "Restart menu will refuse" in warned


def test_a_crash_looping_job_on_a_too_old_node_is_torn_down_as_before(tmp_path, mock_logger):
    runner = _JobRunner()
    sp = _sp(tmp_path, mock_logger, runner)
    assert sp.ensure_installed() is True
    runner.version = "v20.11.1"
    runner.print_text = "\tstate = spawn scheduled\n\truns = 9\n\tlast exit code = 1\n"   # no pid
    assert sp.ensure_installed() is None
    assert not os.path.exists(sp.plist_path)
    assert "v20.11.1" in _said(mock_logger, "error")


def test_a_job_that_is_not_loaded_on_a_too_old_node_is_refused_as_before(tmp_path, mock_logger):
    runner = _JobRunner()
    sp = _sp(tmp_path, mock_logger, runner)
    assert sp.ensure_installed() is True
    runner.version = "v20.11.1"
    runner.returncode = 113                                   # launchctl print: no such job
    assert sp.ensure_installed() is None
    assert not os.path.exists(sp.plist_path)


def test_a_running_job_with_a_changed_plist_is_not_protected(tmp_path, mock_logger):
    """The applied digest no longer matches what we would write now: not 'the job we left
    running', so the fatal path stands."""
    runner = _JobRunner()
    sp = _sp(tmp_path, mock_logger, runner)
    assert sp.ensure_installed() is True
    runner.version = "v20.11.1"
    with open(sp._applied_marker_path(), "w", encoding="utf-8") as handle:
        handle.write("0" * 64 + "\n")
    assert sp.ensure_installed() is None


def test_a_running_job_whose_state_cannot_be_read_is_protected_not_torn_down(
        tmp_path, mock_logger, monkeypatch):
    """Existing behaviour for an unparseable pid line (_apply_plist): 'may well be alive,
    cannot tell it from an orphan — don't risk it'. A too-old node does not change that."""
    runner = _JobRunner()
    sp = _sp(tmp_path, mock_logger, runner)
    assert sp.ensure_installed() is True
    runner.version = "v20.11.1"
    runner.print_text = "\tstate = running\n\tpid = banana\n"
    monkeypatch.setattr(sp, "uninstall", _boom)
    assert sp.ensure_installed() is False


# ---------------------------------------------------------------------------
# B: no new subprocess on the asyncio loop; one probe per ensure_installed
# ---------------------------------------------------------------------------

class _CountingRunner(_JobRunner):
    def probes(self):
        return [c for c in self.calls if len(c) >= 2 and c[0].endswith("node") and c[1] == "--version"]


def test_ensure_installed_probes_the_node_once_even_with_an_install_stamp(tmp_path, mock_logger):
    runner = _CountingRunner()
    sp = _sp(tmp_path, mock_logger, runner)
    with open(sp._install_stamp_path(), "w", encoding="utf-8") as handle:
        handle.write("v20.11.0\n")                           # a stamp makes abi_warning want a version
    runner.calls.clear()
    sp.ensure_installed()
    assert len(runner.probes()) == 1
    assert "20.x" in _said(mock_logger, "warning"), "the ABI advisory still fires from the same probe"


def test_preflight_without_probe_never_runs_a_subprocess(tmp_path, mock_logger):
    runner = _CountingRunner()
    sp = _sp(tmp_path, mock_logger, runner)
    sp.ensure_installed()
    sp._node._run = _boom                                      # any probe from here on is fatal
    assert sp.preflight(probe=False) is None


def test_preflight_without_probe_reports_a_remembered_too_old_node(tmp_path, mock_logger):
    runner = _CountingRunner("v20.11.1")
    sp = _sp(tmp_path, mock_logger, runner)
    sp.ensure_installed()                                      # refused, and remembered
    sp._node._run = _boom
    problem = sp.preflight(probe=False)
    assert problem is not None and "v20.11.1" in problem and "22.13" in problem


def test_preflight_without_probe_and_nothing_remembered_does_not_judge_the_node(tmp_path, mock_logger):
    sp = _sp(tmp_path, mock_logger, _boom)                     # nothing may run
    assert sp.preflight(probe=False) is None


def test_the_bridge_diagnosis_reports_a_known_too_old_node_without_probing(tmp_path, mock_logger,
                                                                           mock_indigo_base):
    """The diagnosis runs on the asyncio loop (ws_json_client's failure reporter)."""
    import bridge_agent_menu_mixin as mixin  # pylint: disable=import-outside-toplevel
    bridge = _bridge(tmp_path, mock_logger)
    bridge._node._run = NodeVersionRunner("v20.11.1")
    bridge.ensure_installed()
    bridge._node._run = _boom

    class _Host(mixin.BridgeAgentMenuMixin):
        pass

    host = _Host.__new__(_Host)
    host.bridge_process = bridge
    said = host._bridge_agent_diagnosis()
    assert "cannot start" in said and "v20.11.1" in said and "22.13" in said


# ---------------------------------------------------------------------------
# #270 second review round
# ---------------------------------------------------------------------------

def test_left_alone_reason_is_set_by_the_left_alone_path_and_cleared_by_every_other_outcome(
        tmp_path, mock_logger):
    runner = _JobRunner()
    sp = _sp(tmp_path, mock_logger, runner)
    assert sp.left_alone_reason is None
    assert sp.ensure_installed() is True
    assert sp.left_alone_reason is None
    runner.version = "v20.11.1"
    assert sp.ensure_installed() is False
    assert "v20.11.1" in sp.left_alone_reason and "22.13" in sp.left_alone_reason
    runner.version = "v22.18.0"
    assert sp.ensure_installed() is not None
    assert sp.left_alone_reason is None, "cleared once the node is fine again"
    runner.version = "v20.11.1"
    runner.returncode = 113                                     # job gone: refused, not left alone
    assert sp.ensure_installed() is None
    assert sp.left_alone_reason is None


@pytest.mark.parametrize("state", ["suspected", "looping"])
def test_a_running_job_that_may_be_respawn_looping_is_torn_down(tmp_path, mock_logger, monkeypatch, state):
    """A pid is not health: with the respawn check deleted these would be protected."""
    runner = _JobRunner()
    sp = _sp(tmp_path, mock_logger, runner)
    assert sp.ensure_installed() is True
    runner.version = "v20.11.1"
    monkeypatch.setattr(sp, "respawn_state", lambda: state)
    assert sp.ensure_installed() is None
    assert not os.path.exists(sp.plist_path)
    assert sp.left_alone_reason is None


def test_a_running_job_with_an_unreadable_respawn_record_is_protected(tmp_path, mock_logger, monkeypatch):
    runner = _JobRunner()
    sp = _sp(tmp_path, mock_logger, runner)
    assert sp.ensure_installed() is True
    runner.version = "v20.11.1"
    monkeypatch.setattr(sp, "respawn_state", lambda: "unknown")
    monkeypatch.setattr(sp, "uninstall", _boom)
    assert sp.ensure_installed() is False


def test_a_throwaway_logger_does_not_use_up_the_one_time_message(tmp_path, mock_logger, monkeypatch):
    """_resolve_storage_path builds a ServerProcess with a null logger; that must not
    consume the once-per-process message a real construction would then have said."""
    monkeypatch.setattr("server_process.os.path.exists", _homebrew_arm_plus_tmp)
    monkeypatch.setattr("launch_agent.shutil.which", lambda _name: None)
    home = tmp_path / "home"
    home.mkdir()
    quiet = Mock()
    ServerProcess(dict(PREFS), quiet, home=str(home), runner=NodeVersionRunner("v18.20.4"))
    assert quiet.error.call_count == 1
    for _ in range(2):
        ServerProcess(dict(PREFS), mock_logger, home=str(home), runner=NodeVersionRunner("v18.20.4"))
    assert mock_logger.error.call_count == 1
