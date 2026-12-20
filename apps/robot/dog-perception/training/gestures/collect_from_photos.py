#!/usr/bin/env python3
"""Add hands from existing photos to the dataset, with the same pipeline as the webcam.

Each row of photos.csv names a photo and a 4:3 crop around one hand. The crop becomes a
960x720 "camera frame" and then takes exactly the path of collect_hand_gestures.py:
mirror, MediaPipe hand landmarker with the same options, clean image to images/<class>/,
one row to landmarks.csv.

Example:
    python collect_from_photos.py --photos photos/ --model hand_landmarker.task

photos.csv columns: class, photo (file name in --photos), x, y, width, height (crop in
pixels), page, license, artist. Photos without a detected hand are skipped.
"""

import argparse
import csv
from pathlib import Path

import cv2
import mediapipe as mp
import numpy as np

from collect_hand_gestures import (
    FIELDS,
    get_model,
    load_progress,
    next_image_path,
    normalized_features,
)

HERE = Path(__file__).resolve().parent
SETTLE_FRAMES = 5  # the webcam shows a hand for many frames before a sample is taken


def detect(model, frame):
    """Landmarks and handedness of the hand in a still frame, as the collector sees it."""
    options = mp.tasks.vision.HandLandmarkerOptions(
        base_options=mp.tasks.BaseOptions(model_asset_path=str(model.resolve())),
        running_mode=mp.tasks.vision.RunningMode.VIDEO,
        num_hands=1,
        min_hand_detection_confidence=0.6,
        min_hand_presence_confidence=0.6,
        min_tracking_confidence=0.5,
    )
    rgb = np.ascontiguousarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
    image = mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb)
    with mp.tasks.vision.HandLandmarker.create_from_options(options) as detector:
        for i in range(SETTLE_FRAMES):
            result = detector.detect_for_video(image, i * 33)
    if not result.hand_landmarks:
        return None, None
    return result.hand_landmarks[0], result.handedness[0][0].category_name


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--photos", type=Path, required=True, help="Folder of the photos"
    )
    parser.add_argument("--list", type=Path, default=HERE / "photos.csv")
    parser.add_argument("--output", type=Path, default=HERE)
    parser.add_argument("--model", type=Path, default=HERE / "hand_landmarker.task")
    args = parser.parse_args()
    get_model(args.model)

    with args.list.open(newline="", encoding="utf-8") as file:
        photos = list(csv.DictReader(file))
    csv_path = args.output / "landmarks.csv"
    _, used = load_progress(csv_path, sorted({p["class"] for p in photos}), args.output)

    for photo in photos:
        image = cv2.imread(str(args.photos / photo["photo"]))
        if image is None:
            print(f"skipped, cannot read: {photo['photo']}")
            continue
        x, y, w, h = (int(photo[k]) for k in ("x", "y", "width", "height"))
        frame = cv2.resize(image[y : y + h, x : x + w], (960, 720))
        frame = cv2.flip(frame, 1)  # the collector mirrors before detection
        landmarks, handedness = detect(args.model, frame)
        if landmarks is None:
            print(f"skipped, no hand found: {photo['photo']}")
            continue
        raw, relative = normalized_features(landmarks, 960, 720)
        name = next_image_path(args.output, photo["class"], photo["class"], used)
        target = args.output / name
        target.parent.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(str(target), frame)
        with csv_path.open("a", newline="", encoding="utf-8") as file:
            writer = csv.writer(file)
            if file.tell() == 0:
                writer.writerow(FIELDS)
            writer.writerow([photo["class"], name, handedness, *raw, *relative])
        used.add(name)
        print(f"{name} <- {photo['photo']} ({handedness})")


if __name__ == "__main__":
    main()
