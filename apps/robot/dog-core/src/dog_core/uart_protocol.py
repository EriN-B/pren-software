"""Binary UART protocol between the Pi 4 and the Pico, as agreed with electronics.

Every frame is ``0xA5 | type | struct | CRC-8`` at 115200 Baud 8N1, little endian and
packed. The CRC-8 (polynomial 0x07, start 0x00) covers type and struct. A receiver that
loses a byte waits for ``0xA5``, takes the length from the type and checks the CRC; on
a mismatch it searches again one byte further.

Pi to Pico, every 50 ms (``Instructions_t``, type 0x01)::

    int16  speed_left    0.1 rpm, positive forwards
    int16  speed_right   0.1 rpm, positive forwards
    int8   head_tilt     0.5 degrees per step, -80..+100 = -40..+50 degrees, + down
    uint8  flags         bit 0 legs_front, 1 legs_back, 2 brav, 3 signal_found
    uint8  seq           transaction number, +1 with every frame

Pico to Pi, every 50 ms (``SensorData_t``, type 0x81)::

    int16  dist_left     mm since start, positive forwards (wraps at 16 bits)
    int16  dist_right    mm since start, positive forwards (wraps at 16 bits)
    uint16 ultrasonic    mm, 0xFFFF = no echo
    uint8  ack_seq       seq of the last command received
    uint8  search_button 1 = pressed (debounced), 0 = not pressed

Inside the core both directions are plain dicts ("internal JSON"), see `Command` and
`Telemetry`; this module only turns them into bytes and back. Keep it in step with
``apps/sim-host/src/dog_sim_host/uart_frames.py``, the Pico emulator's copy.
"""

import struct
from typing import Protocol, TypedDict

SYNC = 0xA5
TYPE_COMMAND = 0x01
TYPE_TELEMETRY = 0x81

COMMAND_STRUCT = struct.Struct("<hhbBB")
TELEMETRY_STRUCT = struct.Struct("<hhHBB")
PAYLOAD_SIZES = {
    TYPE_COMMAND: COMMAND_STRUCT.size,
    TYPE_TELEMETRY: TELEMETRY_STRUCT.size,
}

FLAG_LEGS_FRONT = 0x01
FLAG_LEGS_BACK = 0x02
FLAG_BRAV = 0x04
FLAG_SIGNAL_FOUND = 0x08
FLAGS = {
    "legs_front": FLAG_LEGS_FRONT,
    "legs_back": FLAG_LEGS_BACK,
    "brav": FLAG_BRAV,
    "signal_found": FLAG_SIGNAL_FOUND,
}

HEAD_TILT_STEP = 0.5  # degrees per step of head_tilt
HEAD_TILT_MIN = -40.0  # degrees, up
HEAD_TILT_MAX = 50.0  # degrees, down
SPEED_STEP = 0.1  # rpm per step of speed_left / speed_right
NO_ECHO = 0xFFFF


class Command(TypedDict):
    """One ``Instructions_t``: wheel speeds in rpm and head tilt in degrees."""

    speed_left: float
    speed_right: float
    head_tilt: float
    legs_front: bool
    legs_back: bool
    brav: bool
    signal_found: bool
    seq: int


class Telemetry(TypedDict):
    """One ``SensorData_t`` as on the wire; distances wrap at 16 bits."""

    dist_left_mm: int
    dist_right_mm: int
    ultrasonic_mm: int | None
    ack_seq: int
    search_button: bool


def crc8(data: bytes) -> int:
    """CRC-8 with polynomial 0x07 and start value 0x00."""
    crc = 0
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = ((crc << 1) ^ 0x07) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc


def frame(frame_type: int, payload: bytes) -> bytes:
    """Wrap a struct in start byte, type and CRC."""
    body = bytes((frame_type,)) + payload
    return bytes((SYNC,)) + body + bytes((crc8(body),))


def extract_frame(buffer: bytearray) -> tuple[int, bytes] | None:
    """Remove and return the next valid ``(type, payload)``, or None if incomplete.

    Bytes before a start byte, unknown types and frames with a bad CRC are dropped
    one byte at a time, so the reader finds the next frame on its own.
    """
    while True:
        start = buffer.find(SYNC)
        if start < 0:
            buffer.clear()
            return None
        del buffer[:start]
        if len(buffer) < 2:
            return None
        size = PAYLOAD_SIZES.get(buffer[1])
        if size is None:
            del buffer[0]
            continue
        if len(buffer) < size + 3:
            return None
        body = bytes(buffer[1 : size + 2])
        if crc8(body) != buffer[size + 2]:
            del buffer[0]
            continue
        del buffer[: size + 3]
        return body[0], body[1:]


def _clamp(value: float, low: int, high: int) -> int:
    return max(low, min(high, round(value)))


def encode_command(command: Command) -> bytes:
    """A complete command frame; out-of-range values are clamped to the field."""
    flags = 0
    for name, mask in FLAGS.items():
        if command[name]:
            flags |= mask
    head = max(HEAD_TILT_MIN, min(HEAD_TILT_MAX, command["head_tilt"]))
    payload = COMMAND_STRUCT.pack(
        _clamp(command["speed_left"] / SPEED_STEP, -32768, 32767),
        _clamp(command["speed_right"] / SPEED_STEP, -32768, 32767),
        _clamp(head / HEAD_TILT_STEP, -128, 127),
        flags,
        command["seq"] & 0xFF,
    )
    return frame(TYPE_COMMAND, payload)


def decode_command(payload: bytes) -> Command:
    left, right, head, flags, seq = COMMAND_STRUCT.unpack(payload)
    return {
        "speed_left": round(left * SPEED_STEP, 1),
        "speed_right": round(right * SPEED_STEP, 1),
        "head_tilt": head * HEAD_TILT_STEP,
        **{name: bool(flags & mask) for name, mask in FLAGS.items()},
        "seq": seq,
    }


POSTURE_NAMES = {
    (False, False): "auf",
    (False, True): "sitz",
    (True, False): "vorderbeine_runter",
    (True, True): "platz",
}


def describe_command(command: Command) -> str:
    """One readable log line, e.g. ``L +53.7 R +53.7 rpm, head +0.0°, auf, brav``."""
    parts = [
        f"L {command['speed_left']:+.1f} R {command['speed_right']:+.1f} rpm",
        f"head {command['head_tilt']:+.1f}°",
        POSTURE_NAMES[(command["legs_front"], command["legs_back"])],
    ]
    parts += [name for name in ("brav", "signal_found") if command[name]]
    return ", ".join(parts)


def encode_telemetry(telemetry: Telemetry) -> bytes:
    ultrasonic = telemetry["ultrasonic_mm"]
    payload = TELEMETRY_STRUCT.pack(
        _wrap16(telemetry["dist_left_mm"]),
        _wrap16(telemetry["dist_right_mm"]),
        NO_ECHO if ultrasonic is None else _clamp(ultrasonic, 0, NO_ECHO - 1),
        telemetry["ack_seq"] & 0xFF,
        1 if telemetry["search_button"] else 0,
    )
    return frame(TYPE_TELEMETRY, payload)


def decode_telemetry(payload: bytes) -> Telemetry:
    left, right, ultrasonic, ack, button = TELEMETRY_STRUCT.unpack(payload)
    return {
        "dist_left_mm": left,
        "dist_right_mm": right,
        "ultrasonic_mm": None if ultrasonic == NO_ECHO else ultrasonic,
        "ack_seq": ack,
        "search_button": bool(button),
    }


def _wrap16(value: float) -> int:
    """A signed 16-bit value that wraps around like the Pico's counter."""
    return (round(value) + 0x8000) % 0x10000 - 0x8000


class UartProtocol(Protocol):
    """Wire format of `Uart`: framing, encoding and decoding.

    `Uart` keeps the robot's command state and sends it with `encode_command`;
    `extract_message` and `decode_message` turn incoming bytes into dicts that carry
    a non-empty string ``type`` for routing.
    """

    def encode_command(self, command: Command) -> bytes: ...

    def extract_message(self, buffer: bytearray) -> bytes | None:
        """Remove and return one complete incoming frame, or None if incomplete."""
        ...

    def decode_message(self, message: bytes) -> dict[str, object]: ...


class BinaryUartProtocol:
    """The agreed binary protocol; decodes telemetry as type ``"telemetry"``.

    The Pico's distances wrap at 16 bits, so the decoder keeps the previous reading
    and sums the differences to signed cumulative millimetres. Use one instance per
    connection.
    """

    def __init__(self) -> None:
        self._raw: tuple[int, int] | None = None
        self._total = [0, 0]

    def encode_command(self, command: Command) -> bytes:
        return encode_command(command)

    def extract_message(self, buffer: bytearray) -> bytes | None:
        found = extract_frame(buffer)
        return None if found is None else frame(*found)

    def decode_message(self, message: bytes) -> dict[str, object]:
        """Telemetry with ``left_mm`` / ``right_mm`` unwrapped since the first frame.

        The first frame sets the totals to its raw values, so a fresh Pico starts
        at zero. ``ultrasonic_cm`` is None without an echo.
        """
        frame_type, payload = message[1], message[2:-1]
        if frame_type != TYPE_TELEMETRY:
            raise ValueError(f"Unexpected frame type 0x{frame_type:02X}")
        data = decode_telemetry(payload)
        raw = (data["dist_left_mm"], data["dist_right_mm"])
        if self._raw is None:
            self._total = list(raw)
        else:
            for side in (0, 1):
                self._total[side] += _wrap16(raw[side] - self._raw[side])
        self._raw = raw
        ultrasonic = data["ultrasonic_mm"]
        return {
            "type": "telemetry",
            "left_mm": self._total[0],
            "right_mm": self._total[1],
            "ultrasonic_cm": None if ultrasonic is None else ultrasonic / 10,
            "ack_seq": data["ack_seq"],
            "search_button": data["search_button"],
        }
