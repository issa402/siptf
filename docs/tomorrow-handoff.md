# QA handoff: current state, proof, and next implementation

Use this document to resume the work tomorrow. It separates facts proven by
the Terraform/Lambda output from assumptions that still require verification.

## Executive summary

The currently deployed QA Lambda is the older **append-only** implementation.
It is now in dry-run mode, the automatic triggers are disabled, the prefix list
is not attached to a security group, and a manual invocation proved that the
134 CIDRs currently in the prefix list exactly match the 134 IPv4
`GLOBALACCELERATOR` CIDRs selected from the AWS publication.

The deployed function is not yet the proposed guarded exact-mirror version.
That conclusion is proven by its response field `retained_count`; the proposed
version returns `extra_count`, `removed_count`, and `removal_blocked` and adds a
DynamoDB publication/ownership state table.

No further invocation is required merely to prove the current list contents.
The next decision is whether to keep automatic add-only behavior or deploy the
new guarded exact-mirror implementation requested for automatic additions and
safe removal of withdrawn AWS CIDRs.

## Evidence captured today

Terraform apply reported:

```text
Apply complete! Resources: 0 added, 2 changed, 1 destroyed.

dry_run = true
lambda_name = "sftp-global-accelerator-ipv4"
security_group_rule_ids = {}
```

The manual invocation returned HTTP success and:

```json
{
  "remaining_drift": 0,
  "retained_count": 0,
  "desired_count": 134,
  "current_count": 134
}
```

## What this proves

| Evidence | Proven meaning |
|---|---|
| `StatusCode: 200` | The Lambda invocation completed without returning an error. |
| `dry_run = true` | The deployed Lambda is configured to report without modifying the prefix list. |
| `desired_count = 134` | The deployed parser selected 134 current AWS `GLOBALACCELERATOR` IPv4 CIDRs. |
| `current_count = 134` | EC2 returned 134 entries from the managed prefix list. |
| `remaining_drift = 0` | No selected AWS CIDR was missing from the prefix list. |
| `retained_count = 0` | No prefix-list CIDR was outside the selected AWS feed set. |
| `security_group_rule_ids = {}` | This Terraform module currently owns no prefix-list SG attachment rule. |
| `retained_count` exists in the response | The deployed code is the older append-only implementation. |

The dry-run invocation did not populate or change the list. It proved that the
list had already been populated and was exact at the time of that invocation.
The live AWS publication can change later, so 134 is a captured count rather
than a permanent constant.

## What is strongly indicated but not yet proven

The apply changed two resources and destroyed one. Switching to `dry_run = true`
normally updates the Lambda environment and IAM policy so the function loses
`ec2:ModifyManagedPrefixList`. Because `enable_triggers = false`, the destroyed
resource may be the AWS IP-change SNS subscription. Do not treat those resource
identities as proven without inspecting the saved plan.

If the plan file remains available, run:

```bash
terraform -chdir=terraform show qa-dry-run.tfplan
```

Search the output for:

```text
will be updated in-place
will be destroyed
```

Record the exact Terraform resource addresses. This is especially important
for the destroyed resource.

## Current deployed architecture

```mermaid
flowchart LR
    Manual["Manual AWS CLI invocation"] --> Lambda
    SNS["AWS IP-change SNS subscription<br/>currently disabled/absent"] -.-> Lambda
    Daily["Daily EventBridge rule<br/>currently disabled"] -.-> Lambda
    Lambda["Deployed append-only Lambda<br/>DRY_RUN=true"]
    Feed["AWS ip-ranges.json"]
    Prefix["EC2 IPv4 managed prefix list<br/>134 current entries"]
    SG["SFTP security group<br/>not attached by Terraform"]
    Logs["CloudWatch logs and metrics"]

    Lambda -->|download and select GA IPv4| Feed
    Lambda -->|read only in current mode| Prefix
    Prefix -. no current module rule .-> SG
    Lambda --> Logs
```

Terraform does not run Lambda continuously. Terraform creates or updates the
Lambda, role, triggers, alarms, and prefix list. After an apply, AWS invokes the
function only when an enabled trigger fires or an operator invokes it manually.

## How the currently deployed append-only code works

For every invocation, the deployed function:

1. Validates that the event is the expected manual/daily event or official SNS
   source.
2. Downloads the fixed AWS `ip-ranges.json` URL.
3. Validates the JSON publication and selects canonical IPv4 records where
   `service == GLOBALACCELERATOR`.
4. Reads a stable EC2 prefix-list version and its entries.
5. Calculates missing published CIDRs and prefix-list entries absent from the
   feed.
6. In dry-run, logs and reports the plan without writing.
7. In write mode, adds missing CIDRs in verified batches.
8. Never sends `RemoveEntries`; stale entries are counted as `retained_count`.

### Current mode matrix

| `dry_run` | `enable_triggers` | Runtime behavior |
|---|---|---|
| `true` | `false` | Runs only when manually invoked and reports without writing. This is the captured QA state. |
| `true` | `true` | Runs automatically but only reports drift. |
| `false` | `false` | Runs only when manually invoked and may add missing CIDRs. |
| `false` | `true` | SNS/daily triggers automatically add missing CIDRs; no automatic removal. |

The invoker does not decide dry-run mode. Terraform sets the Lambda environment
and IAM policy during `terraform apply`. In the deployed append-only code,
`dry_run = false` adds EC2 modification permission for the one prefix list.

## Why automatic execution is currently off

The QA variables used:

```hcl
dry_run        = true
enable_triggers = false
```

Therefore:

- AWS IP-range changes do not currently invoke this Lambda through its Terraform
  subscription;
- the daily fallback is disabled; and
- the function runs only through a manual invocation.

Setting `enable_triggers = true` and applying Terraform enables both automatic
paths. Terraform is not needed again each day after that apply.

## Immediate checks for tomorrow

Run from the exact company-repository directory used for Terraform:

```bash
aws sts get-caller-identity
git status --short
git branch --show-current
terraform -chdir=terraform output
terraform -chdir=terraform state list
```

Confirm:

1. The caller is the approved Shared File Services account/role.
2. The expected branch and company repository are open.
3. Terraform is using the approved backend/workspace.
4. The prefix list and Lambda are already in state.
5. No unexpected local `tfvars`, plan, lockfile, or source changes exist.

Check which implementation is actually in the company repository:

```bash
rg "automatic_removal_enabled|publication_state|RemovalProposed|managed_cidrs" \
  terraform lambda
```

Interpretation:

- no matches: the company repository still contains the append-only code;
- matches in Terraform and Lambda: the guarded exact-mirror source is present;
- source matches but Lambda still returns `retained_count`: the new source has
  not been applied to the deployed Lambda, or Terraform is running from a
  different directory/state.

## Option A: keep the deployed append-only design

Choose this only if the owner approves automatic additions without automatic
revocation.

Use:

```hcl
dry_run        = false
enable_triggers = true
alarm_topic_arn = "REPLACE_WITH_APPROVED_RESPONDER_TOPIC_ARN"

security_group_ids                 = []
security_group_attachment_approved = false
```

After a reviewed plan/apply:

- SNS invokes Lambda when AWS publishes IP-range changes;
- EventBridge invokes it daily at 05:15 UTC;
- Lambda adds missing GA IPv4 CIDRs; and
- CIDRs withdrawn from the AWS feed remain in the list until manually reviewed.

This does not solve the requested stale-CIDR cleanup behavior.

## Option B: deploy the requested guarded exact mirror

This is the proposed design that matches the request to add new AWS CIDRs and
remove CIDRs AWS no longer publishes without permitting a malformed or stale
feed to wipe the list.

### What changes in code and infrastructure

| Area | Append-only deployment | Guarded exact-mirror proposal |
|---|---|---|
| Planning | Computes additions and retained extras. | Computes additions and removals. |
| EC2 writes | Sends `AddEntries` only. | Adds first, then sends guarded `RemoveEntries`. |
| Verification | Verifies every added version. | Verifies every add/remove version and final exact equality. |
| Feed rollback protection | Validates current JSON/token only. | DynamoDB rejects an older token or changed bytes under the same token. |
| Ownership | Description only. | DynamoDB tracks the exact CIDRs adopted by this control. |
| Removal control | No removal path. | Separate flag, percentage limit, and absolute limit. |
| Monitoring | Drift/retained/capacity/heartbeat. | Drift, extras, proposed/executed/blocked removals, capacity, heartbeat. |
| Response | `retained_count`. | `extra_count`, `removed_count`, `removal_blocked`. |

The new Terraform adds:

- a pay-per-request DynamoDB publication-state table;
- narrow Lambda `GetItem`/`PutItem` access to its one state item;
- Lambda removal environment settings;
- removal-proposed and removal-blocked monitoring; and
- an output showing whether automatic removal is enabled.

The EC2 IAM action remains `ec2:ModifyManagedPrefixList` scoped to the one
prefix list. AWS IAM cannot distinguish `AddEntries` from `RemoveEntries`, so
the separate removal flag and limits are application/Terraform safety gates.

### Guarded exact-mirror runtime flow

```mermaid
flowchart TD
    Trigger["SNS update, daily fallback,<br/>or controlled manual invocation"] --> Feed["Download fixed AWS feed"]
    Feed --> Validate["Validate JSON, token, checksum,<br/>canonical GA IPv4 CIDRs"]
    Validate --> State["Reject stale/conflicting publication<br/>using DynamoDB watermark"]
    State --> Snapshot["Read stable EC2 prefix-list version"]
    Snapshot --> Plan["Compute additions and removals"]
    Plan --> Capacity{"Current union desired<br/>fits max_entries?"}
    Capacity -->|No| Stop["Stop before writes"]
    Capacity -->|Yes| Add["Add and verify missing CIDRs"]
    Add --> Gate{"Removal enabled, tracked,<br/>and within both limits?"}
    Gate -->|No| Report["Report blocked removal and drift"]
    Gate -->|Yes| Intent["Publish removal-proposed metric"]
    Intent --> Remove["Remove tracked stale CIDRs<br/>in verified batches"]
    Remove --> Exact["Require final current = desired"]
    Exact --> Report
```

### Why the additional safeguards exist

- **DynamoDB watermark:** prevents an older valid publication from making new
  ranges appear stale.
- **Managed CIDR ownership set:** prevents a copied entry description from
  authorizing deletion of a manual exception.
- **Add before remove:** preserves newly required access before revoking stale
  access.
- **Percentage and absolute limits:** prevent an unexpectedly small feed from
  causing a mass deletion.
- **Removal-proposed metric:** creates an audit signal before the first EC2
  removal request. Alarm evaluation/email delivery remains asynchronous.
- **Version verification:** stops immediately if EC2 produces a version or
  entry set different from the request.

## Safe upgrade sequence from the current proven state

The existing exact 134-of-134 list is a good starting point.

### Phase 1: deploy the new source read-only

```hcl
dry_run                   = true
automatic_removal_enabled = false
enable_triggers            = false
security_group_ids         = []
```

Review the plan. It should add DynamoDB and removal-aware monitoring, update the
Lambda package/environment/IAM, leave EC2 modification disabled, and create no
SG attachment.

Apply, then invoke manually:

```bash
aws lambda invoke \
  --region REPLACE_WITH_QA_REGION \
  --function-name sftp-global-accelerator-ipv4 \
  --cli-binary-format raw-in-base64-out \
  --payload '{"trigger":"daily-compliance"}' \
  /tmp/sftp-ga-exact-mirror-dry-run.json

python3 -m json.tool /tmp/sftp-ga-exact-mirror-dry-run.json
```

Expected new response shape:

```json
{
  "remaining_drift": 0,
  "extra_count": 0,
  "removed_count": 0,
  "removal_blocked": false,
  "desired_count": 134,
  "current_count": 134
}
```

If the response still contains `retained_count`, stop: the older Lambda remains
deployed.

### Phase 2: establish the state/ownership baseline

```hcl
dry_run                   = false
automatic_removal_enabled = false
enable_triggers            = false
alarm_topic_arn            = "REPLACE_WITH_APPROVED_RESPONDER_TOPIC_ARN"
```

Plan/apply and invoke manually. With the list still exact, no CIDR should
change. DynamoDB records the publication token, digest, and managed 134-CIDR
baseline. Do not proceed if drift or unknown-entry ownership is reported.

### Phase 3: enable and test guarded removal

```hcl
dry_run                   = false
automatic_removal_enabled = true
max_removal_percent       = 10
max_removals_per_run      = 10
enable_triggers            = false
```

Plan/apply and invoke manually. With no current extras, expect zero removals and
zero drift. This verifies configuration without manufacturing an unsafe test
CIDR in the managed list.

### Phase 4: enable automatic operation

```hcl
dry_run                   = false
automatic_removal_enabled = true
enable_triggers            = true
```

After the reviewed apply, no manual invocation is normally required:

- AWS SNS invokes the Lambda when AWS republishes its IP ranges; and
- EventBridge invokes it daily at 05:15 UTC as a fallback.

Both use the deployed dry-run/removal settings. Neither event can override
those settings.

### Phase 5: attach the prefix list separately

Do not combine runtime promotion with the SG attachment. The prefix-list
maximum of 200 consumes 200 inbound-rule quota units when referenced. With
approximately 38 existing direct rules, temporary overlap requires about 238
units. Verify the live count and quota, obtain the required increase, validate
Global Accelerator source-address behavior, and only then use:

```hcl
security_group_ids                 = ["REPLACE_WITH_APPROVED_SG_ID"]
security_group_attachment_approved = true
```

Keep the direct rules during validation and remove them only in a separate
approved change.

## Questions to answer before production

1. Does the application owner authorize every current AWS
   `GLOBALACCELERATOR` IPv4 CIDR, or only a reviewed subset?
2. Does the SFTP backend actually observe GA infrastructure addresses, or the
   original client address because client-IP preservation is enabled?
3. What exact Terraform resource was destroyed by the dry-run apply?
4. Are the SNS subscription and daily schedule intentionally disabled in QA?
5. Is the responder email subscription confirmed and tested for both `ALARM`
   and `OK` transitions?
6. Are any approved non-feed exceptions required? Those must live in a separate
   list/rule rather than the exact mirror.
7. What is the live inbound-rule quota, and how many SGs/rules are attached to
   the SFTP endpoint ENI?
8. Does the company repository/backend already own every existing AWS resource,
   or are Terraform imports required?

## Stop conditions

Stop and do not apply if:

- the AWS account, role, Region, backend, or workspace is unexpected;
- the plan replaces the populated prefix list;
- the plan deletes an unexplained resource;
- the plan attaches the SG before quota/source-address approval;
- the new Lambda response still has the old `retained_count` schema;
- DynamoDB ownership baseline creation fails;
- proposed removal exceeds either configured limit;
- any prefix-list entry is untracked or has unknown ownership; or
- expected SFTP/Flow Log evidence contradicts the architecture assumption.

## Current recommended stopping point

The current QA position is safe and informative:

- prefix list proven exact at 134-of-134 for the captured publication;
- Lambda in dry-run;
- automatic triggers disabled;
- no Terraform-owned SG attachment; and
- no evidence that the requested exact-mirror upgrade is deployed.

Preserve this state until the destroyed Terraform resource is identified and
the company repository is checked for the new exact-mirror source.
