#!/usr/bin/env python3
"""Shopify GraphQL Admin API client — replaces every REST call in the old sync.

Capabilities:
  execute()                 — cost-aware query/mutation with THROTTLED backoff
  fetch_catalog()           — full product+variant export via bulk operation (JSONL)
  update_variant_price()    — productVariantsBulkUpdate (per product)
  set_inventory_quantities()— inventorySetQuantities, up to 250 items per call
  inventory_locations()     — the configured stock locations, by name
  create_product()          — productSet (synchronous) for new single-variant products
  online_store_publication_id() / publish_product() — sales-channel publishing
    (requires read_publications + write_publications scopes on the app token)
"""

import json
import time

import requests

import config
from core.shopify_auth import ShopifyAuthError, default_provider


class ShopifyError(Exception):
    pass


# Since November 2026 Shopify refuses bulk queries from a Dev Dashboard app until
# they are switched on for it, and switches them off again after 31 days unused.
# The catalog export is a bulk query, so without this every run fails at step 1.
BULK_ACCESS_HELP = (
    "Shopify refused the bulk query: this app doesn't have bulk queries enabled. In the "
    "Dev Dashboard open Apps -> (this app) -> Settings -> Access requests and click "
    "'Enable bulk queries'. Access is immediate, and lapses again after 31 days without "
    "a bulk query.")


class ShopifyThrottled(Exception):
    pass


class ShopifyGQL:
    def __init__(self, logger=None, token_provider=None):
        self.url = config.SHOPIFY_GRAPHQL_URL
        self.auth = token_provider or default_provider()
        self.log = logger
        self.cost_log = []          # per-request cost/throttle samples
        self.throttle_waits = []    # seconds slept on THROTTLED

    @property
    def headers(self):
        # Read per request: a client-credentials token is renewed mid-run.
        try:
            token = self.auth.get()
        except ShopifyAuthError as e:
            raise ShopifyError(str(e)) from e
        return {"X-Shopify-Access-Token": token, "Content-Type": "application/json"}

    # ── core execute with throttle handling ────────────────────────────────────
    #
    # BUG FIXED: this used `for attempt in range(retries)` with `continue` for
    # BOTH real failures and THROTTLED waits. `continue` still advances the loop
    # variable, so — despite the old comment claiming "throttling doesn't burn a
    # retry" — every throttle wait consumed one of the 5 attempts. A large sync
    # is throttled constantly by design (that is how Shopify's leaky bucket
    # works), so calls died with "Shopify unreachable after 5 attempts" while
    # the server was healthy and had only ever answered THROTTLED.
    #
    # Now: a `while` loop with an explicit counter incremented ONLY on genuine
    # failures (network exception, 5xx, non-THROTTLED GraphQL error). 429 and
    # THROTTLED retry indefinitely, which is what the REST layer in
    # pipelines/shared/config.py already did correctly.
    def execute(self, query, variables=None, label=None):
        last_err = None
        attempt = 0
        renewed = False
        while attempt < config.SHOPIFY_RETRIES:
            try:
                r = requests.post(self.url, headers=self.headers,
                                  json={"query": query, "variables": variables or {}},
                                  timeout=config.SHOPIFY_TIMEOUT)
            except requests.RequestException as e:
                last_err = str(e)
                attempt += 1
                time.sleep(2 ** attempt)
                continue

            # A minted token revoked or expired early: renew once and retry.
            # A second 401 is a real credentials problem and falls through.
            if r.status_code == 401 and not renewed and self.auth.invalidate():
                renewed = True
                if self.log:
                    self.log.info("Shopify returned 401 - renewing the access token")
                continue
            if r.status_code == 429:                      # rare on GraphQL, but honour it
                time.sleep(max(2.0, float(r.headers.get("Retry-After", 2))))
                continue                                   # doesn't burn a retry attempt
            if r.status_code >= 500:
                last_err = f"HTTP {r.status_code}: {r.text[:300]}"
                attempt += 1
                time.sleep(2 ** attempt)
                continue
            if not r.ok:
                raise ShopifyError(f"HTTP {r.status_code}: {r.text[:500]}")

            body = r.json()
            self._record_cost(body, label)

            errors = body.get("errors") or []
            if errors:
                if any(e.get("extensions", {}).get("code") == "THROTTLED" for e in errors):
                    wait = self._throttle_wait(body)
                    self.throttle_waits.append(wait)
                    if self.log:
                        self.log.debug(f"Shopify throttled — waiting {wait:.1f}s")
                    time.sleep(wait)
                    continue                              # doesn't burn a retry attempt
                raise ShopifyError(f"GraphQL errors: {json.dumps(errors)[:800]}")
            return body["data"]

        raise ShopifyError(f"Shopify unreachable after {config.SHOPIFY_RETRIES} attempts: {last_err}")

    # ── cost / throttle instrumentation ────────────────────────────────────────
    # Shopify's GraphQL limit is a cost budget, not a request count, so "how
    # close was this run to the ceiling" is the only useful capacity signal
    # before the catalog doubles. Logged at the end of each sync step.
    def _record_cost(self, body, label):
        try:
            cost = body["extensions"]["cost"]
            ts   = cost["throttleStatus"]
            self.cost_log.append({
                "label": label,
                "requested": cost.get("requestedQueryCost"),
                "actual": cost.get("actualQueryCost"),
                "currently_available": ts.get("currentlyAvailable"),
                "restore_rate": ts.get("restoreRate"),
            })
        except (KeyError, TypeError):
            pass

    def cost_summary(self):
        by_label = {}
        for entry in self.cost_log:
            label = entry["label"] or "(unlabeled)"
            agg = by_label.setdefault(label, {"calls": 0, "total_actual": 0.0, "max_actual": 0.0})
            agg["calls"] += 1
            actual = entry["actual"] or 0
            agg["total_actual"] += actual
            agg["max_actual"] = max(agg["max_actual"], actual)
        for agg in by_label.values():
            agg["avg_actual"] = agg["total_actual"] / agg["calls"] if agg["calls"] else 0
        return {
            "by_label": by_label,
            "throttle_wait_count": len(self.throttle_waits),
            "throttle_wait_seconds_total": round(sum(self.throttle_waits), 1),
        }

    def verify_scopes(self):
        """Access scopes on this token — used by preflight to fail early and
        clearly rather than on the first write."""
        data = self.execute(
            "{ currentAppInstallation { accessScopes { handle } } }",
            label="verify_scopes",
        )
        return sorted(s["handle"] for s in data["currentAppInstallation"]["accessScopes"])

    @staticmethod
    def _throttle_wait(body):
        try:
            ts = body["extensions"]["cost"]["throttleStatus"]
            needed = body["extensions"]["cost"]["requestedQueryCost"] - ts["currentlyAvailable"]
            return max(1.0, needed / ts["restoreRate"] + 0.5)
        except (KeyError, TypeError, ZeroDivisionError):
            return 2.0

    # ── locations ──────────────────────────────────────────────────────────────
    #
    # Supplier stock goes to every location named in
    # config.SHOPIFY_INVENTORY_LOCATIONS, matched by name. Never by position:
    # `locations` has no ordering guarantee (database-testing-2 once returned a
    # store before its primary, and every write went to the wrong place). A
    # configured name the store lacks is refused rather than skipped, because
    # a renamed store would otherwise quietly stop receiving stock.
    def inventory_locations(self):
        """{location gid: name} for every configured inventory location, in
        config order. Raises ShopifyError if any configured name is missing."""
        data = self.execute(
            "{ locations(first: 50, includeInactive: false) { nodes { id name } } }",
            label="inventory_locations",
        )
        by_name = {}
        for n in data["locations"]["nodes"]:
            by_name.setdefault(n["name"].strip(), []).append(n["id"])
        want = config.SHOPIFY_INVENTORY_LOCATIONS
        if not want:
            raise ShopifyError("SHOPIFY_INVENTORY_LOCATIONS is empty — no location to write stock to.")
        missing = [w for w in want if w not in by_name]
        dupes = [w for w in want if len(by_name.get(w, [])) > 1]
        if missing or dupes:
            raise ShopifyError(
                f"Inventory locations don't match the store — missing: {missing}, "
                f"ambiguous (same name twice): {dupes}. Active locations: "
                f"{sorted(by_name)}. Fix SHOPIFY_INVENTORY_LOCATIONS — refusing to guess.")
        result = {by_name[w][0]: w for w in want}
        if self.log:
            self.log.info(f"Inventory locations ({len(result)}): {', '.join(want)}")
        return result

    # ── bulk catalog export ────────────────────────────────────────────────────
    CATALOG_QUERY = """
    {
      products {
        edges {
          node {
            id
            handle
            title
            productType
            tags
            variants {
              edges {
                node {
                  id
                  sku
                  price
                  inventoryQuantity
                  inventoryItem { id }
                }
              }
            }
          }
        }
      }
    }
    """

    def fetch_catalog(self):
        """Run a bulk operation exporting all products+variants.
        Returns (products, variants): lists of JSONL objects; variant objects
        carry __parentId referencing their product's gid.
        """
        products, variants = [], []
        for obj in self._run_bulk_query(self.CATALOG_QUERY, "catalog"):
            if obj.get("__parentId"):
                variants.append(obj)
            else:
                products.append(obj)
        if self.log:
            self.log.info(f"Bulk export downloaded: {len(products)} products, {len(variants)} variants")
        return products, variants

    # Per-location stock. ProductVariant.inventoryQuantity is the total over
    # every location, so the sync can't tell the stock location's units from a
    # store's. A bulk query allows only two levels of nested connections, which
    # rules out products → variants → inventoryLevels; locations → inventoryLevels
    # fits.
    INVENTORY_LEVELS_QUERY = """
    {
      locations(includeInactive: false) {
        edges {
          node {
            id
            name
            isPrimary
            inventoryLevels {
              edges {
                node {
                  item { id }
                  quantities(names: ["available"]) { name quantity }
                }
              }
            }
          }
        }
      }
    }
    """

    def fetch_inventory_levels(self):
        """Returns (locations, levels): locations is [{id, name, isPrimary}],
        levels maps inventory item gid → {location gid: available}. An item
        that isn't stocked at a location has no entry for it."""
        locations, levels = [], {}
        for obj in self._run_bulk_query(self.INVENTORY_LEVELS_QUERY, "inventory levels"):
            parent = obj.get("__parentId")
            if not parent:
                locations.append({k: obj.get(k) for k in ("id", "name", "isPrimary")})
                continue
            item = (obj.get("item") or {}).get("id")
            if not item:
                continue
            qty = next((q.get("quantity") for q in obj.get("quantities") or []
                        if q.get("name") == "available"), 0)
            levels.setdefault(item, {})[parent] = int(qty or 0)
        if self.log:
            self.log.info(f"Inventory levels downloaded: {len(locations)} locations, "
                          f"{sum(len(v) for v in levels.values())} levels")
        return locations, levels

    def _run_bulk_query(self, query, what):
        """Start a bulk query, wait for it, and return its JSONL objects."""
        self._ensure_no_running_bulk_query()

        start = """
        mutation($query: String!) {
          bulkOperationRunQuery(query: $query) {
            bulkOperation { id status }
            userErrors { field message }
          }
        }"""
        try:
            data = self.execute(start, {"query": query}, label="bulkOperationRunQuery")
        except ShopifyError as e:
            if "ACCESS_DENIED" in str(e) or "Access denied for bulkOperationRunQuery" in str(e):
                raise ShopifyError(BULK_ACCESS_HELP) from e
            raise
        errs = data["bulkOperationRunQuery"]["userErrors"]
        if errs:
            raise ShopifyError(f"bulkOperationRunQuery userErrors: {errs}")
        op_id = data["bulkOperationRunQuery"]["bulkOperation"]["id"]
        if self.log:
            self.log.info(f"Bulk {what} export started: {op_id}")

        url = self._poll_bulk(op_id)
        if url is None:                                    # nothing to export
            return []

        objs = []
        with requests.get(url, stream=True, timeout=300) as r:
            r.raise_for_status()
            for line in r.iter_lines():
                if line:
                    objs.append(json.loads(line))
        return objs

    def probe_bulk_query_access(self):
        """(ok, detail). Starts a tiny read-only bulk query (location ids), the only
        way to learn whether bulk queries are enabled for this app."""
        start = """
        mutation($query: String!) {
          bulkOperationRunQuery(query: $query) {
            bulkOperation { id status }
            userErrors { field message }
          }
        }"""
        try:
            data = self.execute(start, {"query": "{ locations { edges { node { id } } } }"},
                                label="probe_bulk_query")
        except ShopifyError as e:
            if "ACCESS_DENIED" in str(e) or "Access denied" in str(e):
                return False, BULK_ACCESS_HELP
            raise
        errs = data["bulkOperationRunQuery"]["userErrors"]
        if errs:                      # e.g. another bulk query is already running
            return True, f"enabled (probe not started: {errs[0].get('message')})"
        return True, "enabled"

    def _ensure_no_running_bulk_query(self):
        """A shop may run only ONE bulk query at a time. A previous run that was
        killed mid-export (the dashboard's Cancel button, a closed laptop) leaves
        one RUNNING server-side, and every later fetch_catalog() would then fail
        to start with no obvious cause. Wait the old one out instead."""
        data = self.execute("{ currentBulkOperation(type: QUERY) { id status } }",
                            label="check_running_bulk_query")
        op = data.get("currentBulkOperation")
        if op and op["status"] == "RUNNING":
            if self.log:
                self.log.warning(
                    f"Prior bulk query {op['id']} still RUNNING — waiting for it to finish.")
            self._poll_bulk(op["id"])

    def _poll_bulk(self, op_id):
        poll = """
        query($id: ID!) {
          node(id: $id) {
            ... on BulkOperation { id status errorCode objectCount url }
          }
        }"""
        waited = 0
        while waited < config.SHOPIFY_BULK_MAX_WAIT:
            time.sleep(config.SHOPIFY_BULK_POLL_SECONDS)
            waited += config.SHOPIFY_BULK_POLL_SECONDS
            op = self.execute(poll, {"id": op_id}, label="poll_bulk")["node"]
            status = op["status"]
            if status == "COMPLETED":
                if self.log:
                    self.log.info(f"Bulk export completed: {op['objectCount']} objects")
                return op["url"]
            if status in ("FAILED", "CANCELED", "EXPIRED"):
                raise ShopifyError(f"Bulk operation {status}: errorCode={op.get('errorCode')}")
        raise ShopifyError(f"Bulk operation timed out after {config.SHOPIFY_BULK_MAX_WAIT}s")

    # ── mutations ──────────────────────────────────────────────────────────────
    PRICE_MUTATION = """
    mutation($productId: ID!, $variants: [ProductVariantsBulkInput!]!) {
      productVariantsBulkUpdate(productId: $productId, variants: $variants) {
        userErrors { field message }
      }
    }"""

    def update_variant_price(self, product_gid, variant_gid, price):
        data = self.execute(self.PRICE_MUTATION, {
            "productId": product_gid,
            "variants": [{"id": variant_gid, "price": f"{price:.2f}"}],
        }, label="update_variant_price")
        errs = data["productVariantsBulkUpdate"]["userErrors"]
        if errs:
            raise ShopifyError(f"price update userErrors: {errs}")

    def update_prices_batched(self, items, batch_size=None):
        """items: list of (sku, product_gid, variant_gid, price).
        Returns [(sku, ok, error)] in input order.

        productVariantsBulkUpdate is per-product, so a naive price sync is one
        HTTP round-trip per SKU — a few thousand changed prices then take tens of
        minutes of pure latency, which is the difference between a sync the
        client will wait for and one they will not. GraphQL aliases let one
        request carry many independent mutations, so this sends batch_size of
        them at a time and reads each alias's userErrors separately.

        Each alias still succeeds or fails on its own — unlike
        inventorySetQuantities, there is no all-or-nothing batch here, so one bad
        SKU cannot take out the rest of its batch.
        """
        return self.update_variants_batched(
            [(sku, product_gid, {"id": variant_gid, "price": f"{price:.2f}"})
             for sku, product_gid, variant_gid, price in items],
            batch_size, label="update_prices_batched")

    def update_variants_batched(self, items, batch_size=None, label=None):
        """items: list of (key, product_gid, variant_input), where variant_input
        is one ProductVariantsBulkInput dict (it must carry the variant "id").
        Returns [(key, ok, error)] in input order. The aliasing behind
        update_prices_batched, for any variant field.
        """
        batch_size = batch_size or config.PRICE_ALIAS_BATCH
        results = []
        for i in range(0, len(items), batch_size):
            batch = items[i:i + batch_size]
            parts, variables = [], {}
            for j, (_key, product_gid, variant_input) in enumerate(batch):
                variables[f"p{j}"] = product_gid
                variables[f"v{j}"] = [variant_input]
                parts.append(
                    f"u{j}: productVariantsBulkUpdate(productId: $p{j}, variants: $v{j}) "
                    f"{{ userErrors {{ field message }} }}")
            var_decls = ", ".join(
                f"$p{j}: ID!, $v{j}: [ProductVariantsBulkInput!]!" for j in range(len(batch)))
            query = f"mutation({var_decls}) {{ {' '.join(parts)} }}"

            try:
                data = self.execute(query, variables, label=label or "update_variants_batched")
            except ShopifyError as e:
                # A transport/throttle failure kills the whole request, so mark
                # every SKU in it failed rather than silently reporting success.
                results.extend((key, False, str(e)[:500]) for key, *_ in batch)
                continue
            for j, (key, *_rest) in enumerate(batch):
                errs = data[f"u{j}"]["userErrors"]
                results.append((key, False, str(errs)[:500]) if errs else (key, True, None))
        return results

    INVENTORY_MUTATION = """
    mutation($input: InventorySetQuantitiesInput!) {
      inventorySetQuantities(input: $input) {
        userErrors { field message code }
      }
    }"""

    def set_inventory_quantities(self, location_gid, items):
        """items: list of (inventory_item_gid, qty). Max 250 — caller batches."""
        if len(items) > config.SHOPIFY_INVENTORY_BATCH:
            raise ValueError(f"max {config.SHOPIFY_INVENTORY_BATCH} items per call")
        data = self.execute(self.INVENTORY_MUTATION, {
            "input": {
                "name": "available",
                "reason": "correction",
                "ignoreCompareQuantity": True,
                "quantities": [
                    {"inventoryItemId": gid, "locationId": location_gid, "quantity": int(qty)}
                    for gid, qty in items
                ],
            }
        }, label="set_inventory_quantities")
        errs = data["inventorySetQuantities"]["userErrors"]
        if errs:
            raise ShopifyError(f"inventorySetQuantities userErrors: {errs}")

    def activate_inventory_batched(self, location_gid, items, batch_size=None):
        """Stock items at a location they aren't stocked at yet, with a starting
        available quantity. items: list of (inventory_item_gid, qty).
        Returns [(inventory_item_gid, ok, error)] in input order.

        inventorySetQuantities refuses such items with ITEM_NOT_STOCKED_AT_LOCATION,
        and inventoryActivate has no bulk form, so this aliases it the same way
        update_variants_batched aliases price updates. Each alias succeeds or
        fails on its own. In 2026-04 inventoryActivate requires an @idempotent
        key; 2026-01 doesn't.
        """
        batch_size = batch_size or config.PRICE_ALIAS_BATCH
        results = []
        for i in range(0, len(items), batch_size):
            batch = items[i:i + batch_size]
            parts, decls, variables = [], [], {}
            for j, (gid, qty) in enumerate(batch):
                variables.update({f"i{j}": gid, f"l{j}": location_gid, f"q{j}": int(qty)})
                decls.append(f"$i{j}: ID!, $l{j}: ID!, $q{j}: Int")
                parts.append(f"a{j}: inventoryActivate(inventoryItemId: $i{j}, locationId: $l{j}, "
                             f"available: $q{j}) {{ inventoryLevel {{ id }} userErrors {{ field message }} }}")
            query = f"mutation({', '.join(decls)}) {{ {' '.join(parts)} }}"
            try:
                data = self.execute(query, variables, label="activate_inventory_batched")
            except ShopifyError as e:
                results.extend((gid, False, str(e)[:500]) for gid, _ in batch)
                continue
            for j, (gid, _qty) in enumerate(batch):
                errs = data[f"a{j}"]["userErrors"]
                results.append((gid, False, str(errs)[:500]) if errs else (gid, True, None))
        return results

    # ── product creation ───────────────────────────────────────────────────────
    PRODUCT_SET_MUTATION = """
    mutation($input: ProductSetInput!) {
      productSet(input: $input, synchronous: true) {
        product {
          id
          handle
          variants(first: 1) {
            nodes { id sku price inventoryItem { id } }
          }
        }
        userErrors { field message }
      }
    }"""

    def create_product(self, *, title, description_html, vendor, product_type,
                       tags, handle, sku, price, qty, location_gids,
                       image_url=None, seo_title=None, seo_description=None):
        """Create one single-variant product (tracked inventory, ACTIVE), stocked
        with qty at each of location_gids.
        Returns dict with product_id / variant_id / inventory_item_id / handle.
        """
        product_input = {
            "title": title,
            "handle": handle,
            "descriptionHtml": description_html or "",
            "vendor": vendor,
            "productType": product_type,
            "tags": tags,
            "status": "ACTIVE",
            "productOptions": [{"name": "Title", "values": [{"name": "Default Title"}]}],
            "variants": [{
                "optionValues": [{"optionName": "Title", "name": "Default Title"}],
                "sku": sku,
                "price": f"{price:.2f}",
                "inventoryItem": {"tracked": True},
                # The same quantity at every inventory location, as the sync keeps it.
                "inventoryQuantities": [{
                    "locationId": gid,
                    "name": "available",
                    "quantity": int(qty),
                } for gid in location_gids],
            }],
        }
        if image_url:
            product_input["files"] = [{"originalSource": image_url, "contentType": "IMAGE"}]
        if seo_title or seo_description:
            product_input["seo"] = {"title": seo_title, "description": seo_description}

        data = self.execute(self.PRODUCT_SET_MUTATION, {"input": product_input})
        result = data["productSet"]
        if result["userErrors"]:
            raise ShopifyError(f"productSet userErrors: {result['userErrors']}")
        product = result["product"]
        variant = product["variants"]["nodes"][0]
        return {
            "product_id": product["id"],
            "variant_id": variant["id"],
            "inventory_item_id": variant["inventoryItem"]["id"],
            "handle": product["handle"],
        }

    def lookup_products_by_handle(self, handles, batch_size=50):
        """{handle: {product_id, title, skus}} for each handle a store product
        holds right now. Free handles are absent from the result.

        productSet refuses a handle that another product already has. The
        catalog mirror can't say whether a handle is taken, because it is keyed
        on SKU and a product whose variant has no SKU never gets into it. That
        is how 1,184 imported wheels made run #11 fail. So this asks Shopify:
        one aliased productByIdentifier per handle, an exact lookup rather than
        a search.
        """
        found = {}
        wanted = list(dict.fromkeys(h for h in handles if h))
        for i in range(0, len(wanted), batch_size):
            batch = wanted[i:i + batch_size]
            parts = [f"h{j}: productByIdentifier(identifier: {{handle: $h{j}}}) "
                     f"{{ id title variants(first: 5) {{ nodes {{ sku }} }} }}"
                     for j in range(len(batch))]
            var_decls = ", ".join(f"$h{j}: String!" for j in range(len(batch)))
            data = self.execute(f"query({var_decls}) {{ {' '.join(parts)} }}",
                                {f"h{j}": h for j, h in enumerate(batch)},
                                label="lookup_products_by_handle")
            for j, handle in enumerate(batch):
                node = data.get(f"h{j}")
                if node:
                    found[handle] = {
                        "product_id": node["id"],
                        "title": node["title"],
                        "skus": [(v.get("sku") or "").strip()
                                 for v in node["variants"]["nodes"]],
                    }
        return found

    # ── product removal ────────────────────────────────────────────────────────
    # Only prune_products.py calls these. The weekly sync never deletes: it
    # zeroes quantities, which is reversible, and a delete is not.
    def lookup_products_by_sku(self, skus, batch_size=25):
        """{sku: {product_id, variant_id, title, status}} read live from Shopify.

        Deliberately not read from the catalog mirror. The mirror is a snapshot,
        and acting on a snapshot is fine for a price write that the next run
        corrects but not for a delete that nothing corrects — if a SKU has been
        reassigned to a different product since the last catalog refresh, the
        mirror would name the wrong product and it would be gone before anyone
        noticed. Matching is re-checked here against what Shopify returns now.
        """
        query = """
        query($q: String!) {
          productVariants(first: 250, query: $q) {
            nodes { id sku product { id title status } }
          }
        }"""
        found = {}
        wanted = [s for s in skus if s]
        for i in range(0, len(wanted), batch_size):
            batch = wanted[i:i + batch_size]
            # Quoting each term keeps SKUs containing '-' from being read as
            # the query language's negation operator.
            q = " OR ".join(f'sku:"{s}"' for s in batch)
            data = self.execute(query, {"q": q}, label="lookup_products_by_sku")
            for node in data["productVariants"]["nodes"]:
                sku = (node.get("sku") or "").strip()
                # The search is a match, not an equality test, so confirm the
                # SKU actually is one we asked for before offering it up.
                if sku in batch and sku not in found:
                    found[sku] = {
                        "product_id": node["product"]["id"],
                        "variant_id": node["id"],
                        "title": node["product"]["title"],
                        "status": node["product"]["status"],
                    }
        return found

    PRODUCT_DELETE_MUTATION = """
    mutation($input: ProductDeleteInput!) {
      productDelete(input: $input) {
        deletedProductId
        userErrors { field message }
      }
    }"""

    def delete_product(self, product_gid):
        """Permanently delete one product. Returns the deleted product gid."""
        data = self.execute(self.PRODUCT_DELETE_MUTATION,
                            {"input": {"id": product_gid}}, label="delete_product")
        result = data["productDelete"]
        if result["userErrors"]:
            raise ShopifyError(f"productDelete userErrors: {result['userErrors']}")
        return result["deletedProductId"]

    # ── sales-channel publishing ───────────────────────────────────────────────
    def online_store_publication_id(self):
        """Publication gid of the Online Store channel, or None if the token
        lacks the read_publications scope (caller decides how to degrade)."""
        try:
            data = self.execute("{ publications(first: 20) { nodes { id name } } }")
        except ShopifyError as e:
            if "read_publications" in str(e) or "ACCESS_DENIED" in str(e):
                return None
            raise
        for node in data["publications"]["nodes"]:
            if node["name"] == "Online Store":
                return node["id"]
        return None

    PUBLISH_MUTATION = """
    mutation($id: ID!, $input: [PublicationInput!]!) {
      publishablePublish(id: $id, input: $input) {
        userErrors { field message }
      }
    }"""

    def publish_product(self, product_gid, publication_gid):
        data = self.execute(self.PUBLISH_MUTATION, {
            "id": product_gid,
            "input": [{"publicationId": publication_gid}],
        })
        errs = data["publishablePublish"]["userErrors"]
        if errs:
            raise ShopifyError(f"publishablePublish userErrors: {errs}")
