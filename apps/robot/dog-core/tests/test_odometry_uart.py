"""Receive real fragmented/coalesced serial input without robot hardware."""

import math
import os
import select
import time
from queue import Empty

import pytest
from dog_core.odometry import Odometry
from dog_core.uart import TRACK_WIDTH, Uart
from dog_core.uart_protocol import (
    BinaryUartProtocol,
    decode_command,
    encode_telemetry,
    extract_frame,
)


def message(left, right=None, ultrasonic_cm=None, ack=0, search_button=False):
    """A Pico telemetry frame; distances in metres."""
    return encode_telemetry(
        {
            "dist_left_mm": round(left * 1000),
            "dist_right_mm": round((left if right is None else right) * 1000),
            "ultrasonic_mm": None
            if ultrasonic_cm is None
            else round(ultrasonic_cm * 10),
            "ack_seq": ack,
            "search_button": search_button,
        }
    )


def commands(master, count=1, timeout=1.0):
    """The next `count` command frames the core sent, decoded."""
    buffer = bytearray()
    found = []
    deadline = time.monotonic() + timeout
    while len(found) < count:
        remaining = deadline - time.monotonic()
        assert remaining > 0, "No command frame arrived"
        if select.select([master], [], [], remaining)[0]:
            buffer += os.read(master, 4096)
        while (frame := extract_frame(buffer)) is not None:
            found.append(decode_command(frame[1]))
    return found[:count]


@pytest.fixture
def connection():
    master, slave = os.openpty()
    uart = Uart(os.ttyname(slave), odometry_timeout=1.0)
    try:
        with uart:
            yield master, uart, Odometry()
    finally:
        os.close(master)
        os.close(slave)


def wait_for(predicate):
    deadline = time.monotonic() + 1
    while not predicate():
        assert time.monotonic() < deadline, "Receiver did not process the input"
        time.sleep(0.005)


def test_require_odometry_needs_active_recording_and_fresh_baseline(connection):
    master, uart, path = connection
    with pytest.raises(RuntimeError, match="recording has not started"):
        uart.require_odometry()
    uart.start_path_recording(path)
    with pytest.raises(RuntimeError, match="odometry"):
        uart.require_odometry()
    os.write(master, message(0))
    assert path.wait_until_initialized(1)
    uart.require_odometry()
    assert not select.select([master], [], [], 0)[0]  # nothing sent before a command


def test_sensor_data_updates_path_and_drive_sends_wheel_speeds(connection):
    master, uart, path = connection
    uart.start_path_recording(path)
    with pytest.raises(RuntimeError, match="odometry"):
        uart.drive(10)
    os.write(master, message(1.0))
    assert path.wait_until_initialized(1)
    assert path.pose == path.home
    os.write(master, message(2.0))
    wait_for(lambda: path.pose.x > 0)
    assert path.pose.x == pytest.approx(1)
    assert path.pose.y == pytest.approx(0)
    uart.drive(10)
    (sent,) = commands(master)
    # 10 cm/s on an 80 mm wheel: 23.9 rpm on both wheels.
    assert sent["speed_left"] == sent["speed_right"] == pytest.approx(23.9)


def test_fragments_and_multiple_messages_are_not_lost(connection):
    master, uart, path = connection
    uart.start_path_recording(path)
    baseline = message(0.5)
    os.write(master, baseline[:4])
    assert not path.wait_until_initialized(0.02)
    os.write(master, baseline[4:] + message(1.5) + message(2.5))
    wait_for(lambda: path.pose.x == pytest.approx(2))
    assert path.home.x == path.home.y == 0


def test_garbage_and_bad_crc_are_skipped_without_losing_frames(connection):
    master, uart, path = connection
    uart.start_path_recording(path)
    broken = bytearray(message(9))
    broken[-1] ^= 0xFF  # wrong CRC
    os.write(
        master,
        b"garbage\xa5\x01"
        + message(1)
        + bytes(broken)
        + b"\xa5"
        + message(2)
        + message(3),
    )
    wait_for(lambda: path.pose.x == pytest.approx(2))
    assert path.pose.y == 0
    assert path.pose.heading == 0


def test_heading_comes_from_the_wheel_distances(connection):
    master, uart, _ = connection
    telemetry = uart.subscribe("telemetry")
    uart.start_receiving()
    quarter = (
        math.pi / 2 * TRACK_WIDTH
    )  # left ahead of right by this: 90 degrees clockwise
    os.write(
        master, message(0) + message(quarter / 2, -quarter / 2, ultrasonic_cm=18.5)
    )
    first, second = telemetry.get(timeout=1), telemetry.get(timeout=1)
    assert first["heading_deg"] == 0
    assert first["ultrasonic_cm"] is None
    assert second["heading_deg"] == pytest.approx(90, abs=0.5)
    assert second["ultrasonic_cm"] == 18.5
    assert second["timestamp"] > first["timestamp"]


def test_search_button_is_part_of_every_telemetry(connection):
    master, uart, _ = connection
    telemetry = uart.subscribe("telemetry")
    uart.start_receiving()
    os.write(master, message(0) + message(0, search_button=True))
    readings = [telemetry.get(timeout=1) for _ in range(2)]
    assert [r["search_button"] for r in readings] == [False, True]


def test_wheel_distances_continue_past_the_16_bit_wrap(connection):
    master, uart, _ = connection
    telemetry = uart.subscribe("telemetry")
    uart.start_receiving()
    for metres in (32.0, 32.5, 33.0, 40.0):  # int16 mm wraps at 32.767 m
        os.write(master, message(metres))
    readings = [telemetry.get(timeout=1)["left_distance_m"] for _ in range(4)]
    assert readings == pytest.approx([32.0, 32.5, 33.0, 40.0])


def test_no_baseline_refuses_rotation_and_timeout_requests_stop():
    master, slave = os.openpty()
    try:
        with Uart(os.ttyname(slave), odometry_timeout=0.05) as uart:
            path = Odometry()
            uart.start_path_recording(path)
            with pytest.raises(RuntimeError, match="odometry"):
                uart.rotate(180)
            (stop,) = commands(master)
            assert stop["speed_left"] == stop["speed_right"] == 0
            with pytest.raises(RuntimeError, match="tracking is lost"):
                uart.drive(10)
            assert not path.initialized
    finally:
        os.close(master)
        os.close(slave)


def test_telemetry_loss_after_moving_stops_and_latches_fault():
    master, slave = os.openpty()
    try:
        with Uart(os.ttyname(slave), odometry_timeout=0.1) as uart:
            path = Odometry()
            uart.start_path_recording(path)
            os.write(master, message(0))
            assert path.wait_until_initialized(1)
            uart.drive(10)
            assert commands(master)[0]["speed_left"] > 0
            stopped = False
            deadline = time.monotonic() + 1
            while not stopped and time.monotonic() < deadline:
                stopped = commands(master)[0]["speed_left"] == 0
            assert stopped
            with pytest.raises(RuntimeError):
                uart.rotate(180)
            with pytest.raises(RuntimeError):
                uart.require_odometry()
            # A late message cannot silently resume tracking after a gap.
            os.write(master, message(1))
            with pytest.raises(RuntimeError):
                uart.drive(10)
            assert path.pose == path.home
    finally:
        os.close(master)
        os.close(slave)


def test_close_stops_receiver_before_closing_port(connection):
    _, uart, path = connection
    uart.start_path_recording(path)
    worker = uart._receiver
    uart.close()
    assert not worker.is_alive()
    assert not uart.is_open


def test_reopening_port_does_not_allow_unrecorded_movement(connection):
    master, uart, path = connection
    uart.start_path_recording(path)
    os.write(master, message(0))
    assert path.wait_until_initialized(1)
    uart.close()
    uart.open()
    with pytest.raises(RuntimeError, match="odometry"):
        uart.drive(10)


def test_cannot_start_a_second_reader_or_replace_home_while_recording(connection):
    _, uart, path = connection
    uart.start_path_recording(path)
    with pytest.raises(RuntimeError, match="already started"):
        uart.start_path_recording(Odometry())


def test_cannot_reuse_old_baseline_after_recording_was_interrupted(connection):
    _, uart, path = connection
    path.record(timestamp=0, left_distance_m=0, right_distance_m=0, heading_deg=0)
    with pytest.raises(ValueError, match="new home baseline"):
        uart.start_path_recording(path)


def test_subscribers_receive_independent_copies_without_competing_for_messages(
    connection,
):
    master, uart, _ = connection
    first, second = uart.subscribe("telemetry"), uart.subscribe("telemetry")
    uart.start_receiving()
    os.write(master, message(0.25))
    received = first.get(timeout=1)
    received["left_distance_m"] = 99
    assert second.get(timeout=1)["left_distance_m"] == 0.25
    with pytest.raises(Empty):
        first.get_nowait()


def test_slow_consumer_does_not_block_odometry_or_lose_messages(connection):
    master, uart, path = connection
    telemetry = uart.subscribe("telemetry")
    uart.start_path_recording(path)
    os.write(master, b"".join(message(i / 100) for i in range(101)))
    wait_for(lambda: path.pose.x == pytest.approx(1))
    readings = [telemetry.get(timeout=1)["left_distance_m"] for _ in range(101)]
    assert readings == pytest.approx([i / 100 for i in range(101)])


def test_raw_reads_cannot_steal_bytes_from_the_message_receiver(connection):
    master, uart, path = connection
    uart.start_path_recording(path)
    with pytest.raises(RuntimeError, match="use subscribe"):
        uart._read(1)
    os.write(master, message(0) + message(1))
    wait_for(lambda: path.pose.x == 1)


def test_unsubscribe_preserves_existing_inbox_and_discards_future_messages(connection):
    master, uart, _ = connection
    original = uart.subscribe("telemetry")
    barrier = uart.subscribe("telemetry")
    uart.start_receiving()
    os.write(master, message(1))
    barrier.get(timeout=1)
    uart.unsubscribe("telemetry", original)
    os.write(master, message(2))
    barrier.get(timeout=1)
    assert original.get(timeout=1)["left_distance_m"] == 1
    with pytest.raises(Empty):
        original.get_nowait()


def test_protocol_can_route_further_message_types(connection):
    class WithBattery(BinaryUartProtocol):
        def extract_message(self, buffer):
            if buffer[:1] == b"S" and len(buffer) >= 2:
                status = bytes(buffer[:2])
                del buffer[:2]
                return status
            return super().extract_message(buffer)

        def decode_message(self, data):
            if data[:1] == b"S":
                return {"type": "battery", "battery": data[1]}
            return super().decode_message(data)

    master, uart, path = connection
    uart._protocol = WithBattery()
    statuses = uart.subscribe("battery")
    uart.start_path_recording(path)
    os.write(master, message(0) + b"S\x50" + message(1))
    wait_for(lambda: path.pose.x == 1)
    assert statuses.get(timeout=1) == {"type": "battery", "battery": 80}


@pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf")])
def test_odometry_timeout_must_be_finite_and_positive(timeout):
    with pytest.raises(ValueError):
        Uart(odometry_timeout=timeout)
