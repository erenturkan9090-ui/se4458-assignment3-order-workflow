"""Calculates subtotal, discount, delivery charge and total."""

from orderlib import pricing
from orderlib.db import log, to_plain


def lambda_handler(event, context):
    order = event["order"]
    checked = {item["productId"]: item for item in event["items"]}

    lines = []
    for line in order["items"]:
        info = checked[line["productId"]]
        lines.append(
            {
                "productId": line["productId"],
                "name": info["name"],
                "quantity": line["quantity"],
                "unitPrice": info["unitPrice"],
            }
        )

    result = to_plain(pricing.calculate(lines, order["deliveryType"]))
    log("order_priced", orderId=order["orderId"], **{k: v for k, v in result.items() if k != "lines"})
    return result
