# Roadblock: full AWS feed or an explicitly approved subset?

## Decision required

Before attaching the populated list, the network/application owner must answer:

> Should TCP/22 allow every current IPv4 CIDR published by AWS with
> `service == GLOBALACCELERATOR`, or only an explicitly reviewed subset?

The primary repository implementation uses the first choice. The proposed code
in `alternatives/scoped-subset/` demonstrates the second choice. Neither should
be attached until Global Accelerator source-address behavior is proven.

> **Public-repository review:** this analysis contains environment counts and
> operational hypotheses but no account IDs, SG IDs, email addresses, or actual
> exception CIDRs. Move it to the private ticket/runbook if those details are
> not approved for public disclosure.

## What the supplied legacy evidence actually shows

The saved production export contained 49 CIDRs. Against the saved AWS
publication, all 49 were exact `GLOBALACCELERATOR` IPv4 matches. They were not a
single-region filter: they included 14 `GLOBAL` records, eight `us-east-1`
records, and records spread across at least 17 other AWS region values.

The QA export contained 37 rules. Thirty-six were exact feed members across
many regions; one `/32` address was not in the Global Accelerator feed and
appears to be a separate exception.

Therefore:

- the smaller lists were genuine subsets of the AWS publication;
- the production subset was not simply `region == us-east-1`;
- there is no consistent region/network-border-group filter visible in the
  supplied entries;
- the numbers do not reveal which accelerator or SFTP path uses a CIDR; and
- no safe replacement can be inferred from address proximity.

The production SG name included “Additional IPs.” A strong but unproven
hypothesis is that it was a second SG used to work around the per-SG rule quota,
while another SG contained the rest of the allowlist. The complete set of SGs
attached to the SFTP endpoint/ENI must be inventoried before treating those 49
rules as the entire historical policy.

## Plausible explanations for the smaller legacy list

These are hypotheses, not facts:

| Hypothesis | Why it is plausible | Evidence needed |
|---|---|---|
| The allowlist was split across several SGs | The supplied production group was named “Additional IPs,” and SG rule quotas commonly force sharding. | All SGs attached to the endpoint/ENI and their complete inbound rules. |
| Operators added ranges only when traffic failed or was observed | The entries form a cross-region subset with no simple metadata rule. | Change tickets, CloudTrail, Flow Logs, and rule creation timestamps. |
| It was a snapshot of an older AWS publication | AWS service ranges change over time. | Original feed file/date and SG rule creation history. |
| Only approved business geographies/partners were allowed | A curated cross-region list could encode business scope. | Original ticket, owner approval, partner inventory, and rule descriptions. |
| Quota pressure stopped the list before it reached the full feed | The groups were already near the common 60-rule default. | Historical Service Quotas and failed-change records. |
| The backend used a specific accelerator path | Only some infrastructure ranges may have appeared historically. | Accelerator ARN/configuration, endpoint groups, health/routing settings, and AWS support confirmation. |
| Client-IP preservation changes the required source set | The backend might see original client IPs rather than GA service ranges. | Endpoint type, `ClientIPPreservationEnabled`, and correlated Flow Logs. |
| The export was incomplete | Console copy/paste previously omitted or concatenated rules. | Machine-readable `describe-security-group-rules` export. |

## Why “similar IPs” cannot be automated safely

The following are not authorization rules:

- the first two or three octets match;
- the CIDR is numerically adjacent;
- the prefix length is the same;
- one network overlaps, contains, or is contained by another; or
- the address was observed once in a Flow Log.

AWS can allocate adjacent blocks to different services, regions, border groups,
or customers. A supernet can include unrelated public addresses. Code must use
exact canonical CIDRs and an explicit policy source.

## Options

| Option | Updates | Deletions | Main advantage | Main risk |
|---|---|---|---|---|
| A. Current guarded full-feed mirror | Automatically adds every newly published GA IPv4 CIDR. | Optional, bounded, verified removal of withdrawn Lambda-owned CIDRs. | Lowest maintenance and converges to the current AWS publication. | Broadest access and a valid AWS withdrawal can revoke access; requires about 238 overlap quota with captured counts. |
| B. Reviewed exact subset | Adds only CIDRs present in both a reviewed manifest and the AWS feed. | Manual review candidates only. | Access matches explicit approval and can use a smaller `max_entries`. | A legitimate new AWS path is not added automatically and can cause an outage. |
| C. Exact metadata filter | Adds CIDRs matching an approved `region`/`network_border_group` rule. | Policy-dependent. | Automatic and narrower than the entire feed. | Supplied legacy rules do not exhibit one such filter; `GLOBAL` entries complicate it. |
| D. Keep direct SG rules | Existing manual process continues. | Manual. | No architectural change. | Ongoing drift, duplicated rules, and manual operational work. |

Flow Logs are evidence for validating an option, not an automatic approval
source. Absence from historical logs does not prove a disaster-recovery or
infrequent path is unnecessary.

## Proposed subset workflow

```mermaid
flowchart LR
    Feed["AWS GLOBALACCELERATOR<br/>IPv4 feed"]
    Manifest["Reviewed exact-CIDR<br/>approval manifest"]
    Selector["Exact set intersection<br/>no fuzzy matching"]
    Active["Approved and currently<br/>published additions basis"]
    Missing["Approved but no longer<br/>published: investigate"]
    New["Published but not approved:<br/>do not add"]
    Current["Existing prefix-list entries"]
    Review["Manual removal candidates<br/>never automatic"]

    Feed --> Selector
    Manifest --> Selector
    Selector --> Active
    Selector --> Missing
    Selector --> New
    Current --> Review
    Manifest --> Review
```

The manifest should live only in a private review surface because an approved
subset can reveal internal network policy. This GitHub repository is public, so
the included manifest is an example containing documentation-only addresses.

## Information required to decide

1. Original ticket wording and the exact meaning of the provided `jq` command.
2. Written answer from the network/application owner: all published ranges or
   an explicitly approved subset.
3. Machine-readable inventory of every SG attached to the SFTP endpoint/ENI.
4. Live inbound-rule quota and SGs-per-ENI usage.
5. Global Accelerator endpoint type and client-IP-preservation setting.
6. Correlated VPC Flow Logs for known successful SFTP test sessions.
7. Ownership and review process for exceptions such as the non-feed `/32`.

## Recommended immediate action

Leave the populated prefix list unattached and preserve all direct rules. Do not
request a quota increase merely to make the current design fit until the owner
confirms Option A. If Option B is chosen, review the proposed selector and
decide whether the approved manifest drives a separately guarded Lambda or a
simpler static Terraform prefix list.
