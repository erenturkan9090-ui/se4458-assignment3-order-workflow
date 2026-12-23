"""Simulated payment. orderId is used as idempotency key so a retry never charges twice.
TEMPORARY_FAILURE fails the first 2 attempts, then succeeds (test T6)."""

import uuid

from botocore.exceptions import ClientError

from orderlib.db import log, now_iso, orders_table, to_decimal
from orderlib.errors import OrderStateError, PermanentPaymentError, TemporaryPaymentError

TEMPORARY_FAILURES_BEFORE_SUCCESS = 2


def lambda_handler(event, context):
    order_id = event["orderId"]
    amount = to_decimal(event["amount"])
    simulation = event.get("simulation", "NONE")
    table = orders_table()

    # 1. Count the attempt. Only orders still PROCESSING may be charged.
    try:
        record = table.update_item(
            Key={"orderId": order_id},
            UpdateExpression="SET paymentAttempts = if_not_exists(paymentAttempts, :zero) + :one, "
            "lastPaymentAttemptAt = :now",
            ConditionExpression="#s = :processing",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":zero": 0, ":one": 1, ":now": now_iso(), ":processing": "PROCESSING"},
            ReturnValues="ALL_NEW",
        )["Attributes"]
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
            raise OrderStateError(f"Order {order_id} is not in PROCESSING state; payment refused") from exc
        raise

    attempt = int(record["paymentAttempts"])

    # 2. Idempotent replay: already charged -> return the same transaction.
    if record.get("paymentStatus") == "CAPTURED":
        log("payment_replayed", orderId=order_id, transactionId=record["transactionId"], attempt=attempt)
        return {
            "status": "CAPTURED",
            "transactionId": record["transactionId"],
            "amount": float(record["paidAmount"]),
            "attempt": attempt,
            "idempotentReplay": True,
        }

    # 3. Simulated provider behaviour.
    if simulation == "PERMANENT_FAILURE":
        _set_payment_status(order_id, "DECLINED", "Card declined by issuer (simulated)")
        log("payment_declined", orderId=order_id, attempt=attempt)
        raise PermanentPaymentError("Card declined by issuer (simulated)")

    if simulation == "TEMPORARY_FAILURE_ALWAYS" or (
        simulation == "TEMPORARY_FAILURE" and attempt <= TEMPORARY_FAILURES_BEFORE_SUCCESS
    ):
        _set_payment_status(order_id, "TEMPORARY_FAILURE", f"Provider timeout on attempt {attempt} (simulated)")
        log("payment_temporary_failure", orderId=order_id, attempt=attempt)
        raise TemporaryPaymentError(f"Payment provider unavailable on attempt {attempt} (simulated)")

    # 4. Success. The condition stops a second concurrent attempt from capturing twice.
    transaction_id = f"TXN-{uuid.uuid4().hex[:12].upper()}"
    try:
        table.update_item(
            Key={"orderId": order_id},
            UpdateExpression="SET paymentStatus = :captured, transactionId = :txn, paidAmount = :amount, "
            "paymentMethod = :method, paidAt = :now REMOVE paymentError",
            ConditionExpression="attribute_not_exists(paymentStatus) OR paymentStatus <> :captured",
            ExpressionAttributeValues={
                ":captured": "CAPTURED",
                ":txn": transaction_id,
                ":amount": amount,
                ":method": event.get("paymentMethod", "UNKNOWN"),
                ":now": now_iso(),
            },
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
            existing = table.get_item(Key={"orderId": order_id}, ConsistentRead=True)["Item"]
            return {
                "status": "CAPTURED",
                "transactionId": existing["transactionId"],
                "amount": float(existing["paidAmount"]),
                "attempt": attempt,
                "idempotentReplay": True,
            }
        raise

    log("payment_captured", orderId=order_id, transactionId=transaction_id, amount=amount, attempt=attempt)
    return {
        "status": "CAPTURED",
        "transactionId": transaction_id,
        "amount": float(amount),
        "attempt": attempt,
        "idempotentReplay": False,
    }


def _set_payment_status(order_id, status, message):
    orders_table().update_item(
        Key={"orderId": order_id},
        UpdateExpression="SET paymentStatus = :s, paymentError = :m",
        ConditionExpression="attribute_not_exists(paymentStatus) OR paymentStatus <> :captured",
        ExpressionAttributeValues={":s": status, ":m": message, ":captured": "CAPTURED"},
    )
