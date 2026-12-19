"""A virtual serial port: the simulator's end of the Pi 4 <-> Pico UART cable.

The simulator opens a pseudo-terminal (pty) and keeps the "master" end. The core opens
the other end exactly like the real serial port, e.g. ``Uart(port="/tmp/pren-uart-pi")``.
Both directions carry the binary frames of `dog_sim_host.uart_frames`.
"""

import logging
import os
import termios
import tty
from pathlib import Path

from dog_sim_host.uart_frames import (
    TYPE_COMMAND,
    Command,
    decode_command,
    extract_frame,
)

log = logging.getLogger(__name__)

DEFAULT_LINK = Path("/tmp/pren-uart-pi")


class PtyLink:
    """One end of a virtual serial cable.

    Args:
        link: A symlink to the port is created here so the core has a fixed path.
            ``None`` skips the symlink (tests use `port` directly).
    """

    def __init__(self, link: Path | None = DEFAULT_LINK) -> None:
        self._master, self._slave = os.openpty()
        # Raw mode: no echo, so what we write is never read back as a command.
        tty.setraw(self._slave)
        os.set_blocking(self._master, False)
        #: Device path of the core's end, e.g. /dev/ttys004.
        self.port = os.ttyname(self._slave)
        self.link = link
        if link is not None:
            link.unlink(missing_ok=True)
            link.symlink_to(self.port)
        self._buffer = bytearray()
        self._unsent = bytearray()  # rest of a frame the pty only took part of

    def read_commands(self) -> list[Command]:
        """Every complete command frame received since the last call. Never blocks.

        Bytes that are not part of a valid frame (bad CRC, unknown type) are skipped.
        """
        try:
            while chunk := os.read(self._master, 4096):
                self._buffer += chunk
        except BlockingIOError:
            pass
        commands = []
        while (found := extract_frame(self._buffer)) is not None:
            frame_type, payload = found
            if frame_type == TYPE_COMMAND:
                commands.append(decode_command(payload))
            else:
                log.warning("Dropping UART frame of type 0x%02X", frame_type)
        return commands

    def send(self, frame: bytes) -> None:
        """Write one frame, always whole frames on the wire.

        When nobody reads the port the pty buffer fills up. Then the stale frames are
        thrown away, so a core that connects later starts at a frame boundary.
        """
        self._unsent += frame
        try:
            written = os.write(self._master, self._unsent)
            del self._unsent[:written]
        except BlockingIOError:
            termios.tcflush(self._slave, termios.TCIFLUSH)
            self._unsent.clear()

    def close(self) -> None:
        """Close both ends and remove the symlink."""
        os.close(self._master)
        os.close(self._slave)
        if self.link is not None:
            self.link.unlink(missing_ok=True)
