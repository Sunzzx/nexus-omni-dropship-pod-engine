"""
Focused failure-mode tests for ShopifyClient retry + discount-code idempotency.

Covers:
- transport retries with exponential backoff sleeps
- HTTP 429/5xx retries vs permanent 4xx fail-fast
- discount lookup short-circuit (already_exists)
- 422 unique-code race handled as already_exists
- whitespace code normalization
- growth daemon continues when discount provisioning fails
"""

from __future__ import annotations

import io
import unittest
from unittest import mock

import urllib.error

from nexus_engine.clients.shopify import ShopifyClient
from nexus_engine.config import config
from nexus_engine.core.growth_daemon import GrowthDaemon
from nexus_engine.core.multi_store_manager import multi_store_manager
from nexus_engine.models import PlatformType, StoreConfig


def _http_error(code: int, body: str = "{}", reason: str = "err") -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url="https://example.myshopify.com/admin/api/x",
        code=code,
        msg=reason,
        hdrs={},  # type: ignore[arg-type]
        fp=io.BytesIO(body.encode("utf-8")),
    )


class TestShopifyRetryAndIdempotency(unittest.TestCase):
    def setUp(self) -> None:
        config.simulation_mode = False
        self.client = ShopifyClient(
            shop_url="https://retry-lab.myshopify.com",
            access_token="shpat_test_token",
        )
        self.client.simulation = False
        self.client.max_attempts = 3

    def tearDown(self) -> None:
        config.simulation_mode = True

    def test_transport_retry_succeeds_on_third_attempt(self) -> None:
        ok_body = b'{"product":{"id":42,"status":"active"}}'
        ok_resp = mock.MagicMock()
        ok_resp.read.return_value = ok_body
        ok_resp.__enter__.return_value = ok_resp
        ok_resp.__exit__.return_value = False

        side_effects = [
            urllib.error.URLError("temporary network blip"),
            TimeoutError("timed out"),
            ok_resp,
        ]

        with mock.patch("nexus_engine.clients.shopify.time.sleep") as sleep_mock:
            with mock.patch(
                "nexus_engine.clients.shopify.urllib.request.urlopen",
                side_effect=side_effects,
            ) as urlopen_mock:
                result = self.client._request("GET", "products/42.json")

        self.assertEqual(result["product"]["id"], 42)
        self.assertEqual(urlopen_mock.call_count, 3)
        self.assertEqual(sleep_mock.call_args_list, [mock.call(2), mock.call(4)])

    def test_transport_retry_exhaustion_raises(self) -> None:
        with mock.patch("nexus_engine.clients.shopify.time.sleep") as sleep_mock:
            with mock.patch(
                "nexus_engine.clients.shopify.urllib.request.urlopen",
                side_effect=urllib.error.URLError("down"),
            ) as urlopen_mock:
                with self.assertRaises(urllib.error.URLError):
                    self.client._request("GET", "products.json")

        self.assertEqual(urlopen_mock.call_count, 3)
        self.assertEqual(sleep_mock.call_count, 2)

    def test_http_429_is_retried_then_succeeds(self) -> None:
        ok_body = b'{"status":"ok"}'
        ok_resp = mock.MagicMock()
        ok_resp.read.return_value = ok_body
        ok_resp.__enter__.return_value = ok_resp
        ok_resp.__exit__.return_value = False

        with mock.patch("nexus_engine.clients.shopify.time.sleep") as sleep_mock:
            with mock.patch(
                "nexus_engine.clients.shopify.urllib.request.urlopen",
                side_effect=[_http_error(429, '{"errors":"Exceeded"}'), ok_resp],
            ) as urlopen_mock:
                result = self.client._request("GET", "shop.json")

        self.assertEqual(result["status"], "ok")
        self.assertEqual(urlopen_mock.call_count, 2)
        sleep_mock.assert_called_once_with(2)

    def test_permanent_http_400_fails_fast_without_retry(self) -> None:
        with mock.patch("nexus_engine.clients.shopify.time.sleep") as sleep_mock:
            with mock.patch(
                "nexus_engine.clients.shopify.urllib.request.urlopen",
                side_effect=_http_error(400, '{"errors":"bad request"}'),
            ) as urlopen_mock:
                with self.assertRaises(RuntimeError) as ctx:
                    self.client._request("POST", "products.json", {"product": {}})

        self.assertIn("400", str(ctx.exception))
        self.assertEqual(urlopen_mock.call_count, 1)
        sleep_mock.assert_not_called()

    def test_discount_lookup_short_circuits_create(self) -> None:
        existing = {
            "discount_code": {
                "id": 99,
                "code": "VIPABC15",
            }
        }
        with mock.patch.object(self.client, "_request", return_value=existing) as req_mock:
            result = self.client.create_discount_code("VIP ABC 15", percentage_off=15.0)

        self.assertTrue(result["success"])
        self.assertEqual(result["status"], "already_exists")
        self.assertEqual(result["code"], "VIPABC15")
        req_mock.assert_called_once()
        args, _kwargs = req_mock.call_args
        self.assertEqual(args[0], "GET")
        self.assertIn("discount_codes/lookup.json", args[1])
        self.assertIn("VIPABC15", args[1])

    def test_discount_422_unique_race_is_idempotent(self) -> None:
        def fake_request(method: str, endpoint: str, data=None):
            if method == "GET" and "lookup" in endpoint:
                return {}
            if method == "POST" and endpoint == "price_rules.json":
                return {"price_rule": {"id": 777}}
            if method == "POST" and "discount_codes.json" in endpoint:
                raise RuntimeError(
                    'Shopify API Error (422): {"errors":{"code":["must be unique"]}}'
                )
            raise AssertionError(f"unexpected call {method} {endpoint}")

        with mock.patch.object(self.client, "_request", side_effect=fake_request):
            result = self.client.create_discount_code("DUP15")

        self.assertTrue(result["success"])
        self.assertEqual(result["status"], "already_exists")
        self.assertEqual(result["code"], "DUP15")

    def test_discount_422_already_been_taken_is_idempotent(self) -> None:
        def fake_request(method: str, endpoint: str, data=None):
            if method == "GET":
                return {}
            if method == "POST" and endpoint == "price_rules.json":
                return {"price_rule": {"id": 1}}
            raise RuntimeError(
                'Shopify API Error (422): {"errors":{"code":["has already been taken"]}}'
            )

        with mock.patch.object(self.client, "_request", side_effect=fake_request):
            result = self.client.create_discount_code("TAKEN15")

        self.assertEqual(result["status"], "already_exists")

    def test_discount_empty_code_raises(self) -> None:
        with self.assertRaises(ValueError):
            self.client.create_discount_code("   ")

    def test_simulation_create_discount_still_works(self) -> None:
        config.simulation_mode = True
        sim = ShopifyClient()
        sim.simulation = True
        result = sim.create_discount_code("SIM 20 OFF", percentage_off=20.0)
        self.assertTrue(result["success"])
        self.assertEqual(result["code"], "SIM20OFF")
        self.assertIn(result.get("status"), ("created", None, "already_exists"))


class TestGrowthDaemonDiscountResilience(unittest.TestCase):
    def setUp(self) -> None:
        config.simulation_mode = True
        multi_store_manager.ensure_default_stores()

    def test_discount_failure_does_not_abort_cycle(self) -> None:
        """A single store discount outage must not zero the whole growth cycle."""
        from nexus_engine.core import growth_daemon as gd_mod
        from nexus_engine.core import growth_engine as ge_mod
        from nexus_engine.core import niche_scout as ns_mod

        daemon = GrowthDaemon()
        failing_client = mock.MagicMock()
        failing_client.create_discount_code.side_effect = RuntimeError("store offline")

        fake_product = mock.MagicMock()
        fake_product.handle = "test-handle"
        fake_pack = mock.MagicMock()
        fake_pack.model_dump_json.return_value = "{}"

        with mock.patch.object(multi_store_manager, "ensure_default_stores"):
            with mock.patch.object(
                multi_store_manager,
                "list_stores",
                return_value=[
                    StoreConfig(
                        store_id="store-test-fail",
                        name="A B C Lab",
                        shop_url="https://abc.myshopify.com",
                        target_niche="test niche",
                        platform=PlatformType.SHOPIFY,
                        is_active=True,
                    )
                ],
            ):
                with mock.patch.object(
                    multi_store_manager,
                    "get_client_for_store",
                    return_value=failing_client,
                ):
                    with mock.patch.object(
                        ns_mod.niche_scout,
                        "generate_curated_catalog",
                        return_value=[fake_product],
                    ):
                        with mock.patch.object(ge_mod.growth_engine, "generate_programmatic_seo_article"):
                            with mock.patch.object(
                                ge_mod.growth_engine,
                                "generate_creative_pack",
                                return_value=fake_pack,
                            ):
                                with mock.patch.object(
                                    ge_mod.growth_engine,
                                    "generate_influencer_outreach_campaign",
                                ):
                                    with mock.patch.object(gd_mod.db, "save_product"):
                                        summary = daemon.execute_growth_cycle()

        self.assertEqual(summary["stores_analyzed"], 1)
        self.assertEqual(summary["influencer_campaigns_created"], 1)
        self.assertEqual(summary["discount_codes_provisioned"], 0)
        failing_client.create_discount_code.assert_called()
        code_arg = failing_client.create_discount_code.call_args[0][0]
        # name[:3] of "A B C Lab" is "A B"; spaces stripped -> "AB" => VIPAB15
        self.assertEqual(code_arg, "VIPAB15")


if __name__ == "__main__":
    unittest.main()
