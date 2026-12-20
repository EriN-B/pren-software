"""Exercise the real POSIX transport through a pseudo-terminal, without GPIO."""

import math
import os
import select
import termios
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from dog_core.states import (
    auf_before_brav,
    auf_before_hier,
    auf_before_such,
    found,
    perform_auf,
    perform_brav,
    platz,
    sitz,
)
from dog_core.uart import (
    POSTURES,
    TRACK_WIDTH,
    TURN_RATE,
    TURN_STALL_TIMEOUT,
    Uart,
    rpm,
)
from dog_core.uart_protocol import decode_command, encode_telemetry, extract_frame


class MasterDrain:
    """Read the pty master in the background so writes never block.

    The sender keeps writing frames every 50 ms while a test runs.
    """

    def __init__(self, master):
        self._master = master
        self._data = bytearray()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        while not self._stop.is_set():
            if select.select([self._master], [], [], 0.01)[0]:
                chunk = os.read(self._master, 4096)
                with self._lock:
                    self._data += chunk

    def data(self):
        with self._lock:
            return bytes(self._data)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._thread.join()


@pytest.fixture
def serial_pair():
    master, slave = os.openpty()
    try:
        yield master, slave, Uart(os.ttyname(slave), timeout=0.05)
    finally:
        os.close(master)
        os.close(slave)


def test_binary_round_trip_and_configuration(serial_pair):
    master, slave, uart = serial_pair
    payload = bytes(range(256))
    assert not uart.is_open
    with uart:
        assert uart.is_open
        settings = termios.tcgetattr(slave)
        assert settings[4:6] == [termios.B115200, termios.B115200]
        assert settings[2] & termios.CSIZE == termios.CS8
        assert not settings[2] & (termios.PARENB | termios.CSTOPB)
        assert not settings[0] & (termios.IXON | termios.IXOFF | termios.IXANY)
        assert not settings[3] & (termios.ICANON | termios.ECHO)

        assert uart._write(payload) == len(payload)
        assert select.select([master], [], [], 1)[0]
        assert os.read(master, len(payload)) == payload
        os.write(master, payload)
        assert uart._read(len(payload)) == payload
    assert not uart.is_open


def test_read_timeout_returns_partial_or_empty_data(serial_pair):
    master, _, uart = serial_pair
    with uart:
        os.write(master, b"OK")
        assert uart._read(10) == b"OK"
        assert uart._read() == b""


def test_read_collects_fragments_while_writes_can_proceed(serial_pair):
    master, _, uart = serial_pair
    with uart, ThreadPoolExecutor(max_workers=1) as pool:
        os.write(master, b"O")
        pending = pool.submit(uart._read, 2)
        assert uart._write(b"PING") == 4
        assert select.select([master], [], [], 1)[0]
        assert os.read(master, 4) == b"PING"
        os.write(master, b"K")
        assert pending.result(timeout=1) == b"OK"


def test_zero_timeout_reads_available_data_without_waiting(serial_pair):
    master, slave, _ = serial_pair
    with Uart(os.ttyname(slave), timeout=0) as uart:
        os.write(master, b"OK")
        assert select.select([slave], [], [], 1)[0]
        assert uart._read(10) == b"OK"
        assert uart._read() == b""


def test_close_and_reopen_are_safe(serial_pair):
    _, _, uart = serial_pair
    uart.close()
    with uart:
        uart.open()
        assert uart._read(0) == b""
        assert uart._write(b"") == 0
    uart.close()
    with uart:
        assert uart.is_open


def test_context_closes_on_error(serial_pair):
    _, _, uart = serial_pair
    with pytest.raises(ValueError, match="application error"), uart:
        raise ValueError("application error")
    assert not uart.is_open


@pytest.mark.parametrize("operation", [lambda u: u._read(), lambda u: u._write(b"x")])
def test_io_requires_open_port(operation):
    with pytest.raises(RuntimeError, match="closed"):
        operation(Uart())


@pytest.mark.parametrize(
    "kwargs",
    [
        {"baudrate": 0},
        {"baudrate": 12345},
        {"baudrate": 115200.0},
        {"timeout": -1},
        {"timeout": float("inf")},
        {"timeout": float("nan")},
        {"write_timeout": -1},
    ],
)
def test_invalid_configuration(kwargs):
    with pytest.raises(ValueError):
        Uart(**kwargs)


def test_bad_arguments(serial_pair):
    _, _, uart = serial_pair
    with uart:
        with pytest.raises(ValueError):
            uart._read(-1)
        with pytest.raises(ValueError):
            uart._read(1.5)
        with pytest.raises(TypeError):
            uart._write("text must be encoded explicitly")


def test_missing_port(tmp_path):
    uart = Uart(str(tmp_path / "missing-uart"))
    with pytest.raises(FileNotFoundError):
        uart.open()
    assert not uart.is_open


def test_configuration_error_closes_descriptor(serial_pair):
    _, _, uart = serial_pair
    real_close = os.close
    with (
        patch("dog_core.uart.termios.tcsetattr", side_effect=OSError("config failed")),
        patch("dog_core.uart.os.close", wraps=real_close) as close,
    ):
        with pytest.raises(OSError, match="config failed"):
            uart.open()
        close.assert_called_once()
        closed_fd = close.call_args.args[0]
    with pytest.raises(OSError):
        os.fstat(closed_fd)
    assert not uart.is_open


def test_partial_writes_send_entire_payload(serial_pair):
    master, _, uart = serial_pair
    real_write = os.write
    with (
        uart,
        patch(
            "dog_core.uart.os.write",
            side_effect=lambda fd, data: real_write(fd, data[:2]),
        ),
    ):
        assert uart._write(bytearray(b"HELLO")) == 5
    assert select.select([master], [], [], 1)[0]
    assert os.read(master, 5) == b"HELLO"


def test_write_timeout_when_output_buffer_fills(serial_pair):
    _, slave, _ = serial_pair
    with (
        Uart(os.ttyname(slave), write_timeout=0.01) as uart,
        pytest.raises(TimeoutError, match="write timed out"),
    ):
        uart._write(b"x" * 1_000_000)


def test_read_uses_one_deadline_for_all_fragments(serial_pair):
    _, _, uart = serial_pair
    with (
        uart,
        patch("dog_core.uart.time.monotonic", side_effect=[0, 0, 0.03, 0.03]),
        patch(
            "dog_core.uart.select.select", side_effect=[([0], [], []), ([], [], [])]
        ) as wait,
        patch("dog_core.uart.os.read", return_value=b"x"),
    ):
        assert uart._read(2) == b"x"
        assert wait.call_args_list[0].args[3] == pytest.approx(0.05)
        assert wait.call_args_list[1].args[3] == pytest.approx(0.02)


def frames(data: bytes) -> list[dict]:
    """Every complete command frame in `data`, decoded."""
    buffer = bytearray(data)
    found = []
    while (frame := extract_frame(buffer)) is not None:
        found.append(decode_command(frame[1]))
    return found


def first_command(master, timeout=1.0):
    assert select.select([master], [], [], timeout)[0]
    return frames(os.read(master, 1024))[0]


IDLE = {"speed_left": 0.0, "speed_right": 0.0, "head_tilt": 0.0}
LEGS = {"legs_front": False, "legs_back": False}


@pytest.mark.parametrize(
    ("method", "arguments", "expected"),
    [
        ("drive", (7.5, -30), {"speed_left": 14.2, "speed_right": 21.6}),
        ("drive", (22.5, 0), {"speed_left": 53.7, "speed_right": 53.7}),
        ("drive", (22.5, 15), {"speed_left": 58.9, "speed_right": 48.5}),
        ("drive", (-22.5, 0), {"speed_left": -53.7, "speed_right": -53.7}),
        ("drive", (0,), IDLE),
        ("stop", (), IDLE),
        ("head_tilt", (30,), {"head_tilt": 30.0}),
        ("head_tilt", (-15.5,), {"head_tilt": -15.5}),
        ("head_tilt", (80,), {"head_tilt": 50.0}),  # clamped to the protocol's range
        ("head_tilt", (-60,), {"head_tilt": -40.0}),
        ("sitz", (), {"legs_front": False, "legs_back": True}),
        ("platz", (), {"legs_front": True, "legs_back": True}),
        ("auf", (), LEGS),
        ("vorderbeine_runter", (), {"legs_front": True, "legs_back": False}),
        ("brav", (), {"brav": True, "signal_found": False}),
        ("signal_found", (), {"brav": False, "signal_found": True}),
    ],
)
def test_commands_send_the_complete_state_at_once(
    serial_pair, method, arguments, expected
):
    master, _, uart = serial_pair
    with uart:
        assert getattr(uart, method)(*arguments) is None
        sent = first_command(master)
        assert {name: sent[name] for name in expected} == expected
        assert sent["seq"] == 1


@pytest.mark.parametrize(
    ("method", "arguments"),
    [
        ("rotate", (float("nan"),)),
        ("rotate", (float("inf"),)),
        ("rotate", ("180",)),
        ("rotate", (True,)),
        ("head_tilt", (float("nan"),)),
        ("head_tilt", (float("inf"),)),
        ("head_tilt", (float("-inf"),)),
        ("head_tilt", ("30",)),
        ("head_tilt", (True,)),
        ("drive", (float("nan"),)),
        ("drive", (float("inf"),)),
        ("drive", (float("-inf"),)),
        ("drive", (0.5, float("inf"))),
        ("drive", (0.5, "right")),
        ("drive", (False,)),
        ("drive", (0.5, True)),
    ],
)
def test_invalid_movement_commands_send_nothing(serial_pair, method, arguments):
    master, _, uart = serial_pair
    with uart:
        with pytest.raises(ValueError):
            getattr(uart, method)(*arguments)
        assert not select.select([master], [], [], 0)[0]


def test_state_is_resent_every_50_ms_and_drive_expires(serial_pair):
    master, _, uart = serial_pair
    with uart, MasterDrain(master) as drain:
        uart.sitz()
        uart.drive(22.5)
        time.sleep(0.8)
        sent = frames(drain.data())
    # 0.8 s at 20 Hz plus the two immediate frames.
    assert 15 <= len(sent) <= 20
    assert [frame["seq"] for frame in sent] == list(range(1, len(sent) + 1))
    assert all(frame["legs_back"] for frame in sent[1:])
    driving = [frame["speed_left"] > 0 for frame in sent[1:]]
    # Drive lasts 0.5 s unless renewed, then the wheels stop.
    assert 9 <= driving.count(True) <= 11
    assert driving == sorted(driving, reverse=True)


def test_brav_bit_stays_set_for_a_few_frames_only(serial_pair):
    master, _, uart = serial_pair
    with uart, MasterDrain(master) as drain:
        uart.brav()
        time.sleep(0.4)
        sent = frames(drain.data())
    assert [frame["brav"] for frame in sent[:6]] == [True] * 4 + [False] * 2


def test_rotate_turns_the_wheels_until_the_encoders_report_the_heading(serial_pair):
    master, _, uart = serial_pair
    quarter = math.pi / 2 * TRACK_WIDTH * 1000  # mm the left wheel leads for 90 degrees

    def telemetry(lead_mm):
        return encode_telemetry(
            {
                "dist_left_mm": round(lead_mm / 2),
                "dist_right_mm": round(-lead_mm / 2),
                "ultrasonic_mm": None,
                "ack_seq": 0,
                "search_button": False,
            }
        )

    with uart, MasterDrain(master) as drain:
        with pytest.raises(RuntimeError, match="No telemetry"):
            uart.rotate(90)
        telemetries = uart.subscribe("telemetry")
        uart.start_receiving()
        os.write(master, telemetry(0))
        telemetries.get(timeout=1)
        uart.rotate(90)
        assert uart.turning
        time.sleep(0.12)
        turning = frames(drain.data())[-1]
        # Clockwise: left wheel forwards, right wheel backwards, at 90 degrees/s.
        assert turning["speed_left"] == pytest.approx(-turning["speed_right"])
        assert turning["speed_left"] == pytest.approx(
            rpm(TURN_RATE * TRACK_WIDTH / 2), abs=0.1
        )
        os.write(master, telemetry(quarter * 0.9))
        telemetries.get(timeout=1)
        time.sleep(0.12)
        slower = frames(drain.data())[-1]
        assert 0 < slower["speed_left"] < turning["speed_left"]
        os.write(master, telemetry(quarter))
        telemetries.get(timeout=1)
        time.sleep(0.12)
        done = frames(drain.data())[-1]
        assert done["speed_left"] == done["speed_right"] == 0
        assert not uart.turning


def test_rotate_180_keeps_its_direction(serial_pair):
    master, _, uart = serial_pair
    half = math.pi * TRACK_WIDTH * 1000  # mm the left wheel leads for 180 degrees

    def telemetry(lead_mm):
        return encode_telemetry(
            {
                "dist_left_mm": round(lead_mm / 2),
                "dist_right_mm": round(-lead_mm / 2),
                "ultrasonic_mm": None,
                "ack_seq": 0,
                "search_button": False,
            }
        )

    with uart, MasterDrain(master) as drain:
        telemetries = uart.subscribe("telemetry")
        uart.start_receiving()
        os.write(master, telemetry(0))
        telemetries.get(timeout=1)
        uart.rotate(180)
        # Halfway and past the wrap at 180 degrees: still clockwise, not back.
        for lead in (half * 0.5, half * 0.95):
            os.write(master, telemetry(lead))
            telemetries.get(timeout=1)
            time.sleep(0.12)
            assert frames(drain.data())[-1]["speed_left"] > 0


def test_turn_stops_only_without_progress(serial_pair):
    master, _, uart = serial_pair
    now = [100.0]
    clock = patch("dog_core.uart.time.monotonic", lambda: now[0])
    with uart, MasterDrain(master), clock:
        uart._heading = 0.0
        uart.rotate(180)
        # Slow but steady: far longer than the stall timeout in total.
        for heading in range(0, 60, 2):
            now[0] += 1.0
            uart._steer_turn(float(heading))
            assert uart.turning
        now[0] += TURN_STALL_TIMEOUT + 0.1
        uart._steer_turn(58.3)  # less than TURN_PROGRESS further
        assert not uart.turning


@pytest.mark.parametrize(
    ("method", "arguments"),
    [
        ("rotate", (180,)),
        ("drive", (0.5,)),
        ("stop", ()),
        ("head_tilt", (30,)),
        ("sitz", ()),
        ("platz", ()),
        ("auf", ()),
        ("vorderbeine_runter", ()),
        ("brav", ()),
        ("signal_found", ()),
    ],
)
def test_movement_commands_require_open_port(method, arguments):
    with pytest.raises(RuntimeError, match="closed"):
        getattr(Uart(), method)(*arguments)


def test_movement_command_propagates_write_failure(serial_pair):
    _, _, uart = serial_pair
    with (
        uart,
        patch.object(uart, "_write", side_effect=TimeoutError("buffer full")),
        pytest.raises(TimeoutError, match="buffer full"),
    ):
        uart.stop()


def test_protocol_can_be_replaced_without_changing_movement_calls(serial_pair):
    class TextProtocol:
        def encode_command(self, command):
            return f"{command['speed_left']:.1f} {command['legs_back']:d};".encode()

    master, slave, _ = serial_pair
    with (
        Uart(os.ttyname(slave), protocol=TextProtocol()) as uart,
        MasterDrain(master) as drain,
    ):
        uart.sitz()
        uart.drive(22.5)
        time.sleep(0.03)
        # The transport adds no framing of its own.
        assert drain.data() == b"0.0 1;53.7 1;"


def posture_events(sent: list[dict]) -> list[str]:
    """Postures as they change and each start of «Brav», in order."""
    names = {front_back: name for name, front_back in POSTURES.items()}
    events, legs, brav = [], None, False
    for frame in sent:
        current = (frame["legs_front"], frame["legs_back"])
        if current != legs:
            events.append(names[current])
            legs = current
        if frame["brav"] and not brav:
            events.append("brav")
        brav = frame["brav"]
    return events


@pytest.mark.parametrize(
    ("state", "expected", "continuation"),
    [
        (sitz, ["sitz"], "recognition"),
        (platz, ["platz"], "recognition"),
        (perform_auf, ["auf"], "idle"),
        (perform_brav, ["vorderbeine_runter", "brav", "auf"], "idle"),
        (auf_before_such, ["auf"], "searching"),
        (auf_before_hier, ["auf"], "hier"),
        (
            auf_before_brav,
            ["auf", "vorderbeine_runter", "brav", "auf"],
            "idle",
        ),
        (found, ["sitz", "brav", "auf"], "return"),
    ],
)
def test_states_send_commands_before_continuing(
    serial_pair, monkeypatch, state, expected, continuation
):
    monkeypatch.setattr(found, "SIGNAL_SECONDS", 0.0)
    monkeypatch.setattr(perform_brav, "BRAV_SECONDS", 0.0)
    master, _, uart = serial_pair
    machine = SimpleNamespace(
        shared=SimpleNamespace(uart=uart, logger=Mock()),
        command_recognition=Mock(),
        go_to_standing_idle=Mock(),
        go_to_searching=Mock(),
        return_back=Mock(),
    )
    machine.go_to_perform_brav = lambda: perform_brav.enter(machine)
    machine.go_to_perform_hier = Mock()

    drain = MasterDrain(master)

    def commands_received(*args):
        deadline = time.monotonic() + 1
        while posture_events(frames(drain.data())) != expected:
            assert time.monotonic() < deadline, posture_events(frames(drain.data()))
            time.sleep(0.005)

    callback = {
        "recognition": machine.command_recognition.start,
        "idle": machine.go_to_standing_idle,
        "searching": machine.go_to_searching,
        "hier": machine.go_to_perform_hier,
        "return": machine.return_back,
    }[continuation]
    callback.side_effect = commands_received
    with uart, drain:
        state.enter(machine)
    callback.assert_called_once()
