from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Literal

from simcore.runtime_actors import ActorSelector, parse_actor_selector

from .utils import (
    float_attr,
    object_actor_id,
    object_entity_name,
    object_kinematic,
    object_sim_tracking_id,
)

Transition = Literal["enter", "exit"]
Side = Literal["negative", "inside", "positive", "unknown"]


@dataclass(frozen=True)
class ActorPosition:
    actor_id: int
    sim_tracking_id: int | None
    entity_name: str | None
    is_ego: bool
    x: float
    y: float
    z: float | None


@dataclass(frozen=True)
class SpatialEvent:
    event_name: str
    event_type: str
    actor: ActorPosition
    details: dict[str, Any]


@dataclass(frozen=True)
class ActorFilter:
    match_all: bool
    selectors: tuple[ActorSelector, ...]

    @classmethod
    def from_config(cls, value: Any, *, field_name: str) -> ActorFilter:
        if _is_all(value):
            return cls(match_all=True, selectors=())
        raw_selectors = value if isinstance(value, list | tuple) else [value]
        if not raw_selectors:
            raise ValueError(f"{field_name} must not be empty")
        selectors = tuple(
            parse_actor_selector(raw, field_name=f"{field_name}[{index}]")
            for index, raw in enumerate(raw_selectors)
        )
        return cls(match_all=False, selectors=selectors)

    def matches(self, actor: Any) -> bool:
        if self.match_all:
            return True
        return any(selector.matches(actor) for selector in self.selectors)


@dataclass
class _ActorHistory:
    position: ActorPosition
    last_nonzero_side: Literal["negative", "positive"] | None = None


class SpatialEventRule:
    def __init__(self, config: dict[str, Any], *, position_parser: Any):
        self.name = _required_name(config.get("name"), "spatial event name")
        self.actors = ActorFilter.from_config(
            config.get("actors"), field_name=f"spatial_events[{self.name}].actors"
        )
        self.kind = str(config.get("type", "")).strip().lower()
        self._history: dict[int, _ActorHistory] = {}

        if self.kind == "point":
            self._configure_point(config, position_parser)
        elif self.kind == "line":
            self._configure_line(config)
        else:
            raise ValueError(
                f"Spatial event {self.name!r} type must be 'point' or 'line', "
                f"got: {config.get('type')!r}"
            )

    def _configure_point(self, config: dict[str, Any], position_parser: Any) -> None:
        raw_position = config.get("position")
        if raw_position is None:
            raise ValueError(f"Point spatial event {self.name!r} requires 'position'")
        self.position_type = _position_type(raw_position)
        if position_parser is not None:
            position = position_parser.parse(
                raw_position, field_name=f"spatial_events[{self.name}].position"
            )
            raw_x = position.x
            raw_y = position.y
            raw_z = getattr(position, "z", None)
        elif self.position_type == "WorldPosition":
            raw_x, raw_y, raw_z = _world_coordinates(
                raw_position, field_name=f"spatial_events[{self.name}].position"
            )
        elif self.position_type == "LanePosition":
            raise ValueError(
                f"Point spatial event {self.name!r} requires a PositionParser to parse LanePosition"
            )
        else:
            raise ValueError(
                f"Point spatial event {self.name!r} position.type must be "
                f"WorldPosition or LanePosition, got: {self.position_type!r}"
            )
        self.target_x = _finite_float(raw_x, f"spatial event {self.name!r} position.x")
        self.target_y = _finite_float(raw_y, f"spatial event {self.name!r} position.y")
        self.target_z = _optional_finite_float(raw_z, f"spatial event {self.name!r} position.z")
        self.radius_m = _nonnegative_float(
            config.get("radius_m", 1.0), f"spatial event {self.name!r} radius_m"
        )
        self.transitions = _parse_transitions(config, self.name)

    def _configure_line(self, config: dict[str, Any]) -> None:
        self.axis = str(config.get("axis", "")).strip().lower()
        if self.axis not in {"x", "y"}:
            raise ValueError(
                f"Line spatial event {self.name!r} axis must be 'x' or 'y', "
                f"got: {config.get('axis')!r}"
            )
        self.value = _finite_float(config.get("value"), f"line spatial event {self.name!r} value")
        self.mode = str(config.get("mode", "")).strip().lower()
        if self.mode == "cross":
            self.direction = str(config.get("direction", "any")).strip().lower()
            allowed = {"any", "negative_to_positive", "positive_to_negative"}
            if self.direction not in allowed:
                raise ValueError(
                    f"Line spatial event {self.name!r} direction must be one of "
                    f"{', '.join(sorted(allowed))}, got: {config.get('direction')!r}"
                )
        elif self.mode == "near":
            if "tolerance_m" not in config:
                raise ValueError(
                    f"Line spatial event {self.name!r} mode 'near' requires 'tolerance_m'"
                )
            self.tolerance_m = _nonnegative_float(
                config["tolerance_m"], f"line spatial event {self.name!r} tolerance_m"
            )
            self.transitions = _parse_transitions(config, self.name)
        else:
            raise ValueError(
                f"Line spatial event {self.name!r} mode must be 'cross' or 'near', "
                f"got: {config.get('mode')!r}"
            )

    def reset(self) -> None:
        self._history.clear()

    def record(self, runtime_frame: Any) -> list[SpatialEvent]:
        matched_actors = []
        for obj in getattr(runtime_frame, "objects", None) or ():
            if not self.actors.matches(obj):
                continue
            position = _actor_position(obj)
            if position is not None:
                matched_actors.append(position)
        matched_actors.sort(key=lambda actor: actor.actor_id)

        present_ids = {actor.actor_id for actor in matched_actors}
        for missing_actor_id in self._history.keys() - present_ids:
            del self._history[missing_actor_id]

        events = []
        for actor in matched_actors:
            history = self._history.get(actor.actor_id)
            if self.kind == "point":
                events.extend(self._record_point(actor, history))
                next_history = _ActorHistory(position=actor)
            elif self.mode == "near":
                events.extend(self._record_line_near(actor, history))
                next_history = _ActorHistory(position=actor)
            else:
                events.extend(self._record_line_cross(actor, history))
                side = self._strict_line_side(actor)
                last_side = history.last_nonzero_side if history else None
                if side != "inside":
                    last_side = side
                next_history = _ActorHistory(position=actor, last_nonzero_side=last_side)
            self._history[actor.actor_id] = next_history
        return events

    def _record_point(
        self, actor: ActorPosition, history: _ActorHistory | None
    ) -> list[SpatialEvent]:
        current_inside = self._point_inside(actor)
        if history is None:
            if current_inside and "enter" in self.transitions:
                return [
                    self._event(
                        "point_enter",
                        actor,
                        previous=None,
                        geometry=self._point_geometry(),
                        from_side="unknown",
                        to_side="inside",
                    )
                ]
            return []

        previous = history.position
        previous_inside = self._point_inside(previous)
        intersections = _segment_circle_intersections(
            previous.x,
            previous.y,
            actor.x,
            actor.y,
            self.target_x,
            self.target_y,
            self.radius_m,
        )
        events = []
        if not previous_inside and current_inside:
            if "enter" in self.transitions:
                events.append(
                    self._event(
                        "point_enter",
                        actor,
                        previous=previous,
                        geometry=self._point_geometry(),
                        from_side="outside",
                        to_side="inside",
                        boundary_position=intersections[0] if intersections else None,
                    )
                )
        elif previous_inside and not current_inside:
            if "exit" in self.transitions:
                events.append(
                    self._event(
                        "point_exit",
                        actor,
                        previous=previous,
                        geometry=self._point_geometry(),
                        from_side="inside",
                        to_side="outside",
                        boundary_position=intersections[-1] if intersections else None,
                    )
                )
        elif not previous_inside and not current_inside and intersections:
            if "enter" in self.transitions:
                events.append(
                    self._event(
                        "point_enter",
                        actor,
                        previous=previous,
                        geometry=self._point_geometry(),
                        from_side="outside",
                        to_side="inside",
                        boundary_position=intersections[0],
                    )
                )
            if "exit" in self.transitions:
                events.append(
                    self._event(
                        "point_exit",
                        actor,
                        previous=previous,
                        geometry=self._point_geometry(),
                        from_side="inside",
                        to_side="outside",
                        boundary_position=intersections[-1],
                    )
                )
        return events

    def _record_line_near(
        self, actor: ActorPosition, history: _ActorHistory | None
    ) -> list[SpatialEvent]:
        current_side = self._line_band_side(actor)
        if history is None:
            if current_side == "inside" and "enter" in self.transitions:
                return [
                    self._event(
                        "line_near_enter",
                        actor,
                        previous=None,
                        geometry=self._line_geometry(),
                        from_side="unknown",
                        to_side="inside",
                    )
                ]
            return []

        previous = history.position
        previous_side = self._line_band_side(previous)
        events = []
        if previous_side != "inside" and current_side == "inside":
            if "enter" in self.transitions:
                events.append(
                    self._event(
                        "line_near_enter",
                        actor,
                        previous=previous,
                        geometry=self._line_geometry(),
                        from_side=previous_side,
                        to_side="inside",
                        boundary_position=self._line_band_intersection(
                            previous, actor, previous_side
                        ),
                    )
                )
        elif previous_side == "inside" and current_side != "inside":
            if "exit" in self.transitions:
                events.append(
                    self._event(
                        "line_near_exit",
                        actor,
                        previous=previous,
                        geometry=self._line_geometry(),
                        from_side="inside",
                        to_side=current_side,
                        boundary_position=self._line_band_intersection(
                            previous, actor, current_side
                        ),
                    )
                )
        elif (
            previous_side != "inside" and current_side != "inside" and previous_side != current_side
        ):
            if "enter" in self.transitions:
                events.append(
                    self._event(
                        "line_near_enter",
                        actor,
                        previous=previous,
                        geometry=self._line_geometry(),
                        from_side=previous_side,
                        to_side="inside",
                        boundary_position=self._line_band_intersection(
                            previous, actor, previous_side
                        ),
                    )
                )
            if "exit" in self.transitions:
                events.append(
                    self._event(
                        "line_near_exit",
                        actor,
                        previous=previous,
                        geometry=self._line_geometry(),
                        from_side="inside",
                        to_side=current_side,
                        boundary_position=self._line_band_intersection(
                            previous, actor, current_side
                        ),
                    )
                )
        return events

    def _record_line_cross(
        self, actor: ActorPosition, history: _ActorHistory | None
    ) -> list[SpatialEvent]:
        if history is None:
            return []
        current_side = self._strict_line_side(actor)
        previous_known_side = history.last_nonzero_side
        if (
            current_side == "inside"
            or previous_known_side is None
            or current_side == previous_known_side
        ):
            return []

        direction = f"{previous_known_side}_to_{current_side}"
        if self.direction != "any" and self.direction != direction:
            return []
        previous = history.position
        return [
            self._event(
                "line_cross",
                actor,
                previous=previous,
                geometry=self._line_geometry(),
                from_side=previous_known_side,
                to_side=current_side,
                boundary_position=self._line_intersection(previous, actor, self.value),
                direction=direction,
            )
        ]

    def _point_inside(self, actor: ActorPosition) -> bool:
        return math.hypot(actor.x - self.target_x, actor.y - self.target_y) <= self.radius_m

    def _strict_line_side(self, actor: ActorPosition) -> Side:
        distance = self._line_coordinate(actor) - self.value
        if distance < 0:
            return "negative"
        if distance > 0:
            return "positive"
        return "inside"

    def _line_band_side(self, actor: ActorPosition) -> Side:
        distance = self._line_coordinate(actor) - self.value
        if distance < -self.tolerance_m:
            return "negative"
        if distance > self.tolerance_m:
            return "positive"
        return "inside"

    def _line_coordinate(self, actor: ActorPosition) -> float:
        return actor.x if self.axis == "x" else actor.y

    def _line_band_intersection(
        self,
        previous: ActorPosition,
        current: ActorPosition,
        outside_side: Side,
    ) -> dict[str, float] | None:
        boundary = self.value - self.tolerance_m
        if outside_side == "positive":
            boundary = self.value + self.tolerance_m
        return self._line_intersection(previous, current, boundary)

    def _line_intersection(
        self, previous: ActorPosition, current: ActorPosition, value: float
    ) -> dict[str, float] | None:
        start = self._line_coordinate(previous)
        end = self._line_coordinate(current)
        if end == start:
            return None
        ratio = (value - start) / (end - start)
        if ratio < 0 or ratio > 1:
            return None
        return {
            "x": previous.x + ratio * (current.x - previous.x),
            "y": previous.y + ratio * (current.y - previous.y),
        }

    def _point_geometry(self) -> dict[str, Any]:
        return {
            "type": "point",
            "position_type": self.position_type,
            "x": self.target_x,
            "y": self.target_y,
            "z": self.target_z,
            "radius_m": self.radius_m,
        }

    def _line_geometry(self) -> dict[str, Any]:
        geometry = {
            "type": "line",
            "axis": self.axis,
            "value": self.value,
            "mode": self.mode,
        }
        if self.mode == "near":
            geometry["tolerance_m"] = self.tolerance_m
        return geometry

    def _event(
        self,
        event_type: str,
        actor: ActorPosition,
        *,
        previous: ActorPosition | None,
        geometry: dict[str, Any],
        from_side: str,
        to_side: str,
        boundary_position: dict[str, float] | None = None,
        direction: str | None = None,
    ) -> SpatialEvent:
        motion = _motion(previous, actor)
        details = {
            "geometry": geometry,
            "previous_position": _position_dict(previous),
            "current_position": _position_dict(actor),
            "motion": motion,
            "from_side": from_side,
            "to_side": to_side,
            "boundary_position": boundary_position,
        }
        if direction is not None:
            details["direction"] = direction
        return SpatialEvent(
            event_name=self.name,
            event_type=event_type,
            actor=actor,
            details=details,
        )


class SpatialEventDetector:
    def __init__(self, configs: Any, *, position_parser: Any):
        if configs is None:
            configs = []
        if not isinstance(configs, list):
            raise ValueError("ScenarioEventsRecorder config 'spatial_events' must be a list")
        names = []
        self.rules = []
        for index, config in enumerate(configs):
            if not isinstance(config, dict):
                raise ValueError(
                    f"ScenarioEventsRecorder spatial_events[{index}] must be a mapping"
                )
            rule = SpatialEventRule(config, position_parser=position_parser)
            names.append(rule.name)
            self.rules.append(rule)
        duplicate_names = sorted({name for name in names if names.count(name) > 1})
        if duplicate_names:
            raise ValueError(
                "ScenarioEventsRecorder spatial event names must be unique, duplicates: "
                + ", ".join(duplicate_names)
            )

    def reset(self) -> None:
        for rule in self.rules:
            rule.reset()

    def record(self, runtime_frame: Any) -> list[SpatialEvent]:
        events = []
        for rule in self.rules:
            events.extend(rule.record(runtime_frame))
        return events


def _actor_position(obj: Any) -> ActorPosition | None:
    kinematic = object_kinematic(obj)
    x = float_attr(kinematic, "x")
    y = float_attr(kinematic, "y")
    if x is None or y is None or not math.isfinite(x) or not math.isfinite(y):
        return None
    z = float_attr(kinematic, "z")
    if z is not None and not math.isfinite(z):
        z = None
    return ActorPosition(
        actor_id=object_actor_id(obj),
        sim_tracking_id=object_sim_tracking_id(obj),
        entity_name=object_entity_name(obj),
        is_ego=bool(getattr(obj, "is_ego", False)),
        x=x,
        y=y,
        z=z,
    )


def _parse_transitions(config: dict[str, Any], name: str) -> frozenset[Transition]:
    raw = config.get("transitions", ["enter", "exit"])
    if not isinstance(raw, list | tuple | set) or not raw:
        raise ValueError(f"Spatial event {name!r} transitions must be a non-empty list")
    transitions = frozenset(str(value).strip().lower() for value in raw)
    unsupported = transitions - {"enter", "exit"}
    if unsupported:
        raise ValueError(
            f"Spatial event {name!r} transitions only support enter/exit, "
            f"got: {', '.join(sorted(unsupported))}"
        )
    return transitions


def _segment_circle_intersections(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    center_x: float,
    center_y: float,
    radius: float,
) -> list[dict[str, float]]:
    dx = x2 - x1
    dy = y2 - y1
    a = dx * dx + dy * dy
    if a == 0:
        return []
    offset_x = x1 - center_x
    offset_y = y1 - center_y
    b = 2 * (offset_x * dx + offset_y * dy)
    c = offset_x * offset_x + offset_y * offset_y - radius * radius
    discriminant = b * b - 4 * a * c
    if discriminant < 0:
        return []
    root = math.sqrt(max(0.0, discriminant))
    ratios = sorted(
        {ratio for ratio in ((-b - root) / (2 * a), (-b + root) / (2 * a)) if 0 <= ratio <= 1}
    )
    return [{"x": x1 + ratio * dx, "y": y1 + ratio * dy} for ratio in ratios]


def _motion(previous: ActorPosition | None, current: ActorPosition) -> dict[str, float] | None:
    if previous is None:
        return None
    dx = current.x - previous.x
    dy = current.y - previous.y
    return {
        "dx": dx,
        "dy": dy,
        "heading_rad": math.atan2(dy, dx) if dx != 0 or dy != 0 else None,
    }


def _position_dict(position: ActorPosition | None) -> dict[str, float | None] | None:
    if position is None:
        return None
    return {"x": position.x, "y": position.y, "z": position.z}


def _position_type(raw_position: Any) -> str:
    if not isinstance(raw_position, dict):
        return "unknown"
    normalized = str(raw_position.get("type", "WorldPosition")).replace("_", "").lower()
    if normalized == "laneposition":
        return "LanePosition"
    if normalized == "worldposition":
        return "WorldPosition"
    return str(raw_position.get("type"))


def _world_coordinates(raw_position: Any, *, field_name: str) -> tuple[Any, Any, Any | None]:
    if not isinstance(raw_position, dict):
        raise ValueError(f"{field_name} must be a mapping, got: {raw_position!r}")
    if "value" in raw_position:
        values = raw_position["value"]
        if not isinstance(values, list | tuple) or len(values) < 2:
            raise ValueError(f"{field_name}.value for WorldPosition must include x and y")
        return values[0], values[1], values[2] if len(values) > 2 else 0.0
    if "x" not in raw_position or "y" not in raw_position:
        raise ValueError(f"{field_name} for WorldPosition requires x and y")
    return raw_position["x"], raw_position["y"], raw_position.get("z", 0.0)


def _is_all(value: Any) -> bool:
    return isinstance(value, str) and value.strip().lower() == "all"


def _required_name(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    return value.strip()


def _finite_float(value: Any, field_name: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be a number, got: {value!r}") from exc
    if not math.isfinite(number):
        raise ValueError(f"{field_name} must be finite, got: {value!r}")
    return number


def _optional_finite_float(value: Any, field_name: str) -> float | None:
    if value is None:
        return None
    return _finite_float(value, field_name)


def _nonnegative_float(value: Any, field_name: str) -> float:
    number = _finite_float(value, field_name)
    if number < 0:
        raise ValueError(f"{field_name} must be >= 0, got: {number}")
    return number
