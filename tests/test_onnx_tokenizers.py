"""The ONNX embedder with either generation of the tokenizers library, and the repair of
memories stored while it was failing."""
import os

import pytest

from logica_mind import LogicaMind
from logica_mind.embeddings import HashingEmbedder
from logica_mind.embeddings.base import embed_or_none
from logica_mind.embeddings.onnx import OnnxEmbedder


class Broken(HashingEmbedder):
    def embed(self, texts):
        raise RuntimeError("no vectors today")


def _tokenizer():
    tokenizers = pytest.importorskip("tokenizers")
    from tokenizers import models, pre_tokenizers
    tok = tokenizers.Tokenizer(models.WordLevel({"[UNK]": 0, "a": 1, "b": 2, "c": 3}, unk_token="[UNK]"))
    tok.pre_tokenizer = pre_tokenizers.Whitespace()
    return tok


def test_tokenizer_cuts_and_pads_with_the_installed_library():
    ready = OnnxEmbedder(max_length=2)._ready_tokenizer(_tokenizer())
    encs = ready.encode_batch(["a b c", "a"])
    assert [list(e.ids) for e in encs] == [[1, 2], [1, 0]]
    assert [list(e.attention_mask) for e in encs] == [[1, 1], [1, 0]]


def test_real_model_finds_by_meaning():
    pytest.importorskip("onnxruntime")
    emb = OnnxEmbedder()
    if not os.path.exists(os.path.join(emb.cache_dir, "model.onnx")):
        pytest.skip("model not on this computer")
    q, near, far = emb.embed(["The car is parked outside", "A vehicle stands on the street", "Recipe for chocolate cake"])
    dot = lambda a, b: sum(x * y for x, y in zip(a, b))
    assert len(q) == 384 and dot(q, near) > dot(q, far) + 0.2


def test_a_failing_embedder_never_loses_the_memory():
    assert embed_or_none(Broken(), "x") is None
    mind = LogicaMind(embedder=Broken())
    mind.user.observe("prefers short answers")
    assert any("short answers" in (m.content or "") for m in mind.store.all(mind.user.namespace))


def test_embed_missing_fills_only_what_the_store_reports():
    mind = LogicaMind(embedder=HashingEmbedder())
    written = []
    mind.store.missing_embeddings = lambda limit: [("n", "1", "one"), ("m", "2", "two"), ("n", "3", "three")]
    mind.store.set_embeddings = lambda ns, pairs: written.extend((ns, mid, len(v)) for mid, v in pairs)
    assert mind.embed_missing(batch=1) == 3
    assert sorted(w[:2] for w in written) == [("m", "2"), ("n", "1"), ("n", "3")]
    mind.embedder = Broken()
    with pytest.raises(RuntimeError):
        mind.embed_missing()
