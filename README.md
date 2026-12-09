# SFTP Global Accelerator IPv4 allowlist

This repository defines a small, IPv4-only AWS control that keeps an EC2
customer-managed prefix list populated with the IPv4 CIDRs published for
`GLOBALACCELERATOR`. One inbound TCP/22 security-group rule can then reference
that list instead of maintaining many direct CIDR rules by hand.

The Lambda can maintain an **exact mirror**: it adds missing published CIDRs
first, verifies them, and then removes Lambda-owned CIDRs that are no longer in
the validated publication. Automatic removal has a separate Terraform flag,
defaults off, and is bounded by percentage and absolute-count safety limits.

The repository stores Terraform and Python source. GitHub does not run the
service. An operator or approved internal pipeline runs Terraform with
credentials for the Shared File Services AWS account; Terraform creates the
resources and uploads the Lambda package into that account. Remote Terraform
state must use the team's existing approved backend.

Detailed handoff material:

- [Manager presentation guide: current QA architecture, production rollout, and Lucidchart prompt](docs/manager-presentation-guide.md)
- [Tomorrow handoff: proven QA state, current behavior, and exact-mirror upgrade](docs/tomorrow-handoff.md)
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
- separately gated, bounded removal of withdrawn CIDRs;
- logs, metrics, and removal-aware alarms for operations; and
- Terraform ownership of the infrastructure and IAM permissions.

This is not an SFTP server, a firewall appliance, or a replacement for Global
Accelerator. It only maintains the IPv4 source set used by an existing security
group rule.

### Current QA position

The latest recorded QA session progressed beyond the earlier staged/dry-run
handoff. Treat this as recorded command-output evidence, not a fresh live
inventory. Re-run the read-only checks in the manager presentation guide before
describing it as current.

| Item | Last known QA evidence | Meaning |
|---|---:|---|
| Address family | IPv4 only | The supplied direct rules were IPv4 CIDRs; IPv6 is out of scope. |
| Published Global Accelerator CIDRs | 134 | The desired feed set captured during QA. This number can change. |
| Prefix-list maximum | 200 | Reserved capacity and SG quota weight, not the current populated count. |
| Prefix-list population | 134 captured; zero missing and zero extra | Recheck against the current AWS publication because the feed can change. |
| Existing direct inbound rules | about 38 | These remain in place during safe overlap. |
| Prefix-list attachment | Not completed | The manual attempt was rejected by the SG rule quota; no rule was replaced. |
| Terraform SG attachment | None | Recorded output was `security_group_rule_ids = {}`. |
| Lambda write/removal mode | Write mode; automatic removal enabled with 10 CIDR/10% limits | Recheck the deployed environment and code hash. |
| Automatic triggers | Enabled in the recorded Phase 4 apply | Recheck the SNS subscription, Lambda permission, and daily EventBridge rule. |
| DynamoDB baseline | Recorded present | One current token/digest/managed-CIDR item, not one row per invocation. |

No AWS change is made merely by editing or pushing this repository. A reviewed
`terraform plan` and an authorized `terraform apply` are still required. See
the manager presentation guide for the later evidence, repository/live alarm
mismatch, read-only verification commands, and production exit criteria.

## Architecture

```mermaid
flowchart LR
    Repo["GitHub repository<br/>Terraform + Python"]
    Runner["Operator / approved<br/>internal Terraform runner"]
    AWSNotice["AWS-owned AmazonIpSpaceChanged<br/>SNS topic in us-east-1"]

    subgraph AWS["Shared File Services AWS account"]
        Daily["EventBridge daily fallback<br/>05:15 UTC"]
        Lambda["IPv4 reconciler Lambda<br/>concurrency = 1"]
        State["DynamoDB publication<br/>token + digest watermark"]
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
    Lambda -->|read; add then guarded remove| Prefix
    Lambda -->|reject stale/replayed feed| State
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
    Parse --> Watermark["Reject stale token or<br/>conflicting feed digest"]
    Watermark --> Snapshot["Read one stable prefix-list version"]
    Snapshot --> Compare["Compare desired and current sets"]
    Compare --> Capacity{"Does current union desired<br/>fit max_entries?"}
    Capacity -->|No| Fail["Stop safely; Lambda error alarm"]
    Capacity -->|Yes| Dry{"Dry run?"}
    Dry -->|Yes| Report["Log plan and publish metrics"]
    Dry -->|No| Add["Add missing CIDRs in batches<br/>and verify every new version"]
    Add --> Guard{"Removal explicitly enabled<br/>and within both limits?"}
    Guard -->|No| Report
    Guard -->|Yes| Remove["Remove stale Lambda-owned CIDRs<br/>and verify every version"]
    Remove --> Exact["Require final set = AWS feed"]
    Exact --> Report
    Report --> End["Publish drift/removal metrics"]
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

Keep `max_entries = 200` for feed growth and add-before-remove headroom, and request/confirm an
inbound-rules-per-security-group quota of **at least 250** in the QA Region.
Then preserve the direct rules, attach the populated prefix list, test SFTP and
VPC Flow Logs, and remove redundant direct rules only in a separate approved
change. The actual requirement must be recalculated from a fresh live rule
count before submitting or approving the quota request.

Why not simply shrink the list? A value near 160 might make the temporary total
about 198, but leaves only about 26 spare slots over the captured 134 ranges.
A smaller value is possible only if the team accepts tighter monitoring and
more frequent capacity changes. Splitting across several lists/security groups is a
more complex fallback, not the preferred design.

## AWS services and responsibility

| Component | Responsibility | What it does not do |
|---|---|---|
| EC2 customer-managed prefix list | Stores the reusable IPv4 source CIDRs. | It does not fetch the AWS feed or grant access until an SG references it. |
| Lambda | Validates the feed, adds missing CIDRs, and optionally removes withdrawn Lambda-owned CIDRs within configured limits. | It cannot remove unknown/manual entries or bypass the safety gates. |
| DynamoDB | Stores the highest accepted feed token and SHA-256 digest for this prefix list. | It does not store the CIDR list or grant network access. |
| AWS `AmazonIpSpaceChanged` SNS topic | Wakes Lambda soon after AWS republishes IP ranges. | Its payload is not used as the authoritative CIDR list. |
| EventBridge rule | Runs the same check daily at 05:15 UTC. | It does not edit the prefix list itself. |
| IAM | Limits Lambda to reading and, in write mode, modifying this one prefix list. | Dry-run mode omits the EC2 modify permission. |
| CloudWatch Logs | Stores structured reconciliation plans and verified updates. | Logs do not page responders by themselves. |
| CloudWatch custom metrics | Records drift, extra CIDRs, executed/blocked removals, capacity, and heartbeat. | A metric becomes a page only when an alarm is attached. |
| CloudWatch alarms | Notify operations about errors, drift, capacity, heartbeat, blocked removals, and executed removals. | They do not modify the prefix list. |
| Responder SNS topic | Delivers alarm/recovery notifications to approved subscribers. | It is separate from AWS's IP-change topic. |
| Terraform archive provider | Creates the Lambda ZIP locally during planning/apply. | It is not an AWS runtime service. |

## Why there are six alarms

Six alarms cover distinct failure and destructive-change conditions.

| Alarm | It fires when | Why it matters | First response |
|---|---|---|---|
| `*-lambda-errors` | Lambda returns an error. | Feed validation, permissions, EC2 state, networking, or capacity may have stopped the run. | Inspect the Lambda log for the failing invocation. |
| `*-drift` | A required published CIDR is still missing after a run. | A valid Global Accelerator source may not be allowed yet. | Compare `additions` in the log and verify dry-run/IAM/capacity. |
| `*-capacity` | Current exact-mirror population reaches the configured percentage (default 85%). | A future add-before-remove update may not fit. | Review capacity and SG quotas. |
| `*-heartbeat` | No completed daily check is observed within the evaluation window. | The schedule, invocation permission, or function may have silently stopped. | Check EventBridge, Lambda invocations, and trigger state. |
| `*-removal-blocked` | Stale entries were found but deletion was disabled or exceeded a limit. | The prefix list is not an exact mirror and needs review. | Inspect proposed removals and the configured gates. |
| `*-removal-proposed` | A removal phase is about to start. | This audit metric is published before EC2 is modified and returns to OK on missing data so later proposals can notify again. Alarm evaluation and email delivery remain asynchronous. | Confirm the AWS publication and successful SFTP paths. |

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
| `lambda/reconciler.py` | Feed validation, rollback protection, and guarded exact-mirror reconciliation runtime. |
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
| `Publication` | Validated feed token, SHA-256 digest, and exact IPv4 CIDR set. |
| `Plan` | Immutable additions, removals, and final capacity percentage. |
| `Result` | Immutable remaining drift, extra/removed counts, gate status, and final counts. |
| `audit` | Writes one sorted JSON event to CloudWatch Logs. |
| `download_feed` | Uses only the fixed AWS HTTPS URL, rejects redirects, times out, and limits the response to 16 MiB. |
| `parse_global_accelerator_ipv4` | Validates JSON/token/schema and returns canonical non-default `GLOBALACCELERATOR` IPv4 networks. |
| `batches` | Sorts additions and yields no more than 100 CIDRs per EC2 request. |
| `validate_watermark` / `accept_publication` | Reject feed rollback or changed bytes under the same token and persist the accepted watermark. |
| `build_plan` | Calculates additions/removals and fails before a write unless the add-before-remove union fits. |
| `_snapshot` | Waits for a stable EC2 version and rejects entries not carrying the Lambda ownership description. |
| `_modify_and_verify` | Applies one current-version-guarded add or remove batch and verifies the complete next version. |
| `_publish_metrics` | Sends drift, removal, capacity, and optional daily-heartbeat metrics. |
| `reconcile` | Adds first, applies guarded removals, and requires exact equality after a successful write-mode run. |
| `validate_event` | Accepts only the exact daily event or SNS records from the configured AWS topic. |
| `_configuration` | Validates IDs, strict Boolean strings, removal limits, and the state-table name. |
| `run` | Joins trigger validation, feed download/parsing, and reconciliation; tests inject fakes. |
| `handler` | Creates bounded-retry boto3 clients and returns the reconciliation result. |

## Terraform controls

| Input | QA guidance |
|---|---|
| `account_id` | Shared File Services account; the provider refuses another account. Keep the real value in uncommitted variables/backend configuration. |
| `region` | Region containing the SFTP SG and prefix list. The rule quota is regional. |
| `max_entries` | Prefix-list capacity **and full SG quota weight**. Keep 200 only with adequate SG quota. |
| `dry_run` | Start `true`; Lambda then has no EC2 modify permission. |
| `automatic_removal_enabled` | Separate destructive-change gate; keep false through QA observation and enable only after proposed removals are reviewed. |
| `max_removal_percent` | Blocks an unexpectedly large feed shrink using the stable desired-feed size as denominator; default and maximum are 10%. |
| `max_removals_per_run` | Absolute deletion limit; default 10. |
| `security_group_ids` | Keep empty until the list is populated, quota is approved, and source-IP behavior is proven. |
| `security_group_attachment_approved` | Explicit second gate for Terraform to create the TCP/22 reference. |
| `alarm_topic_arn` | Existing regional responder topic; Terraform requires its ARN before write mode, while confirmed subscriptions and delivery are an operational test. |
| `enable_triggers` | Keep false during controlled QA; enable only after manual verification. |
| `regional_sns_principal` | Set true for an opt-in deployment Region when AWS cross-Region SNS delivery requires the regional service principal; verify this before enabling triggers. |
| `capacity_alarm_percent` | Warns before feed growth exhausts the list. |

The prefix-list `entry` block is ignored by Terraform after creation because
Lambda owns the entries. Terraform continues to own the list identity,
capacity, IAM, triggers, alarm definitions, and optional SG rule.

## Operator runbook: first deployment and invocation

### 1. Confirm Terraform ownership before applying

Run from the company repository with credentials for the Shared File Services
account. First confirm the account and caller:

```bash
aws sts get-caller-identity
```

Use the team's approved Terraform backend. If the prefix list, Lambda, role, or
alarms already exist in AWS but are not recorded in this Terraform state, stop.
Import/adopt the existing resources through the company process before applying.
Do not approve a plan that unexpectedly replaces the populated prefix list,
Lambda, security group, or another existing resource.

### 2. Create a private QA variables file

Do not commit real account IDs, topic ARNs, or security-group IDs. Start with:

```hcl
account_id = "REPLACE_WITH_SHARED_FILE_SERVICES_ACCOUNT"
region     = "REPLACE_WITH_QA_REGION"

name        = "sftp-global-accelerator-ipv4"
max_entries = 200

dry_run                   = true
automatic_removal_enabled = false
max_removal_percent       = 10
max_removals_per_run      = 10

enable_triggers                    = false
security_group_ids                 = []
security_group_attachment_approved = false
alarm_topic_arn                    = null

tags = {
  Environment = "qa"
  Service     = "shared-file-services"
}
```

This first phase is read-only, has no automatic invocations, and creates no SG
attachment.

### 3. Initialize, validate, plan, and apply the read-only phase

```bash
terraform -chdir=terraform init
terraform -chdir=terraform fmt -check
terraform -chdir=terraform validate
terraform -chdir=terraform plan -var-file=qa.tfvars -out=qa.tfplan
terraform -chdir=terraform apply qa.tfplan
```

Before `apply`, confirm the plan targets the expected account/Region, keeps
`security_group_ids` empty, leaves triggers disabled, and does not replace an
existing populated prefix list.

### 4. Invoke Lambda manually in dry-run

Get the deployed function name:

```bash
terraform -chdir=terraform output -raw lambda_name
```

Invoke it with the exact daily-compliance event, replacing the placeholders:

```bash
aws lambda invoke \
  --region REPLACE_WITH_QA_REGION \
  --function-name REPLACE_WITH_LAMBDA_NAME \
  --cli-binary-format raw-in-base64-out \
  --payload '{"trigger":"daily-compliance"}' \
  /tmp/sftp-ga-dry-run.json

python3 -m json.tool /tmp/sftp-ga-dry-run.json
```

Expected dry-run behavior:

- downloads the fixed AWS `ip-ranges.json` URL;
- selects exact IPv4 records tagged `GLOBALACCELERATOR`;
- reads but does not modify the prefix list;
- does not write the DynamoDB watermark;
- logs the exact proposed additions and removals; and
- returns counts such as `remaining_drift`, `extra_count`, `removed_count`,
  `removal_blocked`, `desired_count`, and `current_count`.

If the list is empty, `remaining_drift` should approximately equal the current
published GA IPv4 count. If the list already matches, it should be zero. A
nonzero `extra_count` means the list contains CIDRs absent from the current feed.

Inspect the structured logs:

```bash
aws logs tail "/aws/lambda/REPLACE_WITH_LAMBDA_NAME" \
  --region REPLACE_WITH_QA_REGION \
  --since 30m
```

### 5. Enable additions, but keep removal and triggers disabled

After reviewing the dry-run plan, configure the confirmed responder topic and
change only these values:

```hcl
dry_run                   = false
automatic_removal_enabled = false
enable_triggers            = false
alarm_topic_arn            = "REPLACE_WITH_APPROVED_RESPONDER_TOPIC_ARN"
```

Create a new saved plan, review it, apply it, and invoke Lambda manually again.
The IAM role now receives `ec2:ModifyManagedPrefixList` for only this prefix
list. Lambda adds missing CIDRs, verifies every new EC2 version, and establishes
the DynamoDB feed/ownership baseline. It does not remove extra entries.

Expected successful baseline result:

- all published GA IPv4 CIDRs are present;
- `remaining_drift = 0` when there are no extra entries;
- `removed_count = 0`; and
- the prefix list remains unattached because `security_group_ids = []`.

If extra CIDRs exist on this first baseline run, removal remains blocked. Review
them individually. Unknown/manual exceptions must be moved to a separate
prefix list or SG rule; they are not silently adopted or deleted.

### 6. Enable guarded removal only after reviewing the baseline

When the owner approves exact mirroring, change:

```hcl
automatic_removal_enabled = true
```

Keep the default limits unless a separately reviewed change approves different
values. Plan/apply and manually invoke again. Lambda will:

1. add and verify every missing CIDR;
2. publish the removal-proposed audit metric;
3. remove only previously tracked Lambda-managed CIDRs absent from the feed;
4. block removal when either limit is exceeded; and
5. verify the final prefix-list set exactly matches the publication.

`RemovalProposed` alarm evaluation and email delivery are asynchronous. The
Lambda publishes the metric before the EC2 removal request, but an email is not
guaranteed to arrive before the change completes.

### 7. Enable automatic checks

Only after the manual add/remove runs are verified, set:

```hcl
enable_triggers = true
```

After the reviewed apply:

- the AWS-owned `AmazonIpSpaceChanged` SNS topic invokes Lambda when AWS
  republishes its IP ranges; and
- EventBridge invokes the same Lambda daily at 05:15 UTC as a fallback.

Both triggers use the deployed `DRY_RUN` and removal settings. An event cannot
override them.

### 8. Attach the prefix list separately

Automatic synchronization and SG attachment are different changes. Keep the
existing direct rules during validation. After the inbound-rule quota is high
enough and Flow Logs confirm the source-address assumption, set the approved SG
IDs and attachment gate in a separate plan:

```hcl
security_group_ids                 = ["REPLACE_WITH_APPROVED_SG_ID"]
security_group_attachment_approved = true
```

With `max_entries = 200` and approximately 38 existing direct rules, temporary
overlap needs roughly 238 inbound-rule quota units; the current recommendation
is at least 250 after verifying the live count and regional quota.

## Security and failure behavior

- IPv6 is excluded by design.
- AWS credentials, real account-specific variable files, Terraform state, and
  sensitive legacy exports are not committed.
- `allowed_account_ids` prevents applying to the wrong AWS account.
- Dry-run mode removes `ec2:ModifyManagedPrefixList` from the Lambda role.
- Write mode can modify exactly one Terraform-created prefix list.
- DynamoDB stores one conditional token/digest watermark so an older or
  conflicting publication cannot drive removals.
- The fixed URL, redirect rejection, response limit, schema/token/CIDR checks,
  and non-empty result check validate the external feed.
- Lambda reserved concurrency of one and EC2 current-version updates prevent
  concurrent writers from silently overwriting each other.
- Capacity is checked before any write. Every missing CIDR is added and verified
  before the first removal.
- Removal requires `automatic_removal_enabled = true`, remains within both
  configured limits, and applies only to entries carrying the Lambda ownership
  description. Every batch uses `CurrentVersion` and full-set verification.
- The SG rule needs both a non-empty approved SG set and the explicit approval
  flag, and cannot be created in dry-run mode.
- Write mode requires a configured existing alarm-topic ARN. Terraform cannot
  prove that subscriptions are confirmed, so alarm delivery must be tested.
- The existing direct rules remain the rollback path during migration.

Automatic removal is an availability-sensitive decision: a valid AWS feed
withdrawal becomes an access revocation. Keep approved non-feed exceptions in a
separate prefix list or SG rule; this mirror intentionally rejects unknown
entries instead of deleting them.

## QA-to-production rollout

1. Restore valid AWS read-only credentials and record the live account, Region,
   prefix-list version/count/max, Lambda environment, triggers, alarms, SG rule
   count, SG quota, and security groups attached to the ENI.
2. Run local tests, formatting, validation, and secret scanning. Review the full
   Terraform plan; do not apply from an unreviewed local variable file.
3. Keep `security_group_ids = []`, approval false, automatic removal false, and
   triggers disabled. Apply in dry-run and inspect additions and removals.
4. Configure the approved responder topic, switch to write mode, and invoke the
   Lambda manually while the prefix list is unattached. Verify all feed CIDRs
   are present and classify every extra entry.
5. Request/confirm the regional inbound SG rule quota (recommended minimum 250
   for the captured QA counts) and verify the rules-per-SG × SGs-per-ENI limit.
6. Confirm Global Accelerator client-IP behavior for this endpoint. Use VPC Flow
   Logs to prove which source address the SFTP backend security group sees.
7. Preserve the direct CIDR rules. Add the approved SG ID and set attachment
   approval true, then review/apply the new TCP/22 prefix-list rule.
8. Test allowed and denied SFTP paths and inspect VPC Flow Logs and alarms.
9. After an observation window, enable automatic removal with reviewed limits,
   invoke manually, and verify the exact set and removal notification.
10. Enable the SNS and daily triggers only after the manual update is stable.
11. Remove redundant direct rules in a separate reviewed change with an explicit
    rollback window. Never combine initial attachment and legacy-rule deletion.

### Success criteria

- the live account/Region and Terraform plan are independently reviewed;
- the prefix list contains every current published Global Accelerator IPv4 CIDR;
- a successful removal-enabled run ends with exactly the current feed CIDRs;
- the approved SG accepts the reference without quota errors;
- expected SFTP succeeds and an unapproved source is denied;
- VPC Flow Logs confirm the source-address assumption;
- all six alarms are tested or have documented evidence; and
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

For an incorrect automatic removal, disable triggers and automatic removal,
restore the previous managed-prefix-list version through the approved EC2
rollback procedure, confirm known-good SFTP access, and inspect the feed token,
digest, Lambda logs, and Flow Logs before resuming. A restored CIDR that is not
in the current feed will be proposed for removal again, so keep removal disabled
until the incident is resolved.
