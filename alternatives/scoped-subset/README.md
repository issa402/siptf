# Proposed alternative: reviewed exact subset

This folder is a **non-deployed proof of concept** for the case where the owner
does not want every AWS Global Accelerator IPv4 CIDR. It must not target the
same prefix list as the current Lambda.

The current implementation treats the complete AWS service publication as the
desired additions. This alternative uses two inputs:

1. the current AWS publication, which proves a CIDR is currently classified as
   `GLOBALACCELERATOR`; and
2. a reviewed manifest, which represents an approval that must be separately
   verified through the organization's change-control process.

Only the exact intersection is eligible for addition. The effective access set
of an attached prefix list is still every current entry plus any additions;
therefore this alternative must start with a new empty list and never reuse the
full-feed list. The code does not use adjacency, overlap, supernets, subnets,
common octets, observed traffic, or “closest match.”

## Files

| File | Purpose |
|---|---|
| `selector.py` | Validates the feed and manifest, computes exact set relationships, and creates a review-only plan. |
| `approved-cidrs.example.json` | Documentation-only manifest shape; do not deploy its example addresses. |
| `tests/test_selector.py` | Proves exact matching, rejects unsafe manifests, and proves there is no automatic-removal field. |

## Result categories

| Result | Meaning | Automatic action |
|---|---|---|
| `approved_published` | CIDR is both explicitly approved and currently in the AWS GA feed. | Eligible to add. |
| `approved_not_published` | CIDR is approved but AWS no longer publishes it as GA. | Do not newly add; investigate and retain existing access until reviewed. |
| `published_not_approved` | AWS publishes it, but the organization did not approve it. | Do not add. |
| `manual_removal_candidates` | Current prefix-list entry is absent from the approval manifest. | Report only; never remove automatically. |
| `current_approved_not_published` | A currently effective approved CIDR was withdrawn from the feed. | High-priority manual revocation review. |

Every selection includes the SHA-256 of the exact manifest bytes, its change
reference, and the AWS feed sync token. These identify inputs but do not
authenticate approval. A deployment must pin a reviewed object version/hash or
verify a signature from an approved identity.

## Example local use

```python
from pathlib import Path
from selector import build_review_plan, select_approved

selection = select_approved(
    Path("ip-ranges.json").read_bytes(),
    Path("approved-cidrs.json").read_bytes(),
)
plan = build_review_plan(current=set(), selection=selection)
print(plan)
```

Run its tests with:

```bash
python3 -m unittest discover -s alternatives/scoped-subset/tests -v
```

## What must happen before deployment

- Move the real manifest to a private repository or private deployment input.
- Obtain written ownership and approval for each exact CIDR.
- Decide whether this selector is packaged into a separate Lambda or whether a
  static Terraform prefix list is simpler.
- Add independent Terraform, IAM, metrics, alarms, and integration tests.
- Use a different prefix-list name and ID from the full-feed experiment.
- Keep SG attachment disabled until quota and Flow Log checks pass.
- Never run the full-feed and scoped-subset writers against the same list.
