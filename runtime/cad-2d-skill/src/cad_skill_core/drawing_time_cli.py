"""Prompt once at the CLI boundary. File writers never read stdin."""
from __future__ import annotations

from argparse import Namespace
from pathlib import Path
import sys

from .drawing_time import parse_created_at, parse_duration

_OUTPUTS = (
    "generate", "run", "revise", "generate-civil", "generate-sld", "generate-hvac",
    "generate-pavement", "generate-wwtp", "bridge-suite", "reconstruct-tianzheng",
    "project-step", "project-3d", "generate-3d", "enterprise-pack", "fixture-change",
)


def add_time_options(commands) -> None:
    tool = commands.add_parser("drawing-time", help="check drawing times or prepare a new ASCII DXF copy")
    tool.add_argument("source", type=Path)
    tool.add_argument("--out", type=Path, help="new DXF path; omit for read-only inspection")
    tool.add_argument("--compensate-from", type=Path, metavar="DWG",
                      help="DWG just converted from source, to measure save overhead")
    tool.add_argument("--json", action="store_true", dest="as_json")
    for name in (*_OUTPUTS, "drawing-time"):
        group = commands.choices[name].add_argument_group("Drawing time / 图纸时间")
        group.add_argument("--created-at", help="local YYYY-MM-DD HH:MM[:SS], optional UTC offset")
        group.add_argument("--drawing-duration", help="total H:MM:SS, e.g. 00:07:42 or 7分42秒")
        group.add_argument("--auto-time", action="store_true", help="skip prompt, use automatic values")


def _publishes(args: Namespace) -> bool:
    if args.command == "drawing-time":
        return args.out is not None
    if args.command == "revise":
        return not args.dry_run
    if args.command == "enterprise-pack":
        return args.action == "apply"
    if args.command == "project-3d":
        return args.action in {"project-hlr", "project-analytic-hlr"}
    if args.command == "generate-wwtp":
        return args.mode not in {"storm-routing", "lp-inverts", "optimize-storm"}
    if args.command == "bridge-suite":
        return not args.calc_only and not args.lookup_bar
    if args.command == "fixture-change":
        return args.mode == "propagate"
    return args.command in _OUTPUTS


def _prompt(label, validate):
    while True:
        print(label, file=sys.stderr, end="", flush=True)
        line = sys.stdin.readline()
        if not line or line.strip().lower() in {"取消", "cancel", "q"}:
            raise ValueError("已取消出图。")
        try:
            validate(line)
        except ValueError as exc:
            print(exc, file=sys.stderr)
        else:
            return line.strip()


def cli_choice(args: Namespace, *, interactive: bool) -> tuple[str | None, str | None]:
    created, duration = args.created_at, args.drawing_duration
    explicit = created is not None or duration is not None
    if explicit and args.auto_time:
        raise ValueError("--auto-time 不能和自定义时间一起使用。")
    if args.command == "drawing-time" and args.compensate_from and not args.out:
        raise ValueError("--compensate-from 需要 --out 指定新 DXF。")
    if not _publishes(args):
        if explicit and args.command != "drawing-time":
            raise ValueError("该操作不发布图纸，无法指定图纸时间。")
        return created, duration
    if (interactive and not explicit and not args.auto_time and not args.as_json
            and sys.stdin and sys.stderr and sys.stdin.isatty() and sys.stderr.isatty()):
        print("本次图纸时间（回车自动，输入 q 取消）", file=sys.stderr)
        created = _prompt("创建时间（本机时间，年-月-日 时:分:秒） > ", parse_created_at)
        duration = _prompt("累计绘制时长（时:分:秒，例如 00:07:42） > ", parse_duration)
    return created, duration
