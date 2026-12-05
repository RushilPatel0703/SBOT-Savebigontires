"""Tests for the catalog step's two guards and per-location inventory sync.

Run #13 (2026-10-30) got an empty store export, wiped all 15,170 mirror rows,
passed every gate on nothing and finished "success". The shrink gate must stop
that before the mirror is touched.

Supplier stock is kept at the same quantity at every inventory location (each
store and Supplier Ordering Stock — the client's layout, 2026-12-05). The sync
diffs each location on its own, stocks the ones an item is missing from, and
leaves locations outside the list alone.

These run the real steps against a real DuckDB warehouse, with a fake Shopify.
"""
import logging
import sys
from pathlib import Path

import pytest

PRODUCTION = Path(__file__).resolve().parent.parent.parent / "production"
pytest.importorskip("duckdb", reason="local warehouse backend needs duckdb")

STOCK, STORE_A, STORE_B, OTHER = ("gid://shopify/Location/1", "gid://shopify/Location/2",
                                  "gid://shopify/Location/3", "gid://shopify/Location/4")
NAMES = {STOCK: "Supplier Ordering Stock", STORE_A: "Kamloops", STORE_B: "Langley",
         OTHER: "Movana Supply"}
ALL3 = (STOCK, STORE_A, STORE_B)


@pytest.fixture
def prod(monkeypatch, tmp_path):
    def _ours(name):
        return name == "config" or name.split(".")[0] in ("core", "steps")

    saved = {k: v for k, v in sys.modules.items() if _ours(k)}
    for name in saved:
        del sys.modules[name]
    monkeypatch.syspath_prepend(str(PRODUCTION))
    import config
    monkeypatch.setattr(config, "SHOPIFY_INVENTORY_LOCATIONS",
                        ("Supplier Ordering Stock", "Kamloops", "Langley"))
    monkeypatch.setattr(config, "ZERO_STORE_LOCATIONS", False)
    from core.local_warehouse import LocalWarehouse
    from core.run_context import RunContext
    from steps import catalog, sync

    wh = LocalWarehouse(path=tmp_path / "test.duckdb")
    wh.migrate()

    def new_ctx(mode="live", force=False):
        ctx = RunContext(mode=mode, product_types=["tires"], warehouse=wh,
                         logger=logging.getLogger("test_catalog_locations"))
        ctx.force = force
        return ctx

    yield type("P", (), {"config": config, "catalog": catalog, "sync": sync,
                         "wh": wh, "new_ctx": staticmethod(new_ctx)})
    wh.close()
    for name in [k for k in sys.modules if _ours(k)]:
        del sys.modules[name]
    sys.modules.update(saved)


class FakeShopify:
    def __init__(self, skus, levels, location_names=NAMES):
        self.skus = skus                    # sku → total inventoryQuantity
        self.levels = levels                # sku → {location: qty}
        self.names = location_names
        self.writes = []                    # (location, [(item, qty)])
        self.activations = []

    def fetch_catalog(self):
        products = [{"id": "gid://shopify/Product/1", "handle": "h", "title": "t",
                     "productType": "Vehicle Tires", "tags": []}]
        variants = [{"id": f"gid://shopify/ProductVariant/{s}", "sku": s, "price": "100.00",
                     "inventoryQuantity": total, "inventoryItem": {"id": f"item-{s}"},
                     "__parentId": "gid://shopify/Product/1"}
                    for s, total in self.skus.items()]
        return products, variants

    def fetch_inventory_levels(self):
        locations = [{"id": g, "name": n, "isPrimary": g == STOCK} for g, n in self.names.items()]
        return locations, {f"item-{s}": dict(lv) for s, lv in self.levels.items()}

    def inventory_locations(self):
        import config
        from core.shopify_gql import ShopifyError
        by_name = {n: g for g, n in self.names.items()}
        missing = [w for w in config.SHOPIFY_INVENTORY_LOCATIONS if w not in by_name]
        if missing:
            raise ShopifyError(f"Inventory locations don't match the store — missing: {missing}")
        return {by_name[w]: w for w in config.SHOPIFY_INVENTORY_LOCATIONS}

    def set_inventory_quantities(self, location_gid, items):
        self.writes.append((location_gid, list(items)))

    def activate_inventory_batched(self, location_gid, items):
        self.activations.append((location_gid, list(items)))
        return [(gid, True, None) for gid, _ in items]

    def cost_summary(self):
        return {}


def _seed_snapshot(wh, run_id, rows):
    wh.insert_many("merged_snapshot", [
        {"run_id": run_id, "product_type": "tires", "sku": s, "merged_price": 100,
         "merged_qty": q, "sources": "dttire", "winning_supplier": "dttire"}
        for s, q in rows.items()])


def _mirror(wh):
    return {r["sku"]: r["current_qty"] for r in
            wh.select("select sku, current_qty from shopify_products order by sku")}


# ── shrink gate ───────────────────────────────────────────────────────────────
def test_empty_export_fails_and_keeps_the_mirror(prod):
    full = FakeShopify({"A": 4, "B": 8}, {"A": {STOCK: 4}, "B": {STOCK: 8}})
    prod.catalog.run(prod.new_ctx(), full)
    assert _mirror(prod.wh) == {"A": 4, "B": 8}

    with pytest.raises(RuntimeError, match="fewer than"):
        prod.catalog.run(prod.new_ctx(), FakeShopify({}, {}))
    assert _mirror(prod.wh) == {"A": 4, "B": 8}       # untouched


def test_force_lets_an_intentional_wipe_through(prod):
    prod.catalog.run(prod.new_ctx(), FakeShopify({"A": 4}, {"A": {STOCK: 4}}))
    prod.catalog.run(prod.new_ctx(force=True), FakeShopify({}, {}))
    assert _mirror(prod.wh) == {}


def test_first_run_on_an_empty_mirror_passes(prod):
    prod.catalog.run(prod.new_ctx(), FakeShopify({"A": 4}, {"A": {STOCK: 4}}))
    assert _mirror(prod.wh) == {"A": 4}


def test_small_shrink_passes(prod):
    skus = {s: 1 for s in "ABCDEFGHIJ"}
    prod.catalog.run(prod.new_ctx(), FakeShopify(skus, {s: {STOCK: 1} for s in skus}))
    nine = {s: 1 for s in "ABCDEFGHI"}                  # 10% fewer
    prod.catalog.run(prod.new_ctx(), FakeShopify(nine, {s: {STOCK: 1} for s in nine}))
    assert len(_mirror(prod.wh)) == 9


# ── per-location stock ────────────────────────────────────────────────────────
def _everywhere(q):
    return {loc: q for loc in ALL3}


def _writes(shop):
    return {loc: dict(items) for loc, items in shop.writes}


def test_current_qty_is_the_highest_inventory_location_level(prod):
    shop = FakeShopify({"A": 30}, {"A": {STOCK: 4, STORE_A: 9, STORE_B: 2, OTHER: 15}})
    ctx = prod.new_ctx()
    prod.catalog.run(ctx, shop)
    assert _mirror(prod.wh) == {"A": 9}                 # OTHER isn't an inventory location
    assert ctx.location_levels == {"item-A": {STOCK: 4, STORE_A: 9, STORE_B: 2}}
    assert [(o["sku"], o["location"], o["qty"]) for o in ctx.offsite_stock] == [
        ("A", "Movana Supply", 15)]


def test_a_missing_inventory_location_stops_the_run(prod):
    names = {g: n for g, n in NAMES.items() if g != STORE_B}      # Langley renamed/removed
    shop = FakeShopify({"A": 4}, {"A": {STOCK: 4}}, location_names=names)
    with pytest.raises(Exception, match="Langley"):
        prod.catalog.run(prod.new_ctx(), shop)


def test_every_inventory_location_gets_the_same_quantity(prod):
    """A store that sold units (Kamloops 284 vs 288 elsewhere) is put back on the
    supplier number like the rest; a location outside the list is never written."""
    shop = FakeShopify({"A": 0}, {"A": {STOCK: 288, STORE_A: 284, STORE_B: 288, OTHER: 5}})
    ctx = prod.new_ctx()
    prod.catalog.run(ctx, shop)
    _seed_snapshot(prod.wh, ctx.run_id, {"A": 300})
    prod.sync.run_inventory(ctx, shop, dry_run=False)

    assert _writes(shop) == {loc: {"item-A": 300} for loc in ALL3}
    actions = prod.wh.select(f"select action, old_value, new_value from sync_actions "
                             f"where run_id = {ctx.run_id} order by new_value")
    assert [(a["action"], a["old_value"], a["new_value"]) for a in actions] == [
        ("inventory_set", "284", "300 @ Kamloops"),
        ("inventory_set", "288", "300 @ Langley"),
        ("inventory_set", "288", "300 @ Supplier Ordering Stock")]


def test_only_locations_that_differ_are_written(prod):
    shop = FakeShopify({"A": 0}, {"A": {STOCK: 6, STORE_A: 4, STORE_B: 6}})
    ctx = prod.new_ctx()
    prod.catalog.run(ctx, shop)
    _seed_snapshot(prod.wh, ctx.run_id, {"A": 6})
    prod.sync.run_inventory(ctx, shop, dry_run=False)
    assert _writes(shop) == {STORE_A: {"item-A": 6}}


def test_settled_store_makes_no_writes(prod):
    shop = FakeShopify({"A": 12}, {"A": _everywhere(4)})
    ctx = prod.new_ctx()
    prod.catalog.run(ctx, shop)
    _seed_snapshot(prod.wh, ctx.run_id, {"A": 4})
    prod.sync.run_inventory(ctx, shop, dry_run=False)
    assert shop.writes == [] and shop.activations == []


def test_hand_managed_skus_are_left_alone(prod):
    """M isn't in the snapshot and its product type isn't the supplier type the
    zero-out targets, so none of its levels are touched."""
    shop = FakeShopify({"A": 0, "M": 3}, {"A": _everywhere(1), "M": {STORE_A: 3}})
    ctx = prod.new_ctx()
    prod.catalog.run(ctx, shop)
    prod.wh.run_sql("update shopify_products set product_type = 'Wheels' where sku = 'M';")
    _seed_snapshot(prod.wh, ctx.run_id, {"A": 2})
    prod.sync.run_inventory(ctx, shop, dry_run=False)
    assert all(item != "item-M" for _, items in shop.writes for item, _ in items)


def test_dropped_supplier_sku_is_zeroed_at_every_inventory_location(prod):
    shop = FakeShopify({"A": 0, "D": 0}, {"A": _everywhere(1),
                                          "D": {STOCK: 3, STORE_A: 0, STORE_B: 3}})
    ctx = prod.new_ctx()
    prod.catalog.run(ctx, shop)
    _seed_snapshot(prod.wh, ctx.run_id, {"A": 1})
    prod.sync.run_inventory(ctx, shop, dry_run=False)
    assert _writes(shop) == {STOCK: {"item-D": 0}, STORE_B: {"item-D": 0}}


def test_dry_run_writes_nothing(prod):
    shop = FakeShopify({"A": 0}, {"A": {STOCK: 4, STORE_A: 9}})
    ctx = prod.new_ctx(mode="dry_run")
    prod.catalog.run(ctx, shop)
    _seed_snapshot(prod.wh, ctx.run_id, {"A": 4})
    prod.sync.run_inventory(ctx, shop, dry_run=True)
    assert shop.writes == [] and shop.activations == []
    rows = prod.wh.select(f"select action, status from sync_actions where run_id = {ctx.run_id} "
                          "order by action")
    assert [(r["action"], r["status"]) for r in rows] == [
        ("inventory_activate", "dry_run"), ("inventory_set", "dry_run")]


def test_other_locations_are_zeroed_only_when_switched_on(prod, monkeypatch):
    shop = FakeShopify({"A": 0}, {"A": {**_everywhere(2), OTHER: 5}})
    ctx = prod.new_ctx()
    prod.catalog.run(ctx, shop)
    _seed_snapshot(prod.wh, ctx.run_id, {"A": 2})
    prod.sync.run_inventory(ctx, shop, dry_run=False)
    assert shop.writes == []

    monkeypatch.setattr(prod.config, "ZERO_STORE_LOCATIONS", True)
    ctx = prod.new_ctx()
    prod.catalog.run(ctx, shop)
    _seed_snapshot(prod.wh, ctx.run_id, {"A": 2})
    prod.sync.run_inventory(ctx, shop, dry_run=False)
    assert _writes(shop) == {OTHER: {"item-A": 0}}


def test_inventory_sync_refuses_without_the_catalog_levels(prod):
    ctx = prod.new_ctx()
    with pytest.raises(RuntimeError, match="catalog"):
        prod.sync.run_inventory(ctx, FakeShopify({}, {}), dry_run=True)


def test_client_credentials_read_the_box_names(monkeypatch):
    for k in ("SHOPIFY_CLIENT_ID", "SHOPIFY_CLIENT_SECRET"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("SBOT_SHOPIFY_CLIENT_ID", "id-from-box")
    monkeypatch.setenv("SBOT_SHOPIFY_CLIENT_SECRET", "secret-from-box")
    monkeypatch.syspath_prepend(str(PRODUCTION))
    saved = sys.modules.pop("config", None)
    try:
        import config
        assert config.SHOPIFY_CLIENT_ID == "id-from-box"
        assert config.SHOPIFY_CLIENT_SECRET == "secret-from-box"
    finally:
        sys.modules.pop("config", None)
        if saved is not None:
            sys.modules["config"] = saved


def test_item_not_stocked_at_a_location_is_activated_there(prod):
    """inventorySetQuantities refuses an item at a location it isn't stocked at
    (ITEM_NOT_STOCKED_AT_LOCATION), so those levels are activated instead."""
    shop = FakeShopify({"A": 0, "B": 0}, {"A": {STOCK: 0}, "B": _everywhere(2)})
    ctx = prod.new_ctx()
    prod.catalog.run(ctx, shop)
    _seed_snapshot(prod.wh, ctx.run_id, {"A": 5, "B": 3})
    prod.sync.run_inventory(ctx, shop, dry_run=False)

    assert sorted(shop.activations) == sorted([(STORE_A, [("item-A", 5)]),
                                               (STORE_B, [("item-A", 5)])])
    assert _writes(shop) == {STOCK: {"item-A": 5, "item-B": 3},
                             STORE_A: {"item-B": 3}, STORE_B: {"item-B": 3}}
