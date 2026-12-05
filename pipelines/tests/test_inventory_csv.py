"""inventory_csv's default layout matches the sync: the same supplier quantity
at every inventory location, other locations and hand-managed SKUs untouched."""
import sys
from pathlib import Path

import pandas as pd
import pytest

PRODUCTION = Path(__file__).resolve().parent.parent.parent / "production"
pytest.importorskip("duckdb", reason="inventory_csv imports the local warehouse")


@pytest.fixture
def inv(monkeypatch):
    monkeypatch.syspath_prepend(str(PRODUCTION))
    import inventory_csv
    return inventory_csv


def _export(rows):
    cols = ["Handle", "SKU", "Location", "On hand (current)", "On hand (new)",
            "Available (not editable)", "Committed (not editable)",
            "Unavailable (not editable)"]
    df = pd.DataFrame([dict(zip(cols, r)) for r in rows], dtype=str)
    df["_sku"] = df["SKU"].str.strip()
    df["_stocked"] = df["On hand (current)"] != "not stocked"
    df["_available"] = df["Available (not editable)"].map(lambda v: int(v) if v.isdigit() else 0)
    df["_held"] = df["Committed (not editable)"].map(int)
    return df


def test_every_inventory_location_gets_the_supplier_quantity(inv):
    df = _export([
        ("h", "A", "Supplier Ordering Stock", "288", "", "288", "0", "0"),
        ("h", "A", "Kamloops", "284", "", "282", "2", "0"),       # 2 committed to an order
        ("h", "A", "Langley", "not stocked", "", "0", "0", "0"),
        ("h", "A", "Movana Supply", "0", "", "0", "0", "0"),      # not an inventory location
        ("m", "M", "Kamloops", "3", "", "3", "0", "0"),           # no supplier row
    ])
    out = inv.build_import_every_location(
        df, pd.Series({"A": 288}), locations=("Supplier Ordering Stock", "Kamloops", "Langley"))
    got = dict(zip(out["Location"], out["On hand (new)"]))
    # Supplier Ordering Stock already matches; Kamloops keeps its committed units
    # on top; Langley is stocked for the first time; Movana and M are untouched.
    assert got == {"Kamloops": "290", "Langley": "288"}
