# Dev log

One entry per iteration: what changed, what we learned, what is next. Newest first.

## 2026-12-11 · UART protocol of the report, chapter 7.6

- Pico emulator and core speak only the protocol of report chapter 7.6: complete JSON objects
  with `null` for unset fields, cm/s, cm and rad. Commands `drive`, `rotate`, `stop`, `sitz`,
  `platz`, `auf`, `vorderbeine_runter`, `brav`, `signal_found`, `head_tilt`; telemetry every 50 ms with
  `encoder_odometry`, `heading_rad`, `ultrasonic_cm`, `search_button` (about 140 bytes).
- Gone: `wheels`, `pose`, the 50 Hz `measurements` packet (with servo positions), the old
  `{"command": ...}` format. `vorderbeine_runter` stays as an addition to 7.6; `brav` wags.
- The core now uses cm/s for speeds inside too (`DRIVE_SPEED` 22.5); `JsonUartProtocol`
  converts only angles (rad) and distances (cm). The search reads the sonar from
  `ultrasonic_cm` in the telemetry.
- Bandwidth: telemetry about 140 bytes at 20 Hz, at most 3 kB/s of 11.5 kB/s.
- Still assumed: signs of the angles (clockwise and down positive, as before) and the
  meaning of the steering angle.

## 2026-12-11 · The ultrasonic sensor sits in the chest

- The sonar moves from the front end near the floor (about 22 mm up) into the chest, on the
  front edge of the ledge under the chest plate, about 131 mm up, tilted 45° down.
- Learned: on a bare floor it reads about 185 mm, on the bone (38 to 44 mm high) 120 to
  150 mm at every orientation. dog-core now stops the search at 160 mm or less
  (`SONAR_TRIGGER_MM`, before 50) and drives the reading's horizontal part
  (`cos 45°`) plus 15 cm on. Driving straight at the bone, trigger, final approach and the
  push on the bone come out the same as with the sensor near the floor.

## 2026-12-04 · The person is a photo

- The capsule person is gone. In its place stands a cut-out photo of a real person (1.80 m,
  CC BY 2.0, see `scene.xml`) that turns to face whichever camera draws it, in MuJoCo and in
  the browser viewer. The core's detector finds person and shoes on it up to about 3 m.
- The dog no longer bumps into the person, and the ultrasonic sensor sees the photo's plane.
- Dropped: rendering the sim person into the training set. Teaching the detector capsules
  helps nobody; a real photo needs no training.

## 2026-12-04 · The core runs the retrained detector

- The YOLO26n weights trained on real and rendered frames (`bone-detector.pt`) are now the
  core's own detector, exported to NCNN at 384 × 512. On the 76 held-out real frames: bone in
  73 of 73 frames (YOLOE before: 29), persons 65 % (56 %), shoes 78 % (0 %), thresholds unchanged.
- The simulator no longer swaps the core's detector: `--detector` and `--core-detector` are gone.
- Next: check the NCNN model on the Pi (exported with ultralytics 8.4.226, the old one with 8.4.197).

## 2026-12-04 · Head tilt tracking and bone loss recovery

- Added a pitch joint and actuator (`neck_tilt`, −0.35 to 0.85 rad, 1.0 Nm) to the head in `dog.xml`,
  handled via the new UART command `head_tilt` in `PicoFirmware` (also reported in `servos_deg`).
- In `dog_core` (`searching`), the robot now tilts its head down (−20° to +45°) to keep the bone
  vertically centred during approach and also detects closeness via the tilt angle (≥ 32°).
- After losing the bone for more than 6 frames, `searching` now runs an active recovery sequence
  (short reverse if tilted/close, sweeps towards the last seen side, slow forward creep) with a
  15 s timeout instead of halting indefinitely.

## 2026-12-04 · Rear omni wheels with rollers

- The frictionless balls are gone. Each rear wheel is now a passive wheel carrying 24 free
  rollers, so it rolls forwards and slips sideways through real contacts, with a little bump
  from the gaps between rollers. `build_legs.py` generates them; the Pico reads the wheelbase
  from the `omni_rear_*` bodies.
- Still assumed: roller count (24, one row; 12 made the body bob by 0.15 degrees), roller size (r 8 mm) and wheel width (about 16 mm).
  Replace with the real wheel's numbers when known.

## 2026-12-04 · 80 mm wheels

- The team confirmed the wheels: 80 mm, driven at the front, omni wheels at the rear. The model
  had the test setup's 40 mm wheel. Wheel and caster radius are now 40 mm, the Rad mesh is
  scaled to match, and the dog stands 20 mm higher.
- Same motor speed now means twice the ground speed, and one encoder turn twice the distance.
- Still assumed: the wheel width (5 mm, as the test setup's Rad); the rear omni wheels were
  frictionless balls (see the entry above).

## 2026-11-28 · Detector bench

- `dog_sim_host.bench` scores the core's bone detector on seeded rendered pictures (distance,
  angle, bone turn, light, floor, a person, camera faults) and compares versions on the same
  pictures. One Docker image with a dashboard, a queue and a GitHub watch, for Coolify.
- The picture code moved from `make_dataset.py` into `dog_sim_host.photos`, shared by both.
- First numbers, 300 trials: the core's current model finds the bone in 3 % of the rendered
  pictures, the model trained on real and rendered frames in 96 %.
- Learned: changing a MuJoCo light in the model needs `mj_forward` before rendering, or the
  picture shows the light from before.

## 2026-11-28 · Test controls in the viewer, real photos for the detector

- Voice buttons give the core a command word without a microphone; it is taken only when the
  core's state allows it, like a heard word.
- Random bone (a random spot in the search area, at least 15 cm from the tape, any turn) and a
  light panel for the core's camera image: building blocks for automatic test runs.
- `prelabel_photos.py` pre-labels real frames with YOLOE-26L, `evaluate_detector.py` measures
  a detector the way the core runs it. A model trained on 315 real and 909 rendered frames
  finds the bone in 73 of 73 held-out real frames; the core's current one in 29.
- Learned: YOLO26 has no NMS and gives each box one class, so prompting bone and person in one
  pass labels the bone a person; one pass per group fixes it.

## 2026-11-27 · Playing field to spec, real floor

- The field now follows the task drawing (Abbildung 3): closed interaction circle of 1.5 m
  radius, 30° search segment from the circle to 5 m with the far arc taped, pylons on its far
  corners 2588 mm apart. Tape is 2 cm wide (photos), not 5 cm.
- The floor is the field's grey slate-look linoleum from photos: cloudy veins, speckle, long
  curved scratches, small pits. It tiles every 1 m (`texuniform`), not 0.6 m.

## 2026-11-27 · Training data for the bone detector

- `scripts/make_dataset.py` renders labelled YOLO images of the bone: random floor, light,
  bone pose and camera pose, labels from the segmentation render, 15 % without bone.
  See [Training data](training-data.md).
- Next: real videos of the bone on the field as a test set, then train and compare
  real only, sim only, and sim + real.

## 2026-11-20 · The viewer as a working tool

- New layout, light theme as PRODUCT.md (docs/simulator/PRODUCT.md) asks, in a race-timing look: a run clock started by
  SUCH with one split per phase, scene and dog camera side by side (the camera as large as it
  fits), the user's webcam in the rail, and an IDE-style log dock with every log line of the
  core, the sim host and the UART, filterable and searchable.
- The sim host now streams the webcam image and all logs to the viewer.

## 2026-11-20 · dev-core moved to apps/robot

- dev-core `d73d7e7` moved the core packages from `packages/` to `apps/robot/` and cleaned up
  formatting; no behaviour change for the simulator. `core-env.sh` now takes either layout.
  The core starts in the simulator as before.

## 2026-11-20 · The core runs with its own models

- With `--core` the simulator replaces only hardware: the dog's camera is rendered by MuJoCo,
  gestures come from the laptop webcam, voice from the laptop microphone. The stand-ins for
  YOLO, the gesture model and Vosk, and the viewer's speak and gesture buttons, are gone.
- `scripts/core-env.sh` builds `.venv-core` with the core from `origin/dev-core`, unchanged.
- The bone is the scan of the real bone (`Knochen.stl`, 289 × 102 × 61 mm), laid flat and
  reduced to 4,000 triangles by `scripts/prepare_bone.py`.
- Bone and room made realistic: 21 cm white bone, room light, and the competition floor
  (terracotta tiles, light grout, from photos). On light-grey tiles the core's YOLO found the
  bone in 49 % of rendered views; on the terracotta floor in none. The light grout lines are
  the cause. `scripts/detect_photos.py` runs the detector on real photos to check the real floor.
- The playing field from a photo: dark glossy linoleum, white tape, interaction circle of
  1.5 m radius open towards the search area, two lines to the pylons at 5 m. On it the core's
  detector finds the rendered bone in 1 of 72 views. Vosk crashes if loaded after MediaPipe.

## 2026-11-20 · Interface definition checked

- Compared the team's UART interface definition (2026-11-13) with dev-core and the simulator:
  they still use the older protocol. Differences and results in [Interface definition](interface.md).
- Added the `vorderbeine_runter` pose for the bone approach.
- The Pico emulator speaks the definition's protocol next to the old one: `wheels`, `pose`,
  and a 50 Hz `measurements` packet with raw values. dev-core's old code still works on the
  same port. A malformed UART command no longer stops the simulator.
- Learned: the proposed 50 Hz JSON packet needs 17.5 kB/s, more than 115200 baud carries.
- Learned: the chest ultrasonic sensor does not see the bone, and with the front legs down the
  snout stays 226 mm above the floor, so the dog drives over the bone.

## 2026-11-19 · Iteration 2: legs from the CAD parts

**Built**

- The hardware team's STL files (Grundkörper, Antriebsstütze, linkage, Bein, Rad) are now the
  legs. Each leg is the test setup's four-bar linkage, with real hole distances, 20 mm wheels
  and masses from the part volumes.
- `scripts/build_legs.py` generates the legs from the hole positions, so a CAD change is one
  edit and one command.
- The viewer draws CAD meshes: the sim host sends each mesh once in the scene message.
- Postures re-tuned: positive servo angle now lowers the body; `platz` lowers all four legs.

**Learned** (details in [robot model findings](robot-model.md#findings-so-far))

- The linkage is nearly a parallelogram, so the legs stay upright and the body moves
  75 mm between `auf` and `platz`.
- Without springs the front servos hold half their stall torque standing.
- A large unramped servo jump can snap a leg into its crossed pose; a knee stop prevents it.
- MuJoCo takes mesh mass from the convex hull unless told otherwise (`inertia="exact"`);
  with holes in every part that was 35% too heavy.

**Next**

- Confirm with the hardware team: servo shaft position, which bar goes to which leg hole,
  spring hooks, Zugfeder rate and length, rear wheel design, part material.
- STLs for torso and head once they exist.

## 2026-11-19 · Iteration 1: MuJoCo simulator with browser viewer

**Built**

- Robot model in MuJoCo from the flipchart drawing and the CAD part names. Splayed legs, each
  driven by a servo through a crank and a linkage bar, with tension springs. Driven front wheels,
  rear casters, head and tail servos, camera, IMU, encoders, ultrasonic sensor.
- Pico emulator speaking the core's UART JSON protocol over a virtual serial port.
- Stand-ins for camera, microphone and recognition models, and a runner that starts the real
  core with them.
- Browser viewer (three.js): 3D view, dog's camera with detection boxes, joint torques, springs,
  sensors, UART log, manual driving.
- These docs (MkDocs Material) and ADR 3.

**Learned** (details in [robot model findings](robot-model.md#findings-so-far))

- Rear legs must fold backwards, and stronger servos can tip the dog over.
- Wheels must coast while the legs move, or the servos stall.
- Springs cut the standing servo load from 0.48 to 0.19 Nm.
- The camera needs to tilt down and sit clear of the snout.
- The core's real UART and odometry code works against the simulator unchanged. This also caught
  a framing bug in the simulator's serial port (fixed).

**Next**

- Real dimensions from the CAD model; STL meshes instead of simple shapes.
- Agree with the firmware side what `drive`'s `angle` means.
- Let the core take its devices from outside, then run the full core here.
- Render camera frames so the real YOLO and gesture models can run on them.
- Scenario files (`scenarios/`) for repeatable search runs.
