"""Reads the uploaded order file from S3. Invalid JSON is returned as parseError, not raised."""

import json
from urllib.parse import unquote_plus

import boto3
from botocore.exceptions import ClientError

from orderlib.db import log

MAX_ORDER_BYTES = 200 * 1024  # stays below the 256 KB Step Functions payload limit

s3 = boto3.client("s3")


def _get_object(bucket, key):
    try:
        return s3.get_object(Bucket=bucket, Key=key), key
    except ClientError as exc:
        # S3 event keys can arrive URL-encoded (spaces as '+'); try the decoded key once.
        decoded = unquote_plus(key)
        if exc.response["Error"]["Code"] in ("NoSuchKey", "404") and decoded != key:
            return s3.get_object(Bucket=bucket, Key=decoded), decoded
        raise


def lambda_handler(event, context):
    bucket, key = event["bucket"], event["key"]
    obj, key = _get_object(bucket, key)
    size = obj["ContentLength"]
    source = {"bucket": bucket, "key": key, "size": size}

    if size > MAX_ORDER_BYTES:
        log("order_file_too_large", **source)
        return {"source": source, "order": None, "parseError": f"Order file exceeds {MAX_ORDER_BYTES} bytes"}

    body = obj["Body"].read()
    try:
        order = json.loads(body.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        log("order_parse_failed", error=str(exc), **source)
        return {"source": source, "order": None, "parseError": f"File is not valid JSON: {exc}"}

    log("order_loaded", orderId=order.get("orderId") if isinstance(order, dict) else None, **source)
    return {"source": source, "order": order, "parseError": None}
