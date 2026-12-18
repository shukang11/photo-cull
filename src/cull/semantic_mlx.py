"""可选 Apple Silicon MLX SigLIP2 视觉编码器（v0.5 Phase 2A L1）。

* 完整实现 ``semantic.SemanticEncoder`` 协议（``kind`` / ``dim`` / ``is_available`` /
  ``encode_images`` / ``encode_text``），与 ONNX 编码器共享同一 SigLIP2 权重空间。
* 仅在真正加载时延迟导入 ``mlx.core`` / ``mlx.nn`` 与 ``tokenizers``；零 ``torch`` /
  ``transformers`` 依赖。
* 权重键名对齐 HuggingFace ``google/siglip2-base-patch16-224`` 的
  ``model.safetensors``：Vision Transformer + MAP attention pooling head，
  Text Transformer + EOS / last-token projection。
"""

from __future__ import annotations

import contextlib
import importlib.util
import math
import threading
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Final

from PIL import Image

from cull.semantic import (
    SIGLIP2_DIM,
    SIGLIP2_INPUT_SIZE,
    SIGLIP2_KIND,
    SIGLIP2_MAX_LENGTH,
    SemanticUnavailableError,
    resolve_siglip2_dir,
)

SIGLIP2_MLX_WEIGHTS_FILE: Final = "model.safetensors"
SIGLIP2_TOKENIZER_FILE: Final = "tokenizer.json"
_PATCH_SIZE: Final = 16
_LAYER_NORM_EPS: Final = 1e-6
_NUM_HEADS: Final = 12
_HIDDEN_SIZE: Final = 768
_MAX_TEXT_LENGTH: Final = SIGLIP2_MAX_LENGTH


def mlx_runtime_installed() -> bool:
    """检查 ``mlx`` 可选包是否已安装（不导入其扩展模块）。"""
    try:
        return importlib.util.find_spec("mlx") is not None
    except (ImportError, ModuleNotFoundError, ValueError):
        return False


def _gelu_tanh(mx: Any, x: Any) -> Any:
    return 0.5 * x * (1.0 + mx.tanh(math.sqrt(2.0 / math.pi) * (x + 0.044715 * x * x * x)))


class MlxSiglip2Encoder:
    """基于 MLX Metal GPU 的 SigLIP2 图文双塔编码器（可选加速后端）。"""

    def __init__(self, *, model_dir: Path | None = None) -> None:
        self.kind = SIGLIP2_KIND
        self.dim = SIGLIP2_DIM
        self._model_dir = model_dir
        self._mx: Any = None
        self._weights: dict[str, Any] = {}
        self._tokenizer: Any = None
        self._loaded = False
        self._vision_ready = False
        self._compiled_vision: dict[tuple[int, ...], Any] = {}
        self._compile_disabled = False
        self._prep_lock = threading.Lock()
        self._prep_executor: ThreadPoolExecutor | None = None

    def _weights_dir(self) -> Path:
        return resolve_siglip2_dir(self._model_dir)

    def is_available(self) -> bool:
        if not mlx_runtime_installed():
            return False
        weights_path = self._weights_dir() / SIGLIP2_MLX_WEIGHTS_FILE
        return weights_path.is_file() and weights_path.stat().st_size > 0

    def _ensure_loaded(self, *, ensure_vision: bool = False) -> None:
        if not self._loaded:
            weights_dir = self._weights_dir()
            weights_path = weights_dir / SIGLIP2_MLX_WEIGHTS_FILE
            tokenizer_path = weights_dir / SIGLIP2_TOKENIZER_FILE
            if not mlx_runtime_installed():
                raise SemanticUnavailableError(
                    "尚未安装可选 MLX 加速后端，请运行：uv sync --extra mlx"
                )
            if not weights_path.is_file() or weights_path.stat().st_size <= 0:
                raise SemanticUnavailableError(
                    f"尚未准备 MLX SigLIP2 权重（缺少 {SIGLIP2_MLX_WEIGHTS_FILE}）"
                )
            try:
                import mlx.core as mx
                import mlx.nn  # noqa: F401  # 保留延迟导入边界，确认 mlx.nn 可用
                from tokenizers import Tokenizer
            except ImportError as exc:
                raise SemanticUnavailableError(
                    "尚未安装可选 MLX 加速后端，请运行：uv sync --extra mlx"
                ) from exc

            loaded = mx.load(str(weights_path))
            weights: dict[str, Any] = {}
            converted_vision: list[Any] = []
            converted_other: list[Any] = []
            seen_vision: set[int] = set()
            seen_other: set[int] = set()
            if isinstance(loaded, dict):
                for raw_key, value in loaded.items():
                    key = str(raw_key)
                    is_vision = key.startswith(("vision_model.", "model.vision_model."))
                    if getattr(value, "dtype", None) == mx.float32:
                        value = value.astype(mx.float16)
                        seen = seen_vision if is_vision else seen_other
                        target = converted_vision if is_vision else converted_other
                        if id(value) not in seen:
                            seen.add(id(value))
                            target.append(value)
                    weights[key] = value
                    if key.startswith("model."):
                        weights[key[len("model.") :]] = value
            self._mx = mx
            self._weights = weights
            tokenizer = Tokenizer.from_file(str(tokenizer_path))
            tokenizer.no_padding()
            tokenizer.enable_truncation(max_length=_MAX_TEXT_LENGTH)
            self._tokenizer = tokenizer
            self._loaded = True
            # 加载时把 fp16 转换一次做实，避免每次前向重复 lazy cast；
            # 纯文本查询不急着把视觉权重拉上 GPU，等 encode_images 时再一次性 eval。
            if ensure_vision:
                to_eval = list(converted_vision) + list(converted_other)
            else:
                to_eval = list(converted_other)
            if to_eval:
                mx.eval(to_eval)
            if ensure_vision:
                self._vision_ready = True
        if ensure_vision and not self._vision_ready:
            mx = self._mx
            vision_arrays: list[Any] = []
            seen_ids: set[int] = set()
            for key, value in self._weights.items():
                if not key.startswith("vision_model."):
                    continue
                if id(value) in seen_ids:
                    continue
                seen_ids.add(id(value))
                vision_arrays.append(value)
            if vision_arrays:
                mx.eval(vision_arrays)
            self._vision_ready = True

    # ------------------------------------------------------------ 权重与算子辅助

    def _optional_w(self, *names: str) -> Any | None:
        for name in names:
            if name in self._weights:
                return self._weights[name]
        return None

    def _w(self, *names: str) -> Any:
        weight = self._optional_w(*names)
        if weight is None:
            raise SemanticUnavailableError(f"MLX SigLIP2 权重缺少键：{names[0]}")
        return weight

    def _linear(self, x: Any, weight: Any, bias: Any | None = None) -> Any:
        mx = self._mx
        out = mx.matmul(x, mx.transpose(weight))
        if bias is not None:
            out = out + bias
        return out

    def _layer_norm(self, x: Any, weight: Any, bias: Any) -> Any:
        mx = self._mx
        return mx.fast.layer_norm(x, weight, bias, _LAYER_NORM_EPS)

    def _layer_count(self, prefix: str) -> int:
        indices: set[int] = set()
        for key in self._weights:
            if not key.startswith(prefix + "."):
                continue
            rest = key[len(prefix) + 1 :]
            head = rest.split(".", 1)[0]
            if head.isdigit():
                indices.add(int(head))
        return max(indices) + 1 if indices else 12

    def _multihead_attention(
        self,
        query: Any,
        key_value: Any,
        prefix: str,
        *,
        mask: Any | None = None,
    ) -> Any:
        mx = self._mx
        batch, q_len, hidden = query.shape
        kv_len = key_value.shape[1]
        head_dim = hidden // _NUM_HEADS

        in_proj_w = self._optional_w(f"{prefix}.in_proj_weight")
        in_proj_b = self._optional_w(f"{prefix}.in_proj_bias")
        if in_proj_w is not None:
            w_q = in_proj_w[0:hidden]
            w_k = in_proj_w[hidden : 2 * hidden]
            w_v = in_proj_w[2 * hidden : 3 * hidden]
            b_q = b_k = b_v = None
            if in_proj_b is not None:
                b_q = in_proj_b[0:hidden]
                b_k = in_proj_b[hidden : 2 * hidden]
                b_v = in_proj_b[2 * hidden : 3 * hidden]
        else:
            w_q = self._w(f"{prefix}.q_proj.weight")
            w_k = self._w(f"{prefix}.k_proj.weight")
            w_v = self._w(f"{prefix}.v_proj.weight")
            b_q = self._optional_w(f"{prefix}.q_proj.bias")
            b_k = self._optional_w(f"{prefix}.k_proj.bias")
            b_v = self._optional_w(f"{prefix}.v_proj.bias")

        q = self._linear(query, w_q, b_q)
        k = self._linear(key_value, w_k, b_k)
        v = self._linear(key_value, w_v, b_v)

        q = mx.transpose(mx.reshape(q, (batch, q_len, _NUM_HEADS, head_dim)), (0, 2, 1, 3))
        k = mx.transpose(mx.reshape(k, (batch, kv_len, _NUM_HEADS, head_dim)), (0, 2, 1, 3))
        v = mx.transpose(mx.reshape(v, (batch, kv_len, _NUM_HEADS, head_dim)), (0, 2, 1, 3))

        if mask is None:
            context = mx.fast.scaled_dot_product_attention(
                q, k, v, scale=1.0 / math.sqrt(head_dim)
            )
        else:
            scores = mx.matmul(q, mx.transpose(k, (0, 1, 3, 2))) / math.sqrt(head_dim)
            scores = scores + (1.0 - mask[:, None, None, :]) * (-1e9)
            probs = mx.softmax(scores, axis=-1)
            context = mx.matmul(probs, v)
        context = mx.reshape(mx.transpose(context, (0, 2, 1, 3)), (batch, q_len, hidden))

        out_w = self._optional_w(
            f"{prefix}.out_proj.weight",
            f"{prefix}.out_proj.linear.weight",
        )
        if out_w is None:
            attn_prefix = prefix.rsplit(".", 1)[0]
            out_w = self._optional_w(
                f"{attn_prefix}.out_proj.weight",
                f"{attn_prefix}.out_proj.linear.weight",
            )
        if out_w is None:
            raise SemanticUnavailableError(f"MLX SigLIP2 权重缺少键：{prefix}.out_proj.weight")
        out_b = self._optional_w(
            f"{prefix}.out_proj.bias",
            f"{prefix}.out_proj.linear.bias",
        )
        if out_b is None:
            attn_prefix = prefix.rsplit(".", 1)[0]
            out_b = self._optional_w(
                f"{attn_prefix}.out_proj.bias",
                f"{attn_prefix}.out_proj.linear.bias",
            )
        return self._linear(context, out_w, out_b)

    def _mlp(self, x: Any, prefix: str) -> Any:
        fc1_w = self._w(f"{prefix}.fc1.weight")
        fc1_b = self._optional_w(f"{prefix}.fc1.bias")
        fc2_w = self._w(f"{prefix}.fc2.weight")
        fc2_b = self._optional_w(f"{prefix}.fc2.bias")
        hidden = self._linear(x, fc1_w, fc1_b)
        return self._linear(_gelu_tanh(self._mx, hidden), fc2_w, fc2_b)

    def _encoder_layer(self, x: Any, prefix: str, *, mask: Any | None = None) -> Any:
        ln1_w = self._w(f"{prefix}.layer_norm1.weight")
        ln1_b = self._w(f"{prefix}.layer_norm1.bias")
        normed = self._layer_norm(x, ln1_w, ln1_b)
        x = x + self._multihead_attention(normed, normed, f"{prefix}.self_attn", mask=mask)
        ln2_w = self._w(f"{prefix}.layer_norm2.weight")
        ln2_b = self._w(f"{prefix}.layer_norm2.bias")
        x = x + self._mlp(self._layer_norm(x, ln2_w, ln2_b), f"{prefix}.mlp")
        return x

    # ------------------------------------------------------------ Vision 前向

    def _vision_forward(self, pixel_values: Any) -> Any:
        mx = self._mx
        batch, channels, height, width = pixel_values.shape
        grid_h = height // _PATCH_SIZE
        grid_w = width // _PATCH_SIZE
        patch_w = self._w("vision_model.embeddings.patch_embedding.weight")
        patch_b = self._optional_w("vision_model.embeddings.patch_embedding.bias")
        patch_flat = mx.reshape(patch_w, (patch_w.shape[0], -1))

        patches = mx.reshape(
            pixel_values, (batch, channels, grid_h, _PATCH_SIZE, grid_w, _PATCH_SIZE)
        )
        patches = mx.transpose(patches, (0, 2, 4, 1, 3, 5))
        patches = mx.reshape(
            patches,
            (batch, grid_h * grid_w, channels * _PATCH_SIZE * _PATCH_SIZE),
        )
        x = self._linear(patches, patch_flat, patch_b)

        pos_w = self._optional_w(
            "vision_model.embeddings.position_embedding.weight",
            "vision_model.embeddings.position_embeddings.weight",
        )
        if pos_w is not None:
            x = x + mx.reshape(pos_w[: grid_h * grid_w], (1, grid_h * grid_w, -1))

        layers = self._layer_count("vision_model.encoder.layers")
        for index in range(layers):
            x = self._encoder_layer(x, f"vision_model.encoder.layers.{index}")

        post_ln_w = self._w("vision_model.post_layernorm.weight")
        post_ln_b = self._w("vision_model.post_layernorm.bias")
        x = self._layer_norm(x, post_ln_w, post_ln_b)

        probe = self._optional_w(
            "vision_model.head.probe",
            "vision_model.head.probe.weight",
        )
        if probe is not None:
            head_prefix = "vision_model.head"
            if "vision_model.head.attention.in_proj_weight" in self._weights or (
                "vision_model.head.attention.q_proj.weight" in self._weights
            ):
                attn_input = f"{head_prefix}.attention"
            else:
                attn_input = f"{head_prefix}.attention.attention"
            probe_flat = mx.reshape(probe, (1, 1, _HIDDEN_SIZE))
            probe_batch = mx.broadcast_to(probe_flat, (batch, 1, _HIDDEN_SIZE))
            pooled = self._multihead_attention(probe_batch, x, attn_input)
            residual = pooled
            head_ln_w = self._optional_w(f"{head_prefix}.layernorm.weight")
            head_ln_b = self._optional_w(f"{head_prefix}.layernorm.bias")
            if head_ln_w is not None and head_ln_b is not None:
                head_normed = self._layer_norm(pooled, head_ln_w, head_ln_b)
            else:
                head_normed = pooled
            mlp_prefix = f"{head_prefix}.mlp"
            if f"{mlp_prefix}.fc1.weight" in self._weights:
                pooled = residual + self._mlp(head_normed, mlp_prefix)
            else:
                pooled = residual
            x = mx.reshape(pooled, (batch, _HIDDEN_SIZE))
        else:
            x = x[:, 0, :]
        return x

    # ------------------------------------------------------------ Text 前向

    def _text_forward(self, input_ids: Any, attention_mask: Any) -> Any:
        mx = self._mx
        token_w = self._w("text_model.embeddings.token_embedding.weight")
        x = token_w[input_ids]
        pos_w = self._optional_w(
            "text_model.embeddings.position_embedding.weight",
            "text_model.embeddings.position_embeddings.weight",
        )
        if pos_w is not None:
            x = x + mx.reshape(pos_w[: input_ids.shape[1]], (1, input_ids.shape[1], -1))

        layers = self._layer_count("text_model.encoder.layers")
        for index in range(layers):
            x = self._encoder_layer(
                x,
                f"text_model.encoder.layers.{index}",
                mask=None,
            )
        final_w = self._w("text_model.final_layer_norm.weight")
        final_b = self._w("text_model.final_layer_norm.bias")
        x = self._layer_norm(x, final_w, final_b)

        # SigLIP2 文本编码器使用双向全注意力并取序列末位（pad 至 max_length=64 后为 index -1）
        pooled = x[:, -1, :]
        head_w = self._optional_w("text_model.head.weight")
        if head_w is not None:
            head_b = self._optional_w("text_model.head.bias")
            pooled = self._linear(pooled, head_w, head_b)
        return pooled

    def _normalized_vision_forward(self, pixel_values: Any) -> Any:
        """纯函数（输入张量 → L2 归一化 float32 向量），可被 ``mx.compile`` 捕获。"""
        mx = self._mx
        pooled = self._vision_forward(pixel_values).astype(mx.float32)
        norms = mx.sqrt(mx.sum(pooled * pooled, axis=-1, keepdims=True))
        return pooled / mx.maximum(norms, 1e-12)

    def _run_vision_forward(self, pixels: Any) -> Any:
        shape_key = tuple(int(dim) for dim in pixels.shape)
        if not self._compile_disabled:
            compiled = self._compiled_vision.get(shape_key)
            if compiled is None:
                try:
                    compiled = self._mx.compile(self._normalized_vision_forward)
                    self._compiled_vision[shape_key] = compiled
                except Exception:  # 编译失败时安全回落未编译路径
                    self._compile_disabled = True
                    compiled = None
            if compiled is not None:
                try:
                    return compiled(pixels)
                except Exception:  # 运行期编译图失败时安全回落
                    self._compile_disabled = True
        return self._normalized_vision_forward(pixels)

    @staticmethod
    def _prepare_one_image(image: Image.Image) -> Any:
        import numpy as np

        if image.mode == "RGB" and image.size == (SIGLIP2_INPUT_SIZE, SIGLIP2_INPUT_SIZE):
            rgb = image
        else:
            rgb = image.convert("RGB")
            if rgb.size != (SIGLIP2_INPUT_SIZE, SIGLIP2_INPUT_SIZE):
                rgb = rgb.resize(
                    (SIGLIP2_INPUT_SIZE, SIGLIP2_INPUT_SIZE),
                    resample=Image.Resampling.BILINEAR,
                )
        arr = (np.asarray(rgb, dtype=np.float32) / 255.0 - 0.5) / 0.5
        return np.transpose(arr, (2, 0, 1)).astype(np.float16, copy=False)

    def _prep_pool(self) -> ThreadPoolExecutor:
        """懒创建并复用预处理线程池，避免每批新建线程。"""
        with self._prep_lock:
            if self._prep_executor is None:
                self._prep_executor = ThreadPoolExecutor(
                    max_workers=8, thread_name_prefix="cull-mlx-prep"
                )
            return self._prep_executor

    def close(self) -> None:
        """释放预处理线程池；可重复调用。"""
        with self._prep_lock:
            executor = self._prep_executor
            self._prep_executor = None
        if executor is not None:
            executor.shutdown(wait=True, cancel_futures=True)

    def __del__(self) -> None:
        with contextlib.suppress(Exception):
            self.close()

    def _prepare_images(self, images: Sequence[Image.Image]) -> Any:
        import numpy as np

        count = len(images)
        if count > 1:
            executor = self._prep_pool()
            batch = list(executor.map(self._prepare_one_image, images))
        elif count == 1:
            batch = [self._prepare_one_image(images[0])]
        else:
            batch = []
        stacked = np.stack(batch, axis=0).astype(np.float16, copy=False)
        return self._mx.array(stacked)

    def _encode_text_ids(self, text: str) -> tuple[Any, Any]:
        mx = self._mx
        encoded = self._tokenizer.encode(text.strip())
        ids = [int(token_id) for token_id in encoded.ids]
        mask = [int(flag) for flag in encoded.attention_mask]
        if not ids:
            pad_id = self._tokenizer.token_to_id("<pad>")
            ids = [0 if pad_id is None else int(pad_id)]
            mask = [1]
        pad_id = self._tokenizer.token_to_id("<pad>")
        pad_token = 0 if pad_id is None else int(pad_id)
        truncated_ids = ids[:_MAX_TEXT_LENGTH]
        truncated_mask = mask[:_MAX_TEXT_LENGTH]
        pad_count = max(0, _MAX_TEXT_LENGTH - len(truncated_ids))
        if pad_count:
            truncated_ids.extend([pad_token] * pad_count)
            truncated_mask.extend([0] * pad_count)
        return (
            mx.array([truncated_ids], dtype=mx.int32),
            mx.array([truncated_mask], dtype=mx.int32),
        )

    def encode_images(self, images: Sequence[Image.Image]) -> list[bytes]:
        if not images:
            return []
        self._ensure_loaded(ensure_vision=True)
        import numpy as np

        mx = self._mx
        pixels = self._prepare_images(images)
        pooled = self._run_vision_forward(pixels)
        mx.eval(pooled)
        arr = np.asarray(pooled, dtype=np.float32)
        return [row.astype("<f4", copy=False).tobytes() for row in arr]

    def encode_text(self, text: str) -> list[float]:
        self._ensure_loaded()
        mx = self._mx
        input_ids, attention_mask = self._encode_text_ids(text)
        pooled = self._text_forward(input_ids, attention_mask).astype(mx.float32)
        norm = mx.sqrt(mx.sum(pooled * pooled, axis=-1, keepdims=True))
        pooled = pooled / mx.maximum(norm, 1e-12)
        mx.eval(pooled)
        import numpy as np

        arr = np.asarray(pooled, dtype=np.float32)
        return [float(value) for value in arr[0].tolist()]
