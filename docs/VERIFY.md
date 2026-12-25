# VERIFY —— Launch / Doctor / Drive / Evidence / Cleanup

本文件只汇总仓库里已有的命令与落盘位置，不另造验证入口，也不复述会过期的测试数或耗时；实际数字以命令输出为准。

## Launch

```bash
uv run cull review --db <path> --port <port>
```

- 默认只绑 `127.0.0.1`，默认端口 `8765`；`--db` 指向 SQLite 库。
- 就绪判定：访问 `http://127.0.0.1:<port>/api/session` 返回 HTTP 200 即可。例如：

```bash
uv run python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:<port>/api/session', timeout=3)"
```

- teardown：前台运行时 `Ctrl+C`；后台启动时只停止**自己启动的**进程（记录 PID 后 `kill <pid>` 并等待退出，必要时再终止），不要按名字杀其它 `cull` 进程。

## Doctor

只读环境与前置检查，不写业务数据：

```bash
uv --version
uv run cull --help
uv run pytest tests/test_dependency_rules.py tests/test_agent_docs.py -q
wc -c AGENTS.md
```

试用源库（默认 `data/trial-isolated/larger/trial.sqlite`）存在性与只读打开核对：

```bash
if test -f data/trial-isolated/larger/trial.sqlite; then
  uv run cull report --db data/trial-isolated/larger/trial.sqlite --format json >/dev/null \
    && echo "trial source read-only ok"
else
  echo "trial source missing: 浏览器回归将跳过"
fi
```

`wc -c AGENTS.md` 用于核对 `tests/test_agent_docs.py` 的系统提示词预算门禁；`test_dependency_rules.py` 是源码只读/防删与模块边界的静态门禁。

## Drive

按层串联既有入口，前一层失败不进入下一层：

1. **唯一验证入口**（ruff → mypy → pytest，遇错即停）：

```bash
uv run python scripts/verify.py
```

2. **试用批次回归**（SQLite 在线备份 → 浏览器端到端 → 前后 `cull report` → 核对源库与照片 stat）：

```bash
uv run python scripts/trial_regression.py
# 或指定干净的试用源库：
uv run python scripts/trial_regression.py --source <source.sqlite>
```

   前置：源库存在且为干净起点（无标记/复核/轨迹）；本机有 `uv`、Playwright 所需的 Microsoft Edge（测试用 `channel="msedge"`）。源库缺失时脚本退出并提示，不拿合成批次冒充；源库不干净时直接拒绝。

3. **浏览器场景**（可单独运行，由 `trial_regression.py` 传入副本库时只跑场景）：

```bash
uv run --with playwright pytest tests/test_trial_browser.py -q
```

   前置：默认或 `CULL_TRIAL_SOURCE` 指定的试用源库存在、本机可启动 Edge。源库不在盘上时整个文件按测试标记跳过；Playwright 未安装时 fixture 跳过。只读源库/照片，只改独立副本库与独立缓存。

## Evidence

- 改动汇报必须附真实运行证据：实际执行的命令、输入路径、关键输出/退出码，以及该批数据是否适用（遵守 P5）。
- **未实测不写结论**；没有真实导入样本时只验证管线，不产出阈值结论或 GO/NO-GO（遵守 M5）。
- `scripts/trial_regression.py` 每次生成新的运行目录 `data/trial-isolated/regression/<timestamp>-<label>/`，内含：
  - `batch.sqlite`（源库的 SQLite 在线备份副本）
  - `summary.json`（源库/照片是否未变、浏览器退出码、前后报告摘要）
  - `server.log`
  - `evidence/report-before.json`、`evidence/report-after.json`
  - `evidence/pytest.log`
  - `evidence/manifest.json`
  - `evidence/screenshots/`
- 单独运行浏览器场景默认把副本、日志、截图与 manifest 落在 `data/trial-isolated/regression/` 下自己的运行目录。

## Cleanup

- 只停止自己启动的临时审查服务进程，保留所有生成的验证证据目录与报告。
- 不删除源照片、源 SQLite、试用源库或 `data/trial-isolated/regression/` 下的证据；需要清理临时进程时按上面 Launch 的方式定向 teardown。
