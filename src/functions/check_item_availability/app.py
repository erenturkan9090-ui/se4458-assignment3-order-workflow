"""Runs inside the Map state: checks stock and price for one order item."""

from orderlib.db import log, products_table, to_plain


def lambda_handler(event, context):
    product_id = event["productId"]
    quantity = int(event["quantity"])
    item = products_table().get_item(Key={"productId": product_id}, ConsistentRead=True).get("Item")

    if item is None:
        result = {
            "productId": product_id,
            "quantity": quantity,
            "found": False,
            "available": False,
            "availableQuantity": 0,
            "unitPrice": None,
            "name": None,
        }
    else:
        available_quantity = int(item["availableQuantity"])
        result = {
            "productId": product_id,
            "quantity": quantity,
            "found": True,
            "available": available_quantity >= quantity,
            "availableQuantity": available_quantity,
            "unitPrice": to_plain(item["unitPrice"]),
            "name": item.get("name"),
        }

    log("item_checked", **result)
    return result
