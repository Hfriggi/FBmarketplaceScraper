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
from marketplace import LookupDeadlineExceeded, Marketplace, MarketplaceError, limit_request
from opportunities import filter_opportunities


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

    def test_opportunities_use_the_configured_ceiling_and_exact_model(self):
        def listing(listing_id, title, price, currency="BRL"):
            return {
                "id": listing_id, "titulo": title, "precoNumerico": price, "moeda": currency,
                "link": f"https://www.facebook.com/marketplace/item/{listing_id}/",
            }

        candidates = [
            listing("1", "Placa RTX3060 12 GB", 1500),
            listing("1", "Placa RTX 3060 12 GB", 1500),
            listing("2", "RTX 3060", 1700),
            listing("3", "RTX 3060 Ti", 1200),
            listing("4", "RTX 4060", 1200),
            listing("5", "Troco RTX 3060", 900),
            listing("6", "RTX 3060 com defeito", 200),
            listing("7", "RTX 3060", 0),
            listing("8", "RTX 3060", 100, "USD"),
        ]
        with patch.object(Marketplace, "search", return_value=(candidates, None, None)) as search:
            response = self.client.post("/oportunidades/consultar", json={
                "modelo": "RTX 3060", "baseLocation": "blumenau", "radius": 40, "maxPrice": 9999,
            })
        self.assertEqual(response.status_code, 200)
        self.assertEqual([item["id"] for item in response.json["resultados"]], ["1"])
        result = response.json["resultados"][0]
        self.assertEqual((result["precoTeto"], result["abaixoDoTeto"]), (1700, 200))
        self.assertEqual(search.call_args.args[0].sdk_options["filter_price_upper_bound"], 1700)
        self.assertEqual(search.call_args.args[0].location_key, "blumenau")
        self.assertEqual(self.client.post("/oportunidades/consultar", json={"modelo": "RTX 1234"}).status_code, 400)

    def test_monitor_rule_list_and_super_variant(self):
        response = self.client.get("/oportunidades/regras")
        self.assertEqual({rule["modelo"]: rule["precoTeto"] for rule in response.json["regras"]}, {
            "RTX 3060": 1700, "RTX 4060": 2000, "RTX 2060": 1500,
            "RTX 5090": 6000, "RTX 5060": 2100, "RTX 3070": 1700, "PS4": 1000, "PS5": 2700,
            "CANON T3": 600, "CANON": 1000, "CANON T5": 1000,
            "CANON T3i": 1000, "CANON 60D": 1000, "CANON 70-200": 5000,
        })
        self.assertEqual(len(response.json["frases"]), 9)
        self.assertIn("REPASSE", response.json["frases"])
        self.assertEqual(filter_opportunities([{
            "id": "10", "titulo": "RTX 2060-SUPER", "precoNumerico": 900, "moeda": "BRL",
            "link": "https://www.facebook.com/marketplace/item/10/",
        }], "RTX 2060", 1500), [])

    def test_console_prices_exclude_other_models_and_accessories(self):
        candidates = [{
            "id": str(index), "titulo": title, "precoNumerico": price, "moeda": "BRL",
            "link": f"https://www.facebook.com/marketplace/item/{index}/",
        } for index, (title, price) in enumerate([
            ("PlayStation 5 Slim com dois controles", 2500),
            ("Controle DualSense para PS5", 300),
            ("PS4 Slim", 800),
            ("Console PS5", 2700),
            ("Ps5 FAT", 1300),
            ("Vendo meu Sony PlayStation 5 Digital", 2200),
            ("Street Fighter 6 Years 1-2 Fighters Edition PS5 lacrado", 195),
            ("Hotwheels Infinity Rush Ps5 lacrado", 395),
            ("Sony Pulse Elite Midnight headset PS5", 600),
            ("Controme PS5 Dualsense original Preto", 330),
            ("Adaptador Cronus Zen Xbox PS5 PC", 1000),
            ("PS5 — Mídia Física Sonic Superstars", 347),
            ("PS5 Slim com jogos e controle", 2000),
            ("Vendo controle de PS4 personalizado FIFA", 100),
            ("Vendo 2 Controles DUALSHOCK 4 de PS4", 400),
            ("Grand Theft Auto V Gta 5 Ps4", 170),
            ("Vende-se Jogos de ps4 (valores na descrição)", 79),
            ("Ratchet and Clank – PS4 Mídia Física", 80),
            ("Game de Ps4 Gravity Rush 2 original", 80),
            ("Temos todos os Jogos de PS4 instalação", 50),
            ("Minecraft PlayStation 4 Edition - PS4 Mídia Física", 70),
            ("Vendo PS4 Slim 500 GB com controle e jogos", 900),
        ])]
        ps5 = filter_opportunities(candidates, "PS5", 2700)
        ps4 = filter_opportunities(candidates, "PS4", 1000)
        self.assertEqual([item["id"] for item in ps5], ["0", "4", "5", "12"])
        self.assertEqual([item["id"] for item in ps4], ["2", "21"])

    def test_canon_generic_rule_never_overrides_specific_ceilings(self):
        candidates = [{
            "id": str(index), "titulo": title, "precoNumerico": price, "moeda": "BRL",
            "link": f"https://www.facebook.com/marketplace/item/{index}/",
        } for index, (title, price) in enumerate([
            ("Canon EOS Rebel T3", 700),
            ("Canon EOS Rebel T3", 550),
            ("Canon T3 i com lente Canon 70-200", 900),
            ("Canon EOS Rebel T7", 850),
            ("Canon t5", 950),
            ("Canon EOS 60D", 900),
            ("Lente Canon EF 70–200mm f/2.8", 4700),
            ("Tampa de lente Canon 70-200", 150),
            ("Lente Tamron 70-200mm para Canon", 1800),
            ("Impressora Canon", 200),
        ])]
        expected = {
            "CANON": ["3"], "CANON T3": ["1"], "CANON T3i": ["2"],
            "CANON T5": ["4"], "CANON 60D": ["5"], "CANON 70-200": ["6"],
        }
        with patch.object(Marketplace, "search", return_value=(candidates, None, None)):
            for model, ids in expected.items():
                with self.subTest(model=model):
                    response = self.client.post("/oportunidades/consultar", json={"modelo": model})
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual([item["id"] for item in response.json["resultados"]], ids)
            response = self.client.post("/oportunidades/consultar-baratos")
            self.assertEqual({item["id"] for item in response.json["resultados"]}, {"1", "2", "3", "4", "5", "6"})

    def test_phrase_requests_find_titles_and_enrich_missing_descriptions_without_a_ceiling(self):
        raw = search_response("1", "2", "3")
        payload = json.loads(raw.text)
        edges = payload["data"]["marketplace_search"]["feed_units"]["edges"]
        for edge, title in zip(edges, ["Celta 2012 — ABAIXO DA FIPE", "Corsa 2010", "Baratolândia"]):
            listing = edge["node"]["listing"]
            listing["marketplace_listing_title"] = title
            listing["listing_price"]["formatted_amount"] = "R$ 18000"
        raw.text = json.dumps(payload)

        def enrich(listing):
            if listing.id == "2":
                listing._data["description"] = "Vendo, pra sair rápido!"

        with patch.object(
            CometMarketplaceSearchContentPaginationQueryGraphQL, "send", return_value=raw,
        ) as search, patch.object(MarketplaceListing, "_obtain_metadata", autospec=True, side_effect=enrich) as details:
            response = self.client.post("/oportunidades/consultar", json={"frase": "ABAIXO DA FIPE"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual([(item["id"], item["frasesEncontradas"]) for item in response.json["resultados"]], [
            ("1", ["ABAIXO DA FIPE"]), ("2", ["PRA SAIR RAPIDO"]),
        ])
        self.assertEqual([call.args[0].id for call in details.call_args_list], ["2", "3"])
        self.assertEqual(search.call_args.kwargs["filter_price_upper_bound"], 2147483647)

    def test_cheap_route_scans_all_price_rules_without_a_query_from_the_client(self):
        candidates = [
            {
                "id": "1", "titulo": "RTX3060 12 GB", "precoNumerico": 1699, "moeda": "BRL",
                "link": "https://www.facebook.com/marketplace/item/1/",
            },
            {
                "id": "2", "titulo": "RTX 3060 BARBADA", "precoNumerico": 1700, "moeda": "BRL",
                "link": "https://www.facebook.com/marketplace/item/2/",
            },
            {
                "id": "3", "titulo": "Celta abaixo da FIPE", "precoNumerico": 10000, "moeda": "BRL",
                "link": "https://www.facebook.com/marketplace/item/3/",
            },
        ]
        with patch.object(Marketplace, "search", return_value=(candidates, None, None)) as search:
            response = self.client.post("/oportunidades/consultar-baratos", json={"radius": 65})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["total"], 1)
        self.assertEqual([item["id"] for item in response.json["resultados"]], ["1"])
        self.assertEqual(search.call_count, 14)
        calls = [call.args[0].sdk_options for call in search.call_args_list]
        self.assertEqual(calls[0]["filter_radius_km"], 65)
        self.assertEqual({rule["query"]: rule["filter_price_upper_bound"] for rule in calls}["console PS5"], 2700)
        self.assertTrue(all(not call.args[0].include_details for call in search.call_args_list))

    def test_cheap_stream_reports_progress_and_preserves_results_on_provider_errors(self):
        with patch.object(
            Marketplace, "search",
            side_effect=[([], None, None), MarketplaceError("limite_facebook", 429, "Limite atingido.")],
        ) as search:
            response = self.client.post(
                "/oportunidades/consultar-baratos", headers={"Accept": "application/x-ndjson"},
            )
            events = [json.loads(line) for line in response.get_data(as_text=True).splitlines()]
        self.assertEqual(response.mimetype, "application/x-ndjson")
        self.assertEqual([event["tipo"] for event in events], [
            "regras", "progresso", "resultados", "progresso", "erro", "fim",
        ])
        self.assertEqual(events[-2]["status"], 429)
        self.assertEqual(events[-1]["concluidas"], 1)
        self.assertEqual(search.call_count, 2)


if __name__ == "__main__":
    unittest.main()
