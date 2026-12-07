"""CPU embeddings (fastembed, bge-small) with a vector cache in state.db."""
from __future__ import annotations

import hashlib
import os

import numpy as np

from . import config, db

MODEL = "BAAI/bge-small-en-v1.5"
_model = None


def _get_model():
    global _model
    if _model is None:
        os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
        if any(config.MODELS.glob("*bge-small*")):
            os.environ.setdefault("HF_HUB_OFFLINE", "1")
        from fastembed import TextEmbedding
        _model = TextEmbedding(MODEL, cache_dir=str(config.MODELS), threads=os.cpu_count() // 4 or 2)
    return _model


def embed(texts: list[str]) -> np.ndarray:
    """L2-normalized vectors, one row per text."""
    keys = [hashlib.sha1((MODEL + "\0" + t).encode()).hexdigest() for t in texts]
    out: list[np.ndarray | None] = [None] * len(texts)
    missing: list[int] = []
    for i, k in enumerate(keys):
        r = db.q1("SELECT vec FROM embeddings WHERE key=?", k)
        if r:
            out[i] = np.frombuffer(r["vec"], dtype=np.float32)
        else:
            missing.append(i)
    if missing:
        vecs = list(_get_model().embed([texts[i] for i in missing], batch_size=32))
        for i, v in zip(missing, vecs):
            v = np.asarray(v, dtype=np.float32)
            v = v / (np.linalg.norm(v) or 1.0)
            out[i] = v
            db.ex("INSERT OR REPLACE INTO embeddings(key, model, vec) VALUES(?,?,?)", keys[i], MODEL, v.tobytes())
    if not out:
        return np.zeros((0, 384), dtype=np.float32)
    return np.vstack(out)


def paper_text(title: str, abstract: str) -> str:
    abstract = (abstract or "")[:1800]
    return f"{title}. {abstract}".strip()
