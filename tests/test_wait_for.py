"""Unit tests for the wait_for tool and its deadline composition."""

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from _runner import run_suite

from syna.capabilities import processes, tools
from syna.capabilities.processes import PodRegistry, ProcessRecord
from syna.capabilities.subagents import SubagentRecord
from syna.protocol import parse


class FakeContainer:
    """Stand-in pod; the process checks read nothing real."""

    def exec(self, argv):
        return ""

    def copy_to(self, source, dest):
        pass


def fresh_registry():
    return PodRegistry()


def make_tools_isolated(monkeypatch, registry, container=None):
    """Point the wait_for tool at a fresh registry and fake container.

    tools.py imported the registry accessor into its own namespace, so
    the patch lands there, not on the processes module.
    """
    container = container if container is not None else FakeContainer()
    monkeypatch.setattr(tools, "get_container", lambda: container)
    monkeypatch.setattr(tools, "registry_for", lambda c: registry)
    return container


def test_unknown_id_is_an_error_with_recovery_path(monkeypatch):
    make_tools_isolated(monkeypatch, fresh_registry())
    result = tools.wait_for(name="ghost")
    assert result.startswith("ERROR:")
    assert "per-session" in result and "ps" in result


def test_returns_immediately_on_finished_process(monkeypatch):
    registry = fresh_registry()
    proc = ProcessRecord(id="done", command="x", dir="/d")
    proc.state = "exited"
    proc.exit_code = 0
    registry.processes["done"] = proc
    make_tools_isolated(monkeypatch, registry)

    monkeypatch.setattr(
        tools,
        "check_process_state",
        lambda c, d: ("exited:0", "out text", "err text", None),
    )
    result = tools.wait_for(name="done")
    assert "finished with exit code 0" in result
    assert "out text" in result and "err text" in result
    assert "already finished when this wait started" in result, result


def test_returns_immediately_on_settled_subagent(monkeypatch):
    registry = fresh_registry()
    record = SubagentRecord(id="sa", goal="g", level=2)
    record.state = "finished"
    record.end_reason = "response"
    record.response = "the answer"
    record.dump_host_path = None
    registry.subagents["sa"] = record
    make_tools_isolated(monkeypatch, registry)

    result = tools.wait_for(name="sa")
    assert "finished with a response" in result
    assert "the answer" in result


def test_wait_timing_reports_the_gap_after_a_previous_wait(monkeypatch):
    """A process that finished between waits says so, precisely.

    The live log caught the old wording: proc5-long finished 9s after a
    10s wait timed out, and the next wait_for (which returned in under
    a second) still claimed it "finished during this wait".
    """
    registry = fresh_registry()
    proc = ProcessRecord(id="gap", command="x", dir="/d")
    proc.state = "exited"
    proc.exit_code = 0
    proc.finished_at = 1100.0
    proc.last_wait_ended_at = 1091.0
    registry.processes["gap"] = proc
    make_tools_isolated(monkeypatch, registry)
    monkeypatch.setattr(
        tools,
        "check_process_state",
        lambda c, d: ("exited:0", "", "", 1100.0),
    )
    result = tools.wait_for(name="gap")
    assert "finished 9s after your previous wait ended" in result, result


def test_wait_timing_keeps_the_wake_sentence_for_a_genuine_wait(monkeypatch):
    """A process that ends while the call sleeps reads as a wake."""
    registry = fresh_registry()
    proc = ProcessRecord(id="wake", command="x", dir="/d")
    registry.processes["wake"] = proc
    make_tools_isolated(monkeypatch, registry)
    monkeypatch.setattr(processes, "WAIT_FOR_POLL_INTERVAL_S", 0.0)
    monkeypatch.setattr(
        tools,
        "check_process_state",
        lambda c, d: ("exited:0", "", "", None),
    )

    def fake_sleep(seconds):
        proc.state = "exited"
        proc.exit_code = 0

    monkeypatch.setattr(time, "sleep", fake_sleep)
    result = tools.wait_for(name="wake")
    assert "It finished during this wait." in result, result


def test_wait_gap_is_corrected_into_the_host_frame(monkeypatch):
    """The gap sentence compares two clocks; correct with the stamp offset.

    finished_at is the pod's clock, last_wait_ended_at is the host's;
    without the correction a ~1s skew shifts the quoted gap. The
    record's own stamp pair (host start vs pod start) measures the
    offset, so the corrected gap is exact up to skew drift.
    """
    registry = fresh_registry()
    proc = ProcessRecord(id="gap2", command="x", dir="/d")
    proc.state = "exited"
    proc.exit_code = 0
    proc.started = 1000.0
    proc.started_at = 1002.0
    proc.finished_at = 1100.0
    proc.last_wait_ended_at = 1091.0
    registry.processes["gap2"] = proc
    make_tools_isolated(monkeypatch, registry)
    monkeypatch.setattr(
        tools,
        "check_process_state",
        lambda c, d: ("exited:0", "", "", 1100.0),
    )
    result = tools.wait_for(name="gap2")
    assert "finished 7s after your previous wait ended" in result, result


def test_wait_for_collection_suppresses_the_process_notice(monkeypatch):
    registry = fresh_registry()
    seen = []
    registry.completion_sink = lambda payload: seen.append(payload)
    proc = ProcessRecord(id="done", command="x", dir="/d")
    registry.processes["done"] = proc
    make_tools_isolated(monkeypatch, registry)
    monkeypatch.setattr(
        tools,
        "check_process_state",
        lambda c, d: ("exited:0", "out", "err", None),
    )

    result = tools.wait_for(name="done")
    assert "finished with exit code 0" in result
    assert proc.outcome_collected
    processes._finalize_process(registry, proc, "0")
    assert seen == [], "the process ending on its own must notify once"


def test_wait_for_collection_suppresses_the_subagent_notice(monkeypatch):
    registry = fresh_registry()
    seen = []
    registry.completion_sink = lambda payload: seen.append(payload)
    record = SubagentRecord(id="sa", goal="g", level=2)
    record.state = "finished"
    record.end_reason = "response"
    record.response = "the answer"
    record.dump_host_path = None
    registry.subagents["sa"] = record
    make_tools_isolated(monkeypatch, registry)

    result = tools.wait_for(name="sa")
    assert "finished with a response" in result
    assert record.outcome_collected
    processes._finalize_subagent(registry, record, FakeContainer())
    assert seen == [], "the subagent ending on its own must notify once"


def test_wait_for_killed_process_with_pending_exit_keeps_the_notice(monkeypatch):
    """A kill recorded but not yet landed must not swallow the exit notice."""
    registry = fresh_registry()
    seen = []
    registry.completion_sink = lambda payload: seen.append(payload)
    proc = ProcessRecord(id="stopped", command="x", dir="/d")
    proc.state = "killed"
    proc.killed_by = "user"
    registry.processes["stopped"] = proc
    make_tools_isolated(monkeypatch, registry)
    monkeypatch.setattr(
        tools, "check_process_state", lambda c, d: ("running", "", "", None)
    )

    result = tools.wait_for(name="stopped")
    assert "exit marker has not landed" in result, result
    assert not proc.outcome_collected
    processes._finalize_process(registry, proc, "143")
    assert len(seen) == 1, "the real exit code must still reach the model"


def test_polls_until_the_process_finishes(monkeypatch):
    registry = fresh_registry()
    proc = ProcessRecord(id="slow", command="x", dir="/d")
    registry.processes["slow"] = proc
    make_tools_isolated(monkeypatch, registry)
    monkeypatch.setattr(processes, "WAIT_FOR_POLL_INTERVAL_S", 0.0)

    clock = [0.0]

    def fake_monotonic():
        return clock[0]

    def fake_sleep(seconds):
        clock[0] += max(seconds, 1.0)
        if clock[0] >= 5.0:
            proc.state = "exited"
            proc.exit_code = 0

    monkeypatch.setattr(time, "monotonic", fake_monotonic)
    monkeypatch.setattr(time, "sleep", fake_sleep)
    monkeypatch.setattr(tools, "time", time)
    monkeypatch.setattr(
        tools,
        "check_process_state",
        lambda c, d: ("exited:0", "", "", None),
    )

    result = tools.wait_for(name="slow", max_wait_s=60)
    assert "finished with exit code 0" in result


def test_timeout_returns_still_running_not_an_error(monkeypatch):
    registry = fresh_registry()
    proc = ProcessRecord(id="long", command="x", dir="/d")
    registry.processes["long"] = proc
    make_tools_isolated(monkeypatch, registry)
    monkeypatch.setattr(processes, "WAIT_FOR_POLL_INTERVAL_S", 0.0)

    clock = [0.0]

    def fake_monotonic():
        return clock[0]

    def fake_sleep(seconds):
        clock[0] += max(seconds, 1.0)

    monkeypatch.setattr(time, "monotonic", fake_monotonic)
    monkeypatch.setattr(time, "sleep", fake_sleep)
    monkeypatch.setattr(tools, "time", time)

    result = tools.wait_for(name="long", max_wait_s=30)
    assert "still running" in result
    assert "30s" in result
    assert "check" in result


def test_deadline_budget_is_the_tools_own(monkeypatch):
    """wait_for gets its own budget plus slack, not tool_call_timeout_s."""
    monkeypatch.setattr(processes, "load_wait_for_timeout", lambda: 120)
    assert parse.call_deadline_s("wait_for", 60.0, None) == 130.0
    assert parse.call_deadline_s("wait_for", 60.0, {"max_wait_s": 600}) == 610.0
    assert parse.call_deadline_s("wait_for", 60.0, {}) == 130.0
    # Other tools keep the plain timeout.
    assert parse.call_deadline_s("think", 60.0, {}) == 60.0


def test_wait_for_keeps_waiting_after_a_kill_request(monkeypatch):
    """A requested stop does not end the wait; the stop landing does.

    The live log caught this: after `subagent kill`, wait_for returned
    the mid-state check output instantly, three times, until the model
    fell back to a blocking `execute_command sleep 45` workaround.
    The wait must last until the record actually leaves running.
    """
    registry = fresh_registry()
    record = SubagentRecord(id="sa", goal="g", level=2)
    record.dump_host_path = None
    record.kill_requested.set()
    registry.subagents["sa"] = record
    make_tools_isolated(monkeypatch, registry)
    monkeypatch.setattr(processes, "WAIT_FOR_POLL_INTERVAL_S", 0.0)

    clock = [0.0]

    def fake_monotonic():
        return clock[0]

    def fake_sleep(seconds):
        clock[0] += max(seconds, 1.0)
        if clock[0] >= 5.0:
            record.state = "killed"
            record.stopped_by = "model"

    monkeypatch.setattr(time, "monotonic", fake_monotonic)
    monkeypatch.setattr(time, "sleep", fake_sleep)
    monkeypatch.setattr(tools, "time", time)

    result = tools.wait_for(name="sa", max_wait_s=60)
    assert "stopped by the model" in result, result
    assert clock[0] >= 5.0, "the wait must not end before the stop lands"


def test_wait_for_deadline_on_a_killed_running_subagent_reports_stopping(
    monkeypatch,
):
    """At the deadline, a stop-requested subagent reads as stopping."""
    registry = fresh_registry()
    record = SubagentRecord(id="sa", goal="g", level=2)
    record.dump_host_path = None
    record.kill_requested.set()
    registry.subagents["sa"] = record
    make_tools_isolated(monkeypatch, registry)
    monkeypatch.setattr(processes, "WAIT_FOR_POLL_INTERVAL_S", 0.0)

    clock = [0.0]

    def fake_monotonic():
        return clock[0]

    def fake_sleep(seconds):
        clock[0] += max(seconds, 1.0)

    monkeypatch.setattr(time, "monotonic", fake_monotonic)
    monkeypatch.setattr(time, "sleep", fake_sleep)
    monkeypatch.setattr(tools, "time", time)

    result = tools.wait_for(name="sa", max_wait_s=30)
    assert "still stopping" in result, result
    assert "next pause" in result and "fully stopped" in result
    assert record.last_wait_ended_at is not None


def test_max_wait_s_validation(monkeypatch):
    registry = fresh_registry()
    proc = ProcessRecord(id="p", command="x", dir="/d")
    registry.processes["p"] = proc
    make_tools_isolated(monkeypatch, registry)
    result = tools.wait_for(name="p", max_wait_s=-5)
    assert result.startswith("ERROR:") and "positive" in result


def main():
    run_suite(
        [
            test_unknown_id_is_an_error_with_recovery_path,
            test_returns_immediately_on_finished_process,
            test_wait_timing_reports_the_gap_after_a_previous_wait,
            test_wait_gap_is_corrected_into_the_host_frame,
            test_wait_timing_keeps_the_wake_sentence_for_a_genuine_wait,
            test_returns_immediately_on_settled_subagent,
            test_polls_until_the_process_finishes,
            test_timeout_returns_still_running_not_an_error,
            test_deadline_budget_is_the_tools_own,
            test_wait_for_keeps_waiting_after_a_kill_request,
            test_wait_for_deadline_on_a_killed_running_subagent_reports_stopping,
            test_wait_for_killed_process_with_pending_exit_keeps_the_notice,
            test_max_wait_s_validation,
        ]
    )


if __name__ == "__main__":
    main()
