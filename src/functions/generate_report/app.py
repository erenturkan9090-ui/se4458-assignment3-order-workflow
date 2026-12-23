"""Builds the order summary report (period TODAY or PREVIOUS_DAY, UTC) from the Orders table."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from boto3.dynamodb.conditions import Key

from orderlib.db import log, orders_table, to_plain
from orderlib.pricing import money

INDEX_NAME = "ByProcessingDate"


def _parse_time(value):
    if not value:
        return datetime.now(timezone.utc)
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _window(period, generated_at):
    midnight = generated_at.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "PREVIOUS_DAY":
        start = midnight - timedelta(days=1)
        end = midnight - timedelta(milliseconds=1)
    elif period == "TODAY":
        start, end = midnight, generated_at
    else:
        raise ValueError(f"Unsupported period {period!r}; use TODAY or PREVIOUS_DAY")
    return start, end


def _query_orders(day, start_iso, end_iso):
    table = orders_table()
    kwargs = {
        "IndexName": INDEX_NAME,
        "KeyConditionExpression": Key("processingDate").eq(day) & Key("processedAt").between(start_iso, end_iso),
    }
    while True:
        page = table.query(**kwargs)
        yield from page["Items"]
        if "LastEvaluatedKey" not in page:
            return
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def lambda_handler(event, context):
    period = event.get("period", "TODAY")
    generated_at = _parse_time(event.get("generatedAt"))
    start, end = _window(period, generated_at)
    start_iso, end_iso = _iso(start), _iso(end)

    counts = {"CONFIRMED": 0, "REJECTED": 0, "FAILED": 0}
    reasons = {}
    revenue = Decimal("0")
    for order in _query_orders(start.strftime("%Y-%m-%d"), start_iso, end_iso):
        status = order.get("status")
        if status not in counts:
            continue
        counts[status] += 1
        if status == "CONFIRMED":
            revenue += Decimal(str(order.get("totalAmount", 0)))
        else:
            reason = order.get("rejectionReason", "UNKNOWN")
            reasons[reason] = reasons.get(reason, 0) + 1

    total = sum(counts.values())
    report = {
        "reportType": "ORDER_PROCESSING_SUMMARY",
        "reportPeriod": {"type": period, "start": start_iso, "end": end_iso, "timezone": "UTC"},
        "totalProcessedOrders": total,
        "successfulOrders": counts["CONFIRMED"],
        "rejectedOrders": counts["REJECTED"],
        "failedOrders": counts["FAILED"],
        "rejectionReasons": reasons,
        "totalRevenue": money(revenue),
        "currency": "USD",
        "generatedAt": _iso(generated_at),
    }
    key = f"reports/{generated_at:%Y/%m/%d}/orders-summary-{generated_at:%Y%m%dT%H%M%SZ}.json"

    log("report_generated", reportKey=key, **{k: v for k, v in report.items() if k != "reportPeriod"})
    return {"report": to_plain(report), "reportKey": key}
