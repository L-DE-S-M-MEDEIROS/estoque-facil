"""Conservative three-way merge of inventory snapshots, without network access."""
from __future__ import annotations

import copy

from database_utils import INVENTORY_TABLES


class SyncConflict(RuntimeError):
    pass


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
            if ours == before:
                chosen = theirs
            elif theirs == before or ours == theirs:
                chosen = ours
            else:
                raise SyncConflict(f"Alterações simultâneas em {table} ({key}).")
            if chosen is not None:
                merged[key] = copy.deepcopy(chosen)
        result["tables"][table] = [merged[key] for key in sorted(merged)]

    # Recalculation/absolute counts are not additive. If both clients changed
    # a product's timeline, an absolute count needs human review.
    movements = [p.get("tables", {}).get("movements", []) for p in (base, local, remote)]
    products = {row["product_id"] for rows in movements for row in rows}
    for product in products:
        timelines = [[row for row in rows if row["product_id"] == product] for rows in movements]
        if timelines[0] != timelines[1] and timelines[0] != timelines[2]:
            if any(row["type"] in ("ajuste", "inventario") for rows in timelines for row in rows):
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
