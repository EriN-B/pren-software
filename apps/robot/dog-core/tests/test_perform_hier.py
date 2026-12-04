"""Exercise the person and shoe approach with recorded detections and a fake clock."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from dog_core.states import perform_hier
from dog_core.uart import DRIVE_SPEED, Uart

PERSON = [40, 10, 120, 90]
CROPPED = [40, 0, 160, 100]
SHOE = [70, 80, 90, 95]
FAR_SHOE = [70, 30, 90, 40]
NEAR_SHOE = [70, 45, 90, 60]
CLOSE_SHOE = [70, 70, 110, 85]


def detections(person=None, shoes=()):
    boxes = ([person] if person is not None else []) + list(shoes)
    return SimpleNamespace(
        names={0: "person", 1: "shoe"},
        boxes=SimpleNamespace(
            xyxy=SimpleNamespace(tolist=lambda: boxes),
            conf=SimpleNamespace(tolist=lambda: [0.9] * len(boxes)),
            cls=SimpleNamespace(
                tolist=lambda: ([0] if person is not None else []) + [1] * len(shoes)
            ),
        ),
    )


@pytest.fixture
def clock(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(
        perform_hier,
        "time",
        SimpleNamespace(
            monotonic=lambda: now[0],
            sleep=lambda delay: now.__setitem__(0, now[0] + delay),
        ),
    )
    return now


def machine_for(*frames, repeat_empty=False):
    commands = []
    pending = iter(frames)
    frame = SimpleNamespace(shape=(100, 200, 3))
    model = Mock()
    current = [None]

    def read():
        try:
            current[0] = next(pending)
        except StopIteration:
            if not repeat_empty:
                return False, None
            current[0] = detections()
        return True, frame

    camera = Mock()
    camera.read.side_effect = read
    model.get_people_and_shoes.side_effect = lambda image: current[0]
    uart = Mock(spec=Uart)
    uart.drive.side_effect = lambda speed, angle: commands.append(
        ("drive", speed, angle)
    )
    uart.stop.side_effect = lambda: commands.append(("stop",))
    uart.head_tilt.side_effect = lambda deg: commands.append(("head_tilt", deg))
    uart.rotate.side_effect = lambda deg: commands.append(("rotate", deg))
    machine = SimpleNamespace(
        shared=SimpleNamespace(
            camera=camera, object_model=model, uart=uart, logger=Mock()
        ),
        go_to_standing_idle=Mock(side_effect=lambda: commands.append(("idle",))),
    )
    return machine, commands


def test_levels_head_and_steers_towards_person_until_shoe_is_close(clock):
    machine, commands = machine_for(
        detections(PERSON),
        detections(shoes=[FAR_SHOE]),
        detections(shoes=[NEAR_SHOE]),
        detections(shoes=[SHOE]),
        detections(shoes=[SHOE]),
    )
    perform_hier.enter(machine)
    assert commands == [
        ("stop",),
        ("head_tilt", 0.0),
        ("drive", DRIVE_SPEED, pytest.approx(-4.4)),
        ("drive", DRIVE_SPEED, pytest.approx(-4.4)),
        ("drive", perform_hier.SLOW_SPEED, pytest.approx(-4.4)),
        ("stop",),
        ("idle",),
    ]
    machine.go_to_standing_idle.assert_called_once_with()
    machine.shared.logger.exception.assert_not_called()


@pytest.mark.parametrize("person", [None, PERSON, CROPPED])
@pytest.mark.parametrize("shoe", [SHOE, CLOSE_SHOE, [170, 80, 175, 95]])
def test_close_shoe_stops_without_driving(clock, person, shoe):
    machine, commands = machine_for(
        detections(person, [shoe]), detections(person, [shoe])
    )
    perform_hier.enter(machine)
    assert commands == [("stop",), ("head_tilt", 0.0), ("stop",), ("idle",)]
    machine.shared.logger.exception.assert_not_called()


def test_nearest_shoe_is_preferred_over_person(clock):
    machine, _ = machine_for(
        detections(PERSON, [[150, 30, 170, 40]]),
        detections(shoes=[SHOE]),
        detections(shoes=[SHOE]),
    )
    perform_hier.enter(machine)
    machine.shared.uart.drive.assert_called_once_with(DRIVE_SPEED, pytest.approx(13.2))


def test_brief_dropout_keeps_last_drive_command(clock):
    machine, commands = machine_for(
        detections(PERSON),
        detections(),
        detections(),
        detections(shoes=[SHOE]),
        detections(shoes=[SHOE]),
    )
    perform_hier.enter(machine)
    drives = [c for c in commands if c[0] == "drive"]
    assert len(drives) == 3 and len(set(drives)) == 1
    machine.shared.uart.rotate.assert_not_called()


def test_shoes_leaving_the_frame_up_close_means_arrived(clock):
    frames = [detections(shoes=[NEAR_SHOE])] + [detections()] * 10
    machine, commands = machine_for(*frames)
    perform_hier.enter(machine)
    machine.shared.uart.rotate.assert_not_called()
    assert commands[-2:] == [("stop",), ("idle",)]
    assert machine.shared.camera.read.call_count == 1 + perform_hier.LOST_FRAMES


def test_turns_in_place_to_find_the_person_then_approaches(clock):
    frames = [detections()] * 25 + [
        detections(PERSON),
        detections(shoes=[SHOE]),
        detections(shoes=[SHOE]),
    ]
    machine, commands = machine_for(*frames)
    perform_hier.enter(machine)
    rotations = [c for c in commands if c[0] == "rotate"]
    assert rotations and all(c == ("rotate", 30.0) for c in rotations)
    assert commands[-3][0] == "drive"
    assert commands[-2:] == [("stop",), ("idle",)]


def test_gives_up_after_a_full_turn_without_person(clock):
    machine, commands = machine_for(repeat_empty=True)
    perform_hier.enter(machine)
    machine.shared.uart.drive.assert_not_called()
    assert machine.shared.uart.rotate.call_count == 12
    assert commands[-2:] == [("stop",), ("idle",)]
    machine.shared.logger.exception.assert_not_called()


def test_approach_times_out(clock):
    machine, commands = machine_for(repeat_empty=True)
    machine.shared.object_model.get_people_and_shoes.side_effect = lambda image: (
        detections(PERSON)
    )
    perform_hier.enter(machine)
    settle = perform_hier.HEAD_SETTLE_SECONDS
    assert perform_hier.APPROACH_TIMEOUT + settle <= clock[0] < 30.11 + settle
    assert commands[-2:] == [("stop",), ("idle",)]


def test_camera_failure_stops_and_returns_to_command_wait(clock):
    machine, commands = machine_for(detections(PERSON))
    perform_hier.enter(machine)
    machine.shared.uart.drive.assert_called_once()
    machine.shared.logger.error.assert_called_once()
    assert commands[-2:] == [("stop",), ("idle",)]


def test_head_command_failure_stops_without_driving(clock):
    machine, commands = machine_for(detections())
    machine.shared.uart.head_tilt.side_effect = RuntimeError("head failed")
    perform_hier.enter(machine)
    machine.shared.uart.drive.assert_not_called()
    machine.shared.camera.read.assert_not_called()
    machine.shared.logger.exception.assert_called_once()
    assert commands[-2:] == [("stop",), ("idle",)]


def test_model_failure_stops_and_returns_to_command_wait(clock):
    machine, commands = machine_for(detections(PERSON))
    machine.shared.object_model.get_people_and_shoes.side_effect = RuntimeError(
        "model failed"
    )
    perform_hier.enter(machine)
    machine.shared.uart.drive.assert_not_called()
    machine.shared.logger.exception.assert_called_once()
    assert commands[-2:] == [("stop",), ("idle",)]


def test_logs_each_person_and_shoe_box(clock):
    machine, _ = machine_for(detections(CROPPED, [SHOE, CLOSE_SHOE]))
    perform_hier.enter(machine)
    boxes = [
        call
        for call in machine.shared.logger.info.call_args_list
        if "bounding box:" in call.args[0]
    ]
    assert [call.args[1] for call in boxes] == ["Person", "Shoe", "Shoe"]


def test_waits_for_head_to_settle_before_first_frame(clock):
    reads_at = []
    machine, _ = machine_for(detections(PERSON))
    read = machine.shared.camera.read.side_effect
    machine.shared.camera.read.side_effect = lambda: (
        reads_at.append(clock[0]) or read()
    )
    perform_hier.enter(machine)
    assert reads_at[0] >= perform_hier.HEAD_SETTLE_SECONDS


def test_single_close_frame_does_not_stop(clock):
    machine, commands = machine_for(
        detections(PERSON),
        detections(shoes=[SHOE]),
        detections(shoes=[FAR_SHOE]),
        detections(shoes=[SHOE]),
        detections(shoes=[SHOE]),
    )
    perform_hier.enter(machine)
    drives = [c for c in commands if c[0] == "drive"]
    assert len(drives) == 2
    assert commands[-2:] == [("stop",), ("idle",)]
    machine.shared.logger.error.assert_not_called()


def test_cut_off_shoes_from_raised_head_case(clock):
    """Recorded case: distant shoes cut off at the bottom in one stale frame."""
    machine, commands = machine_for(
        detections(PERSON, [SHOE]),
        detections(PERSON, [FAR_SHOE]),
    )
    perform_hier.enter(machine)
    assert ("drive", DRIVE_SPEED, pytest.approx(-4.4)) in commands


def test_exit_stops_motors():
    machine, commands = machine_for()
    perform_hier.exit(machine)
    assert commands == [("stop",)]
