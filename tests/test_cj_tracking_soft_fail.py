"""Regression: CJ tracking HTTP 406/404 must soft-skip, not ERROR-spam."""

from __future__ import annotations

import io
import logging
import unittest
from unittest import mock

import urllib.error

from nexus_engine.clients.cj_dropshipping import CJDropshippingClient, CJTrackingUnavailable
from nexus_engine.config import config
from nexus_engine.core.fulfillment_tracker import FulfillmentTracker
from nexus_engine.models import FulfillmentRecord, FulfillmentStatus, SupplierType


def _http_error(code: int, body: str = '{"message":"Not Acceptable"}') -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url="https://developers.cjdropshipping.com/api2.0/v1/shopping/order/getOrderDetail",
        code=code,
        msg="err",
        hdrs={},  # type: ignore[arg-type]
        fp=io.BytesIO(body.encode("utf-8")),
    )


class TestCJTrackingSoftFail(unittest.TestCase):
    def setUp(self) -> None:
        config.simulation_mode = False
        self.client = CJDropshippingClient(api_key="test-key", email="test@example.com")
        self.client.simulation = False
        self.client.access_token = "tok"

    def tearDown(self) -> None:
        config.simulation_mode = True

    def test_get_order_tracking_406_returns_empty_not_raise(self) -> None:
        with mock.patch(
            "nexus_engine.clients.cj_dropshipping.urllib.request.urlopen",
            side_effect=_http_error(406),
        ):
            with self.assertLogs("nexus.cj", level="INFO") as cm:
                result = self.client.get_order_tracking("CJ_ORD_MISSING")
        self.assertEqual(result, {})
        # Soft path uses info, not error
        joined = "\n".join(cm.output)
        self.assertIn("tracking unavailable (HTTP 406)", joined)
        self.assertNotIn("ERROR", joined)

    def test_get_order_tracking_404_returns_empty(self) -> None:
        with mock.patch(
            "nexus_engine.clients.cj_dropshipping.urllib.request.urlopen",
            side_effect=_http_error(404, '{"message":"not found"}'),
        ):
            result = self.client.get_order_tracking("CJ_ORD_404")
        self.assertEqual(result, {})

    def test_hard_500_still_raises(self) -> None:
        with mock.patch(
            "nexus_engine.clients.cj_dropshipping.urllib.request.urlopen",
            side_effect=_http_error(500, '{"message":"boom"}'),
        ):
            with self.assertRaises(RuntimeError) as ctx:
                # Call internal request with non-tracking endpoint to force hard path
                self.client._request("GET", "product/query", params={"pid": "x"})
        self.assertIn("500", str(ctx.exception))

    def test_request_raises_tracking_unavailable_on_406_detail(self) -> None:
        with mock.patch(
            "nexus_engine.clients.cj_dropshipping.urllib.request.urlopen",
            side_effect=_http_error(406),
        ):
            with self.assertRaises(CJTrackingUnavailable) as ctx:
                self.client._request(
                    "GET",
                    "shopping/order/getOrderDetail",
                    params={"orderId": "x"},
                )
        self.assertEqual(ctx.exception.status_code, 406)

    def test_tracker_skips_unavailable_without_error_log(self) -> None:
        tracker = FulfillmentTracker()
        rec = FulfillmentRecord(
            fulfillment_id="ful-1",
            order_id="order-1",
            shopify_order_id="ord-1",
            supplier_type=SupplierType.CJ_DROPSHIPPING,
            supplier_order_id="CJ_ORD_SOFT",
            status=FulfillmentStatus.PENDING,
        )

        with mock.patch(
            "nexus_engine.core.fulfillment_tracker.db.list_active_fulfillments",
            return_value=[rec],
        ):
            with mock.patch.object(
                tracker.cj_client,
                "get_order_tracking",
                return_value={},
            ):
                with self.assertLogs("nexus.tracker", level="DEBUG") as cm:
                    # Force logger level
                    logging.getLogger("nexus.tracker").setLevel(logging.DEBUG)
                    res = tracker.sync_all_active_fulfillments()

        self.assertEqual(res["total_checked"], 1)
        self.assertEqual(res["updated_to_shipped"], 0)
        self.assertEqual(res["skipped_unavailable"], 1)
        joined = "\n".join(cm.output)
        self.assertNotRegex(joined, r"ERROR:nexus\.tracker")


if __name__ == "__main__":
    unittest.main()
