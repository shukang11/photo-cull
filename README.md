# Cull

English | [简体中文](README.zh-CN.md)

[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-3776AB?style=flat-square)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-2ea44f?style=flat-square)](LICENSE)

A local-first photo culling tool. Point it at a folder of photos to group bursts, flag obvious blur and exposure issues, and review everything in a keyboard-driven darkroom—without uploading anything or deleting originals.

![Cull darkroom interface](docs/assets/darkroom-preview.png)

## Why Cull

Coming back from a trip with hundreds of photos usually means spending time opening, zooming, and comparing near-identical shots. Cull focuses strictly on that step:

1. **Group & flag** — Groups burst shots by camera and capture time (with optional local visual similarity clustering) and flags technical flaws: blur, blown highlights, and crushed shadows. No aesthetic scoring—the final call is always yours.
2. **Review from the keyboard** — Flip through groups in a full-screen darkroom, inspect at 100% zoom, and mark photos to drop, protect, or star.
3. **Quarantine safely** — Confirmed drops are moved—never deleted—into `<folder>/_cull_trash/<batch>/` alongside their Apple companion files, and can be restored to their original paths at any time.

![Keyboard-first darkroom review](docs/assets/demo-darkroom.gif)

<details>
<summary>More demos: Overview filtering & reversible quarantine</summary>

#### Overview & Album Filtering
Track review progress, estimated reclaimable space, and daily distribution, then jump straight into filtered album views.

![Overview and album filtering](docs/assets/demo-overview.gif)

#### Safe Quarantine & Restore
Move rejected photos into `_cull_trash` in batches and restore any batch or individual photo back to its original location.

![Quarantine and restore](docs/assets/demo-quarantine.gif)

</details>

## Features

- **Non-destructive by default** — Everything stays kept until you explicitly confirm quarantine. Cull never permanently deletes files and never modifies macOS `.photoslibrary` packages directly.
- **Smart burst grouping & objective darkroom sorting** — Splits accidental scene changes inside time windows using local visual embeddings (`dinov2-small`), and lets you toggle compare views and the bottom filmstrip between chronological order and an objective technical-priority order (no defect flags first, then descending sharpness—no aesthetic scores).
- **Offline semantic search & place tags** — Search photos and videos in Chinese or English with local SigLIP2 embeddings (`siglip2-b16-224`), jump directly to the best-matching second (`@mm:ss`) of a video in the darkroom, and filter by offline GPS/folder/manual place tags. Place queries accept English aliases, case variants, and common suffixes; low-score noise is filtered by default with a "show weak results" fallback, and an empty index shows an explicit start-indexing prompt.
- **Automatic background indexing & vision tiers** — After scanning a library, a background queue runs place backfill, photo/video semantic indexing, and optional analysis stages in order with live progress and pause/resume. Vision work adapts to a hardware tier (`auto` / `light` / `balanced` / `high`) and uses an optional Apple Silicon MLX backend when installed, falling back to ONNX CPU automatically.
- **Optional local understanding** — Optional VLM descriptions (stored in FTS5 for hybrid text + vector search) and optional local face clustering/naming and object labeling are available only when the corresponding optional local runtimes are installed; person/object runtimes are not installed by default with `uv sync`. Face clustering and naming stay within a single library.
- **Lossless two-stage video trim** — Mark `I`/`O` trim range on standalone videos in the darkroom with range loop preview; disk stays untouched until purge. Confirmed trims use lossless `-c copy` with keyframe snapping and a `_trim` suffix, move originals to `_cull_trash`, preserve container metadata (including Apple QuickTime creation date and ISO 6709 location tags), inherit places/marks/semantic embeddings, and restore without name conflicts.
- **Apple companion file awareness** — Moves and restores matching `.MOV` (Live Photo), `.AAE`, `IMG_O*.AAE`, and `IMG_E*` edited photo/video companions together so no orphan files are left behind.
- **HEIC, Live Photo & standalone videos** — Native support for HEIC/HEIF, JPEG, and standalone `.mov` / `.mp4` / `.m4v` clips. Live Photos support auto-play on entry, `V` replay, `M` sound toggle, and hover/press-and-hold playback. Ordinary videos auto-play muted in the darkroom and album grid (switchable between viewport auto-play and hover-only), with built-in poster extraction and automatic on-demand H.264 compatibility transcoding (`?compat=1`).
- **Local and lightweight** — Binds only to `127.0.0.1` with zero cloud dependencies. `uv sync` includes the ONNX runtime (`onnxruntime` / `numpy` / `tokenizers`) and video tooling (`imageio-ffmpeg`) out of the box, with model weights downloaded only on demand. Optional `mlx` / `vlm` extras are opt-in for Apple Silicon acceleration and VLM descriptions.
- **Read-only CLI for scripts & agents** — Query places, search photos/videos with file paths and video match offsets, and inspect single-item details via `cull places`, `cull search`, `cull show`, and `cull report` using `--folder <dir> --format json`.
- **Incremental scanning & transparent cache** — Stores metadata, thumbnails, and on-demand video compat caches under `<folder>/.cull/` (`cull.sqlite`, `thumbs/`, `video_cache/`), detects external changes on rescan, automatically skips `.cull` and `_cull_trash`, and exposes local cache size and folder reveal in **Library** settings.

## Quick Start

Requires Python 3.12+ and [`uv`](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/shukang11/photo-cull.git
cd photo-cull
uv sync

# Scan, score, group, and open the local darkroom in one step
uv run cull /path/to/your/photos
```

You can also launch the workspace picker without a path or edit global defaults:

```bash
uv run cull
uv run cull config
```

By default, the web interface listens on `http://127.0.0.1:8765`.

### Common Options

- `--db <path>` — Custom SQLite database path (default: `<folder>/.cull/cull.sqlite`)
- `--port <int>` — Local server port (default: `8765`)
- `--time-window <int>` — Burst grouping window in seconds (default: `10`)
- `--mode <auto|time|visual>` — Grouping mode (default: `auto`)
- `--no-browser` — Start the server without opening a browser tab
- `--calibrate` — Show calibration controls for group and signal feedback

### Local Visual Model Weights & Video Support

Visual clustering runtime (`onnxruntime` / `numpy`) and video support (`imageio-ffmpeg`) are included by default via `uv sync`. To pull the local DINOv2-small weights on demand for visual similarity clustering and scene-change splitting:

```bash
uv run cull model pull
```

To pull the local SigLIP2 weights on demand for semantic search, pass its model id:

```bash
uv run cull model pull --model siglip2-b16-224/1
```

Optional Apple Silicon acceleration is available via the `mlx` extra (`uv sync --extra mlx`), and optional VLM descriptions via the `vlm` extra. Person/object indexing depends on optional local runtimes that are not installed by default with `uv sync`.

<details>
<summary>Step-by-step CLI commands (all support <code>--format json</code>)</summary>

```bash
# 1. Index photos and EXIF metadata incrementally
uv run cull scan /path/to/photos --db ./cull.sqlite

# 2. Group burst shots by device and capture time
uv run cull group --db ./cull.sqlite --time-window 10

# 3. Compute blur, overexposure, and underexposure signals
uv run cull rate --db ./cull.sqlite

# 4. Launch the local darkroom review UI
uv run cull review --db ./cull.sqlite --port 8765

# 5. Preview or apply quarantine to _cull_trash
uv run cull purge --db ./cull.sqlite
uv run cull purge --db ./cull.sqlite --apply

# 6. Restore a batch or a single photo from quarantine
uv run cull restore --db ./cull.sqlite --batch 1
uv run cull restore --db ./cull.sqlite --photo 42

# 7. Print a read-only summary report, list places, search, or inspect one item
uv run cull report --folder /path/to/photos --format json
uv run cull places --folder /path/to/photos --format json
uv run cull search "beach" --folder /path/to/photos --format json
uv run cull show 42 --folder /path/to/photos --format json

# 8. Backfill places and build or resume the local semantic search index
uv run cull index-search --db ./cull.sqlite

# 9. Compute local visual embeddings for grouping (after pulling DINOv2 weights)
uv run cull embed --db ./cull.sqlite --model dinov2-small/1
```

</details>

## Keyboard Shortcuts

Action keys (drop, protect, star) can be customized from the **Library** menu in the bottom-left corner and are saved in your browser.

| Key | Action | Notes |
|---|---|---|
| `←` / `→` | Previous / next photo | Flows seamlessly across groups |
| `↑` / `↓` | Previous / next group | Jump group by group |
| `Enter` | Toggle 100% zoom | Opens the photo when in Album view |
| `Esc` | Back / exit | Exits 100% zoom, closes modals, or returns to Album |
| `C` or `Delete` / `Backspace` | Mark as drop / restore | Letter key is customizable; `Delete`/`Backspace` always work |
| `A` | Protect / unprotect | Locks a photo against dropping and quarantine |
| `S` | Star / favorite | Customizable |
| `Space` | Play / pause video | For standalone videos in the darkroom |
| `M` | Mute / unmute | Shared across standalone videos and Live Photos |
| `V` | Replay Live Photo | Available for photos paired with a `.MOV` file (also supports hover & press-and-hold) |
| `I` / `O` | Set trim start / end | Standalone videos in the darkroom; the selected range loops for preview |

## Development

Run the full verification suite (`ruff`, `mypy --strict`, and `pytest`):

```bash
uv run python scripts/verify.py
```

Safety note: static checks in `tests/test_dependency_rules.py` enforce that no module under `src/cull/` calls `unlink`, `remove`, or `rmtree`.

## License

[MIT](LICENSE) © 2026 shukang
