"""Generate the CAD parts and the four legs in dog.xml from the imported CAD assembly.

Reads ``assets/cad_layout.json`` (written by ``import_cad.py`` from the team's NX
assembly) and rewrites the block between the ``legs:begin`` and ``legs:end`` markers in
dog.xml, the ``cad:begin``/``cad:end`` mesh list and the dog's start height, and the head's meshes between ``head:begin`` and ``head:end``.

Each leg is a four-bar linkage on its mounting plate (Beinhalter): the servo (MG946R)
turns the drive lever (Antriebshebel), the linkage swings on the hip axle, and the leg
(Bein) is the coupler between them, with the wheel at its end. The parts sit exactly where
the CAD assembly has them; that pose is servo angle 0 (``auf``).

Run after a CAD change, then the tests:

    uv run python apps/sim-host/scripts/build_legs.py
    uv run pytest apps/sim-host
"""

import json
import math
import re
from pathlib import Path

import mujoco
import numpy as np

ASSETS = Path(__file__).parents[1] / "src/dog_sim_host/assets"
DOG_XML = ASSETS / "dog.xml"
LAYOUT = ASSETS / "cad_layout.json"

# The dog's frame: the centre of the body (Grundkörper with lid); x forwards, y left,
# z up, like the NX assembly.

# Chosen wheels: 80 mm, driven at the front, omni wheels at the rear (team, 2026-12-04).
# In the CAD all four are still a placeholder disc of the same size, 15 mm wide.
WHEEL_RADIUS = 0.040  # m
WHEEL_HALF_WIDTH = 0.0075  # m
# Rear omni wheel: one ring of rollers, assumed (real roller count and width not known).
# Ring radius + roller radius = WHEEL_RADIUS; keep the roller size in step with dog.xml.
ROLLERS = 24
ROLLER_RING = 0.032  # m, axle to roller axis
ROLLER_HALF = 0.005  # m, half length of the roller's straight part

# Servo turns that lower the body are positive; the drive levers point backwards at the
# front and forwards at the rear, so the joint axis is +y at the front, -y at the rear.
SERVO_AXIS = {1: "0 1 0", -1: "0 -1 0"}

# Head: neck pan and tilt pivot between the joint parts (kopf_gelenk), NX millimetres.
HEAD_PIVOT = (-194.2, 763.6, 110.0)
# Collision box of the head (centre relative to the pivot, half sizes), metres.
HEAD_BOX = ((0.030, 0, 0.074), (0.065, 0.035, 0.059))
HEAD_MASS = 0.3  # kg, guess: printed head, LED matrices, camera


def fmt(values) -> str:
    return " ".join(f"{v:.5g}" if abs(v) > 1e-9 else "0" for v in values)


def quat(rotation: np.ndarray) -> str:
    q = np.zeros(4)
    mujoco.mju_mat2Quat(q, np.ascontiguousarray(rotation, dtype=float).flatten())
    return fmt(q)


def mesh_name(part: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", part.lower().replace("ö", "oe")).strip("_")


def build(layout: dict) -> tuple[str, str, str, float]:
    """Return the mesh assets, the leg block, the head block and the standing torso height."""
    instances = layout["instances"]
    torso = [i for i in instances if i["role"] == "torso"]
    lo = np.min([i["bbox"][0] for i in torso], axis=0)
    hi = np.max([i["bbox"][1] for i in torso], axis=0)
    origin = (lo + hi) / 2  # mm

    def dog(point_mm) -> np.ndarray:
        return (np.asarray(point_mm, dtype=float) - origin) / 1000

    def xz(point, y_mm: float) -> np.ndarray:
        return dog([point[0], y_mm, point[1]])

    def geom(
        inst: dict, body_pos: np.ndarray, gclass: str, name: str, extra: str = ""
    ) -> str:
        m = np.array(inst["matrix"])
        pos = dog(m[:, 3]) - body_pos
        return (
            f'<geom name="{name}" class="{gclass}" type="mesh" mesh="{mesh_name(inst["part"])}" '
            f'pos="{fmt(pos)}" quat="{quat(m[:, :3])}"{extra}/>'
        )

    parts = sorted({i["part"] for i in instances})
    assets = "\n".join(
        f'    <mesh name="{mesh_name(p)}" file="meshes/STL/cad/{p}.stl" scale="0.001 0.001 0.001" inertia="exact"/>'
        for p in parts
    )

    zero = np.zeros(3)
    lines = [geom(i, zero, "visual", f"cad_{mesh_name(i['part'])}") for i in torso]
    floor = []
    for leg, joints in layout["legs"].items():
        fore = 1 if leg.startswith("front") else -1
        side = 1 if leg.endswith("left") else -1
        mine = [i for i in instances if i["leg"] == leg]

        def one(role: str, mine=mine) -> dict:
            (found,) = [i for i in mine if i["role"] == role]
            return found

        y = joints["y"]
        hip, servo = xz(joints["hip"], y["linkage"]), xz(joints["servo"], y["crank"])
        upper, lower = (
            xz(joints["upper"], y["linkage"]),
            xz(joints["lower"], y["crank"]),
        )
        wheel = xz(joints["wheel"], y["wheel"])
        floor.append(wheel[2] - WHEEL_RADIUS)
        # Spring hooks (assumed; the CAD has no spring): middle of the linkage and the leg
        # 20 mm above its upper joint, along the leg.
        down = (lower - upper) / np.linalg.norm(lower - upper)
        link_hook = (hip + upper) / 2
        leg_hook = upper - 0.02 * down
        wheel_rot = np.array(
            [[1.0, 0, 0], [0, 0, -side], [0, side, 0]]
        )  # cylinder z -> y
        lines += [
            geom(one("plate"), zero, "part", f"plate_{leg}"),
            geom(one("servo"), zero, "visual", f"servo_case_{leg}"),
            f'<body name="crank_{leg}" pos="{fmt(servo)}">',
            f'  <joint name="servo_{leg}" class="servo" axis="{SERVO_AXIS[fore]}"/>',
            "  " + geom(one("crank"), servo, "part", f"crank_{leg}"),
            f'  <site name="crank_end_{leg}" pos="{fmt(lower - servo)}"/>',
            "</body>",
            f'<body name="linkage_{leg}" pos="{fmt(hip)}">',
            f'  <joint name="hip_{leg}" class="pin"/>',
            "  " + geom(one("linkage"), hip, "part", f"linkage_{leg}"),
            f'  <site name="spring_link_{leg}" pos="{fmt(link_hook - hip)}"/>',
            f'  <body name="leg_{leg}" pos="{fmt(upper - hip)}">',
            f'    <joint name="knee_{leg}" class="knee"/>',
            "    " + geom(one("leg"), upper, "part", f"leg_{leg}"),
            f'    <site name="leg_attach_{leg}" pos="{fmt(lower - upper)}"/>',
            f'    <site name="spring_leg_{leg}" pos="{fmt(leg_hook - upper)}"/>',
        ]
        if fore == 1:
            name = f"wheel_{'left' if side == 1 else 'right'}"
            lines += [
                "    " + geom(one("motor"), upper, "part", f"motor_{leg}"),
                f'    <body name="{name}" pos="{fmt(wheel - upper)}">',
                f'      <joint name="{name}" class="wheel"/>',
                f'      <geom name="{name}" class="wheel"/>',
                "      " + geom(one("wheel"), wheel, "part", f"rad_{leg}"),
                "    </body>",
            ]
        else:
            # Rear: omni wheels. A passive wheel carrying a ring of free rollers (axes along
            # the rim), so it rolls forwards and slips sideways like the real one.
            lines += [
                f'    <body name="omni_{leg}" pos="{fmt(wheel - upper)}">',
                f'      <joint name="omni_{leg}" class="omni"/>',
                # The disc only gives the wheel its mass; the hub and rollers are drawn.
                "      "
                + geom(one("wheel"), wheel, "part", f"rad_{leg}", ' rgba="0 0 0 0"'),
                f'      <geom name="hub_{leg}" class="visual" type="cylinder" size="{ROLLER_RING} {ROLLER_HALF}" quat="{quat(wheel_rot)}" rgba="0.82 0.8 0.76 1"/>',
            ]
            for i in range(ROLLERS):
                a = math.tau * i / ROLLERS
                radial = np.array([math.cos(a), 0, math.sin(a)])
                tangent = np.array([-math.sin(a), 0, math.cos(a)])
                colour = ' rgba="0.45 0.45 0.5 1"' if i % 2 else ""
                lines += [
                    f'      <body name="roller_{leg}_{i}" pos="{fmt(ROLLER_RING * radial)}">',
                    f'        <joint class="roller" axis="{fmt(tangent)}"/>',
                    f'        <geom name="roller_{leg}_{i}" class="roller" fromto="{fmt(-ROLLER_HALF * tangent)} {fmt(ROLLER_HALF * tangent)}"{colour}/>',
                    "      </body>",
                ]
            lines += ["    </body>"]
        lines += ["  </body>", "</body>"]
    block = "\n".join("      " + line for line in lines)
    pivot = dog(HEAD_PIVOT)
    head = [f'<body name="head" pos="{fmt(pivot)}">']
    head += [
        "  " + geom(i, pivot, "visual", f"head_{mesh_name(i['part'])}_{n}")
        for n, i in enumerate(x for x in instances if x["role"] == "head")
    ]
    centre, half = HEAD_BOX
    head.append(
        f'  <geom name="skull" type="box" size="{fmt(half)}" pos="{fmt(centre)}" mass="{HEAD_MASS}" rgba="0 0 0 0"/>'
    )
    head_block = "\n".join("      " + line for line in head)
    return assets, block, head_block, -float(np.mean(floor))


def main() -> None:
    assets, block, head, height = build(json.loads(LAYOUT.read_text()))
    text = DOG_XML.read_text()
    for marker, content in (("legs", block), ("cad", assets), ("head", head)):
        text = re.sub(
            rf"(<!-- {marker}:begin[^\n]*\n).*?([ \t]*<!-- {marker}:end -->)",
            lambda m, c=content: m[1] + c + "\n" + m[2],
            text,
            flags=re.DOTALL,
        )
    text = re.sub(
        r'(<body name="dog"[^>]*pos=")[^"]*"', rf'\g<1>0 0 {height:.4f}"', text
    )
    DOG_XML.write_text(text)
    print(f"wrote {DOG_XML.name}: torso centre {height:.3f} m above the floor standing")


if __name__ == "__main__":
    main()
