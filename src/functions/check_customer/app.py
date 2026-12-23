"""Checks that the customer exists and is ACTIVE."""

from orderlib.db import customers_table, log


def lambda_handler(event, context):
    customer_id = event["customerId"]
    item = customers_table().get_item(Key={"customerId": customer_id}).get("Item")

    if item is None:
        result = {"customerId": customer_id, "exists": False, "eligible": False, "status": None, "name": None}
    else:
        status = item.get("eligibilityStatus")
        result = {
            "customerId": customer_id,
            "exists": True,
            "eligible": status == "ACTIVE",
            "status": status,
            "name": item.get("name"),
        }

    log("customer_checked", **result)
    return result
