# Cull

[English](README.md) | 简体中文

[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-3776AB?style=flat-square)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-2ea44f?style=flat-square)](LICENSE)

本地优先的照片筛选工具。指定一个照片文件夹，Cull 会按拍摄设备与连拍时间自动归组、标出明显的模糊与曝光问题，让你在全屏暗房里用键盘快速筛选——全程本地运行，不上传云端，也不直接删除原图。

![Cull 暗房界面](docs/assets/darkroom-preview.png)

## 工作方式

旅行或活动拍完几百张照片，真正耗精力的是逐张点开、放大、反复对比连拍。Cull 只聚焦这一件事：

1. **归组与标记** — 按同设备连拍时间自动归组（可选启用本地视觉相似度归组），并标出模糊、高光过曝、暗部欠曝三项客观瑕疵。不做美学打分，留哪张始终由你决定。
2. **键盘看片** — 在全屏暗房中用方向键快速切换连拍，`Enter` 查看 100% 原图细节，随时标记淘汰、保护或星标。
3. **安全隔离** — 二次确认后，被淘汰的照片只会连同苹果伴生文件一起移入 `<照片目录>/_cull_trash/<批次>/`，不执行真删，随时可以按批次或单张放回原路径。

![暗房键盘筛选演示](docs/assets/demo-darkroom.gif)

<details>
<summary>更多演示：概览筛选与可撤销隔离</summary>

#### 概览与相册筛选
查看复核进度、预计可释放空间和按天分布，点击对应条目直接带筛选条件进入相册视图。

![概览与相册筛选](docs/assets/demo-overview.gif)

#### 安全隔离与一键还原
确认后将淘汰照片按批次移入 `_cull_trash`，需要时可按批次或单张还原回原位置。

![安全隔离与还原](docs/assets/demo-quarantine.gif)

</details>

## 主要特性

- **默认保留，永不真删** — 筛选阶段只写本地数据库标记，不改动原图；隔离时仅做目录移动，支持随时放回，且绝不直接修改 macOS `.photoslibrary` 内部文件。
- **苹果伴生文件联动** — 移入隔离或还原时，自动联动同名 `.MOV`（Live Photo）、`.AAE`、`IMG_O*.AAE` 与 `IMG_E*` 修饰版照片/视频伴生文件，不留孤儿文件。
- **支持 HEIC、Live Photo 与独立视频** — 原生支持 HEIC/HEIF、JPEG 与独立 `.mov` / `.mp4` / `.m4v` 视频。Live Photo 支持切入自动播放、`V` 键重播、`M` 键声音开关以及悬停/长按即时预览；普通视频在暗房静音循环播放、在相册网格支持「视口自动静音预览 / 仅悬停播放」切换，安装可选 `video` 扩展后可在浏览器无法解码 HEVC / HDR 时自动按需 H.264 兼容转码（`?compat=1`）。
- **纯本地、轻量运行** — 服务仅监听 `127.0.0.1`，无任何云端上传路径。默认纯 CPU 运行，零模型下载；可按需安装 `vision` 扩展启用本地 DINOv2 画面归组，或安装 `video` 扩展启用视频封面抽帧与兼容转码。
- **增量扫描与透明缓存** — 索引、缩略图与视频兼容缓存保存在 `<照片目录>/.cull/`（`cull.sqlite`、`thumbs/`、`video_cache/`），重扫仅处理新增或变动文件，自动跳过 `.cull` 与 `_cull_trash`，并可在「图库」设置中查看缓存占用与一键打开缓存目录。

## 快速开始

需要 Python 3.12+ 和 [`uv`](https://docs.astral.sh/uv/)。

```bash
git clone https://github.com/shukang11/photo-cull.git
cd photo-cull
uv sync

# 一条命令完成扫描、评分、归组并打开本地暗房页面
uv run cull /path/to/your/photos
```

也可以不带路径启动工作区选择页，或查看和修改全局默认配置：

```bash
uv run cull
uv run cull config
```

默认监听本地地址 `http://127.0.0.1:8765`。

### 常用选项

- `--db <path>` — 指定 SQLite 数据库路径（默认：`<照片目录>/.cull/cull.sqlite`）
- `--port <int>` — 指定本地端口（默认：`8765`）
- `--time-window <int>` — 连拍归组的时间窗口秒数（默认：`10`）
- `--no-browser` — 启动服务但不自动打开浏览器
- `--calibrate` — 显示分组反馈与信号标定控件

### 可选：本地视觉相似度归组与视频支持

如果需要结合画面相似度进行归组，可安装 `vision` 扩展：

```bash
uv sync --extra vision
```

如果需要视频封面抽帧、元数据读取以及 HEVC / 10-bit HDR 视频与 Live Photo 的按需 H.264 兼容转码，可安装 `video` 扩展：

```bash
uv sync --extra video
```

<details>
<summary>分步 CLI 命令（均支持 <code>--format json</code>）</summary>

```bash
# 1. 增量扫描目录与 EXIF 信息
uv run cull scan /path/to/photos --db ./cull.sqlite

# 2. 按同设备与拍摄时间归组
uv run cull group --db ./cull.sqlite --time-window 10

# 3. 计算模糊、过曝、欠曝信号
uv run cull rate --db ./cull.sqlite

# 4. 启动本地暗房页面
uv run cull review --db ./cull.sqlite --port 8765

# 5. 预览或执行移入 _cull_trash 隔离目录
uv run cull purge --db ./cull.sqlite
uv run cull purge --db ./cull.sqlite --apply

# 6. 按批次或单张放回原路径
uv run cull restore --db ./cull.sqlite --batch 1
uv run cull restore --db ./cull.sqlite --photo 42

# 7. 查看只读统计报告
uv run cull report --db ./cull.sqlite
```

</details>

## 快捷键

动作键（淘汰 / 保护 / 星标）可在页面左下角「图库」中自定义，并自动保存在本地浏览器。

| 快捷键 | 作用 | 说明 |
|---|---|---|
| `←` / `→` | 上一张 / 下一张 | 自动跨组衔接 |
| `↑` / `↓` | 上一组 / 下一组 | 按组跳转 |
| `Enter` | 切换 100% 原图缩放 | 在相册视图中按 `Enter` 进入暗房 |
| `Esc` | 返回 / 退出 | 依次退出 100% 缩放、关闭弹窗或返回相册 |
| `C` 或 `Delete` / `Backspace` | 标记淘汰 / 恢复保留 | 字母键可自定义；`Delete` / `Backspace` 固定可用 |
| `A` | 保护 / 取消保护 | 加锁后不可标记淘汰或移入隔离 |
| `S` | 星标 / 收藏 | 可自定义 |
| `Space` | 播放 / 暂停视频 | 在暗房播放独立视频时可用 |
| `M` | 静音 / 开启声音 | 独立视频与 Live Photo 共用，偏好保存在本地 |
| `V` | 重播 Live Photo | 仅对带同名 `.MOV` 的照片有效（同时支持悬停与长按播放） |

## 开发与验证

运行完整检查（`ruff`、`mypy --strict` 与 `pytest`）：

```bash
uv run python scripts/verify.py
```

安全约束：`tests/test_dependency_rules.py` 中的静态检查禁止 `src/cull/` 下任何模块调用 `unlink`、`remove` 或 `rmtree`。

## License

[MIT](LICENSE) © 2026 shukang
