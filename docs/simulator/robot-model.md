# Robot model

The robot is described in MJCF, MuJoCo's XML format:

- `apps/sim-host/src/dog_sim_host/assets/dog.xml`: the robot
- `apps/sim-host/src/dog_sim_host/assets/scene.xml`: floor, home spot, bone and person; includes `dog.xml`

Axes: **x forwards, y to the dog's left, z up**. Units: metres, kilograms, radians.
The dog starts at home (the origin) facing +x.

!!! warning "Partly placeholder numbers"
    Body, legs and head come from the team's NX assembly (`Roboterhund-BG-01`, STEP export
    of 2026-12-04). Masses, the springs, the wheels (still a placeholder disc in CAD) and the
    camera position are still assumptions; every one is listed below. After a change, run
    `uv run pytest apps/sim-host` and update this page.

## From the CAD to the model

The NX assembly is exported as STEP (`CAD-Modelle/STL/Roboterhund-BG-01_1.stp` in the team
folder). Two scripts turn it into the model:

```bash
# once per CAD change: one STL per part (part frame, mm) + where every part sits
uv run --no-project --with cadquery-ocp python apps/sim-host/scripts/import_cad.py path/to/Roboterhund-BG-01_1.stp
# builds legs, body and head in dog.xml from assets/cad_layout.json
uv run python apps/sim-host/scripts/build_legs.py
```

`import_cad.py` writes the meshes to `assets/meshes/STL/cad/` and `assets/cad_layout.json`:
the placement of every part instance and, per leg, the joint points found from the axle
holes (hip, servo, both leg joints, wheel axle). `build_legs.py` puts every part exactly where
the assembly has it; the CAD pose is servo angle 0 (`auf`). The dog's frame is the centre of
the body (Grundkörper with lid).

| CAD part | In `dog.xml` | Source |
| --- | --- | --- |
| Grundkörper, Grundkörper_Deckel | drawn from the meshes; `torso` box 350 × 100 × 95 mm for contacts, 2.0 kg | CAD; mass (battery, Pi, electronics) guessed |
| Kopf-bg-01 (kopf, kopf_gelenk, LED_Matrix_Mockup) | `head` body on the joint parts: `neck` hinge (z axis, 0.4 Nm), `neck_tilt` (y axis, 1.0 Nm, −0.35 to 0.85 rad); box 130 × 70 × 118 mm, 0.3 kg | CAD; mass guessed |
| Kamera-Modul | `eye` camera on top of the snout tip, 48.8° vertical field of view, tilted 20° down | not in CAD yet: position assumed |
| Servo-Schwanz | `tail` hinge, position servo 0.2 Nm | drawing (not in CAD yet) |
| Beinhalter (+ mirror) | `plate_*`, fixed to the body | CAD |
| MG946R | `servo_case_*` (drawn), `servo_*` hinge + position actuator `hip_*`, 1.3 Nm, kp 25 | CAD position; datasheet torque |
| Antriebshebel | `crank_*`, turned by the servo, 75.2 mm between holes | CAD |
| linkage (+ mirror) | `linkage_*` on the hip axle (`hip_*` joint), 68.0 mm | CAD |
| Bein_vorne (+ mirror), Bein_hinten | `leg_*` on the `knee_*` joint, joints at 0 / 30.8 mm, wheel axle at 94.5 mm | CAD |
| Dc_Motor_Mockup | `motor_*` on the front legs | CAD (mockup volume gives the mass) |
| Rad_Placeholder | `wheel_left` / `wheel_right` on the front legs, r = 40 mm, 15 mm wide; velocity actuators, 0.6 Nm | wheel size: team decision 2026-12-04; CAD only has a placeholder disc |
| Rear wheels | omni wheels: `omni_rear_*` passive wheel (free hinge) with a ring of 24 free rollers (r 8 mm, axes along the rim) | omni wheels decided 2026-12-04, not in CAD yet; roller count and width assumed |
| Zugfeder | `spring_*` tendons between linkage and leg, 600 N/m, pull above 20 mm | not in the new CAD; hooks (middle of the linkage, 20 mm above the leg's top joint) and stiffness assumed |
| Encoder links/rechts | `encoder_left` / `encoder_right` sensors on the wheel joints | distance = angle × radius |
| IMU | `imu_orientation`, `imu_gyro`, `imu_accel` on the `imu` site | heading reported clockwise |
| Ultraschallsensor | `sonar` rangefinder on the chest | shown in the viewer only |

Left out: the Raspberry Pi (134,000 triangles of connectors) and the servo horns. The Pi's
mass is part of the torso's 2.0 kg.

Masses of the printed CAD parts come from their volume at 1250 kg/m³ (PLA, full infill,
assumed). The whole dog weighs 3.4 kg in the model.

Main dimensions from CAD: wheelbase 227 mm, track 155 mm (wheel centres), 419 × 170 × 363 mm
overall, torso centre 0.161 m above the floor standing.

### The leg mechanism

Each leg is a four-bar linkage on its Beinhalter, as in the CAD assembly:

```
  plate (fixed to the body)
   ● hip axle ─── linkage 68.0 ───● leg, top joint
   │ 30 mm                        │ leg 30.8 mm between joints
   ● servo ─── drive lever 75.2 ──● leg, lower joint
                                  │
                                  │ leg continues to 94.5 mm
                                  ◎ wheel (r 40 mm)
```

The two ground pivots sit 30 mm apart and the leg's two joints 30.8 mm apart, so the
linkage is close to a parallelogram: the leg keeps its angle while the servo raises or lowers
the body. The levers point backwards on the front legs and forwards on the rear legs, so the
servo joint axis is +y at the front and −y at the rear (positive always lowers the body).
The front-right leg sits 1.5 mm off its mirror image in the CAD; the model takes it as it is.

## Postures

Servo angles relative to `auf`; positive lowers the body. They live in `pico.py` (`POSTURES`).
The servo range in `dog.xml` is −0.6 to 0.8 rad.

| Posture | Front | Rear | Torso height | Servo load front / rear (of 1.3 Nm) |
| --- | --- | --- | --- | --- |
| `auf` | 0 | 0 | 0.161 m | 0.38 / 0.01 Nm |
| `sitz` | 0 | +0.7 | rear lowered, nose up 11° | 0.12 / 0.23 Nm |
| `platz` | +0.75 | +0.75 | 0.113 m | 0.51 / 0.04 Nm |
| `vorderbeine_runter` | +0.75 | 0 | nose down 15° | 0.73 Nm front |

## Findings so far

These come from the mechanics, not from exact numbers.

From the CAD assembly (iteration 3):

1. **The front legs carry the load.** Standing, the front servos hold 0.38 Nm and the rear
   ones almost nothing; `vorderbeine_runter` needs 0.73 Nm per front servo, more than half
   the stall torque. The head and the drive motors sit at the front.
2. **Raising above `auf` is hard.** At −0.6 rad the servos reach their 1.3 Nm limit. No
   posture uses it.
3. **The dog drifts about 5° per metre to the right** when told to drive straight, at
   0.1 m/s as at 0.5 m/s. Likely cause: the front-right leg is 1.5 mm off its mirror image
   in the CAD. The core corrects with its heading control; worth checking in the CAD.

From the earlier models, still true:

4. **A leg can snap through.** If the servo jumps a large angle at once, the four-bar can
   flip into its crossed pose. The model has a knee stop at 80° and the emulated Pico ramps
   the servos; the real leg may want a mechanical stop too.
5. **Let the wheels coast while the legs move.** With the H-bridge braking, the servos
   stall. The emulated Pico coasts while the leg servos move and brakes otherwise.
6. **Turning in place pivots around the driven front axle**, not the body centre.
7. **A camera looking straight ahead misses the floor near the dog.** Tilted 20° down, it
   sees the floor from about 0.3 m.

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
  5 m, where the pylons stand. The circle is open between the lines; there is no far arc.
  White tape, 5 cm. `scripts/build_field.py` generates it into `scene.xml`.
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
- Legs, body meshes and head meshes: edit `scripts/build_legs.py` (or re-import the CAD),
  not the generated blocks in `dog.xml`.
- A new CAD part: add its name prefix and role to `ROLES` in `scripts/import_cad.py`,
  re-import and rebuild. The viewer draws it without changes.
