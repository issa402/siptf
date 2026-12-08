"""Proposed exact-match selector for a stakeholder-approved GA IPv4 subset.

This module is a design alternative, not the deployed Lambda handler. It never
calls AWS and never authorizes automatic removal.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
from typing import NamedTuple


class Selection(NamedTuple):
    """Exact relationship between a reviewed manifest and the AWS publication."""

    approved: frozenset[str]
    approved_published: frozenset[str]
    approved_not_published: frozenset[str]
    published_not_approved: frozenset[str]
    manifest_sha256: str
    change_reference: str
    feed_sync_token: int


class ReviewPlan(NamedTuple):
    """Safe proposed changes; removal candidates require a separate human action."""

    additions: frozenset[str]
    manual_removal_candidates: frozenset[str]
    current_approved_not_published: frozenset[str]
    approved_not_published: frozenset[str]
    manifest_sha256: str
    change_reference: str
    feed_sync_token: int


def _json_object(raw: bytes, label: str) -> dict:
    try:
        value = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"{label} must be valid JSON") from error
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a JSON object")
    return value


def _canonical_ipv4(value: object, label: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{label} must contain IPv4 CIDR strings")
    try:
        network = ipaddress.ip_network(value, strict=True)
    except ValueError as error:
        raise ValueError(f"{label} contains a noncanonical CIDR: {value}") from error
    if network.version != 4 or network.prefixlen == 0:
        raise ValueError(f"{label} contains an unsafe IPv4 CIDR: {value}")
    return str(network)


def _published_ga_ipv4(raw_feed: bytes) -> tuple[frozenset[str], int]:
    publication = _json_object(raw_feed, "AWS publication")
    token = publication.get("syncToken")
    if not isinstance(token, str) or not token.isascii() or not token.isdecimal():
        raise ValueError("AWS publication syncToken must be a decimal string")
    sync_token = int(token)
    if sync_token <= 0:
        raise ValueError("AWS publication syncToken must be positive")

    records = publication.get("prefixes")
    if not isinstance(records, list):
        raise ValueError("AWS publication prefixes must be a list")

    result: set[str] = set()
    for record in records:
        if not isinstance(record, dict):
            raise ValueError("AWS publication prefix records must be objects")
        if record.get("service") != "GLOBALACCELERATOR":
            continue
        try:
            result.add(_canonical_ipv4(record["ip_prefix"], "AWS publication"))
        except KeyError as error:
            raise ValueError("Global Accelerator record is missing ip_prefix") from error

    if not result:
        raise ValueError("AWS publication contains no Global Accelerator IPv4 CIDRs")
    return frozenset(result), sync_token


def _approved_ipv4(raw_manifest: bytes) -> tuple[frozenset[str], str]:
    manifest = _json_object(raw_manifest, "Approval manifest")
    if manifest.get("schema_version") != 1:
        raise ValueError("Approval manifest schema_version must equal 1")
    change_reference = manifest.get("change_reference")
    if not isinstance(change_reference, str) or not change_reference.strip():
        raise ValueError("Approval manifest requires a change_reference")

    values = manifest.get("approved_cidrs")
    if not isinstance(values, list) or not values:
        raise ValueError("Approval manifest requires at least one approved CIDR")
    approved = [_canonical_ipv4(value, "Approval manifest") for value in values]
    if len(set(approved)) != len(approved):
        raise ValueError("Approval manifest contains duplicate CIDRs")
    return frozenset(approved), change_reference.strip()


def select_approved(raw_feed: bytes, raw_manifest: bytes) -> Selection:
    """Select exact approved feed members; never infer from overlap or proximity."""
    published, feed_sync_token = _published_ga_ipv4(raw_feed)
    approved, change_reference = _approved_ipv4(raw_manifest)
    return Selection(
        approved=approved,
        approved_published=approved & published,
        approved_not_published=approved - published,
        published_not_approved=published - approved,
        manifest_sha256=hashlib.sha256(raw_manifest).hexdigest(),
        change_reference=change_reference,
        feed_sync_token=feed_sync_token,
    )


def build_review_plan(current: set[str], selection: Selection) -> ReviewPlan:
    """Return additions and manual review candidates, never automatic removals."""
    canonical_current = frozenset(
        _canonical_ipv4(value, "Current prefix list") for value in current
    )
    return ReviewPlan(
        additions=selection.approved_published - canonical_current,
        manual_removal_candidates=canonical_current - selection.approved,
        current_approved_not_published=(
            canonical_current & selection.approved_not_published
        ),
        approved_not_published=selection.approved_not_published,
        manifest_sha256=selection.manifest_sha256,
        change_reference=selection.change_reference,
        feed_sync_token=selection.feed_sync_token,
    )
