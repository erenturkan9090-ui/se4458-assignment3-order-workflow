"""Runs all test scenarios against the deployed stack and writes docs/test-results.md.

python scripts/run_scenarios.py --stack se4458-orders --reset

--reset reloads the seed data and deletes old orders first (recommended).
--skip-report skips T11 (waiting for the scheduler can take up to 5 minutes).
"""

import json
import sys
import time
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from stack import Stack, base_parser

ROOT = Path(__file__).resolve().parent.parent
ORDERS = ROOT / "samples" / "orders"
sys.path.insert(0, str(ROOT / "db"))
from seed import seed  # noqa: E402

FINAL = ("CONFIRMED", "REJECTED", "FAILED")


class Runner:
    def __init__(self, stack):
        self.stack = stack
        self.rows = []

    # ---- helpers
    def upload(self, *names):
        for name in names:
            self.stack.s3.upload_file(str(ORDERS / name), self.stack.orders_bucket, f"incoming/{name}")
        print("  uploaded", ", ".join(names))

    def order(self, order_id):
        return self.stack.orders.get_item(Key={"orderId": order_id}, ConsistentRead=True).get("Item")

    def wait(self, order_id, timeout=120, until=None):
        until = until or (lambda o: o.get("status") in FINAL)
        end = time.time() + timeout
        while time.time() < end:
            item = self.order(order_id)
            if item and until(item):
                return item
            time.sleep(2)
        return self.order(order_id)

    def stock(self, product_id):
        return int(self.stack.products.get_item(Key={"productId": product_id}, ConsistentRead=True)["Item"]["availableQuantity"])

    def add(self, test_id, scenario, expected, actual, passed, order=None):
        link = ""
        if order and order.get("executionArn"):
            link = f"[execution]({self.stack.execution_url(order['executionArn'])})"
        self.rows.append((test_id, scenario, expected, actual, "PASS" if passed else "FAIL", link))
        print(f"{test_id}: {'PASS' if passed else 'FAIL'} - {actual}")

    @staticmethod
    def describe(o):
        if o is None:
            return "no record found"
        text = f"status={o.get('status')}"
        if o.get("rejectionReason"):
            text += f", reason={o['rejectionReason']}"
        if o.get("status") == "CONFIRMED":
            text += f", total={o.get('totalAmount')}"
        return text

    # ---- scenarios
    def run(self, skip_report):
        start = datetime.now(timezone.utc)

        self.upload("t01-valid-order.json")
        o = self.wait("ORD-1001")
        self.add("T1", "Valid order", "CONFIRMED, total 145.00", self.describe(o),
                 o and o["status"] == "CONFIRMED" and o["totalAmount"] == Decimal("145"), o)

        self.upload("t02-invalid-order.json", "t02b-malformed.json")
        o = self.wait("ORD-1002")
        o2 = self.wait("UNKNOWN#incoming/t02b-malformed.json")
        ok = o and o.get("rejectionReason") == "INVALID_ORDER" and o2 and o2.get("rejectionReason") == "INVALID_ORDER"
        self.add("T2", "Invalid order (missing fields / broken JSON)", "REJECTED, INVALID_ORDER",
                 f"{self.describe(o)}; broken JSON: {self.describe(o2)}", ok, o)

        self.upload("t03-insufficient-stock.json")
        o = self.wait("ORD-1003")
        self.add("T3", "Insufficient stock (P400 x5, stock 3)", "REJECTED, INSUFFICIENT_STOCK", self.describe(o),
                 o and o.get("rejectionReason") == "INSUFFICIENT_STOCK", o)

        self.upload("t04-blocked-customer.json")
        o = self.wait("ORD-1004")
        self.add("T4", "Blocked customer (CUST-103)", "REJECTED, CUSTOMER_BLOCKED", self.describe(o),
                 o and o.get("rejectionReason") == "CUSTOMER_BLOCKED", o)

        self.upload("t05-multiple-products.json")
        o = self.wait("ORD-1005")
        ok = o and o["status"] == "CONFIRMED" and len(o.get("items", [])) == 3 and o["totalAmount"] == Decimal("522")
        self.add("T5", "3 products, subtotal 580 (>500)", "CONFIRMED, 3 items, discount 58, total 522.00",
                 f"{self.describe(o)}, items={len(o.get('items', [])) if o else 0}, discount={o.get('discount') if o else None}", ok, o)

        self.upload("t06-temporary-payment-failure.json")
        o = self.wait("ORD-1006")
        ok = o and o["status"] == "CONFIRMED" and int(o.get("paymentAttempts", 0)) == 3
        self.add("T6", "Temporary payment failure", "2 failed attempts, retried, CONFIRMED",
                 f"{self.describe(o)}, paymentAttempts={o.get('paymentAttempts') if o else None}", ok, o)

        self.upload("t07-permanent-payment-failure.json")
        o = self.wait("ORD-1007")
        ok = o and o.get("rejectionReason") == "PAYMENT_DECLINED" and int(o.get("paymentAttempts", 0)) == 1
        self.add("T7", "Permanent payment failure", "no retry, REJECTED, PAYMENT_DECLINED",
                 f"{self.describe(o)}, paymentAttempts={o.get('paymentAttempts') if o else None}", ok, o)

        before = (self.stock("P100"), self.stock("P200"), int(self.order("ORD-1001")["paymentAttempts"]))
        self.upload("t08-duplicate-order.json")
        o = self.wait("ORD-1001", until=lambda x: int(x.get("duplicateSubmissions", 0)) >= 1)
        after = (self.stock("P100"), self.stock("P200"), int(o["paymentAttempts"]))
        ok = int(o.get("duplicateSubmissions", 0)) >= 1 and before == after
        self.add("T8", "Same ORD-1001 uploaded again", "ignored, stock and payment unchanged",
                 f"duplicateSubmissions={o.get('duplicateSubmissions')}, P100/P200 stock and paymentAttempts before={before} after={after}", ok, o)

        p300 = self.stock("P300")
        self.upload("t09-inventory-update.json")
        o = self.wait("ORD-1009")
        now = self.stock("P300")
        self.add("T9", "Inventory update (P300 x2)", f"CONFIRMED, P300 stock {p300} -> {p300 - 2}",
                 f"{self.describe(o)}, P300 stock {p300} -> {now}", o and o["status"] == "CONFIRMED" and now == p300 - 2, o)

        self.stack.products.update_item(Key={"productId": "P100"}, UpdateExpression="SET unitPrice = :p",
                                        ExpressionAttributeValues={":p": Decimal("30.00")})
        old = self.order("ORD-1001")
        self.upload("t10-order-after-price-change.json")
        new = self.wait("ORD-1010")
        old_price = next(i["unitPrice"] for i in old["items"] if i["productId"] == "P100")
        ok = old["totalAmount"] == Decimal("145") and old_price == Decimal("25") and new and new["totalAmount"] == Decimal("60")
        self.add("T10", "P100 price 25 -> 30 after ORD-1001", "ORD-1001 stays 145.00, new order uses 30.00",
                 f"ORD-1001 total={old['totalAmount']} (P100 at {old_price}); ORD-1010 total={new.get('totalAmount') if new else None}", ok, old)

        self.upload("x1-notification-failure.json")
        o = self.wait("ORD-1011", until=lambda x: x.get("notificationStatus") in ("SENT", "FAILED"))
        ok = o and o["status"] == "CONFIRMED" and o.get("notificationStatus") == "FAILED" and int(o["paymentAttempts"]) == 1
        self.add("X1", "Notification failure", "CONFIRMED, notification FAILED, paid once",
                 f"{self.describe(o)}, notification={o.get('notificationStatus') if o else None}, paymentAttempts={o.get('paymentAttempts') if o else None}", ok, o)

        self.upload("x2-last-unit-a.json", "x2-last-unit-b.json")
        a, b = self.wait("ORD-1012"), self.wait("ORD-1013")
        statuses = sorted([a["status"], b["status"]]) if a and b else []
        self.add("X2", "Two orders for the last P500 at the same time", "one CONFIRMED, one REJECTED, stock 0",
                 f"ORD-1012: {self.describe(a)}; ORD-1013: {self.describe(b)}; P500 stock={self.stock('P500')}",
                 statuses == ["CONFIRMED", "REJECTED"] and self.stock("P500") == 0, a)

        self.upload("x3-payment-retries-exhausted.json")
        o = self.wait("ORD-1014")
        self.add("X3", "Payment provider down on every attempt", "4 attempts, REJECTED, PAYMENT_UNAVAILABLE",
                 f"{self.describe(o)}, paymentAttempts={o.get('paymentAttempts') if o else None}",
                 o and o.get("rejectionReason") == "PAYMENT_UNAVAILABLE", o)

        self.upload("x4-unknown-product.json")
        o = self.wait("ORD-1015")
        self.add("X4", "Unknown product P999", "REJECTED, PRODUCT_NOT_FOUND", self.describe(o),
                 o and o.get("rejectionReason") == "PRODUCT_NOT_FOUND", o)

        if not skip_report:
            self.check_report(start)

    def check_report(self, start):
        print("T11: waiting for the next scheduled report (max 6 minutes)...")
        end = time.time() + 360
        latest = None
        while time.time() < end:
            objects = self.stack.s3.list_objects_v2(Bucket=self.stack.reports_bucket, Prefix="reports/").get("Contents", [])
            newer = [x for x in objects if x["LastModified"] > start]
            if newer:
                latest = max(newer, key=lambda x: x["LastModified"])
                break
            time.sleep(15)
        if latest is None:
            self.add("T11", "Scheduled report", "report file in S3", "no new report found", False)
            return
        report = json.loads(self.stack.s3.get_object(Bucket=self.stack.reports_bucket, Key=latest["Key"])["Body"].read())
        actual = (f"{latest['Key']}: total={report['totalProcessedOrders']}, successful={report['successfulOrders']}, "
                  f"rejected={report['rejectedOrders']}, revenue={report['totalRevenue']}")
        self.add("T11", "Scheduled report (EventBridge Scheduler)", "report created automatically in S3", actual,
                 report["totalProcessedOrders"] > 0)

    def write(self, path):
        lines = [
            "# Test Results",
            "",
            f"Generated by `scripts/run_scenarios.py` on {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC "
            f"(region {self.stack.region}).",
            "",
            "| Test | Scenario | Expected | Actual | Result | Execution |",
            "|---|---|---|---|---|---|",
        ]
        for row in self.rows:
            lines.append("| " + " | ".join(str(c).replace("|", "/") for c in row) + " |")
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        print(f"\nwrote {path}")


def main():
    parser = base_parser(__doc__)
    parser.add_argument("--reset", action="store_true")
    parser.add_argument("--skip-report", action="store_true")
    args = parser.parse_args()
    stack = Stack(args.stack, args.region)
    if args.reset:
        seed(stack, clear_orders=True)
    runner = Runner(stack)
    runner.run(args.skip_report)
    runner.write(ROOT / "docs" / "test-results.md")
    failed = [r[0] for r in runner.rows if r[4] == "FAIL"]
    print("all passed" if not failed else f"failed: {', '.join(failed)}")


if __name__ == "__main__":
    main()
