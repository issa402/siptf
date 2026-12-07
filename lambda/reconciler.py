"""Maintain an IPv4 EC2 prefix list from AWS Global Accelerator ranges."""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import time
from typing import Callable, Iterable, Iterator, NamedTuple
import urllib.request


FEED_URL = "https://ip-ranges.amazonaws.com/ip-ranges.json"
IP_TOPIC_ARN = "arn:aws:sns:us-east-1:806199016981:AmazonIpSpaceChanged"
MAX_FEED_BYTES = 16 * 1024 * 1024
MAX_API_BATCH = 100
METRIC_NAMESPACE = "SFTP/GAAllowlist"
STABLE_STATES = {"create-complete", "modify-complete", "restore-complete"}
PREFIX_LIST_ID_PATTERN = re.compile(r"^pl-[0-9a-f]{8}([0-9a-f]{9})?$")

LOG = logging.getLogger(__name__)
LOG.setLevel(logging.INFO)


class Plan(NamedTuple):
    """The deterministic difference between current and desired CIDRs."""

    additions: set[str]
    removals: set[str]
    removal_blocked: bool
    capacity_utilization: float


class Result(NamedTuple):
    """The outcome returned to tests and direct operator invocations."""

    remaining_drift: int
    removal_blocked: bool
    desired_count: int
    current_count: int


def audit(event: str, **fields: object) -> None:
    """Write one machine-readable event to CloudWatch Logs."""
    LOG.info(json.dumps({"event": event, **fields}, sort_keys=True))


def download_feed() -> bytes:
    """Download the fixed AWS publication URL without redirects or huge bodies."""

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    request = urllib.request.Request(FEED_URL, headers={"Cache-Control": "no-cache"})
    with urllib.request.build_opener(NoRedirect()).open(request, timeout=15) as response:
        raw = response.read(MAX_FEED_BYTES + 1)

    if len(raw) > MAX_FEED_BYTES:
        raise ValueError("AWS IP-ranges publication exceeds the download limit")
    return raw


def parse_global_accelerator_ipv4(raw: bytes) -> set[str]:
    """Validate an AWS publication and return exact Global Accelerator IPv4 CIDRs."""
    try:
        publication = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError("AWS IP-ranges publication is not valid JSON") from error

    if not isinstance(publication, dict):
        raise ValueError("AWS IP-ranges publication must be a JSON object")

    token = publication.get("syncToken")
    if not isinstance(token, str) or not token.isascii() or not token.isdecimal():
        raise ValueError("AWS IP-ranges syncToken must be a decimal string")
    if int(token) <= 0:
        raise ValueError("AWS IP-ranges syncToken must be positive")

    records = publication.get("prefixes")
    if not isinstance(records, list):
        raise ValueError("AWS IP-ranges prefixes must be a list")

    result: set[str] = set()
    for record in records:
        if not isinstance(record, dict):
            raise ValueError("AWS IP-ranges prefix record must be an object")
        if record.get("service") != "GLOBALACCELERATOR":
            continue
        try:
            network = ipaddress.ip_network(record["ip_prefix"], strict=True)
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError("Invalid Global Accelerator IPv4 CIDR") from error
        if network.version != 4 or network.prefixlen == 0:
            raise ValueError(f"Unsafe Global Accelerator IPv4 CIDR: {network}")
        result.add(str(network))

    if not result:
        raise ValueError("AWS publication contains zero Global Accelerator IPv4 CIDRs")
    return result


def batches(values: Iterable[str], size: int = MAX_API_BATCH) -> Iterator[list[str]]:
    """Yield stable, API-sized batches from an unordered collection."""
    if size <= 0 or size > MAX_API_BATCH:
        raise ValueError(f"Batch size must be between 1 and {MAX_API_BATCH}")
    ordered = sorted(values)
    for offset in range(0, len(ordered), size):
        yield ordered[offset : offset + size]


def build_plan(
    current: set[str],
    desired: set[str],
    max_entries: int,
    max_removal_percent: int,
) -> Plan:
    """Calculate safe additions and removals without mutating either input set."""
    if max_entries <= 0:
        raise ValueError("Prefix-list capacity must be positive")
    if not 0 <= max_removal_percent <= 100:
        raise ValueError("Removal percentage must be between 0 and 100")

    additions = desired - current
    removals = current - desired
    add_before_remove_size = len(current | desired)
    if add_before_remove_size > max_entries:
        raise ValueError(
            "Add-before-remove would exceed prefix-list capacity; increase capacity"
        )

    removal_percent = 0 if not current else 100 * len(removals) / len(current)
    return Plan(
        additions=additions,
        removals=removals,
        removal_blocked=bool(removals) and removal_percent > max_removal_percent,
        capacity_utilization=100 * add_before_remove_size / max_entries,
    )


def _snapshot(
    ec2,
    prefix_list_id: str,
    context,
    minimum_version: int = 0,
) -> tuple[dict, set[str]]:
    """Wait for a stable prefix-list version and read all entries at that version."""
    while True:
        response = ec2.describe_managed_prefix_lists(PrefixListIds=[prefix_list_id])
        lists = response.get("PrefixLists", [])
        if len(lists) != 1:
            raise RuntimeError("Expected exactly one managed prefix list")
        metadata = lists[0]
        if metadata.get("AddressFamily") != "IPv4":
            raise RuntimeError("Managed prefix list is not IPv4")

        state = metadata.get("State", "")
        version = metadata.get("Version")
        if state in STABLE_STATES and isinstance(version, int) and version >= minimum_version:
            pages = ec2.get_paginator("get_managed_prefix_list_entries").paginate(
                PrefixListId=prefix_list_id,
                TargetVersion=version,
            )
            entries = {
                entry["Cidr"]
                for page in pages
                for entry in page.get("Entries", [])
            }
            return metadata, entries

        if state and not state.endswith("-in-progress"):
            raise RuntimeError(
                f"Prefix list entered state {state}: {metadata.get('StateMessage', '')}"
            )
        if context.get_remaining_time_in_millis() < 30_000:
            raise TimeoutError("Insufficient Lambda time to wait for prefix-list update")
        time.sleep(2)


def _modify_and_verify(
    ec2,
    context,
    prefix_list_id: str,
    metadata: dict,
    current: set[str],
    additions: Iterable[str] = (),
    removals: Iterable[str] = (),
) -> tuple[dict, set[str]]:
    """Apply one version-guarded EC2 update and verify its complete result."""
    addition_set = set(additions)
    removal_set = set(removals)
    if not addition_set and not removal_set:
        return metadata, set(current)
    if context.get_remaining_time_in_millis() < 30_000:
        raise TimeoutError("Insufficient Lambda time to update and verify prefix list")

    request: dict[str, object] = {
        "PrefixListId": prefix_list_id,
        "CurrentVersion": metadata["Version"],
    }
    if addition_set:
        request["AddEntries"] = [
            {"Cidr": cidr, "Description": "AWS Global Accelerator"}
            for cidr in sorted(addition_set)
        ]
    if removal_set:
        request["RemoveEntries"] = [
            {"Cidr": cidr} for cidr in sorted(removal_set)
        ]

    audit("prefix_list_update_requested", **request)
    ec2.modify_managed_prefix_list(**request)
    expected_version = metadata["Version"] + 1
    updated, actual = _snapshot(ec2, prefix_list_id, context, expected_version)
    expected_entries = (current | addition_set) - removal_set
    if updated["Version"] != expected_version or actual != expected_entries:
        raise RuntimeError("Prefix-list version or entries differ from the requested update")
    audit(
        "prefix_list_update_verified",
        previous_version=metadata["Version"],
        version=updated["Version"],
        entry_count=len(actual),
    )
    return updated, actual


def _publish_metrics(
    cloudwatch,
    prefix_list_id: str,
    result: Result,
    capacity_utilization: float,
    daily: bool,
) -> None:
    """Publish drift, safety, capacity, and heartbeat metrics for alarms."""
    values = {
        "DriftCount": result.remaining_drift,
        "RemovalBlocked": int(result.removal_blocked),
        "CapacityUtilization": capacity_utilization,
    }
    if daily:
        values["DailyCheckCompleted"] = 1
    cloudwatch.put_metric_data(
        Namespace=METRIC_NAMESPACE,
        MetricData=[
            {
                "MetricName": name,
                "Value": value,
                "Unit": "Percent" if name == "CapacityUtilization" else "Count",
                "Dimensions": [{"Name": "PrefixListId", "Value": prefix_list_id}],
            }
            for name, value in values.items()
        ],
    )


def reconcile(
    *,
    ec2,
    cloudwatch,
    context,
    prefix_list_id: str,
    desired: set[str],
    dry_run: bool,
    max_removal_percent: int,
    daily: bool = False,
) -> Result:
    """Reconcile desired CIDRs, adding before conditionally removing entries."""
    metadata, current = _snapshot(ec2, prefix_list_id, context)
    plan = build_plan(
        current=current,
        desired=desired,
        max_entries=metadata["MaxEntries"],
        max_removal_percent=max_removal_percent,
    )
    audit(
        "reconciliation_plan",
        prefix_list_id=prefix_list_id,
        version=metadata["Version"],
        dry_run=dry_run,
        additions=sorted(plan.additions),
        removals=sorted(plan.removals),
        removal_blocked=plan.removal_blocked,
    )

    if not dry_run:
        for addition_batch in batches(plan.additions):
            metadata, current = _modify_and_verify(
                ec2,
                context,
                prefix_list_id,
                metadata,
                current,
                additions=addition_batch,
            )
        if not plan.removal_blocked:
            for removal_batch in batches(plan.removals):
                metadata, current = _modify_and_verify(
                    ec2,
                    context,
                    prefix_list_id,
                    metadata,
                    current,
                    removals=removal_batch,
                )

    result = Result(
        remaining_drift=len(current ^ desired),
        removal_blocked=plan.removal_blocked,
        desired_count=len(desired),
        current_count=len(current),
    )
    _publish_metrics(
        cloudwatch,
        prefix_list_id,
        result,
        plan.capacity_utilization,
        daily,
    )
    return result


def validate_event(event: object, expected_topic_arn: str) -> str:
    """Accept only the configured daily event or records from the official SNS topic."""
    if event == {"trigger": "daily-compliance"}:
        return "daily"
    if not isinstance(event, dict):
        raise ValueError("Unexpected reconciliation trigger")
    records = event.get("Records")
    if not isinstance(records, list) or not records:
        raise ValueError("Unexpected reconciliation trigger")
    for record in records:
        if not isinstance(record, dict) or record.get("EventSource") != "aws:sns":
            raise ValueError("Unexpected reconciliation trigger")
        sns = record.get("Sns")
        if not isinstance(sns, dict) or sns.get("TopicArn") != expected_topic_arn:
            raise ValueError("Unexpected reconciliation trigger")
    return "sns"


def _configuration() -> tuple[str, str, bool, int]:
    """Validate all Lambda environment variables at the system boundary."""
    prefix_list_id = os.environ.get("PREFIX_LIST_ID", "")
    topic_arn = os.environ.get("IP_TOPIC_ARN", "")
    dry_run_value = os.environ.get("DRY_RUN", "")
    removal_value = os.environ.get("MAX_REMOVAL_PERCENT", "")

    if not PREFIX_LIST_ID_PATTERN.fullmatch(prefix_list_id):
        raise ValueError("PREFIX_LIST_ID is invalid")
    if topic_arn != IP_TOPIC_ARN:
        raise ValueError("IP_TOPIC_ARN is invalid")
    if dry_run_value not in {"true", "false"}:
        raise ValueError("DRY_RUN must be true or false")
    if not removal_value.isascii() or not removal_value.isdecimal():
        raise ValueError("MAX_REMOVAL_PERCENT must be an integer")
    max_removal_percent = int(removal_value)
    if not 0 <= max_removal_percent <= 100:
        raise ValueError("MAX_REMOVAL_PERCENT must be between 0 and 100")
    return prefix_list_id, topic_arn, dry_run_value == "true", max_removal_percent


def run(
    event: object,
    context,
    *,
    ec2,
    cloudwatch,
    downloader: Callable[[], bytes] = download_feed,
) -> Result:
    """Validate a trigger, fetch the current publication, and reconcile it."""
    prefix_list_id, topic_arn, dry_run, max_removal_percent = _configuration()
    trigger = validate_event(event, topic_arn)
    desired = parse_global_accelerator_ipv4(downloader())
    audit("reconciliation_started", trigger=trigger, desired_count=len(desired))
    return reconcile(
        ec2=ec2,
        cloudwatch=cloudwatch,
        context=context,
        prefix_list_id=prefix_list_id,
        desired=desired,
        dry_run=dry_run,
        max_removal_percent=max_removal_percent,
        daily=trigger == "daily",
    )


def handler(event, context):
    """AWS Lambda entry point; construct bounded-retry clients and run."""
    import boto3
    from botocore.config import Config

    config = Config(
        connect_timeout=4,
        read_timeout=8,
        retries={"mode": "standard", "total_max_attempts": 3},
    )
    return run(
        event,
        context,
        ec2=boto3.client("ec2", config=config),
        cloudwatch=boto3.client("cloudwatch", config=config),
    )._asdict()
