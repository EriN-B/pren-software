"""Import the robot's CAD assembly (STEP from NX) for the simulator.

Writes one STL per part, in the part's own frame (millimetres), to
``assets/meshes/STL/cad/`` and the placement of every part instance, plus the joint
points of each leg, to ``assets/cad_layout.json``. ``build_legs.py`` builds dog.xml from
that file, so only this script needs the STEP file and OpenCascade:

    uv run --no-project --with cadquery-ocp python apps/sim-host/scripts/import_cad.py \\
        path/to/Roboterhund-BG-01_1.stp
    uv run python apps/sim-host/scripts/build_legs.py

The STEP file (about 20 MB) stays in the team's CAD folder, not in the repository.
"""

import json
import math
import sys
from pathlib import Path

from OCP.Bnd import Bnd_Box
from OCP.BRepAdaptor import BRepAdaptor_Surface
from OCP.BRepBndLib import BRepBndLib
from OCP.BRepMesh import BRepMesh_IncrementalMesh
from OCP.GeomAbs import GeomAbs_Cylinder
from OCP.OCP.collections import Sequence_TDF_Label
from OCP.STEPCAFControl import STEPCAFControl_Reader
from OCP.StlAPI import StlAPI_Writer
from OCP.TCollection import TCollection_ExtendedString
from OCP.TDataStd import TDataStd_Name
from OCP.TDF import TDF_Label
from OCP.TDocStd import TDocStd_Document
from OCP.TopAbs import TopAbs_FACE
from OCP.TopExp import TopExp_Explorer
from OCP.TopLoc import TopLoc_Location
from OCP.TopoDS import TopoDS
from OCP.XCAFDoc import XCAFDoc_DocumentTool

ASSETS = Path(__file__).parents[1] / "src/dog_sim_host/assets"
MESH_DIR = ASSETS / "meshes/STL/cad"
LAYOUT = ASSETS / "cad_layout.json"

# Leg sub-assemblies in NX and their names in the simulator.
LEGS = {
    "Bein_vl-bg-01": "front_left",
    "mirror_Bein_vr-bg-01": "front_right",
    "Bein_hl-bg-01": "rear_left",
    "Bein_hr-bg-01": "rear_right",
}
# Part name prefix -> role. Parts not listed are left out: the Raspberry Pi (134,000
# triangles of connectors) and the servo horn (Servoteller), hidden in the plate.
ROLES = {
    "Grundkörper_Deckel": "torso",
    "Grundkörper": "torso",
    "Beinhalter": "plate",
    "mirror_Beinhalter": "plate",
    "MG946R": "servo",
    "Antriebshebel": "crank",
    "linkage": "linkage",
    "mirror_linkage": "linkage",
    "Bein_vorne": "leg",
    "mirror_Bein_vorne": "leg",
    "Bein_hinten": "leg",
    "Dc_Motor_Mockup": "motor",
    "Rad_Placeholder": "wheel",
    "kopf-et": "head",
    "kopf_gelenk": "head",
    "LED_Matrix_Mockup": "head",
}
JOINT_RADIUS = (2.9, 3.3)  # mm, the axle holes; smaller holes are screws


def role_of(part: str) -> str | None:
    for prefix in sorted(ROLES, key=len, reverse=True):
        if part.startswith(prefix):
            return ROLES[prefix]
    return None


def main(step: Path) -> None:
    doc = TDocStd_Document(TCollection_ExtendedString("cad"))
    reader = STEPCAFControl_Reader()
    reader.SetNameMode(True)
    reader.ReadFile(str(step))
    reader.Transfer(doc)
    tool = XCAFDoc_DocumentTool.ShapeTool_s(doc.Main())

    def name(label: TDF_Label) -> str:
        attr = TDataStd_Name()
        if label.FindAttribute(TDataStd_Name.GetID_s(), attr):
            return attr.Get().ToExtString()
        return "?"

    instances, written = [], set()
    MESH_DIR.mkdir(parents=True, exist_ok=True)

    def walk(label: TDF_Label, loc: TopLoc_Location, leg: str | None) -> None:
        base = label
        if tool.IsReference_s(label):
            base = TDF_Label()
            tool.GetReferredShape_s(label, base)
        part = name(base)
        if tool.IsAssembly_s(base):
            children = Sequence_TDF_Label()
            tool.GetComponents_s(base, children)
            for i in range(1, children.Length() + 1):
                child = children.Value(i)
                walk(child, loc * tool.GetLocation_s(child), LEGS.get(part, leg))
            return
        role = role_of(part)
        if role is None:
            return
        shape = tool.GetShape_s(base)
        if part not in written:
            BRepMesh_IncrementalMesh(shape, 0.2, False, 0.4, True)
            writer = StlAPI_Writer()
            writer.ASCIIMode = False
            writer.Write(shape, str(MESH_DIR / f"{part}.stl"))
            written.add(part)
        t = loc.Transformation()
        matrix = [[t.Value(r, c) for c in range(1, 5)] for r in range(1, 4)]
        placed = shape.Moved(loc)
        box = Bnd_Box()
        BRepBndLib.Add_s(placed, box)
        lo, hi = box.CornerMin(), box.CornerMax()
        holes = set()
        faces = TopExp_Explorer(placed, TopAbs_FACE)
        while faces.More():
            surface = BRepAdaptor_Surface(TopoDS.Face(faces.Current()))
            if surface.GetType() == GeomAbs_Cylinder:
                cyl = surface.Cylinder()
                axis = cyl.Axis().Direction()
                if (
                    JOINT_RADIUS[0] <= cyl.Radius() <= JOINT_RADIUS[1]
                    and abs(axis.Y()) > 0.99
                ):
                    p = cyl.Location()
                    holes.add(
                        (round(p.X(), 1), round(p.Z(), 1), round(cyl.Radius(), 2))
                    )
            faces.Next()
        instances.append(
            {
                "part": part,
                "role": role,
                "leg": leg,
                "matrix": matrix,
                "bbox": [[lo.X(), lo.Y(), lo.Z()], [hi.X(), hi.Y(), hi.Z()]],
                "holes": sorted(holes),
            }
        )

    roots = Sequence_TDF_Label()
    tool.GetFreeShapes(roots)
    for i in range(1, roots.Length() + 1):
        walk(roots.Value(i), TopLoc_Location(), None)

    legs = {
        leg: joint_points([i for i in instances if i["leg"] == leg])
        for leg in LEGS.values()
    }
    LAYOUT.write_text(
        json.dumps(
            {
                "source": step.name,
                "units": "mm, NX assembly frame: x forwards, y left, z up",
                "legs": legs,
                "instances": instances,
            },
            indent=1,
        )
        + "\n"
    )
    print(f"wrote {len(written)} meshes to {MESH_DIR} and {LAYOUT.name}")
    for leg, points in legs.items():
        print(leg, {k: v for k, v in points.items()})


def joint_points(parts: list[dict]) -> dict:
    """The leg's joint points (x, z in mm) from the axle holes of its parts.

    hip: linkage on the plate; servo: crank on the servo; upper: linkage on the leg;
    lower: crank on the leg; wheel: the wheel's axle.
    """

    def one(role: str) -> dict:
        (found,) = [p for p in parts if p["role"] == role]
        return found

    plate, crank, linkage, wheel = (
        one("plate"),
        one("crank"),
        one("linkage"),
        one("wheel"),
    )
    servo = min(crank["holes"], key=lambda h: h[2])[:2]  # 3.0 mm horn hole
    lower = max(crank["holes"], key=lambda h: h[2])[:2]
    hip = next(h[:2] for h in linkage["holes"] if close(h, plate["holes"]))
    upper = next(h[:2] for h in linkage["holes"] if h[:2] != hip)
    axle = wheel["holes"][0][:2]
    y = {
        role: (p["bbox"][0][1] + p["bbox"][1][1]) / 2
        for role in ("plate", "crank", "linkage", "wheel")
        for p in [one(role)]
    }
    return {
        "hip": hip,
        "servo": servo,
        "upper": upper,
        "lower": lower,
        "wheel": axle,
        "y": y,
    }


def close(hole, holes, tol=0.5) -> bool:
    return any(math.dist(hole[:2], h[:2]) < tol for h in holes)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
