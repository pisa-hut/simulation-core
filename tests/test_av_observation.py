from types import SimpleNamespace

import pytest
from pisa_api import av_server_pb2, object_pb2

from simcore.av_wrapper import AVWrapper
from simcore.runtime_actors import PreparedAgentObservation, PreparedObservation


class CopyField:
    def __init__(self) -> None:
        self.value = None

    def CopyFrom(self, value) -> None:
        self.value = value


class AgentEntry:
    def __init__(self) -> None:
        self.state = CopyField()
        self.tracking_id = None
        self.entity_name = None


class AgentEntries(list):
    def add(self) -> AgentEntry:
        entry = AgentEntry()
        self.append(entry)
        return entry


def test_copy_observation_populates_v2_proto_shape() -> None:
    ego = SimpleNamespace(name="ego-state")
    agent_state = SimpleNamespace(name="agent-state")
    observation = PreparedObservation(
        ego=ego,
        agents=(
            PreparedAgentObservation(
                state=agent_state,
                tracking_id=42,
                entity_name="CutInVehicle",
            ),
        ),
    )
    target = SimpleNamespace(ego=CopyField(), agents=AgentEntries())

    AVWrapper._copy_observation(target, observation)

    assert target.ego.value is ego
    assert target.agents[0].state.value is agent_state
    assert target.agents[0].tracking_id == 42
    assert target.agents[0].entity_name == "CutInVehicle"


def test_copy_observation_rejects_legacy_pisa_api() -> None:
    observation = PreparedObservation(ego=SimpleNamespace(), agents=())

    with pytest.raises(RuntimeError, match="does not provide the v2 Observation contract"):
        AVWrapper._copy_observation([], observation)


def test_reset_and_step_observation_copy_preserves_steering_presence() -> None:
    ego = object_pb2.ObjectState()
    ego.kinematic.steering_tire_angle = 0.25
    explicit_zero = object_pb2.ObjectState()
    explicit_zero.kinematic.steering_tire_angle = 0.0
    absent = object_pb2.ObjectState()
    observation = PreparedObservation(
        ego=ego,
        agents=(
            PreparedAgentObservation(state=explicit_zero, tracking_id=42),
            PreparedAgentObservation(state=absent, tracking_id=43),
        ),
    )
    reset_request = av_server_pb2.AvServerMessages.ResetRequest()
    step_request = av_server_pb2.AvServerMessages.StepRequest(timestamp_ns=123)

    AVWrapper._copy_observation(reset_request.initial_observation, observation)
    AVWrapper._copy_observation(step_request.observation, observation)

    for copied in (reset_request.initial_observation, step_request.observation):
        assert copied.ego.kinematic.HasField("steering_tire_angle")
        assert copied.ego.kinematic.steering_tire_angle == 0.25
        assert copied.agents[0].state.kinematic.HasField("steering_tire_angle")
        assert copied.agents[0].state.kinematic.steering_tire_angle == 0.0
        assert not copied.agents[1].state.kinematic.HasField("steering_tire_angle")
