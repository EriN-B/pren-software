# Pico emulator

`dog_sim_host.pico.PicoFirmware` does in simulation what the Raspberry Pi Pico 2 firmware does
on the robot: it takes the Pi 4's UART commands, drives the servos and the H-bridge, and reports
sensor values back. It doubles as a **reference for the real firmware**: the behaviour below is what
the core expects.

## Wire format

The emulator speaks the binary UART protocol agreed with electronics, as documented in the
report, chapter «Schnittstellen» (`pren-docs`, `docs/deliveries/final_report/chapters/loesungskonzept.typ`).
The core encodes it in `apps/robot/dog-core/src/dog_core/uart_protocol.py`, the emulator in its
copy `apps/sim-host/src/dog_sim_host/uart_frames.py`; both test suites check the same example frames.

- 115200 baud 8N1. Every frame is `0xA5 | type | struct | CRC-8`, little endian, packed.
- Type `0x01` is a command (Pi 4 → Pico), `0x81` telemetry (Pico → Pi 4).
- CRC-8 with polynomial `0x07`, start `0x00`, over type and struct. On a bad CRC or an unknown
  type the reader drops one byte and looks for the next `0xA5`.

### Pi 4 → Pico: commands, every 50 ms, the complete state each time

| Field | Type | Effect |
| --- | --- | --- |
| `speed_left`, `speed_right` | `int16` | wheel speed in 0.1 rpm, forwards positive; both 0 stops |
| `head_tilt` | `int8` | head tilt in 0.5° from neutral, positive **down**, −40° to +50° |
| `flags` | `uint8` | bit 0 `legs_front`, bit 1 `legs_back` (00 auf, 01 sitz, 10 vorderbeine_runter, 11 platz), bit 2 `brav`, bit 3 `signal_found` |
| `seq` | `uint8` | transaction number, +1 with every frame, sent back as `ack_seq` |

`brav` and `signal_found` start when their bit goes from 0 to 1; the core keeps the bit set for
4 frames. Without a valid frame for 0.5 s the emulator stops the wheels (watchdog).

The Pico only regulates two wheel speeds. The core turns speed and steering angle into them
(bicycle model with the wheel-to-caster wheelbase) and turns in place itself, by wheel speeds
against each other until the encoders report the new heading (`dog_core.uart.Uart.rotate`).

### Pico → Pi 4: telemetry, every 50 ms (20 Hz), also at rest

| Field | Type | Meaning |
| --- | --- | --- |
| `dist_left`, `dist_right` | `int16` | signed total travel of the wheel since start (mm), forwards positive; wraps at ±32.7 m |
| `ultrasonic` | `uint16` | last ultrasonic distance (mm); `0xFFFF` when nothing is within 4 m |
| `ack_seq` | `uint8` | `seq` of the last command received |
| `search_button` | `uint8` | 1 = search button pressed (debounced), 0 = not pressed; the simulated robot has no button, always 0 |

A command frame has 10 bytes and a telemetry frame 11, so both directions together carry 420 bytes/s of the 11.5 kB/s that
115200 baud 8N1 carries.

The frame carries no time; the core stamps it on arrival and unwraps the distances. It derives
the heading from the two distances (clockwise, effective track width 0.163 m: turning in place scrubs, so the robot turns less than with the 0.143 m of the CAD). The core stops trusting its
home tracking if no telemetry arrives for 1 s. Inside the core the message is routed as type
`"telemetry"` with `left_distance_m`, `right_distance_m`, `heading_deg`, `ultrasonic_cm`,
`ack_seq` and `search_button`.

### The viewer's commands

The control rail of the viewer still sends the older JSON commands of milestone 3 (`drive` with
speed in cm/s and steering angle in rad, `rotate`, `stop`, postures, `brav`, `signal_found`,
`head_tilt` in rad) over the WebSocket; `PicoFirmware.handle` acts on them for driving the dog by
hand. A frame from the core overrides them only when the core changes something.

## Behaviour the firmware team should check

| Topic | What the emulator does | Status |
| --- | --- | --- |
| Wheel speeds | follow `speed_left` / `speed_right` with a ramp of 0.8 m/s² | assumption |
| Watchdog | 0.5 s without a valid frame, then stop | as agreed |
| Servo speed | 4 rad/s (MG946R class) | from datasheet class |
| H-bridge when idle | **brake** (hold speed 0); **coast** while the leg servos move | needed, see finding 3 in the robot model |
| Emergency stop | wheels braked, motion commands ignored until released | matches the "Not-Aus" input; not reported over UART |

## Talking to it by hand

With the simulator running, any serial tool can play the core, e.g. «Sitz» (seq 1):

```bash
python3 -c "import os; f=os.open('/tmp/pren-uart-pi', os.O_RDWR); os.write(f, bytes.fromhex('a501000000000002013e'))"
```
