"""Robot movement commands over UART on Raspberry Pi OS."""

import copy
import logging
import math
import os
import select
import termios
import time
import tty
from queue import Queue
from threading import Event, Lock, RLock, Thread, current_thread
from typing import Self

from dog_core.odometry import Odometry
from dog_core.uart_protocol import (
    HEAD_TILT_MAX,
    HEAD_TILT_MIN,
    BinaryUartProtocol,
    Command,
    UartProtocol,
    describe_command,
)

DRIVE_SPEED = 22.5  # cm/s, 2.5 x 9 cm/s

# Robot geometry (CAD, same as the simulator's dog.xml).
WHEEL_DIAMETER = 0.08  # m, driven front wheels
# Effective track width for heading and turns, not the 0.143 m between the wheels in
# the CAD: when turning in place the rear omni wheels and the wheel contact scrub, so
# the robot turns less than the wheel distances say. 0.163 m is measured in the
# simulator (rotate(90) and rotate(170) land within 1 degree); calibrate it on the
# real robot with rotate(180) and measure the real angle: new = old * encoder / real.
TRACK_WIDTH = 0.163  # m
WHEELBASE = 0.227  # m, driven axle to the rear omni wheels

SEND_PERIOD = 0.05  # s; the Pico stops the wheels after 0.5 s without a frame
DRIVE_TIMEOUT = 0.5  # s; drive() must be renewed, else the wheels stop
TRIGGER_FRAMES = 4  # frames a brav / signal_found bit stays set (0 -> 1 starts it)
TURN_RATE = math.radians(90)  # rad/s for rotate()
TURN_TOLERANCE = 0.5  # degrees; rotate() is done within this
TURN_MIN_RATE = math.radians(15)  # rad/s; slower, the wheels stall before the target
TURN_PROGRESS = 1.0  # degrees closer to the target that count as progress
TURN_STALL_TIMEOUT = 3.0  # s; a turn without progress for this long stops the wheels
MAX_STEER = 80.0  # degrees; steering angles are limited to this

#: Leg bits per posture: (legs_front, legs_back).
POSTURES = {
    "auf": (False, False),
    "sitz": (False, True),
    "vorderbeine_runter": (True, False),
    "platz": (True, True),
}


def rpm(speed: float) -> float:
    """Wheel speed in rpm for a surface speed in m/s."""
    return speed * 60 / (math.pi * WHEEL_DIAMETER)


class Uart:
    """Movement commands over serial using 8N1 with no flow control.

    Construction does not access hardware. Call ``open()`` or use a ``with``
    block. Timeouts are finite seconds; zero means non-blocking. Reads and
    writes may run concurrently, but calls in the same direction are serialized.
    Path recording stops automatically on close. Stop other I/O workers first.

    States use ``rotate()``, ``drive()``, ``stop()``, ``head_tilt()`` and the
    posture calls. They change the command state (`Command`), which a sender
    thread transmits every 50 ms from the first command on, as the Pico expects.
    The Pico only regulates two wheel speeds: this class turns speed and steering
    angle into wheel speeds and turns in place itself, measured by the encoders.
    Incoming telemetry is routed as type ``"telemetry"`` with cumulative wheel
    distances in metres and the clockwise heading in degrees, both from the
    encoders, plus ``search_button``. Calls return without waiting for movement to
    finish. The replaceable
    protocol defines the bytes; the default is `BinaryUartProtocol`.
    """

    def __init__(
        self,
        port: str = "/dev/ttys002",  # TODO: change to /dev/serial0 when running on raspberry pi
        baudrate: int = 115200,
        *,
        timeout: float = 1.0,
        write_timeout: float = 1.0,
        odometry_timeout: float = 1.0,
        protocol: UartProtocol | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        if not isinstance(baudrate, int) or baudrate <= 0:
            raise ValueError("baudrate must be a positive integer")
        self._speed = getattr(termios, f"B{baudrate}", None)
        if self._speed is None:
            raise ValueError(f"Unsupported baud rate on this system: {baudrate}")
        for name, value in (("timeout", timeout), ("write_timeout", write_timeout)):
            if not math.isfinite(value) or value < 0:
                raise ValueError(f"{name} must be finite and non-negative")
        if not math.isfinite(odometry_timeout) or odometry_timeout <= 0:
            raise ValueError("odometry_timeout must be finite and positive")

        self._port = port
        self._timeout = timeout
        self._write_timeout = write_timeout
        self._log = logger if logger is not None else logging.getLogger(__name__)
        self._protocol = BinaryUartProtocol() if protocol is None else protocol
        self._fd: int | None = None
        self._read_lock = Lock()
        self._write_lock = RLock()
        self._path: Odometry | None = None
        self._receiver: Thread | None = None
        self._receiver_stop = Event()
        self._odometry_timeout = odometry_timeout
        self._last_odometry = 0.0
        self._odometry_error: str | None = None
        self._routing_lock = Lock()
        self._subscribers: dict[str, list[Queue[dict[str, object]]]] = {}
        self._command: Command = {
            "speed_left": 0.0,
            "speed_right": 0.0,
            "head_tilt": 0.0,
            "legs_front": False,
            "legs_back": False,
            "brav": False,
            "signal_found": False,
            "seq": 0,
        }
        self._drive: tuple[float, float] | None = None  # wheel speeds in m/s
        self._drive_until = 0.0
        # Unwrapped encoder heading to reach, clockwise degrees; keeps the turn's sign.
        self._turn_target: float | None = None
        self._turn_remaining = 0.0  # smallest angle to the target so far, degrees
        self._turn_progress = 0.0  # when _turn_remaining last shrank
        self._triggers = {"brav": 0, "signal_found": 0}  # frames left with bit set
        self._heading: float | None = None  # latest encoder heading, unwrapped degrees
        self._logged: Command | None = None  # last command logged at INFO
        self._sender: Thread | None = None
        self._sender_stop = Event()

    @property
    def is_open(self) -> bool:
        """Whether this object currently owns an open serial port."""
        return self._fd is not None

    def open(self) -> Self:
        """Open/configure the port and return this instance, even if already open.

        OS errors (including missing devices and permission errors) propagate.
        If configuration fails, the newly opened descriptor is closed.
        """
        with self._read_lock, self._write_lock:
            if self.is_open:
                return self
            fd = os.open(self._port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
            try:
                settings = termios.tcgetattr(fd)
                # Preserve bytes exactly instead of treating UART as a text terminal.
                tty.cfmakeraw(settings)
                settings[0] &= ~(termios.IXON | termios.IXOFF | termios.IXANY)
                settings[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
                settings[4] = settings[5] = self._speed
                settings[6][termios.VMIN] = 1
                settings[6][termios.VTIME] = 0
                termios.tcsetattr(fd, termios.TCSANOW, settings)
            except BaseException:
                os.close(fd)
                raise
            self._fd = fd
        return self

    def close(self) -> None:
        """Close the port after active I/O finishes; safe to call repeatedly."""
        self._sender_stop.set()
        if self._sender is not None and self._sender is not current_thread():
            self._sender.join(timeout=1.0)
        self._sender = None
        self._receiver_stop.set()
        if self._receiver is not None and self._receiver is not current_thread():
            self._receiver.join(timeout=1.0)
            if self._receiver.is_alive():
                raise RuntimeError("UART receiver has not stopped")
        self._receiver = None
        with self._read_lock, self._write_lock:
            if self._fd is not None:
                fd, self._fd = self._fd, None
                os.close(fd)

    def start_path_recording(self, path: Odometry) -> None:
        """Continuously record sensor telemetry across all states.

        Start once, immediately after open(), while still at home. Until the
        first reading arrives, movement is refused. Missing telemetry stops
        the robot and prevents further movement; stop() always stays available.
        Other components subscribe to messages; they never read the port.
        """
        self._require_open()
        if self._receiver is not None:
            raise RuntimeError("Path recording has already started")
        if path.initialized:
            raise ValueError("Path recording must start with a new home baseline")
        self._path = path
        self._odometry_error = None
        self._last_odometry = time.monotonic()
        self.start_receiving()

    def start_receiving(self) -> None:
        """Start the single serial reader, optionally without path recording."""
        with self._read_lock:
            self._require_open()
            if self._receiver is not None:
                raise RuntimeError("UART receiver has already started")
            self._receiver_stop.clear()
            self._receiver = Thread(
                target=self._receive_messages, name="UART receiver", daemon=True
            )
            self._receiver.start()

    def subscribe(self, message_type: str) -> Queue[dict[str, object]]:
        """Create a component's inbox for this type, independent of other inboxes.

        Keep the inbox across state changes and use inbox.get(timeout=...) to
        receive messages. Every subscriber gets its own copy of future messages.
        Subscribe before sending a command or expecting a response: messages
        without a consumer are discarded. Consumers must drain their inboxes.
        """
        if not isinstance(message_type, str) or not message_type:
            raise ValueError("message_type must be a non-empty string")
        inbox: Queue[dict[str, object]] = Queue()
        with self._routing_lock:
            self._subscribers.setdefault(message_type, []).append(inbox)
        return inbox

    def unsubscribe(self, message_type: str, inbox: Queue[dict[str, object]]) -> None:
        """Stop future delivery; messages already in the inbox remain available."""
        with self._routing_lock:
            self._subscribers[message_type].remove(inbox)
            if not self._subscribers[message_type]:
                del self._subscribers[message_type]

    def _dispatch_message(self, message: dict[str, object]) -> None:
        message_type = message["type"]
        if message_type == "telemetry":
            message = self._telemetry(message)
        records_path = (
            message_type == "telemetry"
            and self._path is not None
            and self._odometry_error is None
        )
        with self._routing_lock:
            inboxes = self._subscribers.get(message_type, [])
            for inbox in inboxes:
                inbox.put(copy.deepcopy(message))
        if records_path:
            self._path.record(
                timestamp=message["timestamp"],
                left_distance_m=message["left_distance_m"],
                right_distance_m=message["right_distance_m"],
                heading_deg=message["heading_deg"],
            )
            self._last_odometry = time.monotonic()

    def _telemetry(self, raw: dict[str, object]) -> dict[str, object]:
        """Add metres, encoder heading and receive time; steer a running turn."""
        left = raw["left_mm"] / 1000
        right = raw["right_mm"] / 1000
        # Differential drive: the left wheel ahead of the right one turns clockwise.
        heading = math.degrees((left - right) / TRACK_WIDTH)
        self._heading = heading
        self._steer_turn(heading)
        return {
            "type": "telemetry",
            "timestamp": time.monotonic(),
            "left_distance_m": left,
            "right_distance_m": right,
            "heading_deg": heading % 360,
            "ultrasonic_cm": raw["ultrasonic_cm"],
            "ack_seq": raw["ack_seq"],
            "search_button": raw["search_button"],
        }

    def _steer_turn(self, heading: float) -> None:
        """Turn in place towards the target, slowing down over the last degrees."""
        with self._write_lock:
            if self._turn_target is None:
                return
            error = self._turn_target - heading
            now = time.monotonic()
            if abs(error) <= self._turn_remaining - TURN_PROGRESS:
                self._turn_remaining = abs(error)
                self._turn_progress = now
            stalled = now - self._turn_progress >= TURN_STALL_TIMEOUT
            if abs(error) <= TURN_TOLERANCE or stalled:
                if abs(error) > TURN_TOLERANCE:
                    self._log.warning("Turn stopped %.1f degrees short", error)
                self._turn_target = None
                self._send_frame()  # stop now, not with the next frame

    def _turn_speeds(self) -> tuple[float, float]:
        """Wheel speeds in m/s for the running turn, as the encoders report it."""
        error = self._turn_target - self._heading
        rate = max(TURN_MIN_RATE, min(TURN_RATE, math.radians(abs(error)) * 3))
        wheel = math.copysign(rate * TRACK_WIDTH / 2, error)
        return wheel, -wheel

    def _wheel_speeds(self) -> tuple[float, float]:
        if self._turn_target is not None and self._heading is not None:
            return self._turn_speeds()
        if self._drive is not None and time.monotonic() < self._drive_until:
            return self._drive
        self._drive = None
        return 0.0, 0.0

    def _send_frame(self) -> None:
        """Send the complete command state once; called every 50 ms and on changes."""
        with self._write_lock:
            left, right = self._wheel_speeds()
            command = self._command
            command["speed_left"] = rpm(left)
            command["speed_right"] = rpm(right)
            for name, frames in self._triggers.items():
                command[name] = frames > 0
                self._triggers[name] = max(0, frames - 1)
            command["seq"] = (command["seq"] + 1) % 256
            # Frames repeat every 50 ms: log only those that change something.
            content = {k: v for k, v in command.items() if k != "seq"}
            if content != self._logged:
                self._logged = content
                self._log.info("UART send: %s", describe_command(command))
            self._write(self._protocol.encode_command(command))

    def _send_loop(self) -> None:
        next_send = time.monotonic() + SEND_PERIOD
        while not self._sender_stop.wait(max(0.0, next_send - time.monotonic())):
            next_send += SEND_PERIOD
            try:
                self._send_frame()
            except Exception:  # noqa: BLE001 - keep sending; the Pico's watchdog stops it
                self._log.exception("Sending the command frame failed")

    def _update(self, **changes: object) -> None:
        """Change the command state, send it now and keep sending it every 50 ms."""
        with self._write_lock:
            self._require_open()
            for name, value in changes.items():
                if name in self._triggers:
                    self._triggers[name] = TRIGGER_FRAMES
                elif name.startswith("_"):
                    setattr(self, name, value)
                else:
                    self._command[name] = value
            self._send_frame()
            if self._sender is None:
                self._sender_stop.clear()
                self._sender = Thread(
                    target=self._send_loop, name="UART sender", daemon=True
                )
                self._sender.start()

    def _receive_messages(self) -> None:
        buffer = bytearray()
        try:
            while not self._receiver_stop.is_set():
                with self._read_lock:
                    fd = self._require_open()
                    readable = select.select([fd], [], [], 0.05)[0]
                    if readable:
                        chunk = os.read(fd, 4096)
                        if not chunk:
                            raise OSError("UART disconnected while receiving messages")
                        buffer.extend(chunk)
                while buffer:
                    try:
                        message = self._protocol.extract_message(buffer)
                        if message is None:
                            break
                        self._dispatch_message(self._protocol.decode_message(message))
                    except (ValueError, TypeError, KeyError) as exc:
                        self._log.warning("Invalid incoming UART message: %s", exc)
                if (
                    self._path is not None
                    and self._odometry_error is None
                    and time.monotonic() - self._last_odometry >= self._odometry_timeout
                ):
                    self._fail_odometry(
                        "No fresh odometry received; home tracking is lost"
                    )
        except Exception as exc:  # noqa: BLE001 - any receiver failure must stop the robot
            self._log.exception("UART receiver failed")
            self._fail_odometry(str(exc))

    def _fail_odometry(self, reason: str) -> None:
        # Latch the fault and stop, but keep routing other messages after a timeout.
        with self._write_lock:
            if self._odometry_error is not None:
                return
            self._odometry_error = reason
            self._log.error("Home tracking stopped: %s", reason)
            try:
                self.stop()
            except Exception:  # noqa: BLE001 - report failure of the emergency stop
                self._log.exception("Stopping after odometry failure failed")

    def _require_odometry(self) -> None:
        if self._path is not None and (
            self._odometry_error is not None
            or self._receiver is None
            or not self._receiver.is_alive()
            or self._receiver_stop.is_set()
            or not self._path.initialized
            or time.monotonic() - self._last_odometry >= self._odometry_timeout
        ):
            raise RuntimeError(
                self._odometry_error or "No fresh odometry; movement refused"
            )

    def require_odometry(self) -> None:
        """Require healthy path recording, including while waiting for a turn."""
        with self._write_lock:
            if self._path is None:
                raise RuntimeError("Path recording has not started")
            self._require_odometry()

    def _require_open(self) -> int:
        if self._fd is None:
            raise RuntimeError("UART is closed; call open() first")
        return self._fd

    @staticmethod
    def _validate_number(name: str, value: float) -> None:
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
        ):
            raise ValueError(f"{name} must be a finite number")

    def rotate(self, degrees: float) -> None:
        """Request a relative turn in place; positive degrees turn clockwise.

        Negative degrees turn counterclockwise. The angle must be finite and
        below a full turn. The wheels turn against each other until the
        encoders report the new heading. Returns at once, without waiting.
        """
        self._validate_number("degrees", degrees)
        with self._write_lock:
            self._require_open()
            self._require_odometry()
            if self._heading is None:
                raise RuntimeError("No telemetry yet; cannot measure a turn")
            self._update(
                _drive=None,
                _turn_target=self._heading + degrees,
                _turn_remaining=abs(degrees),
                _turn_progress=time.monotonic(),
            )

    @property
    def turning(self) -> bool:
        """True while a `rotate()` has not reached its heading yet."""
        return self._turn_target is not None

    def drive(self, speed: float, angle: float = 0.0) -> None:
        """Request driving at a speed in cm/s with a steering angle.

        Positive speed is forwards, negative is reverse, zero requests no
        driving. Angle is in degrees: zero is straight, positive steers right,
        negative steers left, limited to 80 degrees. Like a bicycle with the
        robot's wheelbase, this becomes a speed for each driven wheel.

        Driving lasts 0.5 s; renew it to keep going. A new command replaces it,
        ``stop()`` ends it at once.
        """
        self._validate_number("speed", speed)
        self._validate_number("angle", angle)
        steer = math.radians(max(-MAX_STEER, min(MAX_STEER, angle)))
        forward = speed / 100
        turn = forward * math.tan(steer) / WHEELBASE  # rad/s, clockwise
        offset = turn * TRACK_WIDTH / 2
        with self._write_lock:
            self._require_odometry()
            self._update(
                _turn_target=None,
                _drive=(forward + offset, forward - offset),
                _drive_until=time.monotonic() + DRIVE_TIMEOUT,
            )

    def stop(self) -> None:
        """Stop driving and turning: both wheel speeds 0."""
        self._update(_drive=None, _turn_target=None)

    def head_tilt(self, deg: float) -> None:
        """Request a head tilt in degrees from neutral; positive tilts down.

        The protocol carries -40 to +50 degrees; values beyond are clamped.
        """
        self._validate_number("deg", deg)
        self._update(head_tilt=max(HEAD_TILT_MIN, min(HEAD_TILT_MAX, deg)))

    def _posture(self, name: str) -> None:
        front, back = POSTURES[name]
        self._update(legs_front=front, legs_back=back)

    def sitz(self) -> None:
        """Sit: rear legs down."""
        self._posture("sitz")

    def platz(self) -> None:
        """Lie down: all legs down."""
        self._posture("platz")

    def auf(self) -> None:
        """Stand: all legs up."""
        self._posture("auf")

    def vorderbeine_runter(self) -> None:
        """Lower the front legs only."""
        self._posture("vorderbeine_runter")

    def brav(self) -> None:
        """Start the «Brav» sequence (wag) once."""
        self._update(brav=True)

    def signal_found(self) -> None:
        """Start the bone-found signal once."""
        self._update(signal_found=True)

    def _read(self, size: int = 1) -> bytes:
        """Read up to ``size`` bytes within one overall read timeout.

        Returns partial data on timeout, or ``b''`` if no bytes arrive. This
        does not imply a complete message. A detected hangup raises OSError.
        """
        if not isinstance(size, int) or size < 0:
            raise ValueError("size must be a non-negative integer")
        # Check before waiting for the lock: the receiver holds it almost always.
        if self._receiver is not None:
            raise RuntimeError("UART receiver owns incoming data; use subscribe()")
        with self._read_lock:
            if self._receiver is not None:
                raise RuntimeError("UART receiver owns incoming data; use subscribe()")
            fd = self._require_open()
            # All received fragments share one timeout, rather than restarting it.
            deadline = time.monotonic() + self._timeout
            data = bytearray()
            try:
                while len(data) < size:
                    remaining = max(0.0, deadline - time.monotonic())
                    if not select.select([fd], [], [], remaining)[0]:
                        break
                    try:
                        chunk = os.read(fd, size - len(data))
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            break
                        continue
                    if not chunk:
                        raise OSError("UART connection closed while reading")
                    data.extend(chunk)
                    if time.monotonic() >= deadline:
                        break
            finally:
                # Log raw bytes safely, including partial reads and empty timeouts.
                self._log.debug(
                    "UART read %s: received %d/%d bytes: %s",
                    self._port,
                    len(data),
                    size,
                    bytes(data).hex(" "),
                )
            return bytes(data)

    def _write(self, data: bytes | bytearray | memoryview) -> int:
        """Queue all bytes for transmission and return their count.

        Raises TimeoutError if the port cannot accept the entire payload within
        one write timeout. Some bytes may already have been transmitted: blindly
        retrying can duplicate a command. Success is not a Pico acknowledgement.
        """
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError("data must be bytes, bytearray or memoryview")
        payload_bytes = bytes(data)
        payload = memoryview(payload_bytes)
        # Keep each complete command together when callers send concurrently.
        with self._write_lock:
            fd = self._require_open()
            deadline = time.monotonic() + self._write_timeout
            sent = 0
            try:
                while sent < len(payload):
                    remaining = max(0.0, deadline - time.monotonic())
                    if not select.select([], [fd], [], remaining)[1]:
                        raise TimeoutError(f"UART write timed out after {sent} bytes")
                    try:
                        # Continue after short writes without duplicating earlier bytes.
                        count = os.write(fd, payload[sent:])
                    except BlockingIOError:
                        count = 0
                    sent += count
                    if sent < len(payload) and time.monotonic() >= deadline:
                        raise TimeoutError(f"UART write timed out after {sent} bytes")
            finally:
                self._log.debug(
                    "UART write %s: queued %d/%d bytes: %s",
                    self._port,
                    sent,
                    len(payload),
                    payload_bytes.hex(" "),
                )
            return sent

    def __enter__(self) -> Self:
        self.open()
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()
