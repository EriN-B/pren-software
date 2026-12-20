#!/usr/bin/env python3
"""Collect 50 non-command hand poses labeled "none" using the original pipeline.

Example:
    python collect_not_gestures.py

Click the on-screen CAPTURE button or press SPACE to save a sample.
Press Q / Escape to quit. Progress is preserved across runs.
Vary non-command poses (e.g. fist, peace sign, relaxed or partly curled fingers).
Avoid the valid sitz, platz and auf gestures. A detected hand is required.
By default, append to landmarks.csv beside this script and save images/none/.
Collection stops accepting samples at 50 total for "none", including earlier runs.

Each accepted sample writes a clean image and one row to landmarks.csv.
The CSV contains MediaPipe's raw image-normalized x/y coordinates plus
wrist-relative, palm-size-normalized coordinates suited to pose-based KNN.
"""

import argparse
import csv
import math
import re
import shutil
import time
from pathlib import Path
from urllib.request import urlopen

import cv2
import mediapipe as mp
import numpy as np

MODEL_URL = (
    "https://storage.googleapis.com/mediapipe-models/"
    "hand_landmarker/hand_landmarker/float16/1/hand_landmarker.task"
)

# MediaPipe hand skeleton edges (21 landmarks: indices 0...20).
EDGES = [
    (0, 1), (0, 5), (0, 17), (5, 9), (9, 13), (13, 17),
    (1, 2), (2, 3), (3, 4),
    (5, 6), (6, 7), (7, 8),
    (9, 10), (10, 11), (11, 12),
    (13, 14), (14, 15), (15, 16),
    (17, 18), (18, 19), (19, 20),
]

# A guide, not a capture restriction: vary location, scale and orientation.
GUIDES = [
    ("Center of the frame", (0.50, 0.53)),
    ("Move your hand LEFT", (0.27, 0.53)),
    ("Move your hand RIGHT", (0.73, 0.53)),
    ("Raise your hand HIGHER", (0.50, 0.32)),
    ("Move your hand LOWER", (0.50, 0.72)),
    ("Move a little CLOSER to camera", (0.50, 0.53)),
    ("Move a little FARTHER from camera", (0.50, 0.53)),
    ("Slightly TILT or ROTATE your hand", (0.50, 0.53)),
]

FIELDS = (
    ["class", "image", "handedness"]
    + [part for i in range(21) for part in (f"x{i}", f"y{i}")]
    + [part for i in range(21) for part in (f"rel_x{i}", f"rel_y{i}")]
)


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--samples", type=int, default=50,
        help="Maximum samples per class (default: 50)",
    )
    parser.add_argument("--camera", type=int, default=0, help="Webcam device index")
    parser.add_argument(
        "--output", type=Path, default=Path(__file__).resolve().parent,
        help="Dataset directory (default: directory containing this script)",
    )
    parser.add_argument(
        "--model", type=Path, default=Path(__file__).resolve().parent / "hand_landmarker.task",
        help="Location of the MediaPipe task model (downloaded if absent)",
    )
    args = parser.parse_args()
    args.classes = ["none"]
    args.classes = [c.strip() for entry in args.classes for c in entry.split(",") if c.strip()]
    if args.samples < 1 or not args.classes:
        parser.error("Provide classes and a positive --samples value.")
    if len(set(args.classes)) != len(args.classes):
        parser.error("Class names must be unique.")
    slugs = [re.sub(r"[^a-z0-9]+", "_", c.lower()).strip("_") for c in args.classes]
    if not all(slugs) or len(set(slugs)) != len(slugs):
        parser.error("Class names must have different safe folder names (letters/digits).")
    return args, dict(zip(args.classes, slugs))


def get_model(path):
    if path.is_file() and path.stat().st_size:
        return
    print("Downloading the official MediaPipe Hand Landmarker model...")
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".part")
    try:
        with urlopen(MODEL_URL, timeout=45) as source, temp.open("wb") as dest:
            shutil.copyfileobj(source, dest)
        temp.replace(path)
    except Exception as e:
        temp.unlink(missing_ok=True)
        raise RuntimeError(
            f"Cannot download model: {e}\nManually download {MODEL_URL}\n"
            f"and save it as: {path}"
        ) from e


def load_progress(csv_path, classes, root):
    """Count only samples whose images still exist, and remember used filenames."""
    counts = {c: 0 for c in classes}
    used_images = set()
    if not csv_path.exists() or csv_path.stat().st_size == 0:
        return counts, used_images
    with csv_path.open("r", newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames != FIELDS:
            raise RuntimeError(
                f"Existing CSV has a different schema: {csv_path}. "
                "Use a fresh --output directory or restore the original file."
            )
        for row in reader:
            image = row["image"]
            used_images.add(image)
            if row["class"] in counts and (root / image).is_file():
                counts[row["class"]] += 1
    return counts, used_images


def normalized_features(landmarks, width, height):
    """Return 42 raw x/y floats and 42 wrist-relative, palm-scaled floats.

    Raw positions are normalized to image dimensions by MediaPipe.
    For relative coordinates, x is corrected for the image aspect ratio,
    so the x/y feature axes have the same physical scale.
    """
    raw = [float(v) for p in landmarks for v in (p.x, p.y)]
    points = np.array([(p.x * width / height, p.y) for p in landmarks], dtype=np.float64)
    wrist = points[0]
    palm_size = max(float(np.linalg.norm(points[9] - wrist)), 1e-6)
    relative = ((points - wrist) / palm_size).reshape(-1).tolist()
    return raw, relative


def draw_hand(image, landmarks):
    height, width = image.shape[:2]
    xy = [(int(p.x * width), int(p.y * height)) for p in landmarks]
    for a, b in EDGES:
        cv2.line(image, xy[a], xy[b], (48, 230, 150), 2, cv2.LINE_AA)
    for p in xy:
        cv2.circle(image, p, 4, (15, 55, 255), -1, cv2.LINE_AA)


def put(image, message, x, y, scale=0.7, color=(255, 255, 255), thick=2):
    cv2.putText(
        image, str(message), (int(x), int(y)), cv2.FONT_HERSHEY_SIMPLEX,
        scale, color, thick, cv2.LINE_AA,
    )


def first_incomplete(classes, counts, max_samples):
    return next((c for c in classes if counts[c] < max_samples), None)


def next_image_path(root, class_name, slug, used):
    i = 1
    while True:
        rel = f"images/{slug}/{i:04d}.jpg"
        if rel not in used and not (root / rel).exists():
            return rel
        i += 1


def main():
    args, slugs = parse_args()
    print("Collect varied non-command hand poses; avoid sitz, platz and auf.")
    args.output.mkdir(parents=True, exist_ok=True)
    for name in args.classes:
        (args.output / "images" / slugs[name]).mkdir(parents=True, exist_ok=True)
    csv_path = args.output / "landmarks.csv"
    counts, used_images = load_progress(csv_path, args.classes, args.output)
    get_model(args.model)

    camera = cv2.VideoCapture(0)
    time.sleep(1.5)  # Allow macOS camera to initialize
    if not camera.isOpened():
        raise RuntimeError(f"Could not open webcam {args.camera}. Try --camera 1.")
    camera.set(cv2.CAP_PROP_FRAME_WIDTH, 960)
    camera.set(cv2.CAP_PROP_FRAME_HEIGHT, 720)

    window = "None gesture dataset collector"
    cv2.namedWindow(window, cv2.WINDOW_NORMAL)
    cv2.resizeWindow(window, 960, 720)
    clicked = {"capture": False}
    button = [0, 0, 0, 0]

    def on_mouse(event, x, y, flags, userdata):
        if event == cv2.EVENT_LBUTTONDOWN:
            x1, y1, x2, y2 = button
            if x1 <= x <= x2 and y1 <= y <= y2:
                clicked["capture"] = True

    cv2.setMouseCallback(window, on_mouse)

    opts = mp.tasks.vision.HandLandmarkerOptions(
        base_options=mp.tasks.BaseOptions(model_asset_path=str(args.model.resolve())),
        running_mode=mp.tasks.vision.RunningMode.VIDEO,
        num_hands=1,
        min_hand_detection_confidence=0.6,
        min_hand_presence_confidence=0.6,
        min_tracking_confidence=0.5,
    )

    notice = "SPACE or click CAPTURE to save | Q: Quit"
    notice_until = 0.0
    previous_timestamp = -1

    try:
        with mp.tasks.vision.HandLandmarker.create_from_options(opts) as detector:
            while True:
                ok, raw_camera_frame = camera.read()
                if not ok:
                    print("Webcam stream ended.")
                    break
                frame = cv2.flip(raw_camera_frame, 1)  # Mirror for natural positioning.
                height, width = frame.shape[:2]
                rgb = np.ascontiguousarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
                mp_image = mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb)
                timestamp = max(time.monotonic_ns() // 1_000_000, previous_timestamp + 1)
                previous_timestamp = timestamp
                result = detector.detect_for_video(mp_image, timestamp)
                has_hand = bool(result.hand_landmarks)
                landmarks = result.hand_landmarks[0] if has_hand else None
                handedness = (
                    result.handedness[0][0].category_name
                    if has_hand and result.handedness and result.handedness[0]
                    else "Unknown"
                )

                current_class = first_incomplete(args.classes, counts, args.samples)
                view = frame.copy()

                if current_class:
                    guide_text, target = GUIDES[counts[current_class] % len(GUIDES)]
                    center = (int(target[0] * width), int(target[1] * height))
                    cv2.circle(view, center, max(38, int(min(width, height) * 0.105)),
                               (220, 200, 70), 2, cv2.LINE_AA)
                else:
                    guide_text = "Done! Every class has reached its sample limit."

                if has_hand:
                    draw_hand(view, landmarks)

                # Header and footer are drawn on the preview only, NOT the saved image.
                cv2.rectangle(view, (0, 0), (width, 118), (24, 29, 36), -1)
                cv2.rectangle(view, (0, height - 102), (width, height), (24, 29, 36), -1)
                if current_class:
                    i = args.classes.index(current_class) + 1
                    put(view, f"Class {i}/{len(args.classes)}: {current_class}", 18, 36, 0.87)
                    put(view, f"Saved: {counts[current_class]} / {args.samples}", 18, 70)
                else:
                    put(view, "COLLECTION COMPLETE", 18, 42, 1.0, (74, 230, 160))
                    put(view, "Press Q to close", 18, 78)

                status_color = (74, 230, 160) if has_hand else (70, 100, 240)
                put(view, f"Hand: {handedness if has_hand else 'NOT DETECTED'}", 18, 103,
                    0.56, status_color)
                put(view, f"Suggestion: {guide_text}", 18, height - 66, 0.55)
                total = sum(min(counts[c], args.samples) for c in args.classes)
                put(view, f"Total: {total}/{args.samples * len(args.classes)}", 18, height - 30, 0.54)

                # Mouse-clickable button at bottom-right. SPACE works as well.
                button[:] = [max(0, width - 222), height - 91, width - 18, height - 19]
                x1, y1, x2, y2 = button
                button_color = (50, 145, 75) if current_class and has_hand else (93, 93, 93)
                cv2.rectangle(view, (x1, y1), (x2, y2), button_color, -1)
                put(view, "CAPTURE", x1 + 37, y1 + 44, 0.78)

                if time.monotonic() < notice_until:
                    put(view, notice, 18, height - 118, 0.58,
                        (85, 238, 250), 2)

                cv2.imshow(window, view)
                key = cv2.waitKey(1) & 0xFF
                if key in (ord("q"), 27):
                    break
                wants_capture = (key == 32) or clicked["capture"]
                clicked["capture"] = False
                if not wants_capture:
                    continue

                if not current_class:
                    notice = "All classes complete! No extra sample saved."
                elif not has_hand:
                    notice = "No hand detected -- please reposition and retry."
                else:
                    rel_path = next_image_path(args.output, current_class,
                                               slugs[current_class], used_images)
                    target_path = args.output / rel_path
                    raw_xy, rel_xy = normalized_features(landmarks, width, height)
                    if not cv2.imwrite(str(target_path), frame):
                        notice = "Cannot save image. Check disk permissions."
                    else:
                        row = [current_class, rel_path, handedness] + raw_xy + rel_xy
                        try:
                            with csv_path.open("a", newline="", encoding="utf-8") as file:
                                writer = csv.writer(file)
                                if file.tell() == 0:
                                    writer.writerow(FIELDS)
                                writer.writerow(row)
                        except Exception:
                            target_path.unlink(missing_ok=True)
                            raise
                        used_images.add(rel_path)
                        counts[current_class] += 1
                        notice = f"Saved {current_class}: {counts[current_class]}/{args.samples}"
                        if counts[current_class] == args.samples:
                            next_class = first_incomplete(args.classes, counts, args.samples)
                            notice += f" | NEXT: {next_class or 'FINISHED'}"
                notice_until = time.monotonic() + 2.0
    finally:
        camera.release()
        cv2.destroyAllWindows()

    print(f"\nSaved data to: {args.output.resolve()}")
    for name in args.classes:
        print(f"  {name}: {counts[name]} / {args.samples}")
    print(f"CSV: {csv_path.resolve()}")


if __name__ == "__main__":
    main()
