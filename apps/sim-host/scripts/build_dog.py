"""Build the dog in dog.xml from the team's CAD assembly Roboterhund-BG-01.stl.

The STL is the whole robot in one file, in millimetres, standing in its auf pose with x
forwards and z up. This script splits it into the parts that move against each other,
writes one STL per part into ``assets/meshes/dog`` (in that part's own body frame) and
rewrites the block between ``parts:begin`` and ``parts:end`` in dog.xml, plus the dog's
start height.

Moving parts, per leg (a four-bar linkage on the servo):

    servo shaft S ── drive strut (crank) ──● B
    hip axle    H ── linkage ──────────────● A
    leg: joints A and B, wheel axle W at its foot; the front legs carry the gear motor

Head: on the neck bracket's axle (tilt) with the pan servo below it.

Run after a CAD change, then the tests:

    uv run python apps/sim-host/scripts/build_dog.py
    uv run pytest apps/sim-host
"""

import math
import re
import struct
from pathlib import Path

import numpy as np

ASSETS = Path(__file__).parents[1] / "src/dog_sim_host/assets"
SOURCE = ASSETS / "meshes/STL/Roboterhund-BG-01.stl"
PARTS = ASSETS / "meshes/dog"
DOG_XML = ASSETS / "dog.xml"

# Points in the STL's own millimetres (x forwards, z up), measured from its holes.
# Joints of the front legs in the x/z plane; the rear legs are the mirror image about
# BODY_X. All joint axes point along y.
BODY_X = -343.625  # halfway between front and rear legs
BODY_Y = 763.8  # middle of the torso
BODY_Z = 39.4  # middle of the torso box
FLOOR_Z = -120.51  # bottom of the wheels
FRONT = {
    "S": (-200.1, 37.2),  # servo shaft (horn of the drive strut)
    "H": (-220.42, 61.91),  # hip axle (linkage on the plate)
    "A": (-262.41, 8.37),  # linkage - leg
    "B": (-251.95, -20.6),  # drive strut - leg
    "W": (-230.32, -80.51),  # wheel axle
}
NECK = (-194.21, 105.91)  # axle of the neck bracket (x, z)
# Camera: in the snout, at the middle of its front face.
SNOUT_FRONT = (-99.2, 137.9)  # x, z
SONAR = (
    -170.0,
    12.0,
)  # x, z: in the chest, on the front edge of the ledge under the chest plate
SONAR_TILT_DEG = 45  # down from horizontal; dog-core SONAR_TILT_DEG must match
WHEEL_RADIUS = 40.0
# Rear omni wheels: the STL draws a plain wheel; contact is a ring of free rollers.
ROLLERS = 24
ROLLER_RING = 0.032  # m, axle to roller axis
ROLLER_HALF = 0.005  # m


def read_stl(path: Path) -> np.ndarray:
    """Triangles of a binary STL, shape (n, 3, 3)."""
    data = path.read_bytes()
    (count,) = struct.unpack("<I", data[80:84])
    rows = np.frombuffer(
        data[84 : 84 + 50 * count],
        dtype=np.dtype([("n", "<3f4"), ("v", "<9f4"), ("a", "<u2")]),
    )
    return rows["v"].reshape(-1, 3, 3).astype(np.float64)


def write_stl(path: Path, triangles: np.ndarray) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = np.zeros(
        len(triangles), dtype=np.dtype([("n", "<3f4"), ("v", "<9f4"), ("a", "<u2")])
    )
    a, b, c = triangles[:, 0], triangles[:, 1], triangles[:, 2]
    normal = np.cross(b - a, c - a)
    length = np.linalg.norm(normal, axis=1, keepdims=True)
    rows["n"] = np.divide(normal, length, out=np.zeros_like(normal), where=length > 0)
    rows["v"] = triangles.reshape(-1, 9)
    path.write_bytes(
        b"build_dog.py".ljust(80) + struct.pack("<I", len(rows)) + rows.tobytes()
    )


def components(triangles: np.ndarray) -> list[np.ndarray]:
    """Split a triangle soup into connected pieces (shared vertices)."""
    vertices, index = np.unique(
        np.round(triangles.reshape(-1, 3), 4), axis=0, return_inverse=True
    )
    faces = index.reshape(-1, 3)
    parent = np.arange(len(vertices))

    def find(i: int) -> int:
        root = i
        while parent[root] != root:
            root = parent[root]
        while parent[i] != root:
            parent[i], i = root, parent[i]
        return root

    for a, b, c in faces:
        ra = find(a)
        parent[find(b)] = ra
        parent[find(c)] = ra
    roots = np.array([find(i) for i in range(len(vertices))])[faces[:, 0]]
    return [triangles[roots == r] for r in np.unique(roots)]


def classify(piece: np.ndarray) -> tuple[str, str | None]:
    """Which part a connected piece of the STL belongs to: (part, leg or None)."""
    lo, hi = piece.reshape(-1, 3).min(0), piece.reshape(-1, 3).max(0)
    fore = "front" if (lo[0] + hi[0]) / 2 > BODY_X else "rear"
    side = "left" if (lo[1] + hi[1]) / 2 > BODY_Y else "right"
    leg = f"{fore}_{side}"
    if hi[2] < -40 and hi[2] - lo[2] > 70:
        return "wheel", leg
    if lo[2] < -95 and hi[2] < -55:
        return "motor", leg  # the gear motor, across the front leg
    if lo[2] < -95:
        return "leg", leg
    if lo[2] < -25 and hi[2] > 40:
        return "crank", leg
    if -5 < lo[2] < 0 and hi[2] > 70:
        return "linkage", leg
    if lo[2] > 95:
        return "head", None
    return "torso", None


def joints(fore: str) -> dict[str, np.ndarray]:
    """A leg's joint points in the STL's x/z millimetres."""
    sign = 1 if fore == "front" else -1
    return {
        k: np.array([BODY_X + sign * (x - BODY_X), z]) for k, (x, z) in FRONT.items()
    }


def to_dog(x: float, z: float, y: float = BODY_Y) -> np.ndarray:
    """STL millimetres to the dog's frame in metres."""
    return np.array([x - BODY_X, y - BODY_Y, z - BODY_Z]) / 1000


def fmt(values) -> str:
    return " ".join(f"{v:.5g}" if abs(v) > 1e-9 else "0" for v in values)


def save(name: str, triangles: np.ndarray, origin: np.ndarray) -> str:
    """Write a part's mesh relative to its body origin (dog frame, metres)."""
    shifted = triangles - (origin * 1000 + [BODY_X, BODY_Y, BODY_Z])
    write_stl(PARTS / f"{name}.stl", shifted)
    return name


def build() -> tuple[str, list[str], float]:
    """Return the MJCF body block, the mesh names, and the standing torso height."""
    groups: dict[tuple[str, str | None], list[np.ndarray]] = {}
    for piece in components(read_stl(SOURCE)):
        groups.setdefault(classify(piece), []).append(piece)
    count = {p: sum(len(v) for k, v in groups.items() if k[0] == p) for p, _ in groups}
    expected = {"wheel": 4, "motor": 2, "leg": 4, "crank": 4, "linkage": 4, "head": 7}
    for part, n in expected.items():
        assert count.get(part) == n, (
            f"expected {n} {part} pieces, found {count.get(part)}"
        )
    part = {k: np.concatenate(v) for k, v in groups.items()}
    meshes = []

    neck = to_dog(*NECK)
    meshes += [save("torso", part["torso", None], np.zeros(3))]
    meshes += [save("head", part["head", None], neck)]
    camera = to_dog(*SNOUT_FRONT) - neck + [0.001, 0, 0]
    tilt = math.radians(SONAR_TILT_DEG)
    sonar_axis = [math.cos(tilt), 0, -math.sin(tilt)]
    lines = [
        '      <geom name="torso" class="hull" mesh="torso" mass="2.0"/>',
        '      <site name="imu" pos="0 0 0" size="0.01"/>',
        "      <!-- Ultrasonic sensor in the chest, on the front edge of the ledge under the chest plate, about",
        f"           13 cm above the floor when standing, tilted {SONAR_TILT_DEG} degrees down so its beam meets the floor",
        "           about 13 cm ahead (reading about 185 mm); the 38-44 mm high bone reads 120-135 mm and stops the",
        "           search (dog-core SONAR_TRIGGER_MM). A rangefinder measures along +z of its site. -->",
        f'      <site name="sonar" pos="{fmt(to_dog(*SONAR))}" zaxis="{fmt(sonar_axis)}" size="0.008"/>',
        "",
        f'      <body name="head" pos="{fmt(neck)}">',
        '        <joint name="neck" type="hinge" axis="0 0 1" range="-0.8 0.8" damping="0.05"/>',
        '        <joint name="neck_tilt" type="hinge" axis="0 1 0" range="-0.62 0.85" damping="0.15"/>',
        '        <geom name="head" class="hull" mesh="head" mass="0.25"/>',
        "        <!-- Raspberry Pi camera v2 in the snout: 62 x 49 degree field of view, tilted",
        "             20 degrees down so the floor close to the dog is in view. A MuJoCo camera",
        "             looks along -z; xyaxes gives image right and image up. -->",
        f'        <camera name="eye" pos="{fmt(camera)}" xyaxes="0 -1 0 0.342 0 0.94" fovy="41"/>',
        "      </body>",
        "",
        "      <!-- Tail: PLACEHOLDER, not in the CAD assembly yet. -->",
        f'      <body name="tail" pos="{fmt(to_dog(-518.6, 75.0))}">',
        '        <joint name="tail" type="hinge" axis="0 0 1" range="-0.9 0.9" damping="0.01"/>',
        '        <geom name="tail" type="capsule" fromto="0 0 0 -0.05 0 0.12" size="0.012" mass="0.03"/>',
        "      </body>",
    ]
    for fore in ("front", "rear"):
        p = joints(fore)
        for side in ("left", "right"):
            name = f"{fore}_{side}"
            # All joints of a leg at the middle of its bars, sideways.
            y = BODY_Y + (1 if side == "left" else -1) * 71.5
            s, h, a, b, w = (to_dog(*p[k], y=y) for k in "SHABW")
            meshes += [
                save(f"crank_{name}", part["crank", name], s),
                save(f"linkage_{name}", part["linkage", name], h),
                save(f"leg_{name}", part["leg", name], a),
                save(f"wheel_{name}", part["wheel", name], w),
            ]
            if fore == "front":
                meshes += [save(f"motor_{name}", part["motor", name], a)]
            # Servo: positive lowers the body (the strut swings forwards on the front legs).
            axis = 1 if fore == "front" else -1
            lines += [
                "",
                f'      <body name="crank_{name}" pos="{fmt(s)}">',
                f'        <joint name="servo_{name}" class="servo" axis="0 {axis} 0"/>',
                f'        <geom name="crank_{name}" class="part" mesh="crank_{name}"/>',
                f'        <site name="crank_end_{name}" pos="{fmt(b - s)}"/>',
                "      </body>",
                f'      <body name="linkage_{name}" pos="{fmt(h)}">',
                f'        <joint name="hip_{name}" class="pin"/>',
                f'        <geom name="linkage_{name}" class="part" mesh="linkage_{name}"/>',
                f'        <body name="leg_{name}" pos="{fmt(a - h)}">',
                f'          <joint name="knee_{name}" class="knee"/>',
                f'          <geom name="leg_{name}" class="part" mesh="leg_{name}"/>',
                f'          <site name="leg_attach_{name}" pos="{fmt(b - a)}"/>',
            ]
            if fore == "front":
                lines += [
                    # DC gear motor with its bracket; mass assumed.
                    f'          <geom name="motor_{name}" class="part" mesh="motor_{name}" mass="0.1"/>',
                    f'          <body name="wheel_{side}" pos="{fmt(w - a)}">',
                    f'            <joint name="wheel_{side}" class="wheel"/>',
                    f'            <geom name="wheel_{side}" class="wheel" mesh="wheel_{name}"/>',
                    "          </body>",
                ]
            else:
                # Omni wheel: a passive wheel with a ring of free rollers (axes along the
                # rim), so it rolls forwards and slips sideways. The rollers touch the
                # floor; the STL's wheel (a plain wheel) is drawn and gives the mass.
                lines += [
                    f'          <body name="omni_{name}" pos="{fmt(w - a)}">',
                    f'            <joint name="omni_{name}" class="omni"/>',
                    f'            <geom name="wheel_{name}" class="part" mesh="wheel_{name}" contype="0" rgba="0.16 0.16 0.18 1"/>',
                ]
                centre = part["wheel", name].reshape(-1, 3)[:, 1].mean()
                mid = np.array([0, (centre - y) / 1000, 0])
                for i in range(ROLLERS):
                    t = math.tau * i / ROLLERS
                    radial = np.array([math.cos(t), 0, math.sin(t)])
                    tangent = np.array([-math.sin(t), 0, math.cos(t)])
                    lines += [
                        f'            <body name="roller_{name}_{i}" pos="{fmt(mid + ROLLER_RING * radial)}">',
                        f'              <joint class="roller" axis="{fmt(tangent)}"/>',
                        f'              <geom name="roller_{name}_{i}" class="roller" fromto="{fmt(-ROLLER_HALF * tangent)} {fmt(ROLLER_HALF * tangent)}"/>',
                        "            </body>",
                    ]
                lines += ["          </body>"]
            lines += ["        </body>", "      </body>"]
    height = (BODY_Z - FLOOR_Z) / 1000
    return "\n".join(lines), meshes, height


def main() -> None:
    block, meshes, height = build()
    assets = "\n".join(
        f'    <mesh name="{m}" file="meshes/dog/{m}.stl" scale="0.001 0.001 0.001" inertia="convex"/>'
        for m in meshes
    )
    text = DOG_XML.read_text()
    for marker, content in (("parts", block), ("meshes", assets)):
        text = re.sub(
            rf"(<!-- {marker}:begin[^\n]*\n).*?([ \t]*<!-- {marker}:end -->)",
            lambda m, c=content: m[1] + c + "\n" + m[2],
            text,
            flags=re.DOTALL,
        )
    text = re.sub(
        r'(<body name="dog"[^>]*pos=")[^"]*"', rf'\g<1>0 0 {height + 0.001:.4f}"', text
    )
    DOG_XML.write_text(text)
    print(
        f"wrote {len(meshes)} meshes and {DOG_XML.name}: torso centre {height:.3f} m up"
    )


if __name__ == "__main__":
    main()
