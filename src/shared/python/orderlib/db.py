"""DynamoDB helpers shared by the Lambda functions."""

import json
import logging
import os
from datetime import datetime, timezone
from decimal import Decimal

import boto3

logger = logging.getLogger()
logger.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

_dynamodb = None


def dynamodb():
    global _dynamodb
    if _dynamodb is None:
        _dynamodb = boto3.resource("dynamodb")
    return _dynamodb


def orders_table():
    return dynamodb().Table(os.environ["ORDERS_TABLE"])


def products_table():
    return dynamodb().Table(os.environ["PRODUCTS_TABLE"])


def customers_table():
    return dynamodb().Table(os.environ["CUSTOMERS_TABLE"])


def now_iso() -> str:
    """Current UTC time, e.g. 2026-12-20T14:03:11.123Z (sorts lexicographically)."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def to_plain(value):
    """Convert DynamoDB Decimals into JSON-friendly ints/floats (recursively)."""
    if isinstance(value, list):
        return [to_plain(v) for v in value]
    if isinstance(value, dict):
        return {k: to_plain(v) for k, v in value.items()}
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    return value


def to_decimal(value) -> Decimal:
    """Convert a JSON number into a Decimal without float noise."""
    return Decimal(str(value))


def log(event: str, **fields):
    """Structured (JSON) log line, easy to search in CloudWatch Logs Insights."""
    logger.info(json.dumps({"event": event, **to_plain(fields)}, default=str))
