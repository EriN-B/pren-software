# Robot model

The robot is described in MJCF, MuJoCo's XML format:

- `apps/sim-host/src/dog_sim_host/assets/dog.xml`: the robot
- `apps/sim-host/src/dog_sim_host/assets/scene.xml`: floor, home spot, bone and person; includes `dog.xml`

Axes: **x forwards, y to the dog's left, z up**. Units: metres, kilograms, radians.
The dog starts at home (the origin) facing +x.

!!! warning "Partly placeholder numbers"
    All geometry comes from the team's CAD assembly `Roboterhund-BG-01.stl`. Masses, motor
    strengths and the tail are still guesses. Every assumption is listed below. After a
    change, run `uv run pytest apps/sim-host` and update this page.

## From the CAD to the model

`apps/sim-host/scripts/build_dog.py` reads `assets/meshes/STL/Roboterhund-BG-01.stl` (the
whole robot in one file, millimetres, standing in `auf`, x forwards, z up), splits it into
connected pieces, sorts them into the parts that move against each other and writes one STL
per part into `assets/meshes/dog/`, each in its own body frame. It also writes the mesh list
and the body tree between the `meshes:` and `parts:` markers in `dog.xml`.

**Hitbox:** every part collides with the world through its own mesh. MuJoCo uses the convex
hull of a mesh for contacts, so hollows (between the legs, under the body) are filled in.
Dog parts never collide with each other.

| CAD part | In `dog.xml` | Source |
| --- | --- | --- |
| Body, Raspberry Pi, mounting plates, leg servos, lower neck bracket | `torso` mesh, 350 × 100 × 95 mm, **2.0 kg (assumed)** | CAD |
| Head with ears, eyes, upper neck bracket | `head` body on the neck bracket's axle: `neck` hinge (z axis, 0.4 Nm) and `neck_tilt` hinge (y axis, pitch, 1.0 Nm, −0.62 to 0.85 rad), **0.25 kg (assumed)** | CAD; pan servo not in the CAD, same axle assumed |
| Kamera-Modul | `eye` camera in the middle of the snout's front face, 0.26 m above the floor, 41° vertical field of view (640 × 480 is a 4:3 crop, about 53° horizontal), tilted 20° down | CAD position; Raspberry Pi Camera Module 3 (IMX708, f 4.74 mm, 66° × 41° at 16:9) |
| Servo-Schwanz | `tail` hinge, position servo 0.2 Nm, capsule | **PLACEHOLDER**, not in the CAD yet |
| MG946R | `servo_*` hinge + position actuator `hip_*`, 1.3 Nm, kp 25 | datasheet |
| Drive strut | `crank_*`, turned by the servo, 77.4 mm between holes | CAD |
| Linkage | `linkage_*` on the hip axle (`hip_*` joint), 68.0 mm | CAD |
| Leg | `leg_*` on the `knee_*` joint, joints 30.8 mm apart, wheel axle at its foot | CAD |
| DC gear motor | `motor_*` on the front legs, **0.1 kg (assumed)** | CAD |
| Front wheels | `wheel_left` / `wheel_right`, r = 40 mm, mesh contact; velocity actuators, 0.6 Nm | CAD |
| Rear wheels | `omni_rear_*`: the CAD's wheel is drawn (it shows a plain wheel); a ring of 24 invisible free rollers (r 8 mm, axes along the rim) touches the floor, so it rolls forwards and slips sideways | omni wheels decided 2026-12-04; roller count and width assumed |
| Encoder links/rechts | `encoder_left` / `encoder_right` sensors on the wheel joints | distance = angle × radius |
| IMU | `imu_orientation`, `imu_gyro`, `imu_accel` on the `imu` site | heading reported clockwise |
| Ultraschallsensor | `sonar` rangefinder in the chest, on the front edge of the ledge under the chest plate, about 131 mm above the floor when standing, tilted 45° down: the bare floor reads about 185 mm, the bone 120 to 150 mm | not in the CAD; position and angle assumed, the CAD model can be adapted |

Leg parts get their mass from the volume of their convex hull at 1250 kg/m³ (3D printed
PLA, assumed): drive strut 30 g, linkage 22 g, leg 84 g (front, without motor) / 59 g
(rear), wheel 94 g. The whole dog weighs 3.4 kg.

Main sizes: 419 mm from rear to snout, 363 mm high, wheelbase 227 mm, track 143 mm.

### The leg mechanism

Each leg is a four-bar linkage. Front legs (the rear legs are mirrored front to back),
points in the CAD's millimetres (x, z):

```
  torso
   ● servo shaft S (-200.1, 37.2) ── drive strut 77.4 ──● B (-252.0, -20.6)
   ● hip axle    H (-220.4, 61.9) ── linkage 68.0 ──────● A (-262.4,   8.4)
                                                          leg: A, B and the
                                                          wheel axle W (-230.3, -80.5)
```

The servo angle 0 is the CAD pose (`auf`); positive lowers the body. The holes were
measured from the STL; the points are at the top of `build_dog.py`. After a CAD change,
replace the STL and run:

```bash
uv run python apps/sim-host/scripts/build_dog.py
```

The script checks that it finds 4 wheels, 2 motors, 4 legs, 4 drive struts, 4 linkages and
the 7 head pieces; if the CAD changes a lot, its sorting rules (`classify`) need a look.

## Postures

Servo angles relative to `auf`; positive lowers the body. They live in `pico.py` (`POSTURES`).
The servo range in `dog.xml` is −0.6 to 0.8 rad.

| Posture | Front | Rear | Torso height | Servo load front / rear (of 1.3 Nm) |
| --- | --- | --- | --- | --- |
| `auf` | 0 | 0 | 0.159 m | 0.38 / 0.28 Nm |
| `sitz` | 0 | +0.7 | rear lowered, nose up 13° | 0.21 / 0.55 Nm |
| `platz` | +0.75 | +0.75 | 0.107 m | 0.51 / 0.36 Nm |
| `vorderbeine_runter` | +0.75 | 0 | nose down 15° | 0.68 Nm front |

## Findings so far

These come from the mechanics, not from exact numbers.

From the CAD assembly (iteration 3):

1. **No springs.** The CAD has no tension springs, so the model has none. The servos still
   hold `auf` at under a third of their stall torque; `vorderbeine_runter` needs half.
2. **The camera sits lower.** In the snout it is 0.26 m above the floor (before: 0.42 m).
   Tilted 20° down, it sees a standing person at 2 m only up to about 0.4 m; tilting the
   head up shows more.

From the CAD legs of the test setup (iteration 2), still true:

3. **A leg can snap through.** If the servo jumps a large angle at once, the four-bar can
   flip into its crossed pose and stay there. The model has a knee stop at 80° and the
   emulated Pico ramps the servos; the real leg may want a mechanical stop too.

From the first, drawing-based model (iteration 1), still true:

4. **Let the wheels coast while the legs move.** When the legs move, the wheels have to roll.
   With the H-bridge braking, the servos stall. The emulated Pico coasts while the leg
   servos move and brakes otherwise.
5. **Turning in place pivots around the driven front axle**, not the body centre.
6. **A camera looking straight ahead misses the floor near the dog.** Tilted 20° down, it
   sees the floor from about 0.3 m. In the eye socket, the snout hid a quarter of the image.

## The world

`scene.xml` holds the floor, the home spot, the bone and the person, made to look like the
competition so the core's detector works on the rendered images (see
[core integration](core-integration.md#findings-for-the-core-team)):

- **Bone**: the scan of a real bone (`meshes/STL/Knochen.stl`, 685,000 triangles, 29 cm).
  `scripts/prepare_bone.py` lays it flat, scales it to the competition bone's 21 cm and
  reduces it to `Knochen_sim.stl` (4,000 triangles). White, slightly glossy.
- **Floor**: the playing field's dark, glossy, scratched linoleum, colour measured from a photo
  of the taped field; `floor.png` is made by `scripts/make_floor_texture.py`.
- **Light**: a bright headlight and a light sky, like an indoor room.
- **Field** (photo of the taped field and task drawing): the dog starts in a 20 × 50 cm start
  field in the middle of a taped circle of 1.5 m radius (the interaction area). The search
  area is a 30° segment with its tip at the dog, behind it: two tape lines from the circle to
  5 m, where the outer pylons stand; two inner pylons stand where the lines meet the circle. The circle is open between the lines; there is no far arc.
  White tape, 5 cm. `scripts/build_field.py` generates it into `scene.xml`.
- **Person**: for the dog's camera a full-length photo of a real person, 1.80 m, cut out of
  ["Mads Thimmer"](https://www.flickr.com/photos/14895421@N00/6805757378) by Innovation Lab
  (CC BY 2.0) into `person.png`. It always turns to face the camera that draws it (the dog's,
  or yours in the viewer), so its edge never shows. The dog does not bump into it.
- **Viewer-only marker** (geom group 4): the home disk. It is not on the real floor, so the
  dog's camera does not render it.

```bash
uv run --no-project --with trimesh --with fast-simplification python apps/sim-host/scripts/prepare_bone.py
```

```bash
.venv-core/bin/python apps/sim-host/scripts/make_floor_texture.py
```

```bash
.venv/bin/python apps/sim-host/scripts/build_field.py
```

## Changing the model

- Open `dog.xml` in MuJoCo's own viewer to look at it alone: `uv run python -m mujoco.viewer --mjcf apps/sim-host/src/dog_sim_host/assets/scene.xml`.
- Every geom is drawn by the browser automatically. New parts need no viewer change.
- Wheel radius, track width and wheelbase are read from the model by the Pico emulator.
- Robot geometry: replace `Roboterhund-BG-01.stl` and run `scripts/build_dog.py`; do not
  edit the generated blocks in `dog.xml`.
