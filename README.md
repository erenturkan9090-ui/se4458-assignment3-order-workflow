# SE 4458 Assignment 3 - Serverless Order Processing on AWS

An order processing system built with AWS Step Functions, AWS Lambda, Amazon EventBridge, EventBridge Scheduler, Amazon S3 and Amazon DynamoDB.

An order is submitted by uploading a JSON file to S3. EventBridge starts the order workflow, which validates the order, checks the customer and the stock, calculates the total, takes the (simulated) payment, updates the inventory and notifies the customer. A second workflow runs on a schedule and writes a summary report to S3.

**Demo video:** https://drive.google.com/file/d/17JhOAlTc8IlgVDTCRPsideVFlHkZyBc0/view?usp=sharing

## Contents

1. [Architecture](#1-architecture)
2. [Workflows](#2-workflows)
3. [Database design](#3-database-design)
4. [Business assumptions and design decisions](#4-business-assumptions-and-design-decisions)
5. [Test scenarios](#5-test-scenarios)
6. [Deployment and configuration](#6-deployment-and-configuration)
7. [Monitoring](#7-monitoring)
8. [Architecture and scalability questions](#8-architecture-and-scalability-questions)
9. [Known limitations](#9-known-limitations)
10. [Repository structure](#10-repository-structure)

## 1. Architecture

```mermaid
flowchart LR
    user([Order JSON file]) -->|upload incoming/*.json| s3o[(S3<br/>orders bucket)]
    s3o -->|Object Created event| eb{{EventBridge rule<br/>bucket + incoming/*.json}}
    eb -->|StartExecution| sfo[Step Functions<br/>OrderProcessing]

    subgraph lambdas [Lambda functions]
        direction TB
        l1[LoadOrder]
        l2[ValidateOrder]
        l3[CheckCustomer]
        l4[CheckItemAvailability]
        l5[CalculateTotal]
        l6[ProcessPayment]
        l7[FinalizeOrder]
        l8[RefundPayment]
        l9[NotifyCustomer]
        l10[RecordRejection]
    end

    sfo --> lambdas
    sfo -->|ClaimOrder putItem| ddb[(DynamoDB<br/>Customers / Products / Orders)]
    lambdas --> ddb
    l1 -->|GetObject| s3o

    sch{{EventBridge Scheduler<br/>rate 5 minutes}} -->|StartExecution| sfr[Step Functions<br/>Reporting]
    sfr --> l11[GenerateReport]
    l11 -->|query| ddb
    sfr -->|PutObject| s3r[(S3<br/>reports bucket)]

    sfo -.logs/metrics.-> cw[CloudWatch]
    sfr -.logs/metrics.-> cw
```

Main parts:

- **S3 orders bucket**: new orders are uploaded under `incoming/`. EventBridge notifications are turned on for the bucket.
- **EventBridge rule**: only matches `Object Created` events of this bucket where the key matches `incoming/*.json`. Reports are written to a different bucket, so the workflow can never trigger itself.
- **OrderProcessing state machine** (Standard): orchestrates 10 Lambda functions and two direct DynamoDB integrations.
- **DynamoDB**: three tables (Customers, Products, Orders). Prices, stock and customer status always come from here.
- **EventBridge Scheduler**: starts the Reporting state machine every 5 minutes (demo setting).
- **Reporting state machine** (Standard): `GenerateReport` Lambda reads the orders, Step Functions writes the JSON report to the reports bucket with the S3 SDK integration.
- **CloudWatch**: Lambda logs, Step Functions execution logs (`/aws/vendedlogs/states/...`) and metrics.

Everything is defined in [template.yaml](template.yaml) (AWS SAM).

### Lambda functions

| Function | Responsibility |
|---|---|
| LoadOrder | Reads the uploaded file from S3 and parses the JSON |
| ValidateOrder | Checks fields, types and values; returns a normalized order |
| CheckCustomer | Customer exists and `eligibilityStatus` is `ACTIVE` |
| CheckItemAvailability | One order item: product exists, enough stock, current price |
| CalculateTotal | Subtotal, 10% discount above $500, $15 for EXPRESS |
| ProcessPayment | Simulated payment, idempotent per orderId |
| FinalizeOrder | One transaction: deduct stock for all items and confirm the order |
| RefundPayment | Compensation when a step after payment fails |
| NotifyCustomer | Simulated e-mail confirmation |
| RecordRejection | Saves rejected / failed orders with the reason |
| GenerateReport | Builds the summary for the reporting period |

Shared code (validation, pricing, DynamoDB helpers, error classes) is in a Lambda layer: [src/shared/python/orderlib](src/shared/python/orderlib).

## 2. Workflows

### 2.1 Order processing

Definition: [statemachines/order-processing.asl.json](statemachines/order-processing.asl.json)

```mermaid
flowchart TD
    A[LoadOrder] --> B[ValidateOrder]
    B --> C{IsOrderValid}
    C -- no --> R1[RejectInvalidOrder]
    C -- yes --> D[PrepareOrder]
    D --> E[ClaimOrder<br/>DynamoDB putItem<br/>attribute_not_exists]
    E -- already exists --> DUP[RecordDuplicateAttempt] --> DI([DuplicateOrderIgnored])
    E --> P

    subgraph P [RunChecks - Parallel]
        direction LR
        P1[CheckCustomer]
        subgraph M [CheckItems - Map]
            P2[CheckItemAvailability]
        end
    end

    P --> F{EvaluateChecks}
    F -- customer missing / blocked --> R2[Reject...]
    F -- unknown product / no stock --> R3[Reject...]
    F -- ok --> G[CalculateTotal]
    G --> H[ProcessPayment<br/>Retry: TemporaryPaymentError x3]
    H -- PermanentPaymentError --> R4[RejectPaymentDeclined]
    H -- retries exhausted --> R5[RejectPaymentUnavailable]
    H --> I[FinalizeOrder<br/>TransactWriteItems]
    I -- InsufficientStockError --> RF[RefundAfterStockConflict] --> R6[RejectStockConflict]
    I --> J[NotifyCustomer<br/>Retry x2]
    J -- failed --> K[MarkNotificationFailed] --> OK
    J --> OK([OrderConfirmed])

    R1 & R2 & R3 & R4 & R5 & R6 --> REC[RecordRejection]
    REC --> S{IsSystemFailure}
    S -- no --> X([OrderRejected - Fail])
    S -- yes --> Y([OrderProcessingFailed - Fail])
```

Required elements and where they are:

| Requirement | State(s) |
|---|---|
| Task states | All Lambda tasks, plus `ClaimOrder`, `RecordDuplicateAttempt`, `MarkNotificationFailed` (DynamoDB integrations) |
| Choice | `IsOrderValid`, `EvaluateChecks`, `IsSystemFailure` |
| Parallel | `RunChecks` (customer check and item checks run at the same time) |
| Map | `CheckItems` (one iteration per order item, max concurrency 10) |
| Retry | Every Lambda task retries Lambda service errors; `ProcessPayment` retries `TemporaryPaymentError` (2s, 4s, 8s); `NotifyCustomer` retries `NotificationError` twice |
| Catch | Every task has a Catch; business errors go to a specific rejection, anything else to `RejectSystemError` |
| Termination | `OrderConfirmed`, `DuplicateOrderIgnored` (Succeed); `OrderRejected`, `OrderProcessingFailed`, `RecordingFailed` (Fail) |

Data flow: each Lambda only receives what it needs (`Parameters`) and its result is added to the state with `ResultPath` (`$.validation`, `$.checks`, `$.pricing`, `$.payment`, ...). The Parallel state uses `ResultSelector` to build `$.checks` with the customer result, all item results, and the filtered lists `unknownProducts` and `unavailableItems`. `EvaluateChecks` only has to look at those.

Why this order:

1. Validation comes first because it needs no database and the rest needs a valid order.
2. `ClaimOrder` runs before any check, payment or stock change, so a duplicate stops as early as possible.
3. Customer and stock checks are independent, so they run in parallel.
4. The total needs the prices from the stock check.
5. Payment needs the total.
6. Inventory is deducted only after the payment succeeded.
7. The notification needs a confirmed order.

### 2.2 Reporting

Definition: [statemachines/reporting.asl.json](statemachines/reporting.asl.json)

`GenerateReport` (Lambda) → `AnyOrdersProcessed` (Choice) → `MarkEmptyPeriod` (Pass, only for an empty period) → `StoreReport` (S3 `PutObject` SDK integration) → `ReportStored`. On error: `ReportFailed`.

Example report (`s3://<reports-bucket>/reports/2026/12/23/orders-summary-20261223T101852Z.json`):

```json
{
  "reportType": "ORDER_PROCESSING_SUMMARY",
  "reportPeriod": { "type": "TODAY", "start": "2026-12-23T00:00:00.000Z", "end": "2026-12-23T10:18:52.000Z", "timezone": "UTC" },
  "totalProcessedOrders": 15,
  "successfulOrders": 7,
  "rejectedOrders": 8,
  "failedOrders": 0,
  "rejectionReasons": { "INVALID_ORDER": 2, "INSUFFICIENT_STOCK": 2, "CUSTOMER_BLOCKED": 1, "PAYMENT_DECLINED": 1, "PAYMENT_UNAVAILABLE": 1, "PRODUCT_NOT_FOUND": 1 },
  "totalRevenue": 1861.99,
  "currency": "USD",
  "generatedAt": "2026-12-23T10:18:52.000Z"
}
```

### 2.3 Standard or Express?

Both workflows are **Standard**. The reasons are in [section 8](#8-architecture-and-scalability-questions), question 1.

## 3. Database design

**DynamoDB** with three tables, on-demand capacity. Why DynamoDB and not RDS: see [section 8](#8-architecture-and-scalability-questions), question 2.

### Customers (`<stack>-Customers`)

| Attribute | Type | Note |
|---|---|---|
| customerId | S | partition key |
| name | S | |
| email | S | used by the notification |
| eligibilityStatus | S | `ACTIVE` or `BLOCKED` |

### Products (`<stack>-Products`)

| Attribute | Type | Note |
|---|---|---|
| productId | S | partition key |
| name | S | |
| unitPrice | N | current price |
| availableQuantity | N | stock, never below 0 (conditional update) |
| updatedAt | S | last stock change |

### Orders (`<stack>-Orders`)

Orders and order items are stored in the same item: `items` is a list, because the items are always read and written together with the order.

| Attribute | Type | Note |
|---|---|---|
| orderId | S | partition key, also the idempotency key |
| customerId | S | |
| status | S | `PROCESSING` → `CONFIRMED` / `REJECTED` / `FAILED` |
| items | L | `[{productId, name, quantity, unitPrice, lineTotal}]`, unitPrice = price at the time of purchase |
| subtotal, discountRate, discount, deliveryCharge, totalAmount | N | price snapshot |
| deliveryType, paymentMethod | S | |
| paymentStatus | S | `CAPTURED`, `TEMPORARY_FAILURE`, `DECLINED`, `REFUNDED` |
| paymentAttempts | N | number of payment calls |
| transactionId, paidAmount, refundId | S / N | simulated payment data |
| notificationStatus | S | `PENDING`, `SENT`, `FAILED` |
| rejectionReason, rejectionDetails, requestedItems | S / M / L | only for rejected / failed orders |
| duplicateSubmissions, lastDuplicateKey | N / S | counts ignored duplicate uploads |
| createdAt, processedAt | S | ISO-8601 UTC |
| processingDate | S | `YYYY-MM-DD`, only set when the order has a final status |
| sourceKey, executionArn | S | which file and which execution produced it |

**GSI `ByProcessingDate`** (partition `processingDate`, sort `processedAt`): the report queries one day with a time range instead of scanning the table. Orders still in `PROCESSING` have no `processingDate`, so they are not in the index.

Seed data: [db/seed-data.json](db/seed-data.json), loaded by [db/seed.py](db/seed.py).

| Product | Price | Stock | Used for |
|---|---|---|---|
| P100 Wireless Mouse | 25.00 | 100 | T1, T10 |
| P200 Mechanical Keyboard | 80.00 | 50 | T1, T5, T6 |
| P300 27-inch 4K Monitor | 450.00 | 20 | T5, T9 |
| P400 USB-C Docking Station | 120.00 | 3 | T3 (low stock) |
| P500 Limited Edition Headset | 199.99 | 1 | X2 (last unit) |

Customers: `CUST-101` and `CUST-102` are ACTIVE, `CUST-103` is BLOCKED.

## 4. Business assumptions and design decisions

### 4.1 What is a valid order?
- **Scenario:** the assignment does not define "invalid order information".
- **Decision:** an order is valid if `orderId` and `customerId` are strings (letters, digits, `-`, `_`, max 64 chars), `items` has 1 to 50 entries, every item has a `productId` and an integer `quantity` between 1 and 1000, `paymentMethod` is `CREDIT_CARD`, `DEBIT_CARD` or `PAYPAL`, and `deliveryType` is `STANDARD` or `EXPRESS` (missing means `STANDARD`). The same product twice is merged into one line. A file that is not valid JSON is also an invalid order.
- **Reason:** these are the fields the later steps need. The limits keep a single order within one DynamoDB transaction (max 100 items) and the Step Functions payload limit.
- **Implementation:** [validation.py](src/shared/python/orderlib/validation.py), `ValidateOrder`, `IsOrderValid` → `RejectInvalidOrder`.
- **Limitation:** whether the customer or product exists is checked later against the database, not here.

### 4.2 How are duplicates identified?
- **Scenario:** the same order can be uploaded twice (a retry by the client, a copied file).
- **Decision:** `orderId` is the unique key and can be used only once. If an orderId was already seen, the new submission is ignored, even if its content is different and even if the first one was rejected.
- **Reason:** the simplest rule that guarantees no double payment and no double stock deduction.
- **Implementation:** `ClaimOrder` writes the order with `attribute_not_exists(orderId)`. If that fails, `RecordDuplicateAttempt` increases `duplicateSubmissions` on the original order and the execution ends in `DuplicateOrderIgnored`. As extra protection, `ProcessPayment` refuses to charge an order that already has a captured payment, and `FinalizeOrder` only confirms an order that is still `PROCESSING`.
- **Limitation:** a customer who wants to retry a rejected order must use a new orderId.

### 4.3 When is inventory updated?
- **Scenario:** stock could be reserved before payment or deducted after it.
- **Decision:** stock is only checked (read) before payment and deducted after a successful payment, together with confirming the order.
- **Reason:** the assignment says to update the inventory for successfully processed orders. Reserving first would need extra logic to release the stock when payment fails.
- **Implementation:** `FinalizeOrder` uses one `TransactWriteItems` call: for each item `availableQuantity = availableQuantity - q` with the condition `availableQuantity >= q`, plus the order update `PROCESSING → CONFIRMED`. All or nothing.
- **Limitation:** between the check and the payment, another order can take the last units. Then the payment has to be refunded (see 4.5).

### 4.4 Temporary vs permanent payment failure
- **Scenario:** payment is simulated, so we have to decide how the two kinds of failure look.
- **Decision:** the payment function raises `TemporaryPaymentError` (provider not reachable, timeout) or `PermanentPaymentError` (card declined). For testing, an order can contain `"simulation": {"payment": "TEMPORARY_FAILURE"}` (fails twice, then succeeds), `"TEMPORARY_FAILURE_ALWAYS"` or `"PERMANENT_FAILURE"`.
- **Reason:** the Step Functions Retry/Catch rules match error names, so different error classes are the natural way to separate them.
- **Implementation:** `ProcessPayment` Retry for `TemporaryPaymentError`: 3 retries with 2s, 4s, 8s waits. Catch `PermanentPaymentError` → `PAYMENT_DECLINED`. Catch `TemporaryPaymentError` (after all retries) → `PAYMENT_UNAVAILABLE`. Every attempt is counted in `paymentAttempts`.
- **Limitation:** the `simulation` field exists only for testing. A real system would map the provider's error codes.

### 4.5 Payment succeeds but a later step fails
- **Scenario:** the customer was charged but the order cannot be completed.
- **Decision:** refund the payment (compensation, saga pattern) and reject the order.
- **Implementation:** `FinalizeOrder` Catch `InsufficientStockError` → `RefundAfterStockConflict` → reason `INSUFFICIENT_STOCK_AT_FINALIZE`. Any other error after payment → `RefundAfterSystemError` → status `FAILED`. `RefundPayment` only acts when `paymentStatus = CAPTURED` and the order is not `CONFIRMED`, so running it twice or for an unpaid order does nothing.
- **Reason:** the customer must not pay for an order that was not completed.
- **Limitation:** the refund is simulated. If the refund itself keeps failing, the order is recorded as `FAILED` with `refundError` in the execution and needs manual follow-up.

### 4.6 Notification failure
- **Decision:** the order stays `CONFIRMED`. The notification is retried twice; if it still fails, `notificationStatus` is set to `FAILED`.
- **Reason:** the order is paid and the stock is deducted; failing the order because of an e-mail would be wrong. The notification state has no path back to payment, so the payment can never be repeated.
- **Implementation:** `NotifyCustomer` Retry `NotificationError` x2, Catch → `MarkNotificationFailed` (DynamoDB `updateItem`) → `OrderConfirmed`. Test with `"simulation": {"notification": "FAILURE"}`.
- **Limitation:** there is no automatic resend. Orders with `notificationStatus = FAILED` can be found and resent later.

### 4.7 Discount and delivery charge
- **Decision:** "order amount" is the items subtotal before the delivery charge. 10% discount if the subtotal is strictly greater than $500.00. The discount does not apply to the delivery charge. EXPRESS adds $15.00, STANDARD is free. All amounts in USD, rounded half-up to 2 decimals.
- **Example:** T5: 450 + 80 + 2 x 25 = 580 → discount 58 → total 522.00. T1: 2 x 25 + 80 = 130, no discount, + 15 express = 145.00.
- **Implementation:** [pricing.py](src/shared/python/orderlib/pricing.py), using `Decimal`, no floats.

### 4.8 Price changes
- **Decision:** the price is read once, in `CheckItemAvailability`, and stored on each order item (`unitPrice`, `lineTotal`) together with the totals when the order is confirmed. Reports use the stored `totalAmount`.
- **Reason:** completed orders must keep their amount (T10).
- **Limitation:** if the price changes while an order is being processed (a few seconds), that order uses the price from when it was checked.

### 4.9 Customer eligibility
- **Decision:** only `eligibilityStatus = ACTIVE` can order. An unknown customer is rejected with `CUSTOMER_NOT_FOUND`, a blocked one with `CUSTOMER_BLOCKED`. An unknown product is rejected with `PRODUCT_NOT_FOUND`.

### 4.10 Reporting period
- **Decision:** two modes, selected by the scheduler input. `TODAY`: from 00:00 UTC to the generation time (demo, every 5 minutes, each report shows the running total of the day). `PREVIOUS_DAY`: the full previous UTC day (production, e.g. `cron(5 0 * * ? *)`). All times are UTC.
- **Counting:** `totalProcessedOrders` = CONFIRMED + REJECTED + FAILED with `processedAt` in the period. `successfulOrders` = CONFIRMED. `rejectedOrders` = REJECTED (business rejections). `failedOrders` = FAILED (technical errors) is shown separately. `totalRevenue` = sum of `totalAmount` of CONFIRMED orders. Ignored duplicates are not counted, they are not new orders.
- **No orders in the period:** a report is still written, with all values 0 and a `note`. So a missing report file always means a problem.
- **Limitation:** with `TODAY` and a 5-minute schedule, there are 288 small files per day. In production one daily report would be enough.

### 4.11 Several executions buy the same product at the same time
- **Decision:** the stock decrement is conditional (`availableQuantity >= quantity`) inside the transaction. DynamoDB applies conditional writes to one item one after another, so only as many orders as there is stock can succeed.
- **Implementation:** the losing order gets `InsufficientStockError` → refund → `REJECTED` (or it is already rejected at the stock check if the other order was faster). Scenario X2 tests this with P500 (stock 1).

### 4.12 How outcomes are shown in Step Functions
- **Decision:** a rejected order ends in a **Fail** state (`OrderRejected`, error = rejection reason). A duplicate ends in a **Succeed** state.
- **Reason:** rejected executions appear red in the console and in the `ExecutionsFailed` metric, so they are easy to find in the demo and in CloudWatch. The result is still saved in DynamoDB before the Fail state. A duplicate is not a problem, nothing happened.

### 4.13 Files without a usable orderId
- **Decision:** if a file is broken JSON or has no valid orderId, the rejection is saved with the key `UNKNOWN#<s3 key>` (for example `UNKNOWN#incoming/t02b-malformed.json`).
- **Reason:** every uploaded file should leave a record in the database.

### 4.14 Which uploads start a workflow
- **Decision:** only `.json` files under `incoming/` in the orders bucket. Reports go to a separate bucket.
- **Reason:** prevents recursive and unnecessary executions (for example when a folder or a non-JSON file is uploaded).

## 5. Test scenarios

Sample orders: [samples/orders](samples/orders). Results: [docs/test-results.md](docs/test-results.md).

| Test | Input file | Expected result |
|---|---|---|
| T1 Valid order | `t01-valid-order.json` (ORD-1001, P100 x2 + P200 x1, EXPRESS) | CONFIRMED, total 145.00 |
| T2 Invalid order | `t02-invalid-order.json` (no customerId, quantity 0, payment CASH), `t02b-malformed.json` (broken JSON) | REJECTED, INVALID_ORDER |
| T3 Insufficient stock | `t03-insufficient-stock.json` (P400 x5, stock 3) | REJECTED, INSUFFICIENT_STOCK |
| T4 Blocked customer | `t04-blocked-customer.json` (CUST-103) | REJECTED, CUSTOMER_BLOCKED |
| T5 Multiple products | `t05-multiple-products.json` (3 products, subtotal 580) | CONFIRMED, 3 items, discount 58.00, total 522.00 |
| T6 Temporary payment failure | `t06-temporary-payment-failure.json` | attempts 1 and 2 fail, attempt 3 succeeds, CONFIRMED, paymentAttempts = 3 |
| T7 Permanent payment failure | `t07-permanent-payment-failure.json` | no retry, REJECTED, PAYMENT_DECLINED, paymentAttempts = 1 |
| T8 Duplicate submission | `t08-duplicate-order.json` (ORD-1001 again) | DuplicateOrderIgnored, stock and paymentAttempts of ORD-1001 unchanged, duplicateSubmissions = 1 |
| T9 Inventory update | `t09-inventory-update.json` (P300 x2) | CONFIRMED, P300 stock decreases by 2 |
| T10 Price change | `scripts/change_price.py P100 30.00`, then `t10-order-after-price-change.json` | ORD-1001 still 145.00 with P100 at 25.00; ORD-1010 uses 30.00 (total 60.00) |
| T11 Scheduled report | (scheduler) | report JSON in the reports bucket without starting anything manually |
| X1 Notification failure | `x1-notification-failure.json` | CONFIRMED, notificationStatus FAILED, paymentAttempts = 1 |
| X2 Last unit, two buyers | `x2-last-unit-a.json` + `x2-last-unit-b.json` uploaded together | one CONFIRMED, one REJECTED, P500 stock 0 |
| X3 Payment retries exhausted | `x3-payment-retries-exhausted.json` | 4 attempts, REJECTED, PAYMENT_UNAVAILABLE |
| X4 Unknown product | `x4-unknown-product.json` | REJECTED, PRODUCT_NOT_FOUND |

Run all of them against the deployed stack:

```bash
python scripts/run_scenarios.py --stack se4458-orders --reset
```

The script reloads the seed data, uploads the files in order, waits for each result in DynamoDB, compares it with the expected result and writes `docs/test-results.md` (with a link to every execution). T11 waits for the next scheduled report (up to ~6 minutes); use `--skip-report` to skip it.

Single test by hand:

```bash
python scripts/submit_order.py samples/orders/t01-valid-order.json
```

The Lambda code also has local tests with [moto](https://github.com/getmoto/moto) (mocked DynamoDB and S3) in [tests/test_lambdas.py](tests/test_lambdas.py): validation, pricing, payment retries and idempotency, the stock transaction, the last-unit race, the refund, rejection records, the report and a structure check of both ASL files. They do not need an AWS account:

```bash
pip install -r requirements-dev.txt
pytest tests
```

## 6. Deployment and configuration

### Requirements
- AWS account and AWS CLI configured (`aws configure`). Credentials are never stored in this repository.
- [AWS SAM CLI](https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/install-sam-cli.html)
- Python 3.13 or newer, and `pip install boto3` for the scripts.

### Deploy

```bash
sam build
sam deploy --guided
```

Answers for `--guided`:
- Stack name: `se4458-orders` (**lowercase only**, it is used in the S3 bucket names)
- Region: e.g. `eu-central-1`
- Parameters: keep the defaults (`ReportScheduleExpression=rate(5 minutes)`, `ReportPeriod=TODAY`, `ReportScheduleState=ENABLED`)
- Allow SAM CLI IAM role creation: `Y`

### Load the data

```bash
python db/seed.py --stack se4458-orders
```

### Submit an order

```bash
python scripts/submit_order.py samples/orders/t01-valid-order.json
# or without the script
aws s3 cp samples/orders/t01-valid-order.json s3://se4458-orders-orders-<account-id>/incoming/
```

### Parameters

| Parameter | Default | Meaning |
|---|---|---|
| ReportScheduleExpression | `rate(5 minutes)` | demo schedule; production: `cron(5 0 * * ? *)` |
| ReportPeriod | `TODAY` | use `PREVIOUS_DAY` with a daily schedule |
| ReportScheduleState | `ENABLED` | set `DISABLED` to stop the scheduler |

### After the demo (avoid costs)

```bash
sam deploy --parameter-overrides ReportScheduleState=DISABLED   # stop the scheduler only
# or remove everything:
aws s3 rm s3://se4458-orders-orders-<account-id> --recursive
aws s3 rm s3://se4458-orders-reports-<account-id> --recursive
sam delete --stack-name se4458-orders
```

## 7. Monitoring

- **Step Functions console**: every execution has a graph view (green / red states) and an event history. For a failed order, the red state shows which step failed, and the Catch event shows the error name and cause (for example `PermanentPaymentError` in `ProcessPayment`, then `RejectPaymentDeclined` → `RecordRejection` → `OrderRejected`). Retries are visible as several `TaskScheduled`/`TaskFailed` events of the same state (T6).
- **CloudWatch Logs**:
  - `/aws/lambda/se4458-orders-<Function>`: one JSON line per step, e.g. `{"event": "payment_temporary_failure", "orderId": "ORD-1006", "attempt": 1}`.
  - `/aws/vendedlogs/states/se4458-orders-OrderProcessing`: full execution data.
- **CloudWatch Metrics**: `AWS/States` → `ExecutionsSucceeded`, `ExecutionsFailed` per state machine; `AWS/Lambda` → `Errors`, `Duration`, `Throttles`.

Useful Logs Insights query (all rejections):

```
fields @timestamp, orderId, reason, status
| filter event = "order_not_completed"
| sort @timestamp desc
```

## 8. Architecture and scalability questions

### Q1. Why Standard Workflows?

- **Reliability:** Standard runs each step **exactly once** (unless we configure a retry). Asynchronous Express Workflows are **at-least-once**, so a step could run twice. For a workflow that takes payments and changes stock this matters a lot. Our code is idempotent anyway, but Standard gives an extra safety layer.
- **Duration:** an order with payment retries takes ~15–20 seconds, much less than the 5-minute Express limit, so duration was not the deciding factor. But Standard would also allow longer steps later (e.g. waiting for a manual review).
- **Visibility:** Standard keeps the execution history with the graph in the console for 90 days. This is what we use to see which step failed and how it was handled. Express only logs to CloudWatch.
- **Cost:** Standard costs $0.025 per 1,000 state transitions. One order is about 15–20 transitions, so 100,000 orders cost roughly $40–50. Express would be much cheaper at this volume. This is the main downside of our choice.
- **Reporting workflow:** runs 288 times a day with ~5 transitions, cost is negligible, so Standard here too for the history view.

At a sustained 100,000 orders per hour, a reasonable alternative would be a nested design: Express for the fast read-only part (validation and checks), Standard for payment and finalization.

### Q2. Why DynamoDB?

- **The two hard requirements map directly to DynamoDB features.** Duplicate prevention is one conditional put (`attribute_not_exists(orderId)`). Safe stock updates are a conditional decrement (`availableQuantity >= q`) in a transaction. No locks, no isolation levels.
- **Fits Lambda well.** DynamoDB is called over HTTPS, there are no database connections. With RDS, every concurrent Lambda opens a connection; with hundreds of concurrent executions this hits `max_connections` and needs RDS Proxy and a VPC setup.
- **Access patterns are simple key lookups**: customer by id, product by id, order by id. The only "query" is the report, solved with one GSI.
- **Scaling with more concurrent Lambdas:** on-demand mode adjusts capacity automatically; we do not provision anything. Each table partition supports up to 1,000 writes per second, and the load is spread over many keys (orderId). The main hotspot is a very popular product: all orders for it update the same item. Conditional writes on one item are applied one after another, and under heavy contention some transactions fail with a conflict and are retried (the Lambda SDK and our Step Functions Retry on `FinalizeOrder` handle that).
- **Downside:** no SQL. Ad-hoc questions such as "revenue per product per month" are harder; for that we would export data to S3/Athena.

### Q3. What runs in parallel and what must be sequential?

| Step | Depends on | Parallel? |
|---|---|---|
| Load, Validate | the file | no, everything needs a valid order |
| ClaimOrder | valid orderId | no, must happen before any side effect |
| CheckCustomer | customerId | **yes, in parallel with the item checks** |
| CheckItemAvailability (per item) | productId, quantity | **yes, all items in parallel (Map)** and parallel to the customer check |
| CalculateTotal | prices from the item checks | no |
| ProcessPayment | total, all checks passed | no, never charge before the checks are done |
| FinalizeOrder | successful payment | no |
| NotifyCustomer | confirmed order | no |

We did not run payment and stock deduction in parallel: if one of them failed, the other would have to be undone. Doing them in sequence keeps the error handling simple.

### Q4. 100,000 order files in one hour

100,000 per hour is ~28 per second on average, but uploads come in bursts.

Possible bottlenecks in the current design:

1. **Step Functions StartExecution quota.** EventBridge starts one execution per file. If the start rate quota is exceeded, the calls are throttled. EventBridge retries for up to 24 hours by default, but there is no visible queue and no dead-letter queue configured.
2. **Lambda concurrency.** Each order calls 8–10 functions, plus one per item. The default account limit is 1,000 concurrent executions (often lower on new accounts). At peak, throttled tasks are retried (`Lambda.TooManyRequestsException` is in our Retry rules), but executions get slower.
3. **State transitions and cost** of Standard (see Q1).
4. **Hot products** in DynamoDB during a campaign (see Q2).
5. **Report Lambda:** the daily partition of the GSI would hold up to ~2.4 million items. Querying and summing them in one Lambda would be slow. Better: update counters when an order finishes, or use DynamoDB Streams.

**How SQS would help:** put an SQS queue between EventBridge and Step Functions:

`S3 → EventBridge rule → SQS queue → (Lambda or EventBridge Pipes with limited concurrency) → StartExecution`

- The queue absorbs the bursts; no file is lost while the downstream is busy.
- We control how many executions start per second (Lambda `MaximumConcurrency` on the event source), so we stay below the Step Functions and Lambda limits instead of being throttled.
- Messages that fail repeatedly go to a dead-letter queue and can be inspected and replayed.
- Combined with our orderId check, a message delivered twice by SQS is harmless.

### Q5. Last unit bought by two customers / payment succeeds but a later step fails

**Last unit:** both executions can pass `CheckItemAvailability` at the same time, because it only reads. Both are charged. Then both run `FinalizeOrder`. DynamoDB applies the conditional decrements one after another: the first one succeeds (stock 1 → 0), the second fails the condition `availableQuantity >= 1`, so its whole transaction is cancelled. The second execution catches `InsufficientStockError`, refunds the payment and records the order as REJECTED with `INSUFFICIENT_STOCK_AT_FINALIZE`. Stock can never become negative. Test X2 shows this.

A better customer experience would be to **reserve** stock before payment (conditional decrement + reservation with a timeout), so the second customer is never charged. We did not implement it because it needs a release mechanism for expired reservations.

**Payment succeeds but a later step fails:**
- If `FinalizeOrder` fails (stock conflict or another error after retries), the workflow runs `RefundPayment` (compensation) and records the order as REJECTED or FAILED. The refund is idempotent.
- If the Lambda times out *after* the transaction was committed, the Step Functions retry finds the order already CONFIRMED and returns success without deducting stock again.
- If the notification fails, the order stays CONFIRMED (see 4.6). The payment is not repeated, because there is no path from the notification back to payment, and `ProcessPayment` itself refuses to charge an order that is not `PROCESSING`.

## 9. Known limitations

- Payment, refund and notification are simulated (no real provider, no SES/SNS).
- Test behaviour is controlled by the optional `simulation` field in the order file. It would be removed in production.
- If a whole execution stops unexpectedly (for example it is stopped manually in the console) after `ClaimOrder`, the order stays `PROCESSING` and later uploads with the same orderId are ignored. A cleanup job for old `PROCESSING` orders would be needed.
- A rejected orderId cannot be reused (4.2).
- Stock is not reserved before payment, so in a race a customer can be charged and then refunded (Q5).
- Notifications with status `FAILED` are not resent automatically.
- Each order is limited to 50 items (DynamoDB transaction limit is 100 operations).
- No SQS buffer, so very large bursts rely on EventBridge retries (Q4).
- The report reads all orders of the day; at very high volume this should be replaced by counters.
- No authentication on who can upload orders, apart from IAM access to the bucket.

## 10. Repository structure

```
template.yaml                     SAM template (all AWS resources)
statemachines/
  order-processing.asl.json       order workflow (Amazon States Language)
  reporting.asl.json              scheduled reporting workflow
src/
  shared/python/orderlib/         Lambda layer: validation, pricing, DynamoDB helpers, errors
  functions/<name>/app.py         one folder per Lambda function
db/
  seed-data.json                  customers and products
  seed.py                         loads the seed data (optionally clears orders)
samples/orders/                   order files for the test scenarios
scripts/
  submit_order.py                 uploads order files to S3
  change_price.py                 changes a product price (T10)
  run_scenarios.py                runs all tests and writes docs/test-results.md
docs/test-results.md              test inputs, expected and actual results
tests/test_lambdas.py             local tests (moto, no AWS account needed)
```

EventBridge rule and Scheduler configuration: see `Events` of `OrderProcessingStateMachine` (rule `OrderFileUploaded`) and `ReportingStateMachine` (schedule `ReportSchedule`) in [template.yaml](template.yaml).
