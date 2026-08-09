from importlib.metadata import version

from pisa_api import object_pb2


def test_installed_pisa_api_has_presence_aware_steering_contract() -> None:
    fields = object_pb2.ObjectKinematic.DESCRIPTOR.fields_by_name

    assert version("pisa-api") == "0.4.3"
    assert fields["speed"].number == 6
    assert fields["linear_velocity"].number == 10
    assert fields["steering_tire_angle"].number == 11

    kinematic = object_pb2.ObjectKinematic()
    assert not kinematic.HasField("steering_tire_angle")
    kinematic.steering_tire_angle = 0.0
    assert kinematic.HasField("steering_tire_angle")
