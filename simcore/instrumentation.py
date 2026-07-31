from __future__ import annotations

import csv
import json
import math
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePath
from typing import Any, Protocol

TIMING_SCHEMA_VERSION = 1
CLOCK_NAME = "time.perf_counter_ns"

LIFECYCLE_PHASES = (
    "monitor_reset",
    "pre_reset_condition_check",
    "sim_reset_rpc",
    "initial_frame_normalize",
    "initial_observation_prepare",
    "av_reset_rpc",
    "initial_monitor_update",
    "closed_loop_total",
    "monitor_finalize",
    "episode_total",
    "instrumentation_artifact_write",
)

STEP_PHASES = (
    "condition_evaluate",
    "av_should_quit_rpc",
    "sim_should_quit_rpc",
    "sim_step_rpc",
    "frame_normalize",
    "observation_prepare",
    "av_step_rpc",
    "monitor_update",
)

STEP_CSV_FIELDS = (
    "loop_index",
    "step_index",
    "sim_time_ns",
    "terminal_check",
    "transition_completed",
    *(f"{phase}_ns" for phase in STEP_PHASES),
    "unattributed_ns",
    "loop_iteration_total_ns",
    "error_phase",
)


def _require_mapping(value: Any, name: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be a mapping")
    return value


def _safe_relative_path(value: Any, name: str, *, allow_nested: bool) -> str:
    path = PurePath(str(value))
    if path.is_absolute() or ".." in path.parts or not path.parts:
        raise ValueError(f"{name} must be a safe relative path")
    if not allow_nested and len(path.parts) != 1:
        raise ValueError(f"{name} must be a filename without directory components")
    if any(part in {"", "."} for part in path.parts):
        raise ValueError(f"{name} must be a safe relative path")
    return str(path)


@dataclass(frozen=True)
class TimingInstrumentationConfig:
    enabled: bool = False
    record_steps: bool = True
    output_dir: str = "timing"
    step_output: str = "step_timing.csv"
    summary_output: str = "phase_summary.json"

    @classmethod
    def from_spec(cls, spec: Any) -> TimingInstrumentationConfig:
        instrumentation = _require_mapping(spec, "instrumentation")
        timing = _require_mapping(instrumentation.get("timing"), "instrumentation.timing")
        enabled = instrumentation.get("enabled", False)
        record_steps = timing.get("record_steps", True)
        if not isinstance(enabled, bool):
            raise ValueError("instrumentation.enabled must be a boolean")
        if not isinstance(record_steps, bool):
            raise ValueError("instrumentation.timing.record_steps must be a boolean")
        return cls(
            enabled=enabled,
            record_steps=record_steps,
            output_dir=_safe_relative_path(
                timing.get("output_dir", "timing"),
                "instrumentation.timing.output_dir",
                allow_nested=True,
            ),
            step_output=_safe_relative_path(
                timing.get("step_output", "step_timing.csv"),
                "instrumentation.timing.step_output",
                allow_nested=False,
            ),
            summary_output=_safe_relative_path(
                timing.get("summary_output", "phase_summary.json"),
                "instrumentation.timing.summary_output",
                allow_nested=False,
            ),
        )

    def manifest_entry(self) -> dict[str, Any]:
        output_prefix = f"<concrete_output>/{self.output_dir}"
        return {
            "enabled": self.enabled,
            "timing": {
                "schema_version": TIMING_SCHEMA_VERSION,
                "clock": CLOCK_NAME,
                "unit": "nanoseconds",
                "record_steps": self.record_steps,
                "output_dir": self.output_dir,
                "step_output": f"{output_prefix}/{self.step_output}",
                "summary_output": f"{output_prefix}/{self.summary_output}",
            },
        }


@dataclass(frozen=True)
class ExecutionTimingIdentity:
    execution_id: str
    concrete_key: str
    sample_id: str
    attempt: int
    parameter_hash: str


class ExecutionProfiler(Protocol):
    enabled: bool

    def start_episode(self) -> None: ...

    def lifecycle_phase(self, name: str) -> Any: ...

    def start_iteration(
        self,
        *,
        loop_index: int,
        step_index: int | None,
        sim_time_ns: int,
    ) -> Any: ...

    def finish_episode(
        self,
        *,
        status: str,
        incomplete: bool,
        total_steps: int,
        error: BaseException | None = None,
        error_phase: str | None = None,
    ) -> None: ...

    def write_artifacts(self) -> None: ...


class NullIterationTiming:
    @contextmanager
    def phase(self, name: str) -> Iterator[None]:
        yield

    def finish(
        self,
        *,
        terminal_check: bool,
        transition_completed: bool,
        step_index: int | None = None,
        sim_time_ns: int | None = None,
    ) -> None:
        return None


class NullExecutionProfiler:
    enabled = False

    def start_episode(self) -> None:
        return None

    @contextmanager
    def lifecycle_phase(self, name: str) -> Iterator[None]:
        yield

    def start_iteration(
        self,
        *,
        loop_index: int,
        step_index: int | None,
        sim_time_ns: int,
    ) -> NullIterationTiming:
        return NullIterationTiming()

    def finish_episode(
        self,
        *,
        status: str,
        incomplete: bool,
        total_steps: int,
        error: BaseException | None = None,
        error_phase: str | None = None,
    ) -> None:
        return None

    def write_artifacts(self) -> None:
        return None


class IterationTiming:
    def __init__(
        self,
        profiler: TimingExecutionProfiler,
        *,
        loop_index: int,
        step_index: int | None,
        sim_time_ns: int,
    ) -> None:
        self._profiler = profiler
        self._clock_ns = profiler.clock_ns
        self._start_ns = self._clock_ns()
        self._finished = False
        self._row: dict[str, Any] = {
            "loop_index": int(loop_index),
            "step_index": step_index,
            "sim_time_ns": int(sim_time_ns),
            "terminal_check": False,
            "transition_completed": False,
            **{f"{phase}_ns": None for phase in STEP_PHASES},
            "unattributed_ns": None,
            "loop_iteration_total_ns": None,
            "error_phase": None,
        }

    @contextmanager
    def phase(self, name: str) -> Iterator[None]:
        if name not in STEP_PHASES:
            raise ValueError(f"Unknown step timing phase: {name}")
        start_ns = self._clock_ns()
        try:
            yield
        except BaseException:
            self._row["error_phase"] = name
            self._profiler.failed_phase = name
            raise
        finally:
            self._row[f"{name}_ns"] = self._clock_ns() - start_ns

    def finish(
        self,
        *,
        terminal_check: bool,
        transition_completed: bool,
        step_index: int | None = None,
        sim_time_ns: int | None = None,
    ) -> None:
        if self._finished:
            return
        total_ns = self._clock_ns() - self._start_ns
        if step_index is not None:
            self._row["step_index"] = int(step_index)
        if sim_time_ns is not None:
            self._row["sim_time_ns"] = int(sim_time_ns)
        self._row["terminal_check"] = bool(terminal_check)
        self._row["transition_completed"] = bool(transition_completed)
        exclusive_ns = sum(
            value
            for phase in STEP_PHASES
            if (value := self._row[f"{phase}_ns"]) is not None
        )
        self._row["loop_iteration_total_ns"] = total_ns
        self._row["unattributed_ns"] = total_ns - exclusive_ns
        if self._row["unattributed_ns"] < 0:
            self._profiler.invariant_errors.append(
                f"loop {self._row['loop_index']} has negative unattributed_ns"
            )
        self._profiler.rows.append(self._row)
        if terminal_check:
            self._profiler.terminal_check_count += 1
        if transition_completed:
            self._profiler.transition_count += 1
        self._finished = True


class TimingExecutionProfiler:
    enabled = True

    def __init__(
        self,
        config: TimingInstrumentationConfig,
        *,
        output_base: Path,
        identity: ExecutionTimingIdentity,
        clock_ns: Callable[[], int] = time.perf_counter_ns,
    ) -> None:
        self.config = config
        self.identity = identity
        self.clock_ns = clock_ns
        self.clock_name = CLOCK_NAME if clock_ns is time.perf_counter_ns else "injected_clock_ns"
        self.output_dir = output_base / identity.concrete_key / config.output_dir
        self.rows: list[dict[str, Any]] = []
        self.lifecycle_ns: dict[str, int | None] = {
            phase: None for phase in LIFECYCLE_PHASES
        }
        self.transition_count = 0
        self.terminal_check_count = 0
        self.invariant_errors: list[str] = []
        self.failed_phase: str | None = None
        self._episode_start_ns: int | None = None
        self._status = "error"
        self._incomplete = True
        self._total_steps = 0
        self._error: dict[str, Any] | None = None

    def start_episode(self) -> None:
        if self._episode_start_ns is None:
            self._episode_start_ns = self.clock_ns()

    @contextmanager
    def lifecycle_phase(self, name: str) -> Iterator[None]:
        if name not in LIFECYCLE_PHASES:
            raise ValueError(f"Unknown lifecycle timing phase: {name}")
        if name in {"episode_total", "instrumentation_artifact_write"}:
            raise ValueError(f"Lifecycle phase {name} is managed by the profiler")
        start_ns = self.clock_ns()
        try:
            yield
        except BaseException:
            if self.failed_phase is None:
                self.failed_phase = name
            raise
        finally:
            duration_ns = self.clock_ns() - start_ns
            previous = self.lifecycle_ns[name]
            self.lifecycle_ns[name] = duration_ns + (previous or 0)

    def start_iteration(
        self,
        *,
        loop_index: int,
        step_index: int | None,
        sim_time_ns: int,
    ) -> IterationTiming:
        return IterationTiming(
            self,
            loop_index=loop_index,
            step_index=step_index,
            sim_time_ns=sim_time_ns,
        )

    def finish_episode(
        self,
        *,
        status: str,
        incomplete: bool,
        total_steps: int,
        error: BaseException | None = None,
        error_phase: str | None = None,
    ) -> None:
        if self.lifecycle_ns["episode_total"] is None and self._episode_start_ns is not None:
            self.lifecycle_ns["episode_total"] = self.clock_ns() - self._episode_start_ns
        self._status = str(status)
        self._incomplete = bool(incomplete or self.invariant_errors)
        self._total_steps = int(total_steps)
        if error is not None:
            self._error = {
                "type": type(error).__name__,
                "message": str(error),
                "phase": error_phase or self.failed_phase,
            }
            hint = getattr(error, "hint", None)
            if hint is not None:
                self._error["retry_hint"] = getattr(hint, "value", str(hint))
            grpc_code = getattr(error, "grpc_code", None)
            if grpc_code is not None:
                self._error["grpc_code"] = getattr(grpc_code, "name", str(grpc_code))
        elif self.invariant_errors:
            self._error = {
                "type": "TimingInvariantError",
                "message": "; ".join(self.invariant_errors),
                "phase": "loop_conservation",
            }

    def write_artifacts(self) -> None:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        start_ns = self.clock_ns()
        if self.config.record_steps:
            self._write_step_csv()
        self._write_summary(self._summary_payload(artifact_write_ns=None))
        artifact_write_ns = self.clock_ns() - start_ns
        self.lifecycle_ns["instrumentation_artifact_write"] = artifact_write_ns
        self._write_summary(self._summary_payload(artifact_write_ns=artifact_write_ns))

    def _write_step_csv(self) -> None:
        path = self.output_dir / self.config.step_output
        temporary = path.with_suffix(f"{path.suffix}.tmp")
        with temporary.open("w", newline="", encoding="utf-8") as file:
            writer = csv.DictWriter(file, fieldnames=STEP_CSV_FIELDS)
            writer.writeheader()
            writer.writerows(self.rows)
        temporary.replace(path)

    def _write_summary(self, payload: dict[str, Any]) -> None:
        path = self.output_dir / self.config.summary_output
        temporary = path.with_suffix(f"{path.suffix}.tmp")
        temporary.write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        temporary.replace(path)

    def _summary_payload(self, *, artifact_write_ns: int | None) -> dict[str, Any]:
        if self.clock_name == CLOCK_NAME:
            clock_info = time.get_clock_info("perf_counter")
            clock_implementation = clock_info.implementation
            clock_resolution_ns: int | None = max(
                1, math.ceil(clock_info.resolution * 1e9)
            )
        else:
            clock_implementation = getattr(
                self.clock_ns, "__qualname__", type(self.clock_ns).__qualname__
            )
            clock_resolution_ns = None
        lifecycle = {
            f"{phase}_ns": value
            for phase, value in self.lifecycle_ns.items()
            if phase != "instrumentation_artifact_write"
        }
        lifecycle["instrumentation_artifact_write_ns"] = artifact_write_ns
        return {
            "schema_version": TIMING_SCHEMA_VERSION,
            "clock": {
                "name": self.clock_name,
                "implementation": clock_implementation,
                "monotonic": True,
                "unit": "nanoseconds",
                "reported_resolution_ns": clock_resolution_ns,
                "accuracy_note": (
                    "Nanosecond representation and reported resolution do not imply "
                    "nanosecond measurement accuracy."
                ),
            },
            "execution": {
                "execution_id": self.identity.execution_id,
                "concrete_key": self.identity.concrete_key,
            },
            "sample_id": self.identity.sample_id,
            "attempt": self.identity.attempt,
            "parameter_hash": self.identity.parameter_hash,
            "status": self._status,
            "incomplete": self._incomplete,
            "error": self._error,
            "transition_count": self.transition_count,
            "terminal_check_count": self.terminal_check_count,
            "total_steps": self._total_steps,
            "lifecycle": lifecycle,
            "step_phases": self._step_phase_statistics(),
            "measurement": {
                "overhead_policy": "included_not_subtracted",
                "note": (
                    "Clock reads and profiler bookkeeping affect measured durations; "
                    "no synthetic overhead correction is applied."
                ),
                "artifact_write_finalization_excluded": True,
            },
        }

    def _step_phase_statistics(self) -> dict[str, dict[str, int]]:
        columns = {
            **{phase: f"{phase}_ns" for phase in STEP_PHASES},
            "unattributed": "unattributed_ns",
            "loop_iteration_total": "loop_iteration_total_ns",
        }
        return {
            phase: _integer_statistics(
                [row[column] for row in self.rows if row[column] is not None]
            )
            for phase, column in columns.items()
        }


def _integer_statistics(values: list[int]) -> dict[str, int]:
    if not values:
        return {
            "count": 0,
            "total_ns": 0,
            "mean_ns": 0,
            "median_ns": 0,
            "p95_ns": 0,
            "min_ns": 0,
            "max_ns": 0,
        }
    ordered = sorted(int(value) for value in values)
    count = len(ordered)
    total = sum(ordered)
    if count % 2:
        median = ordered[count // 2]
    else:
        median = (ordered[count // 2 - 1] + ordered[count // 2] + 1) // 2
    p95 = ordered[max(0, math.ceil(count * 0.95) - 1)]
    return {
        "count": count,
        "total_ns": total,
        "mean_ns": (total + count // 2) // count,
        "median_ns": median,
        "p95_ns": p95,
        "min_ns": ordered[0],
        "max_ns": ordered[-1],
    }


def create_execution_profiler(
    config: TimingInstrumentationConfig,
    *,
    output_base: Path,
    identity: ExecutionTimingIdentity,
    clock_ns: Callable[[], int] | None = None,
) -> ExecutionProfiler:
    if not config.enabled:
        return NullExecutionProfiler()
    return TimingExecutionProfiler(
        config,
        output_base=output_base,
        identity=identity,
        clock_ns=clock_ns or time.perf_counter_ns,
    )
