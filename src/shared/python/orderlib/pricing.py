"""Pricing rules: 10% discount if subtotal > 500, +15 for EXPRESS delivery.
Discount is applied to items only, not to the delivery charge."""

from decimal import ROUND_HALF_UP, Decimal

DISCOUNT_THRESHOLD = Decimal("500.00")
DISCOUNT_RATE = Decimal("0.10")
DELIVERY_CHARGES = {"STANDARD": Decimal("0.00"), "EXPRESS": Decimal("15.00")}
CENT = Decimal("0.01")


def money(value) -> Decimal:
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)


def calculate(lines, delivery_type):
    """Price an order.

    lines: iterable of dicts with productId, name, quantity, unitPrice.
    Returns a dict of Decimals (callers convert for JSON or DynamoDB).
    """
    priced_lines = []
    subtotal = Decimal("0.00")
    for line in lines:
        unit_price = money(line["unitPrice"])
        quantity = int(line["quantity"])
        line_total = money(unit_price * quantity)
        subtotal += line_total
        priced_lines.append(
            {
                "productId": line["productId"],
                "name": line.get("name", line["productId"]),
                "quantity": quantity,
                "unitPrice": unit_price,
                "lineTotal": line_total,
            }
        )

    subtotal = money(subtotal)
    discount_rate = DISCOUNT_RATE if subtotal > DISCOUNT_THRESHOLD else Decimal("0")
    discount = money(subtotal * discount_rate)
    delivery_charge = DELIVERY_CHARGES[delivery_type]
    total = money(subtotal - discount + delivery_charge)

    return {
        "lines": priced_lines,
        "subtotal": subtotal,
        "discountRate": discount_rate,
        "discount": discount,
        "deliveryCharge": delivery_charge,
        "totalAmount": total,
        "currency": "USD",
    }
