# Current implementation: code, AWS behavior, alerts, quota, and cost

## Executive summary

The current solution creates one customer-managed IPv4 prefix list and a Lambda
that compares it with AWS's public `ip-ranges.json` publication. The Lambda
selects every exact IPv4 record whose service is `GLOBALACCELERATOR`, adds any
missing CIDRs, and can remove withdrawn Lambda-owned CIDRs after every update is
verified. Removal is independently gated and bounded. It does not inspect or
rewrite individual CIDR rules already in an SFTP security group.

The prefix list is populated according to the user's current confirmation. The
attempt to reference it from the QA SFTP security group failed because AWS
charges the security group the list's full `max_entries = 200`, not its roughly
134 populated entries. The rejected attachment did not replace or delete a
security-group rule.

This document distinguishes repository behavior, last captured AWS evidence,
and facts that still require a fresh live query. Repository changes alone do
not modify AWS; a reviewed Terraform apply is required.

> **Public-repository review:** this document intentionally omits account IDs,
> resource IDs, email addresses, and actual exception CIDRs, but it still
> describes environment counts, migration status, and security-policy
> hypotheses. Confirm that this operational detail is approved for a public
> repository; otherwise move the environment-specific sections to the private
> ticket/runbook.

## What the Global Accelerator IP ranges are

AWS publishes a machine-readable inventory at
[`ip-ranges.json`](https://ip-ranges.amazonaws.com/ip-ranges.json). Records
tagged `GLOBALACCELERATOR` describe public IPv4 blocks AWS associates with the
Global Accelerator service. They are AWS service ranges, not a list of approved
SFTP customers and not automatically a list of addresses dedicated to this one
accelerator.

Global Accelerator provides static anycast entry addresses and carries traffic
over the AWS network toward configured endpoints. What source address the
backend security group observes depends on endpoint type and client-IP
preservation. If the backend sees original client addresses, Global Accelerator
service ranges may be the wrong SG source. If it sees accelerator infrastructure
addresses, some or all of the service ranges may be relevant. Endpoint
configuration and VPC Flow Logs must prove this before replacing legacy rules.

The code intentionally does not interpret numerical similarity. Two adjacent
CIDRs or CIDRs sharing several octets are not evidence that both belong to the
same accelerator, customer, geography, or trust policy.

## What was built in the repository

```text
GitHub source
  ├── Terraform: creates and configures AWS resources
  ├── Python: performs reconciliation inside Lambda
  └── Tests: exercise feed validation and mocked EC2 updates

Approved terraform apply
  └── Shared File Services AWS account
      ├── customer-managed IPv4 prefix list
      ├── reconciliation Lambda and least-privilege IAM role
      ├── DynamoDB publication watermark and managed-CIDR ownership set
      ├── CloudWatch log group, custom metrics, and alarms
      ├── optional AWS IP-change SNS subscription
      ├── disabled-by-default daily EventBridge rule
      └── optional, separately gated TCP/22 SG reference
```

GitHub and Terraform do not run continuously in AWS. Terraform packages the
Python file and uploads it to Lambda. Lambda is the runtime component. Terraform
state must use the organization's approved backend; this module does not create
a state bucket.

## Who changes dry-run versus write mode?

The invoker does not choose. SNS, EventBridge, and a manual Lambda invocation
all run the same deployed configuration. Terraform sets the Lambda `DRY_RUN`
environment variable and its IAM policy:

- `dry_run = true`: the function reports drift and IAM contains no
  `ec2:ModifyManagedPrefixList` permission;
- `dry_run = false`: an approved Terraform apply adds that permission and the
  function may modify only the Terraform-created prefix list; and
- `automatic_removal_enabled = true`: a second explicit gate permits bounded
  removals. Write mode alone can add, but does not authorize removals.

Changing a local `.tfvars` file does nothing to AWS until an authorized
Terraform plan/apply updates the deployed function and role.

## Exact code path

1. `validate_event` accepts only the configured AWS SNS topic or the exact daily
   compliance event.
2. `download_feed` downloads only the fixed HTTPS URL, rejects redirects, uses
   a timeout, and caps the response at 16 MiB.
3. `parse_global_accelerator_ipv4` validates the JSON publication and token,
   ignores IPv6 and other AWS services, and returns every exact canonical IPv4
   CIDR tagged `GLOBALACCELERATOR`.
4. `_snapshot` reads one stable prefix-list version and all entries attached to
   that version.
5. DynamoDB rejects a feed token older than the highest accepted publication or
   different bytes under the same token, and records which exact CIDRs this
   control has adopted so a copied description cannot authorize deletion.
6. `build_plan` calculates:
   - `additions = published - current`;
   - `removals = current - published`; and
   - utilization of `current ∪ published` against `max_entries`.
7. In dry-run mode, Lambda logs and reports the plan but its IAM role has no EC2
   modify permission.
8. In write mode, `_modify_and_verify` sends additions in batches of at most 100
   with `CurrentVersion`, waits for the next version, and verifies the complete
   entry set.
9. If automatic removal is enabled and both limits allow it, Lambda removes
   stale Lambda-owned entries in verified batches. `{A, B, C}` changing to
   `{A, B, D}` produces `{A, B, D}`.
10. `_publish_metrics` records exact drift, extra entries, executed/blocked
   removals, capacity utilization, and the daily heartbeat.

The Lambda modifies only its one prefix list. It never compares the feed with
direct rules in every SG, never converts direct rules, and never deletes legacy
SG rules.

## What attaching the prefix list changes

Before attachment, the populated list grants no traffic by itself. Attachment
creates one new inbound TCP/22 SG rule whose source is the prefix list. Every
CIDR in the current list then becomes an allowed source for that rule. A later
prefix-list addition becomes effective for every referencing SG without another
SG edit.

The rollout keeps the direct rules during testing. Removing them is a separate
change after SFTP and Flow Log validation. The current Terraform blocks an
attachment while dry-run is enabled, while the list is empty, or without the
explicit approval flag.

## Current QA evidence and unknowns

| Claim | Evidence status |
|---|---|
| IPv4-only implementation | Confirmed by repository code and tests. |
| Prefix list contains the current feed set | User-confirmed in the current conversation; requires a fresh read-only AWS export for audit evidence. |
| Captured desired count was about 134 | Confirmed by the saved feed/test history; the live AWS publication can change. |
| Prefix-list maximum is 200 | Confirmed by captured Terraform/AWS evidence. |
| QA SG had about 37–38 direct rules | Confirmed by the supplied console export; recalculate live before quota work. |
| Prefix-list SG attachment failed | Confirmed by the reported AWS quota error. |
| Existing SG rules were deleted | No; the attachment failed and Terraform did not own the direct rules. |
| Automatic triggers are currently disabled | Shown in the last captured state; verify live before relying on it. |
| Deployed Lambda exactly matches current GitHub | Unknown until code hash/environment are queried with fresh credentials. |
| Guarded automatic removal is deployed/enabled | No; this repository change still requires a reviewed plan/apply, and its default is disabled. |
| Current SG inbound-rule quota | Unknown; this is the immediate quota fact needed. |

## The quota calculation

AWS documents that a reference to a customer-managed prefix list consumes the
list's full maximum against the referencing resource's quota. Population does
not change that weight.

```text
Prefix-list max_entries / SG weight       200
Existing direct QA inbound rules         +38 approximately
                                         ----
Temporary overlap requirement            238 approximately
Recommended request with small margin    250 minimum
```

Raising the quota does not itself add access and does not incur a per-rule fee.
It only makes the attachment possible. The access change occurs when the new
TCP/22 prefix-list rule is actually created.

Also confirm the AWS rule that the product of rules per security group and
security groups attached per network interface remains within the applicable
quota. See [Amazon VPC quotas](https://docs.aws.amazon.com/vpc/latest/userguide/amazon-vpc-limits.html)
and [managed prefix-list rules](https://docs.aws.amazon.com/vpc/latest/userguide/managed-prefix-lists.html).

## What the email subscriber receives

The supplied evidence showed a confirmed email subscriber on the existing
responder topic with no subscription filter. That address receives every
message published to the shared topic, including other systems using it.

The current repository defines six project alarms:

| Alarm | Transition to `ALARM` means | Expected operator action |
|---|---|---|
| Lambda errors | A reconciliation invocation raised an error. | Inspect the Lambda log. |
| Drift | A required selected CIDR is still missing after a run. | Check dry-run, IAM, EC2 state, and capacity. |
| Capacity | The current population is at least 85% of maximum. | Review feed growth and quota before resizing. |
| Heartbeat | A daily completion was not observed in the expected window. | Check EventBridge, Lambda permission, and trigger state. |
| Removal blocked | Proposed removals were disabled or exceeded a limit. | Review the feed and proposed removals before changing gates. |
| Removal proposed | A removal phase is about to start. | Confirm the feed and SFTP health. The metric is published before EC2 is modified, but alarm evaluation and email delivery are asynchronous. Missing data returns this alarm to OK so a later proposal can create a new transition. |

The topic is configured for both `ALARM` and `OK` state changes. It does not send
an email for every successful synchronization. The heartbeat alarm's actions
are disabled while automatic triggers are disabled.

Automatic removal favors current-feed accuracy but can revoke access. It is
disabled by default, rejects unknown/manual or untracked entries, requires spare
add-before-remove capacity, and stops when either removal limit is exceeded.
Approved non-feed exceptions belong in a separate list or SG rule.

The AWS-owned `AmazonIpSpaceChanged` SNS topic is different: it wakes Lambda
when enabled. It does not deliver the responder email.

## Estimated monthly AWS cost in `us-east-1`

This is an engineering estimate, not a bill. AWS free-tier usage is shared
across the account, and enterprise pricing or other workloads may consume it.
The estimate assumes one daily run, occasional AWS feed-change runs, seven custom
metric series, six standard alarms, 256 MiB Lambda memory, tiny logs, no NAT
gateway, and the existing alert topic.

| Component | Expected incremental cost | Basis |
|---|---:|---|
| Customer-managed prefix list | $0 | AWS states there is no additional prefix-list charge. Capacity affects quota, not price. |
| SG quota increase and SG reference | $0 | No per-rule or quota-increase fee. |
| Lambda requests/compute | Usually $0; less than a few cents without free tier | At 30 daily runs, even every run consuming the full 180-second timeout is about 1,350 GB-seconds, approximately $0.023 before free tier; normal runs should be much shorter. |
| Seven CloudWatch custom metrics | $0 if account free allowance remains; otherwise about $0.09/month at one publishing hour per day | First 10 custom metrics are in the CloudWatch free tier; paid first tier is $0.30 per metric-month and prorated by each hour in which data is sent. |
| Six standard CloudWatch alarms | $0 if account free allowance remains; otherwise about $0.60/month | First 10 standard alarm metrics are in the free tier; paid rate is $0.10 per alarm metric-month. |
| DynamoDB watermark item | Normally $0 or negligible | One small pay-per-request item is read per run and written only in write mode; PITR storage is negligible at this size. |
| CloudWatch Logs | Normally $0 at this volume | First 5 GB is included account-wide; paid examples use $0.50/GB ingestion and $0.03/GB-month archive storage in `us-east-1`. |
| SNS alert email | Normally $0 | First 1,000 email deliveries and 1 million requests per month are free account-wide; beyond that email delivery is $2 per 100,000. |
| EventBridge scheduled rule | Effectively $0 at about 30 events/month | The event volume is negligible; confirm against the account's EventBridge usage and pricing. |
| Terraform/archive provider | $0 AWS runtime cost | Runs on the operator or internal runner. Existing remote-state costs are outside this module. |

If the CloudWatch free allocations are already consumed, the expected direct
steady-state estimate at roughly one run per day is approximately
**$0.69–$0.78 per month**, plus negligible logs/SNS/Lambda/DynamoDB usage. If
the allocations remain available, the incremental bill can be approximately
**$0**. Raising the SG quota from its current value to 250 does not change this
estimate.

Official pricing references:

- [CloudWatch pricing](https://aws.amazon.com/cloudwatch/pricing/)
- [Lambda pricing](https://aws.amazon.com/lambda/pricing/)
- [SNS pricing](https://aws.amazon.com/sns/pricing/)
- [EventBridge pricing](https://aws.amazon.com/eventbridge/pricing/)
- [AWS announcement: no additional prefix-list charge](https://aws.amazon.com/about-aws/whats-new/2022/06/amazon-virtual-private-cloud-vpc-customer-managed-prefix-lists-additional-regions/)

Global Accelerator's existing accelerator/hour and data-transfer charges are
not created by this repository and are not included. VPC Flow Logs can also
have separate ingestion/storage costs; this module does not create them.
