"""Changes the unit price of a product (test T10).

python scripts/change_price.py P100 30.00
"""

from decimal import Decimal

from stack import Stack, base_parser


def main():
    parser = base_parser(__doc__)
    parser.add_argument("product_id")
    parser.add_argument("new_price")
    args = parser.parse_args()
    stack = Stack(args.stack, args.region)

    old = stack.products.get_item(Key={"productId": args.product_id})["Item"]["unitPrice"]
    stack.products.update_item(
        Key={"productId": args.product_id},
        UpdateExpression="SET unitPrice = :p",
        ConditionExpression="attribute_exists(productId)",
        ExpressionAttributeValues={":p": Decimal(args.new_price)},
    )
    print(f"{args.product_id}: {old} -> {args.new_price}")


if __name__ == "__main__":
    main()
