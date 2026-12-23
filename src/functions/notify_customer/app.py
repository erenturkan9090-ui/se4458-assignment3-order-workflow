"""Simulated e-mail to the customer after the order is confirmed."""

from orderlib.db import customers_table, log, now_iso, orders_table
from orderlib.errors import NotificationError


def lambda_handler(event, context):
    order_id = event["orderId"]
    customer = customers_table().get_item(Key={"customerId": event["customerId"]}).get("Item", {})
    recipient = customer.get("email", f"{event['customerId']}@example.com")

    if event.get("simulation") == "FAILURE":
        log("notification_failed", orderId=order_id, recipient=recipient)
        raise NotificationError(f"Mail server rejected message to {recipient} (simulated)")

    message = (
        f"Dear {customer.get('name', 'customer')}, your order {order_id} is confirmed. "
        f"Total charged: ${event['totalAmount']:.2f}."
    )
    # A real system would call Amazon SES/SNS here; the assignment allows simulation.
    log("notification_sent", orderId=order_id, recipient=recipient, message=message)

    orders_table().update_item(
        Key={"orderId": order_id},
        UpdateExpression="SET notificationStatus = :sent, notifiedAt = :now",
        ExpressionAttributeValues={":sent": "SENT", ":now": now_iso()},
    )
    return {"notificationStatus": "SENT", "channel": "EMAIL", "recipient": recipient}
