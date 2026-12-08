"""Tests for the IPv4 Global Accelerator prefix-list reconciler."""

import importlib.util
import hashlib
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch


MODULE_PATH = Path(__file__).parents[1] / "lambda" / "reconciler.py"
SPEC = importlib.util.spec_from_file_location("reconciler", MODULE_PATH)
reconciler = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(reconciler)


def feed(*prefixes):
    """Build a minimal AWS IP-ranges publication for a test."""
    return json.dumps(
        {
            "syncToken": "1796500000",
            "createDate": "2026-12-06-00-00-00",
            "prefixes": list(prefixes),
            "ipv6_prefixes": [
                {
                    "ipv6_prefix": "2001:db8::/48",
                    "region": "GLOBAL",
                    "service": "GLOBALACCELERATOR",
                    "network_border_group": "GLOBAL",
                }
            ],
        }
    ).encode()


def record(cidr, service="GLOBALACCELERATOR"):
    return {
        "ip_prefix": cidr,
        "region": "GLOBAL",
        "service": service,
        "network_border_group": "GLOBAL",
    }


class FakePaginator:
    def __init__(self, ec2):
        self.ec2 = ec2

    def paginate(self, **kwargs):
        self.ec2.target_versions.append(kwargs["TargetVersion"])
        return [{"Entries": [
            {"Cidr": cidr, "Description": self.ec2.descriptions.get(cidr, "")}
            for cidr in sorted(self.ec2.entries)
        ]}]


class FakeEC2:
    """Immediate, in-memory model of the EC2 prefix-list APIs used by Lambda."""

    def __init__(self, entries=(), max_entries=20, descriptions=None):
        self.entries = set(entries)
        self.descriptions = {
            cidr: "AWS Global Accelerator" for cidr in self.entries
        }
        if descriptions:
            self.descriptions.update(descriptions)
        self.max_entries = max_entries
        self.version = 1
        self.modify_calls = []
        self.target_versions = []

    def describe_managed_prefix_lists(self, **kwargs):
        return {
            "PrefixLists": [
                {
                    "PrefixListId": kwargs["PrefixListIds"][0],
                    "AddressFamily": "IPv4",
                    "MaxEntries": self.max_entries,
                    "Version": self.version,
                    "State": "modify-complete",
                }
            ]
        }

    def get_paginator(self, name):
        if name != "get_managed_prefix_list_entries":
            raise AssertionError(name)
        return FakePaginator(self)

    def modify_managed_prefix_list(self, **request):
        if request["CurrentVersion"] != self.version:
            raise RuntimeError("stale version")
        self.modify_calls.append(request)
        self.entries.update(item["Cidr"] for item in request.get("AddEntries", []))
        self.descriptions.update(
            {item["Cidr"]: item.get("Description", "") for item in request.get("AddEntries", [])}
        )
        self.entries.difference_update(
            item["Cidr"] for item in request.get("RemoveEntries", [])
        )
        for item in request.get("RemoveEntries", []):
            self.descriptions.pop(item["Cidr"], None)
        self.version += 1
        return {"PrefixList": {"Version": self.version}}


class FakeCloudWatch:
    def __init__(self):
        self.calls = []

    def put_metric_data(self, **request):
        self.calls.append(request)


class FailingCloudWatch(FakeCloudWatch):
    def put_metric_data(self, **request):
        raise RuntimeError("CloudWatch unavailable")


class FakeTable:
    def __init__(self, item=None):
        self.item = item
        self.put_calls = []

    def get_item(self, **request):
        return {"Item": self.item} if self.item else {}

    def put_item(self, **request):
        self.put_calls.append(request)
        self.item = request["Item"]


class FakeContext:
    def get_remaining_time_in_millis(self):
        return 120_000


class ExpiringContext:
    def get_remaining_time_in_millis(self):
        return 20_000


class FeedTests(unittest.TestCase):
    def test_extracts_only_global_accelerator_ipv4(self):
        raw = feed(
            record("3.2.1.0/24"),
            record("192.0.2.0/24", service="EC2"),
            record("3.2.2.0/24"),
        )

        self.assertEqual(
            reconciler.parse_global_accelerator_ipv4(raw),
            {"3.2.1.0/24", "3.2.2.0/24"},
        )

    def test_rejects_publication_without_valid_sync_token(self):
        raw = json.dumps(
            {"syncToken": 123, "createDate": "date", "prefixes": [record("3.2.1.0/24")]}
        ).encode()

        with self.assertRaisesRegex(ValueError, "syncToken"):
            reconciler.parse_global_accelerator_ipv4(raw)

    def test_rejects_empty_global_accelerator_set(self):
        with self.assertRaisesRegex(ValueError, "zero"):
            reconciler.parse_global_accelerator_ipv4(feed(record("192.0.2.0/24", "EC2")))

    def test_rejects_noncanonical_or_default_route(self):
        for cidr in ("3.2.1.1/24", "0.0.0.0/0"):
            with self.subTest(cidr=cidr), self.assertRaises(ValueError):
                reconciler.parse_global_accelerator_ipv4(feed(record(cidr)))

    def test_rejects_stale_or_conflicting_publication_watermark(self):
        current = reconciler.parse_publication(feed(record("3.2.1.0/24")))

        with self.assertRaisesRegex(ValueError, "predates"):
            reconciler.validate_watermark(
                {"token": current.token + 1, "sha256": current.sha256},
                current,
            )
        with self.assertRaisesRegex(ValueError, "changed"):
            reconciler.validate_watermark(
                {"token": current.token, "sha256": "0" * 64},
                current,
            )

    def test_allows_same_publication_retry(self):
        current = reconciler.parse_publication(feed(record("3.2.1.0/24")))

        reconciler.validate_watermark(
            {"token": current.token, "sha256": current.sha256},
            current,
        )

    def test_dry_run_reads_but_does_not_write_publication_watermark(self):
        publication = reconciler.parse_publication(feed(record("3.2.1.0/24")))
        table = FakeTable()

        reconciler.accept_publication(
            table,
            "pl-0123456789abcdef0",
            publication,
            write=False,
        )

        self.assertEqual(table.put_calls, [])

    def test_write_mode_conditionally_persists_publication_watermark(self):
        publication = reconciler.parse_publication(feed(record("3.2.1.0/24")))
        table = FakeTable()

        reconciler.accept_publication(
            table,
            "pl-0123456789abcdef0",
            publication,
            write=True,
        )

        self.assertEqual(table.item["token"], publication.token)
        self.assertEqual(table.item["sha256"], publication.sha256)
        self.assertIn("ConditionExpression", table.put_calls[0])


class PlanTests(unittest.TestCase):
    def test_calculates_additions_and_removals(self):
        plan = reconciler.build_plan(
            current={"10.0.0.0/24", "10.0.1.0/24"},
            desired={"10.0.1.0/24", "10.0.2.0/24"},
            max_entries=10,
        )

        self.assertEqual(plan.additions, {"10.0.2.0/24"})
        self.assertEqual(plan.removals, {"10.0.0.0/24"})

    def test_rejects_add_before_remove_capacity_overflow(self):
        with self.assertRaisesRegex(ValueError, "capacity"):
            reconciler.build_plan(
                current={"10.0.0.0/24", "10.0.1.0/24"},
                desired={"10.0.1.0/24", "10.0.2.0/24"},
                max_entries=2,
            )

    def test_batches_deterministically(self):
        values = {f"10.0.{number}.0/24" for number in range(5)}
        batches = list(reconciler.batches(values, size=2))

        self.assertEqual([len(batch) for batch in batches], [2, 2, 1])
        self.assertEqual([item for batch in batches for item in batch], sorted(values))


class ReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.cloudwatch = FakeCloudWatch()
        self.context = FakeContext()

    def test_dry_run_does_not_modify_prefix_list(self):
        ec2 = FakeEC2(entries={"10.0.0.0/24"})

        result = reconciler.reconcile(
            ec2=ec2,
            cloudwatch=self.cloudwatch,
            context=self.context,
            prefix_list_id="pl-0123456789abcdef0",
            desired={"10.0.1.0/24"},
            dry_run=True,
        )

        self.assertEqual(ec2.modify_calls, [])
        self.assertEqual(result.remaining_drift, 2)
        self.assertEqual(result.extra_count, 1)

    def test_unknown_entry_ownership_blocks_reconciliation(self):
        ec2 = FakeEC2(
            entries={"10.0.0.0/24"},
            descriptions={"10.0.0.0/24": "Manually managed exception"},
        )

        with self.assertRaisesRegex(RuntimeError, "ownership"):
            reconciler.reconcile(
                ec2=ec2,
                cloudwatch=self.cloudwatch,
                context=self.context,
                prefix_list_id="pl-0123456789abcdef0",
                desired={"10.0.1.0/24"},
                dry_run=False,
                automatic_removal_enabled=True,
            )

    def test_adds_before_removing_and_finishes_as_exact_mirror(self):
        ec2 = FakeEC2(entries={"10.0.0.0/24"})

        result = reconciler.reconcile(
            ec2=ec2,
            cloudwatch=self.cloudwatch,
            context=self.context,
            prefix_list_id="pl-0123456789abcdef0",
            desired={"10.0.1.0/24"},
            dry_run=False,
            automatic_removal_enabled=True,
            max_removal_percent=100,
            max_removals_per_run=10,
            managed_cidrs={"10.0.0.0/24"},
        )

        self.assertEqual(len(ec2.modify_calls), 2)
        self.assertIn("AddEntries", ec2.modify_calls[0])
        self.assertNotIn("RemoveEntries", ec2.modify_calls[0])
        self.assertIn("RemoveEntries", ec2.modify_calls[1])
        self.assertNotIn("AddEntries", ec2.modify_calls[1])
        self.assertEqual(ec2.entries, {"10.0.1.0/24"})
        self.assertEqual(result.remaining_drift, 0)
        self.assertEqual(result.removed_count, 1)
        self.assertEqual(ec2.target_versions, [1, 2, 3])

    def test_removal_disabled_reports_blocked_without_removing(self):
        ec2 = FakeEC2(entries={"10.0.0.0/24", "10.0.1.0/24"})

        result = reconciler.reconcile(
            ec2=ec2,
            cloudwatch=self.cloudwatch,
            context=self.context,
            prefix_list_id="pl-0123456789abcdef0",
            desired={"10.0.2.0/24"},
            dry_run=False,
            automatic_removal_enabled=False,
        )

        self.assertEqual(len(ec2.modify_calls), 1)
        self.assertIn("AddEntries", ec2.modify_calls[0])
        self.assertTrue(all("RemoveEntries" not in call for call in ec2.modify_calls))
        self.assertEqual(result.remaining_drift, 2)
        self.assertEqual(result.extra_count, 2)
        self.assertTrue(result.removal_blocked)
        metric_values = {
            item["MetricName"]: item["Value"]
            for item in self.cloudwatch.calls[-1]["MetricData"]
        }
        self.assertEqual(metric_values["RemovalBlocked"], 1)

    def test_removal_threshold_blocks_large_feed_shrink(self):
        ec2 = FakeEC2(entries={"10.0.0.0/24", "10.0.1.0/24", "10.0.2.0/24"})

        result = reconciler.reconcile(
            ec2=ec2,
            cloudwatch=self.cloudwatch,
            context=self.context,
            prefix_list_id="pl-0123456789abcdef0",
            desired={"10.0.2.0/24"},
            dry_run=False,
            automatic_removal_enabled=True,
            max_removal_percent=10,
            max_removals_per_run=10,
            managed_cidrs={"10.0.0.0/24", "10.0.1.0/24", "10.0.2.0/24"},
        )

        self.assertEqual(ec2.modify_calls, [])
        self.assertEqual(ec2.entries, {"10.0.0.0/24", "10.0.1.0/24", "10.0.2.0/24"})
        self.assertTrue(result.removal_blocked)

    def test_batches_and_verifies_more_than_one_removal_api_batch(self):
        stale = {f"10.0.{number}.0/24" for number in range(105)}
        desired = {f"10.1.{number}.0/24" for number in range(106)}
        current = stale | desired
        ec2 = FakeEC2(entries=current, max_entries=220)

        result = reconciler.reconcile(
            ec2=ec2,
            cloudwatch=self.cloudwatch,
            context=self.context,
            prefix_list_id="pl-0123456789abcdef0",
            desired=desired,
            dry_run=False,
            automatic_removal_enabled=True,
            max_removal_percent=100,
            max_removals_per_run=200,
            managed_cidrs=current,
        )

        self.assertEqual([len(call["RemoveEntries"]) for call in ec2.modify_calls], [100, 5])
        self.assertEqual(result.remaining_drift, 0)
        self.assertEqual(ec2.entries, desired)

    def test_same_publication_retry_cannot_weaken_removal_percentage_gate(self):
        desired = {f"10.0.{number}.0/24" for number in range(91)}
        stale = {f"192.0.2.{number}/32" for number in range(9)}
        ec2 = FakeEC2(entries=desired | stale, max_entries=120)

        result = reconciler.reconcile(
            ec2=ec2,
            cloudwatch=self.cloudwatch,
            context=self.context,
            prefix_list_id="pl-0123456789abcdef0",
            desired=desired,
            dry_run=False,
            automatic_removal_enabled=True,
            max_removal_percent=9,
            max_removals_per_run=20,
            managed_cidrs=stale,
        )

        self.assertTrue(result.removal_blocked)
        self.assertEqual(ec2.modify_calls, [])

    def test_matching_description_does_not_authorize_untracked_removal(self):
        ec2 = FakeEC2(entries={"10.0.0.0/24", "10.0.1.0/24"})

        result = reconciler.reconcile(
            ec2=ec2,
            cloudwatch=self.cloudwatch,
            context=self.context,
            prefix_list_id="pl-0123456789abcdef0",
            desired={"10.0.1.0/24"},
            dry_run=False,
            automatic_removal_enabled=True,
            max_removal_percent=100,
            max_removals_per_run=10,
            managed_cidrs=set(),
        )

        self.assertTrue(result.removal_blocked)
        self.assertEqual(ec2.modify_calls, [])

    def test_removal_does_not_start_when_audit_metric_cannot_publish(self):
        ec2 = FakeEC2(entries={"10.0.0.0/24", "10.0.1.0/24"})

        with self.assertRaisesRegex(RuntimeError, "CloudWatch"):
            reconciler.reconcile(
                ec2=ec2,
                cloudwatch=FailingCloudWatch(),
                context=self.context,
                prefix_list_id="pl-0123456789abcdef0",
                desired={"10.0.1.0/24"},
                dry_run=False,
                automatic_removal_enabled=True,
                max_removal_percent=100,
                max_removals_per_run=10,
                managed_cidrs={"10.0.0.0/24"},
            )

        self.assertEqual(ec2.modify_calls, [])

    def test_reconciles_more_than_one_ec2_api_batch(self):
        desired = {f"10.0.{number}.0/24" for number in range(105)}
        ec2 = FakeEC2(max_entries=120)

        result = reconciler.reconcile(
            ec2=ec2,
            cloudwatch=self.cloudwatch,
            context=self.context,
            prefix_list_id="pl-0123456789abcdef0",
            desired=desired,
            dry_run=False,
        )

        self.assertEqual([len(call["AddEntries"]) for call in ec2.modify_calls], [100, 5])
        self.assertEqual(result.remaining_drift, 0)

    def test_times_out_instead_of_waiting_on_stuck_prefix_list(self):
        ec2 = FakeEC2()
        original_describe = ec2.describe_managed_prefix_lists

        def pending(**kwargs):
            response = original_describe(**kwargs)
            response["PrefixLists"][0]["State"] = "modify-in-progress"
            return response

        ec2.describe_managed_prefix_lists = pending

        with self.assertRaisesRegex(TimeoutError, "Insufficient"):
            reconciler.reconcile(
                ec2=ec2,
                cloudwatch=self.cloudwatch,
                context=ExpiringContext(),
                prefix_list_id="pl-0123456789abcdef0",
                desired={"10.0.0.0/24"},
                dry_run=False,
            )

    def test_rejects_unexpected_version_after_update(self):
        ec2 = FakeEC2(entries={"10.0.0.0/24"})
        metadata = ec2.describe_managed_prefix_lists(
            PrefixListIds=["pl-0123456789abcdef0"]
        )["PrefixLists"][0]

        with patch.object(
            reconciler,
            "_snapshot",
            return_value=(
                {**metadata, "Version": metadata["Version"] + 2},
                {"10.0.0.0/24", "10.0.1.0/24"},
            ),
        ), self.assertRaisesRegex(RuntimeError, "differ"):
            reconciler._modify_and_verify(
                ec2,
                self.context,
                "pl-0123456789abcdef0",
                metadata,
                {"10.0.0.0/24"},
                additions={"10.0.1.0/24"},
            )

    def test_rejects_unexpected_entries_after_update(self):
        ec2 = FakeEC2(entries={"10.0.0.0/24"})
        metadata = ec2.describe_managed_prefix_lists(
            PrefixListIds=["pl-0123456789abcdef0"]
        )["PrefixLists"][0]

        with patch.object(
            reconciler,
            "_snapshot",
            return_value=(
                {**metadata, "Version": metadata["Version"] + 1},
                {"10.0.0.0/24"},
            ),
        ), self.assertRaisesRegex(RuntimeError, "differ"):
            reconciler._modify_and_verify(
                ec2,
                self.context,
                "pl-0123456789abcdef0",
                metadata,
                {"10.0.0.0/24"},
                additions={"10.0.1.0/24"},
            )

    def test_removal_update_is_version_guarded_and_verified(self):
        ec2 = FakeEC2(entries={"10.0.0.0/24", "10.0.1.0/24"})
        metadata = ec2.describe_managed_prefix_lists(
            PrefixListIds=["pl-0123456789abcdef0"]
        )["PrefixLists"][0]

        updated, actual = reconciler._modify_and_verify(
            ec2,
            self.context,
            "pl-0123456789abcdef0",
            metadata,
            {"10.0.0.0/24", "10.0.1.0/24"},
            removals={"10.0.0.0/24"},
        )

        self.assertEqual(ec2.modify_calls[0]["CurrentVersion"], 1)
        self.assertEqual(actual, {"10.0.1.0/24"})
        self.assertEqual(updated["Version"], 2)

    def test_rejects_unexpected_event(self):
        with self.assertRaisesRegex(ValueError, "trigger"):
            reconciler.validate_event({"anything": "else"}, "arn:expected")

    def test_accepts_daily_and_expected_sns_events(self):
        self.assertEqual(
            reconciler.validate_event({"trigger": "daily-compliance"}, "arn:expected"),
            "daily",
        )
        raw = feed(record("3.2.1.0/24"))
        event = {
            "Records": [
                {
                    "EventSource": "aws:sns",
                    "Sns": {
                        "TopicArn": "arn:expected",
                        "Message": json.dumps({
                            "url": reconciler.FEED_URL,
                            "synctoken": "1796500000",
                            "md5": hashlib.md5(raw, usedforsecurity=False).hexdigest(),
                        }),
                    },
                }
            ]
        }
        self.assertEqual(reconciler.validate_event(event, "arn:expected"), "sns")

    def test_rejects_matching_sns_token_with_wrong_checksum(self):
        raw = feed(record("3.2.1.0/24"))
        notice = reconciler.Notice(token=1796500000, md5="0" * 32)

        with self.assertRaisesRegex(ValueError, "checksum"):
            reconciler.validate_notice_publication(notice, raw)

    def test_handler_downloads_current_feed_for_either_trigger(self):
        ec2 = FakeEC2(entries={"3.2.1.0/24"})
        cloudwatch = FakeCloudWatch()
        env = {
            "PREFIX_LIST_ID": "pl-0123456789abcdef0",
            "IP_TOPIC_ARN": (
                "arn:aws:sns:us-east-1:806199016981:AmazonIpSpaceChanged"
            ),
            "DRY_RUN": "true",
            "AUTOMATIC_REMOVAL_ENABLED": "false",
            "MAX_REMOVAL_PERCENT": "10",
            "MAX_REMOVALS_PER_RUN": "25",
            "STATE_TABLE": "test-state",
        }

        with patch.dict(os.environ, env, clear=True):
            result = reconciler.run(
                {"trigger": "daily-compliance"},
                FakeContext(),
                ec2=ec2,
                cloudwatch=cloudwatch,
                table=FakeTable(),
                downloader=lambda: feed(record("3.2.1.0/24")),
            )

        self.assertEqual(result.remaining_drift, 0)
        self.assertEqual(cloudwatch.calls[-1]["Namespace"], "SFTP/GAAllowlist")
        metric_names = {
            item["MetricName"] for item in cloudwatch.calls[-1]["MetricData"]
        }
        self.assertIn("DailyCheckCompleted", metric_names)

    def test_rejects_similar_but_unexpected_aws_topic(self):
        env = {
            "PREFIX_LIST_ID": "pl-0123456789abcdef0",
            "IP_TOPIC_ARN": "arn:aws:sns:us-east-1:806199016981:OtherTopic",
            "DRY_RUN": "true",
            "AUTOMATIC_REMOVAL_ENABLED": "false",
            "MAX_REMOVAL_PERCENT": "10",
            "MAX_REMOVALS_PER_RUN": "25",
            "STATE_TABLE": "test-state",
        }

        with patch.dict(os.environ, env, clear=True), self.assertRaisesRegex(
            ValueError, "IP_TOPIC_ARN"
        ):
            reconciler.run(
                {"trigger": "daily-compliance"},
                FakeContext(),
                ec2=FakeEC2(),
                cloudwatch=FakeCloudWatch(),
                table=FakeTable(),
                downloader=lambda: feed(record("3.2.1.0/24")),
            )

    def test_sns_run_does_not_publish_daily_heartbeat(self):
        topic = "arn:aws:sns:us-east-1:806199016981:AmazonIpSpaceChanged"
        env = {
            "PREFIX_LIST_ID": "pl-0123456789abcdef0",
            "IP_TOPIC_ARN": topic,
            "DRY_RUN": "true",
            "AUTOMATIC_REMOVAL_ENABLED": "false",
            "MAX_REMOVAL_PERCENT": "10",
            "MAX_REMOVALS_PER_RUN": "25",
            "STATE_TABLE": "test-state",
        }
        event = {
            "Records": [
                {
                    "EventSource": "aws:sns",
                    "Sns": {
                        "TopicArn": topic,
                        "Message": json.dumps({
                            "url": reconciler.FEED_URL,
                            "synctoken": "1796500000",
                            "md5": hashlib.md5(
                                feed(record("3.2.1.0/24")),
                                usedforsecurity=False,
                            ).hexdigest(),
                        }),
                    },
                }
            ]
        }
        cloudwatch = FakeCloudWatch()

        with patch.dict(os.environ, env, clear=True):
            reconciler.run(
                event,
                FakeContext(),
                ec2=FakeEC2(entries={"3.2.1.0/24"}),
                cloudwatch=cloudwatch,
                table=FakeTable(),
                downloader=lambda: feed(record("3.2.1.0/24")),
            )

        metric_names = {
            item["MetricName"] for item in cloudwatch.calls[-1]["MetricData"]
        }
        self.assertNotIn("DailyCheckCompleted", metric_names)

    def test_blocked_removal_preserves_ownership_for_later_approved_run(self):
        desired = {f"10.0.{number}.0/24" for number in range(10)}
        stale = "192.0.2.0/24"
        raw = feed(*(record(cidr) for cidr in sorted(desired)))
        publication = reconciler.parse_publication(raw)
        table = FakeTable({
            "prefix_list_id": "pl-0123456789abcdef0",
            "token": publication.token,
            "sha256": publication.sha256,
            "managed_cidrs": sorted(desired | {stale}),
        })
        ec2 = FakeEC2(entries=desired | {stale}, max_entries=20)
        env = {
            "PREFIX_LIST_ID": "pl-0123456789abcdef0",
            "IP_TOPIC_ARN": reconciler.IP_TOPIC_ARN,
            "DRY_RUN": "false",
            "AUTOMATIC_REMOVAL_ENABLED": "false",
            "MAX_REMOVAL_PERCENT": "10",
            "MAX_REMOVALS_PER_RUN": "10",
            "STATE_TABLE": "test-state",
        }

        with patch.dict(os.environ, env, clear=True):
            first = reconciler.run(
                {"trigger": "daily-compliance"},
                FakeContext(),
                ec2=ec2,
                cloudwatch=FakeCloudWatch(),
                table=table,
                downloader=lambda: raw,
            )

        self.assertTrue(first.removal_blocked)
        self.assertIn(stale, table.item["managed_cidrs"])

        env["AUTOMATIC_REMOVAL_ENABLED"] = "true"
        with patch.dict(os.environ, env, clear=True):
            second = reconciler.run(
                {"trigger": "daily-compliance"},
                FakeContext(),
                ec2=ec2,
                cloudwatch=FakeCloudWatch(),
                table=table,
                downloader=lambda: raw,
            )

        self.assertFalse(second.removal_blocked)
        self.assertEqual(ec2.entries, desired)
        self.assertEqual(set(table.item["managed_cidrs"]), desired)


if __name__ == "__main__":
    unittest.main()
