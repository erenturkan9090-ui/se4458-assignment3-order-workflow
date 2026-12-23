"""Checks the order structure (fields, types, quantities). No database access here."""

import re

ID_PATTERN = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")
PAYMENT_METHODS = {"CREDIT_CARD", "DEBIT_CARD", "PAYPAL"}
DELIVERY_TYPES = {"STANDARD", "EXPRESS"}
PAYMENT_SIMULATIONS = {"NONE", "TEMPORARY_FAILURE", "TEMPORARY_FAILURE_ALWAYS", "PERMANENT_FAILURE"}
NOTIFICATION_SIMULATIONS = {"NONE", "FAILURE"}
MAX_ITEMS = 50
MAX_QUANTITY = 1000


def _valid_id(value) -> bool:
    return isinstance(value, str) and bool(ID_PATTERN.match(value))


def validate(order):
    """Return (errors, normalized_order). normalized_order is None when invalid."""
    errors = []

    if not isinstance(order, dict):
        return ["Order must be a JSON object"], None

    if not _valid_id(order.get("orderId")):
        errors.append("orderId is missing or invalid")
    if not _valid_id(order.get("customerId")):
        errors.append("customerId is missing or invalid")

    items = order.get("items")
    merged = {}
    if not isinstance(items, list) or not items:
        errors.append("items must be a non-empty list")
    elif len(items) > MAX_ITEMS:
        errors.append(f"an order may contain at most {MAX_ITEMS} items")
    else:
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                errors.append(f"items[{index}] must be an object")
                continue
            product_id = item.get("productId")
            quantity = item.get("quantity")
            if not _valid_id(product_id):
                errors.append(f"items[{index}].productId is missing or invalid")
                continue
            # bool is a subclass of int in Python, so exclude it explicitly
            if not isinstance(quantity, int) or isinstance(quantity, bool):
                errors.append(f"items[{index}].quantity must be an integer")
                continue
            if quantity < 1 or quantity > MAX_QUANTITY:
                errors.append(f"items[{index}].quantity must be between 1 and {MAX_QUANTITY}")
                continue
            merged[product_id] = merged.get(product_id, 0) + quantity
        for product_id, quantity in merged.items():
            if quantity > MAX_QUANTITY:
                errors.append(f"total quantity for {product_id} exceeds {MAX_QUANTITY}")

    payment_method = order.get("paymentMethod")
    if payment_method not in PAYMENT_METHODS:
        errors.append(f"paymentMethod must be one of {sorted(PAYMENT_METHODS)}")

    delivery_type = order.get("deliveryType", "STANDARD")
    if delivery_type not in DELIVERY_TYPES:
        errors.append(f"deliveryType must be one of {sorted(DELIVERY_TYPES)}")

    simulation = order.get("simulation") or {}
    if not isinstance(simulation, dict):
        errors.append("simulation must be an object")
        simulation = {}
    payment_sim = simulation.get("payment", "NONE")
    notification_sim = simulation.get("notification", "NONE")
    if payment_sim not in PAYMENT_SIMULATIONS:
        errors.append(f"simulation.payment must be one of {sorted(PAYMENT_SIMULATIONS)}")
    if notification_sim not in NOTIFICATION_SIMULATIONS:
        errors.append(f"simulation.notification must be one of {sorted(NOTIFICATION_SIMULATIONS)}")

    if errors:
        return errors, None

    normalized = {
        "orderId": order["orderId"],
        "customerId": order["customerId"],
        "items": [{"productId": p, "quantity": q} for p, q in merged.items()],
        "paymentMethod": payment_method,
        "deliveryType": delivery_type,
        # Always present so later states can reference it without JSONPath errors.
        "simulation": {"payment": payment_sim, "notification": notification_sim},
    }
    return [], normalized
