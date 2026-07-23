from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from simcore.monitoring.recorder_registry import build_recorders
from simcore.monitoring.recorders.scenario_events import ScenarioEventsRecorder
from simcore.monitoring.sample import MonitorSample

DEFAULT_PARSER = object()


class FakePositionParser:
    def __init__(self) -> None:
        self.calls = []

    def parse(self, raw_position, field_name: str):
        self.calls.append((raw_position, field_name))
        if str(raw_position.get("type", "")).lower() == "laneposition":
            return SimpleNamespace(x=10.0, y=20.0, z=0.0)
        return SimpleNamespace(
            x=float(raw_position["x"]),
            y=float(raw_position["y"]),
            z=float(raw_position.get("z", 0.0)),
        )


def make_actor(
    actor_id: int,
    x: float,
    y: float,
    *,
    entity_name: str | None = None,
    is_ego: bool = False,
):
    return SimpleNamespace(
        actor_id=actor_id,
        sim_tracking_id=100 + actor_id,
        entity_name=entity_name,
        is_ego=is_ego,
        kinematic=SimpleNamespace(x=x, y=y, z=0.0),
    )


def sample(step_index: int, *actors) -> MonitorSample:
    return MonitorSample(
        step_index=step_index,
        sim_time_ns=step_index * 100_000_000,
        runtime_frame=SimpleNamespace(objects=actors, collision=[]),
        control=None,
    )


def spatial_rows(recorder: ScenarioEventsRecorder, value: MonitorSample):
    return [
        row.row
        for row in recorder.update(value)
        if row.row["event_type"]
        not in {"scenario_start", "collision", "stop_condition", "scenario_end"}
    ]


def make_recorder(*spatial_events, position_parser=DEFAULT_PARSER) -> ScenarioEventsRecorder:
    if position_parser is DEFAULT_PARSER:
        position_parser = FakePositionParser()
    return ScenarioEventsRecorder(
        {
            "type": "scenario_events",
            "name": "scenario_events",
            "spatial_events": list(spatial_events),
            "_context": {"position_parser": position_parser},
        }
    )


def test_point_records_initial_enter_and_identity() -> None:
    recorder = make_recorder(
        {
            "name": "ego_at_goal",
            "actors": {"role": "ego"},
            "type": "point",
            "position": {"type": "WorldPosition", "x": 1.0, "y": 2.0},
        }
    )

    rows = spatial_rows(
        recorder,
        sample(0, make_actor(0, 1.5, 2.0, entity_name="Ego", is_ego=True)),
    )

    assert len(rows) == 1
    assert rows[0]["event_type"] == "point_enter"
    assert rows[0]["event_name"] == "ego_at_goal"
    assert rows[0]["actor_id"] == 0
    assert rows[0]["actor_sim_tracking_id"] == 100
    assert rows[0]["actor_entity_name"] == "Ego"
    assert rows[0]["actor_is_ego"] is True
    assert rows[0]["source"] == "runner_spatial"
    details = json.loads(rows[0]["details_json"])
    assert details["geometry"]["radius_m"] == 1.0
    assert details["previous_position"] is None
    assert details["motion"] is None
    assert details["from_side"] == "unknown"


def test_world_position_value_schema_does_not_require_map_parser() -> None:
    recorder = make_recorder(
        {
            "name": "world_point",
            "actors": "all",
            "type": "point",
            "position": {"type": "WorldPosition", "value": [3.0, 4.0, 2.0]},
            "radius_m": 0.0,
        },
        position_parser=None,
    )

    rows = spatial_rows(recorder, sample(0, make_actor(1, 3.0, 4.0)))

    assert [row["event_type"] for row in rows] == ["point_enter"]
    geometry = json.loads(rows[0]["details_json"])["geometry"]
    assert geometry == {
        "position_type": "WorldPosition",
        "radius_m": 0.0,
        "type": "point",
        "x": 3.0,
        "y": 4.0,
        "z": 2.0,
    }


def test_point_detects_full_between_frame_pass_through_in_order() -> None:
    recorder = make_recorder(
        {
            "name": "all_touch_origin",
            "actors": "all",
            "type": "point",
            "position": {"x": 0.0, "y": 0.0},
            "radius_m": 1.0,
        }
    )

    assert spatial_rows(recorder, sample(0, make_actor(3, -2.0, 0.0))) == []
    rows = spatial_rows(recorder, sample(1, make_actor(3, 2.0, 0.0)))

    assert [row["event_type"] for row in rows] == ["point_enter", "point_exit"]
    assert all(row["step_index"] == 1 and row["sim_time_ms"] == 100.0 for row in rows)
    enter_details, exit_details = [json.loads(row["details_json"]) for row in rows]
    assert enter_details["boundary_position"] == {"x": -1.0, "y": 0.0}
    assert exit_details["boundary_position"] == {"x": 1.0, "y": 0.0}
    assert enter_details["motion"] == {"dx": 4.0, "dy": 0.0, "heading_rad": 0.0}


def test_point_stays_quiet_inside_then_records_exit_and_reentry() -> None:
    recorder = make_recorder(
        {
            "name": "ego_zone",
            "actors": "ego",
            "type": "point",
            "position": {"x": 0.0, "y": 0.0},
        }
    )

    def ego(x: float):
        return make_actor(0, x, 0.0, is_ego=True)

    assert [row["event_type"] for row in spatial_rows(recorder, sample(0, ego(0.0)))] == [
        "point_enter"
    ]
    assert spatial_rows(recorder, sample(1, ego(0.5))) == []
    assert [row["event_type"] for row in spatial_rows(recorder, sample(2, ego(2.0)))] == [
        "point_exit"
    ]
    assert [row["event_type"] for row in spatial_rows(recorder, sample(3, ego(0.0)))] == [
        "point_enter"
    ]


def test_line_cross_waits_through_exact_line_and_filters_direction() -> None:
    recorder = make_recorder(
        {
            "name": "cross_y",
            "actors": {"entity_name": "Car"},
            "type": "line",
            "axis": "y",
            "value": 6.0,
            "mode": "cross",
            "direction": "negative_to_positive",
        }
    )

    def car(y: float):
        return make_actor(2, 0.0, y, entity_name="Car")

    assert spatial_rows(recorder, sample(0, car(5.0))) == []
    assert spatial_rows(recorder, sample(1, car(6.0))) == []
    rows = spatial_rows(recorder, sample(2, car(7.0)))
    assert [row["event_type"] for row in rows] == ["line_cross"]
    details = json.loads(rows[0]["details_json"])
    assert details["direction"] == "negative_to_positive"
    assert details["from_side"] == "negative"
    assert details["to_side"] == "positive"
    assert details["boundary_position"] == {"x": 0.0, "y": 6.0}

    assert spatial_rows(recorder, sample(3, car(5.0))) == []


def test_line_near_detects_full_band_pass_through() -> None:
    recorder = make_recorder(
        {
            "name": "near_x",
            "actors": "all",
            "type": "line",
            "axis": "x",
            "value": 10.0,
            "mode": "near",
            "tolerance_m": 0.5,
        }
    )

    assert spatial_rows(recorder, sample(0, make_actor(4, 9.0, 1.0))) == []
    rows = spatial_rows(recorder, sample(1, make_actor(4, 11.0, 3.0)))

    assert [row["event_type"] for row in rows] == ["line_near_enter", "line_near_exit"]
    enter_details, exit_details = [json.loads(row["details_json"]) for row in rows]
    assert enter_details["boundary_position"] == {"x": 9.5, "y": 1.5}
    assert exit_details["boundary_position"] == {"x": 10.5, "y": 2.5}
    assert enter_details["from_side"] == "negative"
    assert exit_details["to_side"] == "positive"


def test_missing_actor_clears_history_and_reappearance_is_initial_enter() -> None:
    recorder = make_recorder(
        {
            "name": "agent_zone",
            "actors": {"entity_name": "Agent"},
            "type": "point",
            "position": {"x": 0.0, "y": 0.0},
        }
    )

    assert spatial_rows(recorder, sample(0, make_actor(7, 2.0, 0.0, entity_name="Agent"))) == []
    assert spatial_rows(recorder, sample(1)) == []
    rows = spatial_rows(recorder, sample(2, make_actor(7, 0.0, 0.0, entity_name="Agent")))

    assert [row["event_type"] for row in rows] == ["point_enter"]
    assert json.loads(rows[0]["details_json"])["previous_position"] is None


def test_selector_list_orders_matching_actors_and_reset_rearms_initial_enter() -> None:
    recorder = make_recorder(
        {
            "name": "selected_zone",
            "actors": [{"entity_name": "First"}, {"role": "ego"}],
            "type": "point",
            "position": {"x": 0.0, "y": 0.0},
        }
    )
    actors = (
        make_actor(5, 0.0, 0.0, entity_name="First"),
        make_actor(0, 0.0, 0.0, entity_name="Ego", is_ego=True),
        make_actor(2, 0.0, 0.0, entity_name="Ignored"),
    )

    rows = spatial_rows(recorder, sample(0, *actors))
    assert [row["actor_id"] for row in rows] == [0, 5]

    recorder.reset()
    rows = spatial_rows(recorder, sample(0, *actors))
    assert [row["actor_id"] for row in rows] == [0, 5]


def test_lane_position_uses_context_injected_by_recorder_builder() -> None:
    parser = FakePositionParser()
    recorder = build_recorders(
        [
            {
                "type": "scenario_events",
                "spatial_events": [
                    {
                        "name": "lane_point",
                        "actors": "all",
                        "type": "point",
                        "position": {
                            "type": "LanePosition",
                            "road_id": 1,
                            "lane_id": -1,
                            "s": 5.0,
                        },
                    }
                ],
            }
        ],
        context={"position_parser": parser},
    )[0]

    rows = spatial_rows(recorder, sample(0, make_actor(1, 10.0, 20.0)))

    assert [row["event_type"] for row in rows] == ["point_enter"]
    assert parser.calls[0][1] == "spatial_events[lane_point].position"
    assert json.loads(rows[0]["details_json"])["geometry"]["position_type"] == "LanePosition"


@pytest.mark.parametrize(
    ("event", "message"),
    [
        (
            {"name": "missing_actor", "type": "point", "position": {"x": 0, "y": 0}},
            "actors",
        ),
        (
            {"name": "bad_axis", "actors": "all", "type": "line", "axis": "z", "value": 0},
            "axis",
        ),
        (
            {
                "name": "bad_direction",
                "actors": "all",
                "type": "line",
                "axis": "x",
                "value": 0,
                "mode": "cross",
                "direction": "north",
            },
            "direction",
        ),
        (
            {
                "name": "missing_tolerance",
                "actors": "all",
                "type": "line",
                "axis": "x",
                "value": 0,
                "mode": "near",
            },
            "tolerance_m",
        ),
    ],
)
def test_spatial_event_config_validation(event, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        make_recorder(event)


def test_spatial_event_names_must_be_unique() -> None:
    event = {
        "name": "same",
        "actors": "all",
        "type": "line",
        "axis": "x",
        "value": 0,
        "mode": "cross",
    }
    with pytest.raises(ValueError, match="must be unique"):
        make_recorder(event, event)
