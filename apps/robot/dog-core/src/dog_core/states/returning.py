from __future__ import annotations

import math
import time
from typing import TYPE_CHECKING

from dog_core.uart import DRIVE_SPEED, TURN_PROGRESS

if TYPE_CHECKING:
    from dog_core.machine import PrenMachine

POSITION_TOLERANCE = 0.01  # metres
HEADING_TOLERANCE = 1.0  # degrees
TURN_THRESHOLD = 30.0  # turn in place above this heading error
# A turn may take as long as it needs while it keeps getting closer to its target.
# Must stay below uart.TURN_STALL_TIMEOUT, so that the state fails before the UART gives up.
TURN_STALL_TIMEOUT = 2.0  # seconds without TURN_PROGRESS
PROGRESS_TIMEOUT = 8.0  # seconds without approaching home
MAX_SPEED = DRIVE_SPEED
MIN_SPEED = 7.5  # cm/s
CONTROL_INTERVAL = 0.10
# Reverse this far from the bone before turning home. In the simulator the turn cleared a
# bone pushed by the search after 0.27 m in every orientation; 0.30 m leaves some margin.
BACKUP_DISTANCE = 0.30  # metres


# The two inner cones stand on the 1.5 m interaction circle behind the start (the search
# sector lies behind the dog). The search starts, and the return passes, a point on the
# centre line in front of them, inside the circle: from there the camera still sees both
# cones and the sector between them, and the dog is clear of the cones.
SEARCH_POINT_DISTANCE = 0.75  # metres behind home, 0.75 m in front of the cones
# On return, first reach the centre line this far behind the gap, so the dog drives
# straight through it instead of passing a cone at an angle.
GAP_APPROACH_DISTANCE = 2.0  # metres behind home
# Closer to home than this (behind it), the dog is already in the gap: drive straight home.
GAP_SKIP_DISTANCE = 1.7  # metres behind home
WAYPOINT_TOLERANCE = 0.05  # metres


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
        for waypoint in gap_waypoints(home, path.pose):
            machine.shared.logger.info(
                "Driving to x=%.2f, y=%.2f to pass between the cones", *waypoint
            )
            drive_to(machine, path, waypoint, tolerance=WAYPOINT_TOLERANCE)
        # Straight line home, then restore the startup heading.
        drive_to(machine, path, (home.x, home.y), heading=home.heading)
        reached_home = True
        pose = path.pose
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


def gap_point(home, distance: float) -> tuple[float, float]:
    """The point on the centre line this far behind home."""
    heading = math.radians(home.heading)
    return (
        home.x - distance * math.cos(heading),
        home.y - distance * math.sin(heading),
    )


def gap_waypoints(home, pose) -> list[tuple[float, float]]:
    """Waypoints that lead from the search sector straight through the cone gap."""
    heading = math.radians(home.heading)
    behind = -(
        (pose.x - home.x) * math.cos(heading) + (pose.y - home.y) * math.sin(heading)
    )
    if behind <= GAP_SKIP_DISTANCE:
        return []
    waypoints = [gap_point(home, SEARCH_POINT_DISTANCE)]
    if behind > GAP_APPROACH_DISTANCE:
        waypoints.insert(0, gap_point(home, GAP_APPROACH_DISTANCE))
    return waypoints


def drive_to(
    machine: PrenMachine,
    path,
    target: tuple[float, float],
    *,
    heading: float | None = None,
    tolerance: float = POSITION_TOLERANCE,
) -> None:
    """Turn towards target, drive there in a straight line, then turn to heading."""
    target_x, target_y = target
    best_distance = math.inf
    last_progress = time.monotonic()
    turn_target = None
    turn_remaining = math.inf  # smallest angle to the turn's target so far
    turn_progress = 0.0  # when turn_remaining last shrank

    while True:
        machine.shared.uart.require_odometry()
        pose = path.pose
        now = time.monotonic()
        distance = math.hypot(target_x - pose.x, target_y - pose.y)
        arrived = distance <= tolerance

        if arrived:
            if heading is None:
                return
            desired_heading = heading
        else:
            if distance < best_distance - 0.005:
                best_distance = distance
                last_progress = now
            if turn_target is None and now - last_progress >= PROGRESS_TIMEOUT:
                raise TimeoutError("No progress towards the target")
            desired_heading = math.degrees(
                math.atan2(target_y - pose.y, target_x - pose.x)
            )
        heading_error = (desired_heading - pose.heading + 180) % 360 - 180
        if arrived and abs(heading_error) <= HEADING_TOLERANCE:
            return

        if turn_target is not None:
            remaining = abs((turn_target - pose.heading + 180) % 360 - 180)
            if remaining <= turn_remaining - TURN_PROGRESS:
                turn_remaining = remaining
                turn_progress = now
            if not machine.shared.uart.turning:  # the UART stops at the target
                turn_target = None
                last_progress = now
            elif now - turn_progress >= TURN_STALL_TIMEOUT:
                raise TimeoutError("Turn stalled before its target heading")
            else:
                time.sleep(CONTROL_INTERVAL)
                continue

        if arrived or abs(heading_error) > TURN_THRESHOLD:
            machine.shared.logger.info("Turning %.1f degrees", heading_error)
            machine.shared.uart.rotate(heading_error)
            turn_target = desired_heading
            turn_remaining = abs(heading_error)
            turn_progress = now
        else:
            speed = max(MIN_SPEED, min(MAX_SPEED, distance * 200))  # m -> cm/s
            angle = max(-TURN_THRESHOLD, min(TURN_THRESHOLD, heading_error))
            machine.shared.uart.drive(speed, angle)
        time.sleep(CONTROL_INTERVAL)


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
