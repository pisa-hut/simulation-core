from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from simcore.engine import SimulationEngine
from simcore.execution import RetryHint, ScenarioExecutionError
from simcore.instrumentation import (
    ExecutionTimingIdentity,
    TimingExecutionProfiler,
    TimingInstrumentationConfig,
    create_execution_profiler,
)


class AdvancingClock:
    def __init__(self, increment_ns: int = 10) -> None:
        self.value = -increment_ns
        self.increment_ns = increment_ns

    def __call__(self) -> int:
        self.value += self.increment_ns
        return self.value


def make_identity() -> ExecutionTimingIdentity:
    return ExecutionTimingIdentity(
        execution_id="execution-1",
        concrete_key="iteration_case_1",
        sample_id="case_1",
        attempt=2,
        parameter_hash="hash-1",
    )


def test_timing_profiler_uses_integer_nanoseconds_and_conserves_iteration(
    tmp_path: Path,
) -> None:
    profiler = TimingExecutionProfiler(
        TimingInstrumentationConfig(enabled=True),
        output_base=tmp_path,
        identity=make_identity(),
        clock_ns=AdvancingClock(10),
    )

    profiler.start_episode()
    with profiler.lifecycle_phase("monitor_reset"):
        pass
    iteration = profiler.start_iteration(loop_index=0, step_index=None, sim_time_ns=0)
    with iteration.phase("condition_evaluate"):
        pass
    iteration.finish(
        terminal_check=True,
        transition_completed=False,
        sim_time_ns=0,
    )
    profiler.finish_episode(status="finished", incomplete=False, total_steps=1)

    row = profiler.rows[0]
    assert row["condition_evaluate_ns"] == 10
    assert row["loop_iteration_total_ns"] == 30
    assert row["unattributed_ns"] == 20
    assert row["loop_iteration_total_ns"] == (
        row["condition_evaluate_ns"] + row["unattributed_ns"]
    )
    assert profiler.lifecycle_ns["monitor_reset"] == 10
    assert profiler.lifecycle_ns["episode_total"] == 70
    assert all(
        isinstance(value, int)
        for value in row.values()
        if value is not None and not isinstance(value, bool)
    )


def test_timing_profiler_writes_expected_artifact_schema(tmp_path: Path) -> None:
    profiler = TimingExecutionProfiler(
        TimingInstrumentationConfig(enabled=True),
        output_base=tmp_path,
        identity=make_identity(),
        clock_ns=AdvancingClock(5),
    )
    profiler.start_episode()
    iteration = profiler.start_iteration(loop_index=0, step_index=None, sim_time_ns=0)
    with iteration.phase("condition_evaluate"):
        pass
    iteration.finish(terminal_check=True, transition_completed=False)
    profiler.finish_episode(status="finished", incomplete=False, total_steps=1)

    artifact_dir = tmp_path / "iteration_case_1" / "timing"
    assert not artifact_dir.exists()
    profiler.write_artifacts()

    with (artifact_dir / "step_timing.csv").open(newline="") as file:
        rows = list(csv.DictReader(file))
    summary = json.loads((artifact_dir / "phase_summary.json").read_text())
    assert len(rows) == 1
    assert rows[0]["terminal_check"] == "True"
    assert rows[0]["step_index"] == ""
    assert summary["schema_version"] == 1
    assert summary["execution"] == {
        "execution_id": "execution-1",
        "concrete_key": "iteration_case_1",
    }
    assert summary["sample_id"] == "case_1"
    assert summary["attempt"] == 2
    assert summary["parameter_hash"] == "hash-1"
    assert summary["status"] == "finished"
    assert summary["incomplete"] is False
    assert summary["transition_count"] == 0
    assert summary["terminal_check_count"] == 1
    assert summary["step_phases"]["condition_evaluate"]["count"] == 1
    assert isinstance(
        summary["lifecycle"]["instrumentation_artifact_write_ns"], int
    )
    assert summary["measurement"]["overhead_policy"] == "included_not_subtracted"
    assert summary["measurement"]["artifact_write_finalization_excluded"] is True


def test_record_steps_false_keeps_summary_but_omits_csv(tmp_path: Path) -> None:
    profiler = TimingExecutionProfiler(
        TimingInstrumentationConfig(enabled=True, record_steps=False),
        output_base=tmp_path,
        identity=make_identity(),
        clock_ns=AdvancingClock(),
    )
    profiler.start_episode()
    profiler.finish_episode(status="error", incomplete=True, total_steps=0)
    profiler.write_artifacts()

    artifact_dir = tmp_path / "iteration_case_1" / "timing"
    assert (artifact_dir / "phase_summary.json").exists()
    assert not (artifact_dir / "step_timing.csv").exists()


def test_disabled_profiler_is_noop_and_writes_nothing(tmp_path: Path) -> None:
    profiler = create_execution_profiler(
        TimingInstrumentationConfig(),
        output_base=tmp_path,
        identity=make_identity(),
    )
    profiler.start_episode()
    with profiler.lifecycle_phase("monitor_reset"):
        pass
    iteration = profiler.start_iteration(loop_index=0, step_index=None, sim_time_ns=0)
    with iteration.phase("condition_evaluate"):
        pass
    iteration.finish(terminal_check=True, transition_completed=False)
    profiler.finish_episode(status="finished", incomplete=False, total_steps=0)
    profiler.write_artifacts()

    assert not (tmp_path / "iteration_case_1").exists()


@pytest.mark.parametrize(
    "spec, message",
    [
        ({"enabled": "yes"}, "enabled must be a boolean"),
        ({"enabled": True, "timing": {"output_dir": "../timing"}}, "safe relative"),
        (
            {"enabled": True, "timing": {"step_output": "nested/steps.csv"}},
            "without directory components",
        ),
    ],
)
def test_instrumentation_config_rejects_invalid_values(spec: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        TimingInstrumentationConfig.from_spec(spec)


class TraceMonitor:
    def __init__(self, trace: list, stop_reason: str = "condition:timeout") -> None:
        self.trace = trace
        self.stop_reason = stop_reason
        self.step_index = 0
        self.final_sim_time_ns = 0
        self.finalize_calls = []

    def next_summary_attempt(self, output_related: str) -> int:
        return 3

    def reset(self, output_related, **kwargs) -> None:
        self.trace.append(("monitor.reset", output_related, kwargs))
        self.step_index = 0

    def evaluate_stop_condition(self) -> bool:
        self.trace.append(("condition", self.step_index))
        return self.step_index >= 2

    def check_av_should_quit(self) -> bool:
        self.trace.append(("av.should_quit", self.step_index))
        return False

    def check_sim_should_quit(self) -> bool:
        self.trace.append(("sim.should_quit", self.step_index))
        return False

    def update(self, sim_time_ns, runtime_frame, control) -> None:
        self.trace.append(("monitor.update", sim_time_ns, runtime_frame, control))
        self.final_sim_time_ns = sim_time_ns
        self.step_index += 1

    def finalize(self, status: str, reason: str = "") -> None:
        self.trace.append(("monitor.finalize", status, reason))
        self.finalize_calls.append((status, reason))


def make_trace_engine(
    tmp_path: Path,
    *,
    enabled: bool,
    trace: list,
    sim_step_error: BaseException | None = None,
    stop_reason: str = "condition:timeout",
    monitor_finalize_error: BaseException | None = None,
) -> SimulationEngine:
    engine = SimulationEngine.__new__(SimulationEngine)
    engine.output_base = tmp_path
    engine._execution_id = "execution-1"
    engine._instrumentation_config = TimingInstrumentationConfig(enabled=enabled)
    engine._instrumentation_clock_ns = AdvancingClock(10)
    engine._dt_s = 0.1
    engine._speedup_ratio = 0
    engine._observation_identity = "none"
    engine._observation_order = "stable"
    engine.overwrite = False
    engine.monitor = TraceMonitor(trace, stop_reason=stop_reason)
    if monitor_finalize_error is not None:
        original_finalize = engine.monitor.finalize

        def failing_finalize(status: str, reason: str = "") -> None:
            original_finalize(status, reason)
            raise monitor_finalize_error

        engine.monitor.finalize = failing_finalize

    def sim_reset(output_related, sps, params):
        trace.append(("sim.reset", output_related, params))
        return SimpleNamespace(objects=["initial"])

    def sim_step(control, sim_time_ns):
        trace.append(("sim.step", control, sim_time_ns))
        assert not (tmp_path / "case_1" / "timing").exists()
        if sim_step_error is not None:
            raise sim_step_error
        return SimpleNamespace(objects=[f"frame-{sim_time_ns}"])

    def av_reset(output_related, sps, observation):
        trace.append(("av.reset", output_related, observation))
        return "control-0"

    def av_step(observation, sim_time_ns):
        trace.append(("av.step", observation, sim_time_ns))
        return f"control-{sim_time_ns}"

    engine.sim = SimpleNamespace(reset=sim_reset, step=sim_step)
    engine.av = SimpleNamespace(reset=av_reset, step=av_step)
    return engine


@pytest.mark.parametrize("stop_reason", ["condition:timeout", "condition:collision"])
def test_enabled_and_disabled_instrumentation_preserve_execution_trace(
    tmp_path: Path,
    stop_reason: str,
) -> None:
    disabled_trace = []
    disabled = make_trace_engine(
        tmp_path / "disabled",
        enabled=False,
        trace=disabled_trace,
        stop_reason=stop_reason,
    )
    enabled_trace = []
    enabled = make_trace_engine(
        tmp_path / "enabled",
        enabled=True,
        trace=enabled_trace,
        stop_reason=stop_reason,
    )

    disabled.run_concrete("case_1", sps=None, params={"speed": 10})
    enabled.run_concrete("case_1", sps=None, params={"speed": 10})

    assert disabled_trace == enabled_trace
    assert not (tmp_path / "disabled" / "case_1" / "timing").exists()
    artifact_dir = tmp_path / "enabled" / "case_1" / "timing"
    summary = json.loads((artifact_dir / "phase_summary.json").read_text())
    assert summary["status"] == "finished"
    assert summary["incomplete"] is False
    assert summary["transition_count"] == 1
    assert summary["terminal_check_count"] == 1
    assert summary["total_steps"] == 2
    assert summary["transition_count"] == summary["total_steps"] - 1
    assert summary["step_phases"]["condition_evaluate"]["count"] == 2
    assert summary["step_phases"]["av_should_quit_rpc"]["count"] == 1
    assert summary["step_phases"]["sim_should_quit_rpc"]["count"] == 1
    assert summary["step_phases"]["sim_step_rpc"]["count"] == 1
    assert summary["sample_id"] == "case_1"
    assert summary["attempt"] == 3
    assert summary["parameter_hash"] == hashlib.sha256(b'{"speed":10}').hexdigest()


def test_rpc_error_writes_incomplete_artifact_with_failed_phase(tmp_path: Path) -> None:
    error = ScenarioExecutionError("sim unavailable", hint=RetryHint.RETRY)
    trace = []
    engine = make_trace_engine(
        tmp_path,
        enabled=True,
        trace=trace,
        sim_step_error=error,
    )

    with pytest.raises(ScenarioExecutionError, match="sim unavailable"):
        engine.run_concrete("case_1", sps=None)

    summary = json.loads(
        (tmp_path / "case_1" / "timing" / "phase_summary.json").read_text()
    )
    assert summary["status"] == "error"
    assert summary["incomplete"] is True
    assert summary["error"] == {
        "type": "ScenarioExecutionError",
        "message": "sim unavailable",
        "phase": "sim_step_rpc",
        "retry_hint": "retry",
    }
    assert summary["transition_count"] == 0
    assert summary["terminal_check_count"] == 0
    assert summary["step_phases"]["sim_step_rpc"]["count"] == 1


def test_pre_reset_stop_has_no_transition_or_terminal_loop_row(tmp_path: Path) -> None:
    trace = []
    engine = make_trace_engine(tmp_path, enabled=True, trace=trace)
    engine.monitor.stop_reason = "condition:invalid_parameters"
    engine.monitor.evaluate_stop_condition = lambda: True
    engine.sim.reset = lambda *args: pytest.fail("sim.reset must not be called")

    engine.run_concrete("case_1", sps=None)

    artifact_dir = tmp_path / "case_1" / "timing"
    summary = json.loads((artifact_dir / "phase_summary.json").read_text())
    with (artifact_dir / "step_timing.csv").open(newline="") as file:
        rows = list(csv.DictReader(file))
    assert rows == []
    assert summary["status"] == "finished"
    assert summary["incomplete"] is False
    assert summary["transition_count"] == 0
    assert summary["terminal_check_count"] == 0
    assert summary["lifecycle"]["pre_reset_condition_check_ns"] > 0
    assert summary["lifecycle"]["sim_reset_rpc_ns"] is None


def test_keyboard_interrupt_writes_incomplete_artifact_and_reraises(tmp_path: Path) -> None:
    trace = []
    engine = make_trace_engine(
        tmp_path,
        enabled=True,
        trace=trace,
        sim_step_error=KeyboardInterrupt(),
    )

    with pytest.raises(KeyboardInterrupt):
        engine.run_concrete("case_1", sps=None)

    summary = json.loads(
        (tmp_path / "case_1" / "timing" / "phase_summary.json").read_text()
    )
    assert summary["status"] == "error"
    assert summary["incomplete"] is True
    assert summary["error"]["type"] == "KeyboardInterrupt"
    assert summary["error"]["phase"] == "sim_step_rpc"


def test_monitor_finalize_error_is_timed_and_does_not_suppress_artifact(
    tmp_path: Path,
) -> None:
    trace = []
    engine = make_trace_engine(
        tmp_path,
        enabled=True,
        trace=trace,
        monitor_finalize_error=RuntimeError("summary unavailable"),
    )

    with pytest.raises(RuntimeError, match="summary unavailable"):
        engine.run_concrete("case_1", sps=None)

    summary = json.loads(
        (tmp_path / "case_1" / "timing" / "phase_summary.json").read_text()
    )
    assert summary["status"] == "error"
    assert summary["incomplete"] is True
    assert summary["error"]["phase"] == "monitor_finalize"
    assert summary["lifecycle"]["monitor_finalize_ns"] > 0
