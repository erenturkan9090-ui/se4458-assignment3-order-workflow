"""Deducts stock and confirms the order in one DynamoDB transaction.
Stock is only deducted if enough is left, so it can't go below zero."""

import os

from botocore.exceptions import ClientError

from orderlib.db import dynamodb, log, now_iso, orders_table, to_decimal
from orderlib.errors import InsufficientStockError, OrderStateError

def _decimal_tree(value):
    if isinstance(value, list):
        return [_decimal_tree(v) for v in value]
    if isinstance(value, dict):
        return {k: _decimal_tree(v) for k, v in value.items()}
    if isinstance(value, float):
        return to_decimal(value)
    return value


def lambda_handler(event, context):
    order_id = event["orderId"]
    pricing = _decimal_tree(event["pricing"])
    processed_at = now_iso()

    # the resource client converts Python values to DynamoDB types itself
    transact_items = []
    for line in pricing["lines"]:
        transact_items.append(
            {
                "Update": {
                    "TableName": os.environ["PRODUCTS_TABLE"],
                    "Key": {"productId": line["productId"]},
                    "UpdateExpression": "SET availableQuantity = availableQuantity - :q, updatedAt = :now",
                    "ConditionExpression": "attribute_exists(productId) AND availableQuantity >= :q",
                    "ExpressionAttributeValues": {":q": line["quantity"], ":now": processed_at},
                }
            }
        )

    transact_items.append(
        {
            "Update": {
                "TableName": os.environ["ORDERS_TABLE"],
                "Key": {"orderId": order_id},
                "UpdateExpression": (
                    "SET #s = :confirmed, #items = :items, subtotal = :subtotal, discountRate = :rate, "
                    "discount = :discount, deliveryCharge = :delivery, totalAmount = :total, currency = :currency, "
                    "deliveryType = :deliveryType, paymentMethod = :paymentMethod, "
                    "processedAt = :now, processingDate = :date, notificationStatus = :pending"
                ),
                "ConditionExpression": "#s = :processing AND paymentStatus = :captured",
                "ExpressionAttributeNames": {"#s": "status", "#items": "items"},
                "ExpressionAttributeValues": {
                    ":confirmed": "CONFIRMED",
                    ":processing": "PROCESSING",
                    ":captured": "CAPTURED",
                    ":items": pricing["lines"],
                    ":subtotal": pricing["subtotal"],
                    ":rate": pricing["discountRate"],
                    ":discount": pricing["discount"],
                    ":delivery": pricing["deliveryCharge"],
                    ":total": pricing["totalAmount"],
                    ":currency": pricing.get("currency", "USD"),
                    ":deliveryType": event["deliveryType"],
                    ":paymentMethod": event["paymentMethod"],
                    ":now": processed_at,
                    ":date": processed_at[:10],
                    ":pending": "PENDING",
                },
            }
        }
    )

    try:
        dynamodb().meta.client.transact_write_items(TransactItems=transact_items)
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "TransactionCanceledException":
            raise
        return _handle_cancellation(order_id, pricing["lines"], exc)

    log("order_confirmed", orderId=order_id, totalAmount=pricing["totalAmount"], items=len(pricing["lines"]))
    return {"status": "CONFIRMED", "processedAt": processed_at, "idempotentReplay": False}


def _handle_cancellation(order_id, lines, exc):
    order = orders_table().get_item(Key={"orderId": order_id}, ConsistentRead=True).get("Item", {})

    # Retry after a commit that already succeeded: do nothing, report success.
    if order.get("status") == "CONFIRMED":
        log("order_confirm_replayed", orderId=order_id)
        return {"status": "CONFIRMED", "processedAt": order.get("processedAt"), "idempotentReplay": True}

    reasons = exc.response.get("CancellationReasons", [])
    failed_products = [
        lines[i]["productId"]
        for i, reason in enumerate(reasons[: len(lines)])
        if reason.get("Code") == "ConditionalCheckFailed"
    ]
    order_reason = reasons[len(lines)].get("Code") if len(reasons) > len(lines) else None

    if order_reason == "ConditionalCheckFailed":
        raise OrderStateError(
            f"Order {order_id} cannot be confirmed: status={order.get('status')}, "
            f"paymentStatus={order.get('paymentStatus')}"
        ) from exc

    if failed_products or not reasons:
        log("stock_conflict", orderId=order_id, products=failed_products)
        raise InsufficientStockError(
            f"Stock changed after the availability check for: {', '.join(failed_products) or 'unknown products'}"
        ) from exc

    raise exc
