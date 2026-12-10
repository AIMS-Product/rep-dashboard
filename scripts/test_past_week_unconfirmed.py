"""A closed past week whose booking check is pending must not block the sales release."""
import io
import json
import unittest
from urllib.error import HTTPError

from build_shared_mtd import past_week_reconciliation_pending
from shared_sales_release import verify_mtd_week_coverage

URL = "https://calendly-close-receiver-production.up.railway.app/internal/lane2/vp-booking-snapshot"
CLOSED = {"key": "2026-11-27", "complete": True}
CURRENT = {"key": "2026-12-04", "complete": False}


def http_error(code, body, url=URL):
    return HTTPError(url, code, "x", {}, io.BytesIO(json.dumps(body).encode()))


class PastWeekReconciliationPendingTests(unittest.TestCase):
    def test_closed_week_409_reconciliation_pending_is_tolerated(self):
        error = http_error(409, {"error": "snapshot_reconciliation_pending"})
        self.assertTrue(past_week_reconciliation_pending(error, CLOSED))

    def test_current_week_409_stays_fatal(self):
        error = http_error(409, {"error": "snapshot_reconciliation_pending"})
        self.assertFalse(past_week_reconciliation_pending(error, CURRENT))

    def test_other_status_or_reason_or_endpoint_stays_fatal(self):
        cases = [
            http_error(503, {"error": "snapshot_unavailable"}),
            http_error(400, {"error": "invalid_snapshot_request"}),
            http_error(409, {"error": "something_else"}),
            http_error(409, {"error": "snapshot_reconciliation_pending"}, url="https://example.test/other"),
        ]
        for error in cases:
            self.assertFalse(past_week_reconciliation_pending(error, CLOSED))
        self.assertFalse(past_week_reconciliation_pending(ValueError("x"), CLOSED))


class MtdWeekCoverageTests(unittest.TestCase):
    canonical = {"weeks": {"2026-11-27": {"period": {"complete": True}},
                           "2026-12-04": {"period": {"complete": False}}}}

    def test_full_coverage_passes(self):
        verify_mtd_week_coverage({"weeks": {"2026-11-27": {}, "2026-12-04": {}}}, self.canonical)

    def test_closed_week_may_be_unconfirmed(self):
        verify_mtd_week_coverage({"weeks": {"2026-12-04": {}}, "unconfirmed_weeks": ["2026-11-27"]},
                                 self.canonical)

    def test_current_week_cannot_be_unconfirmed(self):
        with self.assertRaises(ValueError):
            verify_mtd_week_coverage({"weeks": {"2026-11-27": {}}, "unconfirmed_weeks": ["2026-12-04"]},
                                     self.canonical)

    def test_missing_week_without_flag_fails(self):
        with self.assertRaises(ValueError):
            verify_mtd_week_coverage({"weeks": {"2026-12-04": {}}}, self.canonical)

    def test_week_both_published_and_unconfirmed_fails(self):
        with self.assertRaises(ValueError):
            verify_mtd_week_coverage({"weeks": {"2026-11-27": {}, "2026-12-04": {}},
                                      "unconfirmed_weeks": ["2026-11-27"]}, self.canonical)


if __name__ == "__main__":
    unittest.main()
