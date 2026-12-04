from __future__ import annotations

import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from dog_core.machine import PrenMachine

SIGNAL_SECONDS = 5.0


def enter(machine: PrenMachine) -> None:
    machine.shared.logger.info("Currently in state: found")
    # Found signal: sit and wag at the same time.
    machine.shared.uart.sitz()
    machine.shared.uart.brav()
    time.sleep(SIGNAL_SECONDS)
    machine.shared.uart.auf()
    machine.return_back()


def exit(machine: PrenMachine) -> None:
    pass
