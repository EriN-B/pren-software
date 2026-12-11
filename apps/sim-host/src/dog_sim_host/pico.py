"""Emulates the Raspberry Pi Pico 2 firmware: UART commands in, motors and telemetry out.

The real Pico and the Pi 4 speak the UART protocol of the PREN report, chapter 7.6
«Schnittstellen», plus the posture command `vorderbeine_runter`: 115200 Baud 8N1, one compact JSON object per line, the complete
object in both directions, null for every field that is not set. Units are cm/s, cm
and rad. This module does the same against the simulated robot, so the core cannot
tell the difference.

Commands (Pi to Pico), every field of `COMMANDS` in every message:

| field          | example                       | effect                                   |
| -------------- | ----------------------------- | ---------------------------------------- |
| `drive`        | `{"speed": 3, "angle": 0}`    | drive at speed (cm/s) with steering angle (rad); expires after `DRIVE_TIMEOUT` |
| `rotate`       | `1.570796`                    | turn in place by the angle (rad) using the IMU heading, then stop |
| `stop`         | `true`                        | stop driving and turning (ramps down)    |
| `sitz` / `platz` / `auf` / `vorderbeine_runter` | `true` | move the leg servos to that posture |
| `brav`         | `true`                        | wag the tail                             |
| `signal_found` | `true`                        | shake the head                           |
| `head_tilt`    | `0.523599`                    | absolute head tilt (rad), limited to ±π/4 |

Signs follow dog-core: positive `rotate` and `angle` turn clockwise (right), positive
`head_tilt` pitches the head down. 7.6 does not fix them yet.

Telemetry (Pico to Pi) every 50 ms, also when standing still, see `telemetry`:
``{"encoder_odometry": {"left_distance_cm", "right_distance_cm"}, "heading_rad",
"ultrasonic_cm", "search_button"}``.

Wheel speeds never jump: like a motor driver with a ramp, each wheel's speed changes by
at most `WHEEL_ACCEL`, so starting, stopping and turning are smooth. Only the
emergency stop cuts the wheels at once.
"""

import logging
import math
from collections import deque

from dog_sim_host.world import World

log = logging.getLogger(__name__)

#: Leg servo targets in radians per posture. 0 = auf, legs nearly stretched;
#: positive lowers the body. Sitz lowers the rear, platz lowers everything,
#: vorderbeine_runter lowers the front (before brav and for the bone approach).
#: Within the servo range in dog.xml (-0.6 to 0.8); see robot-model docs for the loads.
POSTURES = {
    "auf": {"front": 0.0, "rear": 0.0},
    "sitz": {"front": 0.0, "rear": 0.7},
    "platz": {"front": 0.75, "rear": 0.75},
    "vorderbeine_runter": {"front": 0.75, "rear": 0.0},
}
#: Every field of a command object, in the order the Pico acts on them (report 7.6).
COMMANDS = (
    "stop",
    "drive",
    "rotate",
    "sitz",
    "platz",
    "auf",
    "vorderbeine_runter",
    "brav",
    "signal_found",
    "head_tilt",
)
HEAD_TILT_LIMIT = math.pi / 4  # rad; report 7.6
SONAR_RANGE = 4.0  # m; HC-SR04 class sensor, beyond it the Pico reports no distance
SERVO_SPEED = 4.0  # rad/s; hobby servos move about 60 degrees in 0.15-0.25 s
DRIVE_TIMEOUT = 0.5  # s; the dog stops if the core stops sending drive commands
WHEEL_ACCEL = 0.8  # m/s^2 per wheel; 0 to DRIVE_SPEED (0.225 m/s) in about 0.3 s
TURN_RATE = math.radians(90)  # rad/s for rotate
TURN_TOLERANCE = 2.0  # degrees
TRICK_SECONDS = 5.0  # how long brav and signal_found move tail or head


class PicoFirmware:
    """The Pico's job, done in simulation.

    Call `handle` for each incoming UART command, `control` before every physics
    step, and `telemetry` whenever the Pico would report its sensors (every 50 ms).

    Args:
        world: The simulated world whose actuators this firmware drives.
    """

    def __init__(self, world: World) -> None:
        self.world = world
        model = world.model
        # Geometry is read from dog.xml so the model stays the single source of truth.
        # The wheel is a mesh: MuJoCo stores its half-sizes, the largest is the radius.
        self.wheel_radius = float(max(model.geom("wheel_left").size))
        self.track_width = abs(
            world.data.body("wheel_left").xpos[1]
            - world.data.body("wheel_right").xpos[1]
        )
        self.wheelbase = abs(
            world.data.body("wheel_left").xpos[0]
            - world.data.body("omni_rear_left").xpos[0]
        )
        self._wheels = [model.actuator(n).id for n in ("wheel_left", "wheel_right")]
        self._wheel_gain = float(model.actuator_gainprm[self._wheels[0], 0])
        self._servo_joints = [
            f"servo_{end}_{side}"
            for end in ("front", "rear")
            for side in ("left", "right")
        ]
        self.posture = "auf"
        self.emergency_stop = False
        #: Last messages received, newest last, for the viewer's UART log.
        self.log: deque[dict] = deque(maxlen=12)
        self._servo = {name: 0.0 for name in ("front", "rear")}
        tilt_id = model.actuator("neck_tilt").id
        self._head_tilt_range = (
            float(model.actuator_ctrlrange[tilt_id, 0]),
            float(model.actuator_ctrlrange[tilt_id, 1]),
        )
        self._head_tilt = 0.0
        self._head_tilt_target = 0.0
        self._drive: tuple[float, float, float] | None = None  # m/s, rad, time
        self._turn_target: float | None = None  # clockwise heading in degrees
        #: Ramped wheel surface speeds in m/s, left and right; follow `_motion`.
        self._wheel_speed = [0.0, 0.0]
        self._wag_until = 0.0
        self._shake_until = 0.0

    def handle(self, message: dict) -> None:
        """Act on one command object of report 7.6 from the core (or the viewer).

        Missing fields count as null. Every field that is set is acted on, in the
        order of `COMMANDS`.

        Raises:
            KeyError, ValueError, TypeError: A field is unknown or has the wrong type.
        """
        if not isinstance(message, dict):
            raise TypeError("a command must be a JSON object")
        unknown = set(message) - set(COMMANDS)
        if unknown:
            raise KeyError(f"unknown command fields {sorted(unknown)}")
        self.log.append(message)
        now = self.world.time
        fields = {name: message.get(name) for name in COMMANDS}
        flags = ("stop", "sitz", "platz", "auf", "vorderbeine_runter", "brav")
        for name in (*flags, "signal_found"):
            if fields[name] is not None and not isinstance(fields[name], bool):
                raise TypeError(f"{name} must be true, false or null")
        if (
            fields["stop"]
            or fields["drive"] is not None
            or fields["rotate"] is not None
        ):
            self._drive = self._turn_target = None
        if fields["drive"] is not None:
            drive = fields["drive"]
            speed, angle = _number(drive["speed"]) / 100, _number(drive["angle"])
            self._drive = (speed, angle, now)
        if fields["rotate"] is not None:
            turn = math.degrees(_number(fields["rotate"]))
            self._turn_target = (self.world.heading_cw() + turn) % 360
        for posture in POSTURES:
            if fields[posture]:
                self.posture = posture
        if fields["brav"]:
            self._wag_until = now + TRICK_SECONDS
        if fields["signal_found"]:
            self._shake_until = now + TRICK_SECONDS
        if fields["head_tilt"] is not None:
            low, high = self._head_tilt_range
            low, high = max(low, -HEAD_TILT_LIMIT), min(high, HEAD_TILT_LIMIT)
            self._head_tilt_target = max(low, min(high, _number(fields["head_tilt"])))

    def control(self) -> None:
        """Set every actuator target for the next physics step."""
        data, now = self.world.data, self.world.time
        step = SERVO_SPEED * self.world.model.opt.timestep
        legs_moving = any(
            abs(self._servo[leg] - target) > 1e-6
            for leg, target in POSTURES[self.posture].items()
        ) or any(abs(data.joint(name).qvel[0]) > 0.05 for name in self._servo_joints)
        for leg, target in POSTURES[self.posture].items():
            # Servos move at a limited speed instead of jumping to the target.
            current = self._servo[leg]
            self._servo[leg] = current + max(-step, min(step, target - current))
        data.actuator("hip_front_left").ctrl = self._servo["front"]
        data.actuator("hip_front_right").ctrl = self._servo["front"]
        data.actuator("hip_rear_left").ctrl = self._servo["rear"]
        data.actuator("hip_rear_right").ctrl = self._servo["rear"]
        wag = now < self._wag_until
        shake = now < self._shake_until
        self._head_tilt += max(
            -step, min(step, self._head_tilt_target - self._head_tilt)
        )
        data.actuator("tail").ctrl = 0.7 * math.sin(now * 18) if wag else 0.0
        data.actuator("neck").ctrl = 0.5 * math.sin(now * 12) if shake else 0.0
        data.actuator("neck_tilt").ctrl = self._head_tilt

        speed, turn_cw = self._motion(now)
        offset = turn_cw * self.track_width / 2
        targets = (speed + offset, speed - offset)
        if self.emergency_stop:
            self._wheel_speed = [0.0, 0.0]  # the emergency stop does not ramp
        else:
            # Ramp each wheel towards its target, as a motor driver would.
            ramp = WHEEL_ACCEL * self.world.model.opt.timestep
            self._wheel_speed = [
                current + max(-ramp, min(ramp, target - current))
                for current, target in zip(self._wheel_speed, targets)
            ]
        # H-bridge: coast while the legs move, so the wheels roll as the legs spread
        # (braked, the servos stall); otherwise hold the wheel speed, which brakes at 0.
        rolling = any(self._wheel_speed) or speed or turn_cw
        coast = legs_moving and not (rolling or self.emergency_stop)
        self._set_wheel_gain(0.0 if coast else self._wheel_gain)
        left, right = self._wheel_speed
        data.actuator("wheel_left").ctrl = left / self.wheel_radius
        data.actuator("wheel_right").ctrl = right / self.wheel_radius

    def _set_wheel_gain(self, gain: float) -> None:
        """Velocity-control gain of both wheel motors; zero lets them coast."""
        model = self.world.model
        for actuator in self._wheels:
            model.actuator_gainprm[actuator, 0] = gain
            model.actuator_biasprm[actuator, 2] = -gain

    def telemetry(self) -> dict:
        """The telemetry the Pico sends every 50 ms (report 7.6, «UART-Telemetrie»).

        Encoders are the signed distance each front wheel has rolled (cm), the heading
        is the IMU yaw, clockwise in rad within [0, 2π). The ultrasonic distance is
        null when the sensor sees nothing within `SONAR_RANGE`. The simulated robot
        has no search button, so it is never pressed.
        """
        world = self.world
        distance = float(world.sensor("sonar")[0])  # -1 when the ray hits nothing
        heading = round(math.radians(world.heading_cw()) % math.tau, 4)
        if heading >= math.tau:  # 2π itself after rounding: that is 0
            heading = 0.0
        return {
            "encoder_odometry": {
                "left_distance_cm": round(
                    float(world.sensor("encoder_left")[0]) * self.wheel_radius * 100, 2
                ),
                "right_distance_cm": round(
                    float(world.sensor("encoder_right")[0]) * self.wheel_radius * 100, 2
                ),
            },
            "heading_rad": heading,
            "ultrasonic_cm": round(distance * 100, 1)
            if 0 <= distance <= SONAR_RANGE
            else None,
            "search_button": False,
        }

    def reset_with_world(self) -> None:
        """Reset the world and this firmware together.

        The encoders restart at zero, so a running core loses its home tracking:
        restart the core after a reset.
        """
        self.world.reset()
        self.__init__(self.world)

    @property
    def status(self) -> dict:
        """What the Pico is doing, for the viewer."""
        speed, turn = self._motion(self.world.time)
        return {
            "posture": self.posture,
            "emergency_stop": self.emergency_stop,
            "speed": round(speed, 3),
            "turn_rate_deg": round(math.degrees(turn), 1),
            "turning_to": self._turn_target,
            "log": list(self.log),
        }

    def _motion(self, now: float) -> tuple[float, float]:
        """Forward speed in m/s and clockwise turn rate in rad/s right now."""
        if self.emergency_stop:
            return 0.0, 0.0
        if self._turn_target is not None:
            error = (self._turn_target - self.world.heading_cw() + 180) % 360 - 180
            if abs(error) <= TURN_TOLERANCE:
                self._turn_target = None
                return 0.0, 0.0
            # Slow down over the last degrees so the turn does not overshoot.
            rate = min(TURN_RATE, math.radians(abs(error)) * 3)
            return 0.0, math.copysign(rate, error)
        if self._drive is not None:
            speed, angle, since = self._drive
            if now - since <= DRIVE_TIMEOUT:
                # Assumption: angle is a steering angle, like a bicycle with this wheelbase.
                return speed, speed * math.tan(angle) / self.wheelbase
            self._drive = None
        return 0.0, 0.0


def _number(value: object) -> float:
    """A finite JSON number; bools and strings are refused."""
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
    ):
        raise ValueError(f"not a finite number: {value!r}")
    return float(value)
