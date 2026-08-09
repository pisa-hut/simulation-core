from __future__ import annotations

from simcore.monitoring.log_manager import LogStream
from simcore.monitoring.sample import LogRow, MonitorSample

from .base import Recorder
from .utils import (
    float_attr,
    object_actor_id,
    object_entity_name,
    object_kinematic,
    object_sim_tracking_id,
)

AGENT_STATES_FIELDS = (
    "step_index",
    "sim_time_ms",
    "agent_id",
    "sim_tracking_id",
    "entity_name",
    "is_ego",
    "x",
    "y",
    "z",
    "yaw",
    "speed",
    "acceleration",
    "yaw_rate",
    "yaw_acceleration",
)


class AgentStatesRecorder(Recorder):
    def __init__(self, config: dict):
        super().__init__(config)
        selected = config.get("fields", AGENT_STATES_FIELDS)
        if not isinstance(selected, (list, tuple)):
            raise ValueError(f"Recorder {self.name!r} config 'fields' must be a list")
        unknown = sorted(set(selected) - set(AGENT_STATES_FIELDS))
        if unknown:
            raise ValueError(f"Unknown field(s) for recorder {self.name!r}: {', '.join(unknown)}")
        self._fields = tuple(str(field) for field in selected)

    def streams(self) -> list[LogStream]:
        return [
            LogStream(
                name=self.name,
                filename=self.output,
                fields=self._fields,
            )
        ]

    def record(self, sample: MonitorSample) -> list[LogRow]:
        rows = []
        objects = getattr(sample.runtime_frame, "objects", None) or []

        for obj in objects:
            kinematic = object_kinematic(obj)
            values = {
                "step_index": sample.step_index,
                "sim_time_ms": sample.sim_time_ms,
                "agent_id": object_actor_id(obj),
                "sim_tracking_id": object_sim_tracking_id(obj),
                "entity_name": object_entity_name(obj),
                "is_ego": bool(getattr(obj, "is_ego", False)),
                "x": float_attr(kinematic, "x"),
                "y": float_attr(kinematic, "y"),
                "z": float_attr(kinematic, "z"),
                "yaw": float_attr(kinematic, "yaw"),
                "speed": float_attr(kinematic, "speed"),
                "acceleration": float_attr(kinematic, "acceleration"),
                "yaw_rate": float_attr(kinematic, "yaw_rate"),
                "yaw_acceleration": float_attr(kinematic, "yaw_acceleration"),
            }
            rows.append(
                LogRow(
                    stream=self.name,
                    row={field: values[field] for field in self._fields},
                )
            )

        return rows
