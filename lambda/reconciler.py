"""Maintain an IPv4 EC2 prefix list from AWS Global Accelerator ranges."""

from __future__ import annotations

import hashlib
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
ENTRY_DESCRIPTION = "AWS Global Accelerator"

LOG = logging.getLogger(__name__)
LOG.setLevel(logging.INFO)


class Plan(NamedTuple):
    """The deterministic difference between current and desired CIDRs."""

    additions: set[str]
    removals: set[str]
    capacity_utilization: float


class Result(NamedTuple):
    """The outcome returned to tests and direct operator invocations."""

    remaining_drift: int
    extra_count: int
    removed_count: int
    removal_blocked: bool
    desired_count: int
    current_count: int


class Publication(NamedTuple):
    """Validated AWS publication identity and Global Accelerator IPv4 set."""

    token: int
    sha256: str
    cidrs: set[str]


class Notice(NamedTuple):
    """Validated identity fields from the AWS SNS change notification."""

    token: int
    md5: str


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


def parse_publication(raw: bytes) -> Publication:
    """Validate and identify one AWS Global Accelerator IPv4 publication."""
    try:
        publication = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError("AWS IP-ranges publication is not valid JSON") from error

    if not isinstance(publication, dict):
        raise ValueError("AWS IP-ranges publication must be a JSON object")

    token = publication.get("syncToken")
    if not isinstance(token, str) or not token.isascii() or not token.isdecimal():
        raise ValueError("AWS IP-ranges syncToken must be a decimal string")
    numeric_token = int(token)
    if numeric_token <= 0:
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
    return Publication(
        token=numeric_token,
        sha256=hashlib.sha256(raw).hexdigest(),
        cidrs=result,
    )


def parse_global_accelerator_ipv4(raw: bytes) -> set[str]:
    """Return exact Global Accelerator IPv4 CIDRs from a validated publication."""
    return parse_publication(raw).cidrs


def validate_watermark(prior: dict, publication: Publication) -> None:
    """Reject publication rollback or changed bytes under an accepted token."""
    prior_token = int(prior.get("token", 0))
    if publication.token < prior_token:
        raise ValueError("AWS publication predates the persisted watermark")
    if publication.token == prior_token and prior.get("sha256") != publication.sha256:
        raise ValueError("AWS publication content changed for the same syncToken")


def validate_notice_publication(notice: Notice, raw: bytes) -> Publication:
    """Accept an equal verified publication or a newer fixed-URL publication."""
    publication = parse_publication(raw)
    if publication.token < notice.token:
        raise ValueError("Downloaded AWS publication predates the SNS notice")
    if publication.token == notice.token:
        actual_md5 = hashlib.md5(raw, usedforsecurity=False).hexdigest()
        if actual_md5 != notice.md5:
            raise ValueError("AWS publication checksum does not match SNS notice")
    return publication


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
) -> Plan:
    """Calculate exact mirror changes and require room to add before removing."""
    if max_entries <= 0:
        raise ValueError("Prefix-list capacity must be positive")

    additions = desired - current
    removals = current - desired
    required_size = len(current | desired)
    if required_size > max_entries:
        raise ValueError(
            "Adding desired entries would exceed prefix-list capacity; increase capacity"
        )

    return Plan(
        additions=additions,
        removals=removals,
        capacity_utilization=100 * len(desired) / max_entries,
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
            entries = set()
            for page in pages:
                for entry in page.get("Entries", []):
                    cidr = entry["Cidr"]
                    if entry.get("Description") != ENTRY_DESCRIPTION:
                        raise RuntimeError(
                            f"Prefix-list entry ownership is unknown: {cidr}"
                        )
                    entries.add(cidr)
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
    """Apply one version-guarded batch and verify its complete result."""
    addition_set = set(additions)
    removal_set = set(removals)
    if addition_set & removal_set:
        raise ValueError("A CIDR cannot be added and removed in the same batch")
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
            {"Cidr": cidr, "Description": ENTRY_DESCRIPTION}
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
    """Publish exact drift, removal activity, capacity, and heartbeat metrics."""
    values = {
        "DriftCount": result.remaining_drift,
        "ExtraCIDRCount": result.extra_count,
        "RemovalExecuted": result.removed_count,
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


def _publish_removal_intent(cloudwatch, prefix_list_id: str, count: int) -> None:
    """Create an observable audit signal before the first destructive request."""
    cloudwatch.put_metric_data(
        Namespace=METRIC_NAMESPACE,
        MetricData=[{
            "MetricName": "RemovalProposed",
            "Value": count,
            "Unit": "Count",
            "Dimensions": [{"Name": "PrefixListId", "Value": prefix_list_id}],
        }],
    )


def reconcile(
    *,
    ec2,
    cloudwatch,
    context,
    prefix_list_id: str,
    desired: set[str],
    dry_run: bool,
    daily: bool = False,
    automatic_removal_enabled: bool = False,
    max_removal_percent: int = 10,
    max_removals_per_run: int = 25,
    managed_cidrs: set[str] | None = None,
) -> Result:
    """Converge to the exact desired set with guarded, verified removals."""
    if not 0 <= max_removal_percent <= 100:
        raise ValueError("max_removal_percent must be between 0 and 100")
    if max_removals_per_run < 0:
        raise ValueError("max_removals_per_run must not be negative")

    metadata, current = _snapshot(ec2, prefix_list_id, context)
    plan = build_plan(
        current=current,
        desired=desired,
        max_entries=metadata["MaxEntries"],
    )
    audit(
        "reconciliation_plan",
        prefix_list_id=prefix_list_id,
        version=metadata["Version"],
        dry_run=dry_run,
        additions=sorted(plan.additions),
        removals=sorted(plan.removals),
    )

    removal_blocked = bool(plan.removals) and (
        not automatic_removal_enabled
        or len(plan.removals) > max_removals_per_run
        or 100 * len(plan.removals) > len(desired) * max_removal_percent
        or managed_cidrs is None
        or not plan.removals <= managed_cidrs
    )
    removed_count = 0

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

        if not removal_blocked:
            if plan.removals:
                _publish_removal_intent(
                    cloudwatch,
                    prefix_list_id,
                    len(plan.removals),
                )
            for removal_batch in batches(plan.removals):
                metadata, current = _modify_and_verify(
                    ec2,
                    context,
                    prefix_list_id,
                    metadata,
                    current,
                    removals=removal_batch,
                )
                removed_count += len(removal_batch)

    if not dry_run and not removal_blocked and current != desired:
        raise RuntimeError("Final prefix-list entries do not exactly match publication")

    result = Result(
        remaining_drift=len(desired ^ current),
        extra_count=len(current - desired),
        removed_count=removed_count,
        removal_blocked=removal_blocked,
        desired_count=len(desired),
        current_count=len(current),
    )
    _publish_metrics(
        cloudwatch,
        prefix_list_id,
        result,
        100 * len(current) / metadata["MaxEntries"],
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
    notice_from_event(event, expected_topic_arn)
    return "sns"


def notice_from_event(event: dict, expected_topic_arn: str) -> Notice:
    """Validate AWS SNS publication messages and return the newest notice."""
    notices = []
    for record in event["Records"]:
        sns = record["Sns"]
        if sns.get("TopicArn") != expected_topic_arn:
            raise ValueError("Unexpected SNS source")
        try:
            message = json.loads(sns["Message"])
        except (KeyError, TypeError, json.JSONDecodeError) as error:
            raise ValueError("Invalid AWS SNS publication message") from error
        token = message.get("synctoken")
        md5 = message.get("md5")
        if (
            message.get("url") != FEED_URL
            or not isinstance(token, str)
            or not token.isascii()
            or not token.isdecimal()
            or not isinstance(md5, str)
            or not re.fullmatch(r"[0-9a-fA-F]{32}", md5)
        ):
            raise ValueError("Unexpected AWS SNS publication fields")
        notices.append(Notice(int(token), md5.lower()))

    if any(notice.token <= 0 for notice in notices):
        raise ValueError("SNS publication token must be positive")

    newest_token = max(notice.token for notice in notices)
    newest = [notice for notice in notices if notice.token == newest_token]
    if len({notice.md5 for notice in newest}) != 1:
        raise ValueError("Conflicting SNS checksums for the latest publication")
    return newest[0]


def _configuration() -> tuple[str, str, bool, bool, int, int, str]:
    """Validate all Lambda environment variables at the system boundary."""
    prefix_list_id = os.environ.get("PREFIX_LIST_ID", "")
    topic_arn = os.environ.get("IP_TOPIC_ARN", "")
    dry_run_value = os.environ.get("DRY_RUN", "")
    removal_value = os.environ.get("AUTOMATIC_REMOVAL_ENABLED", "")
    removal_percent_value = os.environ.get("MAX_REMOVAL_PERCENT", "")
    removal_count_value = os.environ.get("MAX_REMOVALS_PER_RUN", "")
    state_table = os.environ.get("STATE_TABLE", "")

    if not PREFIX_LIST_ID_PATTERN.fullmatch(prefix_list_id):
        raise ValueError("PREFIX_LIST_ID is invalid")
    if topic_arn != IP_TOPIC_ARN:
        raise ValueError("IP_TOPIC_ARN is invalid")
    if dry_run_value not in {"true", "false"}:
        raise ValueError("DRY_RUN must be true or false")
    if removal_value not in {"true", "false"}:
        raise ValueError("AUTOMATIC_REMOVAL_ENABLED must be true or false")
    try:
        removal_percent = int(removal_percent_value)
        removal_count = int(removal_count_value)
    except ValueError as error:
        raise ValueError("Removal limits must be integers") from error
    if not 0 <= removal_percent <= 100 or removal_count < 0:
        raise ValueError("Removal limits are outside their allowed range")
    if not state_table:
        raise ValueError("STATE_TABLE is required")
    return (
        prefix_list_id,
        topic_arn,
        dry_run_value == "true",
        removal_value == "true",
        removal_percent,
        removal_count,
        state_table,
    )


def accept_publication(
    table,
    prefix_list_id: str,
    publication: Publication,
    write: bool,
) -> dict:
    """Validate and conditionally persist the highest accepted publication."""
    response = table.get_item(
        Key={"prefix_list_id": prefix_list_id},
        ConsistentRead=True,
    )
    prior = response.get("Item", {})
    validate_watermark(prior, publication)
    if not write:
        return prior
    item = {
        "prefix_list_id": prefix_list_id,
        "token": publication.token,
        "sha256": publication.sha256,
    }
    if "managed_cidrs" in prior:
        item["managed_cidrs"] = prior["managed_cidrs"]
    table.put_item(
        Item=item,
        ConditionExpression=(
            "attribute_not_exists(#token) OR #token < :token OR "
            "(#token = :token AND #digest = :digest)"
        ),
        ExpressionAttributeNames={"#token": "token", "#digest": "sha256"},
        ExpressionAttributeValues={
            ":token": publication.token,
            ":digest": publication.sha256,
        },
    )
    return prior


def save_managed_cidrs(
    table,
    prefix_list_id: str,
    publication: Publication,
    managed_cidrs: set[str],
) -> None:
    """Record the exact feed set adopted by this dedicated prefix-list writer."""
    table.put_item(
        Item={
            "prefix_list_id": prefix_list_id,
            "token": publication.token,
            "sha256": publication.sha256,
            "managed_cidrs": sorted(managed_cidrs),
        },
        ConditionExpression="#token = :token AND #digest = :digest",
        ExpressionAttributeNames={"#token": "token", "#digest": "sha256"},
        ExpressionAttributeValues={
            ":token": publication.token,
            ":digest": publication.sha256,
        },
    )


def run(
    event: object,
    context,
    *,
    ec2,
    cloudwatch,
    table,
    downloader: Callable[[], bytes] = download_feed,
) -> Result:
    """Validate a trigger, fetch the current publication, and reconcile it."""
    (
        prefix_list_id,
        topic_arn,
        dry_run,
        automatic_removal_enabled,
        max_removal_percent,
        max_removals_per_run,
        _state_table,
    ) = _configuration()
    trigger = validate_event(event, topic_arn)
    raw = downloader()
    publication = (
        validate_notice_publication(notice_from_event(event, topic_arn), raw)
        if trigger == "sns"
        else parse_publication(raw)
    )
    prior = accept_publication(table, prefix_list_id, publication, write=not dry_run)
    audit(
        "reconciliation_started",
        trigger=trigger,
        feed_token=publication.token,
        feed_sha256=publication.sha256,
        desired_count=len(publication.cidrs),
    )
    prior_managed = (
        set(prior["managed_cidrs"])
        if "managed_cidrs" in prior
        else None
    )
    result = reconcile(
        ec2=ec2,
        cloudwatch=cloudwatch,
        context=context,
        prefix_list_id=prefix_list_id,
        desired=publication.cidrs,
        dry_run=dry_run,
        daily=trigger == "daily",
        automatic_removal_enabled=automatic_removal_enabled,
        max_removal_percent=max_removal_percent,
        max_removals_per_run=max_removals_per_run,
        managed_cidrs=prior_managed,
    )
    if not dry_run:
        adopted = (
            set(publication.cidrs)
            if prior_managed is None
            else prior_managed | publication.cidrs
        )
        if not result.removal_blocked and result.remaining_drift == 0:
            adopted = set(publication.cidrs)
        save_managed_cidrs(table, prefix_list_id, publication, adopted)
    return result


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
        table=boto3.resource("dynamodb", config=config).Table(os.environ["STATE_TABLE"]),
    )._asdict()
