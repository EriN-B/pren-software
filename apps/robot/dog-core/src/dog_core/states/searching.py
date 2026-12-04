from __future__ import annotations

import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from dog_core.machine import PrenMachine

TURN_WAIT_SECONDS = 3.0
CLOSE_FRAME_FRACTION = 0.75
CLOSE_BOTTOM_FRACTION = 0.88
CLOSE_CENTER_TOLERANCE = 0.15
# Keep the last drive command through brief detection dropouts.
LOST_BONE_STOP_FRAMES = 6
MISSING_CONFIRMATION_FRAMES = 3

# Head tilt tracking (positive degrees tilt the head down).
HEAD_TILT_MIN_DEG = -20.0
HEAD_TILT_MAX_DEG = 45.0
HEAD_TILT_DEADZONE = 0.10
HEAD_TILT_GAIN_DEG = 18.0
HEAD_TILT_MAX_STEP_DEG = 6.0
CLOSE_TILT_DEG = 32.0

# Active recovery after the bone has been lost past LOST_BONE_STOP_FRAMES.
RECOVERY_TIMEOUT_SECONDS = 15.0
RECOVERY_BACKUP_FRAMES = 10
RECOVERY_TURN_DEG = 20.0
RECOVERY_TURN_WAIT_FRAMES = 8
RECOVERY_CREEP_FRAMES = 15
RECOVERY_REVERSE_SPEED = -0.03
RECOVERY_CREEP_SPEED = 0.03
# Top speed while approaching a seen bone, slowed as the bone fills the frame.
# TODO: testing value 0.5 m/s (was 0.1); set back once the test drives are done.
SEARCH_MAX_SPEED = 0.5  # metres per second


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
) -> list[tuple[str, float, int]]:
    """Build a repeating sequence of (action, value, duration_frames) to reacquire the bone."""
    direction = 1.0 if last_error >= 0 else -1.0
    plan: list[tuple[str, float, int]] = []
    if head_tilt_deg > 10.0 or last_center_y >= 0.60:
        plan.append(("backup", RECOVERY_REVERSE_SPEED, RECOVERY_BACKUP_FRAMES))
    # First turn toward the side where the bone was last seen, then sweep the opposite side.
    plan.append(("rotate", direction * RECOVERY_TURN_DEG, RECOVERY_TURN_WAIT_FRAMES))
    plan.append(
        ("rotate", -2.0 * direction * RECOVERY_TURN_DEG, RECOVERY_TURN_WAIT_FRAMES)
    )
    plan.append(("rotate", direction * RECOVERY_TURN_DEG, RECOVERY_TURN_WAIT_FRAMES))
    plan.append(("creep", RECOVERY_CREEP_SPEED, RECOVERY_CREEP_FRAMES))
    return plan


def enter(machine: PrenMachine) -> None:
    machine.shared.logger.info("Currently in state: searching (such)")
    creep_started = None
    bone_seen = False
    previous_center_y = None
    downward_movements = 0
    bone_close = False
    missing_frames = 0
    head_tilt_deg = 0.0
    last_error = 0.0
    last_center_y = 0.5
    recovery_started: float | None = None
    recovery_plan: list[tuple[str, float, int]] = []
    recovery_index = 0
    recovery_phase_frames = 0

    try:
        machine.shared.uart.head_tilt(0.0)
        machine.shared.logger.info("Turning 180 degrees before searching")
        machine.shared.uart.rotate(180)
        time.sleep(TURN_WAIT_SECONDS)
        machine.shared.uart.stop()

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

            if not boxes:
                if bone_seen:
                    missing_frames += 1
                    stop_after = (
                        MISSING_CONFIRMATION_FRAMES
                        if bone_close
                        else LOST_BONE_STOP_FRAMES
                    )
                    if missing_frames == stop_after:
                        machine.shared.uart.stop()
                        machine.shared.logger.info(
                            "Bone missing for %d frames; stopping (previously close: %s)",
                            missing_frames,
                            bone_close,
                        )
                    if bone_close and missing_frames >= MISSING_CONFIRMATION_FRAMES:
                        machine.shared.logger.info(
                            "Close bone has left the frame; transitioning to found"
                        )
                        break
                    if not bone_close and missing_frames > LOST_BONE_STOP_FRAMES:
                        now = time.monotonic()
                        if recovery_started is None:
                            recovery_started = now
                            recovery_plan = _build_recovery_plan(
                                last_error, last_center_y, head_tilt_deg
                            )
                            recovery_index = 0
                            recovery_phase_frames = 0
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
                        if recovery_phase_frames == 0:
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

                        recovery_phase_frames += 1
                        if recovery_phase_frames >= duration:
                            recovery_phase_frames = 0
                            recovery_index = (recovery_index + 1) % len(recovery_plan)
                            # Skip initial backup on subsequent sweep cycles.
                            if recovery_plan[recovery_index][0] == "backup":
                                recovery_index = (recovery_index + 1) % len(
                                    recovery_plan
                                )
                elif creep_started is None:
                    machine.shared.logger.info("No bone visible; creeping forward")
                    creep_started = time.monotonic()
                    machine.shared.uart.drive(RECOVERY_CREEP_SPEED, 0.0)
                time.sleep(0.1)
                continue

            bone_seen = True
            creep_started = None
            if recovery_started is not None:
                machine.shared.logger.info("Bone reacquired during recovery")
                recovery_started = None
                recovery_plan = []
                recovery_index = 0
                recovery_phase_frames = 0
            if missing_frames:
                # Reacquisition starts a fresh movement history.
                previous_center_y = None
                downward_movements = 0
            missing_frames = 0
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

            angle = 0.0 if abs(error) <= 0.08 else max(-25.0, min(25.0, error * 22.0))
            speed = max(0.03, SEARCH_MAX_SPEED * (1 - (x2 - x1) / width))
            machine.shared.uart.drive(speed, angle)
            time.sleep(0.1)
    except Exception:
        machine.shared.logger.exception("Search failed")
        return
    finally:
        machine.shared.uart.stop()
        machine.shared.uart.head_tilt(0.0)

    machine.signal()


def exit(machine: PrenMachine) -> None:
    machine.shared.uart.stop()
    machine.shared.uart.head_tilt(0.0)
