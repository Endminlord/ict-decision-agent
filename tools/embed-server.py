#!/usr/bin/env python3
"""bge-m3 & bge-reranker-base (ONNX GPU/CPU) 服务 —— OpenAI 兼容 /v1/embeddings 与 /rerank。

运行时只依赖 onnxruntime(-gpu) + tokenizers + numpy（无需 torch）。
（仅在使用 --convert-fp16 生成 FP16 模型时临时需要 onnx + onnxconverter-common。）

用法:
  embed-server.py [--model-dir DIR] [--rerank-dir DIR] [--host 0.0.0.0] [--port 8792]
                  [--max-length 512] [--batch-size 0] [--max-batch-tokens 8192]
                  [--precision auto|fp16|fp32] [--io-binding auto|on|off]
                  [--cache-size 4096] [--coalesce-ms 0] [--threads 0]
  embed-server.py --convert-fp16 [--model-dir DIR] [--rerank-dir DIR]

端点:
  POST /v1/embeddings  {"input": "文本" | ["文本", ...], "model": "bge-m3"}
  POST /rerank         {"query": "文本", "documents": ["文本", ...], "top_n": 10}
  POST /v1/rerank      (同 /rerank，同时兼容 DashScope input/parameters 包装)
  GET  /v1/models      -> OpenAI 风格模型列表
  GET  /health         -> 存活、生效 provider、精度、缓存命中与已加载模型信息
"""
import argparse
from collections import OrderedDict
from concurrent.futures import Future
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import sys
import threading
import time
import uuid

import numpy as np
import onnxruntime as ort
from tokenizers import Tokenizer


DEFAULT_EMBED_DIR = os.path.expanduser("~/.cache/bge-m3-onnx")
DEFAULT_RERANK_DIR = os.path.expanduser("~/.cache/bge-reranker-base-onnx")


def _read_pad_id(model_dir: str, default: int = 1) -> int:
    cfg_path = os.path.join(model_dir, "config.json")
    try:
        with open(cfg_path, "r", encoding="utf-8") as f:
            pad_id = json.load(f).get("pad_token_id")
        return int(pad_id) if pad_id is not None else default
    except Exception:
        return default


def _resolve_providers(providers_override: str | None = None) -> list[str]:
    env_val = providers_override if providers_override is not None else os.environ.get("EMBED_PROVIDERS", "")
    if env_val.strip():
        return [p.strip() for p in env_val.split(",") if p.strip()]
    avail = set(ort.get_available_providers())
    if "CUDAExecutionProvider" in avail:
        return ["CUDAExecutionProvider", "CPUExecutionProvider"]
    return ["CPUExecutionProvider"]


def _resolve_onnx_path(model_dir: str, precision: str, want_providers: list[str]) -> tuple[str, str]:
    fp16_path = os.path.join(model_dir, "model_fp16.onnx")
    fp32_path = os.path.join(model_dir, "model.onnx")
    cuda_wanted = "CUDAExecutionProvider" in want_providers and "CUDAExecutionProvider" in ort.get_available_providers()
    if precision == "fp16":
        if not os.path.exists(fp16_path):
            raise FileNotFoundError(f"请求的 FP16 模型不存在: {fp16_path}（可先执行 --convert-fp16）")
        return fp16_path, "fp16"
    if precision == "auto" and cuda_wanted and os.path.exists(fp16_path):
        return fp16_path, "fp16"
    return fp32_path, "fp32"


def _create_ort_session(
    model_dir: str,
    precision: str,
    want_providers: list[str],
    threads: int = 0,
    tag: str = "embed",
) -> tuple[ort.InferenceSession, list[str], str, str]:
    onnx_path, resolved_prec = _resolve_onnx_path(model_dir, precision, want_providers)
    fp32_path = os.path.join(model_dir, "model.onnx")
    opts = ort.SessionOptions()
    if threads > 0:
        opts.intra_op_num_threads = threads
    opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    try:
        session = ort.InferenceSession(onnx_path, opts, providers=want_providers)
    except Exception as exc:
        if precision == "auto" and resolved_prec == "fp16" and os.path.exists(fp32_path):
            # 若 CUDA 动态库缺失导致 ORT 内部静默切回 CPU 并拒绝 FP16 融合节点，自动降级 FP32 + CPU。
            print(f"[{tag}] providers requested={want_providers} actual=['CPUExecutionProvider']", flush=True)
            print(f"[{tag}] fp16 init failed ({type(exc).__name__}: {exc}), fallback to fp32 model={fp32_path}", flush=True)
            cpu_providers = ["CPUExecutionProvider"]
            session = ort.InferenceSession(fp32_path, opts, providers=cpu_providers)
            return session, session.get_providers(), "fp32", fp32_path
        raise
    actual = session.get_providers()
    # CUDA provider 加载失败时 ORT 会静默回退 CPU；demo-preflight.sh 依赖该日志行判别实际 provider。
    print(f"[{tag}] providers requested={want_providers} actual={actual}", flush=True)
    # 若 CUDA 请求失败且回退到了纯 CPU，auto 精度下优先换回 FP32，避免 x86 CPU 执行 FP16 低效算子。
    if (
        precision == "auto"
        and resolved_prec == "fp16"
        and "CUDAExecutionProvider" not in actual
        and os.path.exists(fp32_path)
    ):
        resolved_prec = "fp32"
        session = ort.InferenceSession(fp32_path, opts, providers=actual)
        actual = session.get_providers()
        print(f"[{tag}] cuda unavailable, fallback to fp32 model={fp32_path}", flush=True)
        return session, actual, resolved_prec, fp32_path
    print(f"[{tag}] precision={resolved_prec} model={onnx_path}", flush=True)
    return session, actual, resolved_prec, onnx_path


class _LRUCache:
    """线程安全的定容 LRU 缓存，同时统计命中/未命中次数。"""

    def __init__(self, max_size: int):
        self.max_size = max(0, int(max_size))
        self._data: OrderedDict = OrderedDict()
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0

    def get(self, key):
        if self.max_size <= 0:
            self.misses += 1
            return None
        with self._lock:
            val = self._data.get(key)
            if val is None:
                self.misses += 1
                return None
            self._data.move_to_end(key)
            self.hits += 1
            return val

    def put(self, key, value) -> None:
        if self.max_size <= 0:
            return
        with self._lock:
            if key in self._data:
                self._data.move_to_end(key)
                self._data[key] = value
                return
            self._data[key] = value
            while len(self._data) > self.max_size:
                self._data.popitem(last=False)

    def stats(self) -> dict:
        with self._lock:
            size = len(self._data)
        return {
            "size": size,
            "max_size": self.max_size,
            "hits": self.hits,
            "misses": self.misses,
        }


def _build_length_buckets(
    lengths: list[int],
    max_batch_size: int,
    max_batch_tokens: int,
    max_ratio: float = 1.5,
    min_span: int = 32,
) -> list[list[int]]:
    """按 token 长度排序后分桶，避免长短混批造成的无效 padding 膨胀（基准实测约 2.09× 开销）。"""
    order = sorted(range(len(lengths)), key=lambda i: lengths[i])
    buckets: list[list[int]] = []
    cur: list[int] = []
    cur_min = 0
    for idx in order:
        ln = max(1, lengths[idx])
        if not cur:
            cur = [idx]
            cur_min = ln
            continue
        limit_len = max(int(cur_min * max_ratio), cur_min + min_span)
        would_exceed_tokens = max_batch_tokens > 0 and (len(cur) + 1) * ln > max_batch_tokens
        if len(cur) >= max_batch_size or would_exceed_tokens or ln > limit_len:
            buckets.append(cur)
            cur = [idx]
            cur_min = ln
        else:
            cur.append(idx)
    if cur:
        buckets.append(cur)
    return buckets


def _pad_encodings(
    encs: list,
    indices: list[int],
    pad_id: int,
    need_token_type: bool = False,
) -> dict[str, np.ndarray]:
    max_len = max(len(encs[i].ids) for i in indices)
    bsz = len(indices)
    ids = np.full((bsz, max_len), pad_id, dtype=np.int64)
    mask = np.zeros((bsz, max_len), dtype=np.int64)
    for row, idx in enumerate(indices):
        seq_ids = encs[idx].ids
        seq_mask = encs[idx].attention_mask
        n = len(seq_ids)
        ids[row, :n] = seq_ids
        mask[row, :n] = seq_mask
    feed = {"input_ids": ids, "attention_mask": mask}
    if need_token_type:
        tt = np.zeros((bsz, max_len), dtype=np.int64)
        for row, idx in enumerate(indices):
            seq_tt = getattr(encs[idx], "type_ids", None)
            if seq_tt:
                tt[row, :len(seq_tt)] = seq_tt
        feed["token_type_ids"] = tt
    return feed


def _run_ort_session(
    session: ort.InferenceSession,
    feed: dict[str, np.ndarray],
    output_names: list[str],
    use_iobinding: bool = False,
    io_binding=None,
) -> list[np.ndarray]:
    if not use_iobinding:
        return session.run(output_names, feed)
    binding = io_binding if io_binding is not None else session.io_binding()
    binding.clear_binding_inputs()
    binding.clear_binding_outputs()
    for name, arr in feed.items():
        binding.bind_cpu_input(name, np.ascontiguousarray(arr))
    for name in output_names:
        binding.bind_output(name, "cpu")
    session.run_with_iobinding(binding)
    return binding.copy_outputs_to_cpu()


class _MicroBatchWorker:
    """零空转惩罚的动态微批调度器：空闲时立即触发（0ms 额外延迟），GPU 繁忙时自动聚拢并发请求。"""

    def __init__(self, runner_fn, max_items_per_drain: int = 256, coalesce_ms: float = 0.0):
        self._runner = runner_fn
        self._max_items = max_items_per_drain
        self._coalesce_s = max(0.0, coalesce_ms / 1000.0)
        self._cond = threading.Condition()
        self._queue: list[tuple[list, Future]] = []
        self._stopped = False
        self._thread = threading.Thread(target=self._loop, name="ort-microbatch", daemon=True)
        self._thread.start()

    def submit(self, items: list):
        fut: Future = Future()
        with self._cond:
            self._queue.append((items, fut))
            self._cond.notify()
        return fut.result()

    def _loop(self) -> None:
        while True:
            with self._cond:
                while not self._queue and not self._stopped:
                    self._cond.wait()
                if self._stopped and not self._queue:
                    return
                if self._coalesce_s > 0.0:
                    self._cond.wait(timeout=self._coalesce_s)
                batch_reqs: list[tuple[list, Future]] = []
                total_items = 0
                while self._queue:
                    req_items, fut = self._queue[0]
                    if batch_reqs and total_items + len(req_items) > self._max_items:
                        break
                    self._queue.pop(0)
                    batch_reqs.append((req_items, fut))
                    total_items += len(req_items)

            merged: list = []
            spans: list[tuple[Future, int, int]] = []
            for req_items, fut in batch_reqs:
                start = len(merged)
                merged.extend(req_items)
                spans.append((fut, start, len(merged)))
            try:
                outputs = self._runner(merged)
                for fut, start, end in spans:
                    if not fut.done():
                        fut.set_result(outputs[start:end])
            except Exception as exc:
                for fut, _, _ in spans:
                    if not fut.done():
                        fut.set_exception(exc)


class Embedder:
    """bge-m3 ONNX 推理：LRU 缓存 -> 去重分词 -> 长度分桶 -> IOBinding/Run -> L2 归一化。"""

    def __init__(
        self,
        model_dir: str,
        max_length: int = 512,
        batch_size: int = 0,
        max_batch_tokens: int = 8192,
        threads: int = 0,
        precision: str = "auto",
        io_binding: str = "auto",
        cache_size: int = 4096,
        coalesce_ms: float = 0.0,
        providers_override: str | None = None,
    ):
        self.model_dir = model_dir
        self.max_length = max_length
        self.max_batch_tokens = max_batch_tokens
        want = _resolve_providers(providers_override)
        self.session, self.providers, self.precision, self.onnx_path = _create_ort_session(
            model_dir, precision, want, threads=threads, tag="embed"
        )
        cuda_active = "CUDAExecutionProvider" in self.providers
        if batch_size <= 0:
            self.batch_size = 32 if cuda_active else 8
        else:
            self.batch_size = batch_size
        if io_binding == "on":
            self.use_iobinding = True
        elif io_binding == "off":
            self.use_iobinding = False
        else:
            self.use_iobinding = cuda_active
        self._io_binding = self.session.io_binding() if self.use_iobinding else None

        self.input_names = {i.name for i in self.session.get_inputs()}
        self.all_output_names = [o.name for o in self.session.get_outputs()]
        sent_outs = [n for n in self.all_output_names if "sentence_embedding" in n]
        self.pre_pooled = bool(sent_outs)
        if sent_outs:
            # 只取 sentence_embedding（2D），避免把巨大的 token_embeddings [B, L, 1024] 从 GPU 拷回 CPU。
            self.fetch_outputs = [sent_outs[0]]
        else:
            tok_outs = [n for n in self.all_output_names if "last_hidden_state" in n or "token" in n]
            self.fetch_outputs = [tok_outs[0]] if tok_outs else self.all_output_names[:1]

        self.pad_id = _read_pad_id(model_dir, default=1)
        self.tokenizer = Tokenizer.from_file(os.path.join(model_dir, "tokenizer.json"))
        self.tokenizer.enable_truncation(max_length=max_length)
        self.tokenizer.no_padding()
        self.tok_lock = threading.Lock()

        self.cache = _LRUCache(cache_size)
        self.worker = _MicroBatchWorker(
            self._encode_miss_batch,
            max_items_per_drain=max(256, self.batch_size * 4),
            coalesce_ms=coalesce_ms,
        )
        self.calls = 0
        self.texts = 0
        self.started = time.time()

    def _select_vectors(self, outs: list[np.ndarray]) -> np.ndarray:
        arr = np.asarray(outs[0], dtype=np.float32)
        if self.pre_pooled and arr.ndim == 2:
            v = arr
        elif arr.ndim == 3:
            v = arr[:, 0]
        elif arr.ndim == 2:
            v = arr
        else:
            raise RuntimeError(f"句向量维度应为 2，实际 {arr.shape}")
        norm = np.linalg.norm(v, axis=1, keepdims=True)
        norm[norm == 0] = 1.0
        return v / norm

    def _encode_miss_batch(self, texts: list[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, 1024), dtype=np.float32)
        with self.tok_lock:
            encs = self.tokenizer.encode_batch(texts)
        lengths = [len(e.ids) for e in encs]
        buckets = _build_length_buckets(lengths, self.batch_size, self.max_batch_tokens)
        out = np.empty((len(texts), 1024), dtype=np.float32)
        need_tt = "token_type_ids" in self.input_names
        for b_idx in buckets:
            full_feed = _pad_encodings(encs, b_idx, pad_id=self.pad_id, need_token_type=need_tt)
            feed = {k: v for k, v in full_feed.items() if k in self.input_names}
            raw = _run_ort_session(
                self.session,
                feed,
                self.fetch_outputs,
                use_iobinding=self.use_iobinding,
                io_binding=self._io_binding,
            )
            vecs = self._select_vectors(raw)
            for row, orig_idx in enumerate(b_idx):
                out[orig_idx] = vecs[row]
        return out

    def encode(self, texts: list[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, 1024), dtype=np.float32)
        results: list[np.ndarray | None] = [None] * len(texts)
        miss_texts: list[str] = []
        miss_positions: dict[str, list[int]] = {}
        for i, txt in enumerate(texts):
            cached = self.cache.get(txt)
            if cached is not None:
                results[i] = cached
                continue
            pos = miss_positions.get(txt)
            if pos is None:
                miss_positions[txt] = [i]
                miss_texts.append(txt)
            else:
                pos.append(i)

        if miss_texts:
            computed = self.worker.submit(miss_texts)
            for txt, vec in zip(miss_texts, computed):
                vec_f32 = np.asarray(vec, dtype=np.float32)
                self.cache.put(txt, vec_f32)
                for idx in miss_positions[txt]:
                    results[idx] = vec_f32

        self.calls += 1
        self.texts += len(texts)
        return np.vstack(results)  # type: ignore[arg-type]


class RerankEngine:
    """bge-reranker-base ONNX 交叉编码重排器：LRU 分数缓存 -> 长度分桶 -> sigmoid。"""

    def __init__(
        self,
        model_dir: str,
        max_length: int = 512,
        batch_size: int = 32,
        max_batch_tokens: int = 8192,
        threads: int = 0,
        precision: str = "auto",
        io_binding: str = "auto",
        cache_size: int = 4096,
        providers_override: str | None = None,
    ):
        self.model_dir = model_dir
        self.model_name = "bge-reranker-base"
        self.max_length = max_length
        self.max_batch_tokens = max_batch_tokens
        want = _resolve_providers(providers_override)
        self.session, self.providers, self.precision, self.onnx_path = _create_ort_session(
            model_dir, precision, want, threads=threads, tag="rerank"
        )
        cuda_active = "CUDAExecutionProvider" in self.providers
        self.batch_size = batch_size if batch_size > 0 else (32 if cuda_active else 8)
        self.use_iobinding = (cuda_active if io_binding == "auto" else io_binding == "on")
        self._io_binding = self.session.io_binding() if self.use_iobinding else None
        self.input_names = {i.name for i in self.session.get_inputs()}
        self.output_names = [o.name for o in self.session.get_outputs()]
        self.pad_id = _read_pad_id(model_dir, default=1)
        self.tokenizer = Tokenizer.from_file(os.path.join(model_dir, "tokenizer.json"))
        self.tokenizer.enable_truncation(max_length=max_length)
        self.tokenizer.no_padding()
        self.tok_lock = threading.Lock()
        self.run_lock = threading.Lock()
        self.cache = _LRUCache(cache_size)
        self.calls = 0
        self.pairs = 0

    def score_pairs(self, query: str, documents: list[str]) -> list[float]:
        if not documents:
            return []
        scores: list[float | None] = [None] * len(documents)
        miss_docs: list[str] = []
        miss_pos: dict[str, list[int]] = {}
        for i, doc in enumerate(documents):
            cached = self.cache.get((query, doc))
            if cached is not None:
                scores[i] = float(cached)
                continue
            pos = miss_pos.get(doc)
            if pos is None:
                miss_pos[doc] = [i]
                miss_docs.append(doc)
            else:
                pos.append(i)

        if miss_docs:
            pairs = [(query, d) for d in miss_docs]
            with self.tok_lock:
                encs = self.tokenizer.encode_batch(pairs)
            lengths = [len(e.ids) for e in encs]
            buckets = _build_length_buckets(lengths, self.batch_size, self.max_batch_tokens)
            need_tt = "token_type_ids" in self.input_names
            miss_scores = [0.0] * len(miss_docs)
            with self.run_lock:
                for b_idx in buckets:
                    full_feed = _pad_encodings(encs, b_idx, pad_id=self.pad_id, need_token_type=need_tt)
                    feed = {k: v for k, v in full_feed.items() if k in self.input_names}
                    raw = _run_ort_session(
                        self.session,
                        feed,
                        [self.output_names[0]],
                        use_iobinding=self.use_iobinding,
                        io_binding=self._io_binding,
                    )[0]
                    logits = np.asarray(raw, dtype=np.float32).reshape(len(b_idx), -1)[:, 0]
                    probs = 1.0 / (1.0 + np.exp(-np.clip(logits, -60.0, 60.0)))
                    for row, orig_idx in enumerate(b_idx):
                        miss_scores[orig_idx] = float(probs[row])
            for doc, sc in zip(miss_docs, miss_scores):
                self.cache.put((query, doc), sc)
                for idx in miss_pos[doc]:
                    scores[idx] = sc

        self.calls += 1
        self.pairs += len(documents)
        return [float(s) for s in scores]  # type: ignore[arg-type]


def convert_to_fp16(model_dir: str, is_reranker: bool = False) -> None:
    """将 FP32 model.onnx 轻量转换为 model_fp16.onnx（不覆盖原文件）。

    当当前 Python 缺少 onnx / onnxconverter-common 时，建议用一次性临时 venv 生成:
      python3 -m venv --system-site-packages /tmp/onnx-conv
      /tmp/onnx-conv/bin/pip install onnx==1.23.2 onnxconverter-common==1.16.0
      /tmp/onnx-conv/bin/python embed-server.py --convert-fp16 --model-dir ...
    """
    try:
        import onnx
        from onnx import TensorProto
        import onnxconverter_common.float16 as occ_f16
    except ImportError as exc:
        raise RuntimeError(
            "FP16 转换需要临时安装 onnx 与 onnxconverter-common：\n"
            "  python3 -m venv /tmp/onnx-conv && "
            "/tmp/onnx-conv/bin/pip install onnx onnxconverter-common && "
            f"/tmp/onnx-conv/bin/python {sys.argv[0]} --convert-fp16 --model-dir {model_dir}\n"
            f"缺失依赖: {exc}"
        ) from exc

    src = os.path.join(model_dir, "model.onnx")
    dst = os.path.join(model_dir, "model_fp16.onnx")
    if not os.path.exists(src):
        raise FileNotFoundError(f"找不到源模型: {src}")

    # onnxconverter-common 默认 _npfloat16_to_int 为纯 Python 循环，2.2GB 权重会极其缓慢；
    # 替换为 numpy 零拷贝 uint16 视图转换，数秒内完成。
    occ_f16._npfloat16_to_int = (
        lambda arr: np.asarray(arr, dtype=np.float16).view(np.uint16).astype(np.int32).tolist()
    )
    print(f"[convert] loading {src} ...", flush=True)
    model = onnx.load(src, load_external_data=True)
    # 先收集原始 /2/Constant* 节点（bge-m3 L2-norm 在 FP32 token_embeddings 上运行，且 1e-12 在 FP16 会下溢）
    norm_consts = {n.name: onnx.NodeProto() for n in model.graph.node if n.name.startswith("/2/Constant")}
    for n in model.graph.node:
        if n.name in norm_consts:
            norm_consts[n.name].CopyFrom(n)

    print("[convert] converting FP32 -> FP16 ...", flush=True)
    fp16 = occ_f16.convert_float_to_float16(
        model,
        keep_io_types=True,
        disable_shape_infer=True,
    )
    if not is_reranker:
        for i, n in enumerate(fp16.graph.node):
            # BGE-M3 的 attention mask Cast 必须对齐至 FLOAT16 才能与 Constant_8(fp16) 执行 Sub。
            if n.op_type == "Cast" and n.name == "/0/auto_model/Cast":
                for attr in n.attribute:
                    if attr.name == "to" and attr.i == TensorProto.FLOAT:
                        attr.i = TensorProto.FLOAT16
            elif n.name in norm_consts:
                fp16.graph.node[i].CopyFrom(norm_consts[n.name])
            elif n.name == "/2/Div":
                n.output[0] = "sentence_embedding"
        kept_nodes = [n for n in fp16.graph.node if n.name != "/2/Div_cast_to_sentence_embedding"]
        del fp16.graph.node[:]
        fp16.graph.node.extend(kept_nodes)
        kept_vis = [vi for vi in fp16.graph.value_info if vi.name != "/2/Div_cast_to_sentence_embedding"]
        del fp16.graph.value_info[:]
        fp16.graph.value_info.extend(kept_vis)

    use_ext = os.path.exists(src + "_data")
    if use_ext:
        data_name = "model_fp16.onnx_data"
        data_abs = os.path.join(model_dir, data_name)
        if os.path.exists(data_abs):
            os.remove(data_abs)
        onnx.save_model(
            fp16,
            dst,
            save_as_external_data=True,
            all_tensors_to_one_file=True,
            location=data_name,
            size_threshold=1024,
        )
        os.chmod(data_abs, 0o644)
    else:
        onnx.save(fp16, dst)
    os.chmod(dst, 0o644)
    print(f"[convert] saved {dst} (external_data={use_ext})", flush=True)


EMB: Embedder | None = None
RERANK: RerankEngine | None = None


class ReuseThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True

    def log_message(self, fmt, *args):
        if os.environ.get("EMBED_VERBOSE") == "1":
            sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), fmt % args))

    def _send(self, code: int, obj: dict) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict | None:
        try:
            n = int(self.headers.get("Content-Length", 0))
            return json.loads(self.rfile.read(n) or b"{}")
        except Exception as e:
            self._send(400, {"error": {"message": f"bad json: {e}", "type": "invalid_request_error"}})
            return None

    def do_GET(self):
        assert EMB is not None
        if self.path.startswith("/health"):
            rerank_info = None
            if RERANK is not None:
                rerank_info = {
                    "model": RERANK.model_name,
                    "precision": RERANK.precision,
                    "providers": RERANK.providers,
                    "calls": RERANK.calls,
                    "pairs": RERANK.pairs,
                    "cache": RERANK.cache.stats(),
                }
            self._send(200, {
                "status": "ok",
                "model": "bge-m3",
                "dim": 1024,
                "max_length": EMB.max_length,
                "batch_size": EMB.batch_size,
                "max_batch_tokens": EMB.max_batch_tokens,
                "pre_pooled": EMB.pre_pooled,
                "precision": EMB.precision,
                "providers": EMB.providers,
                "io_binding": EMB.use_iobinding,
                "calls": EMB.calls,
                "texts": EMB.texts,
                "cache": EMB.cache.stats(),
                "rerank": RERANK is not None,
                "reranker": rerank_info,
                "uptime_s": round(time.time() - EMB.started, 1),
            })
        elif self.path.startswith("/v1/models"):
            models = [{"id": "bge-m3", "object": "model", "owned_by": "local-onnx"}]
            if RERANK is not None:
                models.append({"id": RERANK.model_name, "object": "model", "owned_by": "local-onnx"})
            self._send(200, {"object": "list", "data": models})
        else:
            self._send(404, {"error": {"message": "not found", "type": "invalid_request_error"}})

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path in ("/v1/embeddings", "/v1/embeddings/"):
            self._handle_embeddings()
        elif path in ("/rerank", "/v1/rerank"):
            self._handle_rerank()
        else:
            self._send(404, {"error": {"message": "not found", "type": "invalid_request_error"}})

    def _handle_embeddings(self) -> None:
        assert EMB is not None
        req = self._read_json()
        if req is None:
            return
        inp = req.get("input")
        if os.environ.get("EMBED_VERBOSE") == "1":
            sys.stderr.write("[req] keys=%s model=%r input_type=%s input_preview=%r\n" % (
                sorted(req.keys()), req.get("model"), type(inp).__name__,
                (inp[:120] if isinstance(inp, str) else
                 [x[:60] if isinstance(x, str) else x for x in inp][:3] if isinstance(inp, list) else inp)))
        if isinstance(inp, str):
            texts, single = [inp], True
        elif isinstance(inp, list) and all(isinstance(x, str) for x in inp):
            texts, single = inp, False
        else:
            self._send(400, {"error": {"message": "input must be a string or list of strings",
                                       "type": "invalid_request_error"}})
            return
        if not texts or not any(t.strip() for t in texts):
            self._send(400, {"error": {"message": "input is empty or blank",
                                       "type": "invalid_request_error"}})
            return
        try:
            t0 = time.time()
            vecs = EMB.encode(texts)
        except Exception as e:
            self._send(500, {"error": {"message": f"inference failed: {e}", "type": "server_error"}})
            return
        toks = sum(len(t) for t in texts)
        self._send(200, {
            "object": "list",
            "model": req.get("model") or "bge-m3",
            "data": [{"object": "embedding", "index": i, "embedding": v.tolist()}
                     for i, v in enumerate(vecs)],
            "usage": {"prompt_tokens": toks, "total_tokens": toks},
            "elapsed_ms": round((time.time() - t0) * 1000, 1),
            "single": single,
        })

    def _handle_rerank(self) -> None:
        if RERANK is None:
            self._send(503, {"error": {"message": "reranker not loaded", "type": "server_error"}})
            return
        req = self._read_json()
        if req is None:
            return
        # 同时兼容 OpenAI/Jina/Cohere 平铺格式与 DashScope input/parameters 包装格式
        if isinstance(req.get("input"), dict):
            query = req["input"].get("query")
            raw_docs = req["input"].get("documents")
            params = req.get("parameters") if isinstance(req.get("parameters"), dict) else {}
            top_n = req.get("top_n", params.get("top_n"))
            return_docs = req.get("return_documents", params.get("return_documents", True))
        else:
            query = req.get("query")
            raw_docs = req.get("documents")
            top_n = req.get("top_n")
            return_docs = req.get("return_documents", True)

        if not isinstance(query, str) or not query.strip():
            self._send(400, {"error": {"message": "query must be a non-empty string",
                                       "type": "invalid_request_error"}})
            return
        if not isinstance(raw_docs, list):
            self._send(400, {"error": {"message": "documents must be a list",
                                       "type": "invalid_request_error"}})
            return
        docs: list[str] = []
        for item in raw_docs:
            if isinstance(item, str):
                docs.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                docs.append(item["text"])
            else:
                self._send(400, {"error": {"message": "documents elements must be strings or {text: str}",
                                           "type": "invalid_request_error"}})
                return
        if not docs:
            self._send(200, {
                "id": str(uuid.uuid4()),
                "model": req.get("model") or RERANK.model_name,
                "results": [],
                "usage": {"total_tokens": len(query)},
                "elapsed_ms": 0.0,
            })
            return
        if top_n is not None:
            try:
                top_n = max(1, int(top_n))
            except Exception:
                self._send(400, {"error": {"message": "top_n must be an integer",
                                           "type": "invalid_request_error"}})
                return
        try:
            t0 = time.time()
            scores = RERANK.score_pairs(query, docs)
        except Exception as e:
            self._send(500, {"error": {"message": f"rerank failed: {e}", "type": "server_error"}})
            return

        ranked = sorted(enumerate(scores), key=lambda x: x[1], reverse=True)
        if top_n is not None:
            ranked = ranked[:top_n]
        results = []
        for orig_idx, sc in ranked:
            entry = {"index": orig_idx, "relevance_score": sc}
            if return_docs:
                entry["document"] = docs[orig_idx]
            results.append(entry)
        toks = len(query) + sum(len(d) for d in docs)
        self._send(200, {
            "id": str(uuid.uuid4()),
            "model": req.get("model") or RERANK.model_name,
            "scores": [float(s) for s in scores],
            "results": results,
            "usage": {"total_tokens": toks},
            "elapsed_ms": round((time.time() - t0) * 1000, 1),
        })


def main():
    global EMB, RERANK
    ap = argparse.ArgumentParser()
    ap.add_argument("--model-dir",
                    default=os.environ.get("BGE_M3_DIR", DEFAULT_EMBED_DIR),
                    help="bge-m3 ONNX 目录；默认取 BGE_M3_DIR 或 ~/.cache/bge-m3-onnx")
    ap.add_argument("--rerank-dir",
                    default=os.environ.get("BGE_RERANK_DIR", DEFAULT_RERANK_DIR),
                    help="bge-reranker-base ONNX 目录（设 none 可关闭）；默认 ~/.cache/bge-reranker-base-onnx")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8792)
    ap.add_argument("--max-length", type=int, default=512)
    ap.add_argument("--batch-size", type=int,
                    default=int(os.environ.get("EMBED_BATCH_SIZE", "0")),
                    help="最大微批条数（0 表示 CUDA=32 / CPU=8）")
    ap.add_argument("--max-batch-tokens", type=int,
                    default=int(os.environ.get("EMBED_MAX_BATCH_TOKENS", "16384")))
    ap.add_argument("--threads", type=int, default=0)
    ap.add_argument("--precision", choices=["auto", "fp16", "fp32"],
                    default=os.environ.get("EMBED_PRECISION", "auto"))
    ap.add_argument("--io-binding", choices=["auto", "on", "off"],
                    default=os.environ.get("EMBED_IO_BINDING", "auto"))
    ap.add_argument("--cache-size", type=int,
                    default=int(os.environ.get("EMBED_CACHE_SIZE", "4096")))
    ap.add_argument("--coalesce-ms", type=float,
                    default=float(os.environ.get("EMBED_COALESCE_MS", "0.0")))
    ap.add_argument("--providers", default=None, help="覆盖 EMBED_PROVIDERS（逗号分隔）")
    ap.add_argument("--convert-fp16", action="store_true",
                    help="离线将 model.onnx 转为 model_fp16.onnx 后退出（需 onnx 与 onnxconverter-common）")
    a = ap.parse_args()

    if a.convert_fp16:
        convert_to_fp16(a.model_dir, is_reranker=False)
        if a.rerank_dir and a.rerank_dir.lower() != "none" and os.path.exists(os.path.join(a.rerank_dir, "model.onnx")):
            convert_to_fp16(a.rerank_dir, is_reranker=True)
        return

    t0 = time.time()
    EMB = Embedder(
        a.model_dir,
        max_length=a.max_length,
        batch_size=a.batch_size,
        max_batch_tokens=a.max_batch_tokens,
        threads=a.threads,
        precision=a.precision,
        io_binding=a.io_binding,
        cache_size=a.cache_size,
        coalesce_ms=a.coalesce_ms,
        providers_override=a.providers,
    )
    print(
        f"已加载 bge-m3（{time.time()-t0:.1f}s）| precision={EMB.precision} | "
        f"输入 {sorted(EMB.input_names)} | 取输出 {EMB.fetch_outputs} | "
        f"pre_pooled={EMB.pre_pooled} | io_binding={EMB.use_iobinding}",
        flush=True,
    )

    if a.rerank_dir and a.rerank_dir.lower() != "none" and os.path.isdir(a.rerank_dir):
        if os.path.exists(os.path.join(a.rerank_dir, "model.onnx")) or os.path.exists(
            os.path.join(a.rerank_dir, "model_fp16.onnx")
        ):
            t1 = time.time()
            RERANK = RerankEngine(
                a.rerank_dir,
                max_length=a.max_length,
                batch_size=EMB.batch_size,
                max_batch_tokens=a.max_batch_tokens,
                threads=a.threads,
                precision=a.precision,
                io_binding=a.io_binding,
                cache_size=a.cache_size,
                providers_override=a.providers,
            )
            print(
                f"已加载 {RERANK.model_name}（{time.time()-t1:.1f}s）| precision={RERANK.precision} | "
                f"输出 {RERANK.output_names}",
                flush=True,
            )

    srv = ReuseThreadingHTTPServer((a.host, a.port), Handler)
    print(
        f"监听 http://{a.host}:{a.port}  max_length={a.max_length} "
        f"batch={EMB.batch_size} max_tokens={a.max_batch_tokens} cache={a.cache_size}",
        flush=True,
    )
    srv.serve_forever()


if __name__ == "__main__":
    main()
