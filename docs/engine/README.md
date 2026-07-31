# Engine

`SimulationEngine` is the runner coordinator. It reads the runner spec, creates the scenario pack, initializes wrappers, creates the monitor, optionally creates a sampler, and runs concrete scenarios.

## Runner Spec

A runner spec has these top-level sections:

```json
{
  "runtime": {},
  "task": {},
  "simulator": {},
  "av": {},
  "map": {},
  "scenario": {},
  "sampler": {},
  "monitor": {},
  "instrumentation": {}
}
```

`sampler` is optional. An empty sampler means the engine runs one concrete scenario.
`instrumentation` is optional and disabled by default.

## Execution Instrumentation

Execution instrumentation measures wall-clock costs without changing simulator/AV RPCs,
observations, controls, stop-condition evaluation, or stepping semantics. It is separate from
Monitor logging and is configured directly in the runner spec:

```json
{
  "instrumentation": {
    "enabled": true,
    "timing": {
      "record_steps": true,
      "output_dir": "timing",
      "step_output": "step_timing.csv",
      "summary_output": "phase_summary.json"
    }
  }
}
```

All paths are relative to each concrete output directory. When enabled, the default artifacts are:

```text
<concrete_output>/timing/step_timing.csv
<concrete_output>/timing/phase_summary.json
```

`record_steps: false` omits the CSV but still retains iteration measurements in memory until the
episode ends and writes aggregate statistics. No timing files are opened, written, or flushed in
the closed loop.

The lifecycle summary measures `monitor_reset`, `pre_reset_condition_check`, `sim_reset_rpc`,
initial frame normalization and observation preparation, `av_reset_rpc`, the initial Monitor
update, the closed loop, Monitor finalization, and the total episode. Artifact writing is timed
after `episode_total` and is therefore not part of execution time.

Each loop iteration separately measures condition evaluation, AV/Simulator `ShouldQuit`, simulator
step, frame normalization, AV observation preparation, AV step, and Monitor update. The total is
conserved as:

```text
loop_iteration_total_ns = sum(executed exclusive phases) + unattributed_ns
```

`unattributed_ns` includes Engine/profiler bookkeeping, console output, and configured real-time
pacing. Short-circuited phases are empty rather than reported as measured zeroes. The final
terminal check is emitted with `terminal_check=true` and an empty `step_index`; it does not count as
a simulator transition. Because Monitor records the reset frame at step 0, a complete execution
satisfies `transition_count = run.total_steps - 1`.

Timing uses `time.perf_counter_ns()`. Durations are stored as integer nanoseconds, but nanosecond
representation and clock resolution do not imply nanosecond accuracy. Clock reads and profiler
bookkeeping affect measurements and are not subtracted. The summary's artifact-write value covers
the primary CSV/JSON emission; the final atomic JSON rewrite needed to embed that value cannot
causally include itself and is marked as excluded.

On simulator/AV errors, Monitor-finalization errors, or `KeyboardInterrupt`, the runner still tries
to write a summary with `incomplete: true`, the failed phase, and error metadata. Instrumentation
write failures are logged and never replace the original execution result or exception. Fixed
artifact paths contain the latest attempt; `attempt` and `parameter_hash` identify it, while the
existing Monitor result history remains unchanged.

## Runtime

```json
{
  "runtime": {
    "dt": 0.01,
    "log_level": "info",
    "overwrite": false,
    "max_concrete_retries": 3,
    "permutation": null
  }
}
```

- `dt`: simulation step size in seconds. It must be positive.
- `log_level`: Python logging level for the runner.
- `overwrite`: when `true`, run even if previous summaries exist and replace current concrete summary history.
- `max_concrete_retries`: retry cap for retryable concrete errors.
- `permutation`: optional 1-based sampler index to run only one sampled concrete scenario.

## Task

```json
{
  "task": {
    "job_id": "0",
    "output_dir": "./outputs/my_task"
  }
}
```

- `job_id`: written to `run.job_id` in the monitor summary.
- `output_dir`: base directory for concrete scenario outputs and logical scenario summary.

`job_id` is worker provenance, not logical-execution identity. A Slurm requeue may use a different
job ID and different absolute mount paths while resuming the same `output_dir`.

For a concrete scenario:

```text
outputs/my_task/concrete/
```

For sampled scenarios:

```text
outputs/my_task/iteration_1/
outputs/my_task/iteration_2/
```

For explicit samples with ids:

```text
outputs/my_task/iteration_case_001/
outputs/my_task/iteration_cutin_fast/
```

## Execution Manifest And Resume Compatibility

The output root contains `execution_manifest.yaml`. Restart compatibility requires the same
schema, simulation `dt`, sampler seed, scenario title, sampler permutation, sampler name, and AV
observation identity/order policy. `runtime.overwrite`, `max_concrete_retries`, and `task.job_id`
may change between attempts.

The manifest also records the effective instrumentation policy, timing schema version, clock, and
per-concrete output path templates. Instrumentation is observational and is not a restart
compatibility key; legacy schema-v1 manifests are backfilled with the current policy.

Resolved input paths are provenance only. Scenario, simulator/AV/sampler/monitor configuration,
sampler source, stop conditions, and map inputs are compared by SHA-256 content, so the same input
mounted at different Slurm temporary paths remains compatible. Changing input content at the same
or a different path is rejected. The runner spec path itself is not an identity key because it
normally contains worker-specific paths and job metadata.

For reproducible `av.observation_order=shuffle`, ordering is seeded by the stable sample identity,
not `task.job_id`; requeueing therefore does not change presentation order.

After each service initializes, the runner records the identity reported by the wrapper's `Ping`
and `Init` responses:

```yaml
components:
  simulator:
    wrapper:
      name: esmini-wrapper
      version: 0.3.1
    component:
      name: esmini
      metadata:
        library_path: /opt/esmini/bin/libesminiLib.so
  av:
    wrapper:
      name: simple-av-wrapper
      version: 0.3.0
    component:
      name: deterministic-rule-based
      metadata:
        control_mode: ackermann
```

`wrapper` identifies the serving package and `component` identifies what that wrapper actually
initialized. Component metadata is wrapper-owned, must be safe to persist, and may vary between
implementations. These runtime-reported fields are provenance and are not currently resume
compatibility keys.

The manifest also stores the resolved ego destination in both coordinate representations:

```yaml
ego_goal:
  source_type: LanePosition
  lane:
    road_id: 25
    junction_id: -1
    lane_id: 1
    s_m: 62.0
    offset_m: 3.604884
  world:
    x_m: 123.45
    y_m: 67.89
    z_m: 0.0
    heading_rad: 1.57
    pitch_rad: 0.0
    roll_rad: 0.0
    heading_relative_rad: 0.0
```

`source_type` records whether the runner spec supplied `LanePosition` or `WorldPosition`; both
resolved forms are always written. Analysis should use `ego_goal.world` unless lane-relative
reasoning is explicitly required. The resolved goal is part of restart compatibility.

## Map And Scenario

```json
{
  "map": {
    "name": "tyms",
    "osm_path": "/path/to/osm",
    "xodr_path": "/path/to/xodr"
  },
  "scenario": {
    "title": "my_scenario",
    "scenario_path": "/path/to/scenario",
    "rmlib_path": "/path/to/libesminiRMLib.so",
    "stop_condition_config_path": "stop_conditions.yaml",
    "goal_config": {
      "position": {
        "type": "LanePosition",
        "value": [25, 1, 62, 3.60488429838756, null, null]
      },
      "target_speed": 24.5
    }
  }
}
```

`ScenarioPack.from_dict()` builds the protobuf scenario pack passed to simulator and AV. Position fields are parsed by `PositionParser`, which supports `LanePosition` and `WorldPosition` through configured map/scenario context.

## Lifecycle

For each concrete scenario, `SimulationEngine.run_concrete()` does:

1. `monitor.reset(output_related, params=params)`
2. Check parameter-only stop conditions before simulator reset.
3. `sim.reset(output_related, sps, params)`
4. `av.reset(output_related, sps, raw_obs)`
5. `monitor.update(0, runtime_frame, ctrl_for_sim)` records the reset frame at `t=0`.
6. Loop:
   - Monitor condition evaluation
   - AV `ShouldQuit`
   - Simulator `ShouldQuit`
   - `sim.step(ctrl_for_sim, sim_time_ns)`
   - `av.step(raw_obs, sim_time_ns)`
   - `monitor.update(sim_time_ns, runtime_frame, ctrl_for_sim)`
7. `monitor.finalize(status="finished", reason=...)`

If an exception occurs, the engine tries:

```python
monitor.finalize(status="error", reason=f"{type(exc).__name__}: {exc}")
```

The original exception is re-raised even if monitor finalization fails.

## Execution Status And Test Outcome

`run.status` is runner execution status:

- `finished`
- `error`
- `skipped`
- `abort`

`run.test_outcome` is test semantics:

- `success`
- `fail`
- `invalid`
- `unknown`

Use `error` for runner/system failures. Use `fail` for a completed test where ego behavior failed the scenario objective, such as collision or leaving a required range.

## Retry And Skip Behavior

Completion and failure history are tracked by `monitor/result.csv` for each concrete run.
The output root also contains `concrete_result.jsonl`, a terminal-result index used
to avoid reopening every per-iteration CSV while replaying adaptive sampler feedback.
Legacy outputs without the index remain supported and are backfilled as they are read.

If the last `run.status` is `finished`, `concrete_wrapper()` skips the run when `runtime.overwrite` is `false`. If the last status is `error`, the runner retries until `max_concrete_retries` is reached. Legacy rows with `run.status=fail` are treated as `error` for retry and aggregation.

The runner no longer creates `status/completed.txt` or `status/error.txt`. Existing status directories from older runs are not removed automatically.

## Logical Scenario Summary

The logical scenario summary at `outputs/<task>/summary.csv` aggregates both execution statuses and test outcomes with fields such as:

- `current_finished`
- `current_error`
- `current_success`
- `current_test_fail`
- `current_invalid`
- cumulative counterparts for the same categories
