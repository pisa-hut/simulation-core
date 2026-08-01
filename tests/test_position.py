import ctypes as ct

from simcore.utils.position import LanePosition, Position, PositionFactory, WorldPosition


class FakeRM:
    def __init__(self) -> None:
        self.world_args = None
        self.deleted_handles = []

    def RM_CreatePosition(self) -> int:
        return 7

    def RM_SetWorldPosition(
        self, handle: int, x: float, y: float, z: float, h: float, p: float, r: float
    ) -> int:
        self.world_args = (handle, x, y, z, h, p, r)
        return 0

    def RM_DeletePosition(self, handle: int) -> int:
        self.deleted_handles.append(handle)
        return 0


def test_position_factory_keeps_raw_world_values_after_rmlib_snapshot() -> None:
    raw_values = {
        "x": 26.274,
        "y": -4.125,
        "z": 1.375,
        "h": 0.123456789,
        "p": -0.234567891,
        "r": 0.345678912,
    }
    native_snapshot = Position(
        lane=LanePosition(road_id=7, lane_id=-1, s=12.5, offset=0.25),
        world=WorldPosition(
            x=ct.c_float(raw_values["x"]).value,
            y=ct.c_float(raw_values["y"]).value,
            z=ct.c_float(raw_values["z"]).value,
            h=ct.c_float(raw_values["h"]).value,
            p=ct.c_float(raw_values["p"]).value,
            r=ct.c_float(raw_values["r"]).value,
            h_relative=ct.c_float(0.75).value,
        ),
    )
    fake_rm = FakeRM()
    factory = PositionFactory.__new__(PositionFactory)
    factory._closed = False
    factory._rm = fake_rm
    factory._make_snapshot_from_handle = lambda handle: native_snapshot

    position = factory.from_world(**raw_values)

    assert fake_rm.world_args == (
        7,
        raw_values["x"],
        raw_values["y"],
        raw_values["z"],
        raw_values["h"],
        raw_values["p"],
        raw_values["r"],
    )
    assert fake_rm.deleted_handles == [7]
    assert position.lane == native_snapshot.lane
    assert position.world == WorldPosition(
        **raw_values,
        h_relative=native_snapshot.world.h_relative,
    )
    assert position.to_protobuf().world.x == raw_values["x"]
