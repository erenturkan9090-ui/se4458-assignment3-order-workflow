"""Loads customers and products into DynamoDB.

python db/seed.py --stack se4458-orders                 # write seed rows
python db/seed.py --stack se4458-orders --clear-orders  # also delete all orders (fresh demo)
"""

import json
import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from stack import Stack, base_parser  # noqa: E402

SEED_FILE = Path(__file__).with_name("seed-data.json")


def seed(stack, clear_orders=False):
    data = json.loads(SEED_FILE.read_text(encoding="utf-8"))

    with stack.customers.batch_writer() as batch:
        for customer in data["customers"]:
            batch.put_item(Item=customer)
    print(f"customers: {len(data['customers'])} rows")

    with stack.products.batch_writer() as batch:
        for product in data["products"]:
            batch.put_item(Item={**product, "unitPrice": Decimal(product["unitPrice"])})
    print(f"products: {len(data['products'])} rows")

    if clear_orders:
        deleted = 0
        kwargs = {"ProjectionExpression": "orderId"}
        with stack.orders.batch_writer() as batch:
            while True:
                page = stack.orders.scan(**kwargs)
                for item in page["Items"]:
                    batch.delete_item(Key={"orderId": item["orderId"]})
                    deleted += 1
                if "LastEvaluatedKey" not in page:
                    break
                kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
        print(f"orders: {deleted} rows deleted")


if __name__ == "__main__":
    parser = base_parser(__doc__)
    parser.add_argument("--clear-orders", action="store_true")
    args = parser.parse_args()
    seed(Stack(args.stack, args.region), args.clear_orders)
