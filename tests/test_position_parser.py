import ctypes as ct
from types import SimpleNamespace

from simcore.utils.position import LanePosition, Position, WorldPosition
from simcore.utils.position_parser import PositionParser


class FakePositionFactory:
    def __init__(self) -> None:
        self.calls = []

    def from_lane(self, *, road_id: int, lane_id: int, s: float, offset: float):
        self.calls.append(("lane", road_id, lane_id, s, offset))
        return SimpleNamespace(x=road_id, y=lane_id, z=s)

    def from_world(self, *, x: float, y: float, z: float, h: float, p: float, r: float):
        self.calls.append(("world", x, y, z, h, p, r))
        return Position(
            lane=LanePosition(road_id=7, lane_id=-1, s=12.5, offset=0.25),
            world=WorldPosition(x=x, y=y, z=z, h=h, p=p, r=r, h_relative=0.0),
        )

    def close(self) -> None:
        self.calls.append(("close",))


def test_position_parser_parses_lane_position_value_schema() -> None:
    factory = FakePositionFactory()
    parser = PositionParser(factory)

    position = parser.parse(
        {
            "type": "LanePosition",
            "value": [12, -2, 34.5, 0.75],
        }
    )

    assert factory.calls == [("lane", 12, -2, 34.5, 0.75)]
    assert position.x == 12


def test_position_parser_parses_world_position_mapping_schema() -> None:
    factory = FakePositionFactory()
    parser = PositionParser(factory)

    position = parser.parse(
        {
            "type": "world_position",
            "x": 1.0,
            "y": 2.0,
            "z": 3.0,
            "h": 0.1,
        }
    )

    assert factory.calls == [("world", 1.0, 2.0, 3.0, 0.1, 0.0, 0.0)]
    assert position.y == 2.0


class Float32WorldPositionFactory(FakePositionFactory):
    def from_world(self, *, x: float, y: float, z: float, h: float, p: float, r: float):
        self.calls.append(("world", x, y, z, h, p, r))
        return Position(
            lane=LanePosition(road_id=7, lane_id=-1, s=12.5, offset=0.25),
            world=WorldPosition(
                x=ct.c_float(x).value,
                y=ct.c_float(y).value,
                z=ct.c_float(z).value,
                h=ct.c_float(h).value,
                p=ct.c_float(p).value,
                r=ct.c_float(r).value,
                h_relative=ct.c_float(0.75).value,
            ),
        )


def test_position_parser_keeps_raw_world_values_for_av_goal() -> None:
    factory = Float32WorldPositionFactory()
    parser = PositionParser(factory)
    raw_values = {
        "type": "WorldPosition",
        "x": 26.274,
        "y": -4.125,
        "z": 1.375,
        "h": 0.123456789,
        "p": -0.234567891,
        "r": 0.345678912,
    }

    position = parser.parse(raw_values)

    assert position.lane == LanePosition(road_id=7, lane_id=-1, s=12.5, offset=0.25)
    assert position.world == WorldPosition(
        x=raw_values["x"],
        y=raw_values["y"],
        z=raw_values["z"],
        h=raw_values["h"],
        p=raw_values["p"],
        r=raw_values["r"],
        h_relative=ct.c_float(0.75).value,
    )
    assert position.to_protobuf().world.x == raw_values["x"]
