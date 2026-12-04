from __future__ import annotations

import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from dog_core.machine import PrenMachine

BRAV_SECONDS = 3.0


def enter(machine: PrenMachine) -> None:
    machine.shared.logger.info("Currently in state: perform_brav")
    # Brav: lower the front legs and wag, then stand up again.
    machine.shared.uart.vorderbeine_runter()
    machine.shared.uart.brav()
    time.sleep(BRAV_SECONDS)
    machine.shared.uart.auf()
    machine.go_to_standing_idle()


def exit(machine: PrenMachine) -> None:
    pass
