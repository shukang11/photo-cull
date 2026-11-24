"""``cull`` 命令行入口 —— 确定性的唯一出入口，也是唯一的测试接缝（规格 §8.1）。

两条输出通道分工固定：

* stdout = 结果。``--format json`` 时 stdout 恰好只有一个 JSON 文档。
* stderr = 进度与诊断。人读的东西永远不抢机器的通道。

``main`` 永远返回退出码，不向外抛 ``SystemExit``：退出码是契约的一部分
（"完成"与"完成但有跳过"必须可区分，规格 §8.2 用例 2），而异常不是。
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
import webbrowser
from collections.abc import Callable, Mapping, Sequence
from enum import IntEnum
from importlib.metadata import version as distribution_version
from pathlib import Path
from typing import Literal

from cull import decisions, group, group_review, index, marks, quarantine, report, scores, signals

OutputFormat = Literal["text", "json"]

_FORMATS: tuple[OutputFormat, ...] = ("text", "json")
_DEFAULT_FORMAT: OutputFormat = "text"
_PROGRAM = "cull"
_BROWSER_OPEN_DELAY_S = 0.5

_Handler = Callable[[argparse.Namespace, OutputFormat, float], int]


class _UsageError(Exception):
    """参数组合不成立（argparse 管不到跨参数约束，只能到这里报）。"""


class ExitCode(IntEnum):
    """退出码。0 与 1 都表示“跑完了”，区别只在有没有东西被跳过。"""

    OK = 0
    PARTIAL = 1  # 完成，但有文件被跳过（规格 §8.2 用例 2）
    USAGE = 2
    ERROR = 3


def main(argv: Sequence[str] | None = None) -> int:
    """解析参数、执行一个子命令，返回进程退出码。"""
    started = time.perf_counter()
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:  # argparse 用 SystemExit 表达 --help(0) 与用法错误(2)
        return _exit_code(exc)

    fmt: OutputFormat = getattr(args, "output_format", _DEFAULT_FORMAT)
    if args.version:
        return _run_version(fmt, started)

    if args.command is None:
        launch_args = argparse.Namespace(
            command="open",
            folder=None,
            db=None,
            port=8765,
            time_window=10,
            no_browser=False,
            calibrate=False,
        )
        return _guard(_run_open, launch_args, fmt, started)

    handler = _HANDLERS.get(args.command)
    if handler is None:
        parser.print_help(sys.stderr)
        return int(ExitCode.USAGE)
    return _guard(handler, args, fmt, started)


# 已知失败的唯一映射表：每个 handler 不再自己 try/except（模块契约第二节，坏味道 3）。
_KNOWN_FAILURES: tuple[tuple[type[Exception], str, ExitCode], ...] = (
    (_UsageError, "usage", ExitCode.USAGE),
    (decisions.UnknownPhotoError, "state", ExitCode.ERROR),
    (decisions.UnknownDecisionError, "state", ExitCode.ERROR),
    (decisions.AlreadyUndoneError, "state", ExitCode.ERROR),
    (decisions.LockedPhotoError, "state", ExitCode.ERROR),
    (decisions.UnknownGroupError, "state", ExitCode.ERROR),
    (decisions.UnknownBatchError, "state", ExitCode.ERROR),
    (group_review.UnknownGroupError, "state", ExitCode.ERROR),
    (group_review.UnknownReviewError, "state", ExitCode.ERROR),
    (marks.UnknownPhotoError, "state", ExitCode.ERROR),
    (marks.UnknownMarkError, "state", ExitCode.ERROR),
    (marks.DroppedPhotoError, "state", ExitCode.ERROR),
    (scores.UnknownPhotoError, "state", ExitCode.ERROR),
    (scores.NoClaimError, "state", ExitCode.ERROR),
    (quarantine.UnknownBatchError, "state", ExitCode.ERROR),
    (quarantine.UnknownItemError, "state", ExitCode.ERROR),
    (quarantine.InvalidTargetError, "usage", ExitCode.USAGE),
    (OSError, "io", ExitCode.ERROR),
)
_KNOWN_TYPES: tuple[type[Exception], ...] = tuple(entry[0] for entry in _KNOWN_FAILURES)


def _guard(handler: _Handler, args: argparse.Namespace, fmt: OutputFormat, started: float) -> int:
    try:
        return handler(args, fmt, started)
    except _KNOWN_TYPES as exc:
        kind, code = _failure_of(exc)
        return _fail(fmt, args.command, kind, _message(exc), code, started)


def _failure_of(exc: Exception) -> tuple[str, ExitCode]:
    for kind_type, kind, code in _KNOWN_FAILURES:
        if isinstance(exc, kind_type):
            return kind, code
    raise AssertionError(f"未登记的错误类型：{type(exc).__name__}")


def _message(exc: Exception) -> str:
    if isinstance(exc, OSError) and exc.strerror:
        return exc.strerror
    return str(exc)


# --------------------------------------------------------------------------- 子命令


def _run_version(fmt: OutputFormat, started: float) -> int:
    name = _PROGRAM
    version = distribution_version(name)
    _emit(fmt, "version", {"name": name, "version": version}, f"{name} {version}", started)
    return int(ExitCode.OK)


def _run_scan(args: argparse.Namespace, fmt: OutputFormat, started: float) -> int:
    folder = Path(args.folder)
    db_path = Path(args.db)
    _progress(f"scan: 索引 {folder}（db {db_path}）")
    report = index.scan_folder(folder, db_path)

    stats = report.stats
    excluded = report.excluded
    missing_text = f"，已离盘 {len(report.missing)}" if report.missing else ""
    summary = (
        f"scan: {len(report.photos)} 张入索引"
        f"（新算 {stats.hashed} / 复用 {stats.unchanged}），跳过 {stats.skipped}{missing_text}；"
        f"另排除 视频 {excluded.videos} / PNG {excluded.png} / RAW {excluded.raw}"
        f" / 边车 {excluded.sidecars}"
    )
    _emit(fmt, "scan", report.as_payload(), summary, started)
    return report.exit_code


def _run_decide(args: argparse.Namespace, fmt: OutputFormat, started: float) -> int:
    db_path = Path(args.db)
    _progress(f"decide: 写库 {db_path}")
    decision = _apply_decision(db_path, args)

    verb = "撤销了" if decision.undone_at is not None else "记下"
    summary = f"decide: {verb}照片 {decision.photo_id} 的 {decision.action}（决策 {decision.id}）"
    _emit(fmt, "decide", {"decision": decision.as_payload()}, summary, started)
    return int(ExitCode.OK)


def _apply_decision(db_path: Path, args: argparse.Namespace) -> decisions.Decision:
    if args.undo is not None:
        if args.photo is not None or args.keep or args.drop:
            msg = "--undo 不能与 --photo / --keep / --drop 同时使用"
            raise _UsageError(msg)
        return decisions.undo(db_path, args.undo)
    if args.photo is None:
        msg = "要么给 --photo 配 --keep/--drop，要么给 --undo"
        raise _UsageError(msg)
    return decisions.record(db_path, args.photo, _requested_action(args))


def _requested_action(args: argparse.Namespace) -> str:
    given = ((decisions.KEEP, args.keep), (decisions.DROP, args.drop))
    flags = [action for action, is_set in given if is_set]
    if len(flags) != 1:
        msg = "--keep 与 --drop 必须且只能给一个"
        raise _UsageError(msg)
    return flags[0]


def _run_group(args: argparse.Namespace, fmt: OutputFormat, started: float) -> int:
    db_path = Path(args.db)
    window_s: int = args.time_window
    _progress(f"group: 切簇 {db_path}（窗口 {window_s}s）")
    report = group.rebuild(db_path, window_s=window_s)

    summary = (
        f"group: {report.clusters} 簇 / {report.photos} 张"
        f"（无时间 {report.no_time} 张）；"
        f"窗口 {report.window_s}s 是展示默认值，非标定"
    )
    _emit(fmt, "group", report.as_payload(), summary, started)
    return int(ExitCode.OK)


def _schedule_browser_open(url: str) -> threading.Timer:
    """在后台线程延迟打开浏览器，避免阻塞 uvicorn 启动。"""
    timer = threading.Timer(_BROWSER_OPEN_DELAY_S, webbrowser.open, args=(url,))
    timer.daemon = True
    timer.start()
    return timer


def _run_open(args: argparse.Namespace, fmt: OutputFormat, started: float) -> int:
    port: int = args.port

    if args.folder is None:
        import uvicorn

        from cull import review as review_module

        db_path = None if args.db is None else Path(args.db)
        thumbs_root = None if db_path is None else db_path.parent / "thumbs"
        url = f"http://{review_module.HOST}:{port}"
        _progress(f"open: 启动本地引导页 {url}（按 Ctrl+C 停止）")
        app = review_module.create_app(db_path, thumbs_root, calibrate=args.calibrate)
        timer = None if args.no_browser else _schedule_browser_open(url)
        try:
            uvicorn.run(app, host=review_module.HOST, port=port, log_level="warning")
        finally:
            if timer is not None:
                timer.cancel()
        return int(ExitCode.OK)

    root = Path(args.folder).resolve()
    if not root.is_dir():
        msg = f"不是文件夹：{root}"
        raise NotADirectoryError(msg)

    db_path = root / ".cull" / "cull.sqlite" if args.db is None else Path(args.db)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    window_s: int = args.time_window

    _progress(f"open: [1/4] 索引 {root}（db {db_path}）")
    scan_report = index.scan_folder(root, db_path)
    _progress(
        f"open: 索引完成 {len(scan_report.photos)} 张"
        f"（新算 {scan_report.stats.hashed} / 复用 {scan_report.stats.unchanged}"
        f"，跳过 {scan_report.stats.skipped}）"
    )

    _progress(f"open: [2/4] 切簇（窗口 {window_s}s）")
    group_report = group.rebuild(db_path, window_s=window_s)
    _progress(f"open: 切簇完成 {group_report.clusters} 簇 / {group_report.photos} 张")

    _progress("open: [3/4] 计算瑕疵信号")
    rate_report = scores.run(db_path)
    _progress(
        f"open: 评分完成 {rate_report.photos} 张"
        f"（新算 {rate_report.computed} / 复用 {rate_report.reused}）"
    )

    import uvicorn

    from cull import review as review_module

    url = f"http://{review_module.HOST}:{port}"
    mode = "标定模式（含分组反馈与信号表态）" if args.calibrate else "只读审片"
    _progress(f"open: [4/4] 启动本地页面 {url}（{mode}，按 Ctrl+C 停止）")
    app = review_module.create_app(
        db_path, db_path.parent / "thumbs", calibrate=args.calibrate
    )

    timer = None if args.no_browser else _schedule_browser_open(url)
    try:
        uvicorn.run(app, host=review_module.HOST, port=port, log_level="warning")
    finally:
        if timer is not None:
            timer.cancel()
    return int(ExitCode.OK)


def _run_review(args: argparse.Namespace, fmt: OutputFormat, started: float) -> int:
    db_path = Path(args.db)
    port: int = args.port
    # 懒加载：其它子命令不该为 web 栈（fastapi/jinja2/uvicorn）付导入成本。
    import uvicorn

    from cull import review as review_module

    mode = "标定模式（含分组反馈与信号表态）" if args.calibrate else "只读审片"
    _progress(f"review: 本地页面 http://{review_module.HOST}:{port}（{mode}，读 {db_path}）")
    app = review_module.create_app(
        db_path, db_path.parent / "thumbs", calibrate=args.calibrate
    )
    uvicorn.run(app, host=review_module.HOST, port=port, log_level="warning")
    return int(ExitCode.OK)


def _run_rate(args: argparse.Namespace, fmt: OutputFormat, started: float) -> int:
    db_path = Path(args.db)
    cutoffs = signals.Cutoffs(
        sharpness=args.blur_cutoff,
        highlight_clip=args.over_clip,
        shadow_clip=args.under_clip,
    )
    _progress(f"rate: 评分 {db_path}（force={args.force}）")
    report = scores.run(db_path, force=args.force, cutoffs=cutoffs)

    summary = (
        f"rate: {report.photos} 张（新算 {report.computed} / 复用 {report.reused}）"
        f"，读不出 {report.unreadable}；"
        f"切点 糊<{cutoffs.sharpness} / 过曝≥{cutoffs.highlight_clip}%"
        f" / 欠曝≥{cutoffs.shadow_clip}% 是展示默认值，非标定"
    )
    _emit(fmt, "rate", report.as_payload(), summary, started)
    return report.exit_code


def _run_report(args: argparse.Namespace, fmt: OutputFormat, started: float) -> int:
    db_path = Path(args.db)
    _progress(f"report: 读 {db_path}")
    built = report.build(db_path)
    _emit(fmt, "report", built.as_payload(), "\n".join(built.summary_lines()), started)
    return int(ExitCode.OK)


def _run_purge(args: argparse.Namespace, fmt: OutputFormat, started: float) -> int:
    db_path = Path(args.db)
    trash_dir = None if args.trash_dir is None else Path(args.trash_dir)
    apply = bool(args.apply)
    _progress(f"purge: {'执行移入隔离' if apply else '预览'}（db {db_path}）")
    result = quarantine.purge(db_path, trash_dir=trash_dir, apply=apply)
    if apply:
        summary = (
            f"purge: 移入隔离 {result.moved} 张，跳过 {len(result.skipped)} 张"
            f"（排除锁定 {result.excluded_locked} 张）"
        )
    else:
        summary = (
            f"purge(预览): 将移入隔离 {len(result.items)} 张，跳过 {len(result.skipped)} 张"
            f"（排除锁定 {result.excluded_locked} 张；加 --apply 执行）"
        )
    _emit(fmt, "purge", result.as_payload(), summary, started)
    return result.exit_code


def _run_restore(args: argparse.Namespace, fmt: OutputFormat, started: float) -> int:
    if (args.batch is None) == (args.photo is None):
        raise _UsageError("要么给 --batch，要么给 --photo，二选一")
    db_path = Path(args.db)
    _progress(f"restore: 原路放回（db {db_path}）")
    result = quarantine.restore(db_path, batch_id=args.batch, photo_id=args.photo)
    summary = f"restore: 原路放回 {result.restored} 张，跳过 {len(result.skipped)} 张"
    _emit(fmt, "restore", result.as_payload(), summary, started)
    return result.exit_code


_HANDLERS: dict[str, _Handler] = {
    "open": _run_open,
    "scan": _run_scan,
    "group": _run_group,
    "rate": _run_rate,
    "report": _run_report,
    "review": _run_review,
    "decide": _run_decide,
    "purge": _run_purge,
    "restore": _run_restore,
}


# --------------------------------------------------------------------------- 参数


def _build_parser() -> argparse.ArgumentParser:
    # --format 同时挂在顶层与每个子命令上，两处默认值都用 SUPPRESS：
    # 这样"写在哪"都能生效，而不会被后解析的那一处的默认值悄悄覆盖。
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--format",
        dest="output_format",
        choices=_FORMATS,
        default=argparse.SUPPRESS,
        help="输出格式；json 时 stdout 只有一个 JSON 文档",
    )

    parser = argparse.ArgumentParser(
        prog=_PROGRAM,
        description="给一个装照片的文件夹，把同一时刻拍的与明显重复的归组，再让人做最后的保留/不留决定。",
        parents=[common],
    )
    parser.add_argument("--version", action="store_true", help="打印版本")

    commands = parser.add_subparsers(dest="command", metavar="<command>")

    open_command = commands.add_parser(
        "open",
        parents=[common],
        help="一行启动：增量 scan → group → rate → 打开本地审查页（只绑 127.0.0.1）",
    )
    open_command.add_argument(
        "folder",
        nargs="?",
        default=None,
        help="要索引并打开审查页的照片文件夹（省略则进入应用内启动引导页）",
    )
    open_command.add_argument(
        "--db",
        default=None,
        help="SQLite 数据库路径（默认 <folder>/.cull/cull.sqlite）",
    )
    open_command.add_argument("--port", type=int, default=8765, help="本地端口（默认 8765）")
    open_command.add_argument(
        "--time-window",
        dest="time_window",
        type=int,
        default=10,
        help="相邻照片的最大间隔秒数（默认 10，展示默认值，非标定）",
    )
    open_command.add_argument(
        "--no-browser",
        dest="no_browser",
        action="store_true",
        help="启动服务后不自动打开浏览器",
    )
    open_command.add_argument(
        "--calibrate",
        action="store_true",
        help="露出标定用的分组反馈与信号表态（默认关闭：日常只做看照片、标要不要）",
    )

    scan = commands.add_parser(
        "scan",
        parents=[common],
        help="索引一个文件夹（文件事实 + EXIF，不分组）",
    )
    scan.add_argument("folder", help="要索引的文件夹")
    scan.add_argument("--db", required=True, help="SQLite 数据库路径")

    group_command = commands.add_parser(
        "group",
        parents=[common],
        help="按「同设备 + 时间相邻」切簇并落库（窗口是展示默认值，非标定）",
    )
    group_command.add_argument("--db", required=True, help="SQLite 数据库路径")
    group_command.add_argument(
        "--time-window",
        dest="time_window",
        type=int,
        default=10,
        help="相邻照片的最大间隔秒数（默认 10，展示默认值，非标定）",
    )

    review_command = commands.add_parser(
        "review",
        parents=[common],
        help="起本地审查页（只绑 127.0.0.1，只读簇、只写标记）",
    )
    review_command.add_argument("--db", required=True, help="SQLite 数据库路径")
    review_command.add_argument("--port", type=int, default=8765, help="本地端口（默认 8765）")
    review_command.add_argument(
        "--calibrate",
        action="store_true",
        help="露出标定用的分组反馈与信号表态（默认关闭：日常只做看照片、标要不要）",
    )

    rate = commands.add_parser(
        "rate",
        parents=[common],
        help="算瑕疵信号（糊 / 过曝 / 欠曝）并落库（切点是展示默认值，非标定）",
    )
    rate.add_argument("--db", required=True, help="SQLite 数据库路径")
    rate.add_argument("--force", action="store_true", help="忽略缓存，全部重算")
    defaults = signals.Cutoffs()
    rate.add_argument(
        "--blur-cutoff",
        dest="blur_cutoff",
        type=float,
        default=defaults.sharpness,
        help=f"sharpness 低于此值判糊（默认 {defaults.sharpness}，展示默认值，非标定）",
    )
    rate.add_argument(
        "--over-clip",
        dest="over_clip",
        type=float,
        default=defaults.highlight_clip,
        help=f"三通道全 ≥250 的像素占比不低于此值判过曝（默认 {defaults.highlight_clip}%）",
    )
    rate.add_argument(
        "--under-clip",
        dest="under_clip",
        type=float,
        default=defaults.shadow_clip,
        help=f"三通道全 ≤5 的像素占比不低于此值判欠曝（默认 {defaults.shadow_clip}%）",
    )

    report_command = commands.add_parser(
        "report",
        parents=[common],
        help="只读地报告：簇数、测量条件与试用轨迹（不重建、不写业务表）",
    )
    report_command.add_argument("--db", required=True, help="SQLite 数据库路径")

    decide = commands.add_parser(
        "decide",
        parents=[common],
        help="给一张照片记 keep/drop 标记（只写库，不碰文件）",
    )
    decide.add_argument("--db", required=True, help="SQLite 数据库路径")
    decide.add_argument("--photo", type=int, help="照片 id（scan 的产物）")
    decide.add_argument("--keep", action="store_true", help="建议保留")
    decide.add_argument("--drop", action="store_true", help="建议不留")
    decide.add_argument("--undo", type=int, help="撤销这条决策 id（不需要照片还在盘上）")

    purge_command = commands.add_parser(
        "purge",
        parents=[common],
        help="把已标不要且未锁定的照片移到隔离目录（默认仅预览，加 --apply 执行）",
    )
    purge_command.add_argument("--db", required=True, help="SQLite 数据库路径")
    purge_command.add_argument("--trash-dir", dest="trash_dir", help="自定义隔离根目录")
    purge_command.add_argument("--apply", action="store_true", help="确认执行磁盘移动")

    restore_command = commands.add_parser(
        "restore",
        parents=[common],
        help="从隔离目录按批次或单张原路放回",
    )
    restore_command.add_argument("--db", required=True, help="SQLite 数据库路径")
    restore_command.add_argument("--batch", type=int, help="按隔离批次 id 整批放回")
    restore_command.add_argument("--photo", type=int, help="按照片 id 单张放回")

    return parser


# --------------------------------------------------------------------------- 输出


def _emit(
    fmt: OutputFormat,
    command: str,
    data: Mapping[str, object],
    summary: str,
    started: float,
) -> None:
    if fmt == "json":
        _print_json({"command": command, "data": data, "meta": _meta(started)})
    else:
        print(summary)


def _fail(
    fmt: OutputFormat,
    command: str,
    kind: str,
    message: str,
    code: ExitCode,
    started: float,
) -> int:
    if fmt == "json":
        payload = {
            "command": command,
            "error": {"kind": kind, "message": message},
            "meta": _meta(started),
        }
        _print_json(payload)
    else:
        print(f"{command}: {message}", file=sys.stderr)
    return int(code)


def _print_json(payload: Mapping[str, object]) -> None:
    print(json.dumps(payload, ensure_ascii=False))


def _progress(message: str) -> None:
    """进度只走 stderr：json 模式下 stdout 恰好只有一个 JSON 文档（§8.2 用例 10）。"""
    print(message, file=sys.stderr)


def _meta(started: float) -> dict[str, float]:
    return {"elapsed_ms": round((time.perf_counter() - started) * 1000, 3)}


def _exit_code(exc: SystemExit) -> int:
    return exc.code if isinstance(exc.code, int) else int(ExitCode.USAGE)
