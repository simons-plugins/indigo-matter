"""M3: commissioning job state machine — validation, dedup, worker, retention."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

import commission_jobs
from commission_jobs import (
    TIMEOUT_MESSAGE,
    CommissionError,
    CommissionJobs,
    CommissionRequest,
    _exc_message,
    is_valid_setup_code,
    node_id_to_str,
)
from ws_json_client import LateResponse


class FakeMatter:
    def __init__(self, node_id=0xAB, node=None, connected=True):
        self.node_id = node_id
        self.node = node or {"endpoints": {}}
        self.removed: list = []
        self.connected = connected

    async def commission_with_code(self, code, **_kwargs):
        return {"node_id": self.node_id}

    async def get_node(self, node_id):
        return self.node

    async def remove_node(self, node_id):
        self.removed.append(node_id)


async def _good_create(node, name, room):
    return {"indigoDeviceIds": [111], "primaryDeviceId": 111, "endpointCount": 1}


def _jobs(matter, mock_logger, create=_good_create, schedule=None, clock=None,
          knows_node=None, sleep=None):
    kwargs = {}
    if knows_node is not None:
        kwargs["knows_node"] = knows_node
    if sleep is not None:
        kwargs["sleep"] = sleep
    return CommissionJobs(
        matter, create, mock_logger,
        schedule=schedule if schedule is not None else (lambda c: c.close()),
        clock=clock or (lambda: datetime.now(timezone.utc)),
        **kwargs,
    )


# ----------------------------------------------------------------------
# Validation (sync)
# ----------------------------------------------------------------------
@pytest.mark.parametrize("code,ok", [
    ("MT:Y.ABCDEFG123456789", True),
    ("12345678901", True),
    ("123456789012345678901", True),
    ("1234", False),
    ("notdigits", False),
    ("", False),
])
def test_is_valid_setup_code(code, ok):
    assert is_valid_setup_code(code) is ok


def test_node_id_to_str():
    assert node_id_to_str(0xAB) == "0xAB"
    assert node_id_to_str("0xCD") == "0xCD"


def test_create_job_rejects_bad_setup_code(mock_logger):
    jobs = _jobs(FakeMatter(), mock_logger)
    code, body = jobs.create_job({"setupCode": "bad", "suggestedName": "Plug"})
    assert code == 400 and body["error"] == "invalid_setup_code"


def test_create_job_requires_name(mock_logger):
    jobs = _jobs(FakeMatter(), mock_logger)
    code, body = jobs.create_job({"setupCode": "12345678901"})
    assert code == 400


def test_create_job_dedups_in_flight_by_setup_code(mock_logger):
    # schedule = close() leaves the job pending (non-terminal) → dedup
    jobs = _jobs(FakeMatter(), mock_logger)
    code1, body1 = jobs.create_job({"setupCode": "12345678901", "suggestedName": "Plug"})
    code2, body2 = jobs.create_job({"setupCode": "12345678901", "suggestedName": "Plug"})
    assert code1 == 202
    assert code2 == 409
    assert body2["existingJobId"] == body1["jobId"]


# ----------------------------------------------------------------------
# #226: accept narrative — the ONE seam both the menu path and Domio's HTTP
# path go through (they both call create_job directly).
# ----------------------------------------------------------------------
def test_create_job_logs_the_accept_narrative_keyed_by_name(mock_logger):
    jobs = _jobs(FakeMatter(), mock_logger)
    code, _body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "Office Fan"})
    assert code == 202
    mock_logger.info.assert_called_once()
    logged = str(mock_logger.info.call_args)
    assert "Office Fan" in logged
    assert "takes up to a minute" in logged


def test_create_job_409_does_not_log_a_second_accept_narrative(mock_logger):
    # The 409 path (already in progress) never reaches the 202 branch — no
    # accept narrative for a job that was never created. (The menu path's own
    # human breadcrumb for 409 is menu-level, tested in test_plugin_behaviour.)
    jobs = _jobs(FakeMatter(), mock_logger)
    jobs.create_job({"setupCode": "12345678901", "suggestedName": "Office Fan"})
    mock_logger.info.reset_mock()
    code, _body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "Office Fan"})
    assert code == 409
    mock_logger.info.assert_not_called()


# ----------------------------------------------------------------------
# Worker (async, driven on a real loop)
# ----------------------------------------------------------------------
def _await_terminal(jobs, job_id):
    async def _poll():
        for _ in range(100):
            _, body = jobs.get_job(job_id)
            if body.get("status") in ("success", "failed"):
                return body
            await asyncio.sleep(0.005)
        return jobs.get_job(job_id)[1]
    return _poll


def test_commission_success_path(mock_logger):
    async def scenario():
        matter = FakeMatter(node_id=0xABCDEF)
        jobs = _jobs(matter, mock_logger, schedule=asyncio.ensure_future)
        code, body = jobs.create_job({"setupCode": "12345678901",
                                      "suggestedName": "Office Fan", "suggestedRoom": "Office"})
        assert code == 202
        final = await _await_terminal(jobs, body["jobId"])()
        assert final["status"] == "success"
        assert final["progress"] == 1.0
        assert final["result"]["nodeId"] == "0xABCDEF"
        assert final["result"]["primaryDeviceId"] == 111
        # #226: the success narrative — named, node id, and the device count
        # _good_create's single indigoDeviceIds entry makes true.
        success_calls = [c for c in mock_logger.info.call_args_list
                         if c.args[0].startswith("Commissioned ")]
        assert len(success_calls) == 1
        assert success_calls[0].args == ('Commissioned "%s" → node %s, created %d Indigo device(s).',
                                         "Office Fan", "0xABCDEF", 1)
    asyncio.run(scenario())


def test_commission_failure_removes_node_and_reports_code(mock_logger):
    async def scenario():
        matter = FakeMatter(node_id=99)

        async def failing_create(node, name, room):
            raise CommissionError("interview_failed", "could not read descriptors")

        jobs = _jobs(matter, mock_logger, create=failing_create, schedule=asyncio.ensure_future)
        code, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        final = await _await_terminal(jobs, body["jobId"])()
        assert final["status"] == "failed"
        assert final["error"]["code"] == "interview_failed"
        # best-effort cleanup removed the node from the fabric
        assert matter.removed == [99]
    asyncio.run(scenario())


# ----------------------------------------------------------------------
# #21: _fail must not remove a node another job holds
# ----------------------------------------------------------------------
def test_run_job_records_the_node_id_it_commissioned(mock_logger):
    async def scenario():
        matter = FakeMatter(node_id=0xABCDEF)
        jobs = _jobs(matter, mock_logger, schedule=asyncio.ensure_future)
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        await _await_terminal(jobs, body["jobId"])()
        assert jobs._jobs[body["jobId"]].node_id == 0xABCDEF
    asyncio.run(scenario())


def test_fail_skips_remove_node_when_another_job_holds_that_node(mock_logger):
    async def scenario():
        class RetryMatter(FakeMatter):
            def __init__(self):
                super().__init__(node_id=7)
                self.calls = 0

            async def commission_with_code(self, code, **_kwargs):
                self.calls += 1
                if self.calls == 1:
                    raise TimeoutError  # job A: commission RPC times out
                return {"node_id": 7}  # job B: commissions the SAME node id

        async def create(node, name, room):
            if name == "B":
                raise CommissionError("interview_failed", "could not read descriptors")
            return {"indigoDeviceIds": [111], "primaryDeviceId": 111, "endpointCount": 1}

        matter = RetryMatter()
        jobs = _jobs(matter, mock_logger, create=create, schedule=asyncio.ensure_future)

        # Job A: times out, then a late node_added reconciles it onto node 7 —
        # it now holds that node (job.node_id == 7, status success).
        _, body_a = jobs.create_job({"setupCode": "12345678901", "suggestedName": "A"})
        await _await_terminal(jobs, body_a["jobId"])()
        assert jobs.reconcile_node_added({"node_id": 7}) == body_a["jobId"]
        final_a = await _await_terminal(jobs, body_a["jobId"])()
        assert final_a["status"] == "success"

        # Job B: commissions node 7 too and fails a later step. _fail must not
        # tear down the node job A just claimed.
        mock_logger.warning.reset_mock()
        _, body_b = jobs.create_job({"setupCode": "98765432109", "suggestedName": "B"})
        final_b = await _await_terminal(jobs, body_b["jobId"])()
        assert final_b["status"] == "failed"

        assert matter.removed == []
        mock_logger.warning.assert_called()
        logged = str(mock_logger.warning.call_args)
        assert body_a["jobId"] in logged and body_b["jobId"] in logged and "0x7" in logged
    asyncio.run(scenario())


def test_fail_still_removes_a_node_no_other_job_holds(mock_logger):
    async def scenario():
        async def failing_create(node, name, room):
            raise CommissionError("interview_failed", "could not read descriptors")

        matter = FakeMatter(node_id=7)
        jobs = _jobs(matter, mock_logger, create=failing_create, schedule=asyncio.ensure_future)
        # A holder job, unrelated to this run, holding a DIFFERENT node.
        holder = commission_jobs.Job(
            job_id="holder", setup_code="00000000000", suggested_name="Holder",
            suggested_room=None, status=commission_jobs.SUCCESS, node_id=8,
        )
        jobs._jobs[holder.job_id] = holder

        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        final = await _await_terminal(jobs, body["jobId"])()
        assert final["status"] == "failed"
        assert matter.removed == [7]
    asyncio.run(scenario())


def test_fail_ignores_a_holder_that_has_itself_failed(mock_logger):
    async def scenario():
        async def failing_create(node, name, room):
            raise CommissionError("interview_failed", "could not read descriptors")

        matter = FakeMatter(node_id=7)
        jobs = _jobs(matter, mock_logger, create=failing_create, schedule=asyncio.ensure_future)
        # A holder job that claimed node 7 but has itself since failed — its
        # claim no longer counts, so removal proceeds normally.
        holder = commission_jobs.Job(
            job_id="holder", setup_code="00000000000", suggested_name="Holder",
            suggested_room=None, status=commission_jobs.FAILED, node_id=7,
        )
        jobs._jobs[holder.job_id] = holder

        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        final = await _await_terminal(jobs, body["jobId"])()
        assert final["status"] == "failed"
        assert matter.removed == [7]
    asyncio.run(scenario())


def test_create_job_schedule_failure_returns_503_and_frees_code(mock_logger):
    # loop down → schedule raises; must 503 and NOT strand a pending job that
    # would lock the setup code out of all future commissions.
    def boom(coro):
        raise RuntimeError("asyncio runtime is not running")

    jobs = _jobs(FakeMatter(), mock_logger, schedule=boom)
    code, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "Plug"})
    assert code == 503 and body["error"] == "matter_server_unreachable"
    # a retry is treated as new (503 again), not 409 duplicate
    code2, _ = jobs.create_job({"setupCode": "12345678901", "suggestedName": "Plug"})
    assert code2 == 503


def test_create_job_rejected_503_when_matter_server_disconnected(mock_logger):
    # WS to matter-server down → fail fast with the contract envelope, do NOT
    # accept a job that can only die with a generic internal_error.
    jobs = _jobs(FakeMatter(connected=False), mock_logger)
    code, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "Plug"})
    assert code == 503
    assert body["error"] == "matter_server_unreachable"
    assert body["message"]  # actionable, non-empty
    # #226: the accept narrative lives after the 202 return — it must never
    # fire on a path that doesn't reach it (pins the ordering against a
    # refactor that hoists it above the early returns).
    mock_logger.info.assert_not_called()


def test_cancelled_worker_fails_job_and_frees_setup_code(mock_logger):
    # Plugin shutdown cancels the worker mid-commission: the job must land in
    # FAILED (terminal → reapable) and free the setupCode for a retry, while the
    # task itself still cancels.
    async def scenario():
        started = asyncio.Event()

        class HangingMatter(FakeMatter):
            async def commission_with_code(self, code, **_kwargs):
                started.set()
                await asyncio.Event().wait()  # blocks forever until cancelled

        tasks: list[asyncio.Task] = []

        def schedule(coro):
            task = asyncio.ensure_future(coro)
            tasks.append(task)
            return task

        jobs = _jobs(HangingMatter(), mock_logger, schedule=schedule)
        code, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "Plug"})
        assert code == 202
        await asyncio.wait_for(started.wait(), timeout=1)

        _, mid = jobs.get_job(body["jobId"])
        assert mid["status"] == "commissioning"

        tasks[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await tasks[0]  # the task really cancelled (CancelledError re-raised)

        _, final = jobs.get_job(body["jobId"])
        assert final["status"] == "failed"
        assert final["error"]["code"] == "internal_error"
        assert "cancelled" in final["error"]["message"]
        job = jobs._jobs[body["jobId"]]
        assert job.terminal_at is not None  # reapable

        # the setup code is freed: a retry is a NEW job, not a 409 duplicate
        code2, body2 = jobs.create_job({"setupCode": "12345678901", "suggestedName": "Plug"})
        assert code2 == 202 and body2["jobId"] != body["jobId"]
        tasks[1].cancel()
    asyncio.run(scenario())


def test_protocol_error_maps_to_commissioning_failed(mock_logger):
    from protocol import ProtocolError

    async def scenario():
        class PEMatter(FakeMatter):
            async def commission_with_code(self, code, **_kwargs):
                raise ProtocolError(50, "PASE failed")

        jobs = _jobs(PEMatter(), mock_logger, schedule=asyncio.ensure_future)
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        final = await _await_terminal(jobs, body["jobId"])()
        assert final["status"] == "failed"
        assert final["error"]["code"] == "commissioning_failed"
        assert final["error"]["matterErrorCode"] == 50
    asyncio.run(scenario())


def test_missing_node_id_maps_to_commissioning_failed(mock_logger):
    async def scenario():
        class NoIdMatter(FakeMatter):
            async def commission_with_code(self, code, **_kwargs):
                return {}  # server returned no node_id (PASE/CASE failure)

        jobs = _jobs(NoIdMatter(), mock_logger, schedule=asyncio.ensure_future)
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        final = await _await_terminal(jobs, body["jobId"])()
        assert final["status"] == "failed"
        assert final["error"]["code"] == "commissioning_failed"
    asyncio.run(scenario())


# ----------------------------------------------------------------------
# #227: _fail() must log the failure — a manual commission that dies via
# ProtocolError or CommissionError used to reach FAILED with zero log output
# (job.error was stored for a poller that does not exist on the menu path).
# ----------------------------------------------------------------------
def test_protocol_error_failure_is_logged_named_by_suggested_name(mock_logger):
    from protocol import ProtocolError

    async def scenario():
        class PEMatter(FakeMatter):
            async def commission_with_code(self, code, **_kwargs):
                raise ProtocolError(50, "PASE failed")

        jobs = _jobs(PEMatter(), mock_logger, schedule=asyncio.ensure_future)
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "Kitchen Plug"})
        final = await _await_terminal(jobs, body["jobId"])()
        assert final["status"] == "failed"
        mock_logger.error.assert_called()
        logged = str(mock_logger.error.call_args)
        assert "Kitchen Plug" in logged
        assert "PASE failed" in logged
        assert "50" in logged  # matter error code
        assert body["jobId"] in logged
    asyncio.run(scenario())


def test_commission_error_failure_is_logged_named_by_suggested_name(mock_logger):
    async def scenario():
        async def failing_create(node, name, room):
            raise CommissionError("interview_failed", "could not read descriptors")

        matter = FakeMatter(node_id=99)
        jobs = _jobs(matter, mock_logger, create=failing_create, schedule=asyncio.ensure_future)
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "Office Fan"})
        final = await _await_terminal(jobs, body["jobId"])()
        assert final["status"] == "failed"
        mock_logger.error.assert_called()
        logged = str(mock_logger.error.call_args)
        assert "Office Fan" in logged
        assert "could not read descriptors" in logged
        assert body["jobId"] in logged
        # no matter_error_code was raised — the suffix must stay absent, not
        # render as "(matter error None)"
        assert "matter error" not in logged
    asyncio.run(scenario())


def test_generic_exception_maps_to_internal_error(mock_logger):
    async def scenario():
        class BoomMatter(FakeMatter):
            async def commission_with_code(self, code, **_kwargs):
                raise RuntimeError("kaboom")

        jobs = _jobs(BoomMatter(), mock_logger, schedule=asyncio.ensure_future)
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        final = await _await_terminal(jobs, body["jobId"])()
        assert final["status"] == "failed"
        assert final["error"]["code"] == "internal_error"
    asyncio.run(scenario())


def test_exc_message_falls_back_to_type_name():
    # str(exc) is "" for bare exceptions — the payload must never be blank (#17)
    assert _exc_message(RuntimeError("kaboom")) == "kaboom"
    assert _exc_message(TimeoutError()) == "TimeoutError"
    assert _exc_message(ValueError("   ")) == "ValueError"


def test_bare_exception_failure_has_nonempty_message(mock_logger):
    async def scenario():
        class BareBoomMatter(FakeMatter):
            async def commission_with_code(self, code, **_kwargs):
                raise ValueError  # str() == "" — same class of bug as #17

        jobs = _jobs(BareBoomMatter(), mock_logger, schedule=asyncio.ensure_future)
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        final = await _await_terminal(jobs, body["jobId"])()
        assert final["status"] == "failed"
        assert final["error"]["code"] == "internal_error"
        assert final["error"]["message"] == "ValueError"
    asyncio.run(scenario())


def test_recommission_allowed_after_terminal(mock_logger):
    async def scenario():
        jobs = _jobs(FakeMatter(node_id=0x1), mock_logger, schedule=asyncio.ensure_future)
        _, body1 = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        await _await_terminal(jobs, body1["jobId"])()
        # same code after a terminal job is a NEW job, not a 409 duplicate
        code2, body2 = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        assert code2 == 202 and body2["jobId"] != body1["jobId"]
    asyncio.run(scenario())


class TimeoutMatter(FakeMatter):
    async def commission_with_code(self, code, **_kwargs):
        raise TimeoutError  # asyncio.wait_for expiring (str() == "")


def test_commission_timeout_maps_to_commissioning_timeout(mock_logger):
    # The single most likely real-world failure (observed live: 60s timeout vs
    # ~124s actual commission) must NOT report internal_error/"" (#17), and must
    # NOT remove the node — matter-server may still be joining it (#16).
    async def scenario():
        matter = TimeoutMatter()
        jobs = _jobs(matter, mock_logger, schedule=asyncio.ensure_future)
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "Hall Lamp"})
        final = await _await_terminal(jobs, body["jobId"])()
        assert final["status"] == "failed"
        assert final["error"]["code"] == "commissioning_timeout"
        assert "may still join" in final["error"]["message"]
        assert "300" in final["error"]["message"]  # names the actual deadline
        assert matter.removed == []  # never tear down an in-flight join
        # #226: the causes hint is in TIMEOUT_MESSAGE itself, so it reaches
        # both the API error payload and the log line.
        assert "share code" in final["error"]["message"]
        assert "IP-reachable" in final["error"]["message"]
        # the timeout is logged so the event log holds evidence even after
        # Domio stops polling the job — #226: led by the suggested name, not
        # jobId alone.
        mock_logger.warning.assert_called()
        logged = str(mock_logger.warning.call_args)
        assert "Hall Lamp" in logged
        assert body["jobId"] in logged and "may still join" in logged
        assert "share code" in logged and "IP-reachable" in logged
    asyncio.run(scenario())


def test_get_node_timeout_after_commission_is_internal_error(mock_logger):
    # Commissioning SUCCEEDED but the follow-up get_node (10s) timed out: this
    # must NOT be labeled commissioning_timeout ("may still join" is wrong — it
    # already joined, and reconcile can't repair a job that wasn't terminal when
    # node_added fired). The node stays on the fabric: no remove_node.
    async def scenario():
        class SlowDescriptorMatter(FakeMatter):
            async def get_node(self, node_id):
                raise TimeoutError  # the short descriptor-read deadline expired

        matter = SlowDescriptorMatter(node_id=0xAB)
        jobs = _jobs(matter, mock_logger, schedule=asyncio.ensure_future)
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "Hall Lamp"})
        final = await _await_terminal(jobs, body["jobId"])()
        assert final["status"] == "failed"
        assert final["error"]["code"] == "internal_error"
        assert "descriptors" in final["error"]["message"]
        assert "0xAB" in final["error"]["message"]
        assert "commissioning succeeded" in final["error"]["message"]
        assert matter.removed == []  # the node joined; don't tear it down
        # #226: this timeout branch is also led by the suggested name.
        mock_logger.error.assert_called()
        logged = str(mock_logger.error.call_args)
        assert "Hall Lamp" in logged and body["jobId"] in logged
    asyncio.run(scenario())


# ----------------------------------------------------------------------
# Late-join reconcile (#16): node_added after a commissioning_timeout
# ----------------------------------------------------------------------
def test_late_node_added_reconciles_timed_out_job(mock_logger):
    async def scenario():
        calls: list = []

        async def recording_create(node, name, room):
            calls.append((node, name, room))
            return {"indigoDeviceIds": [222], "primaryDeviceId": 222, "endpointCount": 1}

        jobs = _jobs(TimeoutMatter(), mock_logger, create=recording_create,
                     schedule=asyncio.ensure_future)
        _, body = jobs.create_job({"setupCode": "12345678901",
                                   "suggestedName": "Hall Lamp", "suggestedRoom": "Hallway"})
        final = await _await_terminal(jobs, body["jobId"])()
        assert final["error"]["code"] == "commissioning_timeout"

        raw_node = {"node_id": 0xAB, "attributes": {}}
        claimed = jobs.reconcile_node_added(raw_node)
        assert claimed == body["jobId"]

        final = await _await_terminal(jobs, body["jobId"])()
        assert final["status"] == "success"
        assert final["progress"] == 1.0
        assert "error" not in final
        assert final["result"]["nodeId"] == "0xAB"
        assert final["result"]["primaryDeviceId"] == 222
        # the user's choices were applied to the late-created devices
        assert calls == [(raw_node, "Hall Lamp", "Hallway")]
        # reconciled job is terminal again → reapable, and won't double-claim
        assert jobs.reconcile_node_added(raw_node) is None
        # #226: the reconcile-site SUCCESS narrative — one INFO line, not two
        # (the old separate "reconciled" line was folded into it).
        success_calls = [c for c in mock_logger.info.call_args_list
                         if c.args[0].startswith("Commissioned ")]
        assert len(success_calls) == 1
        name, node, count = success_calls[0].args[1:]
        assert (name, node, count) == ("Hall Lamp", "0xAB", 1)
    asyncio.run(scenario())


def test_reconcile_ignores_timeouts_outside_window(mock_logger):
    async def scenario():
        clock = {"t": datetime(2026, 6, 10, 12, 0, tzinfo=timezone.utc)}
        jobs = _jobs(TimeoutMatter(), mock_logger,
                     schedule=asyncio.ensure_future, clock=lambda: clock["t"])
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        await _await_terminal(jobs, body["jobId"])()
        # node arrives 6 minutes later — outside the bounded reconcile window
        clock["t"] += timedelta(minutes=6)
        mock_logger.warning.reset_mock()
        assert jobs.reconcile_node_added({"node_id": 1}) is None
        _, final = jobs.get_job(body["jobId"])
        assert final["status"] == "failed"  # untouched
        # …but no longer silent: the log names the job, the node, and that the
        # user's suggestedName/suggestedRoom were not applied
        mock_logger.warning.assert_called_once()
        logged = str(mock_logger.warning.call_args)
        assert body["jobId"] in logged and "0x1" in logged and "not applied" in logged
    asyncio.run(scenario())


def test_reconcile_ignores_non_timeout_failures(mock_logger):
    async def scenario():
        class PEMatter(FakeMatter):
            async def commission_with_code(self, code, **_kwargs):
                from protocol import ProtocolError
                raise ProtocolError(50, "PASE failed")

        jobs = _jobs(PEMatter(), mock_logger, schedule=asyncio.ensure_future)
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        await _await_terminal(jobs, body["jobId"])()
        # a genuine commissioning failure is final — node_added must not flip it
        assert jobs.reconcile_node_added({"node_id": 1}) is None
    asyncio.run(scenario())


def test_reconcile_claims_the_newest_retry_of_the_same_setup_code(mock_logger):
    async def scenario():
        clock = {"t": datetime(2026, 6, 10, 12, 0, tzinfo=timezone.utc)}
        jobs = _jobs(TimeoutMatter(), mock_logger,
                     schedule=asyncio.ensure_future, clock=lambda: clock["t"])
        _, body1 = jobs.create_job({"setupCode": "12345678901", "suggestedName": "A"})
        await _await_terminal(jobs, body1["jobId"])()
        clock["t"] += timedelta(minutes=2)
        # a retry of the SAME setup code — create_job treats it as new because
        # the prior job is already terminal, not a 409 duplicate
        _, body2 = jobs.create_job({"setupCode": "12345678901", "suggestedName": "A"})
        await _await_terminal(jobs, body2["jobId"])()

        assert jobs.reconcile_node_added({"node_id": 7}) == body2["jobId"]
        await _await_terminal(jobs, body2["jobId"])()
        _, old = jobs.get_job(body1["jobId"])
        assert old["status"] == "failed"  # older retry left alone
    asyncio.run(scenario())


def test_reconcile_refuses_two_devices_in_window(mock_logger):
    async def scenario():
        clock = {"t": datetime(2026, 6, 10, 12, 0, tzinfo=timezone.utc)}
        jobs = _jobs(TimeoutMatter(), mock_logger,
                     schedule=asyncio.ensure_future, clock=lambda: clock["t"])
        _, body1 = jobs.create_job({"setupCode": "12345678901", "suggestedName": "A"})
        await _await_terminal(jobs, body1["jobId"])()
        clock["t"] += timedelta(minutes=2)
        _, body2 = jobs.create_job({"setupCode": "98765432109", "suggestedName": "B"})
        await _await_terminal(jobs, body2["jobId"])()

        mock_logger.warning.reset_mock()
        # two DIFFERENT setup codes are both waiting — the event names neither,
        # so nothing is claimed
        assert jobs.reconcile_node_added({"node_id": 7}) is None

        _, final1 = jobs.get_job(body1["jobId"])
        _, final2 = jobs.get_job(body2["jobId"])
        assert final1["status"] == "failed" and final1["error"]["code"] == "commissioning_timeout"
        assert final2["status"] == "failed" and final2["error"]["code"] == "commissioning_timeout"

        mock_logger.warning.assert_called_once()
        logged = str(mock_logger.warning.call_args)
        assert body1["jobId"] in logged and body2["jobId"] in logged
    asyncio.run(scenario())


def test_reconcile_prefers_the_job_whose_node_id_matches(mock_logger):
    async def scenario():
        clock = {"t": datetime(2026, 6, 10, 12, 0, tzinfo=timezone.utc)}
        jobs = _jobs(TimeoutMatter(), mock_logger,
                     schedule=asyncio.ensure_future, clock=lambda: clock["t"])
        _, body1 = jobs.create_job({"setupCode": "12345678901", "suggestedName": "A"})
        await _await_terminal(jobs, body1["jobId"])()
        jobs._jobs[body1["jobId"]].node_id = 7  # matter-server already named this one

        clock["t"] += timedelta(minutes=2)
        _, body2 = jobs.create_job({"setupCode": "98765432109", "suggestedName": "B"})
        await _await_terminal(jobs, body2["jobId"])()  # newer, but unidentified

        # exact identity beats recency
        assert jobs.reconcile_node_added({"node_id": 7}) == body1["jobId"]
        await _await_terminal(jobs, body1["jobId"])()
        _, other = jobs.get_job(body2["jobId"])
        assert other["status"] == "failed"  # untouched
    asyncio.run(scenario())


def test_reconcile_ignores_a_node_no_waiting_job_expects(mock_logger):
    async def scenario():
        jobs = _jobs(TimeoutMatter(), mock_logger, schedule=asyncio.ensure_future)
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        await _await_terminal(jobs, body["jobId"])()
        jobs._jobs[body["jobId"]].node_id = 9  # already claimed a different node

        mock_logger.info.reset_mock()
        assert jobs.reconcile_node_added({"node_id": 7}) is None
        _, final = jobs.get_job(body["jobId"])
        assert final["status"] == "failed"  # untouched

        mock_logger.info.assert_called_once()
        logged = str(mock_logger.info.call_args)
        assert body["jobId"] in logged and "0x9" in logged
    asyncio.run(scenario())


def test_reconcile_records_the_claimed_node_id(mock_logger):
    async def scenario():
        jobs = _jobs(TimeoutMatter(), mock_logger, schedule=asyncio.ensure_future)
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        await _await_terminal(jobs, body["jobId"])()

        assert jobs.reconcile_node_added({"node_id": 7}) == body["jobId"]
        await _await_terminal(jobs, body["jobId"])()
        assert jobs._jobs[body["jobId"]].node_id == 7
    asyncio.run(scenario())


def test_reconcile_create_failure_lands_job_failed(mock_logger):
    async def scenario():
        async def failing_create(node, name, room):
            raise RuntimeError("indigo down")

        jobs = _jobs(TimeoutMatter(), mock_logger, create=failing_create,
                     schedule=asyncio.ensure_future)
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        await _await_terminal(jobs, body["jobId"])()
        assert jobs.reconcile_node_added({"node_id": 1}) == body["jobId"]
        final = await _await_terminal(jobs, body["jobId"])()
        assert final["status"] == "failed"  # terminal again, never stranded
        assert final["error"]["code"] == "internal_error"
    asyncio.run(scenario())


def test_reconcile_ignores_malformed_node(mock_logger):
    jobs = _jobs(FakeMatter(), mock_logger)
    assert jobs.reconcile_node_added({}) is None        # no node_id
    assert jobs.reconcile_node_added(None) is None      # not a dict
    # no candidate was waiting — routine restart syncs must not spam the log
    mock_logger.warning.assert_not_called()


def test_malformed_node_warns_when_timeout_candidate_waiting(mock_logger):
    # A claimable timed-out job exists and the malformed node_added was its one
    # shot at reconciling — leave evidence in the log.
    async def scenario():
        jobs = _jobs(TimeoutMatter(), mock_logger, schedule=asyncio.ensure_future)
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        await _await_terminal(jobs, body["jobId"])()
        mock_logger.warning.reset_mock()
        assert jobs.reconcile_node_added({"weird": True}) is None
        mock_logger.warning.assert_called_once()
        assert body["jobId"] in str(mock_logger.warning.call_args)
    asyncio.run(scenario())


def test_reconcile_schedule_failure_restores_timeout_state(mock_logger):
    # Loop down when the reconcile is scheduled: the restore must be atomic and
    # exact — original error payload back, terminal_at NOT re-stamped (a fresh
    # stamp would silently extend the documented reconcile window) — and logged.
    async def scenario():
        clock = {"t": datetime(2026, 6, 10, 12, 0, tzinfo=timezone.utc)}
        sched = {"fail": False}

        def schedule(coro):
            if sched["fail"]:
                raise RuntimeError("asyncio runtime is not running")
            return asyncio.ensure_future(coro)

        jobs = _jobs(TimeoutMatter(), mock_logger, schedule=schedule,
                     clock=lambda: clock["t"])
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        final = await _await_terminal(jobs, body["jobId"])()
        assert final["error"]["code"] == "commissioning_timeout"
        original_terminal_at = jobs._jobs[body["jobId"]].terminal_at

        clock["t"] += timedelta(minutes=2)  # later, but still inside the window
        sched["fail"] = True
        assert jobs.reconcile_node_added({"node_id": 1}) is None

        job = jobs._jobs[body["jobId"]]
        assert job.status == "failed"
        assert job.error == {"code": "commissioning_timeout", "message": TIMEOUT_MESSAGE}
        assert job.message == ""  # claim-time message rolled back
        assert job.terminal_at == original_terminal_at  # NOT refreshed to clock now
        assert job.node_id is None  # claim-time node_id rolled back too
        mock_logger.error.assert_called()
        assert body["jobId"] in str(mock_logger.error.call_args)

        # once the loop is back the job is still claimable — and succeeds
        sched["fail"] = False
        assert jobs.reconcile_node_added({"node_id": 1}) == body["jobId"]
        final = await _await_terminal(jobs, body["jobId"])()
        assert final["status"] == "success"
    asyncio.run(scenario())


def test_unknown_job_is_404(mock_logger):
    jobs = _jobs(FakeMatter(), mock_logger)
    code, body = jobs.get_job("nope")
    assert code == 404 and body["error"] == "job_not_found"


# ----------------------------------------------------------------------
# expectedFabricSlots (API.md §3.2): warn on low post-join fabric capacity
# ----------------------------------------------------------------------
def _node_with_fabrics(supported, commissioned, node_id=0x1):
    return {
        "node_id": node_id,
        "attributes": {
            "0/62/2": supported,      # SupportedFabrics
            "0/62/3": commissioned,   # CommissionedFabrics
        },
    }


def test_fabric_counts_reads_supported_and_commissioned():
    # commission_jobs.fabric_counts (issue #210): a named helper reused by the
    # "share with another ecosystem" menu/action, reusing this module's own
    # 0/62/2-0/62/3 fixture so it and _fabric_slots_available agree on what
    # the wire actually sends.
    assert commission_jobs.fabric_counts(_node_with_fabrics(5, 4)) == (5, 4)


def test_fabric_counts_unknown_when_attributes_absent():
    assert commission_jobs.fabric_counts({"node_id": 0x1, "attributes": {}}) == (None, None)


def test_expected_fabric_slots_warns_when_fewer_available(mock_logger):
    async def scenario():
        matter = FakeMatter(node_id=0x1, node=_node_with_fabrics(5, 4))
        jobs = _jobs(matter, mock_logger, schedule=asyncio.ensure_future)
        _, body = jobs.create_job({
            "setupCode": "12345678901", "suggestedName": "X", "expectedFabricSlots": "3",
        })
        final = await _await_terminal(jobs, body["jobId"])()
        assert final["status"] == "success"  # diagnostic only, never blocking
        mock_logger.warning.assert_called_once()
        logged = str(mock_logger.warning.call_args)
        assert body["jobId"] in logged and "fabric slot" in logged
        assert ", 1, 3)" in logged  # available=1, expected=3
    asyncio.run(scenario())


def test_expected_fabric_slots_silent_when_sufficient(mock_logger):
    async def scenario():
        matter = FakeMatter(node_id=0x1, node=_node_with_fabrics(5, 2))
        jobs = _jobs(matter, mock_logger, schedule=asyncio.ensure_future)
        _, body = jobs.create_job({
            "setupCode": "12345678901", "suggestedName": "X", "expectedFabricSlots": "3",
        })
        await _await_terminal(jobs, body["jobId"])()
        mock_logger.warning.assert_not_called()
    asyncio.run(scenario())


def test_expected_fabric_slots_silent_when_absent_from_node(mock_logger):
    async def scenario():
        # Interview snapshot has no Operational Credentials attributes at all —
        # unknown capacity must never be treated as zero / trigger a warning.
        matter = FakeMatter(node_id=0x1, node={"node_id": 0x1, "attributes": {}})
        jobs = _jobs(matter, mock_logger, schedule=asyncio.ensure_future)
        _, body = jobs.create_job({
            "setupCode": "12345678901", "suggestedName": "X", "expectedFabricSlots": "3",
        })
        await _await_terminal(jobs, body["jobId"])()
        mock_logger.warning.assert_not_called()
    asyncio.run(scenario())


def test_expected_fabric_slots_silent_when_not_requested(mock_logger):
    async def scenario():
        # Low capacity, but Domio didn't send the hint — no warning.
        matter = FakeMatter(node_id=0x1, node=_node_with_fabrics(5, 5))
        jobs = _jobs(matter, mock_logger, schedule=asyncio.ensure_future)
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        await _await_terminal(jobs, body["jobId"])()
        mock_logger.warning.assert_not_called()
    asyncio.run(scenario())


def test_terminal_jobs_are_reaped_after_retention(mock_logger):
    async def scenario():
        clock = {"t": datetime(2026, 6, 8, 12, 0, tzinfo=timezone.utc)}
        jobs = _jobs(FakeMatter(), mock_logger,
                     schedule=asyncio.ensure_future, clock=lambda: clock["t"])
        code, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        await _await_terminal(jobs, body["jobId"])()
        # still present immediately after success
        assert jobs.get_job(body["jobId"])[0] == 200
        # advance past 15-minute retention → reaped
        clock["t"] = clock["t"] + timedelta(minutes=16)
        assert jobs.get_job(body["jobId"])[0] == 404
    asyncio.run(scenario())


# ----------------------------------------------------------------------
# Late RPC response (#23): matter-server answers commission_with_code after
# the plugin already gave up waiting on it
# ----------------------------------------------------------------------
def test_run_job_passes_a_commission_request_context(mock_logger):
    # The wiring _log_unmatched needs to name the job in an un-awaited error,
    # and note_late_response needs to find it again.
    async def scenario():
        seen = {}

        class RecordingMatter(FakeMatter):
            async def commission_with_code(self, code, **kwargs):
                seen.update(kwargs)
                return await super().commission_with_code(code, **kwargs)

        jobs = _jobs(RecordingMatter(node_id=0x1), mock_logger, schedule=asyncio.ensure_future)
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        await _await_terminal(jobs, body["jobId"])()

        context = seen.get("context")
        assert isinstance(context, CommissionRequest)
        assert context.job_id == body["jobId"]
        assert str(context) == f"commission job {body['jobId']}"
    asyncio.run(scenario())


def test_late_commission_error_converts_a_timed_out_job_to_commissioning_failed(mock_logger):
    async def scenario():
        jobs = _jobs(TimeoutMatter(), mock_logger, schedule=asyncio.ensure_future)
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        final = await _await_terminal(jobs, body["jobId"])()
        assert final["error"]["code"] == "commissioning_timeout"
        original_terminal_at = jobs._jobs[body["jobId"]].terminal_at

        late = LateResponse(message_id="mid-1", context=CommissionRequest(body["jobId"]),
                            error=(50, "PASE failed"), result=None)
        claimed = jobs.note_late_response(late)
        assert claimed == body["jobId"]

        _, final2 = jobs.get_job(body["jobId"])
        assert final2["status"] == "failed"
        assert final2["error"]["code"] == "commissioning_failed"
        assert "PASE failed" in final2["error"]["message"]
        assert final2["error"]["matterErrorCode"] == 50
        # terminal_at is NOT re-stamped — the job has been terminal since the
        # original timeout, only WHY it failed is being corrected
        assert jobs._jobs[body["jobId"]].terminal_at == original_terminal_at

        mock_logger.warning.assert_called()
        logged = str(mock_logger.warning.call_args)
        assert body["jobId"] in logged
    asyncio.run(scenario())


def test_late_converted_job_is_no_longer_a_reconcile_candidate(mock_logger):
    # Once the error is corrected to commissioning_failed, a later node_added
    # for the same node must not flip it back to success — that candidacy was
    # keyed on the (now-superseded) commissioning_timeout code.
    async def scenario():
        jobs = _jobs(TimeoutMatter(), mock_logger, schedule=asyncio.ensure_future)
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        await _await_terminal(jobs, body["jobId"])()

        late = LateResponse(None, CommissionRequest(body["jobId"]), (50, "boom"), None)
        jobs.note_late_response(late)

        assert jobs.reconcile_node_added({"node_id": 7}) is None
        _, final = jobs.get_job(body["jobId"])
        assert final["status"] == "failed"
        assert final["error"]["code"] == "commissioning_failed"  # untouched by reconcile
    asyncio.run(scenario())


def test_late_commission_error_does_not_unwind_a_success(mock_logger):
    async def scenario():
        matter = FakeMatter(node_id=0xAB)
        jobs = _jobs(matter, mock_logger, schedule=asyncio.ensure_future)
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        final = await _await_terminal(jobs, body["jobId"])()
        assert final["status"] == "success"

        mock_logger.warning.reset_mock()
        late = LateResponse(None, CommissionRequest(body["jobId"]), (50, "boom"), None)
        claimed = jobs.note_late_response(late)
        assert claimed == body["jobId"]

        _, final2 = jobs.get_job(body["jobId"])
        assert final2 == final  # completely untouched
        mock_logger.warning.assert_not_called()
        mock_logger.info.assert_called()
        assert body["jobId"] in str(mock_logger.info.call_args)
    asyncio.run(scenario())


def test_late_success_records_node_id_which_the_22_matcher_then_uses(mock_logger):
    # A late SUCCESS never revives a FAILED job by itself (reconcile_node_added,
    # driven by node_added, does that) — but the node id it records is exactly
    # what _claimable_locked's exact-identity branch looks for, so an older job
    # identified this way is claimed over a newer, still-unidentified one.
    async def scenario():
        clock = {"t": datetime(2026, 6, 10, 12, 0, tzinfo=timezone.utc)}
        jobs = _jobs(TimeoutMatter(), mock_logger,
                     schedule=asyncio.ensure_future, clock=lambda: clock["t"])
        _, body1 = jobs.create_job({"setupCode": "12345678901", "suggestedName": "A"})
        final1 = await _await_terminal(jobs, body1["jobId"])()
        assert final1["error"]["code"] == "commissioning_timeout"

        late = LateResponse(None, CommissionRequest(body1["jobId"]), None, {"node_id": 7})
        claimed = jobs.note_late_response(late)
        assert claimed == body1["jobId"]
        assert jobs._jobs[body1["jobId"]].node_id == 7
        assert jobs._jobs[body1["jobId"]].status == "failed"  # status untouched

        clock["t"] += timedelta(minutes=2)
        _, body2 = jobs.create_job({"setupCode": "98765432109", "suggestedName": "B"})
        await _await_terminal(jobs, body2["jobId"])()  # newer, but unidentified

        # exact identity (set via the late success) beats recency
        assert jobs.reconcile_node_added({"node_id": 7}) == body1["jobId"]
        await _await_terminal(jobs, body1["jobId"])()
        _, other = jobs.get_job(body2["jobId"])
        assert other["status"] == "failed"  # untouched
    asyncio.run(scenario())


def test_late_response_for_a_reaped_job_is_ignored(mock_logger):
    async def scenario():
        clock = {"t": datetime(2026, 6, 8, 12, 0, tzinfo=timezone.utc)}
        jobs = _jobs(FakeMatter(), mock_logger,
                     schedule=asyncio.ensure_future, clock=lambda: clock["t"])
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        await _await_terminal(jobs, body["jobId"])()
        clock["t"] = clock["t"] + timedelta(minutes=16)
        assert jobs.get_job(body["jobId"])[0] == 404  # reaps it

        late = LateResponse(None, CommissionRequest(body["jobId"]), (1, "x"), None)
        assert jobs.note_late_response(late) is None
        mock_logger.debug.assert_called()
        assert body["jobId"] in str(mock_logger.debug.call_args)
    asyncio.run(scenario())


def test_late_response_with_non_commission_context_is_ignored(mock_logger):
    jobs = _jobs(FakeMatter(), mock_logger)
    late = LateResponse(None, "some other request's context string", None, {"node_id": 1})
    assert jobs.note_late_response(late) is None
    mock_logger.debug.assert_not_called()
    mock_logger.info.assert_not_called()
    mock_logger.warning.assert_not_called()


# ----------------------------------------------------------------------
# Reconcile-window expiry (#24): the RECONCILE_WINDOW watchdog scheduled by
# a bare commissioning_timeout
# ----------------------------------------------------------------------
async def _pump(n: int = 5) -> None:
    """Give the loop enough turns to run a fire-and-forget expiry task to
    completion when its ``sleep`` returns immediately."""
    for _ in range(n):
        await asyncio.sleep(0)


def test_the_reconcile_window_expiry_is_logged_once(mock_logger):
    async def scenario():
        naps: list = []

        async def fake_sleep(seconds):
            naps.append(seconds)

        jobs = _jobs(TimeoutMatter(), mock_logger, schedule=asyncio.ensure_future,
                     sleep=fake_sleep)
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        await _await_terminal(jobs, body["jobId"])()
        await _pump()

        # 300.0 = RECONCILE_WINDOW.total_seconds() reaching the wait — asserted
        # against the literal, not the constant, so a mutated constant is caught.
        assert naps == [300.0]
        mock_logger.warning.assert_called()
        logged = str(mock_logger.warning.call_args)
        assert body["jobId"] in logged and "never joined" in logged
        assert jobs._expiry_tasks == set()  # C7: self-cleans, nothing dangling
    asyncio.run(scenario())


def test_expiry_is_silent_when_the_job_reconciled_in_time(mock_logger):
    async def scenario():
        release = asyncio.Event()

        async def fake_sleep(seconds):
            await release.wait()

        jobs = _jobs(TimeoutMatter(), mock_logger, schedule=asyncio.ensure_future,
                     sleep=fake_sleep)
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        await _await_terminal(jobs, body["jobId"])()

        # node joins late; reconcile claims the job before the window closes
        assert jobs.reconcile_node_added({"node_id": 0xAB}) == body["jobId"]
        await _await_terminal(jobs, body["jobId"])()

        mock_logger.warning.reset_mock()
        release.set()
        await _pump()

        mock_logger.warning.assert_not_called()
    asyncio.run(scenario())


def test_expiry_is_silent_when_a_late_failure_re_coded_the_job(mock_logger):
    async def scenario():
        release = asyncio.Event()

        async def fake_sleep(seconds):
            await release.wait()

        jobs = _jobs(TimeoutMatter(), mock_logger, schedule=asyncio.ensure_future,
                     sleep=fake_sleep)
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        await _await_terminal(jobs, body["jobId"])()

        # #23's late error converts commissioning_timeout -> commissioning_failed
        # before the window closes
        late = LateResponse(None, CommissionRequest(body["jobId"]), (50, "boom"), None)
        jobs.note_late_response(late)

        mock_logger.warning.reset_mock()
        release.set()
        await _pump()

        mock_logger.warning.assert_not_called()
    asyncio.run(scenario())


def test_expiry_removes_an_orphaned_node_learned_from_a_late_response(mock_logger):
    async def scenario():
        release = asyncio.Event()

        async def fake_sleep(seconds):
            await release.wait()

        matter = TimeoutMatter()
        jobs = _jobs(matter, mock_logger, schedule=asyncio.ensure_future,
                     sleep=fake_sleep, knows_node=lambda node_id: False)
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        await _await_terminal(jobs, body["jobId"])()

        late = LateResponse(None, CommissionRequest(body["jobId"]), None, {"node_id": 7})
        jobs.note_late_response(late)
        release.set()
        await _pump()

        assert matter.removed == [7]
        mock_logger.warning.assert_called()
        logged = str(mock_logger.warning.call_args)
        assert body["jobId"] in logged and "removed orphaned node" in logged
    asyncio.run(scenario())


def test_expiry_leaves_a_node_indigo_already_adopted(mock_logger):
    async def scenario():
        release = asyncio.Event()

        async def fake_sleep(seconds):
            await release.wait()

        matter = TimeoutMatter()
        jobs = _jobs(matter, mock_logger, schedule=asyncio.ensure_future,
                     sleep=fake_sleep, knows_node=lambda node_id: True)
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        await _await_terminal(jobs, body["jobId"])()

        late = LateResponse(None, CommissionRequest(body["jobId"]), None, {"node_id": 7})
        jobs.note_late_response(late)
        release.set()
        await _pump()

        assert matter.removed == []
        mock_logger.info.assert_called()
        logged = str(mock_logger.info.call_args)
        assert body["jobId"] in logged and "already tracked by Indigo" in logged
    asyncio.run(scenario())


def test_expiry_leaves_a_node_another_job_holds(mock_logger):
    async def scenario():
        release = asyncio.Event()

        async def fake_sleep(seconds):
            await release.wait()

        matter = TimeoutMatter()
        jobs = _jobs(matter, mock_logger, schedule=asyncio.ensure_future, sleep=fake_sleep)
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        await _await_terminal(jobs, body["jobId"])()

        late = LateResponse(None, CommissionRequest(body["jobId"]), None, {"node_id": 7})
        jobs.note_late_response(late)

        holder = commission_jobs.Job(
            job_id="holder", setup_code="00000000000", suggested_name="Holder",
            suggested_room=None, status=commission_jobs.SUCCESS, node_id=7,
        )
        jobs._jobs[holder.job_id] = holder

        release.set()
        await _pump()

        assert matter.removed == []
    asyncio.run(scenario())


def test_expiry_does_nothing_without_a_node_id(mock_logger):
    async def scenario():
        matter = TimeoutMatter()
        jobs = _jobs(matter, mock_logger, schedule=asyncio.ensure_future,
                     sleep=lambda s: asyncio.sleep(0))
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        await _await_terminal(jobs, body["jobId"])()
        await _pump()

        assert matter.removed == []
        mock_logger.warning.assert_called()
        logged = str(mock_logger.warning.call_args)
        assert body["jobId"] in logged and "never joined" in logged
    asyncio.run(scenario())


def test_a_timeout_still_lands_when_the_expiry_cannot_be_scheduled(mock_logger):
    async def scenario():
        calls = {"n": 0}

        def schedule(coro):
            calls["n"] += 1
            if calls["n"] == 2:  # the _watch_reconcile_window call
                raise RuntimeError("asyncio runtime is not running")
            return asyncio.ensure_future(coro)

        jobs = _jobs(TimeoutMatter(), mock_logger, schedule=schedule)
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        final = await _await_terminal(jobs, body["jobId"])()

        assert final["status"] == "failed"
        assert final["error"]["code"] == "commissioning_timeout"
        assert jobs._expiry_tasks == set()  # nothing left dangling
    asyncio.run(scenario())


def test_the_expiry_task_is_cancelled_cleanly_at_shutdown(mock_logger):
    async def scenario():
        started = asyncio.Event()

        async def hanging_sleep(seconds):
            started.set()
            await asyncio.Event().wait()  # blocks forever until cancelled

        tasks: list = []

        def schedule(coro):
            task = asyncio.ensure_future(coro)
            tasks.append(task)
            return task

        jobs = _jobs(TimeoutMatter(), mock_logger, schedule=schedule, sleep=hanging_sleep)
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        await _await_terminal(jobs, body["jobId"])()
        await asyncio.wait_for(started.wait(), timeout=1)

        mock_logger.warning.reset_mock()
        expiry_task = tasks[-1]
        expiry_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await expiry_task

        mock_logger.warning.assert_not_called()
        _, final = jobs.get_job(body["jobId"])
        assert final["status"] == "failed"
        assert final["error"]["code"] == "commissioning_timeout"  # unchanged
    asyncio.run(scenario())


# ----------------------------------------------------------------------
# Quartet review hardening (retro on #164-#166 / #21-#24) — A2: a TOCTOU
# window between a removal RPC in flight and a racing node_added claim.
# ----------------------------------------------------------------------
def test_removal_in_flight_blocks_reconcile_at_the_fail_site(mock_logger):
    async def scenario():
        release = asyncio.Event()
        removal_started = asyncio.Event()

        class GatedMatter(FakeMatter):
            async def remove_node(self, node_id):
                removal_started.set()
                await release.wait()
                self.removed.append(node_id)

        async def failing_create(node, name, room):
            raise CommissionError("interview_failed", "could not read descriptors")

        matter = GatedMatter(node_id=7)
        jobs = _jobs(matter, mock_logger, create=failing_create, schedule=asyncio.ensure_future)

        # A timeout candidate identified with node 7 (e.g. a prior partial
        # reconcile), still waiting inside its reconcile window, while a
        # SEPARATE job (a retry that also commissioned node 7) is about to
        # fail and remove that same node.
        candidate = commission_jobs.Job(
            job_id="candidate", setup_code="00000000000", suggested_name="A",
            suggested_room=None, status=commission_jobs.FAILED, node_id=7,
            error={"code": "commissioning_timeout", "message": "x"},
            terminal_at=datetime.now(timezone.utc),
        )
        jobs._jobs[candidate.job_id] = candidate
        # G1: a SECOND timeout candidate, inside the same reconcile window,
        # but already identified with a DIFFERENT node (99). It was never
        # eligible to claim node 7 and was never refused — it must not be
        # named alongside the real candidate.
        unrelated = commission_jobs.Job(
            job_id="unrelated", setup_code="00000000099", suggested_name="C",
            suggested_room=None, status=commission_jobs.FAILED, node_id=99,
            error={"code": "commissioning_timeout", "message": "x"},
            terminal_at=datetime.now(timezone.utc),
        )
        jobs._jobs[unrelated.job_id] = unrelated

        _, body_b = jobs.create_job({"setupCode": "12345678901", "suggestedName": "B"})
        task_b = asyncio.ensure_future(_await_terminal(jobs, body_b["jobId"])())
        await asyncio.wait_for(removal_started.wait(), timeout=1)

        # The removal RPC is in flight (node 7 is marked in self._removing)
        # — a node_added for that SAME node must not be claimed onto the
        # still-waiting candidate while it's being deleted off the fabric.
        mock_logger.warning.reset_mock()
        assert jobs.reconcile_node_added({"node_id": 7}) is None
        mock_logger.warning.assert_called_once()
        logged = str(mock_logger.warning.call_args)
        assert "removal was already in flight" in logged
        # R5: the refused claimant appears in the log line, not just "not
        # claimed" — traceable if the removal itself later fails too.
        assert candidate.job_id in logged
        # G1: the unrelated candidate (identified with a different node)
        # must NOT be named as refused.
        assert unrelated.job_id not in logged

        release.set()
        final_b = await task_b
        assert final_b["status"] == "failed"
        assert matter.removed == [7]
        assert 7 not in jobs._removing  # cleaned up once the RPC settled
    asyncio.run(scenario())


def test_removal_in_flight_blocks_reconcile_at_the_watchdog_site(mock_logger):
    # R1: production timing — by the time the #24 watchdog's own remove_node
    # RPC is in flight, that job has typically ALSO just aged out of the
    # reconcile window (no longer a _timeout_candidates_locked candidate). A
    # fake sleep that never advances the clock can't exercise that; this
    # test uses the mutable-dict clock idiom so it does.
    async def scenario():
        clock = {"t": datetime(2026, 6, 10, 12, 0, tzinfo=timezone.utc)}
        window_release = asyncio.Event()
        removal_release = asyncio.Event()
        removal_started = asyncio.Event()

        async def fake_sleep(seconds):
            await window_release.wait()

        class GatedMatter(TimeoutMatter):
            async def remove_node(self, node_id):
                removal_started.set()
                await removal_release.wait()
                self.removed.append(node_id)

        matter = GatedMatter()
        jobs = _jobs(matter, mock_logger, schedule=asyncio.ensure_future,
                     sleep=fake_sleep, knows_node=lambda n: False,
                     clock=lambda: clock["t"])
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        await _await_terminal(jobs, body["jobId"])()

        late = LateResponse(None, CommissionRequest(body["jobId"]), None, {"node_id": 7})
        jobs.note_late_response(late)

        # Advance the clock past the reconcile window while the removal RPC
        # is about to be held on removal_release: the job's terminal_at is
        # now outside _timeout_candidates_locked's cutoff, so candidates is
        # empty by the time the node_added below is handled.
        clock["t"] += commission_jobs.RECONCILE_WINDOW + timedelta(seconds=1)
        window_release.set()  # let the reconcile window close
        await asyncio.wait_for(removal_started.wait(), timeout=1)

        # The watchdog's own remove_node(7) is in flight and the job is no
        # longer a reconcile candidate — the removal-in-flight refusal must
        # still fire (not the misleading "outside the window" stale
        # warning), and the node must not be claimed.
        mock_logger.warning.reset_mock()
        assert jobs.reconcile_node_added({"node_id": 7}) is None
        mock_logger.warning.assert_called_once()
        logged = str(mock_logger.warning.call_args)
        assert "removal was already in flight" in logged
        assert "outside the" not in logged

        removal_release.set()
        await _pump()
        assert matter.removed == [7]
        assert 7 not in jobs._removing
    asyncio.run(scenario())


# ----------------------------------------------------------------------
# A3: _node_key must not silently stop matching on zero-padded strings
# ----------------------------------------------------------------------
@pytest.mark.parametrize("value,expected", [
    ("0x1234", 0x1234),
    ("0X12", 0x12),
    ("007", 7),
    ("0000000012344321", 12344321),
])
def test_node_key_parses_prefixed_and_zero_padded_strings(value, expected):
    assert commission_jobs._node_key(value) == expected


def test_node_key_leaves_unprefixed_non_numeric_string_as_str():
    assert commission_jobs._node_key("deadbeef") == "deadbeef"
    assert not commission_jobs._same_node("deadbeef", 0xDEADBEEF)


def test_node_key_falls_back_to_str_for_digit_like_non_decimal_chars():
    # "²".isdigit() is True but int("²", 10) raises ValueError — _node_key
    # must use isdecimal() so the fallback doesn't itself blow up (R6).
    assert commission_jobs._node_key("²") == "²"


def test_same_node_matches_zero_padded_string_to_int():
    assert commission_jobs._same_node("0000000012344321", 12344321)


def test_late_success_string_node_id_claims_by_exact_identity(mock_logger):
    async def scenario():
        clock = {"t": datetime(2026, 6, 10, 12, 0, tzinfo=timezone.utc)}
        jobs = _jobs(TimeoutMatter(), mock_logger,
                     schedule=asyncio.ensure_future, clock=lambda: clock["t"])
        _, body1 = jobs.create_job({"setupCode": "12345678901", "suggestedName": "A"})
        await _await_terminal(jobs, body1["jobId"])()

        # Late success names the node as a hex STRING off the wire — the
        # #21/#22 guards must still see it (A3).
        late = LateResponse(None, CommissionRequest(body1["jobId"]), None, {"node_id": "0x7"})
        jobs.note_late_response(late)
        assert jobs._jobs[body1["jobId"]].node_id == "0x7"

        clock["t"] += timedelta(minutes=2)
        _, body2 = jobs.create_job({"setupCode": "98765432109", "suggestedName": "B"})
        await _await_terminal(jobs, body2["jobId"])()  # newer, but unidentified

        # exact identity (int 7 == "0x7") beats recency
        assert jobs.reconcile_node_added({"node_id": 7}) == body1["jobId"]
    asyncio.run(scenario())


# ----------------------------------------------------------------------
# A1: the watchdog must coerce a string node id before calling knows_node
# (device_sync does an unguarded int(node_id)), and must never vanish if
# knows_node itself raises.
# ----------------------------------------------------------------------
def test_watchdog_coerces_string_node_id_before_calling_knows_node(mock_logger):
    async def scenario():
        release = asyncio.Event()
        recorded: list = []

        async def fake_sleep(seconds):
            await release.wait()

        def recording_knows_node(node_id):
            recorded.append(node_id)
            return False

        matter = TimeoutMatter()
        jobs = _jobs(matter, mock_logger, schedule=asyncio.ensure_future,
                     sleep=fake_sleep, knows_node=recording_knows_node)
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        await _await_terminal(jobs, body["jobId"])()

        late = LateResponse(None, CommissionRequest(body["jobId"]), None, {"node_id": "0x7"})
        jobs.note_late_response(late)
        release.set()
        await _pump()

        assert recorded == [7]  # coerced to int, not the raw "0x7" string
        assert matter.removed == ["0x7"]  # the RPC itself still gets the wire form
    asyncio.run(scenario())


def test_watchdog_skips_knows_node_for_uncoercible_id_but_still_removes(mock_logger):
    async def scenario():
        release = asyncio.Event()
        called: list = []

        async def fake_sleep(seconds):
            await release.wait()

        def recording_knows_node(node_id):
            called.append(node_id)
            return False

        matter = TimeoutMatter()
        jobs = _jobs(matter, mock_logger, schedule=asyncio.ensure_future,
                     sleep=fake_sleep, knows_node=recording_knows_node)
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        await _await_terminal(jobs, body["jobId"])()

        # An unprefixed, non-numeric string node id — undisambiguatable hex
        # per _node_key's documented policy, so not coercible to int.
        late = LateResponse(None, CommissionRequest(body["jobId"]), None,
                            {"node_id": "deadbeef"})
        jobs.note_late_response(late)
        release.set()
        await _pump()

        assert called == []  # knows_node never invoked with an uncoercible id
        assert matter.removed == ["deadbeef"]  # removal still attempted

        # R3: skipping the safety check is loud (WARNING, not DEBUG) …
        logged = str(mock_logger.warning.call_args_list)
        assert "deadbeef" in logged
        assert "not coercible to an integer" in logged
        # … and the success message is hedged rather than claiming the
        # unverified "it never reached Indigo".
        assert "it never reached Indigo" not in logged
        assert "Indigo tracking could not be checked for this id" in logged
    asyncio.run(scenario())


def test_watchdog_survives_knows_node_raising(mock_logger):
    async def scenario():
        release = asyncio.Event()

        def boom_knows_node(node_id):
            raise RuntimeError("device_sync exploded")

        async def fake_sleep(seconds):
            await release.wait()

        matter = TimeoutMatter()
        jobs = _jobs(matter, mock_logger, schedule=asyncio.ensure_future,
                     sleep=fake_sleep, knows_node=boom_knows_node)
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        await _await_terminal(jobs, body["jobId"])()

        late = LateResponse(None, CommissionRequest(body["jobId"]), None, {"node_id": 7})
        jobs.note_late_response(late)
        release.set()
        await _pump()

        mock_logger.exception.assert_called_once()
        assert matter.removed == []  # remove_node was never reached
        assert jobs._expiry_tasks == set()  # the watchdog still self-cleaned
    asyncio.run(scenario())


# ----------------------------------------------------------------------
# A late error must not touch a job mid-reconcile (claimed via node_added,
# not yet landed) — _note_late_error_locked's existing "doesn't apply"
# branch, pinned so it can't regress into writing job.error.
# ----------------------------------------------------------------------
def test_late_error_during_creating_devices_leaves_job_untouched(mock_logger):
    async def scenario():
        jobs = _jobs(TimeoutMatter(), mock_logger, schedule=asyncio.ensure_future)
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        await _await_terminal(jobs, body["jobId"])()

        release = asyncio.Event()

        async def gated_create(node, name, room):
            await release.wait()
            return {"indigoDeviceIds": [1], "primaryDeviceId": 1, "endpointCount": 1}

        jobs._create_devices = gated_create  # gate THIS reconcile's device creation
        assert jobs.reconcile_node_added({"node_id": 0xAB}) == body["jobId"]
        # claimed and mid-flight — the scheduled _reconcile_job coroutine
        # hasn't landed yet, so the job sits in CREATING_DEVICES.
        _, mid = jobs.get_job(body["jobId"])
        assert mid["status"] == "creating_devices"

        mock_logger.debug.reset_mock()
        late = LateResponse(None, CommissionRequest(body["jobId"]), (50, "boom"), None)
        claimed = jobs.note_late_response(late)
        assert claimed == body["jobId"]

        _, final = jobs.get_job(body["jobId"])
        assert final["status"] == "creating_devices"  # untouched
        assert "error" not in final  # job.error stays None
        mock_logger.debug.assert_called_once()
        assert body["jobId"] in str(mock_logger.debug.call_args)

        release.set()
        final2 = await _await_terminal(jobs, body["jobId"])()
        assert final2["status"] == "success"
    asyncio.run(scenario())


# ----------------------------------------------------------------------
# The watchdog's schedule() in production is AsyncRuntime.submit, returning
# a concurrent.futures.Future — every other test in this file exercises the
# asyncio.Task double (asyncio.ensure_future). Prove the real bridge works.
# ----------------------------------------------------------------------
def test_watchdog_runs_as_a_real_concurrent_futures_future(mock_logger):
    from async_runtime import AsyncRuntime

    async def scenario():
        runtime = AsyncRuntime(mock_logger)
        runtime.start(timeout=5.0)
        try:
            naps: list = []

            async def fake_sleep(seconds):
                naps.append(seconds)

            job = commission_jobs.Job(
                job_id="j1", setup_code="12345678901", suggested_name="X",
                suggested_room=None, status=commission_jobs.FAILED,
                error={"code": "commissioning_timeout", "message": TIMEOUT_MESSAGE},
                terminal_at=datetime.now(timezone.utc),
            )
            jobs = _jobs(FakeMatter(), mock_logger, schedule=runtime.submit, sleep=fake_sleep)
            jobs._jobs[job.job_id] = job

            jobs._watch_reconcile_window(job)

            for _ in range(200):  # up to ~2s, polled from the test's own loop
                if not jobs._expiry_tasks:
                    break
                await asyncio.sleep(0.01)
            assert jobs._expiry_tasks == set()  # the real Future self-cleaned
            assert naps == [300.0]
            mock_logger.warning.assert_called()
            logged = str(mock_logger.warning.call_args)
            assert "j1" in logged and "never joined" in logged
        finally:
            runtime.stop(timeout=5.0)
    asyncio.run(scenario())


# ----------------------------------------------------------------------
# A6b: _note_late_success_locked loudness — no node id, and a mismatched
# node id (the #22 mis-attribution signal).
# ----------------------------------------------------------------------
def test_late_success_with_no_node_id_is_debug_logged(mock_logger):
    jobs = _jobs(FakeMatter(), mock_logger)
    job = commission_jobs.Job(
        job_id="j1", setup_code="12345678901", suggested_name="X",
        suggested_room=None, status=commission_jobs.FAILED,
        error={"code": "commissioning_timeout", "message": "x"},
    )
    jobs._jobs[job.job_id] = job
    late = LateResponse(None, CommissionRequest(job.job_id), None, {"node_id": None})
    jobs.note_late_response(late)
    mock_logger.debug.assert_called_once()
    assert job.job_id in str(mock_logger.debug.call_args)
    assert job.node_id is None


def test_late_success_mismatched_node_id_warns_naming_both(mock_logger):
    async def scenario():
        matter = FakeMatter(node_id=0xAB)
        jobs = _jobs(matter, mock_logger, schedule=asyncio.ensure_future)
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        final = await _await_terminal(jobs, body["jobId"])()
        assert final["status"] == "success"
        assert jobs._jobs[body["jobId"]].node_id == 0xAB

        mock_logger.warning.reset_mock()
        late = LateResponse(None, CommissionRequest(body["jobId"]), None, {"node_id": 0xFF})
        jobs.note_late_response(late)

        # the original node_id wins — a late answer never overwrites it
        assert jobs._jobs[body["jobId"]].node_id == 0xAB
        mock_logger.warning.assert_called_once()
        logged = str(mock_logger.warning.call_args)
        assert "0xAB" in logged and "0xFF" in logged
    asyncio.run(scenario())


def test_late_success_matching_node_id_is_silent(mock_logger):
    async def scenario():
        matter = FakeMatter(node_id=0xAB)
        jobs = _jobs(matter, mock_logger, schedule=asyncio.ensure_future)
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        await _await_terminal(jobs, body["jobId"])()

        mock_logger.warning.reset_mock()
        mock_logger.info.reset_mock()
        late = LateResponse(None, CommissionRequest(body["jobId"]), None, {"node_id": 0xAB})
        jobs.note_late_response(late)

        mock_logger.warning.assert_not_called()
        mock_logger.info.assert_not_called()  # already-set branch stays silent
    asyncio.run(scenario())


# ----------------------------------------------------------------------
# C9: loudness pins — A4/A5/A6a/A7
# ----------------------------------------------------------------------
def test_expiry_node_id_case_message_is_distinct_from_bare_case(mock_logger):
    # A4/R2: a #23 late success named a node for this job before the window
    # closed — the announce must say a fabric entry is being checked
    # (never "never joined", the bare-case branch's text, quoted in
    # MATTER.md minus the interpolated window length and asserted unchanged
    # by the existing bare-case tests) and must NOT itself claim an outcome
    # — that's _remove_orphaned_node's own per-outcome line, logged next.
    async def scenario():
        release = asyncio.Event()

        async def fake_sleep(seconds):
            await release.wait()

        matter = TimeoutMatter()
        jobs = _jobs(matter, mock_logger, schedule=asyncio.ensure_future,
                     sleep=fake_sleep, knows_node=lambda n: False)
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        await _await_terminal(jobs, body["jobId"])()

        late = LateResponse(None, CommissionRequest(body["jobId"]), None, {"node_id": 7})
        jobs.note_late_response(late)

        mock_logger.warning.reset_mock()
        release.set()
        await _pump()

        calls = mock_logger.warning.call_args_list
        announce = str(calls[0])
        assert "never joined" not in announce
        assert "matter-server's late answer had named node" in announce
        # the outcome (removed) is a separate, later call
        assert "removed orphaned node" in str(calls[-1])
    asyncio.run(scenario())


def test_orphan_removal_failure_is_warned_loudly(mock_logger):
    async def scenario():
        release = asyncio.Event()

        async def fake_sleep(seconds):
            await release.wait()

        class FailingRemoveMatter(TimeoutMatter):
            async def remove_node(self, node_id):
                raise RuntimeError("matter-server unreachable")

        matter = FailingRemoveMatter()
        jobs = _jobs(matter, mock_logger, schedule=asyncio.ensure_future,
                     sleep=fake_sleep, knows_node=lambda n: False)
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        await _await_terminal(jobs, body["jobId"])()

        late = LateResponse(None, CommissionRequest(body["jobId"]), None, {"node_id": 7})
        jobs.note_late_response(late)
        mock_logger.warning.reset_mock()
        release.set()
        await _pump()

        mock_logger.warning.assert_called()
        logged = str(mock_logger.warning.call_args)
        assert "remains on the fabric" in logged
        assert 7 not in jobs._removing  # cleaned up despite the failure
    asyncio.run(scenario())


def test_watchdog_unarmed_when_loop_down_logs_debug(mock_logger):
    async def scenario():
        calls = {"n": 0}

        def schedule(coro):
            calls["n"] += 1
            if calls["n"] == 2:  # the _watch_reconcile_window call
                raise RuntimeError("asyncio runtime is not running")
            return asyncio.ensure_future(coro)

        jobs = _jobs(TimeoutMatter(), mock_logger, schedule=schedule)
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        final = await _await_terminal(jobs, body["jobId"])()

        assert final["status"] == "failed"
        mock_logger.debug.assert_called()
        logged = str(mock_logger.debug.call_args)
        assert body["jobId"] in logged and "not armed" in logged
    asyncio.run(scenario())


def test_fail_removal_failure_is_warned_loudly(mock_logger):
    async def scenario():
        class FailingRemoveMatter(FakeMatter):
            async def remove_node(self, node_id):
                raise RuntimeError("matter-server unreachable")

        async def failing_create(node, name, room):
            raise CommissionError("interview_failed", "could not read descriptors")

        matter = FailingRemoveMatter(node_id=7)
        jobs = _jobs(matter, mock_logger, create=failing_create, schedule=asyncio.ensure_future)
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        final = await _await_terminal(jobs, body["jobId"])()

        assert final["status"] == "failed"
        mock_logger.warning.assert_called()
        logged = str(mock_logger.warning.call_args)
        assert "remains on the fabric" in logged
        assert 7 not in jobs._removing
    asyncio.run(scenario())


# ----------------------------------------------------------------------
# A8: the malformed node_added branch must only name an UNIDENTIFIED
# candidate — one already identified with a different node never had a
# shot at this event.
# ----------------------------------------------------------------------
def test_malformed_node_warns_when_only_identified_candidates_wait(mock_logger):
    # R4: the broken event could still have been exactly the join an
    # identified candidate awaits — a malformed node_added must not be
    # consumed silently just because no candidate is unidentified.
    async def scenario():
        jobs = _jobs(TimeoutMatter(), mock_logger, schedule=asyncio.ensure_future)
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        await _await_terminal(jobs, body["jobId"])()
        jobs._jobs[body["jobId"]].node_id = 9  # already identified with a DIFFERENT node

        mock_logger.warning.reset_mock()
        assert jobs.reconcile_node_added({"weird": True}) is None
        mock_logger.warning.assert_called_once()
        logged = str(mock_logger.warning.call_args)
        assert body["jobId"] in logged
        assert "cannot be matched" in logged
    asyncio.run(scenario())


# ----------------------------------------------------------------------
# Issue #368 — a restart hint when matter-server's discovery found no device
# ----------------------------------------------------------------------
#: The error the reporter hit, verbatim (matter-server 0.6.8): ProtocolError's
#: str() is "matter-server error 1: <details>", and details is this.
_DISCOVERY_DETAILS = (
    "Commission failed: discovery of node with discriminator 13 failed: "
    "No commissionable device was discovered (matter error 1)")
_RESTART_MENU_ITEM = "Restart the Matter controller"


def _plugin_menu_names():
    """Every <Name> in MenuItems.xml — the hint must quote one of them exactly."""
    import xml.etree.ElementTree as ET
    from pathlib import Path
    xml_path = (Path(__file__).resolve().parent.parent / "indigo-matter.indigoPlugin"
                / "Contents" / "Server Plugin" / "MenuItems.xml")
    return {el.text for el in ET.parse(xml_path).getroot().iter("Name")}


def _fail_with(mock_logger, error_factory):
    async def scenario():
        class FailingMatter(FakeMatter):
            async def commission_with_code(self, code, **_kwargs):
                raise error_factory()

        jobs = _jobs(FailingMatter(), mock_logger, schedule=asyncio.ensure_future)
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "Side Gate"})
        return jobs, body, await _await_terminal(jobs, body["jobId"])()
    return asyncio.run(scenario())


def test_the_hint_names_a_menu_item_that_exists():
    assert _RESTART_MENU_ITEM in _plugin_menu_names()
    assert commission_jobs.RESTART_MENU_ITEM == _RESTART_MENU_ITEM


def test_discovery_failure_gets_the_restart_hint(mock_logger):
    from protocol import ProtocolError
    _jobs_obj, _body, final = _fail_with(mock_logger, lambda: ProtocolError(1, _DISCOVERY_DETAILS))
    message = final["error"]["message"]
    assert _DISCOVERY_DETAILS in message                       # the original text is kept
    assert f"Plugins ▸ Matter ▸ {_RESTART_MENU_ITEM}" in message
    assert "fresh pairing code" in message
    # The menu path's only output is the failure log line — the hint is in it too.
    assert _RESTART_MENU_ITEM in str(mock_logger.error.call_args)


def test_the_http_error_keeps_its_documented_shape(mock_logger):
    """API.md §3.3: error = {code, message, matterErrorCode}. The hint rides in
    the free-text `message` only; no key is added, none renamed."""
    from protocol import ProtocolError
    _jobs_obj, _body, final = _fail_with(mock_logger, lambda: ProtocolError(1, _DISCOVERY_DETAILS))
    _j2, _b2, plain = _fail_with(mock_logger, lambda: ProtocolError(1, "PASE failed"))
    assert set(final) == set(plain)      # same envelope as any other failed job
    assert final["status"] == "failed"
    assert final["error"]["code"] == "commissioning_failed"
    assert final["error"]["matterErrorCode"] == 1
    assert set(final["error"]) == {"code", "message", "matterErrorCode"}


@pytest.mark.parametrize("details", [
    "NO COMMISSIONABLE DEVICE WAS DISCOVERED",
    "no commissionable device was discovered",
    "Error: [chip] No Commissionable Device Was Discovered after 3 minutes; giving up",
])
def test_the_match_survives_case_and_surrounding_text(mock_logger, details):
    from protocol import ProtocolError
    _j, _b, final = _fail_with(mock_logger, lambda: ProtocolError(1, details))
    assert _RESTART_MENU_ITEM in final["error"]["message"]


@pytest.mark.parametrize("details", [
    "PASE failed",
    "Commission failed: Attestation verification failed",
    "discovery of node failed: device was not commissionable",
    "No device was discovered",
])
def test_other_commissioning_failures_get_no_hint(mock_logger, details):
    from protocol import ProtocolError
    _j, _b, final = _fail_with(mock_logger, lambda: ProtocolError(50, details))
    assert _RESTART_MENU_ITEM not in final["error"]["message"]
    assert "pairing code" not in final["error"]["message"]
    assert final["error"]["message"] == f"matter-server error 50: {details}"


# matter-server 1.6.1 (issue #374) sends a machine-readable `reason` on commissioning
# errors (@matter-server/ws-client models/model.ts CommissionFailureReason), and its
# matter.js can report a failed discovery in words other than the phrase above.

def test_reason_not_discovered_gets_the_hint_without_the_phrase(mock_logger):
    from protocol import ProtocolError
    details = "Commission failed: discovery of node with discriminator 3840 failed: Node not found"
    _j, _b, final = _fail_with(
        mock_logger, lambda: ProtocolError(1, details, reason="not-discovered"))
    assert details in final["error"]["message"]
    assert f"Plugins ▸ Matter ▸ {_RESTART_MENU_ITEM}" in final["error"]["message"]


@pytest.mark.parametrize("reason", ["passcode-mismatch", "invalid-payload", "attestation-rejected",
                                    "timeout", "other"])
def test_any_other_reason_gets_no_hint(mock_logger, reason):
    # "timeout" too: in 1.6.1 it covers DiscoveryIncompleteError, where a device WAS found.
    from protocol import ProtocolError
    _j, _b, final = _fail_with(mock_logger, lambda: ProtocolError(1, "Commission failed: x", reason=reason))
    assert final["error"]["code"] == "commissioning_failed"
    assert _RESTART_MENU_ITEM not in final["error"]["message"]


def test_no_reason_falls_back_to_the_phrase_as_1_2_2_needs(mock_logger):
    from protocol import ProtocolError
    _j, _b, final = _fail_with(mock_logger, lambda: ProtocolError(1, _DISCOVERY_DETAILS))
    assert _RESTART_MENU_ITEM in final["error"]["message"]


def test_a_reason_with_empty_details_does_not_end_in_a_bare_colon():
    from protocol import ProtocolError
    exc = ProtocolError(1, "", reason="not-discovered")
    assert not str(exc).rstrip().endswith(":")
    assert "not-discovered" in str(exc)


def test_a_commission_error_with_the_phrase_is_hinted_too(mock_logger):
    _j, _b, final = _fail_with(
        mock_logger, lambda: CommissionError("commissioning_failed", _DISCOVERY_DETAILS))
    assert _RESTART_MENU_ITEM in final["error"]["message"]


def test_a_late_discovery_failure_is_hinted_too(mock_logger):
    async def scenario():
        jobs = _jobs(TimeoutMatter(), mock_logger, schedule=asyncio.ensure_future)
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        await _await_terminal(jobs, body["jobId"])()
        jobs.note_late_response(LateResponse(
            message_id="mid-1", context=CommissionRequest(body["jobId"]),
            error=(1, _DISCOVERY_DETAILS), result=None))
        return jobs.get_job(body["jobId"])[1]
    final = asyncio.run(scenario())
    assert final["error"]["code"] == "commissioning_failed"
    assert _RESTART_MENU_ITEM in final["error"]["message"]
    assert set(final["error"]) == {"code", "message", "matterErrorCode"}
    # The log line carries the hinted text too, not the bare matter-server details.
    assert _RESTART_MENU_ITEM in str(mock_logger.warning.call_args)



def _fail_discovery(mock_logger, managed):
    from protocol import ProtocolError

    async def scenario():
        class FailingMatter(FakeMatter):
            async def commission_with_code(self, code, **_kwargs):
                raise ProtocolError(1, _DISCOVERY_DETAILS)

        jobs = CommissionJobs(
            FailingMatter(), _good_create, mock_logger, schedule=asyncio.ensure_future,
            managed=lambda: managed)
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "Side Gate"})
        return await _await_terminal(jobs, body["jobId"])()
    return asyncio.run(scenario())


def test_when_the_plugin_manages_matter_server_the_hint_names_the_menu_item(mock_logger):
    message = _fail_discovery(mock_logger, managed=True)["error"]["message"]
    assert _RESTART_MENU_ITEM in message


def test_when_matter_server_is_remote_the_hint_does_not_point_at_a_menu_item_that_does_nothing(
        mock_logger):
    """With LaunchAgent management off the menu item only logs a warning."""
    final = _fail_discovery(mock_logger, managed=False)
    message = final["error"]["message"]
    assert _RESTART_MENU_ITEM not in message
    assert "restart matter-server on the machine that runs it" in message
    assert "fresh pairing code" in message
    assert _DISCOVERY_DETAILS in message
    assert set(final["error"]) == {"code", "message", "matterErrorCode"}


# ----------------------------------------------------------------------
# #440: the chosen name is written once to BasicInformation.NodeLabel
# ----------------------------------------------------------------------
_ATTR_LIST_WITH_LABEL = [0, 1, 2, 3, 4, 5, 6, 7, 0xFFFB]
_ATTR_LIST_NO_LABEL = [0, 1, 2, 3, 4, 6, 7, 0xFFFB]


def _with_label_value(value):
    node = _label_node()
    node["attributes"]["0/40/5"] = value
    return node


def _label_node(attribute_list=_ATTR_LIST_WITH_LABEL, label="", with_list=True):
    """A node whose NodeLabel is empty by default (what a fresh device reports); None = absent."""
    attrs = {}
    if with_list:
        attrs["0/40/65531"] = attribute_list
    if label is not None:
        attrs["0/40/5"] = label
    return {"endpoints": {}, "attributes": attrs}


class WritingMatter(FakeMatter):
    """FakeMatter whose write() records calls; an un-stubbed write is FATAL."""

    def __init__(self, *args, answer=None, error=None, forbid=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.writes: list = []
        self._answer = [{"Path": {}, "Status": 0}] if answer is None else answer
        self._error = error
        self._forbid = forbid
        # Set BEFORE raising: _write_node_label absorbs Exception, so the raise alone
        # would only surface as a WARNING.
        self.forbidden_hit = False

    async def write(self, write, timeout=5.0):
        if self._forbid:
            self.forbidden_hit = True
            raise AssertionError(f"unexpected NodeLabel write: {write}")
        self.writes.append(write)
        if self._error is not None:
            raise self._error
        return self._answer


async def _commission_and_settle(matter, mock_logger, name="Office Fan", schedule=None):
    jobs = _jobs(matter, mock_logger, schedule=schedule or asyncio.ensure_future)
    _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": name})
    final = await _await_terminal(jobs, body["jobId"])()
    await asyncio.sleep(0.05)  # let the separately scheduled write run
    return jobs, body, final


def _infos(mock_logger):
    return [str(c) for c in mock_logger.info.call_args_list]


def test_node_label_written_after_commission(mock_logger):
    async def scenario():
        matter = WritingMatter(node_id=0xAB, node=_label_node())
        jobs, body, final = await _commission_and_settle(matter, mock_logger)
        assert final["status"] == "success"
        assert len(matter.writes) == 1
        w = matter.writes[0]
        assert (w.node_id, w.endpoint, w.cluster, w.attribute, w.value) == (0xAB, 0, 0x28, 5, "Office Fan")
        assert any("Wrote the name" in i and "Office Fan" in i for i in _infos(mock_logger))
        mock_logger.warning.assert_not_called()
        assert jobs._label_tasks == set()
    asyncio.run(scenario())


def test_node_label_written_on_late_join_reconcile(mock_logger):
    async def scenario():
        class TimeoutWriting(WritingMatter):
            async def commission_with_code(self, code, **_kwargs):
                raise TimeoutError

        matter = TimeoutWriting(node_id=7, node=_label_node())
        jobs = _jobs(matter, mock_logger, schedule=asyncio.ensure_future)
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "Late Plug"})
        timed_out = await _await_terminal(jobs, body["jobId"])()
        assert timed_out["error"]["code"] == "commissioning_timeout"
        assert not matter.writes
        assert jobs.reconcile_node_added({"node_id": 7, **_label_node()}) == body["jobId"]
        final = await _await_terminal(jobs, body["jobId"])()
        await asyncio.sleep(0.05)
        assert final["status"] == "success"
        assert [(w.node_id, w.cluster, w.attribute, w.value) for w in matter.writes] == [(7, 0x28, 5, "Late Plug")]
    asyncio.run(scenario())


def test_late_join_label_write_is_its_own_task_and_a_scheduler_fault_is_absorbed(mock_logger):
    """The reconcile path, like _run_job: the write is scheduled, never awaited inline,
    and a scheduler fault there cannot turn the recovered job back into a failure."""
    async def scenario():
        class TimeoutWriting(WritingMatter):
            async def commission_with_code(self, code, **_kwargs):
                raise TimeoutError

        for fault in (None, ValueError("scheduler bug")):
            mock_logger.reset_mock()
            scheduled = []

            def schedule(coro, fault=fault, scheduled=scheduled):
                scheduled.append(coro.__name__)
                if fault is not None and coro.__name__ == "_write_node_label":
                    raise fault
                return asyncio.ensure_future(coro)

            matter = TimeoutWriting(node_id=7, node=_label_node(), forbid=fault is not None)
            jobs = _jobs(matter, mock_logger, schedule=schedule)
            _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "Late Plug"})
            await _await_terminal(jobs, body["jobId"])()
            assert jobs.reconcile_node_added({"node_id": 7, **_label_node()}) == body["jobId"]
            final = await _await_terminal(jobs, body["jobId"])()
            await asyncio.sleep(0.05)
            assert final["status"] == "success"
            assert scheduled.count("_write_node_label") == 1
            assert not matter.forbidden_hit
            mock_logger.exception.assert_not_called()
            for task in asyncio.all_tasks() - {asyncio.current_task()}:
                task.cancel()
    asyncio.run(scenario())


@pytest.mark.parametrize("node", [
    {"endpoints": {}},                                   # no attributes at all
    _label_node(_ATTR_LIST_NO_LABEL),                    # AttributeList lacks NodeLabel
    _label_node(with_list=False, label=""),              # AttributeList unknown
    _label_node(["junk"]),                               # unreadable AttributeList
])
def test_no_write_without_positive_capability_evidence(mock_logger, node):
    async def scenario():
        matter = WritingMatter(node=node, forbid=True)
        _, _, final = await _commission_and_settle(matter, mock_logger)
        assert final["status"] == "success"
        assert not matter.writes
        mock_logger.warning.assert_not_called()
        assert not any("Wrote the name" in i for i in _infos(mock_logger))
    asyncio.run(scenario())


def test_existing_different_label_is_left_alone(mock_logger):
    async def scenario():
        matter = WritingMatter(node=_label_node(label="Kitchen Lamp"), forbid=True)
        _, _, final = await _commission_and_settle(matter, mock_logger)
        assert final["status"] == "success"
        assert any("Kitchen Lamp" in i and "left it alone" in i for i in _infos(mock_logger))
        mock_logger.warning.assert_not_called()
    asyncio.run(scenario())


def test_existing_equal_label_is_not_rewritten_or_announced(mock_logger):
    async def scenario():
        matter = WritingMatter(node=_label_node(label=" Office Fan "), forbid=True)
        _, _, final = await _commission_and_settle(matter, mock_logger)
        assert final["status"] == "success"
        assert not any("Office Fan" in i and ("Wrote" in i or "left it alone" in i) for i in _infos(mock_logger))
        mock_logger.warning.assert_not_called()
    asyncio.run(scenario())


def test_long_multibyte_name_is_truncated_on_a_code_point_boundary(mock_logger):
    async def scenario():
        # 31 ASCII bytes then a 3-byte char straddling byte 32 -> must drop it whole.
        name = "a" * 31 + "€€"
        matter = WritingMatter(node=_label_node())
        _, _, final = await _commission_and_settle(matter, mock_logger, name=name)
        assert final["status"] == "success"
        value = matter.writes[0].value
        assert value == "a" * 31
        assert len(value.encode("utf-8")) <= 32
        assert any("shortened" in i for i in _infos(mock_logger))
    asyncio.run(scenario())


def test_multibyte_name_that_fits_exactly_is_not_shortened(mock_logger):
    async def scenario():
        name = "é" * 16  # exactly 32 bytes
        matter = WritingMatter(node=_label_node())
        await _commission_and_settle(matter, mock_logger, name=name)
        assert matter.writes[0].value == name
        assert not any("shortened" in i for i in _infos(mock_logger))
    asyncio.run(scenario())


def test_failed_write_warns_and_leaves_the_job_untouched(mock_logger):
    async def scenario():
        matter = WritingMatter(node=_label_node(), error=asyncio.TimeoutError())
        jobs, body, final = await _commission_and_settle(matter, mock_logger)
        assert final["status"] == "success"
        assert final["result"]["primaryDeviceId"] == 111
        assert "not known" in str(mock_logger.warning.call_args)
        assert "error" not in final
        warned = str(mock_logger.warning.call_args)
        assert "Office Fan" in warned and "model name" in warned
    asyncio.run(scenario())


def test_write_uses_the_attribute_timeout_not_the_five_second_default(mock_logger):
    """A sleepy Thread device can take ~10 s to wake; 5 s would warn about a healthy one."""
    async def scenario():
        matter = WritingMatter(node=_label_node(label=""))
        seen = {}

        async def write(w, timeout=5.0):
            seen["timeout"] = timeout
            return [{"Path": {}, "Status": 0}]
        matter.write = write
        await _commission_and_settle(matter, mock_logger)
        assert seen["timeout"] == commission_jobs.ATTRIBUTE_TIMEOUT == 30.0
    asyncio.run(scenario())


def test_non_timeout_write_failure_says_could_not(mock_logger):
    async def scenario():
        matter = WritingMatter(node=_label_node(label=""), error=RuntimeError("socket closed"))
        _, _, final = await _commission_and_settle(matter, mock_logger)
        assert final["status"] == "success"
        warned = str(mock_logger.warning.call_args)
        assert "Could not write" in warned and "socket closed" in warned
    asyncio.run(scenario())


def test_unknown_current_label_is_not_treated_as_empty(mock_logger):
    """AttributeList lists NodeLabel but its value is not in the interview data: writing
    blind could replace a name another fabric set."""
    async def scenario():
        for node in (_label_node(label=None), _with_label_value(17), _with_label_value(None)):
            matter = WritingMatter(node=node, forbid=True)
            _, _, final = await _commission_and_settle(matter, mock_logger)
            assert final["status"] == "success"
            assert not matter.forbidden_hit
            mock_logger.warning.assert_not_called()
    asyncio.run(scenario())


def test_trailing_space_left_by_truncation_is_stripped(mock_logger):
    async def scenario():
        matter = WritingMatter(node=_label_node(label=""))
        await _commission_and_settle(matter, mock_logger, name="a" * 30 + " " + "€")
        assert matter.writes[0].value == "a" * 30
    asyncio.run(scenario())


def test_malformed_node_payload_is_warned_not_lost(mock_logger):
    async def scenario():
        matter = WritingMatter(node={"endpoints": {}, "attributes": ["not", "a", "dict"]}, forbid=True)
        _, _, final = await _commission_and_settle(matter, mock_logger)
        assert final["status"] == "success" and matter.removed == []
        assert not matter.forbidden_hit
        assert "was not written" in str(mock_logger.warning.call_args)
    asyncio.run(scenario())


def test_refused_write_warns(mock_logger):
    async def scenario():
        matter = WritingMatter(node=_label_node(), answer=[{"Path": {}, "Status": 136}])
        _, _, final = await _commission_and_settle(matter, mock_logger)
        assert final["status"] == "success"
        assert "refused" in str(mock_logger.warning.call_args)
    asyncio.run(scenario())


@pytest.mark.parametrize("answer", [[], "garbage"])
def test_unrecognised_write_answer_warns_not_known(mock_logger, answer):
    async def scenario():
        matter = WritingMatter(node=_label_node(), answer=answer)
        _, _, final = await _commission_and_settle(matter, mock_logger)
        assert final["status"] == "success"
        assert "not known" in str(mock_logger.warning.call_args)
    asyncio.run(scenario())


def test_none_write_answer_warns_not_known(mock_logger):
    async def scenario():
        matter = WritingMatter(node=_label_node())

        async def write(_w, timeout=5.0):
            return None
        matter.write = write
        _, _, final = await _commission_and_settle(matter, mock_logger)
        assert final["status"] == "success"
        assert "not known" in str(mock_logger.warning.call_args)
    asyncio.run(scenario())


def test_label_write_schedule_failure_does_not_disturb_the_success(mock_logger):
    async def scenario():
        calls = {"n": 0}

        def schedule(coro):
            calls["n"] += 1
            if calls["n"] == 2:  # the NodeLabel write; the first is the job itself
                raise RuntimeError("asyncio runtime is not running")
            return asyncio.ensure_future(coro)

        matter = WritingMatter(node=_label_node(), forbid=True)
        jobs, body, final = await _commission_and_settle(matter, mock_logger, schedule=schedule)
        assert calls["n"] == 2
        assert final["status"] == "success"
        assert jobs._label_tasks == set()
    asyncio.run(scenario())


def test_label_write_scheduler_bug_cannot_fail_the_job_or_remove_the_node(mock_logger):
    """Any scheduler failure, not only RuntimeError: an escape would reach _run_job's
    last-resort handler, which fails the job and removes the node from the fabric."""
    async def scenario():
        calls = {"n": 0}

        def schedule(coro):
            calls["n"] += 1
            if calls["n"] == 2:
                raise ValueError("scheduler bug")
            return asyncio.ensure_future(coro)

        matter = WritingMatter(node=_label_node(), forbid=True)
        _, _, final = await _commission_and_settle(matter, mock_logger, schedule=schedule)
        assert final["status"] == "success"
        assert matter.removed == []
        mock_logger.exception.assert_not_called()
    asyncio.run(scenario())


def test_label_write_runs_as_its_own_task_so_shutdown_cannot_fail_the_job(mock_logger):
    async def scenario():
        gate = asyncio.Event()
        matter = WritingMatter(node=_label_node())

        async def slow_write(_w, timeout=5.0):
            await gate.wait()

        matter.write = slow_write
        tasks: list = []

        def schedule(coro):
            task = asyncio.ensure_future(coro)
            tasks.append(task)
            return task

        jobs = _jobs(matter, mock_logger, schedule=schedule)
        _, body = jobs.create_job({"setupCode": "12345678901", "suggestedName": "X"})
        await asyncio.sleep(0.05)
        assert jobs.get_job(body["jobId"])[1]["status"] == "success"
        assert len(tasks) == 2
        tasks[1].cancel()  # shutdown cancels the write task
        with pytest.raises(asyncio.CancelledError):
            await tasks[1]
        assert jobs.get_job(body["jobId"])[1]["status"] == "success"
        assert jobs._label_tasks == set()
    asyncio.run(scenario())
