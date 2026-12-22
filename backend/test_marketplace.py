import json
import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from facebook_gql_scraper import MarketplaceListing
from facebook_gql_scraper.exceptions import MarketplaceListingNotFoundError, SessionExpiredError
from facebook_gql_scraper.facebookGraphql import CometMarketplaceSearchContentPaginationQueryGraphQL
from requests import Request

from app import create_app
from marketplace import LookupDeadlineExceeded, Marketplace, limit_request


def search_response(*ids, next_cursor=None):
    edges = [
        {
            "node": {
                "__typename": "MarketplaceFeedListingStoryObject",
                "listing": {
                    "id": listing_id,
                    "marketplace_listing_title": "RTX 3060 Ti",
                    "listing_price": {"formatted_amount": "R$ 800"},
                    "primary_listing_photo": {"id": "123", "image": {"uri": "https://example.com/anuncio.jpg"}},
                    "location": {"reverse_geocode": {"city": "Indaial", "state": "SC"}},
                    "delivery_types": ["IN_PERSON"],
                },
            }
        }
        for listing_id in ids
    ]
    return SimpleNamespace(text=json.dumps({
        "data": {
            "marketplace_search": {
                "feed_units": {
                    "edges": edges,
                    "page_info": {"end_cursor": next_cursor, "has_next_page": bool(next_cursor)},
                },
            },
        },
    }))


class MarketplaceApiTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        directory = stack.enter_context(tempfile.TemporaryDirectory())
        self.cookies = Path(directory) / "fake-cookies.json"
        self.cookies.write_text(json.dumps([
            {"name": "c_user", "value": "test-user"},
            {"name": "xs", "value": "test-session"},
        ]), encoding="utf-8")
        stack.enter_context(patch.dict(os.environ, {"FACEBOOK_COOKIES_FILE": str(self.cookies)}))
        self.client = create_app().test_client()

    def test_search_maps_filters_and_resumes_buffer_then_upstream_page(self):
        with patch.object(
            CometMarketplaceSearchContentPaginationQueryGraphQL, "send",
            side_effect=[search_response("1", "2", next_cursor="next-page"), search_response("3")],
        ) as send, patch.object(MarketplaceListing, "ensure_full_metadata") as details:
            first = self.client.post("/scrape", json={
                "query": "RTX 3060 Ti", "latitude": -26.9, "longitude": -49.23,
                "minPrice": 500, "maxPrice": 1500, "radius": 100,
                "daysSinceListed": None, "sortBy": "distance",
                "itemCondition": "used_good", "isStockAvailable": False, "limit": 1,
            })
            self.assertEqual(first.status_code, 200, first.json)
            listing = first.json["resultados"][0]
            self.assertEqual((listing["id"], listing["preco"], listing["moeda"]), ("1", "R$ 800,00", "BRL"))
            self.assertEqual(listing["imagem"], "https://example.com/anuncio.jpg")
            self.assertIsNone(listing["distanciaKm"])
            self.assertEqual(send.call_args.kwargs, {
                "query": "RTX 3060 Ti", "cursor": None, "is_stock_available": False,
                "filter_location_latitude": -26.9, "filter_location_longitude": -49.23,
                "filter_price_lower_bound": 500, "filter_price_upper_bound": 1500,
                "filter_radius_km": 100, "item_condition": "used_good",
                "last_n_days": None, "sort_by": "DISTANCE_ASCEND",
            })

            second = self.client.post("/scrape", json={"cursor": first.json["cursor"]})
            self.assertEqual(second.json["resultados"][0]["id"], "2")
            self.assertEqual(send.call_count, 1)
            third = self.client.post("/scrape", json={"cursor": second.json["cursor"]})
            self.assertEqual(third.json["resultados"][0]["id"], "3")
            self.assertEqual(send.call_args.kwargs["cursor"], "next-page")
            self.assertIsNone(third.json["cursor"])
            details.assert_not_called()

    def test_session_expiry_is_not_an_empty_success(self):
        with patch.object(CometMarketplaceSearchContentPaginationQueryGraphQL, "send", side_effect=SessionExpiredError):
            response = self.client.post("/scrape", json={"query": "RTX"})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json["codigo"], "sessao_expirada")

    def test_deadline_returns_504_and_stops_new_requests(self):
        send = Mock()
        with patch("marketplace.monotonic", return_value=35):
            with self.assertRaises(LookupDeadlineExceeded):
                limit_request(send, 35)("GET", "https://example.com/")
        send.assert_not_called()

        with patch.object(
            CometMarketplaceSearchContentPaginationQueryGraphQL, "send",
            side_effect=LookupDeadlineExceeded,
        ):
            response = self.client.post("/scrape", json={"query": "RTX"})
        self.assertEqual(response.status_code, 504)
        self.assertEqual(response.json["codigo"], "timeout_facebook")

    def test_login_cookies_are_not_sent_to_the_cdn(self):
        with Marketplace(self.cookies).context() as context:
            facebook = context.session.prepare_request(Request("GET", "https://www.facebook.com/"))
            cdn = context.session.prepare_request(Request("GET", "https://static.xx.fbcdn.net/"))
        self.assertIn("xs=test-session", facebook.headers["Cookie"])
        self.assertNotIn("Cookie", cdn.headers)

    def test_operation_metadata_is_cached_without_the_session_token(self):
        marketplace = Marketplace(self.cookies)
        with marketplace.context() as context:
            context.operations["test_operation"] = {"docId": "42", "args": {}}
            context.csrf_token = "test-secret"

        with marketplace.context() as context:
            self.assertEqual(context.operations["test_operation"]["docId"], "42")
            self.assertIsNone(context.csrf_token)

    def test_optional_details_enrich_the_search_and_measure_distance(self):
        def enrich(listing):
            listing._data.update(
                description="Placa usada",
                latitude=-26.8978,
                longitude=-49.2319,
                attributes=[{"name": "Condition", "value": "used_good"}],
            )

        with patch.object(
            CometMarketplaceSearchContentPaginationQueryGraphQL, "send",
            return_value=search_response("1"),
        ), patch.object(MarketplaceListing, "_obtain_metadata", autospec=True, side_effect=enrich):
            response = self.client.post("/scrape", json={"query": "RTX", "includeDetails": True})
        self.assertEqual(response.status_code, 200, response.json)
        listing = response.json["resultados"][0]
        self.assertEqual(listing["descricao"], "Placa usada")
        self.assertEqual(listing["condicao"], "used_good")
        self.assertEqual(listing["distanciaKm"], 0)

    def test_missing_config_and_invalid_inputs(self):
        self.cookies.unlink()
        self.assertFalse(self.client.get("/health").json["sessionConfigured"])
        self.assertEqual(self.client.post("/scrape", json={"query": "RTX"}).status_code, 503)
        self.assertEqual(self.client.post("/scrape", json=[1]).status_code, 400)
        self.assertEqual(self.client.post("/scrape", json={"query": "RTX", "latitude": 0}).status_code, 400)
        self.assertEqual(self.client.post("/scrape", json={"cursor": "unknown"}).status_code, 410)

    def test_full_details_use_the_sdk_and_unknown_listing_returns_404(self):
        listing = MarketplaceListing(None, {"id": "42", "description": "Uma GPU", "creation_time": 0})
        with patch.object(MarketplaceListing, "from_listing_id", return_value=listing) as lookup:
            response = self.client.get("/listings/42")
        self.assertEqual(lookup.call_args.args[-1], "42")
        self.assertEqual(response.json["descricao"], "Uma GPU")
        self.assertEqual(response.json["dataPublicacao"], "1970-01-01T00:00:00+00:00")
        with patch.object(MarketplaceListing, "from_listing_id", side_effect=MarketplaceListingNotFoundError) as lookup:
            self.assertEqual(self.client.get("/listings/43").status_code, 404)
            self.assertEqual(self.client.get("/listings/43").status_code, 404)
            self.assertEqual(lookup.call_count, 2)

    def test_details_cache_expires_and_is_scoped_to_the_session_file(self):
        listing = MarketplaceListing(None, {"id": "42", "description": "Uma GPU"})
        with patch.object(MarketplaceListing, "from_listing_id", return_value=listing) as lookup, patch(
            "marketplace.monotonic", return_value=10,
        ) as clock:
            first = self.client.get("/listings/42")
            second = self.client.get("/listings/42")
            self.assertEqual(first.status_code, 200)
            self.assertEqual(second.json, first.json)
            lookup.assert_called_once()

            clock.return_value = 130
            self.assertEqual(self.client.get("/listings/42").status_code, 200)
            self.assertEqual(lookup.call_count, 2)

            with self.cookies.open("a", encoding="utf-8") as file:
                file.write("\n")
            self.assertEqual(self.client.get("/listings/42").status_code, 200)
            self.assertEqual(lookup.call_count, 3)


if __name__ == "__main__":
    unittest.main()
