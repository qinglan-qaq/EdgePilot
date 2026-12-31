"""把本地缓存的 BGE embedding 模型导出为 ONNX 并做 INT8 动态量化。

运行（使用 langchain_env，内置 torch/transformers；ONNX 依赖在 var/rag-deps）::

    HF_HOME=E:/huggingface_cache \
    PYTHONPATH=E:/EdgePilot/var/rag-deps \
    F:/Anaconda_env/langchain_env/python.exe rag-service/scripts/export_onnx.py

产出：
- ``rag-service/models/bge-large-zh-v1.5-int8.onnx``
- ``rag-service/models/bge-large-zh-v1.5-tokenizer.json``
- ``rag-service/models/export_meta.json``（模型名、维度、余弦一致性、文件大小）

只导出 embedding 模型；reranker 只在 quality 模式下懒加载，不参与默认 fast 路径。
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DEPS_DIR = REPO_ROOT / "var" / "rag-deps"
if DEPS_DIR.is_dir() and str(DEPS_DIR) not in sys.path:
    sys.path.insert(0, str(DEPS_DIR))


def _patch_bert_mask_for_onnx_export() -> None:
    """transformers 5.x 的动态 mask 无法在 ONNX 符号形状下 tracing，改用等价 4D additive mask。"""
    import torch
    from transformers.models.bert.modeling_bert import BertModel

    def _create_attention_masks(
        self,
        attention_mask,
        encoder_attention_mask,
        embedding_output,
        encoder_hidden_states,
        past_key_values,
    ):
        if attention_mask is not None:
            mask = attention_mask[:, None, None, :].to(dtype=embedding_output.dtype)
            attention_mask = (1.0 - mask) * -10000.0
        return attention_mask, encoder_attention_mask

    BertModel._create_attention_masks = _create_attention_masks


class EmbeddingWrapper:
    """延迟导入 torch，避免导出脚本被 import 时强依赖。"""

    def __new__(cls, model):
        import torch

        class _Wrapper(torch.nn.Module):
            def __init__(self, inner):
                super().__init__()
                self.model = inner

            def forward(self, input_ids, attention_mask):
                out = self.model(input_ids=input_ids, attention_mask=attention_mask)
                return out.last_hidden_state

        return _Wrapper(model)


def resolve_tokenizer_json(model_name: str) -> Path:
    from huggingface_hub import snapshot_download, try_to_load_from_cache

    cached = try_to_load_from_cache(model_name, "tokenizer.json")
    if isinstance(cached, str) and Path(cached).is_file():
        return Path(cached)
    snapshot = snapshot_download(model_name, local_files_only=True)
    path = Path(snapshot) / "tokenizer.json"
    if not path.is_file():
        raise FileNotFoundError(f"tokenizer.json not found in {snapshot}")
    return path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default="BAAI/bge-large-zh-v1.5")
    parser.add_argument(
        "--models-dir",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "models",
    )
    parser.add_argument("--opset", type=int, default=17)
    parser.add_argument("--keep-fp32", action="store_true")
    args = parser.parse_args()

    import numpy as np
    import torch
    from transformers import AutoModel, AutoTokenizer

    started = time.perf_counter()
    args.models_dir.mkdir(parents=True, exist_ok=True)
    out_name = args.model.split("/")[-1]
    fp32_path = args.models_dir / f"{out_name}-fp32.onnx"
    int8_path = args.models_dir / f"{out_name}-int8.onnx"
    tokenizer_out = args.models_dir / f"{out_name}-tokenizer.json"

    tokenizer_json = resolve_tokenizer_json(args.model)
    shutil.copy2(tokenizer_json, tokenizer_out)

    print(f"[1/5] loading tokenizer/model: {args.model}")
    tokenizer = AutoTokenizer.from_pretrained(args.model, local_files_only=True)
    # transformers 5.x 的 mask 在动态 seq 导出时索引符号张量，替换为等价 4D additive mask。
    _patch_bert_mask_for_onnx_export()
    model = AutoModel.from_pretrained(args.model, local_files_only=True)
    model.eval()
    wrapper = EmbeddingWrapper(model)
    wrapper.eval()

    dummy_ids = torch.randint(0, 1000, (2, 16), dtype=torch.long)
    dummy_mask = torch.ones((2, 16), dtype=torch.long)
    print("[2/5] exporting FP32 ONNX...")
    torch.onnx.export(
        wrapper,
        (dummy_ids, dummy_mask),
        str(fp32_path),
        input_names=["input_ids", "attention_mask"],
        output_names=["last_hidden_state"],
        dynamic_axes={
            "input_ids": {0: "batch", 1: "seq"},
            "attention_mask": {0: "batch", 1: "seq"},
            "last_hidden_state": {0: "batch", 1: "seq"},
        },
        opset_version=args.opset,
        do_constant_folding=True,
    )

    print("[3/5] quantizing INT8...")
    from onnxruntime.quantization import QuantType, quantize_dynamic

    quantize_dynamic(
        model_input=str(fp32_path),
        model_output=str(int8_path),
        weight_type=QuantType.QInt8,
    )
    if not args.keep_fp32:
        fp32_path.unlink(missing_ok=True)

    print("[4/5] validating embedding consistency...")
    import onnxruntime as ort

    options = ort.SessionOptions()
    options.intra_op_num_threads = 6
    options.inter_op_num_threads = 1
    session = ort.InferenceSession(str(int8_path), options, providers=["CPUExecutionProvider"])

    texts = [
        "消防通道净宽低于设计值怎么判定和处置？",
        "设备巡检发现异常后如何上报和记录？",
    ]
    batch = tokenizer(texts, padding=True, truncation=True, max_length=256, return_tensors="np")
    ids_arr = batch["input_ids"].astype(np.int64)
    mask_arr = batch["attention_mask"].astype(np.int64)
    with torch.no_grad():
        ref_hidden = model(
            input_ids=torch.tensor(ids_arr),
            attention_mask=torch.tensor(mask_arr),
        ).last_hidden_state.numpy()
    opt_hidden = session.run(
        None, {"input_ids": ids_arr, "attention_mask": mask_arr}
    )[0]

    def pool(hidden: np.ndarray, mask: np.ndarray) -> np.ndarray:
        mask_f = mask.astype(np.float32)[:, :, None]
        pooled = (hidden * mask_f).sum(axis=1) / np.maximum(mask_f.sum(axis=1), 1e-9)
        norms = np.linalg.norm(pooled, axis=1, keepdims=True)
        return pooled / np.maximum(norms, 1e-12)

    ref = pool(ref_hidden, mask_arr)
    opt = pool(opt_hidden, mask_arr)
    cosine = float((ref * opt).sum(axis=1)[0] / (np.linalg.norm(ref[0]) * np.linalg.norm(opt[0])))
    dim = int(ref.shape[1])
    print(f"dimension={dim} cosine_similarity(first_text)={cosine:.6f}")

    meta = {
        "model": args.model,
        "runtime": "onnx-int8",
        "dimension": dim,
        "opset": args.opset,
        "cosine_similarity": round(cosine, 6),
        "int8_model": str(int8_path.name),
        "tokenizer": str(tokenizer_out.name),
        "int8_bytes": int8_path.stat().st_size,
        "elapsed_s": round(time.perf_counter() - started, 2),
        "measured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    (args.models_dir / "export_meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print("[5/5] done:", json.dumps(meta, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
