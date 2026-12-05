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
    # pipelines/shared has its own `config`; another test may have cached it, and
    # inventory_csv needs production's. Same isolation as test_catalog_locations.
    def _ours(name):
        return name in ("config", "inventory_csv") or name.split(".")[0] in ("core", "steps")

    saved = {k: v for k, v in sys.modules.items() if _ours(k)}
    for name in saved:
        del sys.modules[name]
    monkeypatch.syspath_prepend(str(PRODUCTION))
    import inventory_csv
    yield inventory_csv
    for name in [k for k in sys.modules if _ours(k)]:
        del sys.modules[name]
    sys.modules.update(saved)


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
