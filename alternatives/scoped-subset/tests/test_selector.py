"""Tests for the proposed reviewed-subset selector."""

import hashlib
import importlib.util
import json
from pathlib import Path
import unittest


MODULE_PATH = Path(__file__).parents[1] / "selector.py"
SPEC = importlib.util.spec_from_file_location("scoped_subset_selector", MODULE_PATH)
selector = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(selector)


def feed(*records):
    return json.dumps(
        {
            "syncToken": "1796500000",
            "prefixes": list(records),
            "ipv6_prefixes": [],
        }
    ).encode()


def record(cidr, service="GLOBALACCELERATOR", region="GLOBAL"):
    return {
        "ip_prefix": cidr,
        "region": region,
        "service": service,
        "network_border_group": region,
    }


def manifest(*cidrs):
    return json.dumps(
        {
            "schema_version": 1,
            "change_reference": "EXAMPLE-1234",
            "approved_cidrs": list(cidrs),
        },
        sort_keys=True,
    ).encode()


class SelectionTests(unittest.TestCase):
    def test_selects_only_exact_approved_feed_intersection(self):
        raw_manifest = manifest("3.2.1.0/24")

        result = selector.select_approved(
            feed(
                record("3.2.1.0/24"),
                record("3.2.2.0/24"),
                record("192.0.2.0/24", service="EC2"),
            ),
            raw_manifest,
        )

        self.assertEqual(result.approved_published, frozenset({"3.2.1.0/24"}))
        self.assertEqual(result.published_not_approved, frozenset({"3.2.2.0/24"}))
        self.assertEqual(result.approved_not_published, frozenset())
        self.assertEqual(result.manifest_sha256, hashlib.sha256(raw_manifest).hexdigest())

    def test_nearby_cidr_is_not_treated_as_approved(self):
        result = selector.select_approved(
            feed(record("3.2.2.0/24")),
            manifest("3.2.1.0/24"),
        )

        self.assertEqual(result.approved_published, frozenset())
        self.assertEqual(result.approved_not_published, frozenset({"3.2.1.0/24"}))
        self.assertEqual(result.published_not_approved, frozenset({"3.2.2.0/24"}))

    def test_supernet_or_subnet_is_not_an_exact_approval_match(self):
        cases = (
            ("10.0.0.0/16", "10.0.0.0/24"),
            ("10.0.0.0/24", "10.0.0.0/25"),
        )

        for published, approved in cases:
            with self.subTest(published=published, approved=approved):
                result = selector.select_approved(
                    feed(record(published)),
                    manifest(approved),
                )
                self.assertEqual(result.approved_published, frozenset())
                self.assertEqual(result.approved_not_published, frozenset({approved}))

    def test_rejects_duplicate_noncanonical_or_default_route_approval(self):
        invalid_manifests = (
            manifest("3.2.1.0/24", "3.2.1.0/24"),
            manifest("3.2.1.1/24"),
            manifest("0.0.0.0/0"),
            manifest("2001:db8::/48"),
        )

        for raw_manifest in invalid_manifests:
            with self.subTest(raw_manifest=raw_manifest), self.assertRaises(ValueError):
                selector.select_approved(feed(record("3.2.1.0/24")), raw_manifest)

    def test_rejects_empty_approval_manifest(self):
        with self.assertRaisesRegex(ValueError, "at least one"):
            selector.select_approved(feed(record("3.2.1.0/24")), manifest())

    def test_other_aws_service_does_not_satisfy_exact_approval(self):
        result = selector.select_approved(
            feed(
                record("3.2.1.0/24", service="EC2"),
                record("3.2.2.0/24"),
            ),
            manifest("3.2.1.0/24"),
        )

        self.assertEqual(result.approved_published, frozenset())
        self.assertEqual(result.approved_not_published, frozenset({"3.2.1.0/24"}))

    def test_reports_changes_without_authorizing_automatic_removal(self):
        selection = selector.select_approved(
            feed(record("3.2.1.0/24"), record("3.2.2.0/24")),
            manifest("3.2.1.0/24"),
        )

        plan = selector.build_review_plan(
            current={"3.2.0.0/24"},
            selection=selection,
        )

        self.assertEqual(plan.additions, frozenset({"3.2.1.0/24"}))
        self.assertEqual(plan.manual_removal_candidates, frozenset({"3.2.0.0/24"}))
        self.assertFalse(hasattr(plan, "removals"))

    def test_flags_current_approved_cidr_withdrawn_from_feed(self):
        selection = selector.select_approved(
            feed(record("3.2.2.0/24")),
            manifest("3.2.1.0/24"),
        )

        plan = selector.build_review_plan(
            current={"3.2.1.0/24"},
            selection=selection,
        )

        self.assertEqual(
            plan.current_approved_not_published,
            frozenset({"3.2.1.0/24"}),
        )
        self.assertEqual(plan.change_reference, "EXAMPLE-1234")


if __name__ == "__main__":
    unittest.main()
