"""enrichment --apply must leave a CSV untouched when the cache adds nothing.

Every supplier runs `enrichment.py --apply --supplier X` once per product
type. When a cached value was already in the cell, the apply still rewrote the
file, so the rims run re-saved the tires CSV after augment_tires had read it.
The upload bundle's stale-source gate then blocked on a file nobody had
changed (WheelsMart, 22 Nov: rewritten 11 s after its Shopify CSV).
"""
import os
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "shared"))
import enrichment as E  # noqa: E402


def _setup(tmp_path, monkeypatch, cell, cached):
    src = tmp_path / "wheelmart_tires_20261122_012056.csv"
    pd.DataFrame({"sku": ["A1"], "designation": [cell]}).to_csv(src, index=False)
    os.utime(src, (1_000_000, 1_000_000))
    monkeypatch.setattr(E, "load_cache", lambda: {"k": {"designation": cached}})
    monkeypatch.setattr(E, "discover_candidates", lambda *a, **k: [dict(
        source_file=str(src), cache_key="k", row_index=0,
        value_col="designation", writable=True)])
    return src


def test_an_unchanged_value_does_not_rewrite_the_file(tmp_path, monkeypatch):
    src = _setup(tmp_path, monkeypatch, cell="P", cached="P")
    stats = E.apply_cached(["designation"], "wheelsmart", write=True)
    assert stats["designation"]["files_written"] == []
    assert os.path.getmtime(src) == 1_000_000


def test_a_new_value_is_still_written(tmp_path, monkeypatch):
    src = _setup(tmp_path, monkeypatch, cell="", cached="LT")
    stats = E.apply_cached(["designation"], "wheelsmart", write=True)
    assert stats["designation"]["files_written"] == [str(src)]
    assert pd.read_csv(src, dtype=str)["designation"].tolist() == ["LT"]
