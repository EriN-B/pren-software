import time

import cv2
import joblib
import mediapipe as mp
import numpy as np
import pandas as pd

MODEL_PATH = "knn_model.pkl"
HAND_MODEL_PATH = "hand_landmarker.task"

model = joblib.load(MODEL_PATH)
features = [f"rel_{axis}{i}" for i in range(21) for axis in ("x", "y")]


def normalized_features(landmarks, width, height):
    """Same preprocessing as collect_hand_gestures.py."""
    points = np.array(
        [(p.x * width / height, p.y) for p in landmarks],
        dtype=np.float64,
    )
    wrist = points[0]
    palm_size = max(float(np.linalg.norm(points[9] - wrist)), 1e-6)
    return ((points - wrist) / palm_size).reshape(-1).tolist()


options = mp.tasks.vision.HandLandmarkerOptions(
    base_options=mp.tasks.BaseOptions(model_asset_path=HAND_MODEL_PATH),
    running_mode=mp.tasks.vision.RunningMode.VIDEO,
    num_hands=1,
    min_hand_detection_confidence=0.6,
    min_hand_presence_confidence=0.6,
    min_tracking_confidence=0.5,
)

# Matches the macOS camera backend used by your collection script.
cap = cv2.VideoCapture(0)
cap.set(cv2.CAP_PROP_FRAME_WIDTH, 960)
cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 720)
if not cap.isOpened():
    raise RuntimeError("Cannot open webcam")

previous_timestamp = -1
try:
    with mp.tasks.vision.HandLandmarker.create_from_options(options) as detector:
        while True:
            ok, frame = cap.read()
            if not ok:
                break

            # The collector mirrors the image BEFORE running detection.
            frame = cv2.flip(frame, 1)
            height, width = frame.shape[:2]
            rgb = np.ascontiguousarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
            mp_image = mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb)
            timestamp = max(time.monotonic_ns() // 1_000_000, previous_timestamp + 1)
            previous_timestamp = timestamp
            result = detector.detect_for_video(mp_image, timestamp)

            if result.hand_landmarks:
                landmarks = result.hand_landmarks[0]
                values = normalized_features(landmarks, width, height)
                X = pd.DataFrame([values], columns=features)
                prediction = model.predict(X)[0]
                cv2.putText(frame, str(prediction), (25, 55),
                            cv2.FONT_HERSHEY_SIMPLEX, 1.3, (0, 255, 0), 3)

                for point in landmarks:
                    cv2.circle(frame, (int(point.x * width), int(point.y * height)),
                               4, (0, 255, 0), -1)
            else:
                cv2.putText(frame, "No hand detected", (25, 55),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.9, (0, 0, 255), 2)

            cv2.imshow("KNN Gesture Test", frame)
            if cv2.waitKey(1) & 0xFF in (ord("q"), 27):
                break
finally:
    cap.release()
    cv2.destroyAllWindows()
