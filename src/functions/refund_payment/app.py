"""Refunds a captured payment (simulated). Used when a step after payment fails."""

import uuid

from botocore.exceptions import ClientError

from orderlib.db import log, now_iso, orders_table


def lambda_handler(event, context):
    order_id = event["orderId"]
    refund_id = f"RFD-{uuid.uuid4().hex[:12].upper()}"
    try:
        orders_table().update_item(
            Key={"orderId": order_id},
            UpdateExpression="SET paymentStatus = :refunded, refundId = :rid, refundedAt = :now",
            # Never refund an order whose confirmation was already committed.
            ConditionExpression="paymentStatus = :captured AND #s <> :confirmed",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={
                ":refunded": "REFUNDED",
                ":captured": "CAPTURED",
                ":confirmed": "CONFIRMED",
                ":rid": refund_id,
                ":now": now_iso(),
            },
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
            log("refund_skipped", orderId=order_id, reason="payment not captured or order already confirmed")
            return {"refunded": False, "refundId": None, "reason": "Payment not captured or order already confirmed"}
        raise

    log("payment_refunded", orderId=order_id, refundId=refund_id)
    return {"refunded": True, "refundId": refund_id, "reason": "Captured payment refunded"}
