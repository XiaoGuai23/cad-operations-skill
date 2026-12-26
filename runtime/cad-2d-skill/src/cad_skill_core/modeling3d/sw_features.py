"""Portable editable SOLIDWORKS part history. Millimetres, profiles on the XY plane.

Compile to explicit operations for the native bridge, and run a separate solid model
on the same geometry for interactive previews. Importing this module never loads COM.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
import hashlib
from math import cos, sin, radians, pi, hypot, isfinite
import json
import re
from typing import Any

import numpy as np

from .mesh_kernel import SolidMesh3D

SCHEMA = "cad-skill.sw/1"
PLAN_SCHEMA = "cad-skill.sw-native/1"
MAX_BYTES = 256 * 1024
MAX_FEATURES = 64
MAX_CONTOURS = 256
MAX_FACES = 140_000
ID = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,31}")
NAME = re.compile(r"[\u3400-\u9fffA-Za-z0-9 _.-]{1,36}")
COMMON = {"id", "name", "op", "profile", "x", "y", "depth", "through", "support", "suppressed"}
PROFILES = {"circle": {"diameter", "pattern", "counterbore_of"}, "rect": {"width", "height", "radius"},
            "slot": {"width", "height"}, "polygon": {"points"}}
POSITION = ("x", "y", "pattern")


class ModelError(ValueError):
    def __init__(self, message: str, feature_id: str | None = None):
        super().__init__(message)
        self.feature_id = feature_id


class LegacyPairConflict(ModelError):
    """An old SW1 counterbore differs from its pilot. Never silently alter it."""


def require(ok: Any, message: str) -> None:
    if not ok:
        raise ModelError(message)


def _object(items):
    data = dict(items)
    require(len(items) == len(data), "文件中有重复字段，请删除重复项后重新导入。")
    return data


def _nonfinite(_):
    raise ModelError("文件中含有非有限数值。")


def read_json(raw: bytes) -> dict:
    require(len(raw) <= MAX_BYTES, "工程文件超过 256 KiB，请拆分零件。")
    try:
        data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_object,
                          parse_constant=_nonfinite)
    except ModelError:
        raise
    except (ValueError, OverflowError, RecursionError) as ex:
        raise ModelError("无法读取工程，请选择 UTF-8 格式的工作树 JSON 文件。") from ex
    require(isinstance(data, dict), "工程必须是一个 JSON 对象。")
    return data


def number(value: Any, label: str, lo: float = 0.01, hi: float = 50000.0) -> float:
    require(type(value) in (int, float) and lo <= value <= hi and isfinite(value),
            f"{label} 需在 {lo:g} 到 {hi:g} 之间。")
    return float(value)


def xy(value: Any) -> float:
    return number(value, "坐标", -50000.0)


def count(n: Any, minimum: int = 1) -> int:
    require(type(n) is int and minimum <= n <= 64, f"阵列数量需为 {minimum} 到 64 的整数。")
    return n


def _valid_name(value: Any) -> bool:
    return isinstance(value, str) and bool(NAME.fullmatch(value)) and bool(value.strip(" .")) and value == value.strip()


def _centers(pattern, x, y, diameter):
    if pattern is None:
        return [[x, y]]
    require(isinstance(pattern, dict), "孔组定义无效。")
    if pattern.get("kind") == "polar":
        require(set(pattern) <= {"kind", "pcd", "count", "angle"}, "圆周阵列包含未知参数。")
        n = count(pattern.get("count"), 2)
        pcd = number(pattern.get("pcd"), "分布圆直径")
        a = radians(number(pattern.get("angle", 0), "起始角度", -36000, 36000))
        require(pcd * sin(pi / n) > diameter + 1e-6, "相邻的圆形轮廓相交或相切，请增大分布圆。")
        arr = [[x + pcd/2*cos(a + 2*pi*i/n), y + pcd/2*sin(a + 2*pi*i/n)] for i in range(n)]
    elif pattern.get("kind") == "grid":
        require(set(pattern) == {"kind", "nx", "ny", "pitch_x", "pitch_y"}, "矩形阵列参数不完整。")
        nx, ny = count(pattern["nx"]), count(pattern["ny"])
        require(2 <= nx * ny <= 64, "矩形阵列需要 2 到 64 个轮廓。")
        px, py = number(pattern["pitch_x"], "列间距"), number(pattern["pitch_y"], "行间距")
        require((nx == 1 or px > diameter + 1e-6) and (ny == 1 or py > diameter + 1e-6),
                "阵列间距过小，圆形轮廓相交或相切。")
        arr = [[x + (i-(nx-1)/2)*px, y + (j-(ny-1)/2)*py] for j in range(ny) for i in range(nx)]
    else:
        raise ModelError("阵列方式只支持 polar 或 grid。")
    return [[xy(round(a, 10)), xy(round(b, 10))] for a,b in arr]


# SW1 emitted coincident but independent copies for these two built-in examples
# and the named pairs produced by the compound_3d converter. Do not infer design
# intent from proximity, adjacent cuts or equal patterns on arbitrary user parts.
_SW1_EXAMPLES = (
    ("法兰盘", "轮毂", "定位台", "中心孔", "螺栓通孔组", "沉孔组"),
    ("安装板", "支承座", "中心通孔", "四角安装孔", "螺钉沉孔"),
)


def _sw1_pair(items: list, i: int) -> bool:
    child, pilot = items[i], items[i-1]
    if (not isinstance(child, dict) or not isinstance(pilot, dict) or "counterbore_of" in child
            or child.get("support") != "f1" or child.get("through", False) is not False
            or pilot.get("through") is not True
            or any(f.get("op") != "cut" or f.get("profile") != "circle" for f in (pilot, child))
            or pilot.get("id") != f"f{i}" or child.get("id") != f"f{i+1}"):
        return False
    if not isinstance(items[0], dict) or items[0].get("id") != "f1":
        return False
    suffix = re.fullmatch(r"沉孔底孔([1-9][0-9]*)", str(pilot.get("name", "")))
    if (suffix and child.get("name") == "沉孔台阶" + suffix.group(1)
            and items[0].get("name") in ("基板", "基盘")
            and "pattern" not in pilot and "pattern" not in child):
        return True
    return any(i == len(names)-1 and all(isinstance(f, dict) and f.get("id") == f"f{j}"
               and f.get("name") == name for j, (f, name) in enumerate(zip(items, names), 1))
               for names in _SW1_EXAMPLES)


def upgrade_sw1(model: dict, *, conflict: str = "reject", upto: int | None = None) -> dict:
    """Migrate exact SW1 templates without mutating the source or inventing dimensions."""
    require(conflict in ("reject", "link", "independent"), "请选择有效的旧版沉孔处理方式。")
    items = model.get("features") if isinstance(model, dict) else None
    if not isinstance(items, list) or len(items) > MAX_FEATURES or (upto is not None and type(upto) is not int):
        return model
    updated = None
    for i in range(1, len(items) if upto is None else min(upto, len(items))):
        if not _sw1_pair(items, i):
            continue
        pilot, child = items[i-1], items[i]

        def old_centers(f):
            require("pattern" not in f or f["pattern"] is not None, "请移除空的阵列参数。")
            return _centers(f.get("pattern"), xy(f.get("x", 0)), xy(f.get("y", 0)),
                            number(f.get("diameter"), "直径"))

        aligned = sorted(old_centers(pilot)) == sorted(old_centers(child))
        if not aligned and conflict == "reject":
            raise LegacyPairConflict(
                f"旧版“{child['name']}”与“{pilot['name']}”的孔位不一致。"
                "请在工作树编辑器中确认是否让沉孔跟随通孔，或将它保留为独立盲孔。",
                child["id"])
        if updated is None:
            updated = list(items)
        if not aligned and conflict == "independent":
            updated[i] = dict(child, counterbore_of="")
        else:
            updated[i] = {k: v for k, v in child.items() if k not in POSITION}
            updated[i]["counterbore_of"] = pilot["id"]
    return model if updated is None else dict(model, features=updated)


def _bind_counterbore(f: dict, pilots: dict[str, dict]) -> dict:
    """A linked seat owns its diameter and depth, never a copy of its pilot's placement."""
    if "counterbore_of" not in f:
        return f
    ref = f["counterbore_of"]
    require(isinstance(ref, str) and f.get("profile") == "circle" and f.get("op") == "cut"
            and not f.get("through"), "只有圆形盲切可以指定配对通孔。")
    if not ref:
        return f  # Explicitly independent, including a detached SW1 example.
    require(ref in pilots, "沉孔必须引用排在前面的圆形通孔。")
    pilot = pilots[ref]
    require(not pilot.get("suppressed") or f.get("suppressed"), "配对通孔已压缩，请先恢复通孔或同时压缩沉孔。")
    require(not any(k in f for k in POSITION), "沉孔从配对通孔继承孔位和阵列，请删除重复的 x、y、pattern。")
    require(number(f.get("diameter"), "沉孔直径") > pilot["diameter"] + 1e-6, "沉孔直径必须大于配对通孔。")
    return {**f, **{k: pilot[k] for k in POSITION if k in pilot}}


def _polygon(raw, x, y):
    require(isinstance(raw, list) and 3 <= len(raw) <= 128, "多边形应有 3 到 128 个顶点。")
    pts = []
    for p in raw:
        require(isinstance(p, list) and len(p) == 2, "多边形顶点需要两个坐标。")
        pts.append([xy(x + xy(p[0])), xy(y + xy(p[1]))])

    def cross(a,b,c):
        return (b[0]-a[0])*(c[1]-a[1]) - (b[1]-a[1])*(c[0]-a[0])

    def intersect(a,b,c,d):
        for k in (0,1):
            if min(a[k],b[k]) > max(c[k],d[k])+1e-9 or min(c[k],d[k]) > max(a[k],b[k])+1e-9:
                return False
        return cross(a,b,c)*cross(a,b,d) <= 1e-14 and cross(c,d,a)*cross(c,d,b) <= 1e-14

    edges = list(zip(pts, pts[1:]+pts[:1]))
    for i,(a,b) in enumerate(edges):
        require(hypot(a[0]-b[0],a[1]-b[1]) >= 0.01, "多边形有重复顶点或边长小于 0.01 mm。")
        if abs(cross(pts[i-1],a,b)) < 1e-9:
            require(sum((a[k]-pts[i-1][k])*(b[k]-a[k]) for k in (0,1)) > 0, "轮廓边重叠。")
        for j in range(i+2,len(edges)):
            if i == 0 and j == len(edges)-1:
                continue
            require(not intersect(a,b,*edges[j]), "多边形轮廓存在自相交。")
    require(sum(a[0]*b[1]-a[1]*b[0] for a,b in edges) > 1e-7,
            "轮廓必须按逆时针排列，并有非零面积。")
    return pts


def _compile(f, index, tops):
    op, profile = f.get("op"), f.get("profile")
    require(op in ("boss","cut"), "请选择拉伸凸台或切除。")
    require(isinstance(profile,str) and profile in PROFILES, "轮廓类型不受支持。")
    require(set(f) <= COMMON | PROFILES[profile], "特征包含不适用于当前轮廓的字段。")
    suppressed, through = f.get("suppressed",False), f.get("through",False)
    require(type(suppressed) is bool and type(through) is bool, "压缩和贯穿选项应为布尔值。")
    require(index or (op == "boss" and not suppressed), "第一项必须是未压缩的基体拉伸。")
    support = f.get("support","")
    require(isinstance(support,str) and (not support or ID.fullmatch(support)), "起始参考标识无效。")
    if through:
        require(op == "cut" and not support and "depth" not in f, "贯穿只适用于切除，并且无需指定起始面和深度。")
        depth = 0.0
    else:
        require(op == "boss" or support, "盲切必须选择前面的凸台上表面。")
        depth = number(f.get("depth"),"深度")
    if not suppressed and support:
        require(support in tops, "起始面引用无效。请检查顺序、父特征和压缩状态。")
    z = tops.get(support,0.0)
    if not suppressed and op == "cut" and not through:
        require(depth <= z+1e-8, "盲切深度超过参考面至基准面的高度，请改用贯穿。")
    if op == "boss":
        require(z + depth <= 50000, "总高度超出 50000 mm。")
    x, y = xy(f.get("x",0)), xy(f.get("y",0))
    centers = [[x,y]]
    width = height = radius = diameter = 0.0
    points = []
    if profile == "circle":
        diameter = number(f.get("diameter"),"直径")
        require("pattern" not in f or f["pattern"] is not None, "请移除空的阵列参数。")
        centers = _centers(f.get("pattern"),x,y,diameter)
    elif profile in ("rect","slot"):
        width = number(f.get("width"),"横向长度")
        height = number(f.get("height"),"纵向宽度")
        if profile == "slot":
            require(width > height + 1e-6, "长圆槽的横向长度须大于纵向宽度。")
            radius = height/2
        else:
            radius = number(f.get("radius",0),"圆角半径",0)
            require(radius == 0 or (radius >= 0.005 and 2*radius < min(width,height)-1e-6),
                    "矩形圆角半径过小或达到短边的一半。")
    else:
        points = _polygon(f.get("points"),x,y)
        centers = [[0.0,0.0]]
    return dict(id=f["id"],name=f["name"],op=op,profile=profile,support=support,
                z=z,depth=depth,through=through,centers=centers,width=width,height=height,
                radius=radius,diameter=diameter,points=points)


def compile_features(model: dict, upto: int | None = None) -> list[dict]:
    require(isinstance(model,dict) and set(model) == {"schema","units","name","features"} and
            model["schema"] == SCHEMA and model["units"] == "mm", "请选择 cad-skill.sw/1 毫米制工作树。")
    require(_valid_name(model["name"]), "零件名称限 1 到 36 个中文、字母、数字、空格、点、下划线或短横线。")
    raw = upgrade_sw1(model, upto=upto)["features"]
    require(isinstance(raw,list) and 1 <= len(raw) <= MAX_FEATURES, "工作树需包括 1 到 64 个特征。")
    if upto is not None:
        require(type(upto) is int and 1 <= upto <= len(raw), "回滚位置超出工作树。")
    ids, names, tops, features = set(), set(), {}, []
    prior_bosses = set()
    pilots = {}
    total = 0
    for index,f in enumerate(raw[:upto]):
        require(isinstance(f,dict), f"第 {index+1} 项不是特征。")
        key, name = f.get("id"), f.get("name")
        require(isinstance(key,str) and ID.fullmatch(key),f"第 {index+1} 项的标识不合法。")
        try:
            require(key.casefold() not in ids,"特征标识重复。")
            require(_valid_name(name), "特征名称应为 1 到 36 个中文、字母、数字、空格、点、下划线或短横线。")
            require(name.casefold() not in names,"特征名称重复。")
            ids.add(key.casefold())
            names.add(name.casefold())
            compiled = _compile(_bind_counterbore(f, pilots), index, tops)
            if f.get("counterbore_of"):
                compiled["counterbore_of"] = f["counterbore_of"]
                require(f.get("suppressed") or compiled["depth"] < compiled["z"] - 1e-6,
                        "沉孔必须保留底部台阶，请减小深度。")
            if compiled["through"] and compiled["profile"] == "circle":
                pilots[key] = f
            require(not compiled["support"] or compiled["support"] in prior_bosses,
                    "已压缩的特征仍需保留前置凸台引用。")
            if compiled["op"] == "boss":
                prior_bosses.add(key)
            total += len(compiled["centers"])
            require(total <= MAX_CONTOURS, "一个零件的轮廓数不能超过 256。")
            if not f.get("suppressed"):
                if compiled["op"] == "boss":
                    tops[key] = compiled["z"]+compiled["depth"]
                features.append(compiled)
        except ModelError as exc:
            raise ModelError(f"第 {index+1} 项：{exc}",key) from exc
    return features


def _kernel():
    try:
        import manifold3d
    except ImportError as exc:
        raise ModelError("三维组件未就绪。请使用 Windows 整合包或安装 manifold3d 4.x。") from exc
    return manifold3d


def _profiles(kernel, f: dict, quality: int):
    path = kernel.CrossSection
    profile, radius = f["profile"], f["radius"]
    w,h = f["width"], f["height"]
    if profile == "circle":
        shape = path.circle(f["diameter"]/2,quality)
    elif profile == "slot":
        right = (w-h)/2
        cap = path.circle(radius,quality)
        shape = (cap.translate((-right,0))+cap.translate((right,0))).hull()
    elif profile == "rect":
        shape = path.square((w-2*radius,h-2*radius),center=True)
        if radius:
            shape = shape.offset(radius,quality=quality)
    else:
        shape = path(np.array(f["points"],dtype=np.float64))
    return [shape.translate(center) for center in f["centers"]]


def _apply(kernel,solid,f,quality):
    profiles = _profiles(kernel,f,quality)
    bottom,depth = f["z"],f["depth"]
    additive = f["op"] == "boss"
    if f["through"]:
        bottom,depth = -0.1,float(solid.bounding_box()[5])+0.2
    elif not additive:
        bottom -= depth

    if len(profiles) > 1:
        if solid is None:
            raise ModelError("基体不能是多个分离的实体。")
        if f["through"]:
            stock = solid.project()
        else:
            offset = min(0.001, depth/4)
            stock = solid.slice(offset if additive and f["z"] == 0 else f["z"] - offset)
        for n, p in enumerate(profiles,1):
            require((p ^ stock).area() > 1e-9, f"第 {n} 个阵列轮廓未与实体相交。")
        section = kernel.CrossSection.batch_boolean(profiles,kernel.OpType.Add)
    else:
        section = profiles[0]
    require(not section.is_empty(),"轮廓为空。")
    tool = section.extrude(depth).translate((0,0,bottom))
    updated = tool if solid is None else (solid+tool if additive else solid-tool)
    require(updated.status() == kernel.Error.NoError and not updated.is_empty(), "生成失败或切除了整个零件。")
    require(updated.num_tri() <= MAX_FACES, "模型过于复杂，请拆分后重试。")
    volume = float(updated.volume())
    require(isfinite(volume) and volume > 0, "实体体积无效。")
    if solid is not None:
        delta = volume-float(solid.volume())
        require((delta if additive else -delta) > 1e-9,
                "此凸台未增加材料。" if additive else "此切除没有移除材料，请检查深度和位置。")
    require(len(updated.decompose()) == 1, "操作产生了分离实体。请让凸台接触基体，或检查切除范围。")
    return updated,volume


def _check_seats(kernel, solid, features, quality):
    """Reject a blocked pilot, missing shoulder or covered opening in the final solid."""
    seats = [f for f in features if f.get("counterbore_of")]
    if not seats:
        return
    by_id = {f["id"]: f for f in features}
    height = float(solid.bounding_box()[5])
    for seat in seats:
        pilot = by_id[seat["counterbore_of"]]
        try:
            def section(f):
                return kernel.CrossSection.batch_boolean(_profiles(kernel, f, quality), kernel.OpType.Add)

            inner, outer = section(pilot), section(seat)
            z = seat["z"] - seat["depth"]
            # Check the union in one pass. Area tolerance is relative to a single
            # pilot, never the size or number of holes in the entire stock.
            tol = max(1e-9, pilot["diameter"] ** 2 * 1e-7)

            def clear(section, bottom):
                # Test the actual removed volume. Projecting a clipped cylindrical
                # wall into XY can leave numerical slivers that depend on part height.
                tool = section.extrude(height + 0.1 - bottom).translate((0, 0, bottom))
                blocked = solid ^ tool
                return blocked.status() == kernel.Error.NoError and abs(blocked.volume()) < tol

            require(clear(inner, -0.1), "配对通孔被其他特征封堵。")
            ledge = solid.slice(z - min(0.001, z/2))
            require(((outer - inner) - ledge).area() < tol, "沉孔台阶不完整，请检查孔位、切深和外缘距离。")
            # A second boss or an overhang must not obstruct the counterbore.
            require(clear(outer, z + min(0.001, seat["depth"]/2)),
                    "沉孔开口被遮挡，请检查起始面或后续凸台。")
            # A cut starting above the stock can leave a valid ledge but a
            # shallower seat. Require material immediately outside the mouth
            # on the final part, even after a later pocket cuts its top away.
            rim = section({**seat, "diameter": seat["diameter"] * 1.00001}) - outer
            mouth = solid.slice(seat["z"] - min(0.0001, seat["depth"]/2))
            require((rim - mouth).area() < tol,
                    "沉孔深度与实体不符，请检查起始面及孔口边缘是否完整。")
        except ModelError as exc:
            raise ModelError(f"{seat['name']}：{exc}", seat["id"]) from exc


def _rebuilt_state(model, plan, mesh: SolidMesh3D) -> bytes:
    """Bind cached triangles to their generating parameters, including same-volume edits."""
    data = json.dumps([model, plan], ensure_ascii=False, separators=(",", ":"),
                      sort_keys=True, allow_nan=False).encode("utf-8")
    digest = hashlib.sha256(data)
    for array in (mesh.vertices, mesh.faces):
        digest.update(str((array.shape, array.dtype.str)).encode("ascii"))
        digest.update(memoryview(np.ascontiguousarray(array)).cast("B"))
    return digest.digest()


@dataclass(frozen=True,slots=True)
class RebuiltPart:
    model: dict
    mesh: SolidMesh3D
    plan: dict
    steps: list[dict]
    complete: bool
    _state: bytes = field(repr=False)

    def unchanged(self) -> bool:
        try:
            return self._state == _rebuilt_state(self.model, self.plan, self.mesh)
        except (TypeError, ValueError, RecursionError, OverflowError):
            return False

    def preview(self) -> dict:
        return {"vertices":np.round(self.mesh.vertices,8).tolist(),
                "faces":self.mesh.faces.tolist(),"bounds":list(self.mesh.actual_bbox_mm()),
                "volume_mm3":self.mesh.signed_volume_mm3(),"area_mm2":self.mesh.surface_area_mm2(),
                "steps":self.steps,"complete":self.complete}


def rebuild(model: dict, *, upto: int | None = None, segments: int = 160) -> RebuiltPart:
    """Replay the ordered features. A rollback preview cannot be passed to the file exporter."""
    require(type(segments) is int and 32 <= segments <= 256, "每圈采样数必须是 32 到 256 的整数。")
    model = upgrade_sw1(model, upto=upto)
    features = compile_features(model,upto)
    kernel = _kernel()
    solid = None
    steps = []
    for f in features:
        try:
            solid,volume = _apply(kernel,solid,f,segments)
        except ModelError as exc:
            raise ModelError(f"{f['name']}：{exc}",f["id"]) from exc
        except (ValueError,TypeError,OverflowError,RuntimeError) as exc:
            raise ModelError(f"{f['name']}：无法重建这个轮廓。",f["id"]) from exc
        f["volume_mm3"] = volume
        top = f["z"] + (f["depth"] if f["op"]=="boss" else -f["depth"])
        steps.append(dict(id=f["id"],z=f["z"],top=top,count=len(f["centers"]),volume_mm3=volume))
    require(solid is not None, "工作树没有可见实体。")
    _check_seats(kernel, solid, features, segments)
    data=solid.to_mesh64()
    vertices=np.asarray(data.vert_properties[:,:3],dtype=np.float64).copy()
    faces=np.asarray(data.tri_verts,dtype=np.int32).copy()
    bounds=tuple(float(v) for v in solid.bounding_box())
    volume=float(solid.volume())
    mesh=SolidMesh3D(vertices, faces, volume, bounds)
    require(np.isfinite(vertices).all() and len(vertices) and len(faces)
            and abs(mesh.signed_volume_mm3()-volume) <= max(volume*1e-7,1e-7), "实体网格体积核对失败。")
    plan=dict(schema=PLAN_SCHEMA, units="mm", name=model["name"], features=features,
              volume_mm3=volume, bounds=list(bounds))
    return RebuiltPart(deepcopy(model), mesh, plan, steps, upto is None or upto == len(model["features"]),
                       _rebuilt_state(model, plan, mesh))


def examples() -> dict[str,dict]:
    def make(title,*items):
        return dict(schema=SCHEMA,units="mm",name=title,features=[
            {"id":f"f{i+1}",**item} for i,item in enumerate(items)])
    def boss(name,d,h,ref=""):
        return dict(name=name,op="boss",profile="circle",diameter=d,depth=h,support=ref)
    def hole(name,d,**opts):
        return dict(name=name,op="cut",profile="circle",diameter=d,through="depth" not in opts,**opts)
    def plate(name,x,y,t,r=0):
        return dict(name=name,op="boss",profile="rect",width=x,height=y,radius=r,depth=t)
    ring=dict(kind="polar",pcd=132,count=8,angle=22.5)
    grid=dict(kind="grid",nx=2,ny=2,pitch_x=116,pitch_y=62)
    return {
        "flange":make("带颈法兰",boss("法兰盘",170,18),boss("轮毂",92,26,"f1"),
                      boss("定位台",78,6,"f2"),hole("中心孔",54),
                      hole("螺栓通孔组",12,pattern=dict(ring)),
                      hole("沉孔组",20,depth=6,support="f1",counterbore_of="f5")),
        "shaft":make("空心阶梯轴",boss("轴颈",44,32),boss("轴肩",66,16,"f1"),
                     boss("轴身",54,56,"f2"),boss("轴端",36,28,"f3"),hole("贯穿轴孔",18)),
        "fixture":make("定位底座",plate("安装板",150,96,16,8),boss("支承座",58,20,"f1"),
                       hole("中心通孔",30),hole("四角安装孔",10,pattern=dict(grid)),
                       hole("螺钉沉孔",17,depth=8,support="f1",counterbore_of="f4")),
        "slot":make("长槽支架",plate("圆角板",150,96,14,12),
                    dict(name="定位长槽",op="cut",profile="slot",width=82,height=22,through=True),
                    hole("安装孔组",12,pattern=dict(grid))),
        "bracket":make("双孔支架",dict(name="支架轮廓",op="boss",profile="polygon",depth=14,
                        points=[[-65,-35],[65,-35],[65,8],[38,35],[-38,35],[-65,8]]),
                       hole("连接孔",14,pattern=dict(kind="grid",nx=2,ny=1,pitch_x=88,pitch_y=20)),
                       dict(name="减重凹槽",op="cut",profile="rect",width=48,height=36,
                            depth=7,radius=6,support="f1")),
    }
