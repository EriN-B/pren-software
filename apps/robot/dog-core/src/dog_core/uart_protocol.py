"""Replaceable UART framing, movement encoding and sensor decoding.

The wire format is the UART protocol of the PREN report, chapter 7.6 «Schnittstellen»
(115200 Baud 8N1, one compact JSON object per line), plus the posture command
``vorderbeine_runter``. States use cm/s like the wire, but degrees and metres; this
module converts angles (rad on the wire) and distances (cm on the wire).
"""

import json
import math
import time
from typing import Protocol

#: Every field of a command object (report 7.6, «UART-Befehle»). Each message carries
#: all of them; fields that are not set are null.
COMMAND_FIELDS = (
    "drive",
    "rotate",
    "stop",
    "sitz",
    "platz",
    "auf",
    "vorderbeine_runter",
    "brav",
    "signal_found",
    "head_tilt",
)


class UartProtocol(Protocol):
    """An encoder owns the entire message, including framing and checksums.

    Inputs use cm/s and degrees, independent of wire format.
    Implementations should be stateless or safe for concurrent calls.
    """

    def encode_rotate(self, degrees: float) -> bytes:
        """Encode a relative turn; positive degrees mean clockwise."""
        ...

    def encode_drive(self, speed: float, angle: float) -> bytes:
        """Encode speed in cm/s and steering angle in degrees."""
        ...

    def encode_stop(self) -> bytes:
        """Encode a request to stop driving and rotation."""
        ...

    def encode_head_tilt(self, deg: float) -> bytes:
        """Encode the requested head tilt in degrees."""
        ...

    def encode_sitz(self) -> bytes:
        """Encode the sit command."""
        ...

    def encode_platz(self) -> bytes:
        """Encode the lie-down command."""
        ...

    def encode_auf(self) -> bytes:
        """Encode the stand-up command."""
        ...

    def encode_vorderbeine_runter(self) -> bytes:
        """Encode the lower-front-legs posture."""
        ...

    def encode_brav(self) -> bytes:
        """Encode the praise sequence («Brav»)."""
        ...

    def encode_signal_found(self) -> bytes:
        """Encode the signal that the bone has been found."""
        ...

    def extract_message(self, buffer: bytearray) -> bytes | None:
        """Remove and return one complete incoming frame, or None if incomplete."""
        ...

    def decode_message(self, message: bytes) -> dict[str, object]:
        """Decode any incoming message, including its non-empty string type."""
        ...


def _number(value: object, name: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
    ):
        raise ValueError(f"{name} must be a finite number")
    return float(value)


class JsonUartProtocol:
    """Protocol of report chapter 7.6: one ASCII JSON object per line.

    Commands (Pi to Pico) are always the complete object of `COMMAND_FIELDS`, with
    null for every field that is not set, for example
    ``{"drive":{"speed":22.5,"angle":0.0},"rotate":null,"stop":null,...}``.
    Speeds are cm/s, angles rad. Sign conventions follow dog-core: positive rotate
    and steering angles turn clockwise (right), positive head tilt pitches down.
    """

    @staticmethod
    def _encode(**fields: object) -> bytes:
        unknown = set(fields) - set(COMMAND_FIELDS)
        if unknown:
            raise ValueError(f"Unknown command fields: {sorted(unknown)}")
        message = json.dumps(
            {name: fields.get(name) for name in COMMAND_FIELDS},
            separators=(",", ":"),
            allow_nan=False,
        )
        # Framing belongs here, so a binary replacement need not use newlines.
        return (message + "\n").encode("ascii")

    def encode_rotate(self, degrees: float) -> bytes:
        return self._encode(rotate=round(math.radians(degrees), 6))

    def encode_drive(self, speed: float, angle: float) -> bytes:
        return self._encode(
            drive={
                "speed": round(speed, 3),
                "angle": round(math.radians(angle), 6),
            }
        )

    def encode_stop(self) -> bytes:
        return self._encode(stop=True)

    def encode_head_tilt(self, deg: float) -> bytes:
        return self._encode(head_tilt=round(math.radians(deg), 6))

    def encode_sitz(self) -> bytes:
        return self._encode(sitz=True)

    def encode_platz(self) -> bytes:
        return self._encode(platz=True)

    def encode_auf(self) -> bytes:
        return self._encode(auf=True)

    def encode_vorderbeine_runter(self) -> bytes:
        return self._encode(vorderbeine_runter=True)

    def encode_brav(self) -> bytes:
        return self._encode(brav=True)

    def encode_signal_found(self) -> bytes:
        return self._encode(signal_found=True)

    def extract_message(self, buffer: bytearray) -> bytes | None:
        end = buffer.find(b"\n")
        if end < 0:
            if len(buffer) > 4096:
                buffer.clear()
                raise ValueError("Incoming UART message exceeds 4096 bytes")
            return None
        message = bytes(buffer[:end])
        del buffer[: end + 1]
        if len(message) > 4096:
            raise ValueError("Incoming UART message exceeds 4096 bytes")
        return message

    def decode_message(self, message: bytes) -> dict[str, object]:
        """Decode the Pico's telemetry (report 7.6, «UART-Telemetrie», every 50 ms).

        Wire: {"encoder_odometry":{"left_distance_cm":0.0,"right_distance_cm":0.0},
        "heading_rad":0.0,"ultrasonic_cm":18.5,"search_button":false}

        Returned as ``type`` "telemetry" in dog-core units: ``left_distance_m`` and
        ``right_distance_m`` (signed cumulative metres, positive forwards),
        ``heading_deg`` (clockwise degrees in [0, 360), None without IMU),
        ``ultrasonic_cm`` (None when nothing was measured) and ``search_button``.
        The wire carries no time, so ``timestamp`` is the monotonic receive time.

        Objects with a string ``type`` instead of ``encoder_odometry`` are not part of
        7.6; they pass through unchanged so later message types can be routed.
        """
        data = json.loads(message)
        if not isinstance(data, dict):
            raise TypeError("Incoming UART message must be an object")
        if "encoder_odometry" not in data:
            if not isinstance(data.get("type"), str) or not data["type"]:
                raise ValueError("Incoming UART message is not telemetry (report 7.6)")
            return data
        encoders = data["encoder_odometry"]
        if not isinstance(encoders, dict):
            raise TypeError("encoder_odometry must be an object")
        heading = data["heading_rad"]
        ultrasonic = data["ultrasonic_cm"]
        button = data["search_button"]
        if button is not None and not isinstance(button, bool):
            raise TypeError("search_button must be a boolean or null")
        return {
            "type": "telemetry",
            "timestamp": time.monotonic(),
            "left_distance_m": _number(encoders["left_distance_cm"], "left_distance_cm")
            / 100,
            "right_distance_m": _number(
                encoders["right_distance_cm"], "right_distance_cm"
            )
            / 100,
            "heading_deg": None
            if heading is None
            else math.degrees(_number(heading, "heading_rad")) % 360,
            "ultrasonic_cm": None
            if ultrasonic is None
            else _number(ultrasonic, "ultrasonic_cm"),
            "search_button": button,
        }
