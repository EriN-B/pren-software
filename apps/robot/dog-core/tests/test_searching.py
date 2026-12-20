"""Exercise bone detection dropouts with recorded frames and a fake clock."""

from queue import Queue
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from dog_core.states import searching

BONE = [80, 30, 120, 50]
FRAME_SECONDS = 0.125  # 8 frames/s, unless a test sets another rate
CLOSING_BONES = ([80, 70, 120, 82], [80, 72, 120, 84], [80, 74, 120, 86])


@pytest.fixture
def clock(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(
        searching,
        "time",
        SimpleNamespace(
            monotonic=lambda: now[0],
            sleep=lambda delay: now.__setitem__(0, now[0] + delay),
        ),
    )
    return now


def machine_for(*boxes, sonar_mm=None, frame_seconds=FRAME_SECONDS):
    """Fake machine; sonar_mm gives the ultrasonic distance per frame (None: no packet).

    Reading a frame takes frame_seconds on the fake clock, like camera and detector.
    """
    commands = []
    frame_number = [0]
    inboxes: list[Queue] = []
    last_sonar_cm: list[float | None] = [None]
    position = [0.0]
    sonar = iter(sonar_mm or [])
    frame = SimpleNamespace(shape=(100, 200, 3))
    pending = iter(boxes)
    current = [None]

    def read():
        searching.time.sleep(frame_seconds)
        frame_number[0] += 1
        try:
            current[0] = next(pending)
        except StopIteration:
            return False, None
        distance = next(sonar, None)
        if distance is not None:
            last_sonar_cm[0] = distance / 10
            publish()
        return True, frame

    def drive(speed, angle):
        commands.append(("drive", frame_number[0]))
        # Odometry follows every drive command as if it ran for 50 ms.
        position[0] += speed / 100 * 0.05  # cm/s for 50 ms, in m
        publish()

    def publish():
        # Every telemetry message (report 7.6) carries encoders and ultrasonic.
        for inbox in inboxes:
            inbox.put(
                {
                    "type": "telemetry",
                    "left_distance_m": position[0],
                    "right_distance_m": position[0],
                    "ultrasonic_cm": last_sonar_cm[0],
                }
            )

    def detect(image):
        box = current[0]
        return SimpleNamespace(
            boxes=SimpleNamespace(
                xyxy=SimpleNamespace(tolist=lambda: [box] if box else []),
                conf=SimpleNamespace(tolist=lambda: [0.9] if box else []),
            )
        )

    machine = SimpleNamespace(
        shared=SimpleNamespace(
            camera=Mock(read=Mock(side_effect=read)),
            object_model=Mock(get_objects=Mock(side_effect=detect)),
            uart=Mock(),
            logger=Mock(),
        ),
        signal=Mock(),
    )

    def subscribe(kind):
        assert kind == "telemetry"
        inboxes.append(Queue())
        return inboxes[-1]

    machine.shared.uart.subscribe.side_effect = subscribe
    machine.shared.uart.drive.side_effect = drive
    machine.position = position
    machine.shared.uart.stop.side_effect = lambda: commands.append(
        ("stop", frame_number[0])
    )
    return machine, commands


@pytest.mark.parametrize("misses", [1, 2, 3, 4, 5])
def test_brief_dropout_keeps_driving_until_reacquisition(clock, misses):
    machine, commands = machine_for(BONE, *([None] * misses), BONE)

    searching.enter(machine)

    # Stops only after the initial turn and when the camera runs out of frames.
    assert commands == [
        ("stop", 0),
        ("drive", 1),
        ("drive", misses + 2),
        ("stop", misses + 3),
    ]
    machine.signal.assert_not_called()
    machine.shared.logger.exception.assert_not_called()


def test_misses_for_too_long_stop_without_claiming_far_bone_found(clock):
    machine, commands = machine_for(BONE, *([None] * 6), BONE)

    searching.enter(machine)

    assert commands == [
        ("stop", 0),
        ("drive", 1),
        ("stop", 7),
        ("drive", 8),
        ("stop", 9),
    ]
    machine.signal.assert_not_called()
    machine.shared.logger.exception.assert_not_called()


def test_reacquisition_resets_consecutive_miss_count(clock):
    machine, commands = machine_for(BONE, *([None] * 5), BONE, *([None] * 6))

    searching.enter(machine)

    assert [number for action, number in commands if action == "stop"] == [0, 13, 14]
    machine.signal.assert_not_called()
    machine.shared.logger.exception.assert_not_called()


def test_close_bone_out_of_view_creeps_on_without_claiming_found(clock):
    # Leaving the frame alone is no arrival any more: only the sonar reports found.
    machine, commands = machine_for(*CLOSING_BONES, None, None, None, None)

    searching.enter(machine)

    assert [frame for action, frame in commands if action == "drive"] == [
        1,
        2,
        3,
        4,
        5,
        6,
        7,
    ]
    machine.signal.assert_not_called()
    machine.shared.logger.exception.assert_not_called()


def test_close_bone_lost_too_long_starts_recovery(clock):
    machine, _ = machine_for(
        *CLOSING_BONES,
        *([None] * (round(searching.CLOSE_BLIND_SECONDS / FRAME_SECONDS) + 25)),
    )
    rotations = []
    machine.shared.uart.rotate.side_effect = rotations.append

    searching.enter(machine)

    assert (
        len(rotations) > 1
    )  # initial 180 degree turn, then recovery (backs up first, then scans)
    machine.signal.assert_not_called()


def test_camera_failure_stops_even_during_dropout_tolerance(clock):
    machine, commands = machine_for(BONE, None)

    searching.enter(machine)

    assert commands == [("stop", 0), ("drive", 1), ("stop", 3)]
    machine.signal.assert_not_called()
    machine.shared.logger.error.assert_called_once_with("Could not read camera frame")


def test_detector_failure_stops_immediately(clock):
    machine, commands = machine_for(BONE, None)
    machine.shared.object_model.get_objects.side_effect = [
        SimpleNamespace(boxes=None),
        RuntimeError("detector failed"),
    ]

    searching.enter(machine)

    assert commands[-1] == ("stop", 2)
    machine.signal.assert_not_called()
    machine.shared.logger.exception.assert_called_once_with("Search failed")


def test_head_tilt_tracks_bone_vertically_and_resets_on_exit(clock):
    low_bone = [80, 68, 120, 82]  # center_y = 0.75 -> tilt down
    high_bone = [80, 10, 120, 24]  # center_y = 0.17 -> tilt up
    centered_bone = [80, 44, 120, 56]  # center_y = 0.50 -> inside deadzone
    machine, _ = machine_for(low_bone, low_bone, centered_bone, high_bone)
    tilts = []
    machine.shared.uart.head_tilt.side_effect = tilts.append

    searching.enter(machine)

    # Starts at 0.0, tilts down twice, stays quiet when centered, tilts back up, resets to 0.0.
    assert tilts[0] == 0.0
    assert tilts[1] > 0.0
    assert tilts[2] > tilts[1]
    assert tilts[3] < tilts[2]
    assert tilts[-1] == 0.0


def test_close_bone_detected_via_head_tilt_then_sonar_reports_found(clock):
    # Repeatedly low in frame drives head_tilt >= CLOSE_TILT_DEG; the sonar ends the search.
    low_bone = [80, 72, 120, 84]
    machine, _ = machine_for(
        *([low_bone] * 8), None, None, None, sonar_mm=[*([185] * 8), 185, 175, 130]
    )

    searching.enter(machine)

    machine.signal.assert_called_once_with()
    assert machine.shared.uart.head_tilt.call_args_list[-1].args == (0.0,)


def test_recovery_turns_toward_last_known_side_and_reacquires(clock):
    right_bone = [140, 42, 180, 58]  # error > 0 (right side), center_y = 0.50
    machine, _ = machine_for(right_bone, *([None] * 8), right_bone)
    rotations = []
    machine.shared.uart.rotate.side_effect = rotations.append

    searching.enter(machine)

    # First rotate is the initial 180° turn; second is recovery scanning right (+deg).
    assert rotations[0] == 180
    assert rotations[1] > 0
    machine.signal.assert_not_called()


def test_recovery_backs_up_when_bone_lost_while_low(clock):
    low_bone = [80, 62, 120, 76]  # center_y = 0.69 -> triggers backup phase on loss
    machine, _ = machine_for(low_bone, *([None] * 9), low_bone)
    speeds = []
    machine.shared.uart.drive.side_effect = lambda speed, angle: speeds.append(speed)

    searching.enter(machine)

    assert any(speed < 0 for speed in speeds)
    machine.signal.assert_not_called()


def test_recovery_stops_after_timeout_instead_of_looping_forever(clock):
    # Provide enough empty frames to exceed RECOVERY_TIMEOUT_SECONDS (15 s at 0.125 s/frame).
    machine, _ = machine_for(BONE, *([None] * 200))

    searching.enter(machine)

    # Exited via timeout well before exhausting all 200 frames.
    assert machine.shared.camera.read.call_count < 180
    machine.signal.assert_not_called()
    assert machine.shared.uart.head_tilt.call_args_list[-1].args == (0.0,)


@pytest.mark.parametrize("frames_per_second", [4, 32])
def test_waiting_times_do_not_depend_on_the_frame_rate(clock, frames_per_second):
    frame = 1 / frames_per_second
    low_bone = [80, 62, 120, 76]  # lost while low: recovery backs up first
    machine, _ = machine_for(
        low_bone, *([None] * 5 * frames_per_second), frame_seconds=frame
    )
    events = []
    uart = machine.shared.uart
    uart.drive.side_effect = lambda speed, angle: events.append(
        ("drive", speed, clock[0])
    )
    uart.rotate.side_effect = lambda angle: events.append(("rotate", angle, clock[0]))

    searching.enter(machine)

    lost = events[1][2]  # after the first turn, the only frame with the bone
    backup = next(at for kind, value, at in events if kind == "drive" and value < 0)
    scans = [at for kind, value, at in events if kind == "rotate"][1:]
    assert backup - lost == pytest.approx(searching.LOST_BONE_STOP_SECONDS, abs=frame)
    assert scans[0] - backup == pytest.approx(
        searching.RECOVERY_BACKUP_SECONDS, abs=frame
    )
    assert scans[1] - scans[0] == pytest.approx(
        searching.RECOVERY_TURN_WAIT_SECONDS, abs=frame
    )


def test_steering_does_not_depend_on_the_frame_rate(clock):
    right_bone = [160, 42, 200, 58]

    def angle_after_a_quarter_second(frames_per_second):
        machine, _ = machine_for(
            *([right_bone] * (frames_per_second // 4)),
            frame_seconds=1 / frames_per_second,
        )
        searching.enter(machine)
        return machine.shared.uart.drive.call_args.args[1]

    assert angle_after_a_quarter_second(4) == pytest.approx(
        angle_after_a_quarter_second(32), abs=0.5
    )


def test_creep_without_bone_renews_the_drive_command(clock):
    # Regression: one drive command only, so the Pico stopped after its timeout.
    machine, commands = machine_for(None, None, None, None)

    searching.enter(machine)

    assert [frame for command, frame in commands if command == "drive"] == [1, 2, 3, 4]


def test_steering_follows_the_bone_smoothly(clock):
    right_bone = [160, 42, 200, 58]  # error 0.8: the full turn would be 17.6 degrees
    machine, _ = machine_for(*([right_bone] * 5))
    angles = []
    machine.shared.uart.drive.side_effect = lambda speed, angle: angles.append(angle)

    searching.enter(machine)

    assert angles[0] < 10  # no jump to the full angle on the first frame
    assert angles == sorted(angles)  # then it eases towards it
    assert angles[-1] == pytest.approx(17.6, abs=2)


def test_sonar_on_a_visible_bone_drives_on_then_found(clock):
    # Regression: pushing the bone kept it in frame, so search never reported found.
    machine, commands = machine_for(
        *([BONE] * 10), sonar_mm=[185, 185, 180, 150, 140, 135, 130, 130, 130, 130]
    )
    machine.signal.side_effect = lambda: commands.append(("found", None))

    searching.enter(machine)

    assert machine.shared.camera.read.call_count == 4
    # Triggered at 150 mm: drives FINAL_APPROACH_M on, no further.
    assert machine.position[0] >= searching.FINAL_APPROACH_M
    assert commands[-2:] == [("stop", 4), ("found", None)]
    machine.signal.assert_called_once_with()
    machine.shared.logger.exception.assert_not_called()


def test_sonar_close_without_a_bone_in_view_is_not_found(clock):
    # A pylon or wall in front of the sonar must not end the search.
    machine, _ = machine_for(None, None, None, None, sonar_mm=[130, 120, 110, 100])

    searching.enter(machine)

    machine.signal.assert_not_called()


def test_far_sonar_reading_keeps_approaching(clock):
    machine, _ = machine_for(*([BONE] * 4), sonar_mm=[900, 300, 185, 175])

    searching.enter(machine)

    machine.signal.assert_not_called()
    assert machine.shared.camera.read.call_count == 5


def test_sonar_finds_a_close_bone_the_camera_no_longer_sees(clock):
    # Right in front of the dog the bone is below the snout camera.
    machine, _ = machine_for(*CLOSING_BONES, None, sonar_mm=[185, 175, 170, 130])

    searching.enter(machine)

    machine.signal.assert_called_once_with()
    assert machine.position[0] >= searching.FINAL_APPROACH_M
