"""Exercise the real POSIX transport through a pseudo-terminal, without GPIO."""

import json
import os
import select
import struct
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
from dog_core.uart import Uart
from dog_core.uart_protocol import COMMAND_FIELDS


def command(**fields):
    """A complete command object of report 7.6: unset fields are null."""
    return {name: fields.get(name) for name in COMMAND_FIELDS}


class MasterDrain:
    """Read the pty master in the background so writes never block.

    The macOS pty buffer is smaller than a few complete 7.6 command objects.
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

    def lines(self, count, timeout=1.0):
        deadline = time.monotonic() + timeout
        while True:
            with self._lock:
                data = bytes(self._data)
            if data.count(b"\n") >= count or time.monotonic() > deadline:
                return data.splitlines()
            time.sleep(0.005)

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


@pytest.mark.parametrize(
    ("method", "arguments", "expected"),
    [
        ("rotate", (180,), command(rotate=3.141593)),
        ("rotate", (-90.5,), command(rotate=-1.579523)),
        ("rotate", (720,), command(rotate=12.566371)),
        ("drive", (50, 15), command(drive={"speed": 50, "angle": 0.261799})),
        ("drive", (-100,), command(drive={"speed": -100, "angle": 0.0})),
        ("drive", (7.5, -30), command(drive={"speed": 7.5, "angle": -0.523599})),
        ("drive", (22.5, 0), command(drive={"speed": 22.5, "angle": 0.0})),
        ("drive", (0,), command(drive={"speed": 0, "angle": 0.0})),
        ("stop", (), command(stop=True)),
        ("head_tilt", (30,), command(head_tilt=0.523599)),
        ("head_tilt", (0,), command(head_tilt=0.0)),
        ("head_tilt", (-15.5,), command(head_tilt=-0.270526)),
        ("sitz", (), command(sitz=True)),
        ("platz", (), command(platz=True)),
        ("auf", (), command(auf=True)),
        ("vorderbeine_runter", (), command(vorderbeine_runter=True)),
        ("brav", (), command(brav=True)),
        ("signal_found", (), command(signal_found=True)),
    ],
)
def test_movement_commands_are_newline_delimited_json(
    serial_pair, method, arguments, expected
):
    master, _, uart = serial_pair
    with uart:
        assert getattr(uart, method)(*arguments) is None
        assert select.select([master], [], [], 1)[0]
        message = os.read(master, 1024)
        assert message.endswith(b"\n")
        assert message.count(b"\n") == 1
        assert json.loads(message.decode("ascii")) == expected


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


def test_multiple_commands_preserve_message_boundaries(serial_pair):
    master, _, uart = serial_pair
    with uart, MasterDrain(master) as drain:
        uart.rotate(180)
        uart.drive(50)
        uart.stop()
        messages = drain.lines(3)
        assert [json.loads(message) for message in messages] == [
            command(rotate=3.141593),
            command(drive={"speed": 50, "angle": 0.0}),
            command(stop=True),
        ]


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


def test_protocol_can_be_replaced_with_binary_without_changing_movement_calls(
    serial_pair,
):
    class BinaryProtocol:
        def encode_rotate(self, degrees: float) -> bytes:
            return struct.pack("<Bf", 0x01, degrees)

        def encode_drive(self, speed: float, angle: float) -> bytes:
            return struct.pack("<Bff", 0x02, speed, angle)

        def encode_stop(self) -> bytes:
            return b"\x03"

        def encode_head_tilt(self, deg: float) -> bytes:
            return struct.pack("<Bf", 0x09, deg)

        def encode_sitz(self) -> bytes:
            return b"\x04"

        def encode_platz(self) -> bytes:
            return b"\x05"

        def encode_auf(self) -> bytes:
            return b"\x06"

        def encode_brav(self) -> bytes:
            return b"\x07"

        def encode_signal_found(self) -> bytes:
            return b"\x08"

    master, slave, _ = serial_pair
    with Uart(os.ttyname(slave), protocol=BinaryProtocol()) as uart:
        uart.rotate(180)
        uart.drive(2.5, -15)
        uart.stop()
        uart.sitz()
        uart.platz()
        uart.auf()
        uart.brav()
        uart.signal_found()
        uart.head_tilt(30)
        assert select.select([master], [], [], 1)[0]
        # No JSON or newline may be added by the UART transport.
        assert os.read(master, 1024) == (
            b"\x01"
            + struct.pack("<f", 180)
            + b"\x02"
            + struct.pack("<ff", 2.5, -15)
            + b"\x03"
            + b"\x04\x05\x06\x07\x08\x09"
            + struct.pack("<f", 30)
        )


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
        messages = drain.lines(len(expected))
        assert [json.loads(message) for message in messages] == [
            command(**{name: True}) for name in expected
        ]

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
