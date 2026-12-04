from __future__ import annotations

import math
import time
from typing import TYPE_CHECKING

from dog_core.uart import DRIVE_SPEED

if TYPE_CHECKING:
    from dog_core.machine import PrenMachine

POSITION_TOLERANCE = 0.03  # metres
HEADING_TOLERANCE = 5.0  # degrees
TURN_THRESHOLD = 30.0  # turn in place above this heading error
TURN_TIMEOUT = 5.0  # seconds
PROGRESS_TIMEOUT = 8.0  # seconds without approaching home
MAX_SPEED = DRIVE_SPEED
MIN_SPEED = 0.075
CONTROL_INTERVAL = 0.10
# Reverse this far from the bone before turning home. In the simulator the turn cleared a
# bone pushed by the search after 0.27 m in every orientation; 0.30 m leaves some margin.
BACKUP_DISTANCE = 0.30  # metres


def enter(machine: PrenMachine) -> None:
    machine.shared.logger.info("Currently in state: returning")
    reached_home = False
    try:
        machine.shared.uart.stop()
        path = machine.shared.odometry
        if path is None or not path.initialized:
            machine.shared.logger.error(
                "Cannot return home without initialized odometry"
            )
            return

        home = path.home
        pose = path.pose
        if math.hypot(home.x - pose.x, home.y - pose.y) > POSITION_TOLERANCE:
            back_up(machine, path)
        best_distance = math.inf
        last_progress = time.monotonic()
        turn_target = None
        turn_started = 0.0

        # Straight line home, then restore the startup heading.
        while True:
            machine.shared.uart.require_odometry()
            pose = path.pose
            now = time.monotonic()
            distance = math.hypot(home.x - pose.x, home.y - pose.y)
            at_home = distance <= POSITION_TOLERANCE

            if at_home:
                desired_heading = home.heading
            else:
                if distance < best_distance - 0.005:
                    best_distance = distance
                    last_progress = now
                if now - last_progress >= PROGRESS_TIMEOUT:
                    raise TimeoutError("No progress towards home")
                desired_heading = math.degrees(
                    math.atan2(home.y - pose.y, home.x - pose.x)
                )
            heading_error = (desired_heading - pose.heading + 180) % 360 - 180
            if at_home and abs(heading_error) <= HEADING_TOLERANCE:
                reached_home = True
                break

            if turn_target is not None:
                remaining = (turn_target - pose.heading + 180) % 360 - 180
                if abs(remaining) <= HEADING_TOLERANCE:
                    machine.shared.uart.stop()
                    turn_target = None
                    last_progress = now
                elif now - turn_started >= TURN_TIMEOUT:
                    raise TimeoutError("Return turn did not reach its target heading")
                else:
                    time.sleep(CONTROL_INTERVAL)
                    continue

            if at_home or abs(heading_error) > TURN_THRESHOLD:
                machine.shared.logger.info(
                    "Turning %.1f degrees for return", heading_error
                )
                machine.shared.uart.rotate(heading_error)
                turn_target = desired_heading
                turn_started = now
            else:
                speed = max(MIN_SPEED, min(MAX_SPEED, distance * 2))
                angle = max(-TURN_THRESHOLD, min(TURN_THRESHOLD, heading_error))
                machine.shared.uart.drive(speed, angle)
            time.sleep(CONTROL_INTERVAL)
    except Exception:
        machine.shared.logger.exception("Return to home failed")
    finally:
        machine.shared.uart.stop()

    if reached_home:
        machine.shared.logger.info(
            "Returned home: x=%.3f, y=%.3f, heading=%.1f",
            pose.x,
            pose.y,
            pose.heading,
        )
        machine.returned()


def back_up(machine: PrenMachine, path) -> None:
    """Reverse straight away from the bone so the return turn clears it."""
    machine.shared.logger.info("Backing up %.2f m before returning", BACKUP_DISTANCE)
    start = path.pose
    started = time.monotonic()
    while math.hypot(path.pose.x - start.x, path.pose.y - start.y) < BACKUP_DISTANCE:
        if time.monotonic() - started >= PROGRESS_TIMEOUT:
            raise TimeoutError("Backing up did not cover its distance")
        machine.shared.uart.require_odometry()
        machine.shared.uart.drive(-DRIVE_SPEED, 0.0)
        time.sleep(CONTROL_INTERVAL)
    machine.shared.uart.stop()


def exit(machine: PrenMachine) -> None:
    machine.shared.uart.stop()
