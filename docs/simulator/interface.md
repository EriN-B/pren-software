# Interface definition vs. simulator

The UART protocol between Pi 4 and Pico 2 is defined in the PREN report, chapter 7.6
«Schnittstellen» (`pren-docs`, branch `docs/milestone-3`,
`docs/deliveries/milestone_3/chapters/loesungskonzept.typ`). Since 2026-12-11 the simulator's
Pico emulator and the core both speak **exactly that protocol**, see the
[Pico emulator wire format](pico-emulator.md#wire-format).

It replaces two earlier variants:

- the team's [interface definition of 2026-11-13](../reference/PREN1%20-%202026-11-13%20Schnittstellendefinition.pdf)
  (raw data up: `wheels` in mm/s, `pose` codes, a 50 Hz `measurements` packet with IMU, encoder
  angles and servo positions). That packet did not fit on the wire (about 350 bytes at 50 Hz is
  17.5 kB/s, the link carries 11.5 kB/s). 7.6 keeps no part of it.
- the core's old protocol (`{"command": ...}` with m/s and degrees, `odometry` with
  `left_distance_m` and `heading_deg`). Of it only the posture `vorderbeine_runter` stays, as
  an addition to 7.6.

Still open in 7.6 (and assumed in the simulator): the signs of the angles, the meaning of the
steering angle, the emergency stop in the telemetry, and `heading_rad` without the IMU.

## Open questions, tried in the simulator

These use the current, partly placeholder model: legs from CAD, torso and head from the drawing.

**Does the ultrasonic sensor see the bone?** No. Mounted on the chest at 224 mm and looking
straight ahead, its beam passes over the bone at every distance. With the front legs down the
dog tilts 12° nose down and the beam hits the floor about 0.7 m ahead, so it mostly measures
the floor. It saw the bone at only one distance (0.5 m). The simulator models a single ray; a
real sensor's cone of about 15° reaches the floor even sooner. The camera has to stay the main
source, as the definition expects.

Since 2026-12-11 the sensor sits in the chest again, about 131 mm up, but tilted 45° down:
the beam meets the floor about 13 cm ahead (reading about 185 mm) and the bone reads 120 to
150 mm, so the search stops on a reading of 160 mm or less.

**How far does the dog tilt with the front legs down?** 12° nose down at the servo limit.
The torso's lowest edge drops from 189 mm to 110 mm and the camera from 398 mm to 282 mm. The
front servos hold 0.45 Nm (of 1.3 Nm).

**Can the snout touch the bone?** Not with the current head. With the front legs fully down
the lowest point of the snout is still 226 mm above the floor, and the bone fits under the
torso, so the dog drives over it. The leg travel (75 mm) comes from the CAD parts; the head is
still the drawing's box. A snout-first approach needs a head that tilts down or reaches much
lower, or the touch has to be detected differently (button, camera).

**From which distance should the dog lower its legs?** Still open: it needs the core's
approach behaviour. The pose and slow driving in it work (`test_vorderbeine_runter_tilts_nose_down_and_still_drives`).
