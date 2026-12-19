"""Checks the simulated robot behaves like the core expects the real one to."""

import logging
import math
import os
import threading
from types import SimpleNamespace

import numpy as np
import pytest
from dog_sim_host.app import Simulator
from dog_sim_host.core_adapters import GESTURE_THREAD, SimCamera, project
from dog_sim_host.core_runner import CoreRunner
from dog_sim_host.log_buffer import LogBuffer
from dog_sim_host.pico import COMMANDS, PicoFirmware
from dog_sim_host.uart_frames import (
    decode_telemetry,
    encode_command,
    extract_frame,
)
from dog_sim_host.uart_link import PtyLink
from dog_sim_host.world import DETECTABLE, World


@pytest.fixture
def robot():
    world = World()
    pico = PicoFirmware(world)
    world.advance(1.0, pico.control)  # settle onto the floor
    return world, pico


def dog(world):
    return world.data.body("dog").xpos


def drive(world, pico, speed_cm_s, angle_rad, seconds):
    """Send the report-7.6 drive command every 0.1 s, as the core renews it."""
    for _ in range(round(seconds / 0.1)):
        pico.handle({"drive": {"speed": speed_cm_s, "angle": angle_rad}})
        world.advance(0.1, pico.control)


def test_stands_level(robot):
    world, _ = robot
    assert dog(world)[2] == pytest.approx(0.159, abs=0.01)  # CAD auf pose, 80 mm wheels
    assert abs((world.heading_cw() + 180) % 360 - 180) < 0.5


def test_drive_moves_forward_and_odometry_agrees(robot):
    world, pico = robot
    start_x = dog(world)[0]
    drive(world, pico, 10, 0, 1.0)  # 10 cm/s for 1 s
    pico.handle({"stop": True})
    world.advance(0.5, pico.control)  # ramping down gains what ramping up lost
    travelled = dog(world)[0] - start_x
    encoders = pico.telemetry()["encoder_odometry"]
    assert travelled == pytest.approx(0.1, abs=0.015)
    assert encoders["left_distance_cm"] == pytest.approx(travelled * 100, abs=1)
    assert encoders["right_distance_cm"] == pytest.approx(travelled * 100, abs=1)


def test_drive_expires_without_renewal(robot):
    world, pico = robot
    pico.handle({"drive": {"speed": 10, "angle": 0}})
    world.advance(1.0, pico.control)
    x = dog(world)[0]
    world.advance(1.0, pico.control)
    assert dog(world)[0] == pytest.approx(x, abs=0.005)


def test_positive_steering_turns_clockwise(robot):
    world, pico = robot
    drive(world, pico, 10, math.radians(20), 2.0)
    heading = world.heading_cw()
    assert 5 < heading < 90


def axle_centre(world):
    data = world.data
    return (data.body("wheel_left").xpos + data.body("wheel_right").xpos) / 2


def test_rotate_turns_in_place_clockwise(robot):
    world, pico = robot
    start = axle_centre(world).copy()
    pico.handle({"rotate": math.pi / 2})
    world.advance(3.0, pico.control)
    assert world.heading_cw() == pytest.approx(90, abs=4)
    # It pivots around the driven axle, so the torso swings but the axle stays.
    assert axle_centre(world)[:2] == pytest.approx(start[:2], abs=0.03)


def pitch_up(world):
    """How far the torso's nose points up, as the z of its forward axis."""
    return world.data.body("dog").xmat.reshape(3, 3)[2, 0]


def test_sitz_lowers_the_rear_and_loads_the_hips(robot):
    world, pico = robot
    pico.handle({"sitz": True})
    world.advance(2.0, pico.control)
    assert pitch_up(world) > 0.1  # nose up, rear down
    rear_hip = world.data.actuator("hip_rear_left").force[0]
    assert 0.1 < abs(rear_hip) < 1.0  # well below the servo's 1.3 Nm


def test_vorderbeine_runter_tilts_nose_down_and_still_drives(robot):
    world, pico = robot
    pico.handle({"vorderbeine_runter": True})
    world.advance(2.5, pico.control)
    assert pitch_up(world) < -0.15  # nose down, about 12 degrees
    x = dog(world)[0]
    drive(world, pico, 5, 0, 2.0)  # the bone approach: slowly forwards
    assert dog(world)[0] - x == pytest.approx(0.1, abs=0.03)


def test_brav_wags_the_tail_and_keeps_the_posture(robot):
    world, pico = robot
    pico.handle({"brav": True})
    world.advance(0.5, pico.control)
    assert pico.status["posture"] == "auf"
    tail = [world.data.actuator("tail").ctrl[0]]
    for _ in range(5):
        world.advance(0.03, pico.control)
        tail.append(world.data.actuator("tail").ctrl[0])
    assert max(tail) - min(tail) > 0.1


@pytest.mark.parametrize("posture", ["sitz", "platz", "vorderbeine_runter"])
def test_stands_back_up_level(robot, posture):
    # Regression: earlier legs stayed down, tipped over, or snapped into the crossed pose.
    world, pico = robot
    pico.handle({posture: True})
    world.advance(2.5, pico.control)
    pico.handle({"auf": True})
    world.advance(3.0, pico.control)
    assert dog(world)[2] == pytest.approx(0.159, abs=0.01)  # CAD auf pose, 80 mm wheels
    assert abs(pitch_up(world)) < 0.05


def test_platz_lowers_the_body_on_closed_leg_linkages(robot):
    world, pico = robot
    pico.handle({"platz": True})
    world.advance(2.5, pico.control)
    assert dog(world)[2] < 0.12  # standing 0.159 in the CAD auf pose
    for leg in ("front_left", "front_right", "rear_left", "rear_right"):
        # The four-bar stays closed: drive strut end and leg joint coincide.
        gap = (
            world.data.site(f"crank_end_{leg}").xpos
            - world.data.site(f"leg_attach_{leg}").xpos
        )
        assert max(abs(gap)) < 0.001


def test_rear_omni_wheels_roll_along_and_slip_sideways(robot):
    world, pico = robot
    drive(world, pico, 10, 0, 1.0)
    # 10 cm/s on 40 mm wheels is 2.5 rad/s; the rear wheels are pulled along, a little
    # unevenly because the rollers bump over the gaps between them.
    for side in ("left", "right"):
        assert 1.0 < world.data.joint(f"omni_rear_{side}").qvel[0] < 3.5
    pico.handle({"rotate": math.radians(35)})  # turning on the spot drags them sideways
    world.advance(1.5, pico.control)
    assert 10 < world.heading_cw() < 60


def test_full_command_object_with_nulls_and_bad_fields(robot):
    _, pico = robot
    full = dict.fromkeys(COMMANDS)  # every field null
    pico.handle({**full, "sitz": True})
    assert pico.status["posture"] == "sitz"
    pico.handle(full)  # nothing set: nothing changes
    assert pico.status["posture"] == "sitz"
    with pytest.raises(KeyError):
        pico.handle({"command": "stop"})  # the old protocol
    with pytest.raises(KeyError):
        pico.handle({"pose": "SITZ"})
    with pytest.raises(TypeError):
        pico.handle({"stop": "yes"})
    with pytest.raises(ValueError):
        pico.handle({"rotate": float("nan")})


def test_head_tilt_pitches_the_head_and_clamps_to_limits(robot):
    world, pico = robot
    head_pitch_z = lambda: world.data.body("head").xmat.reshape(3, 3)[2, 0]
    neutral_z = head_pitch_z()

    tilt = lambda: math.degrees(world.data.actuator("neck_tilt").ctrl[0])

    pico.handle({"head_tilt": math.radians(35)})
    world.advance(1.0, pico.control)
    # Positive angles pitch the head down, so the head's forward axis points lower.
    assert head_pitch_z() < neutral_z - 0.35
    assert tilt() == pytest.approx(35.0, abs=0.5)

    pico.handle({"head_tilt": 2.0})  # clamped to +50 degrees, here the joint's 48.7
    world.advance(1.0, pico.control)
    assert tilt() == pytest.approx(48.7, abs=0.5)

    pico.handle({"head_tilt": 0})
    world.advance(1.0, pico.control)
    assert head_pitch_z() == pytest.approx(neutral_z, abs=0.05)


def test_telemetry_is_the_report_7_6_object(robot):
    world, pico = robot
    packet = pico.telemetry()
    assert set(packet) == {
        "encoder_odometry",
        "heading_rad",
        "ultrasonic_cm",
        "search_button",
    }
    assert set(packet["encoder_odometry"]) == {"left_distance_cm", "right_distance_cm"}
    assert packet["search_button"] is False
    assert 0 <= packet["heading_rad"] < math.tau
    # The chest sonar looks 45 degrees down: on a bare floor it measures the floor.
    assert 17.5 <= packet["ultrasonic_cm"] <= 19.5
    # On the wire a telemetry frame has 10 bytes.
    assert len(pico.telemetry_frame()) == 11
    drive(world, pico, 10, 0, 0.5)
    assert pico.telemetry()["encoder_odometry"]["left_distance_cm"] > 0  # forwards


def test_emergency_stop_holds_the_wheels(robot):
    world, pico = robot
    pico.emergency_stop = True
    pico.handle({"drive": {"speed": 10, "angle": 0}})
    x = dog(world)[0]
    world.advance(0.4, pico.control)
    assert dog(world)[0] == pytest.approx(x, abs=0.003)


def test_reset_restarts_the_encoders(robot):
    world, pico = robot
    drive(world, pico, 10, 0, 0.5)
    pico.reset_with_world()
    assert pico.telemetry()["encoder_odometry"]["left_distance_cm"] == 0


def command(**fields):
    """A complete command frame's fields: standing, wheels and head still."""
    return {
        "speed_left": 0.0,
        "speed_right": 0.0,
        "head_tilt": 0.0,
        "legs_front": False,
        "legs_back": False,
        "brav": False,
        "signal_found": False,
        "seq": 0,
        **fields,
    }


def frames(world, pico, seconds, **fields):
    """Send the same command frame every 50 ms, as the core does."""
    for _ in range(round(seconds / 0.05)):
        pico.receive(command(**fields))
        world.advance(0.05, pico.control)


def test_frames_match_the_robots_codec():
    # The same frames as in apps/robot/dog-core/tests/test_uart_protocol.py.
    assert encode_command(
        command(speed_left=53.7, speed_right=53.7, seq=1)
    ) == bytes.fromhex("a50119021902000001c5")
    buffer = bytearray(bytes.fromhex("a581a401c2012c01070184"))
    assert decode_telemetry(extract_frame(buffer)[1]) == {
        "dist_left_mm": 420,
        "dist_right_mm": 450,
        "ultrasonic_mm": 300,
        "ack_seq": 7,
        "search_button": True,
    }


def test_frame_wheel_speeds_drive_and_steer(robot):
    world, pico = robot
    start = dog(world).copy()
    frames(world, pico, 2.0, speed_left=53.7, speed_right=53.7)  # 22.5 cm/s
    assert dog(world)[0] - start[0] == pytest.approx(0.40, abs=0.05)
    heading = world.heading_cw()
    frames(world, pico, 1.0, speed_left=30, speed_right=-30)  # turn in place
    assert (world.heading_cw() - heading) % 360 > 30  # clockwise


def test_wheels_stop_when_frames_stop(robot):
    world, pico = robot
    frames(world, pico, 0.5, speed_left=53.7, speed_right=53.7)
    world.advance(1.0, pico.control)  # the core stopped sending
    x = dog(world)[0]
    world.advance(0.5, pico.control)
    assert dog(world)[0] == pytest.approx(x, abs=0.003)


def test_leg_bits_set_the_posture_and_brav_starts_on_the_rising_edge(robot):
    world, pico = robot
    frames(world, pico, 0.2, legs_back=True)
    assert pico.status["posture"] == "sitz"
    frames(world, pico, 0.2, legs_front=True, legs_back=True)
    assert pico.status["posture"] == "platz"
    frames(world, pico, 0.2, legs_front=True)
    assert pico.status["posture"] == "vorderbeine_runter"
    frames(world, pico, 0.2, brav=True)  # the core sets the bit for a few frames
    assert pico.status["posture"] == "auf"
    wag_until = pico._wag_until
    frames(world, pico, 0.2)
    frames(world, pico, 0.05, brav=True)
    assert pico._wag_until > wag_until  # a new 0 -> 1 starts it again


def test_frames_do_not_override_the_viewer_until_the_core_changes_something(robot):
    world, pico = robot
    frames(world, pico, 0.1)  # the core idles, sending its state
    pico.handle({"sitz": True})  # a click in the viewer
    frames(world, pico, 0.2)
    assert pico.status["posture"] == "sitz"
    pico.receive(command(seq=9, legs_front=True, legs_back=True))
    assert pico.status["posture"] == "platz"
    assert pico.ack_seq == 9


def test_head_tilt_in_degrees_from_frames(robot):
    world, pico = robot
    tilt = lambda: math.degrees(world.data.actuator("neck_tilt").ctrl[0])
    frames(world, pico, 1.0, head_tilt=30.0)
    assert tilt() == pytest.approx(30.0, abs=0.5)
    frames(world, pico, 1.0, head_tilt=-40.0)  # up: limited by the joint at -35.5
    assert tilt() == pytest.approx(-35.5, abs=0.5)


def test_uart_link_round_trip():
    link = PtyLink(link=None)
    core_end = os.open(link.port, os.O_RDWR | os.O_NOCTTY)
    try:
        sitz = encode_command(command(legs_back=True, seq=1))
        bad = bytearray(encode_command(command(seq=2)))
        bad[-1] ^= 0xFF
        os.write(core_end, b"noise" + sitz[:4])
        assert link.read_commands() == []
        os.write(core_end, sitz[4:] + bytes(bad) + encode_command(command(seq=3)))
        assert [c["seq"] for c in link.read_commands()] == [1, 3]
        link.send(b"\xa5\x81frame")
        assert os.read(core_end, 4096) == b"\xa5\x81frame"
    finally:
        os.close(core_end)
        link.close()


def test_uart_link_keeps_whole_frames_when_nobody_reads(robot):
    _, pico = robot
    link = PtyLink(link=None)
    for _ in range(20000):  # far more than the pty buffer holds
        link.send(pico.telemetry_frame())
    core_end = os.open(link.port, os.O_RDWR | os.O_NOCTTY)
    try:
        data = os.read(core_end, 4096)
        assert data[:2] == b"\xa5\x81"
        assert extract_frame(bytearray(data)) is not None
    finally:
        os.close(core_end)
        link.close()


def test_true_position_of_the_bone_in_the_dogs_image():
    world = World()
    assert project(world.snapshot, DETECTABLE["bone"]) is None  # starts behind
    world.place("bone", 0.8, 0.0)
    x1, _y1, x2, y2 = project(world.snapshot, DETECTABLE["bone"])
    assert (x1 + x2) / 2 == pytest.approx(320, abs=10)  # straight ahead: centred
    assert y2 > 240  # on the floor, below the horizon


def test_core_camera_gives_gestures_the_webcam_and_states_the_world():
    webcam = SimpleNamespace(frame=np.full((480, 640, 3), 1, np.uint8))
    camera = SimCamera(webcam)
    camera.rendered = np.full((480, 640, 3), 2, np.uint8)
    seen = {}

    def read(name):
        seen[name] = int(camera.read()[1][0, 0, 0])

    for name in (GESTURE_THREAD, "searching"):
        thread = threading.Thread(target=read, args=(name,), name=name)
        thread.start()
        thread.join()
    assert seen == {GESTURE_THREAD: 1, "searching": 2}
    assert SimCamera(None).read() == (False, None)  # nothing rendered yet


def test_rendered_camera_shows_the_bone(tmp_path):
    try:
        simulator = Simulator(tmp_path / "uart", with_core=True, webcam=None)
    except Exception as error:  # noqa: BLE001 - no OpenGL, e.g. on a headless CI runner
        pytest.skip(f"cannot render here: {error}")
    try:
        world = simulator.world
        world.place("bone", 0.8, 0.0)
        world.advance(0.1, simulator.pico.control)
        image = simulator.render_camera()
        assert image.shape == (480, 640, 3)
        x1, y1, x2, y2 = (round(v) for v in project(world.snapshot, DETECTABLE["bone"]))
        bone = image[y1:y2, x1:x2].mean()
        floor = image[y1:y2, : max(x1 - 40, 1)].mean()  # same rows, left of the bone
        assert bone > floor + 5  # the white bone is lighter than the light-grey floor
    finally:
        simulator.uart.close()


def test_core_detections_are_read_from_the_cores_log(tmp_path):
    runner = CoreRunner(tmp_path / "uart", webcam=None)
    core_log = logging.getLogger("state_machine")
    core_log.setLevel(logging.INFO)  # as dog_core.states.startup does
    # Exactly how dog_core.states.searching and perform_hier log their boxes.
    core_log.info(
        "Bone bounding box: x1=%.1f, y1=%.1f, x2=%.1f, y2=%.1f, confidence=%.3f",
        *(278.0, 280.0, 362.0, 412.0),
        0.47,
    )
    core_log.info(
        "%s bounding box: x1=1.0, y1=2.0, x2=3.0, y2=4.0, confidence=0.800", "Shoe"
    )
    core_log.info("Currently in state: searching (such)")
    assert runner.detections() == [
        {"label": "bone", "box": [278.0, 280.0, 362.0, 412.0], "confidence": 0.47},
        {"label": "shoe", "box": [1.0, 2.0, 3.0, 4.0], "confidence": 0.8},
    ]


def test_bone_can_be_placed_sideways():
    world = World()
    world.place("bone", 1.0, 0.0, yaw=90)
    world.advance(0.5, lambda: None)
    lengthwise = world.data.body("bone").xmat.reshape(3, 3)[
        :, 0
    ]  # the scan's long side
    assert abs(lengthwise[1]) > 0.99  # now across the dog's view, along y
    height = world.data.body("bone").xpos[2]
    assert height == pytest.approx(0.022, abs=0.004)  # still lying flat


def test_log_buffer_collects_core_uart_and_sim_lines():
    buffer = LogBuffer()
    buffer.attach()
    try:
        core = logging.getLogger("state_machine")
        core.setLevel(logging.INFO)  # as dog_core.states.startup does
        core.info("Currently in state: %s", "searching")
        logging.getLogger("dog_sim_host.uart").info('{"stop":true}')
        logging.getLogger("dog_sim_host").warning("Pico ignores bad message")
        seen = [(e["source"], e["level"], e["message"]) for e in buffer.since(0)]
        assert ("core", "INFO", "Currently in state: searching") in seen
        assert ("uart", "INFO", '{"stop":true}') in seen
        assert ("sim", "WARNING", "Pico ignores bad message") in seen
        last = buffer.last_seq
        core.info("later")
        assert [e["message"] for e in buffer.since(last)] == ["later"]
    finally:
        logging.getLogger().removeHandler(buffer)
        logging.getLogger("dog_sim_host.uart").removeHandler(buffer)


def test_random_bone_lies_inside_the_search_area():
    import math
    import random

    from dog_sim_host.world import BONE_MARGIN, SEARCH_HALF_ANGLE

    world, rng = World(), random.Random(1)
    for _ in range(200):
        x, y, yaw = world.place_bone_randomly(rng)
        radius, off = math.hypot(x, y), math.atan2(y, -x)
        assert 1.5 + BONE_MARGIN <= radius <= 5.0 - BONE_MARGIN
        assert radius * math.sin(SEARCH_HALF_ANGLE - abs(off)) >= BONE_MARGIN
        assert 0 <= yaw < 360
    assert np.allclose(world.data.body("bone").xpos[:2], (x, y))


def test_light_reads_back_what_was_set():
    world = World()
    world.set_light(brightness=0.4, elevation=30, azimuth=200, ambient=0.2)
    assert world.light == {
        "brightness": 0.4,
        "elevation": 30.0,
        "azimuth": 200.0,
        "ambient": 0.2,
    }
    world.set_light(brightness=7, elevation=-10, azimuth=0, ambient=-1)  # clamped
    assert world.light["brightness"] == 1 and world.light["ambient"] == 0
    assert world.light["elevation"] == 5.0


def test_wheels_ramp_up_and_down_instead_of_jumping(robot):
    # Regression: the wheels jumped to the target speed, so the dog lurched and nodded.
    world, pico = robot
    pico.handle({"drive": {"speed": 22.5, "angle": 0}})
    world.advance(0.1, pico.control)
    assert pico._wheel_speed[0] == pytest.approx(0.08, abs=0.002)  # 0.8 m/s^2 x 0.1 s
    for _ in range(5):
        pico.handle({"drive": {"speed": 22.5, "angle": 0}})
        world.advance(0.1, pico.control)
    assert pico._wheel_speed == pytest.approx([0.225, 0.225])
    pico.handle({"stop": True})
    world.advance(0.1, pico.control)
    assert 0.1 < pico._wheel_speed[0] < 0.2  # still slowing down
    world.advance(0.3, pico.control)
    assert pico._wheel_speed == [0.0, 0.0]


@pytest.mark.parametrize("yaw", [0, 45, 90])
def test_chest_sonar_tilted_down_tells_the_bone_from_the_floor(robot, yaw):
    # The search stops on the sonar (dog-core SONAR_TRIGGER_MM = 160). From the chest it
    # looks 45 degrees down: the bare floor reads about 185 mm, the bone clearly less.
    world, pico = robot
    floor = pico.telemetry()["ultrasonic_cm"] * 10
    assert 175 <= floor <= 195
    sonar_x = world.data.site("sonar").xpos[0]
    readings = []
    for ahead in (0.09, 0.11, 0.13):  # where the beam meets the bone's top
        world.place("bone", sonar_x + ahead, dog(world)[1], yaw)
        world.advance(0.05, pico.control)
        readings.append(pico.telemetry()["ultrasonic_cm"] * 10)
    assert min(readings) <= 145
