from __future__ import annotations

import json
import math
from typing import Any

from google.protobuf.json_format import MessageToDict
from pisa_api import control_pb2

from simcore.monitoring.log_manager import LogStream
from simcore.monitoring.sample import LogRow, MonitorSample

from .base import Recorder

FIELDS = (
    "step_index",
    "sim_time_ms",
    "control_type",
    "throttle",
    "brake",
    "steer",
    "speed",
    "acceleration",
    "steering_angle",
    "steering_angle_velocity",
    "jerk",
    "payload_json",
)

ALIASES = {
    "brake": ("brake", "break"),
    "steer": ("steer", "steering"),
    "steering_angle": ("steering_angle", "steeringAngle"),
    "steering_angle_velocity": (
        "steering_angle_velocity",
        "steeringAngleVelocity",
    ),
}


class ControlCommandsRecorder(Recorder):
    def __init__(self, config: dict):
        super().__init__(config)
        selected = config.get("fields", FIELDS)
        if not isinstance(selected, (list, tuple)):
            raise ValueError(f"Recorder {self.name!r} config 'fields' must be a list")
        unknown = sorted(set(selected) - set(FIELDS))
        if unknown:
            raise ValueError(f"Unknown field(s) for recorder {self.name!r}: {', '.join(unknown)}")
        self._fields = tuple(str(field) for field in selected)
        payload_precision = config.get("payload_float_precision")
        self._payload_float_precision = (
            None if payload_precision is None else max(0, int(payload_precision))
        )

    def streams(self) -> list[LogStream]:
        return [
            LogStream(
                name=self.name,
                filename=self.output,
                fields=self._fields,
            )
        ]

    def record(self, sample: MonitorSample) -> list[LogRow]:
        mode, payload = control_parts(sample.control)
        if self._payload_float_precision is not None:
            payload = _round_floats(payload, self._payload_float_precision)
        row = {
            "step_index": sample.step_index,
            "sim_time_ms": sample.sim_time_ms,
            "control_type": mode,
            "payload_json": json.dumps(
                payload,
                sort_keys=True,
                separators=(",", ":"),
            ),
        }
        for field in FIELDS:
            if field in row:
                continue
            row[field] = first_finite(
                payload,
                ALIASES.get(field, (field,)),
            )
        return [
            LogRow(
                stream=self.name,
                row={field: row.get(field) for field in self._fields},
            )
        ]


def control_parts(control: Any) -> tuple[str, dict[str, Any]]:
    if control is None:
        return "none", {}
    if hasattr(control, "mode") and hasattr(control, "payload"):
        try:
            mode = control_pb2.CtrlMode.Name(int(control.mode)).lower()
        except TypeError, ValueError:
            mode = str(control.mode).lower()
        try:
            payload = MessageToDict(
                control.payload,
                preserving_proto_field_name=True,
            )
        except Exception:
            payload = {}
        return mode, payload if isinstance(payload, dict) else {}
    return "unknown", {}


def first_finite(
    payload: dict[str, Any],
    aliases: tuple[str, ...],
) -> float | None:
    for name in aliases:
        try:
            value = float(payload[name])
        except KeyError, TypeError, ValueError:
            continue
        if math.isfinite(value):
            return value
    return None


def _round_floats(value: Any, precision: int) -> Any:
    if isinstance(value, float):
        return round(value, precision)
    if isinstance(value, dict):
        return {key: _round_floats(item, precision) for key, item in value.items()}
    if isinstance(value, list):
        return [_round_floats(item, precision) for item in value]
    return value
