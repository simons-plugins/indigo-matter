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


@pytest.mark.parametrize("runner", [
    pytest.param(HangingNodeRunner(), id="timeout"),
    pytest.param(UnrunnableNodeRunner(), id="oserror"),
    pytest.param(ExitOneNodeRunner(), id="nonzero-exit"),
    pytest.param(NodeVersionRunner("banana"), id="unparseable"),
    pytest.param(NodeVersionRunner("v25.0.0-nightly20260101"), id="prerelease-unparseable"),
    pytest.param(NodeVersionRunner(""), id="empty-output"),
    pytest.param(_RaisingRunner(subprocess.SubprocessError("boom")), id="subprocess-error"),
])
def test_an_inconclusive_probe_does_not_block(tmp_path, mock_logger, runner):
    sp = _sp(tmp_path, mock_logger, runner)
    assert sp.preflight() is None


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
                        lambda p: _real_exists(p) or p == "/opt/homebrew/bin/npx")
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
                        lambda p: _real_exists(p) or p == "/opt/homebrew/bin/npx")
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
                        lambda p: _real_exists(p) or p == "/opt/homebrew/bin/npx")
    home = tmp_path / "home"
    home.mkdir()
    _make_nvm(home, "v22.18.0", default_alias="v22")
    sp = ServerProcess(dict(PREFS), mock_logger, home=str(home), runner=runner)
    assert sp.npx_path == "/opt/homebrew/bin/npx"
    assert not mock_logger.error.called


def test_every_candidate_too_old_keeps_the_last_resort_and_logs_one_error(tmp_path, mock_logger,
                                                                          monkeypatch):
    monkeypatch.setattr("server_process.os.path.exists",
                        lambda p: _real_exists(p) or p == "/opt/homebrew/bin/npx")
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

def test_a_pin_that_will_not_run_is_still_rejected(tmp_path, mock_logger, monkeypatch):
    monkeypatch.setattr("server_process.os.path.exists",
                        lambda p: _real_exists(p) or p == "/opt/homebrew/bin/npx")
    home = tmp_path / "home"
    pinned = home / "pinned" / "bin"
    pinned.mkdir(parents=True)
    (pinned / "npx").write_text("#!/bin/sh\n")
    sp = ServerProcess(dict(PREFS, nodeBinDir=str(pinned)), mock_logger, home=str(home),
                       runner=UnrunnableNodeRunner())
    assert sp.npx_path == "/opt/homebrew/bin/npx"
    assert "could not be run" in _said(mock_logger, "warning")
