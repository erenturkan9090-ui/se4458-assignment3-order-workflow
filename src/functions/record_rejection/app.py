"""Saves rejected / failed orders to the Orders table."""

import re

from botocore.exceptions import ClientError

from orderlib.db import log, now_iso, orders_table, to_decimal

ID_PATTERN = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")
MESSAGES = {
    "INVALID_ORDER": "Order information is invalid",
    "CUSTOMER_NOT_FOUND": "Customer does not exist",
    "CUSTOMER_BLOCKED": "Customer is blocked",
    "PRODUCT_NOT_FOUND": "One or more products do not exist",
    "INSUFFICIENT_STOCK": "Insufficient product availability",
    "PAYMENT_DECLINED": "Payment permanently declined",
    "PAYMENT_UNAVAILABLE": "Payment failed after all retries",
    "INSUFFICIENT_STOCK_AT_FINALIZE": "Stock ran out after payment; payment refunded",
    "SYSTEM_ERROR": "Unexpected processing error",
}


def _order_identity(state):
    order = state.get("order") if isinstance(state.get("order"), dict) else {}
    order_id = order.get("orderId")
    if not (isinstance(order_id, str) and ID_PATTERN.match(order_id)):
        # No usable orderId: key the record by the file so the rejection is still stored.
        order_id = f"UNKNOWN#{state.get('source', {}).get('key', 'unknown')}"
    customer_id = order.get("customerId") if isinstance(order.get("customerId"), str) else "UNKNOWN"
    return order_id, customer_id, order


def _details(reason, state):
    checks = state.get("checks") or {}
    error = state.get("error") or {}
    if reason == "INVALID_ORDER":
        return {"errors": (state.get("validation") or {}).get("errors", [])}
    if reason in ("CUSTOMER_NOT_FOUND", "CUSTOMER_BLOCKED"):
        customer = checks.get("customer") or {}
        return {"customerId": customer.get("customerId"), "status": customer.get("status")}
    if reason == "PRODUCT_NOT_FOUND":
        return {"unknownProducts": [i["productId"] for i in checks.get("unknownProducts", [])]}
    if reason == "INSUFFICIENT_STOCK":
        return {
            "unavailableItems": [
                {"productId": i["productId"], "requested": i["quantity"], "available": i["availableQuantity"]}
                for i in checks.get("unavailableItems", [])
            ]
        }
    details = {"error": error.get("Error"), "cause": (error.get("Cause") or "")[:1000]}
    refund = state.get("refund")
    if refund:
        details["refund"] = refund
    return details


def _requested_items(order):
    items = order.get("items")
    if not isinstance(items, list):
        return []
    result = []
    for item in items[:50]:
        if isinstance(item, dict) and isinstance(item.get("productId"), str):
            quantity = item.get("quantity")
            result.append(
                {
                    "productId": item["productId"][:64],
                    "quantity": quantity if isinstance(quantity, int) and not isinstance(quantity, bool) else 0,
                }
            )
    return result


def lambda_handler(event, context):
    state = event["state"]
    execution_arn = event["executionArn"]
    reason = state["rejection"]["reason"]
    status = "FAILED" if reason == "SYSTEM_ERROR" else "REJECTED"
    message = MESSAGES.get(reason, reason)
    order_id, customer_id, order = _order_identity(state)
    processed_at = now_iso()
    details = _details(reason, state)
    table = orders_table()

    existing = table.get_item(Key={"orderId": order_id}, ConsistentRead=True).get("Item")
    recorded = False

    try:
        if existing is None:
            table.put_item(
                Item={
                    "orderId": order_id,
                    "customerId": customer_id,
                    "status": status,
                    "rejectionReason": reason,
                    "rejectionDetails": details,
                    "requestedItems": _requested_items(order),
                    "totalAmount": to_decimal(0),
                    "processedAt": processed_at,
                    "processingDate": processed_at[:10],
                    "sourceKey": state.get("source", {}).get("key", "unknown"),
                    "executionArn": execution_arn,
                },
                ConditionExpression="attribute_not_exists(orderId)",
            )
            recorded = True
        elif existing.get("executionArn") == execution_arn:
            table.update_item(
                Key={"orderId": order_id},
                UpdateExpression="SET #s = :status, rejectionReason = :reason, rejectionDetails = :details, "
                "requestedItems = :items, totalAmount = if_not_exists(totalAmount, :zero), "
                "processedAt = :now, processingDate = :date",
                ConditionExpression="#s = :processing",
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={
                    ":status": status,
                    ":reason": reason,
                    ":details": details,
                    ":items": _requested_items(order),
                    ":zero": to_decimal(0),
                    ":now": processed_at,
                    ":date": processed_at[:10],
                    ":processing": "PROCESSING",
                },
            )
            recorded = True
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise

    log("order_not_completed", orderId=order_id, reason=reason, status=status, recorded=recorded, details=details)
    return {"orderId": order_id, "reason": reason, "status": status, "message": message, "recorded": recorded}
