"""
Shopify Admin API Client (REST & GraphQL).
Provides automated product creation, inventory management, order listening, and fulfillment synchronization.
Includes built-in sandbox simulation mode.
"""

from __future__ import annotations

import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional
from nexus_engine.config import config
from nexus_engine.models import CatalogProduct, CustomerOrder, FulfillmentRecord, OrderItem, ShippingAddress, SupplierType

logger = logging.getLogger("nexus.shopify")

# Transient transport failures that are safe to retry. HTTPError (4xx/5xx) is
# handled separately so permanent client errors never spin.
_RETRYABLE_EXCEPTIONS = (
    TimeoutError,
    ConnectionError,
    urllib.error.URLError,
    OSError,
)


class ShopifyClient:
    def __init__(self, shop_url: Optional[str] = None, access_token: Optional[str] = None):
        self.shop_url = (shop_url or config.shopify_shop_url).rstrip("/")
        self.access_token = access_token or config.shopify_access_token
        self.api_version = config.shopify_api_version
        self.simulation = config.simulation_mode or not bool(self.access_token)
        self.max_attempts = 3

    def _get_base_url(self) -> str:
        return f"{self.shop_url}/admin/api/{self.api_version}"

    def _headers(self) -> Dict[str, str]:
        return {
            "Content-Type": "application/json",
            "X-Shopify-Access-Token": self.access_token,
            "User-Agent": "NexusOmniDropshipEngine/1.0",
        }

    def _request(self, method: str, endpoint: str, data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if self.simulation:
            logger.info("[SIMULATION] Shopify %s %s with %s", method, endpoint, data)
            return self._mock_response(method, endpoint, data)

        url = f"{self._get_base_url()}/{endpoint.lstrip('/')}"
        req_data = json.dumps(data).encode("utf-8") if data else None

        last_error: Optional[BaseException] = None
        for attempt in range(1, self.max_attempts + 1):
            req = urllib.request.Request(url, data=req_data, headers=self._headers(), method=method)
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                err_body = e.read().decode("utf-8")
                # Retry rate-limit / server blips; surface permanent HTTP errors.
                if e.code in (429, 500, 502, 503, 504) and attempt < self.max_attempts:
                    delay = attempt * 2
                    logger.warning(
                        "Shopify HTTP %s on attempt %d; retrying in %ds... body=%s",
                        e.code,
                        attempt,
                        delay,
                        err_body[:200],
                    )
                    time.sleep(delay)
                    last_error = e
                    continue
                logger.error("Shopify HTTPError %s %s: %s", e.code, e.reason, err_body)
                raise RuntimeError(f"Shopify API Error ({e.code}): {err_body}") from e
            except _RETRYABLE_EXCEPTIONS as e:
                last_error = e
                if attempt < self.max_attempts:
                    delay = attempt * 2
                    logger.warning(
                        "Shopify request attempt %d failed (%s), retrying in %ds...",
                        attempt,
                        e,
                        delay,
                    )
                    time.sleep(delay)
                    continue
                logger.error("Shopify Request Exception after %d attempts: %s", attempt, e)
                raise
            except Exception as e:
                logger.error("Shopify non-retryable request exception: %s", e)
                raise

        if last_error is not None:
            raise last_error
        raise RuntimeError("Shopify request failed without a captured error")

    # ---------------- API Methods ----------------

    def create_product(self, product: CatalogProduct) -> Dict[str, Any]:
        """Publishes a product and its variants to Shopify."""
        variants_payload = []
        for v in product.variants:
            variants_payload.append({
                "title": v.title,
                "price": str(v.retail_price),
                "sku": v.sku,
                "inventory_management": "shopify",
                "inventory_policy": "continue",
                "option1": v.size or "Default",
                "option2": v.color or None,
            })

        options_payload = [{"name": "Size"}]
        if any(v.color for v in product.variants):
            options_payload.append({"name": "Color"})

        images_payload = [{"src": img} for img in product.images]

        payload = {
            "product": {
                "title": product.title,
                "body_html": product.description_html,
                "vendor": product.vendor,
                "product_type": product.product_type,
                "tags": ", ".join(product.tags),
                "options": options_payload,
                "variants": variants_payload,
                "images": images_payload,
                "status": "active",
            }
        }

        res = self._request("POST", "products.json", payload)
        prod_data = res.get("product", {})
        shopify_id = str(prod_data.get("id", ""))
        logger.info("Successfully pushed product to Shopify: %s (ID: %s)", product.title, shopify_id)
        return prod_data

    def create_fulfillment(self, shopify_order_id: str, tracking_number: str, carrier: str, tracking_url: Optional[str] = None) -> Dict[str, Any]:
        """Pushes tracking number and marks order fulfilled on Shopify."""
        # Under Shopify API 2024-10, fulfillments are created via fulfillment orders or legacy fulfillments
        payload = {
            "fulfillment": {
                "tracking_number": tracking_number,
                "tracking_company": carrier,
                "tracking_url": tracking_url or f"https://www.17track.net/en/track?nums={tracking_number}",
                "notify_customer": True,
            }
        }
        res = self._request("POST", f"orders/{shopify_order_id}/fulfillments.json", payload)
        logger.info("Created Shopify fulfillment for Order #%s with Tracking %s", shopify_order_id, tracking_number)
        return res

    def register_webhook(self, topic: str, address: str) -> Dict[str, Any]:
        """Subscribes to Shopify event webhooks (e.g. orders/create, orders/paid)."""
        payload = {
            "webhook": {
                "topic": topic,
                "address": address,
                "format": "json"
            }
        }
        return self._request("POST", "webhooks.json", payload)

    def _get_default_blog_id(self) -> str:
        """Retrieves or creates the primary blog ID for articles."""
        if hasattr(self, "_cached_blog_id") and self._cached_blog_id:
            return self._cached_blog_id
        if self.simulation:
            return "sim_blog_123"
        try:
            res = self._request("GET", "blogs.json")
            blogs = res.get("blogs", [])
            if blogs:
                self._cached_blog_id = str(blogs[0]["id"])
                return self._cached_blog_id
            # Create a default blog if none exists
            create_res = self._request("POST", "blogs.json", {"blog": {"title": "News"}})
            self._cached_blog_id = str(create_res.get("blog", {}).get("id", "default"))
            return self._cached_blog_id
        except Exception as e:
            logger.warning("Could not auto-fetch blog ID: %s", e)
            return "default"

    def publish_blog_article(self, title: str, body_html: str, tags: List[str], author: str = "Nexus Editorial Team", blog_id: Optional[str] = None, handle: Optional[str] = None) -> Dict[str, Any]:
        """Publishes an automated Programmatic SEO blog article to the Shopify store blog."""
        bid = blog_id or self._get_default_blog_id()
        payload = {
            "article": {
                "title": title,
                "author": author,
                "tags": ", ".join(tags),
                "body_html": body_html,
                "summary_html": f"<p>{title} — Comprehensive buyer guide & breakdown.</p>",
                "published": True
            }
        }
        if handle:
            payload["article"]["handle"] = handle
        res = self._request("POST", f"blogs/{bid}/articles.json", payload)
        logger.info("Published SEO Article '%s' to Shopify Store", title)
        return res

    def create_discount_code(self, code: str, percentage_off: float = 15.0) -> Dict[str, Any]:
        """Creates a programmatic discount code on Shopify idempotently for cart recovery or influencer campaigns."""
        code = re.sub(r"\s+", "", (code or "")).strip()
        if not code:
            raise ValueError("discount code must be non-empty after whitespace normalization")

        try:
            existing = self._request(
                "GET",
                f"discount_codes/lookup.json?code={urllib.parse.quote(code)}",
            )
            if existing and existing.get("discount_code"):
                logger.info("Shopify Discount Code '%s' already exists; reusing existing code.", code)
                return {
                    "success": True,
                    "code": code,
                    "status": "already_exists",
                    "response": existing,
                }
        except Exception:
            # Lookup miss or unsupported endpoint — fall through to create path.
            pass

        rule_payload = {
            "price_rule": {
                "title": f"Nexus Auto Discount {code}",
                "target_type": "line_item",
                "target_selection": "all",
                "allocation_method": "across",
                "value_type": "percentage",
                "value": f"-{percentage_off:.1f}",
                "customer_selection": "all",
                "starts_at": "2026-01-01T00:00:00Z",
            }
        }
        res = self._request("POST", "price_rules.json", rule_payload)
        rule_id = res.get("price_rule", {}).get("id", "rule_mock_101")
        code_payload = {"discount_code": {"code": code}}
        try:
            code_res = self._request(
                "POST",
                f"price_rules/{rule_id}/discount_codes.json",
                code_payload,
            )
            logger.info("Created Shopify Discount Code '%s' (%.1f%% off)", code, percentage_off)
            return {"success": True, "code": code, "status": "created", "response": code_res}
        except RuntimeError as e:
            err = str(e).lower()
            if "422" in str(e) and ("must be unique" in err or "already been taken" in err):
                logger.info(
                    "Shopify Discount Code '%s' already exists (422 handled idempotently).",
                    code,
                )
                return {"success": True, "code": code, "status": "already_exists"}
            raise

    # ---------------- Simulation Mocking ----------------

    def _mock_response(self, method: str, endpoint: str, data: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        mock_id = int(time.time())
        if "discount_codes/lookup.json" in endpoint and method == "GET":
            # Default simulation: no pre-existing code so create path is exercised.
            return {}
        if "products.json" in endpoint and method == "POST":
            prod = data.get("product", {}) if data else {}
            return {
                "product": {
                    "id": mock_id,
                    "title": prod.get("title", "Mock Product"),
                    "handle": "mock-product-" + str(mock_id),
                    "vendor": prod.get("vendor", "Nexus Dropship"),
                    "variants": [
                        {"id": mock_id + 1, "sku": v.get("sku"), "price": v.get("price")}
                        for v in prod.get("variants", [])
                    ],
                    "status": "active",
                }
            }
        if "fulfillments.json" in endpoint:
            return {
                "fulfillment": {
                    "id": mock_id,
                    "order_id": endpoint.split("/")[1] if "/" in endpoint else mock_id,
                    "status": "success",
                    "tracking_company": data.get("fulfillment", {}).get("tracking_company", "CJ Packet") if data else "CJ Packet",
                    "tracking_number": data.get("fulfillment", {}).get("tracking_number", "CJ99284102US") if data else "CJ99284102US",
                }
            }
        if "webhooks.json" in endpoint:
            return {
                "webhook": {
                    "id": mock_id,
                    "topic": data.get("webhook", {}).get("topic", "orders/create") if data else "orders/create",
                    "address": data.get("webhook", {}).get("address") if data else None,
                }
            }
        if "articles.json" in endpoint:
            art = data.get("article", {}) if data else {}
            return {
                "article": {
                    "id": mock_id,
                    "title": art.get("title", "SEO Article"),
                    "handle": "seo-article-" + str(mock_id),
                    "published": True,
                }
            }
        if "price_rules" in endpoint:
            code_val = "VIP15"
            if data and isinstance(data.get("discount_code"), dict):
                code_val = data["discount_code"].get("code", code_val)
            return {
                "price_rule": {"id": mock_id},
                "discount_code": {"id": mock_id + 1, "code": code_val},
            }
        return {"status": "ok", "mock_id": mock_id}
