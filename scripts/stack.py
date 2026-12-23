"""Shared helpers for the command-line scripts: find the deployed resources by stack name.

AWS credentials come from your normal AWS CLI configuration (aws configure / AWS_PROFILE).
Nothing in this repository stores credentials.
"""

import argparse

import boto3


def base_parser(description):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--stack", default="se4458-orders", help="CloudFormation stack name (default: se4458-orders)")
    parser.add_argument("--region", default=None, help="AWS region (default: your AWS CLI default region)")
    return parser


class Stack:
    def __init__(self, name, region=None):
        self.session = boto3.Session(region_name=region)
        self.region = self.session.region_name
        cfn = self.session.client("cloudformation")
        outputs = cfn.describe_stacks(StackName=name)["Stacks"][0].get("Outputs", [])
        self.outputs = {o["OutputKey"]: o["OutputValue"] for o in outputs}
        dynamodb = self.session.resource("dynamodb")
        self.orders = dynamodb.Table(self.outputs["OrdersTableName"])
        self.products = dynamodb.Table(self.outputs["ProductsTableName"])
        self.customers = dynamodb.Table(self.outputs["CustomersTableName"])
        self.s3 = self.session.client("s3")
        self.orders_bucket = self.outputs["OrdersBucketName"]
        self.reports_bucket = self.outputs["ReportsBucketName"]

    def execution_url(self, execution_arn):
        return (
            f"https://{self.region}.console.aws.amazon.com/states/home?region={self.region}"
            f"#/v2/executions/details/{execution_arn}"
        )
