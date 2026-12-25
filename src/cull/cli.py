"""``cull`` 命令行入口 —— 确定性的唯一出入口，也是唯一的测试接缝（规格 §8.1）。

两条输出通道分工固定：

* stdout = 结果。``--format json`` 时 stdout 恰好只有一个 JSON 文档。
* stderr = 进度与诊断。人读的东西永远不抢机器的通道。

``main`` 永远返回退出码，不向外抛 ``SystemExit``：退出码是契约的一部分
（"完成"与"完成但有跳过"必须可区分，规格 §8.2 用例 2），而异常不是。
"""

from __future__ import annotations

import argparse
import io
import json
import math
import os
import sys
import threading
import time
import webbrowser
from collections.abc import Callable, Mapping, Sequence
from enum import IntEnum
from importlib.metadata import version as distribution_version
from pathlib import Path
from typing import Final, Literal, cast

from cull import (
    brief,
    cluster,
    config,
    decisions,
    embed,
    group,
    group_review,
    hardware,
    index,
    marks,
    places,
    quarantine,
    report,
    scores,
    semantic,
    signals,
    store,
)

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


class _ProgressBar:
    """仅 TTY 文本模式使用的单行进度条；json / 非 TTY 根本不会构造它。"""

    WIDTH = 24

    def __init__(self, label: str) -> None:
        self._label = label
        self._wrote = False
        self._closed = False

    def __call__(self, done: int, total: int) -> None:
        if self._closed:
            return
        ratio = 0.0 if total <= 0 else min(done / total, 1.0)
        filled = round(self.WIDTH * ratio)
        bar = "█" * filled + "-" * (self.WIDTH - filled)
        percent = 0 if total <= 0 else min(100, round(done * 100 / total))
        sys.stderr.write(f"\r{self._label}  [{bar}] {done}/{total} ({percent}%)")
        sys.stderr.flush()
        self._wrote = True
        if total > 0 and done >= total:
            self.close()

    def close(self) -> None:
        if self._closed:
            return
        if self._wrote:
            sys.stderr.write("\n")
            sys.stderr.flush()
        self._closed = True


def _progress_bar(label: str, fmt: OutputFormat) -> _ProgressBar | None:
    """进度条只在“人看着终端”时出现：json 与非 TTY 一律静默（§8.2 用例 10）。"""
    if fmt == "json" or not sys.stderr.isatty():
        return None
    return _ProgressBar(label)


_OPEN_FLAGS: Final = frozenset(
    {"--db", "--port", "--time-window", "--mode", "--no-browser", "--calibrate"}
)


def _current_platform() -> str:
    return sys.platform


def _ensure_utf8_stdio() -> None:
    """在 Windows 上优先将标准输出/错误切为 UTF-8，避免 JSON 管道与中文提示乱码。"""
    if _current_platform() != "win32":
        return
    for stream in (sys.stdout, sys.stderr):
        if not isinstance(stream, io.TextIOWrapper):
            continue
        encoding = (stream.encoding or "").lower().replace("_", "-")
        if encoding == "utf-8":
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):
            continue


def _looks_like_folder_arg(token: str) -> bool:
    if token.startswith("-"):
        return token.split("=", 1)[0] in _OPEN_FLAGS
    if len(token) >= 2 and token[1] == ":" and token[0].isalpha():
        return True
    if "/" in token or "\\" in token or token in {".", ".."} or token.startswith("~"):
        return True
    return Path(token).expanduser().is_dir()


def _normalize_argv(argv: Sequence[str] | None) -> list[str]:
    """支持单命令启动：``cull <照片目录>`` 或 ``cull --port 9000`` 自动映射到 ``open``。"""
    tokens = list(sys.argv[1:] if argv is None else argv)
    if not tokens:
        return tokens
    if any(tok in {"-h", "--help", "--version"} for tok in tokens):
        return tokens

    # 检查第一个有效位置/选项词：已知子命令保持原样；目录路径或 open 选项自动补 open；
    # 其余未知词原样交给 argparse 报用法错误（ExitCode.USAGE）。
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "--format":
            idx += 2
            continue
        if tok.startswith("--format="):
            idx += 1
            continue
        if tok in _HANDLERS:
            return tokens
        if _looks_like_folder_arg(tok):
            return ["open", *tokens]
        return tokens
    return tokens


def main(argv: Sequence[str] | None = None) -> int:
    """解析参数、执行一个子命令，返回进程退出码。"""
    _ensure_utf8_stdio()
    started = time.perf_counter()
    parser = _build_parser()
    normalized = _normalize_argv(argv)
    try:
        args = parser.parse_args(normalized)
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
            port=None,
            time_window=None,
            mode=None,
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
    (brief.BriefNotFoundError, "not_found", ExitCode.ERROR),
    (brief.BriefDatabaseError, "io", ExitCode.ERROR),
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
    bar = _progress_bar("scan", fmt)
    try:
        report = index.scan_folder(folder, db_path, on_progress=bar)
    finally:
        if bar is not None:
            bar.close()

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
    mode: cluster.GroupMode = args.mode
    phash_threshold: int = args.phash_threshold
    visual_threshold: float = args.visual_threshold
    max_group_size: int = args.max_group_size
    visual_model: str = args.visual_model
    _progress(
        f"group: 切簇 {db_path}（模式 {mode}，窗口 {window_s}s，"
        f"pHash≤{phash_threshold}，视觉≥{visual_threshold:.2f}，上限 {max_group_size}）"
    )
    report = group.rebuild(
        db_path,
        window_s=window_s,
        mode=mode,
        phash_threshold=phash_threshold,
        visual_threshold=visual_threshold,
        max_group_size=max_group_size,
        visual_kind=visual_model,
    )

    summary = (
        f"group: {report.clusters} 簇 / {report.photos} 张"
        f"（模式 {report.mode}，近似 {report.near_duplicate} 簇，视觉 {report.visual_similar} 簇，"
        f"无时间 {report.no_time} 张）；"
        f"窗口 {report.window_s}s 与阈值均为展示默认值，非标定"
    )
    _emit(fmt, "group", report.as_payload(), summary, started)
    return int(ExitCode.OK)


def _run_embed(args: argparse.Namespace, fmt: OutputFormat, started: float) -> int:
    db_path = Path(args.db)
    kind: str = args.model
    model_path = None if args.model_path is None else Path(args.model_path)
    batch_size: int = args.batch_size
    _progress(f"embed: 计算视觉向量 {db_path}（模型 {kind}，batch {batch_size}）")
    bar = _progress_bar("embed", fmt)
    try:
        try:
            report_obj = embed.embed_library(
                db_path,
                kind=kind,
                model_path=model_path,
                batch_size=batch_size,
                on_progress=bar,
            )
        except (embed.ModelNotReadyError, embed.UnknownModelError) as exc:
            raise _UsageError(str(exc)) from exc
    finally:
        if bar is not None:
            bar.close()

    summary = (
        f"embed: {report_obj.photos} 张（模型 {report_obj.kind}，"
        f"新算 {report_obj.computed} / 复用 {report_obj.reused} / 读不出 {report_obj.unreadable}）"
    )
    _emit(fmt, "embed", report_obj.as_payload(), summary, started)
    return report_obj.exit_code


def _run_model(args: argparse.Namespace, fmt: OutputFormat, started: float) -> int:
    action: str = args.model_action
    model_dir = None if args.model_dir is None else Path(args.model_dir)
    if action == "status":
        statuses = embed.list_models(model_dir=model_dir)
        payload = {"models": [s.as_payload() for s in statuses]}
        lines = [
            f"model: {s.kind} -> {'就绪' if s.available else '未就绪'}"
            + (f"（{s.reason}）" if s.reason else f"（{s.weights_path}）")
            for s in statuses
        ]
        _emit(fmt, "model", payload, "\n".join(lines), started)
        return int(ExitCode.OK)

    if action == "pull":
        kind: str = args.model
        _progress(f"model pull: 下载 {kind} 到本地缓存")
        try:
            result = embed.pull_model(kind, model_dir=model_dir, url=args.url)
        except embed.UnknownModelError as exc:
            raise _UsageError(str(exc)) from exc
        summary = (
            f"model pull: 已保存 {result.kind} -> {result.weights_path}"
            f"（{result.size_bytes} bytes，sha256 {result.sha256[:12]}…）"
        )
        _emit(fmt, "model", result.as_payload(), summary, started)
        return int(ExitCode.OK)

    raise _UsageError(f"不支持的 model 子命令：{action}")


def _schedule_browser_open(url: str) -> threading.Timer:
    """在后台线程延迟打开浏览器，避免阻塞 uvicorn 启动。"""
    timer = threading.Timer(_BROWSER_OPEN_DELAY_S, webbrowser.open, args=(url,))
    timer.daemon = True
    timer.start()
    return timer


def _run_config(args: argparse.Namespace, fmt: OutputFormat, started: float) -> int:
    action: str | None = getattr(args, "config_action", None)
    cfg_file = config.config_path()

    if action == "reset":
        cfg = config.reset(cfg_file)
        payload: dict[str, object] = {
            "path": str(cfg_file),
            "configured": True,
            "config": cfg.as_payload(),
        }
        _emit(fmt, "config", payload, f"config: 已重置为默认配置（{cfg_file}）", started)
        return int(ExitCode.OK)

    if action is None and fmt != "json" and config.is_interactive():
        config.run_interactive_config(path=cfg_file)
        return int(ExitCode.OK)

    configured = config.exists(cfg_file)
    cfg = config.load(cfg_file)
    payload = {
        "path": str(cfg_file),
        "configured": configured,
        "config": cfg.as_payload(),
    }
    mode_desc = "智能模式（含本地画面识别）" if cfg.vision_enabled else "轻量模式"
    summary = (
        f"config: {mode_desc} · 模式 {cfg.default_mode} · 端口 {cfg.port} · "
        f"自动打开浏览器={'是' if cfg.open_browser else '否'}（{cfg_file}）"
    )
    _emit(fmt, "config", payload, summary, started)
    return int(ExitCode.OK)


def _run_open(args: argparse.Namespace, fmt: OutputFormat, started: float) -> int:
    if not config.exists() and fmt != "json" and config.is_interactive():
        cfg = config.run_first_time_setup(port_override=args.port)
    else:
        cfg = config.load()

    port: int = cfg.port if args.port is None else args.port
    open_browser = False if args.no_browser else cfg.open_browser

    if args.folder is None:
        import uvicorn

        from cull import review as review_module

        db_path = None if args.db is None else Path(args.db)
        thumbs_root = None if db_path is None else db_path.parent / "thumbs"
        url = f"http://{review_module.HOST}:{port}"
        _progress(f"Cull 已启动：{url}（按 Ctrl+C 退出）")
        app = review_module.create_app(db_path, thumbs_root, calibrate=args.calibrate)
        timer = _schedule_browser_open(url) if open_browser else None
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
    window_s: int = cfg.time_window if args.time_window is None else args.time_window

    _progress(f"[1/5] 正在扫描照片：{root}")
    bar = _progress_bar("scan", fmt)
    try:
        scan_report = index.scan_folder(root, db_path, on_progress=bar)
    finally:
        if bar is not None:
            bar.close()
    _progress(
        f"      已扫描 {len(scan_report.photos)} 张"
        f"（新增 {scan_report.stats.hashed} / 复用 {scan_report.stats.unchanged}"
        f"，跳过 {scan_report.stats.skipped}）"
    )

    _progress("[2/5] 正在检测清晰度与曝光")
    bar = _progress_bar("rate", fmt)
    try:
        rate_report = scores.run(db_path, on_progress=bar)
    finally:
        if bar is not None:
            bar.close()
    _progress(
        f"      检测完成 {rate_report.photos} 张"
        f"（新算 {rate_report.computed} / 复用 {rate_report.reused}）"
    )

    group_mode: cluster.GroupMode = cfg.default_mode if args.mode is None else args.mode
    if group_mode != "time" and cfg.vision_enabled:
        status = embed.model_status()
        if status.available:
            _progress("[3/5] 正在本地分析画面特征")
            bar = _progress_bar("embed", fmt)
            try:
                embed_report = embed.embed_library(
                    db_path, kind=status.kind, on_progress=bar
                )
            finally:
                if bar is not None:
                    bar.close()
            _progress(
                f"      分析完成 {embed_report.photos} 张"
                f"（新分析 {embed_report.computed} / 复用 {embed_report.reused}）"
            )
        else:
            _progress(f"[3/5] 画面识别尚未就绪，自动使用轻量分组（{status.reason}）")
    elif not cfg.vision_enabled and group_mode != "time":
        _progress("[3/5] 当前为轻量模式，跳过画面识别")
    else:
        _progress("[3/5] 仅按拍摄时间分组，跳过画面识别")

    _progress(f"[4/5] 正在智能分组（间隔 {window_s} 秒）")
    group_report = group.rebuild(
        db_path,
        window_s=window_s,
        mode=group_mode,
        phash_threshold=cfg.phash_threshold,
        visual_threshold=cfg.visual_threshold,
        max_group_size=cfg.max_group_size,
    )
    _progress(f"      分组完成：{group_report.clusters} 组 / {group_report.photos} 张")

    import uvicorn

    from cull import review as review_module

    url = f"http://{review_module.HOST}:{port}"
    mode_note = "标定模式" if args.calibrate else "本地暗房"
    _progress(f"[5/5] Cull 已就绪：{url}（{mode_note}，按 Ctrl+C 退出）")
    app = review_module.create_app(
        db_path, db_path.parent / "thumbs", calibrate=args.calibrate
    )

    timer = _schedule_browser_open(url) if open_browser else None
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
    bar = _progress_bar("rate", fmt)
    try:
        report = scores.run(db_path, force=args.force, cutoffs=cutoffs, on_progress=bar)
    finally:
        if bar is not None:
            bar.close()

    summary = (
        f"rate: {report.photos} 张（新算 {report.computed} / 复用 {report.reused}）"
        f"，读不出 {report.unreadable}；"
        f"切点 糊<{cutoffs.sharpness} / 过曝≥{cutoffs.highlight_clip}%"
        f" / 欠曝≥{cutoffs.shadow_clip}% 是展示默认值，非标定"
    )
    _emit(fmt, "rate", report.as_payload(), summary, started)
    return report.exit_code


def _resolve_db_path(args: argparse.Namespace) -> Path:
    """解析数据库路径，优先级：``--db`` > ``--folder`` > ``CULL_DB`` > ``CULL_FOLDER``。"""
    raw_db = getattr(args, "db", None)
    if isinstance(raw_db, str) and raw_db.strip():
        return Path(raw_db.strip()).expanduser()
    raw_folder = getattr(args, "folder", None)
    if isinstance(raw_folder, str) and raw_folder.strip():
        return Path(raw_folder.strip()).expanduser().resolve() / ".cull" / "cull.sqlite"
    env_db = os.environ.get("CULL_DB", "").strip()
    if env_db:
        return Path(env_db).expanduser()
    env_folder = os.environ.get("CULL_FOLDER", "").strip()
    if env_folder:
        return Path(env_folder).expanduser().resolve() / ".cull" / "cull.sqlite"
    raise _UsageError("请提供 --db 或 --folder，或设置环境变量 CULL_DB / CULL_FOLDER")


def _run_report(args: argparse.Namespace, fmt: OutputFormat, started: float) -> int:
    db_path = _resolve_db_path(args)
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
    companion_total = sum(len(item.companions) for item in result.items)
    companion_note = f"，含 {companion_total} 个伴生文件" if companion_total else ""
    if apply:
        trim_note = ""
        if result.trim_applied or result.trim_skipped:
            trim_note = (
                f"；裁剪落地 {len(result.trim_applied)} 条，"
                f"裁剪跳过 {len(result.trim_skipped)} 条"
            )
        summary = (
            f"purge: 移入隔离 {result.moved} 张{companion_note}，跳过 {len(result.skipped)} 张"
            f"（排除锁定 {result.excluded_locked} 张）{trim_note}"
        )
    else:
        trim_note = ""
        if result.trim_candidates or result.trim_skipped:
            trim_note = (
                f"，待裁剪 {len(result.trim_candidates)} 条"
                f"（预计节省 {result.estimated_trim_saved_bytes} 字节，关键帧吸附）"
            )
            if result.trim_skipped:
                trim_note += f"，裁剪跳过 {len(result.trim_skipped)} 条"
        summary = (
            f"purge(预览): 将移入隔离 {len(result.items)} 张{companion_note}，"
            f"跳过 {len(result.skipped)} 张"
            f"（排除锁定 {result.excluded_locked} 张；加 --apply 执行）{trim_note}"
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


def _run_search(args: argparse.Namespace, fmt: OutputFormat, started: float) -> int:
    db_path = _resolve_db_path(args)
    _progress(f"search: 检索 {args.query!r}（db {db_path}）")
    result = semantic.search_library(
        db_path,
        query=args.query,
        media=args.media,
        place=args.place,
        limit=args.limit,
    )
    summary = (
        f"search: 命中 {len(result.hits)}/{result.total} 条"
        f"（地点={result.place or '-'}，媒体={result.media}，"
        f"语义词={result.parsed.semantic_query or '-'}）"
    )
    _emit(fmt, "search", result.as_payload(), summary, started)
    return int(ExitCode.OK)


def _run_places(args: argparse.Namespace, fmt: OutputFormat, started: float) -> int:
    db_path = _resolve_db_path(args)
    _progress(f"places: 统计场地（db {db_path}）")
    with store.connect(db_path.resolve()) as db:
        rows = store.place_counts(db)
    payload: dict[str, object] = {
        "places": [row.as_payload() for row in rows],
        "total_places": len(rows),
    }
    if rows:
        lines = [
            f"places: 共 {len(rows)} 个场地",
            *(
                f"  {row.place_name}: {row.total}（照片 {row.photos} / 视频 {row.videos}）"
                for row in rows
            ),
        ]
        summary = "\n".join(lines)
    else:
        summary = "places: 暂无场地标注"
    _emit(fmt, "places", payload, summary, started)
    return int(ExitCode.OK)


def _run_show(args: argparse.Namespace, fmt: OutputFormat, started: float) -> int:
    db_path = _resolve_db_path(args)
    photo_id = int(args.photo_id)
    _progress(f"show: 读取素材 #{photo_id}（db {db_path}）")
    with store.connect(db_path.resolve()) as db:
        detail = store.photo_detail(db, photo_id)
    if detail is None:
        return _fail(
            fmt,
            "show",
            "not_found",
            f"库里没有 id={photo_id} 的素材",
            ExitCode.ERROR,
            started,
        )
    place_label = detail.photo.place_name or "-"
    trim_note = ""
    if detail.trim is not None:
        trim_note = (
            f"，裁剪={detail.trim['start_ms']}–{detail.trim['end_ms']}ms"
        )
    summary = (
        f"show #{detail.photo.id}: {detail.photo.path}"
        f"（{detail.photo.media_kind}，地点={place_label}，"
        f"分组={detail.group_id or '-'}，同组 {len(detail.group_members)} 条{trim_note}）"
    )
    _emit(fmt, "show", detail.as_payload(), summary, started)
    return int(ExitCode.OK)


def _run_brief(args: argparse.Namespace, fmt: OutputFormat, started: float) -> int:
    db_path = _resolve_db_path(args)
    gap = float(args.chapter_gap_hours)
    if not math.isfinite(gap) or gap <= 0:
        raise _UsageError("--chapter-gap-hours 必须大于 0")

    if args.chapter is not None:
        if args.top_k is not None or args.reps is not None:
            raise _UsageError("--chapter 不能与 --top-k / --reps 同时使用")
        media = "all" if args.media is None else str(args.media)
        if media not in brief.MEDIA_FILTERS:
            raise _UsageError(f"不支持的 --media：{media}")
        starred_only = bool(args.starred_only) if args.starred_only is not None else False
        limit = 100 if args.limit is None else int(args.limit)
        if limit < 1:
            raise _UsageError("--limit 必须 >= 1")
        scope = cast(brief.Scope, args.scope)
        _progress(f"brief: 展开章节 {args.chapter}（scope={scope}，db {db_path}）")
        data = brief.build_chapter(
            db_path,
            chapter_id=str(args.chapter),
            chapter_gap_hours=gap,
            scope=scope,
            media=media,
            starred_only=starred_only,
            limit=limit,
        )
        chapter = cast(dict[str, object], data["chapter"])
        chapter_counts = cast(dict[str, int], chapter["counts"])
        summary = (
            f"brief: 章节 {data['chapter_id']}（scope={scope}，gap={gap:g}h）"
            f"返回 {data['returned']}/{data['total']} 条"
            f"（media={media}，starred_only={'true' if starred_only else 'false'}，"
            f"limit={limit}，truncated={'true' if data['truncated'] else 'false'}）；"
            f"章节内共 {chapter_counts['total']} 条"
        )
        _emit(fmt, "brief", data, summary, started)
        return int(ExitCode.OK)

    if args.media is not None or args.starred_only is not None or args.limit is not None:
        raise _UsageError("--media / --starred-only / --limit 只能与 --chapter 一起使用")
    top_k = 10 if args.top_k is None else int(args.top_k)
    if top_k < 1:
        raise _UsageError("--top-k 必须 >= 1")
    reps = 3 if args.reps is None else int(args.reps)
    if reps < 0:
        raise _UsageError("--reps 必须 >= 0")
    scope = cast(brief.Scope, args.scope)
    _progress(f"brief: 生成图库画像（scope={scope}，db {db_path}）")
    data = brief.build_brief(
        db_path,
        scope=scope,
        chapter_gap_hours=gap,
        top_k=top_k,
        reps=reps,
    )
    totals = cast(dict[str, int], data["totals"])
    overview = cast(dict[str, object], data["overview"])
    scope_count = cast(dict[str, int], overview["scope_count"])
    library = cast(dict[str, int], overview["library"])
    technical = cast(dict[str, object], data["technical"])
    duration = cast(dict[str, int], technical["duration"])
    summary = "\n".join(
        [
            f"brief: scope={scope}，素材 {scope_count['total']}"
            f"（照片 {scope_count['photos']} / 视频 {scope_count['videos']}），"
            f"章节 {totals['chapters']}，地点 {totals['places']}，"
            f"人物 {totals['persons']}，主题 {totals['themes']}",
            f"  library: total={library['total']} usable={library['usable']}"
            f" dropped={library['dropped']} quarantined={library['quarantined']}"
            f" missing={library['missing']}",
            f"  technical: 视频 {duration['videos']}，"
            f"净时长 {duration['net_ms']}ms / 总时长 {duration['total_ms']}ms",
        ]
    )
    _emit(fmt, "brief", data, summary, started)
    return int(ExitCode.OK)


def _run_index_search(args: argparse.Namespace, fmt: OutputFormat, started: float) -> int:
    db_path = Path(args.db)
    _progress(f"index-search: 回填场地与计算语义索引（db {db_path}）")
    with store.connect(db_path.resolve()) as db:
        places_updated = places.backfill_places(db)
        db.commit()
    bar = _progress_bar("语义索引", fmt)
    profile = hardware.resolve_vision_profile(config.load().vision_tier)
    try:
        report_obj = semantic.index_semantic(
            db_path,
            profile=profile,
            thumbs_root=db_path.parent / "thumbs",
            decode_workers=profile.decode_workers,
            video_extract_workers=profile.video_extract_workers,
            on_progress=bar,
        )
    finally:
        if bar is not None:
            bar.close()
    payload: dict[str, object] = {
        "places_updated": places_updated,
        "semantic": report_obj.as_payload(),
    }
    if not report_obj.available:
        summary = (
            f"index-search: 场地补全 {places_updated} 条；"
            f"语义索引未就绪（{report_obj.reason or '缺少模型权重'}）"
        )
    else:
        summary = (
            f"index-search: 场地补全 {places_updated} 条，"
            f"照片新算 {report_obj.photos_computed} / 复用 {report_obj.photos_reused}，"
            f"视频新算 {report_obj.videos_computed}（{report_obj.video_frames_written} 帧）"
        )
    _emit(fmt, "index-search", payload, summary, started)
    return int(ExitCode.PARTIAL if report_obj.unreadable else ExitCode.OK)


_HANDLERS: dict[str, _Handler] = {
    "open": _run_open,
    "config": _run_config,
    "scan": _run_scan,
    "group": _run_group,
    "embed": _run_embed,
    "model": _run_model,
    "rate": _run_rate,
    "report": _run_report,
    "review": _run_review,
    "decide": _run_decide,
    "purge": _run_purge,
    "restore": _run_restore,
    "search": _run_search,
    "places": _run_places,
    "show": _run_show,
    "brief": _run_brief,
    "index-search": _run_index_search,
}


# --------------------------------------------------------------------------- 参数


_HELP_EPILOG = """\
常用命令：
  cull                  打开本地启动页（首次运行自动引导配置）
  cull <照片文件夹>      直接索引并进入暗房审片
  cull config           查看或重新配置本地模型与默认偏好

高级 / 脚本命令（均支持 --format json，用 cull <子命令> --help 查看详情）：
  scan / group / embed / model / rate / review / report / decide / purge / restore
  search / places / show / brief / index-search
"""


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
        description="本地离线照片挑片工具：自动归组、标记清晰度/曝光瑕疵，在暗房快速拍板，永不真删。",
        epilog=_HELP_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        parents=[common],
    )
    parser.add_argument("--version", action="store_true", help="打印版本")

    commands = parser.add_subparsers(dest="command", metavar="<command>")

    open_command = commands.add_parser(
        "open",
        parents=[common],
        help="启动本地暗房审查页（可省略 open，直接运行 cull [目录]）",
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
    open_command.add_argument(
        "--port", type=int, default=None, help="本地端口（默认读取全局配置，内置 8765）"
    )
    open_command.add_argument(
        "--time-window",
        dest="time_window",
        type=int,
        default=None,
        help="相邻照片的最大间隔秒数（默认读取全局配置，内置 10）",
    )
    open_command.add_argument(
        "--mode",
        choices=("auto", "time", "visual"),
        default=None,
        help="成簇模式：auto（融合）/ visual（纯视觉）/ time（仅时间窗）",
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

    config_command = commands.add_parser(
        "config",
        parents=[common],
        help="交互式查看或修改全局默认配置（支持 show / reset）",
    )
    config_sub = config_command.add_subparsers(dest="config_action")
    config_sub.add_parser("show", parents=[common], help="查看当前全局配置")
    config_sub.add_parser("reset", parents=[common], help="恢复内置默认配置")

    # 以下 10 个底层/脚本子命令故意不传顶层 help=，使其在顶层 --help 中归入底部 epilog，
    # 同时保留各自的 `cull <cmd> --help` 与全部脚本契约。
    scan = commands.add_parser(
        "scan",
        parents=[common],
        description="索引一个文件夹（文件事实 + EXIF，不分组）",
    )
    scan.add_argument("folder", help="要索引的文件夹")
    scan.add_argument("--db", required=True, help="SQLite 数据库路径")

    group_command = commands.add_parser(
        "group",
        parents=[common],
        description="混合切簇并落库（时间窗 + pHash 近似副本 + 视觉向量；默认阈值非标定）",
    )
    group_command.add_argument("--db", required=True, help="SQLite 数据库路径")
    group_command.add_argument(
        "--mode",
        choices=("auto", "time", "visual"),
        default="auto",
        help="成簇模式：auto（默认融合）/ visual（纯视觉）/ time（仅时间窗）",
    )
    group_command.add_argument(
        "--time-window",
        dest="time_window",
        type=int,
        default=10,
        help="相邻照片的最大间隔秒数（默认 10，展示默认值，非标定）",
    )
    group_command.add_argument(
        "--phash-threshold",
        dest="phash_threshold",
        type=int,
        default=cluster.DEFAULT_PHASH_THRESHOLD,
        help="pHash 64-bit 汉明距离上限（默认 8，展示默认值，非标定）",
    )
    group_command.add_argument(
        "--visual-threshold",
        dest="visual_threshold",
        type=float,
        default=cluster.DEFAULT_VISUAL_THRESHOLD,
        help="视觉向量余弦相似度下限（默认 0.82，展示默认值，非标定）",
    )
    group_command.add_argument(
        "--max-group-size",
        dest="max_group_size",
        type=int,
        default=cluster.DEFAULT_MAX_GROUP_SIZE,
        help="单组最大照片数上限（默认 24，防日常照链式漂移）",
    )
    group_command.add_argument(
        "--visual-model",
        dest="visual_model",
        default=embed.DEFAULT_MODEL_KIND,
        help=f"使用的视觉向量模型标识（默认 {embed.DEFAULT_MODEL_KIND}）",
    )

    embed_command = commands.add_parser(
        "embed",
        parents=[common],
        description="使用本地视觉模型增量计算照片向量并落库（纯离线）",
    )
    embed_command.add_argument("--db", required=True, help="SQLite 数据库路径")
    embed_command.add_argument(
        "--model",
        default=embed.DEFAULT_MODEL_KIND,
        help=f"视觉模型标识（默认 {embed.DEFAULT_MODEL_KIND}）",
    )
    embed_command.add_argument(
        "--model-path",
        dest="model_path",
        default=None,
        help="自定义本地 ONNX 模型权重文件路径",
    )
    embed_command.add_argument(
        "--batch-size",
        dest="batch_size",
        type=int,
        default=16,
        help="单次推理批量大小（默认 16）",
    )

    model_command = commands.add_parser(
        "model",
        parents=[common],
        description="查看或显式下载本地视觉模型权重（绝不静默联网）",
    )
    model_sub = model_command.add_subparsers(dest="model_action", required=True)
    model_status_cmd = model_sub.add_parser("status", parents=[common], help="查看本地视觉模型状态")
    model_status_cmd.add_argument(
        "--model-dir", dest="model_dir", default=None, help="自定义模型缓存目录"
    )
    model_pull_cmd = model_sub.add_parser("pull", parents=[common], help="显式下载 ONNX 模型权重")
    model_pull_cmd.add_argument(
        "--model", default=embed.DEFAULT_MODEL_KIND, help="要下载的模型标识"
    )
    model_pull_cmd.add_argument(
        "--model-dir", dest="model_dir", default=None, help="自定义模型缓存目录"
    )
    model_pull_cmd.add_argument("--url", default=None, help="自定义镜像下载地址")

    review_command = commands.add_parser(
        "review",
        parents=[common],
        description="起本地审查页（只绑 127.0.0.1，只读簇、只写标记）",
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
        description="算瑕疵信号（糊 / 过曝 / 欠曝）并落库（切点是展示默认值，非标定）",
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
        help=f"三通道全 ≥250 的像素占比不低于此值判过曝（默认 {defaults.highlight_clip}%%）",
    )
    rate.add_argument(
        "--under-clip",
        dest="under_clip",
        type=float,
        default=defaults.shadow_clip,
        help=f"三通道全 ≤5 的像素占比不低于此值判欠曝（默认 {defaults.shadow_clip}%%）",
    )

    report_command = commands.add_parser(
        "report",
        parents=[common],
        description="只读地报告：簇数、测量条件与试用轨迹（不重建、不写业务表）",
    )
    report_command.add_argument("--db", default=None, help="SQLite 数据库路径")
    report_command.add_argument(        "--folder",
        default=None,
        help="照片根目录（自动定位 .cull/cull.sqlite）",
    )

    decide = commands.add_parser(
        "decide",
        parents=[common],
        description="给一张照片记 keep/drop 标记（只写库，不碰文件）",
    )
    decide.add_argument("--db", required=True, help="SQLite 数据库路径")
    decide.add_argument("--photo", type=int, help="照片 id（scan 的产物）")
    decide.add_argument("--keep", action="store_true", help="建议保留")
    decide.add_argument("--drop", action="store_true", help="建议不留")
    decide.add_argument("--undo", type=int, help="撤销这条决策 id（不需要照片还在盘上）")

    purge_command = commands.add_parser(
        "purge",
        parents=[common],
        description="把已标不要且未锁定的照片移到隔离目录（默认仅预览，加 --apply 执行）",
    )
    purge_command.add_argument("--db", required=True, help="SQLite 数据库路径")
    purge_command.add_argument("--trash-dir", dest="trash_dir", help="自定义隔离根目录")
    purge_command.add_argument("--apply", action="store_true", help="确认执行磁盘移动")

    restore_command = commands.add_parser(
        "restore",
        parents=[common],
        description="从隔离目录按批次或单张原路放回",
    )
    restore_command.add_argument("--db", required=True, help="SQLite 数据库路径")
    restore_command.add_argument("--batch", type=int, help="按隔离批次 id 整批放回")
    restore_command.add_argument("--photo", type=int, help="按照片 id 单张放回")

    search_command = commands.add_parser(
        "search",
        parents=[common],
        description="按自然语言或地点/媒体筛选照片与视频（纯本地离线，只读）",
    )
    search_command.add_argument("query", nargs="?", default="", help="查询词（如「三亚 吃早饭」）")
    search_command.add_argument("--db", default=None, help="SQLite 数据库路径")
    search_command.add_argument(        "--folder",
        default=None,
        help="照片根目录（自动定位 .cull/cull.sqlite）",
    )
    search_command.add_argument(
        "--media",
        choices=("all", "photo", "video"),
        default="all",
        help="媒体类型筛选（默认 all）",
    )
    search_command.add_argument("--place", default=None, help="显式地点过滤")
    search_command.add_argument("--limit", type=int, default=60, help="最多返回条数（默认 60）")

    places_command = commands.add_parser(
        "places",
        parents=[common],
        description="列出库内所有已知场地及照片/视频计数（只读）",
    )
    places_command.add_argument("--db", default=None, help="SQLite 数据库路径")
    places_command.add_argument(        "--folder",
        default=None,
        help="照片根目录（自动定位 .cull/cull.sqlite）",
    )

    show_command = commands.add_parser(
        "show",
        parents=[common],
        description="查看单条素材的完整只读事实（路径、EXIF、信号、场地、同组连拍与伴生）",
    )
    show_command.add_argument("photo_id", type=int, help="素材 photo_id")
    show_command.add_argument("--db", default=None, help="SQLite 数据库路径")
    show_command.add_argument(        "--folder",
        default=None,
        help="照片根目录（自动定位 .cull/cull.sqlite）",
    )

    brief_command = commands.add_parser(
        "brief",
        parents=[common],
        description="只读图库画像：可用素材盘子、章节、索引覆盖、地点/人物/主题与技术分布",
    )
    brief_command.add_argument("--db", default=None, help="SQLite 数据库路径")
    brief_command.add_argument(
        "--folder",
        default=None,
        help="照片根目录（自动定位 .cull/cull.sqlite）",
    )
    brief_command.add_argument(
        "--scope",
        choices=("usable", "all"),
        default="usable",
        help="宏观聚合范围（默认 usable：排除 dropped 与隔离；all：全库活跃+隔离）",
    )
    brief_command.add_argument(
        "--chapter-gap-hours",
        dest="chapter_gap_hours",
        type=float,
        default=6.0,
        help="相邻素材间隔大于此小时数切新章（默认 6，必须 > 0）",
    )
    brief_command.add_argument(
        "--top-k",
        dest="top_k",
        type=int,
        default=None,
        help="places/persons/themes 最多返回条数（默认 10，>= 1）",
    )
    brief_command.add_argument(
        "--reps",
        type=int,
        default=None,
        help="章节/地点/人物/主题附带代表素材指针数（默认 3，>= 0）",
    )
    brief_command.add_argument(
        "--chapter",
        default=None,
        help="切换为章节展开模式（如 ch-01、undated）",
    )
    brief_command.add_argument(
        "--media",
        choices=("all", "video", "photo"),
        default=None,
        help="章节展开按媒体类型过滤（默认 all，仅与 --chapter 组合）",
    )
    brief_command.add_argument(
        "--starred-only",
        dest="starred_only",
        action="store_true",
        default=None,
        help="章节展开仅返回有生效 star 标记的素材（仅与 --chapter 组合）",
    )
    brief_command.add_argument(
        "--limit",
        type=int,
        default=None,
        help="章节展开最多返回镜头条数（默认 100，>= 1，仅与 --chapter 组合）",
    )

    index_search_command = commands.add_parser(
        "index-search",
        parents=[common],
        description="回填离线场地标注并增量计算本地语义索引（照片 + 视频关键帧）",
    )
    index_search_command.add_argument("--db", required=True, help="SQLite 数据库路径")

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
