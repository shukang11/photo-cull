# Cull

**本地优先的 AI 辅助挑片工具（AI-Assisted Culling）** —— 给一个装满照片的文件夹，按「同设备 + 连拍时间」自动归组、标记清晰度/曝光瑕疵，让你在全屏暗房里用键盘快速拍板；全程本地运行、永不真删、绝不上云。

<!--
TODO: 开源发布前填入脱敏后的暗房界面截图或演示录屏（例如 docs/assets/demo.gif）
![Cull 暗房审片界面](docs/assets/darkroom-preview.png)
-->

> **演示预览占位**：暗房看片、连拍切簇与安全隔离放回录屏待补充。

---

## 核心特性与设计立场

摄影行业区分 **AI-Automated Culling**（AI 替你决定留哪张）与 **AI-Assisted Culling**（工具帮你归组与标出瑕疵，决定权始终归你）。**Cull 坚定站在后者**，围绕三条硬边界构建：

1. **不做 AI 美学打分（AI-Assisted，非 Automated）**
   只做可验证、可反驳的客观事实：同设备连拍时间切簇，以及清晰度（糊）、高光过曝、暗部欠曝三项技术信号。保留还是淘汰，由你在 100% 原图下亲自拍板。
2. **永不真删，安全隔离可随时放回**
   - **默认保留**：审片阶段只写本地 SQLite 标记，不碰原图；支持「保护锁」防止误标。
   - **同盘安全隔离**：在「待删清单」二次确认后，仅通过同盘 `os.rename` 将淘汰照片移入 `<相册>/_cull_trash/<批次>/` 并写入 `manifest.json`，支持在网页端或命令行按批/按张一键原路放回。
   - **代码级硬护栏**：仓库内置 AST 静态测试（`tests/test_dependency_rules.py`），硬性禁止 `src/cull/` 下任何模块出现 `unlink` / `remove` / `rmtree` 调用。
3. **纯本地、极轻量、HEIC 开箱即用**
   - **零模型下载，纯 CPU 5 个运行时依赖**（`fastapi`、`uvicorn`、`jinja2`、`pillow`、`pillow-heif`），无需 GPU，不下载几 GB 权重。
   - **只绑 `127.0.0.1`**，架构上不存在任何云端上传路径。
   - **HEIC / HEIF / JPEG 开箱即用**，支持增量重扫与盘外变动感知。

---

## 3 分钟 Quickstart

环境要求：Python 3.12+ 与 [`uv`](https://docs.astral.sh/uv/)。

```bash
git clone <repo-url>
cd photo-cull
uv sync

# 一行启动：自动完成增量扫描 → 连拍切簇 → 瑕疵评分 → 打开本地暗房审查页
uv run cull open /path/to/your/photos
```

默认会在 `<照片文件夹>/.cull/cull.sqlite` 落库并缓存缩略图（重扫时自动跳过 `.cull` 与 `_cull_trash` 目录），服务只监听 `http://127.0.0.1:8765`。

常用选项：

- `--db <path>`：自定义 SQLite 数据库路径
- `--port <int>`：指定本地端口（默认 `8765`）
- `--time-window <int>`：调整连拍切簇相邻时间窗秒数（默认 `10`）
- `--no-browser`：启动服务但不自动打开浏览器
- `--calibrate`：开启标定诊断视图（分组反馈与信号表态）

<details>
<summary>高级用法：分步 CLI 命令（支持 <code>--format json</code>）</summary>

```bash
# 1. 增量索引文件夹（文件事实 + EXIF）
uv run cull scan /path/to/photos --db ./cull.sqlite

# 2. 按「同设备 + 时间相邻」切簇（默认 10s 窗口）
uv run cull group --db ./cull.sqlite --time-window 10

# 3. 计算清晰度 / 过曝 / 欠曝信号
uv run cull rate --db ./cull.sqlite

# 4. 启动本地暗房审查页（只绑 127.0.0.1）
uv run cull review --db ./cull.sqlite --port 8765

# 5. 查看待移出隔离预览 / 确认执行移入 _cull_trash
uv run cull purge --db ./cull.sqlite
uv run cull purge --db ./cull.sqlite --apply

# 6. 从隔离目录按批次或单张原路放回
uv run cull restore --db ./cull.sqlite --batch 1
uv run cull restore --db ./cull.sqlite --photo 42

# 7. 查看只读统计报告
uv run cull report --db ./cull.sqlite
```

</details>

---

## 暗房快捷键速查

默认快捷键避开浏览器 Vim 插件常用键，动作键（不要 / 保护 / 星标）可在页面左下角「**图库**」中自由改键并自动保存到本地浏览器。

| 快捷键 | 作用 | 说明 |
|---|---|---|
| `←` / `→` | 上一张 / 下一张 | 自动跨组衔接 |
| `↑` / `↓` | 上一组 / 下一组 | 整组快速跳转 |
| `Enter` | 切换 100% 原图缩放 | 在「总览」视图中按 `Enter` 进入看片 |
| `Esc` | 返回 / 退出 | 依次退出 100% 缩放、关闭弹窗、返回总览或看片 |
| `C` 或 `Delete` / `Backspace` | 标为「不要」/ 恢复保留 | 字母键可自定义；`Delete`/`Backspace` 固定可用 |
| `A` | 保护 / 取消保护 | 加锁后禁止标为「不要」与隔离，可自定义 |
| `S` | 喜欢 / 星标 | 可自定义 |

---

## v0.2 Roadmap

后续规划详见 [`.agents/notes/proposed/2026-11-24-v02-roadmap.md`](.agents/notes/proposed/2026-11-24-v02-roadmap.md)：

- **苹果导出目录伴生文件联动**：识别同名 `.HEIC` + `.MOV`、`.AAE` 调整文件、`IMG_E*` 修饰图，隔离移出与放回时联动处理，不留孤儿文件（坚守 P2 安全底线，**绝不直接修改 macOS `.photoslibrary` 内部原图**）。
- **Live Photo 最小联动 + 静音自动播放**：导出目录中同名 `.HEIC` + 短 `.MOV` 配对，暗房看片支持原生 `<video>` 静音自动播放（不引入 `ffmpeg` 重依赖，不支持 HEVC 解码的浏览器优雅降级并提示）。
- **普通视频支持**（独立里程碑）：HTTP `Range` 流式播放、封面抽帧、跳过静态像素瑕疵评分链路。
- **一键安装包 / 桌面封装**：视开源后真实用户反馈按 macOS / Windows 需求推进。

---

## 开发与验证

本仓库使用单一验证入口，按顺序执行 `ruff`、`mypy --strict` 与全量 `pytest`：

```bash
uv run python scripts/verify.py
```

## License

[MIT](LICENSE) © 2026 shukang
