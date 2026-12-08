# SFTP Global Accelerator IPv4 allowlist

This repository defines a small, IPv4-only AWS control that keeps an EC2
customer-managed prefix list populated with the IPv4 CIDRs published for
`GLOBALACCELERATOR`. One inbound TCP/22 security-group rule can then reference
that list instead of maintaining many direct CIDR rules by hand.

The safety policy is deliberately **append-only**: the Lambda may add a missing
published CIDR, but it never deletes an existing prefix-list entry. A CIDR that
is no longer in the AWS publication is reported as `RetainedNotInFeed` for human
review. Emergency revocation remains a separate, explicitly reviewed operation.

The repository stores Terraform and Python source. GitHub does not run the
service. An operator or approved internal pipeline runs Terraform with
credentials for the Shared File Services AWS account; Terraform creates the
resources and uploads the Lambda package into that account. Remote Terraform
state must use the team's existing approved backend.

Detailed handoff material:

- [Current implementation, AWS behavior, alerts, quota, and cost](docs/current-implementation.md)
- [Current roadblock, legacy-list evidence, hypotheses, and decision options](docs/roadblock-and-options.md)
- [Non-deployed reviewed-subset proof of concept](alternatives/scoped-subset/README.md)

## Manager briefing

### What problem are we solving?

The SFTP security group currently contains many individual IPv4 allowlist
rules. AWS can change the IPv4 ranges used by Global Accelerator, so a manually
maintained list can become stale. This solution creates one reusable IPv4
prefix list and a Lambda that compares it with AWS's current publication.

The expected result is:

- one controlled TCP/22 prefix-list reference on the approved SFTP security
  group;
- automatic addition of newly published Global Accelerator IPv4 CIDRs;
- no automatic deletion of access during the QA rollout;
- logs, metrics, and four actionable alarms for operations; and
- Terraform ownership of the infrastructure and IAM permissions.

This is not an SFTP server, a firewall appliance, or a replacement for Global
Accelerator. It only maintains the IPv4 source set used by an existing security
group rule.

### Current QA position

The last captured QA evidence showed the following. Treat this as the last
known state, not a fresh live inventory: the available AWS session credentials
expired before the current state could be queried again.

| Item | Last known QA evidence | Meaning |
|---|---:|---|
| Address family | IPv4 only | The supplied direct rules were IPv4 CIDRs; IPv6 is out of scope. |
| Published Global Accelerator CIDRs | 134 | The desired feed set captured during QA. This number can change. |
| Prefix-list maximum | 200 | Reserved capacity and SG quota weight, not the current populated count. |
| Prefix-list population | User reports the feed CIDRs are present | Obtain a fresh machine-readable AWS export before treating this as audited live evidence. |
| Existing direct inbound rules | about 38 | These remain in place during safe overlap. |
| Prefix-list attachment | Not completed | The manual attempt was rejected by the SG rule quota; no rule was replaced. |
| Terraform SG attachment | Disabled | `security_group_ids = []` and approval remains false in the safe QA configuration. |
| Automatic triggers | Disabled in the staged QA configuration | No unattended SNS/daily update should be assumed until a new plan/apply proves it. |
| Lambda write mode | It must have run in write mode to populate the list | The currently deployed environment and code hash still require a fresh live query. |

No AWS change is made merely by editing or pushing this repository. A reviewed
`terraform plan` and an authorized `terraform apply` are still required.

## Architecture

```mermaid
flowchart LR
    Repo["GitHub repository<br/>Terraform + Python"]
    Runner["Operator / approved<br/>internal Terraform runner"]
    AWSNotice["AWS-owned AmazonIpSpaceChanged<br/>SNS topic in us-east-1"]

    subgraph AWS["Shared File Services AWS account"]
        Daily["EventBridge daily fallback<br/>05:15 UTC"]
        Lambda["IPv4 reconciler Lambda<br/>concurrency = 1"]
        Prefix["EC2 customer-managed<br/>IPv4 prefix list"]
        SG["Existing SFTP security group<br/>inbound TCP/22 reference"]
        Logs["CloudWatch logs,<br/>metrics, and alarms"]
        AlertTopic["Existing responder<br/>SNS topic"]
    end

    Feed["AWS ip-ranges.json<br/>authoritative HTTPS feed"]

    Repo --> Runner
    Runner -->|terraform plan / apply| AWS
    AWSNotice -->|change wake-up| Lambda
    Daily -->|missed-event fallback| Lambda
    Lambda -->|download and validate| Feed
    Lambda -->|read; add missing CIDRs only| Prefix
    Prefix -->|one source reference| SG
    Lambda --> Logs
    Logs -->|alarm notification| AlertTopic
```

The runtime data path is inside AWS except for the Lambda HTTPS download of
AWS's public `ip-ranges.json`. GitHub is only source control. Terraform is the
deployment mechanism, not a continuously running AWS service.

## Runtime workflow

```mermaid
flowchart TD
    Trigger["SNS change notice or daily fallback"] --> Validate["Validate event and environment"]
    Validate --> Download["Download fixed AWS HTTPS feed"]
    Download --> Parse["Validate JSON; select only<br/>GLOBALACCELERATOR IPv4 CIDRs"]
    Parse --> Snapshot["Read one stable prefix-list version"]
    Snapshot --> Compare["Compare desired and current sets"]
    Compare --> Capacity{"Does current union desired<br/>fit max_entries?"}
    Capacity -->|No| Fail["Stop safely; Lambda error alarm"]
    Capacity -->|Yes| Dry{"Dry run?"}
    Dry -->|Yes| Report["Log plan and publish metrics"]
    Dry -->|No| Add["Add missing CIDRs in batches<br/>and verify every new version"]
    Add --> Retain["Keep all existing CIDRs;<br/>report non-feed entries"]
    Retain --> Report
    Report --> End["No automatic deletion"]
```

SNS is a prompt to check, not a trusted source of CIDRs. Lambda always downloads
the latest fixed HTTPS publication. The daily check covers a missed/delayed SNS
event and supplies the compliance heartbeat.

## Why the security-group attachment failed

`max_entries = 200` does **not** mean “the prefix list plus existing SG rules may
contain 200 items.” It defines the prefix list's capacity. AWS charges a security
group the full customer-managed prefix-list maximum whenever the SG references
that list, even if the list currently contains only 134 entries.

```text
Prefix-list reference charged to the SG      200
Existing direct inbound rules               + 38 (approximately)
                                             ----
Temporary migration requirement             ~238 inbound rule units
```

That is why the attachment can fail even though 134 + 38 is less than 200: AWS
uses **200 + 38**, not **134 + 38**. The usual default quota for inbound or
outbound rules per security group is 60. It is adjustable, but AWS also limits
the product of rules per security group and security groups per network
interface to 1,000.

Official references:

- [Customer-managed prefix-list quota weight](https://docs.aws.amazon.com/vpc/latest/userguide/work-with-cust-managed-prefix-lists.html)
- [Amazon VPC quotas](https://docs.aws.amazon.com/vpc/latest/userguide/amazon-vpc-limits.html)
- [Managed prefix-list concepts](https://docs.aws.amazon.com/vpc/latest/userguide/managed-prefix-lists.html)

### Recommended fix

Keep `max_entries = 200` for useful append-only headroom and request/confirm an
inbound-rules-per-security-group quota of **at least 250** in the QA Region.
Then preserve the direct rules, attach the populated prefix list, test SFTP and
VPC Flow Logs, and remove redundant direct rules only in a separate approved
change. The actual requirement must be recalculated from a fresh live rule
count before submitting or approving the quota request.

Why not simply shrink the list? A value near 160 might make the temporary total
about 198, but leaves only about 26 slots over the captured 134 ranges. Because
the safety policy retains old entries, that headroom can erode over time. A
smaller value is possible only if the team accepts tighter monitoring and more
frequent capacity changes. Splitting across several lists/security groups is a
more complex fallback, not the preferred design.

## AWS services and responsibility

| Component | Responsibility | What it does not do |
|---|---|---|
| EC2 customer-managed prefix list | Stores the reusable IPv4 source CIDRs. | It does not fetch the AWS feed or grant access until an SG references it. |
| Lambda | Validates the feed, finds missing CIDRs, adds/verifies them, and reports retained entries. | It cannot automatically remove an entry in this implementation. |
| AWS `AmazonIpSpaceChanged` SNS topic | Wakes Lambda soon after AWS republishes IP ranges. | Its payload is not used as the authoritative CIDR list. |
| EventBridge rule | Runs the same check daily at 05:15 UTC. | It does not edit the prefix list itself. |
| IAM | Limits Lambda to reading and, in write mode, modifying this one prefix list. | Dry-run mode omits the EC2 modify permission. |
| CloudWatch Logs | Stores structured reconciliation plans and verified updates. | Logs do not page responders by themselves. |
| CloudWatch custom metrics | Records missing CIDRs, retained CIDRs, capacity, and heartbeat. | A metric becomes a page only when an alarm is attached. |
| CloudWatch alarms | Notify operations about four actionable failure conditions. | `RetainedNotInFeed` intentionally has no paging alarm. |
| Responder SNS topic | Delivers alarm/recovery notifications to approved subscribers. | It is separate from AWS's IP-change topic. |
| Terraform archive provider | Creates the Lambda ZIP locally during planning/apply. | It is not an AWS runtime service. |

## Why there are four alarms

Four alarms cover four different failure modes. Combining them would make the
notification less useful; adding an alarm for every metric would create noise.

| Alarm | It fires when | Why it matters | First response |
|---|---|---|---|
| `*-lambda-errors` | Lambda returns an error. | Feed validation, permissions, EC2 state, networking, or capacity may have stopped the run. | Inspect the Lambda log for the failing invocation. |
| `*-drift` | A required published CIDR is still missing after a run. | A valid Global Accelerator source may not be allowed yet. | Compare `additions` in the log and verify dry-run/IAM/capacity. |
| `*-capacity` | Append-only union size reaches the configured percentage (default 85%). | A future CIDR cannot be added once the list is full. | Review retained entries and raise capacity only after checking SG quotas. |
| `*-heartbeat` | No completed daily check is observed within the evaluation window. | The schedule, invocation permission, or function may have silently stopped. | Check EventBridge, Lambda invocations, and trigger state. |

`RetainedNotInFeed` is still published and logged, but it is informational. In
an append-only design, retained CIDRs are expected until a human reviews them;
paging on every retained entry would create a permanently noisy alarm. The old
`RemovalBlocked` alarm was removed because automatic removal no longer exists.

In QA, alarm actions may be empty or triggers disabled. The alarm resources can
still exist so their logic is reviewable, but responders are not notified until
an approved SNS alarm topic and enabled triggers are applied.

## Repository map

```text
.
├── README.md
├── .gitignore
├── docs/
│   ├── current-implementation.md
│   └── roadblock-and-options.md
├── alternatives/
│   └── scoped-subset/           # non-deployed exact-match proposal
├── lambda/
│   └── reconciler.py
├── terraform/
│   ├── versions.tf
│   ├── variables.tf
│   ├── main.tf
│   ├── outputs.tf
│   ├── terraform.tfvars.example
│   └── .terraform.lock.hcl
└── tests/
    └── test_reconciler.py
```

This is intentionally compact. IAM, triggers, monitoring, and runtime resources
are in one `main.tf` because the module is small; splitting them would not change
the deployed architecture.

| File | What it contains |
|---|---|
| `lambda/reconciler.py` | Complete feed validation and append-only reconciliation runtime. |
| `terraform/versions.tf` | Terraform/provider versions and account-locked AWS providers. |
| `terraform/variables.tf` | Validated inputs; the address family is intentionally fixed to IPv4. |
| `terraform/main.tf` | Prefix list, Lambda package, IAM, triggers, optional SG rule, logs, metrics, and alarms. |
| `terraform/outputs.tf` | Prefix-list ID, Lambda name, SG rule IDs, and deployed dry-run flag. |
| `terraform/terraform.tfvars.example` | Safe unattached, read-only starting configuration. |
| `tests/test_reconciler.py` | Offline feed, event, planning, update, and metric tests using fakes. |
| `.gitignore` | Excludes credentials, local state, plans, caches, ZIPs, and local variable files. |
| `docs/current-implementation.md` | Detailed code/AWS explanation, alerts, quota math, and estimated cost. |
| `docs/roadblock-and-options.md` | Evidence and decision analysis for full-feed versus approved-subset behavior. |
| `alternatives/scoped-subset/` | Isolated, non-deployed exact-CIDR selector proposal; it never performs fuzzy matching or AWS writes. |

## Python function reference

| Function/type | Responsibility |
|---|---|
| `Plan` | Immutable missing additions, retained non-feed CIDRs, and required capacity percentage. |
| `Result` | Immutable remaining drift, retained count, desired count, and current count. |
| `audit` | Writes one sorted JSON event to CloudWatch Logs. |
| `download_feed` | Uses only the fixed AWS HTTPS URL, rejects redirects, times out, and limits the response to 16 MiB. |
| `parse_global_accelerator_ipv4` | Validates JSON/token/schema and returns canonical non-default `GLOBALACCELERATOR` IPv4 networks. |
| `batches` | Sorts additions and yields no more than 100 CIDRs per EC2 request. |
| `build_plan` | Calculates missing/retained CIDRs and fails before a write if the append-only union exceeds capacity. |
| `_snapshot` | Waits for a stable EC2 version and reads all entries at that exact version. |
| `_modify_and_verify` | Adds one current-version-guarded batch and verifies the entire next version; it has no removal path. |
| `_publish_metrics` | Sends drift, retained, capacity, and optional daily-heartbeat metrics. |
| `reconcile` | Reads, plans, optionally adds, verifies, and reports without deleting entries. |
| `validate_event` | Accepts only the exact daily event or SNS records from the configured AWS topic. |
| `_configuration` | Validates prefix-list ID, topic ARN, and strict `true`/`false` dry-run value. |
| `run` | Joins trigger validation, feed download/parsing, and reconciliation; tests inject fakes. |
| `handler` | Creates bounded-retry boto3 clients and returns the reconciliation result. |

## Terraform controls

| Input | QA guidance |
|---|---|
| `account_id` | Shared File Services account; the provider refuses another account. Keep the real value in uncommitted variables/backend configuration. |
| `region` | Region containing the SFTP SG and prefix list. The rule quota is regional. |
| `max_entries` | Prefix-list capacity **and full SG quota weight**. Keep 200 only with adequate SG quota. |
| `dry_run` | Start `true`; Lambda then has no EC2 modify permission. |
| `security_group_ids` | Keep empty until the list is populated, quota is approved, and source-IP behavior is proven. |
| `security_group_attachment_approved` | Explicit second gate for Terraform to create the TCP/22 reference. |
| `alarm_topic_arn` | Existing regional responder topic; Terraform requires its ARN before write mode, while confirmed subscriptions and delivery are an operational test. |
| `enable_triggers` | Keep false during controlled QA; enable only after manual verification. |
| `regional_sns_principal` | Set true for an opt-in deployment Region when AWS cross-Region SNS delivery requires the regional service principal; verify this before enabling triggers. |
| `capacity_alarm_percent` | Warns before append-only growth exhausts the list. |

The prefix-list `entry` block is ignored by Terraform after creation because
Lambda owns the entries. Terraform continues to own the list identity,
capacity, IAM, triggers, alarm definitions, and optional SG rule.

## Security and failure behavior

- IPv6 is excluded by design.
- AWS credentials, real account-specific variable files, Terraform state, and
  sensitive legacy exports are not committed.
- `allowed_account_ids` prevents applying to the wrong AWS account.
- Dry-run mode removes `ec2:ModifyManagedPrefixList` from the Lambda role.
- Write mode can modify exactly one Terraform-created prefix list.
- The fixed URL, redirect rejection, response limit, schema/token/CIDR checks,
  and non-empty result check validate the external feed.
- Lambda reserved concurrency of one and EC2 current-version updates prevent
  concurrent writers from silently overwriting each other.
- Capacity is checked before any write. Exhaustion fails without deletion.
- There is no `RemoveEntries` request path in the runtime.
- The SG rule needs both a non-empty approved SG set and the explicit approval
  flag, and cannot be created in dry-run mode.
- Write mode requires a configured existing alarm-topic ARN. Terraform cannot
  prove that subscriptions are confirmed, so alarm delivery must be tested.
- The existing direct rules remain the rollback path during migration.

Append-only retention is an explicit availability-over-revocation decision: a
withdrawn or mistakenly added CIDR remains authorized until reviewed manually.
Production promotion therefore requires documented risk acceptance and a
recurring review of `RetainedNotInFeed` and the exact retained CIDRs. If the
security policy requires immediate revocation, add a controlled exception
registry and an alarm for newly unreviewed retained entries before production;
do not silently switch the Lambda back to automatic deletion.

## QA-to-production rollout

1. Restore valid AWS read-only credentials and record the live account, Region,
   prefix-list version/count/max, Lambda environment, triggers, alarms, SG rule
   count, SG quota, and security groups attached to the ENI.
2. Run local tests, formatting, validation, and secret scanning. Review the full
   Terraform plan; do not apply from an unreviewed local variable file.
3. Keep `security_group_ids = []`, approval false, and triggers disabled. Apply
   the Lambda/prefix-list changes in dry-run and inspect its proposed additions.
4. Configure the approved responder topic, switch to write mode, and invoke the
   Lambda manually while the prefix list is unattached. Verify all feed CIDRs
   are present and no existing entry was removed.
5. Request/confirm the regional inbound SG rule quota (recommended minimum 250
   for the captured QA counts) and verify the rules-per-SG × SGs-per-ENI limit.
6. Confirm Global Accelerator client-IP behavior for this endpoint. Use VPC Flow
   Logs to prove which source address the SFTP backend security group sees.
7. Preserve the direct CIDR rules. Add the approved SG ID and set attachment
   approval true, then review/apply the new TCP/22 prefix-list rule.
8. Test allowed and denied SFTP paths and inspect VPC Flow Logs and alarms.
9. Enable the SNS and daily triggers only after the manual update is stable.
10. Remove redundant direct rules in a separate reviewed change with an explicit
    rollback window. Never combine initial attachment and legacy-rule deletion.

### Success criteria

- the live account/Region and Terraform plan are independently reviewed;
- the prefix list contains every current published Global Accelerator IPv4 CIDR;
- a run never sends `RemoveEntries`;
- the approved SG accepts the reference without quota errors;
- expected SFTP succeeds and an unapproved source is denied;
- VPC Flow Logs confirm the source-address assumption;
- all four alarms are tested or have documented evidence; and
- the old rules are retained until the new path is proven.

## Local verification

```bash
python3 -m unittest discover -s tests -v
python3 -m unittest discover -s alternatives/scoped-subset/tests -v
python3 -m compileall -q lambda tests alternatives/scoped-subset
terraform -chdir=terraform fmt -check
terraform -chdir=terraform init -backend=false
terraform -chdir=terraform validate
```

Tests use in-memory EC2 and CloudWatch fakes and do not contact or modify AWS.
No command in this repository automatically deploys or destroys resources.

## Rollback and emergency handling

During migration, restore/retain direct rules before removing the prefix-list
reference. To roll back the new reference, set `security_group_ids = []` and
apply, then disable triggers while retaining the prefix list and logs for
investigation.

If a retained CIDR must be revoked urgently, do not add automatic deletion back
to Lambda. Confirm the exact CIDR and access impact, preserve known-good SFTP
access, perform a separately approved one-time prefix-list change, and verify
the resulting version and Flow Logs. The next append-only run will not recreate
that CIDR unless it is still present in AWS's current publication.
