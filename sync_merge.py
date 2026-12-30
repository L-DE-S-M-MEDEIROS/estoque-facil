"""Conservative three-way merge of inventory snapshots, without network access."""
from __future__ import annotations

import copy
import math

from database_utils import INVENTORY_TABLES


class SyncConflict(RuntimeError):
    pass


def firebase_value(value):
    """Canonical REST value: Firebase removes null/empty nodes, not zero/false."""
    if isinstance(value, dict):
        values = {key: firebase_value(item) for key, item in value.items()}
        return {key: item for key, item in values.items() if item is not None} or None
    if isinstance(value, list):
        return [firebase_value(item) for item in value] or None
    if isinstance(value, float):
        if not math.isfinite(value):
            raise SyncConflict("Valor numérico inválido no estoque.")
        return int(value) if value.is_integer() else value
    return value


def canonical_payload(payload):
    """Normalize representation only; never drop a record or a stock change."""
    result = copy.deepcopy(payload)
    result.pop("exported_at", None)
    for table, rows in (result.get("tables") or {}).items():
        if isinstance(rows, list):
            rows.sort(key=lambda row: (row["mapping_id"], row["product_id"]) if table == "sku_mapping_products" else (row["id"],))
    photos = result.get("photos") or []
    if isinstance(photos, dict):
        photos = [{"name": key, "data": value} for key, value in photos.items()]
    result["photos"] = sorted(photos, key=lambda photo: photo["name"])
    return firebase_value(result)


def comparable_row(table, row):
    if row is None:
        return None
    result = dict(row)
    if table == "movements":
        result.pop("resulting_stock", None)
        if result.get("type") in ("ajuste", "inventario") and result.get("informed_quantity") is not None:
            result.pop("quantity", None)  # derived from the target and preceding balance
    return firebase_value(result)


def merge_payloads(base: dict, local: dict, remote: dict) -> dict:
    """Merge independent records. Ambiguous edits/deletions stay pending."""
    if any(p.get("format") != 1 for p in (base, local, remote)):
        raise SyncConflict("Formato incompatível na sincronização.")
    result = copy.deepcopy(remote)
    result["tables"] = {}

    def index(payload, table):
        rows = payload.get("tables", {}).get(table, [])
        if not isinstance(rows, list):
            raise SyncConflict(f"Tabela inválida: {table}.")
        indexed = {}
        for row in rows:
            key = ((row["mapping_id"], row["product_id"]) if table == "sku_mapping_products" else row["id"])
            if key in indexed:
                raise SyncConflict(f"Identificador duplicado em {table}.")
            indexed[key] = row
        return indexed

    # IDs allocated independently by old/offline clients may collide. Do not
    # guess whether identical-looking inserts represent one or two operations.
    for table in INVENTORY_TABLES:
        b, l, r = (index(p, table) for p in (base, local, remote))
        merged = {}
        for key in b.keys() | l.keys() | r.keys():
            before, ours, theirs = b.get(key), l.get(key), r.get(key)
            if before is None and ours is not None and theirs is not None:
                raise SyncConflict(f"Novos registros com o mesmo ID em {table} ({key}).")
            old_value, our_value, their_value = (comparable_row(table, row) for row in (before, ours, theirs))
            if our_value == old_value:
                chosen = theirs
            elif their_value == old_value or our_value == their_value:
                chosen = ours
            else:
                raise SyncConflict(f"Alterações simultâneas em {table} ({key}).")
            if chosen is not None:
                merged[key] = copy.deepcopy(chosen)
        result["tables"][table] = [merged[key] for key in sorted(merged)]

    # Compare stock intent by ID, not list order, missing null fields or
    # recalculated balances. Common historical counts do not make later sales
    # conflict; concurrent absolute counts or changes before them need review.
    movements = [p.get("tables", {}).get("movements", []) for p in (base, local, remote)]
    products = {row["product_id"] for rows in movements for row in rows}
    for product in products:
        timelines = [[row for row in rows if row["product_id"] == product] for rows in movements]
        stock_fields = {"id", "product_id", "type", "quantity", "informed_quantity", "movement_date", "created_at"}
        indexes = [{row["id"]: comparable_row("movements", {key: value for key, value in row.items() if key in stock_fields}) for row in rows} for rows in timelines]
        changes = [{key for key in indexes[0].keys() | side.keys() if indexes[0].get(key) != side.get(key)} for side in indexes[1:]]
        if changes[0] and changes[1]:
            changed_rows = [row for side, keys in zip(indexes[1:], changes) for key in keys for row in (indexes[0].get(key), side.get(key)) if row]
            absolute = [row for rows in indexes for row in rows.values() if row["type"] in ("ajuste", "inventario")]
            order = lambda row: (row["movement_date"], row["created_at"], row["id"])
            if any(row["type"] in ("ajuste", "inventario") for row in changed_rows) or (absolute and min(map(order, changed_rows)) <= max(map(order, absolute))):
                raise SyncConflict(f"Contagem e movimentações simultâneas no produto {product}.")

    # derived balances must follow the same timeline as Database._recalculate_product
    balances = {}
    for row in sorted(result["tables"]["movements"], key=lambda m: (m["movement_date"], m["created_at"], m["id"])):
        product = row["product_id"]
        previous = balances.get(product, 0.0)
        if row["type"] in ("ajuste", "inventario") and row.get("informed_quantity") is not None:
            row["quantity"] = float(row["informed_quantity"]) - previous
        balances[product] = previous + float(row["quantity"])
        row["resulting_stock"] = balances[product]

    def photo_index(payload):
        photos = payload.get("photos", [])
        return photos if isinstance(photos, dict) else {p["name"]: p["data"] for p in photos}

    b, l, r = (photo_index(p) for p in (base, local, remote))
    photos = {}
    for key in b.keys() | l.keys() | r.keys():
        before, ours, theirs = b.get(key), l.get(key), r.get(key)
        if ours == before:
            value = theirs
        elif theirs == before or ours == theirs:
            value = ours
        else:
            raise SyncConflict(f"Fotos alteradas simultaneamente: {key}.")
        if value is not None:
            photos[key] = value
    result["photos"] = [{"name": key, "data": value} for key, value in sorted(photos.items())]
    return result
