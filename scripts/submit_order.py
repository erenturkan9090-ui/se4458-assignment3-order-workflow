"""Uploads order files to s3://<orders-bucket>/incoming/ which starts the workflow.

python scripts/submit_order.py samples/orders/t01-valid-order.json
"""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from stack import Stack, base_parser


def main():
    parser = base_parser(__doc__)
    parser.add_argument("files", nargs="+", type=Path)
    args = parser.parse_args()
    stack = Stack(args.stack, args.region)

    def upload(path):
        key = f"incoming/{path.name}"
        stack.s3.upload_file(str(path), stack.orders_bucket, key, ExtraArgs={"ContentType": "application/json"})
        return key

    # parallel upload, so two files really arrive at the same time
    with ThreadPoolExecutor(max_workers=len(args.files)) as pool:
        for key in pool.map(upload, args.files):
            print(f"uploaded s3://{stack.orders_bucket}/{key}")


if __name__ == "__main__":
    main()
