"""Publication policy shared by drawing, delivery and legacy inspection.

Only section geometry can establish a pass. A part title can request a review
when the geometric detector lacks evidence, never certify an invisible edge.
"""
from __future__ import annotations

from collections import Counter
from pathlib import Path
import re
from typing import Any

from .gear_contours import audit_gear_contours


_GEAR_TITLE = re.compile(
    r"齿轮(?![\s_.-]*(?:轴|箱|泵|盖|座|油|罩|刀具|参数表|端盖|透盖|传动轴|联轴器|法兰|护罩))|"
    r"(?:减速器|减速机|齿轮箱(?!体)|齿轮泵)"
    r"(?!.{0,12}(?:轴承座|端盖|透盖|箱盖|箱体|底座|法兰|传动轴|输入轴|输出轴|中间轴)).{0,15}(?:装配|总装|总成|剖视)|"
    r"(?:^|[\s_.-])(?:spur[-_ ]?)?gear(?:s|[-_ ]?(?:assembly|section))?"
    r"(?![-_ ]+(?:shaft|housing|cover|oil|pump|box|guard|flange|coupling)(?:$|[\s_.-]))(?:$|[\s_.-])|"
    r"(?:^|[\s_.-])(?:gearbox|reducer)[-_ ]+(?:assembly|section)(?:$|[\s_.-])",
    re.IGNORECASE,
)


def needs_gear_review(title: str) -> bool:
    """Use a drawing title, not the parent project folder, as a weak hint."""
    if re.search(r"端视图|外观图|端面图|\b(?:end|external)[ _-]?view\b", title, re.I) and not re.search(
        r"剖|装配|总装|总成|section|assembly", title, re.I
    ):
        return False  # A specifically requested uncut view needs no axial section.
    return bool(_GEAR_TITLE.search(title))


def review_gears(doc: Any, *, name: str = "", required: bool = False,
                 expected_count: int | None = None) -> dict[str, Any]:
    """Never let an absent/partially recognized requested section certify a sheet."""
    if expected_count is not None and (type(expected_count) is not int or expected_count < 1):
        raise ValueError("预期齿轮剖视数量必须为正整数")
    title = re.sub(r"\.(?:dwg|dxf)$", "", Path(name).name, flags=re.IGNORECASE)
    required = required or expected_count is not None or needs_gear_review(title)
    return audit_gear_contours(doc, required=required, expected_count=expected_count)


def can_deliver(report: dict[str, Any]) -> bool:
    return report["status"] in {"passed", "not_applicable"}


def gear_summary(report: dict[str, Any]) -> str:
    count = report["detected"]
    if report["status"] == "not_applicable":
        return "未识别到适用的齿轮剖视。"
    if report["status"] == "passed":
        return f"已核对 {count} 处齿轮剖视的可见轮廓。"
    issues = report["issues"]
    status = "未通过" if report["status"] == "failed" else "待复核"
    first = f" {issues[0]['message_zh']}" if issues else ""
    return f"齿轮剖视轮廓{status}，识别 {count} 处剖视，发现 {len(issues)} 项问题。{first}"


def describe_issue(issue: dict[str, Any]) -> str:
    """Report the affected model coordinates even in text-only interfaces."""
    message = issue["message_zh"]
    a, b = issue.get("start"), issue.get("end")
    if a and b:
        message += f" 位置 ({a[0]:g}, {a[1]:g}) 至 ({b[0]:g}, {b[1]:g})。"
    return message


def verify_gear_readback(doc: Any, before: dict[str, Any]) -> dict[str, Any]:
    """Check the actual converted geometry, including lost sections after export."""
    result = review_gears(doc, expected_count=before["detected"] or None)
    if before["status"] == "passed" and result["status"] == "passed":
        def profiles(report: dict[str, Any]) -> Counter:
            return Counter(
                (s["axis"], s["view"], tuple(round(c, 5) for c in s["origin"]))
                for s in report["sections"]
            )

        if profiles(before) != profiles(result):
            result["issues"].append({
                "code": "GEAR_READBACK_MISMATCH", "severity": "error",
                "message_zh": "回读后的齿轮剖视数量、位置、轴线方向或轴身遮挡关系发生变化。",
            })
            result["status"] = "failed"
    return result
