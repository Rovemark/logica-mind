"""ONNX embedder (optional: `pip install logica-mind[onnx]`).

True semantic embeddings WITHOUT torch: onnxruntime + tokenizers are ~50MB of
wheels (vs ~2GB for the torch stack), so a lean client gets real semantic recall
out of the box. Default model: all-MiniLM-L6-v2 exported to ONNX (384 dims,
mean-pooled + L2-normalised — the exact same vectors as LocalEmbedder).
MULTILINGUAL has the same size and understands Portuguese and other languages; two
models never share a vector space, so changing it goes through `vector_switch`.

The model files (~90 to 135MB) auto-download once from Hugging Face into
~/.cache/logica-mind/onnx/<model>/ — no network use after that.
"""
from __future__ import annotations

import hashlib
import os
import urllib.request
from typing import List, Optional

from .base import Embedder

_HF = "https://huggingface.co/{repo}/resolve/{revision}/{path}"
_DEFAULT_REPO = "Xenova/all-MiniLM-L6-v2"
_FILES = {"model.onnx": "onnx/model.onnx", "tokenizer.json": "tokenizer.json"}
ENGLISH = _DEFAULT_REPO
MULTILINGUAL = "Xenova/paraphrase-multilingual-MiniLM-L12-v2"
# A pinned model is always the same file: exact revision and exact content.
_PINNED = {
    MULTILINGUAL: {
        "revision": "2c4055b12046f11709e9df2c122e59ffbdc2f900",
        "model.onnx": ("onnx/model_quantized.onnx", "66fc00f5f29afcaff34092e1bdd20008ca3918265a82fb9695a551e510cc4ebc"),
        "tokenizer.json": ("tokenizer.json", "b60b6b43406a48bf3638526314f3d232d97058bc93472ff2de930d43686fa441"),
    },
}


class OnnxEmbedder(Embedder):
    name = "onnx"

    def __init__(self, repo: str = _DEFAULT_REPO, dim: Optional[int] = None,
                 cache_dir: Optional[str] = None, max_length: int = 256, threads: int = 0):
        self.repo = repo
        self.threads = threads                          # 0 = the runtime decides
        self._dim = dim or 384
        self.max_length = max_length
        self.cache_dir = cache_dir or os.path.join(
            os.path.expanduser("~"), ".cache", "logica-mind", "onnx", repo.replace("/", "__"))
        self._sess = None
        self._tok = None

    # ---- lazy setup ----------------------------------------------------------
    @property
    def model(self) -> str:
        return self.repo

    @property
    def downloaded(self) -> bool:
        return all(os.path.exists(os.path.join(self.cache_dir, f)) for f in _FILES)

    def _fetch(self, fname: str, remote: str) -> str:
        path = os.path.join(self.cache_dir, fname)
        if not os.path.exists(path):
            os.makedirs(self.cache_dir, exist_ok=True)
            pinned = _PINNED.get(self.repo) or {}
            remote, expected = pinned.get(fname, (remote, None))
            url = _HF.format(repo=self.repo, revision=pinned.get("revision", "main"), path=remote)
            tmp, seen = f"{path}.{os.getpid()}.part", hashlib.sha256()
            try:
                with urllib.request.urlopen(url, timeout=60) as src, open(tmp, "wb") as out:  # nosec - fixed HF host
                    for block in iter(lambda: src.read(1 << 20), b""):
                        seen.update(block)
                        out.write(block)
                if expected and seen.hexdigest() != expected:
                    raise RuntimeError(f"{self.repo}/{fname}: the downloaded file is not the expected one")
                os.replace(tmp, path)
            finally:
                if os.path.exists(tmp):
                    os.remove(tmp)
        return path

    def _ensure(self):
        if self._sess is not None:
            return
        try:
            import onnxruntime as ort                   # type: ignore
            from tokenizers import Tokenizer            # type: ignore
        except ImportError as e:  # pragma: no cover
            raise RuntimeError(
                "onnx extras not installed. Run: pip install logica-mind[onnx] "
                "(onnxruntime + tokenizers — no torch needed)") from e
        model_path = self._fetch("model.onnx", _FILES["model.onnx"])
        tok_path = self._fetch("tokenizer.json", _FILES["tokenizer.json"])
        self._tok = self._ready_tokenizer(Tokenizer.from_file(tok_path))
        options = ort.SessionOptions()
        if self.threads:
            options.intra_op_num_threads = self.threads
        self._sess = ort.InferenceSession(model_path, options, providers=["CPUExecutionProvider"])

    def _ready_tokenizer(self, tok):
        """tokenizers 1.0 replaced the enable_* methods with settings and encodes only
        through the compiled copy; 0.x keeps both on the tokenizer itself."""
        if hasattr(tok, "enable_truncation"):
            tok.enable_truncation(max_length=self.max_length)
            tok.enable_padding()
            return tok
        from tokenizers import Padding, Truncation      # type: ignore
        tok.truncation = Truncation(max_length=self.max_length)
        tok.padding = Padding()
        return tok.compile()

    @property
    def dim(self) -> int:
        return self._dim

    # ---- embedding -----------------------------------------------------------
    def embed(self, texts: List[str]) -> List[List[float]]:
        self._ensure()
        import numpy as np                              # onnxruntime depends on numpy
        encs = self._tok.encode_batch([t or "" for t in texts])
        ids = np.array([e.ids for e in encs], dtype="int64")
        mask = np.array([e.attention_mask for e in encs], dtype="int64")
        feeds = {"input_ids": ids, "attention_mask": mask}
        # some exports also want token_type_ids — feed zeros when the graph asks
        names = {i.name for i in self._sess.get_inputs()}
        if "token_type_ids" in names:
            feeds["token_type_ids"] = np.zeros_like(ids)
        (hidden,) = self._sess.run(["last_hidden_state"], feeds)[:1]
        m = mask[..., None].astype(hidden.dtype)        # mean pooling over real tokens
        pooled = (hidden * m).sum(axis=1) / np.clip(m.sum(axis=1), 1e-9, None)
        norms = np.linalg.norm(pooled, axis=1, keepdims=True)
        pooled = pooled / np.clip(norms, 1e-9, None)
        self._dim = int(pooled.shape[1])
        return [list(map(float, v)) for v in pooled]
