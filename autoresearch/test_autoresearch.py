#!/usr/bin/env python3
"""Stdlib-only unit tests for autoresearch infrastructure fixes.

Runs under `python3 -I` (as invoked by ./check.sh) without requiring torch,
CUDA, pandas, or network access.
"""

import ast
import hashlib
import importlib.util
import json
import os
import re
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

AUTORESEARCH_DIR = Path(__file__).resolve().parent
PREPARE_PATH = AUTORESEARCH_DIR / "prepare.py"
TRAIN_PATH = AUTORESEARCH_DIR / "train.py"
NOTEBOOK_PATH = AUTORESEARCH_DIR / "analysis.ipynb"
PYPROJECT_PATH = AUTORESEARCH_DIR / "pyproject.toml"
UV_LOCK_PATH = AUTORESEARCH_DIR / "uv.lock"


def _load_prepare_with_mocks(fake_requests=None, fake_torch=None):
    """Import prepare.py in isolation with mocked third-party dependencies."""
    fake_modules = {
        "requests": fake_requests or types.SimpleNamespace(
            RequestException=Exception,
            get=mock.MagicMock(),
        ),
        "pyarrow": types.ModuleType("pyarrow"),
        "pyarrow.parquet": types.SimpleNamespace(ParquetFile=mock.MagicMock()),
        "rustbpe": types.SimpleNamespace(Tokenizer=mock.MagicMock()),
        "tiktoken": types.SimpleNamespace(Encoding=mock.MagicMock()),
        "torch": fake_torch or types.SimpleNamespace(
            no_grad=lambda: (lambda fn: fn),
            long="long",
            int32="int32",
        ),
    }
    spec = importlib.util.spec_from_file_location("_test_prepare_mod", PREPARE_PATH)
    mod = importlib.util.module_from_spec(spec)
    with mock.patch.dict(sys.modules, fake_modules):
        spec.loader.exec_module(mod)
    return mod


def _extract_train_defs(names):
    """Compile and exec selected top-level defs/assignments from train.py."""
    source = TRAIN_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(TRAIN_PATH))
    selected = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in names:
            selected.append(node)
        elif isinstance(node, ast.Assign):
            targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
            if any(t in names for t in targets):
                selected.append(node)
    mod_ast = ast.Module(body=selected, type_ignores=[])
    ast.fix_missing_locations(mod_ast)
    return compile(mod_ast, str(TRAIN_PATH), "exec")


def _exec_attention_dispatch(cap, env_attention="", kernels_mod=None, flex_mod=None):
    """Execute train.py's attention backend dispatch block with mocked GPU/modules."""
    source = TRAIN_PATH.read_text(encoding="utf-8")
    marker_start = "# Attention backend:"
    marker_end = "from prepare import"
    start = source.index(marker_start)
    end = source.index(marker_end)
    snippet = source[start:end]

    fake_torch = types.SimpleNamespace(
        cuda=types.SimpleNamespace(get_device_capability=lambda: cap),
        arange=lambda n, device=None: list(range(n)),
    )
    fake_F = types.SimpleNamespace(scaled_dot_product_attention=mock.MagicMock())

    patched_modules = {}
    if kernels_mod is not None:
        patched_modules["kernels"] = kernels_mod
    if flex_mod is not None:
        patched_modules["torch.nn.attention.flex_attention"] = flex_mod

    ns = {"os": os, "torch": fake_torch, "F": fake_F}
    env_patch = {"ATTENTION": env_attention} if env_attention is not None else {}
    with mock.patch.dict(os.environ, env_patch, clear=False):
        if env_attention is None:
            os.environ.pop("ATTENTION", None)
        with mock.patch.dict(sys.modules, patched_modules):
            if kernels_mod is None:
                sys.modules.pop("kernels", None)
            if flex_mod is None:
                sys.modules.pop("torch.nn.attention.flex_attention", None)
            exec(compile(snippet, str(TRAIN_PATH), "exec"), ns)
    return ns


class FakeTensor:
    """Minimal tensor double for testing dataloader sync & Muon slicing."""

    def __init__(self, shape, data=None, device="cpu", dtype="float32", log=None, name="t"):
        self.shape = tuple(shape)
        self.device = device
        self.dtype = dtype
        self.grad = None
        self._log = log
        self._name = name
        if data is not None:
            self.data = data
        else:
            if len(shape) == 1:
                self.data = [0] * shape[0]
            elif len(shape) == 2:
                self.data = [[0] * shape[1] for _ in range(shape[0])]
            elif len(shape) == 3:
                self.data = [[[0] * shape[2] for _ in range(shape[1])] for _ in range(shape[0])]
            else:
                self.data = []

    def view(self, *shape):
        return FakeTensor(shape, data=self.data, device=self.device, dtype=self.dtype, log=self._log, name=self._name)

    def copy_(self, other, non_blocking=False):
        if self._log is not None:
            self._log.append((f"{self._name}.copy_", non_blocking))
        if isinstance(other, FakeTensor):
            self.data = [row[:] if isinstance(row, list) else row for row in other.data]
        return self

    def unbind(self, dim=0):
        assert dim == 0
        return [
            FakeTensor(self.shape[1:], data=item, device=self.device, dtype=self.dtype)
            for item in self.data
        ]

    def __getitem__(self, key):
        if isinstance(key, list):
            return FakeTensor(
                (len(key),) + self.shape[1:],
                data=[self.data[i] for i in key],
                device=self.device,
                dtype=self.dtype,
            )
        if isinstance(key, tuple):
            r, c = key
            if isinstance(r, slice):
                rows = self.data[r]
                return FakeTensor((len(rows), len(rows[0][c]) if rows else 0), data=[row[c] for row in rows])
            return self.data[r][c]
        if isinstance(key, slice):
            return FakeTensor((len(self.data[key]),), data=self.data[key], log=self._log, name=self._name)
        return self.data[key]

    def __setitem__(self, key, value):
        if isinstance(key, list):
            vals = value.data if isinstance(value, FakeTensor) else value
            for idx, v in zip(key, vals):
                self.data[idx] = v
            return
        if isinstance(key, tuple):
            r, c = key
            vals = value.data if isinstance(value, FakeTensor) else value
            self.data[r][c] = vals
            return
        self.data[key] = value


class PrepareDownloadTests(unittest.TestCase):
    def _make_response(self, chunks, headers=None, exit_log=None, raise_on_iter=None):
        class FakeResponse:
            def __init__(self):
                self.headers = headers or {}
                self.closed = False

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                self.closed = True
                if exit_log is not None:
                    exit_log.append(exc_type)
                return False

            def raise_for_status(self):
                pass

            def iter_content(self, chunk_size=1024):
                for c in chunks:
                    yield c
                if raise_on_iter is not None:
                    raise raise_on_iter

        return FakeResponse()

    def test_truncated_download_is_rejected_and_cleaned_up(self):
        exit_log = []
        fake_requests = types.SimpleNamespace(
            RequestException=RuntimeError,
            get=lambda url, stream=True, timeout=30: self._make_response(
                [b"abcde"],
                headers={"Content-Length": "100"},
                exit_log=exit_log,
            ),
        )
        mod = _load_prepare_with_mocks(fake_requests=fake_requests)
        with tempfile.TemporaryDirectory() as tmp:
            mod.DATA_DIR = tmp
            with mock.patch.object(mod.time, "sleep"):
                ok = mod.download_single_shard(0)
            self.assertFalse(ok)
            self.assertEqual(len(exit_log), 5)  # response closed on every retry
            self.assertEqual(os.listdir(tmp), [])  # neither .parquet nor .tmp left behind

    def test_complete_download_succeeds_and_closes_response(self):
        payload = b"0123456789"
        exit_log = []
        fake_requests = types.SimpleNamespace(
            RequestException=RuntimeError,
            get=lambda url, stream=True, timeout=30: self._make_response(
                [payload[:4], payload[4:]],
                headers={"Content-Length": str(len(payload))},
                exit_log=exit_log,
            ),
        )
        mod = _load_prepare_with_mocks(fake_requests=fake_requests)
        with tempfile.TemporaryDirectory() as tmp:
            mod.DATA_DIR = tmp
            ok = mod.download_single_shard(3)
            self.assertTrue(ok)
            self.assertEqual(exit_log, [None])
            dest = Path(tmp) / "shard_00003.parquet"
            self.assertTrue(dest.is_file())
            self.assertEqual(dest.read_bytes(), payload)

    def test_gzip_content_encoding_skips_raw_length_mismatch(self):
        decompressed = b"x" * 200
        fake_requests = types.SimpleNamespace(
            RequestException=RuntimeError,
            get=lambda url, stream=True, timeout=30: self._make_response(
                [decompressed],
                headers={"Content-Length": "40", "Content-Encoding": "gzip"},
            ),
        )
        mod = _load_prepare_with_mocks(fake_requests=fake_requests)
        with tempfile.TemporaryDirectory() as tmp:
            mod.DATA_DIR = tmp
            ok = mod.download_single_shard(1)
            self.assertTrue(ok)
            self.assertEqual((Path(tmp) / "shard_00001.parquet").read_bytes(), decompressed)


class PrepareDataloaderSyncTests(unittest.TestCase):
    def test_make_dataloader_waits_for_previous_h2d_copy_before_refilling_cpu_buffer(self):
        events = []

        class FakeEvent:
            def record(self):
                events.append("event.record")

            def synchronize(self):
                events.append("event.synchronize")

        def fake_empty(shape, dtype=None, pin_memory=False, device="cpu"):
            if isinstance(shape, int):
                shape = (shape,)
            name = "gpu" if device == "cuda" else ("cpu" if pin_memory else "row")
            return FakeTensor(shape, device=device, log=events, name=name)

        def fake_tensor(data, dtype=None):
            return FakeTensor((len(data),), data=list(data))

        fake_torch = types.SimpleNamespace(
            no_grad=lambda: (lambda fn: fn),
            long="long",
            int32="int32",
            empty=fake_empty,
            tensor=fake_tensor,
            cuda=types.SimpleNamespace(Event=FakeEvent),
        )
        mod = _load_prepare_with_mocks(fake_torch=fake_torch)
        mod._document_batches = lambda split: iter((["doc"] * 8, 1) for _ in range(100))

        class FakeTokenizer:
            def get_bos_token_id(self):
                return 0

            def encode(self, docs, prepend=None):
                return [[0, 1, 2, 3, 4] for _ in docs]

        loader = mod.make_dataloader(FakeTokenizer(), B=1, T=4, split="train", buffer_size=2)

        next(loader)
        # Batch 0: no synchronize before first copy; record happens right after H2D copy.
        self.assertEqual(
            events,
            [
                ("cpu.copy_", False),
                ("cpu.copy_", False),
                ("gpu.copy_", True),
                "event.record",
            ],
        )

        events.clear()
        next(loader)
        # Batch 1: synchronize must run BEFORE refilling cpu_buffer, then record after H2D copy.
        self.assertEqual(
            events,
            [
                "event.synchronize",
                ("cpu.copy_", False),
                ("cpu.copy_", False),
                ("gpu.copy_", True),
                "event.record",
            ],
        )

        events.clear()
        next(loader)
        self.assertEqual(events[0], "event.synchronize")
        self.assertEqual(events[-1], "event.record")


class TrainUnitTests(unittest.TestCase):
    def test_python_files_compile_cleanly(self):
        for path in (PREPARE_PATH, TRAIN_PATH):
            ast.parse(path.read_text(encoding="utf-8"), filename=str(path))

    def test_gpu_peak_flops_detection_covers_blackwell_and_shared_sm_models(self):
        ns = {"re": re}
        exec(
            _extract_train_defs(
                {"_GPU_NAME_BF16_PEAK_FLOPS", "_GPU_CAP_BF16_PEAK_FLOPS", "_detect_gpu_peak_flops"}
            ),
            ns,
        )
        detect = ns["_detect_gpu_peak_flops"]

        self.assertEqual(detect("NVIDIA B300 SXM", (10, 3)), 2250e12)
        self.assertEqual(detect("NVIDIA B200", (10, 0)), 2250e12)
        self.assertEqual(detect("NVIDIA H100 80GB HBM3", (9, 0)), 989.5e12)
        self.assertEqual(detect("NVIDIA L40S", (8, 9)), 362.05e12)
        self.assertEqual(detect("NVIDIA L40", (8, 9)), 181.05e12)
        self.assertEqual(detect("NVIDIA L4", (8, 9)), 121.0e12)
        self.assertEqual(detect("NVIDIA GeForce RTX 5090", (12, 0)), 209.5e12)
        self.assertEqual(detect("NVIDIA GeForce RTX 4090", (8, 9)), 165.2e12)
        self.assertEqual(detect("NVIDIA GeForce RTX 3090 Ti", (8, 6)), 80e12)
        self.assertEqual(detect("NVIDIA GeForce RTX 3090", (8, 6)), 71e12)
        # Capability fallback for unlisted consumer Blackwell GPU
        self.assertEqual(detect("NVIDIA GeForce RTX 5070 Ti", (12, 0)), 209.5e12)
        # Unknown GPU falls back to H100 peak FLOPS
        self.assertEqual(detect("NVIDIA Future GPU", (99, 0)), 989.5e12)

    def test_attention_backend_dispatch(self):
        fa3_calls = []

        def fake_get_kernel(repo):
            fa3_calls.append(repo)
            return types.SimpleNamespace(
                flash_attn_interface=types.SimpleNamespace(flash_attn_func=lambda *a, **k: "fa3_out")
            )

        fake_kernels = types.SimpleNamespace(get_kernel=fake_get_kernel)
        fake_flex = types.SimpleNamespace(
            flex_attention=lambda *a, **k: "flex_out",
            create_block_mask=lambda *a, **k: "block_mask",
        )

        # Hopper -> varunneal/flash-attention-3
        fa3_calls.clear()
        ns = _exec_attention_dispatch((9, 0), None, kernels_mod=fake_kernels, flex_mod=fake_flex)
        self.assertEqual(ns["_attn_backend"], "fa3")
        self.assertEqual(fa3_calls, ["varunneal/flash-attention-3"])

        # Ada -> kernels-community/flash-attn3
        fa3_calls.clear()
        ns = _exec_attention_dispatch((8, 9), None, kernels_mod=fake_kernels, flex_mod=fake_flex)
        self.assertEqual(ns["_attn_backend"], "fa3")
        self.assertEqual(fa3_calls, ["kernels-community/flash-attn3"])

        # Blackwell SM 12.0 -> skips FA3 completely, uses FlexAttention
        fa3_calls.clear()
        ns = _exec_attention_dispatch((12, 0), None, kernels_mod=fake_kernels, flex_mod=fake_flex)
        self.assertEqual(ns["_attn_backend"], "flex")
        self.assertEqual(fa3_calls, [])

        # Blackwell SM 10.0 -> skips FA3 completely, uses FlexAttention
        fa3_calls.clear()
        ns = _exec_attention_dispatch((10, 0), None, kernels_mod=fake_kernels, flex_mod=fake_flex)
        self.assertEqual(ns["_attn_backend"], "flex")
        self.assertEqual(fa3_calls, [])

        # Turing SM 7.5 -> skips FA3 and FlexAttention, uses SDPA
        fa3_calls.clear()
        ns = _exec_attention_dispatch((7, 5), None, kernels_mod=fake_kernels, flex_mod=fake_flex)
        self.assertEqual(ns["_attn_backend"], "sdpa")
        self.assertEqual(fa3_calls, [])

        # Explicit override ATTENTION=sdpa on Hopper skips FA3
        fa3_calls.clear()
        ns = _exec_attention_dispatch((9, 0), "sdpa", kernels_mod=fake_kernels, flex_mod=fake_flex)
        self.assertEqual(ns["_attn_backend"], "sdpa")
        self.assertEqual(fa3_calls, [])

        # Invalid ATTENTION value raises ValueError
        with self.assertRaises(ValueError):
            _exec_attention_dispatch((9, 0), "invalid", kernels_mod=fake_kernels, flex_mod=fake_flex)

        # FA3 kernel load failure on Ada falls back gracefully to FlexAttention
        failing_kernels = types.SimpleNamespace(
            get_kernel=mock.MagicMock(side_effect=RuntimeError("no binary"))
        )
        ns = _exec_attention_dispatch((8, 9), None, kernels_mod=failing_kernels, flex_mod=fake_flex)
        self.assertEqual(ns["_attn_backend"], "flex")

    def test_attention_sliding_window_mask_and_precompute_cache(self):
        # Verify SDPA sliding-window mask truth table & precompute caching
        sdpa_calls = []
        flex_calls = []
        block_mask_calls = []

        class Grid1D:
            def __init__(self, vals):
                self.vals = vals

            def __getitem__(self, key):
                if key == (slice(None), None):
                    return Grid2D([[v] for v in self.vals])
                if key == (None, slice(None)):
                    return Grid2D([list(self.vals)])
                raise KeyError(key)

        class Grid2D:
            def __init__(self, rows):
                self.rows = rows

            def _broadcast(self, other):
                h = max(len(self.rows), len(other.rows))
                w = max(len(self.rows[0]), len(other.rows[0]))
                a = [[self.rows[r if len(self.rows) > 1 else 0][c if len(self.rows[0]) > 1 else 0] for c in range(w)] for r in range(h)]
                b = [[other.rows[r if len(other.rows) > 1 else 0][c if len(other.rows[0]) > 1 else 0] for c in range(w)] for r in range(h)]
                return a, b

            def __le__(self, other):
                if isinstance(other, int):
                    return Grid2D([[v <= other for v in row] for row in self.rows])
                a, b = self._broadcast(other)
                return Grid2D([[x <= y for x, y in zip(ra, rb)] for ra, rb in zip(a, b)])

            def __sub__(self, other):
                a, b = self._broadcast(other)
                return Grid2D([[x - y for x, y in zip(ra, rb)] for ra, rb in zip(a, b)])

            def __and__(self, other):
                a, b = self._broadcast(other)
                return Grid2D([[x and y for x, y in zip(ra, rb)] for ra, rb in zip(a, b)])

        class DummyQKV:
            def __init__(self, shape, device="cuda:0"):
                self._shape = shape
                self.device = device

            def size(self, dim):
                return self._shape[dim]

            def transpose(self, a, b):
                s = list(self._shape)
                s[a], s[b] = s[b], s[a]
                return DummyQKV(tuple(s), device=self.device)

        # 1) SDPA path: check exact mask truth table for T=4, left_window=1
        ns_sdpa = _exec_attention_dispatch((7, 5), None)
        ns_sdpa["torch"].arange = lambda n, device=None: Grid1D(list(range(n)))
        ns_sdpa["F"].scaled_dot_product_attention = lambda q, k, v, **kw: (sdpa_calls.append(kw), q)[1]

        ns_sdpa["precompute_attention_masks"](4, [(1, 0), (4, 0)], "cuda:0")
        # Only short window (1 < 3) should be cached; full window (4 >= 3) uses is_causal=True
        self.assertEqual(list(ns_sdpa["_mask_cache"].keys()), [("sdpa", 4, 1, "cuda:0")])
        mask_rows = ns_sdpa["_mask_cache"][("sdpa", 4, 1, "cuda:0")].rows
        self.assertEqual(
            mask_rows,
            [
                [True, False, False, False],
                [True, True, False, False],
                [False, True, True, False],
                [False, False, True, True],
            ],
        )

        q = DummyQKV((2, 4, 6, 16))
        k = DummyQKV((2, 4, 2, 16))  # GQA: n_head=6, n_kv_head=2
        v = DummyQKV((2, 4, 2, 16))
        ns_sdpa["attention"](q, k, v, window_size=(4, 0))
        self.assertEqual(sdpa_calls[-1], {"is_causal": True, "enable_gqa": True})
        ns_sdpa["attention"](q, k, v, window_size=(1, 0))
        self.assertTrue(sdpa_calls[-1]["enable_gqa"])
        self.assertIs(sdpa_calls[-1]["attn_mask"], ns_sdpa["_mask_cache"][("sdpa", 4, 1, "cuda:0")])

        # 2) FlexAttention path on Blackwell: precompute caches BlockMask and attention reuses it
        def fake_create_block_mask(mask_mod, B, H, Q_LEN, KV_LEN, device=None):
            block_mask_calls.append((B, H, Q_LEN, KV_LEN, device))
            # Verify mask_mod semantics match causal + window
            self.assertTrue(mask_mod(0, 0, 2, 1))
            self.assertTrue(mask_mod(0, 0, 2, 2))
            self.assertFalse(mask_mod(0, 0, 2, 0))
            self.assertFalse(mask_mod(0, 0, 1, 2))
            return f"bm_{Q_LEN}"

        fake_flex = types.SimpleNamespace(
            flex_attention=lambda q, k, v, **kw: (flex_calls.append(kw), q)[1],
            create_block_mask=fake_create_block_mask,
        )
        ns_flex = _exec_attention_dispatch((12, 0), None, flex_mod=fake_flex)
        ns_flex["F"].scaled_dot_product_attention = lambda q, k, v, **kw: (sdpa_calls.append(kw), q)[1]
        ns_flex["precompute_attention_masks"](4, [(1, 0), (1, 0), (4, 0)], "cuda:0")
        self.assertEqual(block_mask_calls, [(None, None, 4, 4, "cuda:0")])  # built once despite 2 short layers
        ns_flex["attention"](q, k, v, window_size=(1, 0))
        self.assertEqual(len(block_mask_calls), 1)  # cache hit, no rebuild
        self.assertEqual(flex_calls[-1], {"block_mask": "bm_4", "enable_gqa": True})

    def test_file_sha256_prefix_helper(self):
        ns = {"hashlib": hashlib}
        exec(_extract_train_defs({"_file_sha256_prefix"}), ns)
        fn = ns["_file_sha256_prefix"]
        expected = hashlib.sha256(PREPARE_PATH.read_bytes()).hexdigest()[:16]
        self.assertEqual(fn(str(PREPARE_PATH)), expected)
        self.assertIsNone(fn(str(AUTORESEARCH_DIR / "does-not-exist.py")))

    def test_muon_step_handles_partial_frozen_params(self):
        fused_calls = []

        def fake_muon_step_fused(stacked_grads, stacked_params, mom_buf, sec_buf, *rest):
            fused_calls.append((stacked_grads.shape, stacked_params.shape, mom_buf.shape, sec_buf.shape))
            # Assert all batch dimensions match (the bug we fixed caused a mismatch here)
            self.assertEqual(stacked_grads.shape[0], mom_buf.shape[0])
            self.assertEqual(stacked_grads.shape[0], sec_buf.shape[0])
            # Mutate stacked_params and buffers to verify write-back
            for i in range(stacked_params.shape[0]):
                stacked_params.data[i] = [[99.0, 99.0], [99.0, 99.0]]
                mom_buf.data[i] = [[7.0, 7.0], [7.0, 7.0]]
                sec_buf.data[i] = [[3.0], [3.0]]

        class FakeScalar:
            def __init__(self, v=0.0):
                self.v = v

            def fill_(self, v):
                self.v = v

        class FakeOptimizerBase:
            def __init__(self, param_groups, defaults=None):
                self.param_groups = param_groups
                self.state = {}

        def fake_zeros(*shape, dtype=None, device=None):
            if len(shape) == 1 and isinstance(shape[0], tuple):
                shape = shape[0]
            return FakeTensor(shape, device=device, dtype=dtype)

        def fake_stack(tensors):
            return FakeTensor(
                (len(tensors),) + tensors[0].shape,
                data=[t.data for t in tensors],
                device=tensors[0].device,
                dtype=tensors[0].dtype,
            )

        fake_torch = types.SimpleNamespace(
            optim=types.SimpleNamespace(Optimizer=FakeOptimizerBase),
            tensor=lambda v, dtype=None, device=None: FakeScalar(v),
            float32="float32",
            zeros=fake_zeros,
            stack=fake_stack,
            no_grad=lambda: (lambda fn: fn),
        )
        ns = {"torch": fake_torch, "muon_step_fused": fake_muon_step_fused}
        exec(_extract_train_defs({"MuonAdamW"}), ns)
        MuonAdamW = ns["MuonAdamW"]

        p0 = FakeTensor((2, 2), data=[[1.0, 1.0], [1.0, 1.0]])
        p1 = FakeTensor((2, 2), data=[[2.0, 2.0], [2.0, 2.0]])
        p2 = FakeTensor((2, 2), data=[[3.0, 3.0], [3.0, 3.0]])
        # Freeze p0 (grad=None), train p1 and p2
        p0.grad = None
        p1.grad = FakeTensor((2, 2), data=[[0.1, 0.1], [0.1, 0.1]])
        p2.grad = FakeTensor((2, 2), data=[[0.2, 0.2], [0.2, 0.2]])

        opt = MuonAdamW([dict(kind="muon", params=[p0, p1, p2], lr=0.04, momentum=0.95, beta2=0.95, weight_decay=0.2, ns_steps=5)])
        opt.state[p0] = {}
        opt.step()

        self.assertEqual(len(fused_calls), 1)
        self.assertEqual(fused_calls[0], ((2, 2, 2), (2, 2, 2), (2, 2, 2), (2, 2, 1)))
        # p0 stayed untouched; p1 and p2 updated
        self.assertEqual(p0.data, [[1.0, 1.0], [1.0, 1.0]])
        self.assertEqual(p1.data, [[99.0, 99.0], [99.0, 99.0]])
        self.assertEqual(p2.data, [[99.0, 99.0], [99.0, 99.0]])
        # Momentum buffer row 0 untouched; rows 1 & 2 updated
        self.assertEqual(opt.state[p0]["momentum_buffer"].data[0], [[0, 0], [0, 0]])
        self.assertEqual(opt.state[p0]["momentum_buffer"].data[1], [[7.0, 7.0], [7.0, 7.0]])
        self.assertEqual(opt.state[p0]["momentum_buffer"].data[2], [[7.0, 7.0], [7.0, 7.0]])
        self.assertEqual(opt.state[p0]["step"], 1)

        # Unfreeze p0 -> full fast path runs on all 3 params
        p0.grad = FakeTensor((2, 2), data=[[0.3, 0.3], [0.3, 0.3]])
        opt.step()
        self.assertEqual(fused_calls[-1], ((3, 2, 2), (3, 2, 2), (3, 2, 2), (3, 2, 1)))
        self.assertEqual(p0.data, [[99.0, 99.0], [99.0, 99.0]])
        self.assertEqual(opt.state[p0]["step"], 2)


class PackagingAndNotebookTests(unittest.TestCase):
    def test_pyproject_and_lock_pin_torch_2_11_0(self):
        pyproject = PYPROJECT_PATH.read_text(encoding="utf-8")
        self.assertIn('"torch==2.11.0"', pyproject)
        lock = UV_LOCK_PATH.read_text(encoding="utf-8")
        self.assertIn('specifier = "==2.11.0"', lock)
        self.assertIn('name = "torch"\nversion = "2.11.0+cu128"', lock)

    def test_analysis_notebook_is_valid_json_and_handles_crash_first_baselines(self):
        nb = json.loads(NOTEBOOK_PATH.read_text(encoding="utf-8"))
        code_cells = ["".join(c["source"]) for c in nb["cells"] if c["cell_type"] == "code"]
        self.assertGreaterEqual(len(code_cells), 5)
        for idx, src in enumerate(code_cells):
            compile(src, f"analysis.ipynb#cell-{idx}", "exec")
        all_code = "\n".join(code_cells)
        self.assertNotIn('baseline_bpb = df.iloc[0]["val_bpb"]', all_code)
        self.assertIn("if valid.empty:", all_code)
        self.assertIn("if kept.empty:", all_code)


if __name__ == "__main__":
    unittest.main()
