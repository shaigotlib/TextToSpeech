"""Convert a Hugging Face Marian (Opus-MT) checkpoint to CTranslate2 without PyTorch.

Install-time only (never imported by the running app). It mirrors CTranslate2's own
`MarianMTLoader` (ctranslate2/converters/transformers.py) but reads `model.safetensors`
with numpy instead of loading the model through transformers + torch, so the installer
does not have to download ~1 GB of PyTorch just to convert two small translation models.

Inputs (a directory): model.safetensors, config.json, vocab.json, source.spm, target.spm
Output (a directory): model.bin, config.json, shared_vocabulary.json, source.spm, target.spm
"""

import json
import math
import os
import shutil
import struct
import sys
from typing import Dict

import numpy as np

_DTYPES = {"F32": np.float32, "F16": np.float16, "BF16": None, "F64": np.float64}


def read_safetensors(path: str) -> Dict[str, np.ndarray]:
    """Minimal safetensors reader (the format is an 8-byte header length, a JSON header and
    raw little-endian tensor data). Returns float32 arrays."""
    tensors: Dict[str, np.ndarray] = {}
    with open(path, "rb") as f:
        (header_len,) = struct.unpack("<Q", f.read(8))
        if header_len > 100_000_000:
            raise ValueError("implausible safetensors header")
        header = json.loads(f.read(header_len))
        data = f.read()
    for name, info in header.items():
        if name == "__metadata__":
            continue
        start, end = info["data_offsets"]
        dtype = info["dtype"]
        raw = data[start:end]
        if dtype == "BF16":
            arr = (np.frombuffer(raw, dtype=np.uint16).astype(np.uint32) << 16).view(np.float32)
        elif dtype in _DTYPES:
            arr = np.frombuffer(raw, dtype=_DTYPES[dtype])
        else:
            raise ValueError(f"unsupported tensor dtype {dtype} for {name}")
        tensors[name] = arr.reshape(info["shape"]).astype(np.float32)
    return tensors


def sinusoidal_positions(n_pos: int, dim: int) -> np.ndarray:
    """Same table as transformers' MarianSinusoidalPositionalEmbedding (sin half, cos half)."""
    pos = np.arange(n_pos, dtype=np.float64)[:, None]
    j = np.arange(dim, dtype=np.float64)[None, :]
    enc = pos / np.power(10000, 2 * (j // 2) / dim)
    out = np.zeros((n_pos, dim), dtype=np.float32)
    sentinel = dim // 2 if dim % 2 == 0 else dim // 2 + 1
    out[:, :sentinel] = np.sin(enc[:, 0::2])
    out[:, sentinel:] = np.cos(enc[:, 1::2])
    return out


def convert(src_dir: str, out_dir: str, quantization: str = "int8") -> str:
    from ctranslate2.converters import utils
    from ctranslate2.specs import common_spec, transformer_spec

    with open(os.path.join(src_dir, "config.json"), encoding="utf-8") as f:
        cfg = json.load(f)
    with open(os.path.join(src_dir, "vocab.json"), encoding="utf-8") as f:
        vocab = json.load(f)
    if cfg.get("model_type") != "marian":
        raise ValueError("not a Marian model")
    if not cfg.get("share_encoder_decoder_embeddings", True):
        raise ValueError("only shared-embedding Marian models are supported")

    w = read_safetensors(os.path.join(src_dir, "model.safetensors"))
    activations = {"relu": common_spec.Activation.RELU, "swish": common_spec.Activation.SWISH,
                   "silu": common_spec.Activation.SWISH, "gelu": common_spec.Activation.GELU}

    spec = transformer_spec.TransformerSpec.from_config(
        (cfg["encoder_layers"], cfg["decoder_layers"]),
        cfg["encoder_attention_heads"],
        pre_norm=False,
        activation=activations[cfg["activation_function"]],
        layernorm_embedding=False,
    )

    def linear(lspec, prefix):
        lspec.weight = w[prefix + ".weight"]
        if prefix + ".bias" in w:
            lspec.bias = w[prefix + ".bias"]

    def layer_norm(lspec, prefix):
        lspec.gamma = w[prefix + ".weight"]
        lspec.beta = w[prefix + ".bias"]

    def attention(aspec, prefix, self_attention):
        split = [common_spec.LinearSpec() for _ in range(3)]
        for s, name in zip(split, ("q_proj", "k_proj", "v_proj")):
            linear(s, f"{prefix}.{name}")
        if self_attention:
            utils.fuse_linear(aspec.linear[0], split)
        else:
            utils.fuse_linear(aspec.linear[0], split[:1])
            utils.fuse_linear(aspec.linear[1], split[1:])
        linear(aspec.linear[-1], f"{prefix}.out_proj")

    d_model = cfg["d_model"]
    scale = math.sqrt(d_model) if cfg.get("scale_embedding") else 1.0
    positions = sinusoidal_positions(cfg["max_position_embeddings"], d_model)
    shared = w["model.shared.weight"]

    enc, dec = spec.encoder, spec.decoder
    for side, sspec in (("encoder", enc), ("decoder", dec)):
        sspec.scale_embeddings = scale
        sspec.position_encodings.encodings = positions
        emb = sspec.embeddings[0] if isinstance(sspec.embeddings, list) else sspec.embeddings
        emb.weight = w.get(f"model.{side}.embed_tokens.weight", shared)
        for i, lspec in enumerate(sspec.layer):
            p = f"model.{side}.layers.{i}"
            attention(lspec.self_attention, f"{p}.self_attn", True)
            layer_norm(lspec.self_attention.layer_norm, f"{p}.self_attn_layer_norm")
            if side == "decoder":
                attention(lspec.attention, f"{p}.encoder_attn", False)
                layer_norm(lspec.attention.layer_norm, f"{p}.encoder_attn_layer_norm")
            linear(lspec.ffn.linear_0, f"{p}.fc1")
            linear(lspec.ffn.linear_1, f"{p}.fc2")
            layer_norm(lspec.ffn.layer_norm, f"{p}.final_layer_norm")
    dec.start_from_zero_embedding = True
    dec.projection.weight = w.get("lm_head.weight", shared)
    bias = w.get("final_logits_bias")
    if bias is not None and np.count_nonzero(bias):
        dec.projection.bias = bias.reshape(-1)

    # Vocabulary: ids order from vocab.json; drop the trailing <pad> that transformers adds
    # (the decoder starts from a zero embedding instead), and the matching weight rows.
    tokens = [t for t, _ in sorted(vocab.items(), key=lambda kv: kv[1])][: cfg["vocab_size"]]
    if tokens[-1] == "<pad>":
        tokens.pop()
        n = len(tokens)
        for vs in (enc.embeddings[0], dec.embeddings, dec.projection):
            if vs.weight.shape[0] == n + 1:
                vs.weight = vs.weight[:-1]
            if isinstance(vs, common_spec.LinearSpec) and vs.has_bias() and vs.bias.shape[0] == n + 1:
                vs.bias = vs.bias[:-1]
    spec.register_source_vocabulary(tokens)
    spec.register_target_vocabulary(tokens)
    spec.config.bos_token = "<s>"
    spec.config.eos_token = "</s>"
    spec.config.unk_token = "<unk>"
    spec.config.decoder_start_token = "</s>"

    spec.validate()
    spec.optimize(quantization=quantization)
    if os.path.exists(out_dir):
        shutil.rmtree(out_dir)
    os.makedirs(out_dir)
    spec.save(out_dir)
    for name in ("source.spm", "target.spm"):
        shutil.copyfile(os.path.join(src_dir, name), os.path.join(out_dir, name))
    return out_dir


if __name__ == "__main__":  # manual use: python marian_to_ct2.py SRC_DIR OUT_DIR
    convert(sys.argv[1], sys.argv[2])
    print("converted", sys.argv[2])
