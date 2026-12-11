# Pico emulator

`dog_sim_host.pico.PicoFirmware` does in simulation what the Raspberry Pi Pico 2 firmware does
on the robot: it takes the Pi 4's UART commands, drives the servos and the H-bridge, and reports
sensor values back. It doubles as a **reference for the real firmware**: the behaviour below is what
the core expects.

## Wire format

The emulator speaks exactly the UART protocol of the PREN report, chapter 7.6 «Schnittstellen»
(`pren-docs`, `docs/deliveries/milestone_3/chapters/loesungskonzept.typ`), including the
posture `vorderbeine_runter`. The core encodes it in
`JsonUartProtocol` (`apps/robot/dog-core/src/dog_core/uart_protocol.py`).

- 115200 baud 8N1, one compact JSON object per line, ASCII.
- Both directions always send the **complete object**; fields that are not set are `null`.
- Units: speeds in cm/s, distances in cm, angles in rad.

A message with an unknown field or a wrong type is logged and ignored; it never stops the
simulator. Missing fields count as `null`, so the viewer may send only the field it sets.

### Pi 4 → Pico: commands

```json
{"drive":{"speed":22.5,"angle":0.0},"rotate":null,"stop":null,"sitz":null,"platz":null,"auf":null,"vorderbeine_runter":null,"brav":null,"signal_found":null,"head_tilt":null}
```

| Field | Example | Effect |
| --- | --- | --- |
| `drive` | `{"speed": 3, "angle": 0}` | drive at `speed` cm/s with steering `angle` rad; **expires after 0.5 s** unless renewed |
| `rotate` | `1.570796` | turn in place by the angle (rad) using the IMU heading, then stop |
| `stop` | `true` | stop driving and turning |
| `sitz`, `platz`, `auf`, `vorderbeine_runter` | `true` | move the leg servos to that [posture](robot-model.md#postures) |
| `brav` | `true` | wag the tail for 5 s (the core lowers the front legs before, see `perform_brav`) |
| `signal_found` | `true` | shake the head for 5 s |
| `head_tilt` | `0.523599` | absolute head tilt (rad), limited to ±π/4 |

Signs, not yet fixed in 7.6, follow the core: positive `rotate` and `angle` turn **clockwise**
(right), positive `head_tilt` pitches the head **down**.

### Pico → Pi 4: telemetry, every 50 ms (20 Hz), also at rest

```json
{"encoder_odometry":{"left_distance_cm":15.98,"right_distance_cm":15.98},"heading_rad":0.0123,"ultrasonic_cm":18.5,"search_button":false}
```

| Field | Meaning |
| --- | --- |
| `encoder_odometry.left_distance_cm`, `…right_distance_cm` | signed total travel of the left and right wheel since start (cm), forwards positive |
| `heading_rad` | IMU yaw, **clockwise**, 0 to 2π |
| `ultrasonic_cm` | last ultrasonic distance (cm); `null` when nothing is within 4 m |
| `search_button` | debounced state of the button; the simulated robot has none, always `false` |

About 140 bytes per message (up to about 150 with large or negative distances). At 20 Hz
that is at most 3 kB/s of the 11.5 kB/s that 115200 baud 8N1 carries (10 bits per byte), in
each direction. A command object is about 170 bytes; the core renews `drive` every 0.1 s,
so commands stay under 2 kB/s.

The message carries no time; the core stamps it on arrival. The core stops trusting its home
tracking if no telemetry arrives for 1 s. Inside the core the message is routed as type
`"telemetry"` with `left_distance_m`, `right_distance_m`, `heading_deg`, `ultrasonic_cm` and
`search_button`. Speeds stay in cm/s throughout the core, as on the wire.

Not in 7.6 and therefore not sent: emergency stop state, IMU raw values, servo positions.

## Behaviour the firmware team should check

| Topic | What the emulator does | Status |
| --- | --- | --- |
| Meaning of `angle` | steering angle of a bicycle with the wheel-to-caster wheelbase: turn rate = speed · tan(angle) / wheelbase | **assumption, to agree** |
| Signs of `rotate`, `angle`, `heading_rad`, `head_tilt` | clockwise / down positive, as the core uses them | **assumption, 7.6 leaves them open** |
| Turn speed for `rotate` | 90°/s, slowing over the last degrees, done within 2° | assumption |
| Drive timeout | 0.5 s, then stop | as in 7.6 |
| Servo speed | 4 rad/s (MG946R class) | from datasheet class |
| H-bridge when idle | **brake** (hold speed 0); **coast** while the leg servos move | needed, see finding 3 in the robot model |
| Emergency stop | wheels braked, motion commands ignored until released | matches the "Not-Aus" input; not reported over UART (open point in 7.6) |

## Talking to it by hand

With the simulator running, any serial tool can play the core:

```bash
python3 -c "import os; f=os.open('/tmp/pren-uart-pi', os.O_RDWR); os.write(f, b'{\"sitz\":true}\n')"
```
