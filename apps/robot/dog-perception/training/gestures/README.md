# Gesture training data

Trains the kNN that turns hand landmarks into `auf`, `sitz`, `platz` or `none`
(`src/dog_perception/knn_classifier_model/knn_model.pkl`).

| File | What it is |
| --- | --- |
| `collect_hand_gestures.py` | Webcam collector: saves an image and one row per sample |
| `collect_not_gestures.py` | The same for the class `none` |
| `collect_from_photos.py` | The same steps for hands in existing photos, listed in `photos.csv` |
| `landmarks.csv` | All samples: 50 each of `auf`, `sitz`, `platz`, 99 of `none` |
| `photos.csv` | Source, crop, licence and author of the photos behind `none` 0051 to 0099 |
| `knn_fitting.ipynb` | Training: 80/20 split, grid search with 5-fold cross-validation |
| `testing.py` | Live test with the webcam |

`none` 0051 to 0099 are relaxed, hanging hands from Wikimedia Commons. Without them the
kNN took the hanging hand of a standing person for `platz`.

The images are not in git, because they show real people. Training only needs
`landmarks.csv`. The collectors count only rows whose image exists, so put `images/` back
before collecting more samples.

## Train again

Use the scikit-learn version from `apps/robot/uv.lock`. In this folder:

```sh
uv run --no-project --python 3.12 --with scikit-learn==1.9.1 --with pandas --with joblib \
  --with ipykernel --with nbconvert \
  jupyter nbconvert --to notebook --execute --inplace knn_fitting.ipynb
cp knn_model.pkl ../../src/dog_perception/knn_classifier_model/knn_model.pkl
```

The grid search may pick another distance metric. `MAX_DISTANCE` in `gesture_model.py`,
which rejects unknown poses, depends on it: 2.0 suited `euclidean`, 0.04 suits `cosine`.
