from __future__ import annotations

import math
import time
from queue import Empty, Queue
from typing import TYPE_CHECKING

from dog_core.states import returning
from dog_core.uart import DRIVE_SPEED

if TYPE_CHECKING:
    from dog_core.machine import PrenMachine

TURN_WAIT_SECONDS = 5.0  # longest wait for the 180 degree turn
CLOSE_FRAME_FRACTION = 0.75
CLOSE_BOTTOM_FRACTION = 0.88
CLOSE_CENTER_TOLERANCE = 0.15
# The loop runs as fast as the detector, which differs between the Pi and a laptop, so
# waiting times are in seconds, never in frames.
# Keep the last drive command through brief detection dropouts.
LOST_BONE_STOP_SECONDS = 0.7
# A close bone drops below the snout camera: creep straight on for at most this long,
# so the sonar can reach it, before searching for it again.
CLOSE_BLIND_SECONDS = 3.5

# Head tilt tracking (positive degrees tilt the head down).
HEAD_TILT_MIN_DEG = -20.0
HEAD_TILT_MAX_DEG = 45.0
HEAD_TILT_DEADZONE = 0.10
HEAD_TILT_GAIN_DEG = 18.0
HEAD_TILT_MAX_STEP_DEG = 6.0
CLOSE_TILT_DEG = 32.0

# Active recovery after the bone has been lost past LOST_BONE_STOP_SECONDS.
RECOVERY_TIMEOUT_SECONDS = 15.0
RECOVERY_BACKUP_SECONDS = 1.2
RECOVERY_TURN_DEG = 20.0
RECOVERY_TURN_WAIT_SECONDS = 1.0
RECOVERY_CREEP_SECONDS = 1.8
RECOVERY_REVERSE_SPEED = -7.5  # cm/s
RECOVERY_CREEP_SPEED = 7.5  # cm/s

# Steering follows the bone box through a low-pass filter, so detection noise does not
# make the dog zigzag: after this time the angle has moved 63 % towards the new target.
STEER_TIME_CONSTANT_SECONDS = 0.23
# A slow frame (the first detection loads the model) must not jump to the full angle.
STEER_MAX_STEP_SECONDS = 0.3

# Arrival by the ultrasonic sensor in the chest, about 13 cm up and tilted SONAR_TILT_DEG
# down: on a bare floor it reads about 185 mm (the floor about 13 cm ahead), on the 38 to
# 44 mm high bone 120 to 135 mm. The camera alone misses arrival: pushing the bone keeps
# it in frame. Once the camera has the bone (now, a few frames ago, or it was already
# close) and the sonar reads SONAR_TRIGGER_MM or less, drive straight on (measured by
# odometry) FINAL_APPROACH_M, so the front wheels or motors touch the bone, then found.
# Not further: pushing the bone off-centre turns the dog without the encoders noticing,
# which spoils the way home. The sonar sits ahead of the wheels, as before at the
# front near the floor, where contact came 30 mm (bone across) to 140 mm (bone
# lengthwise, between the wheels) after the trigger.
SONAR_TILT_DEG = 45
SONAR_TRIGGER_MM = 160
SONAR_MAX_AGE_SECONDS = 0.5
FINAL_APPROACH_M = 0.15  # m driven on after the sonar trigger
FINAL_APPROACH_SPEED = 7.5  # cm/s
FINAL_APPROACH_TIMEOUT_SECONDS = 5.0


def _drain(inbox: Queue) -> dict | None:
    """Return the newest message in the inbox, or None if it is empty."""
    latest = None
    while True:
        try:
            latest = inbox.get_nowait()
        except Empty:
            return latest


def _odometry_distance(message: dict) -> float:
    return (float(message["left_distance_m"]) + float(message["right_distance_m"])) / 2


def _final_approach(machine: PrenMachine, odometry: Queue, target_m: float) -> None:
    """Drive target_m straight on, measured by odometry, then stop."""
    uart, log = machine.shared.uart, machine.shared.logger
    start = _drain(odometry)
    started = time.monotonic()
    driven = 0.0
    while time.monotonic() - started < FINAL_APPROACH_TIMEOUT_SECONDS:
        # Renew every cycle: the Pico stops after its drive timeout.
        uart.drive(FINAL_APPROACH_SPEED, 0.0)
        time.sleep(0.05)
        latest = _drain(odometry)
        if latest is None:
            continue
        if start is None:
            start = latest
            continue
        driven = _odometry_distance(latest) - _odometry_distance(start)
        if driven >= target_m:
            break
    else:
        log.warning("Final approach timed out after %.2f m of %.2f m", driven, target_m)
    uart.stop()
    log.info("Final approach done (%.3f m)", driven)


def _update_head_tilt(current_deg: float, center_y: float) -> float | None:
    """Return a new head tilt angle to keep the bone centered, or None if within deadzone."""
    error_y = center_y - 0.5
    if abs(error_y) <= HEAD_TILT_DEADZONE:
        return None
    delta = max(
        -HEAD_TILT_MAX_STEP_DEG,
        min(HEAD_TILT_MAX_STEP_DEG, error_y * HEAD_TILT_GAIN_DEG),
    )
    new_tilt = max(
        HEAD_TILT_MIN_DEG,
        min(HEAD_TILT_MAX_DEG, current_deg + delta),
    )
    if abs(new_tilt - current_deg) < 0.5:
        return None
    return round(new_tilt, 1)


def _build_recovery_plan(
    last_error: float, last_center_y: float, head_tilt_deg: float
) -> list[tuple[str, float, float]]:
    """Build a repeating sequence of (action, value, seconds) to reacquire the bone."""
    direction = 1.0 if last_error >= 0 else -1.0
    plan: list[tuple[str, float, float]] = []
    if head_tilt_deg > 10.0 or last_center_y >= 0.60:
        plan.append(("backup", RECOVERY_REVERSE_SPEED, RECOVERY_BACKUP_SECONDS))
    # First turn toward the side where the bone was last seen, then sweep the opposite side.
    plan.append(("rotate", direction * RECOVERY_TURN_DEG, RECOVERY_TURN_WAIT_SECONDS))
    plan.append(
        ("rotate", -2.0 * direction * RECOVERY_TURN_DEG, RECOVERY_TURN_WAIT_SECONDS)
    )
    plan.append(("rotate", direction * RECOVERY_TURN_DEG, RECOVERY_TURN_WAIT_SECONDS))
    plan.append(("creep", RECOVERY_CREEP_SPEED, RECOVERY_CREEP_SECONDS))
    return plan


def enter(machine: PrenMachine) -> None:
    machine.shared.logger.info("Currently in state: searching (such)")
    creep_started = None
    bone_seen = False
    previous_center_y = None
    downward_movements = 0
    bone_close = False
    bone_at = 0.0  # when the bone was last seen
    bone_missing = False
    head_tilt_deg = 0.0
    last_error = 0.0
    last_center_y = 0.5
    recovery_started: float | None = None
    recovery_plan: list[tuple[str, float, float]] = []
    recovery_index = 0
    recovery_phase_started: float | None = None
    steer_deg = 0.0
    sonar_mm: int | None = None
    sonar_at = 0.0
    # Two inboxes for the same telemetry (report 7.6): one read for the ultrasonic
    # distance every frame, one for the encoders during the final approach.
    sonar = machine.shared.uart.subscribe("telemetry")
    odometry = machine.shared.uart.subscribe("telemetry")

    try:
        machine.shared.uart.head_tilt(0.0)
        path = getattr(machine.shared, "odometry", None)
        if path is not None and path.initialized:
            # Turn 180 degrees and drive to the search point in front of the two inner
            # cones, on the centre line, so the camera sees them and the sector between.
            home = path.home
            gap = returning.gap_point(home, returning.SEARCH_POINT_DISTANCE)
            machine.shared.logger.info(
                "Turning 180 degrees and driving to the search point at x=%.2f, y=%.2f",
                *gap,
            )
            returning.drive_to(
                machine,
                path,
                gap,
                heading=(home.heading + 360) % 360 - 180,
                tolerance=returning.WAYPOINT_TOLERANCE,
            )
        else:
            machine.shared.logger.warning(
                "No odometry; turning 180 degrees and searching from the start"
            )
            machine.shared.uart.rotate(180)
            deadline = time.monotonic() + TURN_WAIT_SECONDS
            while machine.shared.uart.turning and time.monotonic() < deadline:
                time.sleep(0.05)
        machine.shared.uart.stop()
        frame_at = time.monotonic()

        while True:
            if creep_started is not None and time.monotonic() - creep_started >= 8:
                machine.shared.logger.info("No bone found after 8 seconds; stopping")
                return

            success, frame = machine.shared.camera.read()
            if not success or frame is None:
                machine.shared.logger.error("Could not read camera frame")
                return

            result = machine.shared.object_model.get_objects(frame)
            boxes = result.boxes.xyxy.tolist() if result.boxes is not None else []
            confidences = result.boxes.conf.tolist() if result.boxes is not None else []
            for box, confidence in zip(boxes, confidences):
                machine.shared.logger.info(
                    "Bone bounding box: x1=%.1f, y1=%.1f, x2=%.1f, y2=%.1f, confidence=%.3f",
                    *box,
                    confidence,
                )

            if creep_started is not None and time.monotonic() - creep_started >= 8:
                machine.shared.logger.info("No bone found after 8 seconds; stopping")
                return

            now = time.monotonic()
            frame_seconds, frame_at = now - frame_at, now
            missing_seconds = 0.0 if boxes else now - bone_at

            measurement = _drain(sonar)
            if measurement is not None:
                sonar_cm = measurement.get("ultrasonic_cm")
                sonar_mm = None if sonar_cm is None else round(sonar_cm * 10)
                sonar_at = time.monotonic()
            sonar_fresh = time.monotonic() - sonar_at <= SONAR_MAX_AGE_SECONDS
            bone_recent = bool(boxes) or (
                bone_seen and (bone_close or missing_seconds < LOST_BONE_STOP_SECONDS)
            )
            if (
                bone_recent
                and sonar_fresh
                and sonar_mm is not None
                and sonar_mm <= SONAR_TRIGGER_MM
            ):
                target_m = FINAL_APPROACH_M
                machine.shared.logger.info(
                    "Sonar sees the bone at %d mm; driving %.0f mm on to touch it",
                    sonar_mm,
                    target_m * 1000,
                )
                _final_approach(machine, odometry, target_m)
                break

            if not boxes:
                if bone_seen:
                    bone_missing = True
                    if bone_close:
                        if missing_seconds <= CLOSE_BLIND_SECONDS:
                            # Renew every frame: the Pico stops after its drive timeout.
                            machine.shared.uart.drive(FINAL_APPROACH_SPEED, 0.0)
                        else:
                            machine.shared.uart.stop()
                            machine.shared.logger.info(
                                "Sonar did not reach the close bone; searching again"
                            )
                            bone_close = False
                    if not bone_close and missing_seconds >= LOST_BONE_STOP_SECONDS:
                        if recovery_started is None:
                            machine.shared.uart.stop()
                            machine.shared.logger.info(
                                "Bone missing for %.1f seconds; stopping",
                                missing_seconds,
                            )
                            recovery_started = now
                            recovery_plan = _build_recovery_plan(
                                last_error, last_center_y, head_tilt_deg
                            )
                            recovery_index = 0
                            recovery_phase_started = None
                            machine.shared.logger.info(
                                "Starting bone recovery (last_error=%.2f, last_center_y=%.2f, head_tilt=%.1f)",
                                last_error,
                                last_center_y,
                                head_tilt_deg,
                            )
                        elif now - recovery_started >= RECOVERY_TIMEOUT_SECONDS:
                            machine.shared.logger.info(
                                "Bone not reacquired after %.1f seconds of recovery; stopping",
                                RECOVERY_TIMEOUT_SECONDS,
                            )
                            return

                        action, value, duration = recovery_plan[recovery_index]
                        if (
                            recovery_phase_started is not None
                            and now - recovery_phase_started >= duration
                        ):
                            recovery_phase_started = None
                            recovery_index = (recovery_index + 1) % len(recovery_plan)
                            # Skip initial backup on subsequent sweep cycles.
                            if recovery_plan[recovery_index][0] == "backup":
                                recovery_index = (recovery_index + 1) % len(
                                    recovery_plan
                                )
                            action, value, duration = recovery_plan[recovery_index]
                        if recovery_phase_started is None:
                            recovery_phase_started = now
                            if action == "backup":
                                new_tilt = round(max(0.0, head_tilt_deg - 10.0), 1)
                                if new_tilt != head_tilt_deg:
                                    head_tilt_deg = new_tilt
                                    machine.shared.uart.head_tilt(head_tilt_deg)
                                machine.shared.logger.info(
                                    "Recovery: backing up to widen camera view"
                                )
                                machine.shared.uart.drive(value, 0.0)
                            elif action == "rotate":
                                machine.shared.logger.info(
                                    "Recovery: scanning %.1f degrees", value
                                )
                                machine.shared.uart.rotate(value)
                            elif action == "creep":
                                if head_tilt_deg != 0.0:
                                    head_tilt_deg = 0.0
                                    machine.shared.uart.head_tilt(0.0)
                                machine.shared.logger.info(
                                    "Recovery: creeping forward to search"
                                )
                                machine.shared.uart.drive(value, 0.0)
                        elif action in ("backup", "creep"):
                            # Renew drive command before Pico's DRIVE_TIMEOUT expires.
                            machine.shared.uart.drive(value, 0.0)
                else:
                    if creep_started is None:
                        machine.shared.logger.info("No bone visible; creeping forward")
                        creep_started = time.monotonic()
                    # Renew every frame: the Pico stops after its drive timeout.
                    machine.shared.uart.drive(RECOVERY_CREEP_SPEED, 0.0)
                continue

            bone_seen = True
            creep_started = None
            if recovery_started is not None:
                machine.shared.logger.info("Bone reacquired during recovery")
                recovery_started = None
                recovery_plan = []
                recovery_index = 0
                recovery_phase_started = None
            if bone_missing:
                # Reacquisition starts a fresh movement history.
                previous_center_y = None
                downward_movements = 0
            bone_missing = False
            bone_at = now
            box, _ = max(zip(boxes, confidences), key=lambda detection: detection[1])
            x1, y1, x2, y2 = box
            height, width = frame.shape[:2]

            error = ((x1 + x2) / 2 - width / 2) / (width / 2)
            center_y = (y1 + y2) / (2 * height)
            bottom_y = y2 / height
            last_error = error
            last_center_y = center_y

            new_tilt = _update_head_tilt(head_tilt_deg, center_y)
            if new_tilt is not None:
                head_tilt_deg = new_tilt
                machine.shared.uart.head_tilt(head_tilt_deg)

            centered_for_close = abs(error) <= CLOSE_CENTER_TOLERANCE
            if centered_for_close and (
                center_y >= CLOSE_FRAME_FRACTION or bottom_y >= CLOSE_BOTTOM_FRACTION
            ):
                if previous_center_y is not None:
                    # Ignore vertical jitter smaller than 0.5% of frame height.
                    if center_y > previous_center_y + 0.005:
                        downward_movements += 1
                    elif center_y < previous_center_y - 0.005:
                        downward_movements = 0
            else:
                downward_movements = 0

            close_by_tilt = (
                centered_for_close
                and head_tilt_deg >= CLOSE_TILT_DEG
                and (center_y >= 0.55 or bottom_y >= CLOSE_BOTTOM_FRACTION)
            )
            close_by_frame = downward_movements >= 2
            close_now = close_by_tilt or close_by_frame
            if close_now and not bone_close:
                machine.shared.logger.info(
                    "Bone is close (head_tilt=%.1f, center_y=%.2f, error=%.2f)",
                    head_tilt_deg,
                    center_y,
                    error,
                )
            bone_close = close_now
            previous_center_y = center_y

            target = 0.0 if abs(error) <= 0.08 else max(-25.0, min(25.0, error * 22.0))
            step = min(frame_seconds, STEER_MAX_STEP_SECONDS)
            smoothing = 1 - math.exp(-step / STEER_TIME_CONSTANT_SECONDS)
            steer_deg += smoothing * (target - steer_deg)
            speed = max(RECOVERY_CREEP_SPEED, DRIVE_SPEED * (1 - (x2 - x1) / width))
            machine.shared.uart.drive(speed, round(steer_deg, 1))
    except Exception:
        machine.shared.logger.exception("Search failed")
        return
    finally:
        machine.shared.uart.stop()
        machine.shared.uart.head_tilt(0.0)
        machine.shared.uart.unsubscribe("telemetry", sonar)
        machine.shared.uart.unsubscribe("telemetry", odometry)

    machine.signal()


def exit(machine: PrenMachine) -> None:
    machine.shared.uart.stop()
    machine.shared.uart.head_tilt(0.0)
