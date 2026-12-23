"""Validates the order and returns a normalized copy."""

from orderlib.db import log
from orderlib.validation import validate


def lambda_handler(event, context):
    if event.get("parseError"):
        errors, normalized = [event["parseError"]], None
    else:
        errors, normalized = validate(event.get("order"))

    raw = event.get("order") if isinstance(event.get("order"), dict) else {}
    log("order_validated", orderId=raw.get("orderId"), valid=not errors, errors=errors)
    return {"valid": not errors, "errors": errors, "order": normalized}
