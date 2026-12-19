"""The binary frames agreed with electronics, byte for byte."""

import pytest
from dog_core.uart_protocol import (
    BinaryUartProtocol,
    crc8,
    decode_command,
    encode_command,
    encode_telemetry,
    extract_frame,
)

STRAIGHT = {
    "speed_left": 53.7,
    "speed_right": 53.7,
    "head_tilt": 0.0,
    "legs_front": False,
    "legs_back": False,
    "brav": False,
    "signal_found": False,
    "seq": 1,
}


def test_crc8_is_the_standard_polynomial_0x07():
    assert crc8(b"123456789") == 0xF4  # the CRC-8 check value


def test_frames_byte_for_byte():
    # The same frames as in apps/sim-host/tests/test_simulator.py.
    assert encode_command(STRAIGHT) == bytes.fromhex("a50119021902000001c5")
    telemetry = {
        "dist_left_mm": 420,
        "dist_right_mm": 450,
        "ultrasonic_mm": 300,
        "ack_seq": 7,
        "search_button": True,
    }
    assert encode_telemetry(telemetry) == bytes.fromhex("a581a401c2012c01070184")


@pytest.mark.parametrize(
    ("field", "value", "sent"),
    [
        ("head_tilt", 30.0, 30.0),
        ("head_tilt", -40.0, -40.0),
        ("head_tilt", 99.0, 50.0),
        ("speed_left", -12.34, -12.3),
        ("speed_left", 1e9, 3276.7),
        ("seq", 300, 44),
    ],
)
def test_command_round_trip_and_clamping(field, value, sent):
    buffer = bytearray(encode_command({**STRAIGHT, field: value}))
    _, payload = extract_frame(buffer)
    assert decode_command(payload)[field] == sent


def test_flags_are_bit_masks():
    frame = encode_command({**STRAIGHT, "legs_back": True, "brav": True})
    assert frame[7] == 0b0110  # bit 1 legs_back, bit 2 brav


def test_decoder_reports_no_echo_as_none():
    protocol = BinaryUartProtocol()
    frame = encode_telemetry(
        {
            "dist_left_mm": 0,
            "dist_right_mm": 0,
            "ultrasonic_mm": None,
            "ack_seq": 0,
            "search_button": False,
        }
    )
    message = protocol.decode_message(protocol.extract_message(bytearray(frame)))
    assert message["ultrasonic_cm"] is None
    assert message["type"] == "telemetry"
    assert message["search_button"] is False


def test_decoder_reads_the_search_button():
    protocol = BinaryUartProtocol()
    frame = encode_telemetry(
        {
            "dist_left_mm": 0,
            "dist_right_mm": 0,
            "ultrasonic_mm": None,
            "ack_seq": 0,
            "search_button": True,
        }
    )
    message = protocol.decode_message(protocol.extract_message(bytearray(frame)))
    assert message["search_button"] is True


def test_commands_are_logged_readably():
    from dog_core.uart_protocol import describe_command

    command = {**STRAIGHT, "head_tilt": -12.5, "legs_back": True, "brav": True}
    assert describe_command(command) == "L +53.7 R +53.7 rpm, head -12.5°, sitz, brav"
