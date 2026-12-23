"""Local tests with moto (mocked DynamoDB/S3). Run: pip install -r requirements-dev.txt; pytest tests"""

import importlib.util
import json
import os
import sys
from decimal import Decimal
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src/shared/python"))

os.environ.update(
    AWS_DEFAULT_REGION="eu-central-1", AWS_ACCESS_KEY_ID="x", AWS_SECRET_ACCESS_KEY="x",
    ORDERS_TABLE="Orders", PRODUCTS_TABLE="Products", CUSTOMERS_TABLE="Customers",
)


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / f"src/functions/{name}/app.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return lambda event: mod.lambda_handler(event, None)


@pytest.fixture
def aws():
    with mock_aws():
        import orderlib.db as db
        db._dynamodb = None
        ddb = boto3.resource("dynamodb")
        ddb.create_table(TableName="Customers", KeySchema=[{"AttributeName": "customerId", "KeyType": "HASH"}],
                         AttributeDefinitions=[{"AttributeName": "customerId", "AttributeType": "S"}], BillingMode="PAY_PER_REQUEST")
        ddb.create_table(TableName="Products", KeySchema=[{"AttributeName": "productId", "KeyType": "HASH"}],
                         AttributeDefinitions=[{"AttributeName": "productId", "AttributeType": "S"}], BillingMode="PAY_PER_REQUEST")
        ddb.create_table(
            TableName="Orders", KeySchema=[{"AttributeName": "orderId", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": a, "AttributeType": "S"} for a in ("orderId", "processingDate", "processedAt")],
            GlobalSecondaryIndexes=[{"IndexName": "ByProcessingDate", "KeySchema": [
                {"AttributeName": "processingDate", "KeyType": "HASH"}, {"AttributeName": "processedAt", "KeyType": "RANGE"}],
                "Projection": {"ProjectionType": "ALL"}}],
            BillingMode="PAY_PER_REQUEST")
        data = json.loads((ROOT / "db/seed-data.json").read_text())
        for c in data["customers"]:
            ddb.Table("Customers").put_item(Item=c)
        for p in data["products"]:
            ddb.Table("Products").put_item(Item={**p, "unitPrice": Decimal(p["unitPrice"])})
        s3 = boto3.client("s3")
        s3.create_bucket(Bucket="orders", CreateBucketConfiguration={"LocationConstraint": "eu-central-1"})
        yield ddb, s3


def sample(name):
    return json.loads((ROOT / "samples/orders" / name).read_text())


def claim(ddb, order, arn="exec-1"):
    ddb.Table("Orders").put_item(Item={"orderId": order["orderId"], "customerId": order["customerId"], "status": "PROCESSING",
                                       "paymentAttempts": 0, "executionArn": arn, "sourceKey": "k"},
                                 ConditionExpression="attribute_not_exists(orderId)")


def happy_path(ddb, name, arn="exec-1"):
    v = load("validate_order")({"order": sample(name), "parseError": None})
    assert v["valid"], v
    order = v["order"]
    claim(ddb, order, arn)
    cust = load("check_customer")({"customerId": order["customerId"]})
    items = [load("check_item_availability")(i) for i in order["items"]]
    pricing = load("calculate_total")({"order": order, "items": items})
    return order, cust, items, pricing


def test_load_order_and_malformed(aws):
    ddb, s3 = aws
    s3.put_object(Bucket="orders", Key="incoming/t01.json", Body=(ROOT / "samples/orders/t01-valid-order.json").read_bytes())
    s3.put_object(Bucket="orders", Key="incoming/bad.json", Body=(ROOT / "samples/orders/t02b-malformed.json").read_bytes())
    ok = load("load_order")({"bucket": "orders", "key": "incoming/t01.json"})
    assert ok["order"]["orderId"] == "ORD-1001" and ok["parseError"] is None
    bad = load("load_order")({"bucket": "orders", "key": "incoming/bad.json"})
    assert bad["order"] is None and bad["parseError"]
    v = load("validate_order")(bad)
    assert v["valid"] is False


def test_t1_t9_t10_full_success(aws):
    ddb, _ = aws
    order, cust, items, pricing = happy_path(ddb, "t01-valid-order.json")
    assert cust["eligible"] and all(i["available"] for i in items)
    assert pricing["subtotal"] == 130 and pricing["deliveryCharge"] == 15 and pricing["totalAmount"] == 145
    pay = load("process_payment")({"orderId": order["orderId"], "amount": pricing["totalAmount"], "paymentMethod": "CREDIT_CARD", "simulation": "NONE"})
    assert pay["status"] == "CAPTURED"
    fin = load("finalize_order")({"orderId": order["orderId"], "customerId": order["customerId"], "deliveryType": order["deliveryType"],
                                  "paymentMethod": order["paymentMethod"], "pricing": pricing, "payment": pay})
    assert fin["status"] == "CONFIRMED"
    p = ddb.Table("Products")
    assert p.get_item(Key={"productId": "P100"})["Item"]["availableQuantity"] == 98
    assert p.get_item(Key={"productId": "P200"})["Item"]["availableQuantity"] == 49
    # retry of finalize must not deduct again
    again = load("finalize_order")({"orderId": order["orderId"], "customerId": order["customerId"], "deliveryType": order["deliveryType"],
                                    "paymentMethod": order["paymentMethod"], "pricing": pricing, "payment": pay})
    assert again["idempotentReplay"] is True
    assert p.get_item(Key={"productId": "P100"})["Item"]["availableQuantity"] == 98
    # payment retry returns same transaction (no double charge) - order is CONFIRMED now so it's refused
    load("notify_customer")({"orderId": order["orderId"], "customerId": order["customerId"], "totalAmount": 145, "simulation": "NONE"})
    rec = ddb.Table("Orders").get_item(Key={"orderId": "ORD-1001"})["Item"]
    assert rec["status"] == "CONFIRMED" and rec["totalAmount"] == Decimal("145") and rec["notificationStatus"] == "SENT"
    assert rec["items"][0]["unitPrice"] == Decimal("25")
    # T10 price change does not touch stored order
    p.update_item(Key={"productId": "P100"}, UpdateExpression="SET unitPrice = :p", ExpressionAttributeValues={":p": Decimal("30")})
    rec = ddb.Table("Orders").get_item(Key={"orderId": "ORD-1001"})["Item"]
    assert rec["totalAmount"] == Decimal("145")


def test_t5_discount(aws):
    ddb, _ = aws
    _, _, _, pricing = happy_path(ddb, "t05-multiple-products.json")
    assert pricing["subtotal"] == 580 and pricing["discount"] == 58 and pricing["totalAmount"] == 522


def test_t6_temporary_then_success(aws):
    ddb, _ = aws
    order, _, _, pricing = happy_path(ddb, "t06-temporary-payment-failure.json")
    pay = load("process_payment")
    from orderlib.errors import TemporaryPaymentError
    ev = {"orderId": order["orderId"], "amount": pricing["totalAmount"], "paymentMethod": "CREDIT_CARD", "simulation": order["simulation"]["payment"]}
    for _ in range(2):
        with pytest.raises(TemporaryPaymentError):
            pay(ev)
    r = pay(ev)
    assert r["status"] == "CAPTURED" and r["attempt"] == 3
    r2 = pay(ev)  # lambda retried after success -> same transaction
    assert r2["idempotentReplay"] and r2["transactionId"] == r["transactionId"]


def test_t7_permanent(aws):
    ddb, _ = aws
    order, _, _, pricing = happy_path(ddb, "t07-permanent-payment-failure.json")
    from orderlib.errors import PermanentPaymentError
    with pytest.raises(PermanentPaymentError):
        load("process_payment")({"orderId": order["orderId"], "amount": pricing["totalAmount"], "paymentMethod": "CREDIT_CARD", "simulation": "PERMANENT_FAILURE"})
    state = {"source": {"key": "incoming/t07.json"}, "order": order, "rejection": {"reason": "PAYMENT_DECLINED"},
             "error": {"Error": "PermanentPaymentError", "Cause": "declined"}}
    r = load("record_rejection")({"state": state, "executionArn": "exec-1"})
    assert r["recorded"] and r["status"] == "REJECTED"
    rec = ddb.Table("Orders").get_item(Key={"orderId": order["orderId"]})["Item"]
    assert rec["status"] == "REJECTED" and rec["paymentStatus"] == "DECLINED" and rec["processingDate"]


def test_t3_t4_checks(aws):
    v = load("validate_order")({"order": sample("t03-insufficient-stock.json"), "parseError": None})
    i = load("check_item_availability")(v["order"]["items"][0])
    assert i["available"] is False and i["found"] is True
    c = load("check_customer")({"customerId": "CUST-103"})
    assert c["exists"] and c["eligible"] is False
    u = load("check_item_availability")({"productId": "P999", "quantity": 1})
    assert u["found"] is False


def test_t2_invalid_record(aws):
    ddb, _ = aws
    v = load("validate_order")({"order": sample("t02-invalid-order.json"), "parseError": None})
    assert not v["valid"] and len(v["errors"]) >= 3
    state = {"source": {"key": "incoming/t02.json"}, "order": sample("t02-invalid-order.json"), "validation": v,
             "rejection": {"reason": "INVALID_ORDER"}}
    r = load("record_rejection")({"state": state, "executionArn": "exec-2"})
    assert r["recorded"] and r["orderId"] == "ORD-1002"
    # malformed -> UNKNOWN key
    state2 = {"source": {"key": "incoming/bad.json"}, "order": None, "validation": {"errors": ["bad json"]}, "rejection": {"reason": "INVALID_ORDER"}}
    r2 = load("record_rejection")({"state": state2, "executionArn": "exec-3"})
    assert r2["orderId"] == "UNKNOWN#incoming/bad.json" and r2["recorded"]


def test_record_does_not_touch_other_execution(aws):
    ddb, _ = aws
    order, *_ = happy_path(ddb, "t01-valid-order.json", arn="exec-original")
    state = {"source": {"key": "x"}, "order": order, "rejection": {"reason": "SYSTEM_ERROR"}}
    r = load("record_rejection")({"state": state, "executionArn": "exec-other"})
    assert r["recorded"] is False
    assert ddb.Table("Orders").get_item(Key={"orderId": "ORD-1001"})["Item"]["status"] == "PROCESSING"


def test_last_unit_race_and_refund(aws):
    ddb, _ = aws
    from orderlib.errors import InsufficientStockError
    results = []
    for name, arn in (("x2-last-unit-a.json", "a"), ("x2-last-unit-b.json", "b")):
        results.append(happy_path(ddb, name, arn))  # both pass the availability check
    outcomes = []
    for order, _, items, pricing in results:
        assert items[0]["available"]
        pay = load("process_payment")({"orderId": order["orderId"], "amount": pricing["totalAmount"], "paymentMethod": "CREDIT_CARD", "simulation": "NONE"})
        ev = {"orderId": order["orderId"], "customerId": order["customerId"], "deliveryType": "STANDARD",
              "paymentMethod": "CREDIT_CARD", "pricing": pricing, "payment": pay}
        try:
            load("finalize_order")(ev)
            outcomes.append("CONFIRMED")
        except InsufficientStockError:
            outcomes.append("CONFLICT")
            r = load("refund_payment")({"orderId": order["orderId"]})
            assert r["refunded"]
            assert load("refund_payment")({"orderId": order["orderId"]})["refunded"] is False
    assert outcomes == ["CONFIRMED", "CONFLICT"]
    assert ddb.Table("Products").get_item(Key={"productId": "P500"})["Item"]["availableQuantity"] == 0


def test_notification_failure(aws):
    from orderlib.errors import NotificationError
    with pytest.raises(NotificationError):
        load("notify_customer")({"orderId": "ORD-1011", "customerId": "CUST-102", "totalAmount": 25, "simulation": "FAILURE"})


def test_report(aws):
    ddb, _ = aws
    t = ddb.Table("Orders")
    t.put_item(Item={"orderId": "A", "status": "CONFIRMED", "totalAmount": Decimal("145"), "processingDate": "2026-12-20", "processedAt": "2026-12-20T10:00:00.000Z"})
    t.put_item(Item={"orderId": "B", "status": "REJECTED", "rejectionReason": "CUSTOMER_BLOCKED", "totalAmount": Decimal("0"), "processingDate": "2026-12-20", "processedAt": "2026-12-20T11:00:00.000Z"})
    t.put_item(Item={"orderId": "C", "status": "PROCESSING"})
    t.put_item(Item={"orderId": "D", "status": "CONFIRMED", "totalAmount": Decimal("10"), "processingDate": "2026-12-19", "processedAt": "2026-12-19T11:00:00.000Z"})
    r = load("generate_report")({"period": "TODAY", "generatedAt": "2026-12-20T12:00:00.000Z"})["report"]
    assert r["totalProcessedOrders"] == 2 and r["successfulOrders"] == 1 and r["rejectedOrders"] == 1 and r["totalRevenue"] == 145
    r = load("generate_report")({"period": "PREVIOUS_DAY", "generatedAt": "2026-12-20T00:05:00.000Z"})["report"]
    assert r["totalProcessedOrders"] == 1 and r["totalRevenue"] == 10
    r = load("generate_report")({"period": "TODAY", "generatedAt": "2026-12-21T00:05:00.000Z"})["report"]
    assert r["totalProcessedOrders"] == 0


def test_asl_structure():
    for f in ("order-processing.asl.json", "reporting.asl.json"):
        asl = json.loads((ROOT / "statemachines" / f).read_text())

        def check(machine):
            names = set(machine["States"])
            assert machine["StartAt"] in names
            reached = set()
            for name, st in machine["States"].items():
                targets = [st.get("Next"), st.get("Default")]
                targets += [c["Next"] for c in st.get("Choices", [])]
                targets += [c["Next"] for c in st.get("Catch", [])]
                for t in filter(None, targets):
                    assert t in names, (f, name, t)
                    reached.add(t)
                if st["Type"] not in ("Choice", "Succeed", "Fail") and "Next" not in st:
                    assert st.get("End"), (f, name)
                for b in st.get("Branches", []):
                    check(b)
                if "ItemProcessor" in st:
                    check(st["ItemProcessor"])
            unreachable = names - reached - {machine["StartAt"]}
            assert not unreachable, (f, unreachable)

        check(asl)
