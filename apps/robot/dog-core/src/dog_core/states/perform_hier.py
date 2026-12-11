from __future__ import annotations

import time
from typing import TYPE_CHECKING

from dog_core.uart import DRIVE_SPEED

if TYPE_CHECKING:
    from dog_core.machine import PrenMachine

# Level head: the camera sees the shoes from about 0.3 m up to several metres.
HEAD_TILT_DEG = 0.0
# The head may come from far up (idle -35 deg); frames taken while it moves show
# distant shoes cut off at the bottom edge, which looks like "close".
HEAD_SETTLE_SECONDS = 0.5
APPROACH_TIMEOUT = 30.0
# The nearest shoe's bottom edge, as a fraction of the frame height. With the camera
# 0.26 m up, tilted 20 deg down and 41 deg vertical FOV, 0.50 is about 0.7 m and
# 0.70 about 0.5 m ground distance from the snout.
SLOW_BOTTOM_FRACTION = 0.50
CLOSE_BOTTOM_FRACTION = 0.70
# Consecutive close frames before stopping, so one bad frame does not end Hier.
CLOSE_FRAMES = 2
SLOW_SPEED = 7.5  # cm/s
STEER_GAIN_DEG = 22.0
MAX_STEER_DEG = 25.0
# Keep the last drive command through brief detection dropouts.
LOST_FRAMES = 5
# Without a target, turn in place step by step to look for the person.
SCAN_STEP_DEG = 30.0
SCAN_WAIT_SECONDS = 1.0


def _detect(machine: PrenMachine, frame) -> tuple[list | None, list | None]:
    """Return the first person box and the lowest (nearest) shoe box."""
    result = machine.shared.object_model.get_people_and_shoes(frame)
    person = None
    shoe = None
    if result.boxes is not None:
        for box, confidence, class_id in zip(
            result.boxes.xyxy.tolist(),
            result.boxes.conf.tolist(),
            result.boxes.cls.tolist(),
        ):
            label = result.names[int(class_id)]
            machine.shared.logger.info(
                "%s bounding box: x1=%.1f, y1=%.1f, x2=%.1f, y2=%.1f, confidence=%.3f",
                label.capitalize(),
                *box,
                confidence,
            )
            if label == "shoe" and (shoe is None or box[3] > shoe[3]):
                shoe = box
            elif label == "person" and person is None:
                person = box
    return person, shoe


def enter(machine: PrenMachine) -> None:
    machine.shared.logger.info("Currently in state: perform_hier")
    uart = machine.shared.uart

    try:
        uart.stop()
        uart.head_tilt(HEAD_TILT_DEG)
        time.sleep(HEAD_SETTLE_SECONDS)
        started = time.monotonic()
        missing = LOST_FRAMES
        last_drive = None
        shoe_was_near = False
        close_frames = 0
        scanned = 0.0
        scan_until = None

        while True:
            if time.monotonic() - started >= APPROACH_TIMEOUT:
                machine.shared.logger.info("Hier approach timed out; stopping")
                break

            success, frame = machine.shared.camera.read()
            if not success or frame is None:
                machine.shared.logger.error("Could not read camera frame for Hier")
                break

            person, shoe = _detect(machine, frame)
            height, width = frame.shape[:2]
            now = time.monotonic()

            if shoe is not None:
                bottom = shoe[3] / height
                if bottom >= CLOSE_BOTTOM_FRACTION:
                    close_frames += 1
                    if close_frames >= CLOSE_FRAMES:
                        machine.shared.logger.info(
                            "Shoes close; stopping Hier approach"
                        )
                        break
                    # Wait for the next frame to confirm; send no new drive command.
                    shoe_was_near = True
                    missing = 0
                    time.sleep(0.1)
                    continue
                close_frames = 0
                shoe_was_near = bottom >= SLOW_BOTTOM_FRACTION
            else:
                close_frames = 0

            target = shoe or person
            if target is not None:
                missing = 0
                scanned = 0.0
                scan_until = None
                error = ((target[0] + target[2]) / 2 - width / 2) / (width / 2)
                angle = max(-MAX_STEER_DEG, min(MAX_STEER_DEG, error * STEER_GAIN_DEG))
                speed = SLOW_SPEED if shoe_was_near else DRIVE_SPEED
                last_drive = (speed, angle)
                uart.drive(speed, angle)
            else:
                missing += 1
                if missing < LOST_FRAMES:
                    # Renew the command before the Pico's drive timeout expires.
                    uart.drive(*last_drive)
                elif shoe_was_near:
                    # The shoes dropped out below the frame: we are there.
                    machine.shared.logger.info("Shoes left the frame up close")
                    break
                elif scan_until is None or now >= scan_until:
                    if scanned >= 360.0:
                        machine.shared.logger.info("No person found; stopping")
                        break
                    machine.shared.logger.info("Looking for the person")
                    uart.rotate(SCAN_STEP_DEG)
                    scanned += SCAN_STEP_DEG
                    scan_until = now + SCAN_WAIT_SECONDS
            time.sleep(0.1)
    except Exception:
        machine.shared.logger.exception("Hier approach failed")
    finally:
        uart.stop()

    machine.go_to_standing_idle()


def exit(machine: PrenMachine) -> None:
    machine.shared.uart.stop()
