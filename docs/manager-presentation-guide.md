# Manager presentation guide: QA state, architecture, and production plan

Prepared for the December 9, 2026 discussion. This is the canonical briefing
for the **latest recorded QA session**. It explains the captured command output,
the design choices, the repository, and the proposed production rollout. It is
not a fresh AWS inventory: re-run the read-only checks before describing the
recorded state as the live state.

## The 60-second explanation

We replaced manual maintenance of AWS Global Accelerator IPv4 CIDRs with a
small AWS control. A Lambda function reads AWS's official IP publication,
selects only `GLOBALACCELERATOR` IPv4 CIDRs, compares that desired set with an
EC2 customer-managed prefix list, adds missing CIDRs, and removes withdrawn
Lambda-owned CIDRs only within strict safety limits.

AWS can invoke the Lambda in two ways: immediately from the AWS-owned
`AmazonIpSpaceChanged` SNS topic when AWS republishes its ranges, and once a
day at 05:15 UTC as a fallback. DynamoDB remembers the accepted publication
identity and the CIDRs owned by the automation. CloudWatch records every run
and raises operational alarms through a separate responder SNS topic.

The latest recorded QA session demonstrated the synchronization control. It
did **not** demonstrate the network cutover: Terraform reported no TCP/22
security-group rule for the prefix list, so the existing direct
security-group CIDR rules still controlled SFTP access. Production needs a
separately reviewed SG attachment after quotas, source-IP behavior, alarms,
and rollback have been verified.

## Latest recorded QA state

The latest recorded QA session showed the following. These values supersede
the earlier staged/dry-run handoff, but they still require a fresh read-only
query before the meeting:

| Item | Captured QA state | Meaning |
|---|---|---|
| Address family | IPv4 only | IPv6 is intentionally out of scope. |
| Desired AWS feed set | 134 CIDRs | The count can change whenever AWS republishes the feed. |
| Prefix-list contents | 134 CIDRs | The last verified run found an exact match. |
| Missing CIDRs | 0 | Nothing from the selected feed was absent. |
| Extra CIDRs | 0 | Nothing stale or unknown was present at that time. |
| Lambda mode | `dry_run=false` | The function has permission to update its one prefix list. |
| Automatic removal | enabled | Withdrawn, Lambda-owned CIDRs may be removed within both limits. |
| Removal limits | at most 10 CIDRs and at most 10% | Either limit blocks an unexpectedly large deletion. |
| Automatic triggers | enabled | AWS SNS and the daily EventBridge rule can invoke Lambda. |
| Daily schedule | 05:15 UTC | This is one run per day, not a continuously running process. |
| DynamoDB baseline | present | The accepted feed token, digest, and managed CIDRs were recorded. |
| Terraform SG rule | none | `security_group_rule_ids = {}`; the prefix list has no traffic effect from this module. |
| Existing SFTP rules | retained | They remain the current network access and rollback path. |

The recorded Phase 4 apply reported `2 added, 2 changed, 0 destroyed`. The
recorded Terraform state also showed the AWS IP-change Lambda subscription with
`pending_confirmation=false` and the matching Lambda invoke permission. Record
the account, Region, state/workspace, code hash, and command output when these
facts are rechecked.

### What the Lambda does when invoked

1. It accepts only the configured AWS SNS event or the exact daily event.
2. It downloads the fixed AWS HTTPS URL, not an arbitrary URL from an event.
3. It validates the JSON, publication token, SNS checksum when applicable, and
   canonical CIDR format.
4. It selects only records whose service is `GLOBALACCELERATOR` and whose
   address family is IPv4.
5. It checks DynamoDB to reject an older publication or changed data using the
   same publication token.
6. It reads one stable EC2 prefix-list version.
7. It calculates set differences:
   `additions = desired - current` and `removals = current - desired`.
8. It verifies capacity and adds missing CIDRs before considering removals.
9. It removes only entries previously recorded as Lambda-managed, and only
   when the absolute and percentage limits both allow it.
10. It verifies each EC2 version and requires the final set to equal the AWS
    feed after an unblocked write-mode run.
11. It saves the current publication/ownership baseline and publishes metrics.

This is not a blind file copy. A set comparison produces the same intended
end state while permitting capacity checks, ownership checks, version locking,
add-before-remove ordering, bounded deletion, and verification.

## Why we chose this architecture

### EC2 customer-managed prefix list

The prefix list is one reusable network object containing the approved IPv4
source ranges. A security group can reference it with one TCP/22 rule instead
of managing many direct CIDR rules. The list itself grants no access; it only
becomes an enforcement source after a security group references it.

### Lambda

Lambda is a good fit because reconciliation is short and event-driven. There
is no server to patch or continuously operate. Reserved concurrency is one so
the SNS and daily paths cannot modify the list simultaneously.

### Two triggers

The AWS-owned SNS topic provides a prompt response after AWS changes the IP
publication. The daily EventBridge rule provides independent coverage if an
SNS event is delayed or missed and supplies the daily heartbeat metric. Both
invoke the same code and neither can override the deployed safety settings.

### DynamoDB

DynamoDB is the Lambda's persistent safety memory. It is not temporary, it is
not deleted after a run, and it is not what grants network access.

Three different things have three different jobs:

| Thing | Where it lives | What it answers |
|---|---|---|
| AWS publication `syncToken` | AWS feed and DynamoDB | "Is this AWS publication newer than the last one we accepted?" |
| Active CIDR entries | EC2 customer-managed prefix list | "Which source networks are currently in the reusable network list?" |
| Token, feed hash, and `managed_cidrs` | One persistent DynamoDB item | "Is the feed fresh and which desired entries has this control adopted as its managed set?" |

CIDRs do not receive individual IDs from DynamoDB. Lambda discovers a new CIDR
by comparing the current AWS feed with the current EC2 prefix list:

In the examples below, `A`, `B`, and `C` each stand for one complete IPv4 CIDR.

```text
desired CIDRs from AWS feed = {A, B, C}
current CIDRs in EC2 list   = {A, B}

additions = desired - current = {C}
```

The AWS `syncToken` identifies the complete feed publication, not CIDR `C`.
DynamoDB remembers the highest accepted token so an older publication cannot
later undo a newer result.

#### Example across three Lambda runs

**Run 1 — establish the baseline**

```text
AWS feed token 100: {A, B}
EC2 prefix list:    {A, B}
DynamoDB after run: token=100, hash=<hash of feed 100>, managed={A, B}
```

**Run 2 — AWS adds a CIDR**

```text
AWS feed token 101: {A, B, C}
EC2 prefix list:    {A, B}
Lambda calculates:  additions={C}, removals={}
```

Lambda sees that token 101 is newer than token 100, adds and verifies `C` in
EC2, and finishes with token 101 and `managed={A,B,C}` in the same DynamoDB
item. Internally this is a two-stage state write:

1. Before EC2 reconciliation, Lambda accepts token 101 and its SHA-256 while
   preserving the prior `managed={A,B}`.
2. After reconciliation, Lambda saves the final `managed={A,B,C}` set.

If the EC2 update fails between those writes, the newer accepted token/hash can
remain with the old managed set. A same-token retry is permitted only when the
downloaded feed has the same hash, allowing the operation to resume safely.

**Run 3 — AWS withdraws a CIDR**

```text
AWS feed token 102: {A, C}
EC2 prefix list:    {A, B, C}
Lambda calculates:  additions={}, removals={B}
```

Before deleting `B`, Lambda checks that `B` appears in DynamoDB's prior
`managed_cidrs` and that the removal is within both safety limits. If those
checks pass, it removes and verifies `B`. As in Run 2, it first accepts token
102 while preserving the old managed set, then saves `managed={A,C}` after the
reconciliation finishes.

`managed_cidrs` means the desired feed CIDRs the control has adopted. That can
include a correctly described desired CIDR that was already present during the
first write-mode baseline; it is not limited to CIDRs physically inserted by a
particular Lambda invocation.

#### What is actually stored

There is **one current item keyed by the EC2 prefix-list ID**, similar to:

```json
{
  "prefix_list_id": "pl-example",
  "token": 102,
  "sha256": "hash-of-the-accepted-aws-publication",
  "managed_cidrs": ["192.0.2.0/24", "203.0.113.0/24"]
}
```

After five runs there are not five application items. A normal write-mode run
can perform two conditional `PutItem` operations under the same
`prefix_list_id` key: first accept the token/hash while preserving prior
ownership, then save the post-reconciliation managed set. Dry-run performs no
DynamoDB write. Point-in-time recovery can restore earlier table data, and
CloudWatch Logs provide the run-by-run audit trail, but normal Lambda reads use
the one current item.

#### What happens if DynamoDB is deleted

- If the **entire table** is deleted, Lambda's first DynamoDB read fails with a
  table-not-found error. The invocation stops before reconciliation and the
  Lambda-errors alarm should detect the failure. The table does not recreate or
  delete itself during an invocation.
- If the **single state item** is deleted but the table remains, Lambda has no
  previous token or managed-set baseline. In dry-run it writes nothing. On the
  next write-mode run, the current code first recreates the token/hash item and
  then reads EC2. If an EC2 entry fails the ownership-description check, the run
  stops at that point. If the snapshot passes, Lambda can add missing desired
  CIDRs, but it blocks every removal because there was no prior
  `managed_cidrs` set. It then saves the current desired publication as the new
  managed set.
- Any pre-existing extra CIDRs are not adopted by that automatic re-baseline.
  They remain in EC2 but outside `managed_cidrs`, so later automatic runs keep
  blocking their deletion. State must be restored/explicitly repaired or those
  extras must be handled through an approved manual recovery.
- Operationally, if the item disappears, pause the triggers or return to
  dry-run before recovery. Restore/review the state and EC2 entries rather than
  relying on the automatic re-baseline without understanding the extras.
- Terraform creates the table and point-in-time recovery is enabled. The
  checked-in resource does not currently enable DynamoDB deletion protection,
  so adding it is a reasonable production-hardening decision.

The short version is: **EC2 stores the working CIDR list; DynamoDB remembers
which AWS publication and automation-managed set made that list trustworthy.**

### Terraform and IAM

Terraform creates and configures the AWS resources. Terraform does not remain
running in AWS and does not invoke Lambda every day. After an approved apply,
AWS services run the workflow automatically.

IAM gives Lambda read access to the exact prefix list and state table. In write
mode it gains `ec2:ModifyManagedPrefixList` for that prefix list and `PutItem`
for its state item. The role does not grant broad security-group modification.
The optional SG rule is created by Terraform, not by Lambda.

### CloudWatch and responder SNS

CloudWatch Logs holds structured reconciliation records. Custom metrics show
drift, extra CIDRs, capacity, removal activity, and heartbeat status. Alarms
publish state changes to the account-owned responder SNS topic, which then
emails confirmed subscribers.

This responder topic is different from the AWS-owned IP-change topic:

- AWS-owned SNS topic: **machine trigger into Lambda**.
- Account-owned responder SNS topic: **alarm notification out to people**.

## Latest recorded QA architecture

```mermaid
flowchart LR
    Repo["Company repository\nTerraform + Python"]
    Runner["Operator or approved\nTerraform pipeline"]
    AWSNotice["AWS-owned SNS\nAmazonIpSpaceChanged\nus-east-1"]
    Daily["EventBridge rule\ndaily 05:15 UTC"]
    Feed["AWS ip-ranges.json\nauthoritative feed"]
    Lambda["Reconciler Lambda\nPython 3.12\nconcurrency 1"]
    State["DynamoDB\none current state item\nPITR enabled"]
    Prefix["EC2 managed prefix list\nIPv4, max 200\nlast captured count 134"]
    SG["Existing SFTP security group\ndirect CIDR rules still active"]
    Logs["CloudWatch Logs\n90-day retention"]
    Alarms["CloudWatch metrics\nand alarms"]
    Responders["Account responder SNS\nconfirmed email subscriber"]

    Repo --> Runner
    Runner -->|terraform plan/apply| Lambda
    Runner -->|creates/configures| State
    Runner -->|creates/configures| Prefix
    AWSNotice -.->|recorded enabled; reverify| Lambda
    Daily -.->|recorded enabled; reverify| Lambda
    Lambda -->|download + validate| Feed
    Lambda <-->|watermark + ownership| State
    Lambda -->|read; add; guarded remove| Prefix
    Lambda --> Logs
    Lambda --> Alarms
    Alarms --> Responders
    Prefix -. "NOT ATTACHED IN QA" .-> SG
```

Dashed arrows are recorded deployment evidence that must be rechecked. The
dotted final arrow is the most important state detail: the prefix-list control
was not attached, so QA still used the old direct SG rules for network access.

## Does production require the security-group attachment?

**Yes, if the goal is for this prefix list to control SFTP access.** Without an
inbound TCP/22 rule referencing the list, the list is synchronized inventory
but has no network-enforcement effect.

Production should create one Terraform-managed TCP/22 prefix-list rule on each
explicitly approved SFTP security group. It should be a separate change after
the prefix list has been populated and observed.

The attachment previously failed because AWS charges a customer-managed prefix
list's full `max_entries` value against every referencing security group. With
`max_entries = 200` and approximately 38 existing direct rules, temporary
overlap requires roughly 238 inbound rule units—not 134 + 38. Confirm the live
count and approved regional quota; the working recommendation was at least 250
for the overlap.

Do not delete the direct rules just to make the first attachment fit. The safer
migration is:

1. Confirm or increase the SG inbound-rule quota.
2. Attach the populated prefix list while direct rules remain.
3. Test SFTP and inspect VPC Flow Logs/source-address behavior.
4. Keep a documented rollback window.
5. Remove redundant direct rules in a later approved change.

## Proposed production rollout

Production uses the same architecture but a different AWS account/environment,
Terraform state, approved responder topic, tags, and SG IDs.

### Phase 0: prepare

- Use the company repository and approved remote Terraform backend/workspace.
- Confirm the Shared File Services production account and Region.
- Confirm the current AWS feed size and choose `max_entries` with growth room.
- Confirm SG inbound-rule quota for the full prefix-list weight plus overlap.
- Confirm the SFTP endpoint's observed source addresses in VPC Flow Logs.
- Confirm the responder SNS policy and at least one confirmed subscriber.

### Phase 1: deploy read-only and unattached

Use `dry_run=true`, `enable_triggers=false`,
`automatic_removal_enabled=false`, `security_group_ids=[]`, and attachment
approval false. Apply the infrastructure and manually invoke Lambda. Review the
exact additions/removals without changing EC2 entries.

### Phase 2: seed and establish ownership

Set `dry_run=false` but keep triggers/removal/SG attachment disabled. Apply and
invoke manually. Lambda adds and verifies missing feed CIDRs, then records the
accepted DynamoDB baseline. Review every extra entry instead of adopting or
deleting it silently.

### Phase 3: enable guarded removal

Set `automatic_removal_enabled=true` only after the baseline is trusted. Keep
the 10-CIDR and 10% limits unless a separate review approves a change. Invoke
manually and prove exact equality.

### Phase 4: enable automatic operation and prove notifications

Set `enable_triggers=true`. Prove the AWS-owned SNS subscription, daily rule,
Lambda permissions, daily heartbeat, CloudWatch alarms, responder-topic policy,
and actual email delivery. A configured email subscription is not enough; a
test state transition must reach the mailbox.

### Phase 5: attach the production SG

In a separate reviewed plan, set the approved production SG IDs and
`security_group_attachment_approved=true`. Keep the existing direct rules
during validation. Only after successful SFTP testing should redundant direct
rules be removed in another change.

## Alerts and email behavior

There are two different source views that must be reconciled before production:

| View | Alarm/policy status |
|---|---|
| Checked-in repository | Six alarms: five custom alarms plus Lambda errors. No `extra` alarm and no `aws_sns_topic_policy` resource. |
| Recorded company/live QA session | Seven alarms, including `*-extra`; later company-checkout/console work added a responder-topic policy change. |
| Delivery proof | One confirmed email subscriber was recorded, but a successful end-to-end alarm email after the policy correction has not been captured. |

The recorded QA account showed these seven alarm names/roles:

| Alarm | Meaning | Typical operator action |
|---|---|---|
| `*-lambda-errors` | A Lambda invocation failed. | Inspect the invocation log and permissions/feed/EC2 error. |
| `*-drift` | Desired and current sets still differ. | Check capacity, dry-run status, IAM, and the update log. |
| `*-extra` | CIDRs exist in the list but not the feed. | Determine whether removal was blocked or ownership is unknown. |
| `*-capacity` | Prefix-list utilization reached the threshold. | Increase capacity only after checking SG quota impact. |
| `*-heartbeat` | No completed daily check was seen in the evaluation window. | Check EventBridge, invoke permission, and Lambda execution. |
| `*-removal-blocked` | Stale CIDRs were found but a safety gate stopped deletion. | Review the proposed set and limits. |
| `*-removal-proposed` | A removal phase is beginning. | Audit the AWS publication and resulting update. |

There was one confirmed email subscriber in the recorded QA setup. SNS normally
sends one email to that address when an alarm changes into `ALARM`, and another
when it returns to `OK`, because both actions are configured. It does not send
an email for every successful Lambda run.

The first alarm-delivery test exposed a responder SNS policy that allowed only
alarm names beginning with `qa2-sftp-*`, while these alarms begin with
`sftp-global-accelerator-ipv4-*`. A broader but still scoped policy was added
in the company checkout/console. **Alert delivery still needs a successful
end-to-end retest recorded as evidence.**

## Tags: where the four values came from

The QA variables supplied:

```hcl
tags = {
  Environment = "qa"
  Service     = "shared-file-services"
}
```

`terraform/main.tf` then merges two module-owned tags:

```hcl
common_tags = merge(var.tags, {
  ManagedBy = "Terraform"
  Purpose   = "SFTP Global Accelerator IPv4 allowlist"
})
```

That produces the four tags seen in AWS. Setting `tags = {}` removes only
`Environment` and `Service`. Removing `ManagedBy` or `Purpose` requires a code
change to `local.common_tags`; do not change the resource name to remove tags,
because renaming can replace resources.

## File-by-file repository guide

### Root files

| File | Purpose |
|---|---|
| `README.md` | Project overview, architecture, quota explanation, controls, and operator runbook. |
| `.gitignore` | Prevents local credentials, state, plan files, ZIP packages, caches, and private variable files from entering Git. |

### Runtime code

`lambda/reconciler.py` is the only deployed Python module. Its main pieces are:

| Function/type | What it does |
|---|---|
| `Plan`, `Result`, `Publication`, `Notice` | Immutable records for planned changes, outcomes, feed identity, and SNS identity. |
| `download_feed` | Downloads only AWS's fixed URL, rejects redirects/oversize responses, and applies a timeout. |
| `parse_publication` | Validates the JSON/token and returns exact GA IPv4 CIDRs plus a digest. |
| `validate_notice_publication` | Checks the SNS MD5 when the downloaded publication has the same token. |
| `validate_watermark` | Rejects feed rollback or changed bytes for an accepted token. |
| `build_plan` | Calculates additions/removals and checks add-before-remove capacity. |
| `_snapshot` | Waits for a stable EC2 version and checks Lambda ownership descriptions. |
| `_modify_and_verify` | Applies one version-guarded batch and verifies the complete next version. |
| `reconcile` | Adds first, applies all removal gates, removes safely, and requires exact final equality. |
| `accept_publication` | Reads/conditionally writes the one DynamoDB publication state item. |
| `save_managed_cidrs` | Records the exact CIDRs owned by the control. |
| `validate_event` / `notice_from_event` | Reject unexpected invokers and malformed SNS messages. |
| `_configuration` | Validates all Lambda environment values before use. |
| `run` | Orchestrates trigger validation, download, state protection, reconciliation, and state saving. |
| `handler` | AWS Lambda entry point that creates bounded-retry AWS clients. |

### Terraform

| File | Purpose |
|---|---|
| `terraform/versions.tf` | Pins Terraform/providers and defines the normal regional AWS provider plus the `us-east-1` provider needed for the AWS-owned SNS topic. Both providers are locked to the selected account. |
| `terraform/variables.tf` | Validates account, Region, capacity, write/removal gates, SG IDs, alarm topic, triggers, and tags. IPv4 is fixed by design. |
| `terraform/main.tf` | Creates the prefix list, DynamoDB table, log group, ZIP, IAM, Lambda, two triggers, optional TCP/22 SG rule, metrics, and alarms. |
| `terraform/outputs.tf` | Exposes the prefix-list ID, Lambda name, created SG rule IDs, and deployed write/removal modes. |
| `terraform/terraform.tfvars.example` | Safe read-only/unattached example; real account values belong in an uncommitted environment file. |
| `terraform/.terraform.lock.hcl` | Generated provider versions and checksums. Commit it; do not hand-edit it. |

### Tests and alternatives

| Path | Purpose |
|---|---|
| `tests/test_reconciler.py` | Offline tests for parsing, notices, rollback protection, planning, add/remove verification, ownership, limits, metrics, events, and configuration. |
| `alternatives/scoped-subset/` | Non-deployed proposal for an explicitly approved CIDR subset if management decides a full AWS GA feed is too broad. It performs exact matching only and is not part of current QA runtime. |
| `docs/current-implementation.md` | Earlier detailed design, cost, alarm, and quota explanation. |
| `docs/roadblock-and-options.md` | Analysis of full-feed versus reviewed-subset decisions. |
| `docs/tomorrow-handoff.md` | Historical staged handoff; some early-state statements are superseded by this guide's later Phase 4 evidence. |

## Important source/deployment mismatch before production

The company checkout received later alarm-topic-policy work and the deployed QA
inventory showed an additional `extra` alarm. This repository snapshot does not
currently contain an `aws_sns_topic_policy` resource or an `extra` alarm block;
its checked-in Terraform defines six alarms.

Before production, reconcile the company source, this repository, and the live
Terraform state. The reviewed source of truth must contain the responder-topic
policy and the intended seven-alarm set before a production plan is approved.
Do not assume a console policy edit is durable if Terraform does not own it.

## What to show tomorrow without changing AWS

Use read-only commands from the exact company checkout and approved AWS role:

```bash
aws sts get-caller-identity
terraform -chdir=terraform output
terraform -chdir=terraform state list
terraform -chdir=terraform state show 'aws_sns_topic_subscription.ip_notifications[0]'
aws lambda get-function-configuration \
  --function-name REPLACE_WITH_LAMBDA_NAME \
  --region REPLACE_WITH_QA_REGION
aws events describe-rule \
  --name sftp-global-accelerator-ipv4-daily \
  --region REPLACE_WITH_QA_REGION
aws cloudwatch describe-alarms \
  --alarm-name-prefix sftp-global-accelerator-ipv4 \
  --region REPLACE_WITH_QA_REGION
aws logs tail /aws/lambda/REPLACE_WITH_LAMBDA_NAME \
  --since 24h \
  --region REPLACE_WITH_QA_REGION
```

Do not run `terraform apply`, change alarm state, or delete direct SG rules as
part of the presentation.

## Lucidchart-ready architecture prompts

Use two diagrams. The first is the manager slide; the second is the detailed
technical workflow. This keeps the architecture readable while preserving the
implementation detail.

### Prompt 1: executive architecture and rollout

```text
Create a manager-readable AWS architecture diagram titled "SFTP Global
Accelerator IPv4 Allowlist – QA Status and Production Target". Use no more than
10 main boxes.

Across the top show "Company Git repository" -> "Operator / approved Terraform
pipeline" -> "AWS resources in Shared File Services account". Add the note
"Terraform deploys/configures; it does not run every day".

In the center show "AWS-owned AmazonIpSpaceChanged SNS" and "EventBridge daily
05:15 UTC" both invoking "Reconciler Lambda". Show Lambda downloading "AWS
ip-ranges.json", reading/writing "DynamoDB publication and ownership state",
and reconciling "EC2 IPv4 customer-managed prefix list". Label the Lambda to
prefix-list path "validate; compare; add first; guarded removal; verify".

On the right show "CloudWatch logs, metrics, and alarms" -> "Account-owned
responder SNS" -> "Operations email". Add the note "AWS-owned SNS is an inbound
machine trigger; account-owned SNS is an outbound human-alert channel".

At the bottom show "Existing direct SFTP SG CIDR rules" -> "SFTP security
group" -> "SFTP endpoint" as the current network path. Draw a red dashed line
from the prefix list to the security group labeled "RECORDED QA: not attached;
no prefix-list traffic effect; reverify live". Draw a green future line labeled
"PRODUCTION PHASE 5: one inbound TCP/22 prefix-list rule after quota, Flow Logs,
alert delivery, SFTP testing, and rollback approval".

Add a warning: "SG quota uses the full prefix-list max_entries. With max_entries
200 and about 38 direct inbound rules, temporary overlap is about 238 units;
recalculate from live inventory, provisional target at least 250."

Add a small status legend:
- Solid blue = repository-defined architecture.
- Grey dashed = latest recorded QA state that must be reverified.
- Green = proposed production path.
- Red dashed = current gap or blocker.

Add a rollout ribbon: read-only -> seed/baseline -> guarded removals ->
automatic triggers -> prove alerts -> attach SG and validate -> separately
remove redundant direct rules.
```

### Prompt 2: technical reconciliation workflow

```text
Create a technical flowchart titled "Global Accelerator IPv4 Reconciliation
Workflow". Use AWS icons and decision diamonds. Start with either the AWS-owned
SNS update or the daily 05:15 UTC EventBridge event invoking one Lambda.

Show this exact sequence:
1. Validate the event source and all Lambda environment values.
2. Download only https://ip-ranges.amazonaws.com/ip-ranges.json with redirect,
size, and timeout protection.
3. Validate JSON and sync token; select canonical, non-default IPv4 CIDRs whose
service is exactly GLOBALACCELERATOR; reject an empty result.
4. For an equal-token SNS event, validate the SNS MD5 against the downloaded
bytes. Separately compare the publication token and SHA-256 with DynamoDB's
highest accepted watermark; reject rollback or conflicting same-token bytes.
5. Read one stable EC2 prefix-list version.
6. If any EC2 entry lacks the expected Lambda ownership description, stop with
an error and emit Lambda-error telemetry.
7. Calculate additions = desired minus current and removals = current minus
desired.
8. If current union desired exceeds max_entries, stop with an error.
9. If DRY_RUN is true, make no EC2/DynamoDB write; publish plan and metrics.
10. Otherwise add missing CIDRs in API-sized batches, using CurrentVersion and
verifying the complete next version after every batch.
11. If no removals remain, continue to final verification.
12. If removals exist, require automatic removal enabled, removals at most 10,
removals at most 10 percent of desired count, a prior managed-CIDR baseline,
and every removal contained in that baseline. If a gate fails, keep the entries
and publish RemovalBlocked.
13. If all gates pass, publish RemovalProposed before the first destructive
request, remove in version-guarded batches, and verify every version.
14. Require final current set to equal desired set after an unblocked write run.
15. Save one DynamoDB item containing prefix-list ID, highest token, SHA-256,
and managed CIDRs. Publish drift, extra, removal, capacity, and daily heartbeat
metrics plus structured CloudWatch logs.

Draw failure branches for invalid feed/event, unknown EC2 entry description,
capacity overflow, EC2 version mismatch, and final-set mismatch. All failure
branches end at "stop safely; no unverified continuation; Lambda Errors alarm".

Draw observability on the right: Lambda -> CloudWatch Logs; Lambda -> custom
metrics; metrics -> six repository-defined alarms. Add a dashed note:
"Recorded company/live QA inventory reported a seventh Extra CIDR alarm and a
responder-topic policy change; reconcile them into source and prove email
delivery before production."

Use blue for normal control flow, orange for external AWS publication inputs,
purple for state/observability, green for verified writes, and red for blocked
or failed branches.
```

## Decisions and production exit criteria

Ask management/owners to make these decisions explicitly:

- Full AWS Global Accelerator IPv4 feed or the non-deployed reviewed subset.
- Production account, Region, Terraform backend/workspace, and resource owner.
- Prefix-list capacity and approved SG quota target based on fresh counts.
- Responder SNS owner, durable Terraform-managed policy, and on-call subscriber.
- Whether automatic removal remains enabled with the proposed 10/10 limits.
- Production SG cutover/test window and direct-rule rollback period.

Do not call production ready until there is recorded evidence for all of these:

- Fresh feed count equals the live prefix-list set with zero missing/extra CIDRs.
- Deployed Lambda code hash and environment match the reviewed source/plan.
- Both trigger states and invoke permissions are verified.
- A controlled CloudWatch alarm reaches the intended email subscriber and
  recovery notification behavior is understood.
- SG headroom is calculated as `max_entries + live direct inbound rule count`
  for the overlap and the regional quota is confirmed.
- VPC Flow Logs or equivalent evidence proves the source IPs seen by the SFTP
  endpoint are covered by the selected feed.
- SFTP connectivity succeeds through the attached prefix-list rule while the
  direct rules remain available for rollback.
- Rollback has been demonstrated or documented with named ownership.

## Likely manager questions

**Is Lambda always in dry-run?** No. Terraform sets the environment and IAM.
Captured QA is in write mode. An invocation cannot turn write mode on itself.

**Who invokes Lambda automatically?** The AWS-owned IP-change SNS topic and the
daily EventBridge rule. Terraform only creates those connections.

**Does it delete CIDRs no longer in AWS's feed?** Yes, but only after adding
missing CIDRs and only for tracked Lambda-owned entries within both configured
limits. Otherwise it leaves them and raises removal-blocked telemetry.

**Why not store every run in DynamoDB?** Runtime safety needs one current trusted
watermark/ownership record. PITR supplies recovery history; logs supply the
operational audit trail.

**Why is the prefix list not changing traffic?** A prefix list is only data
until a security group rule references it. QA's SG output is empty.

**Why so many alarms?** They distinguish code failure, missing access ranges,
unexpected extra ranges, capacity pressure, a dead schedule, a blocked delete,
and an intended delete. Each condition has a different response.

**Does GitHub run this?** No. GitHub/company Git stores source. Terraform deploys
the AWS resources; AWS services run them afterward.

**What remains before production?** Reconcile source/state differences, prove
email delivery, confirm quota and source-IP behavior, repeat the phased rollout
in production, attach the SG separately, test SFTP, and only then consider
removing old direct rules.
