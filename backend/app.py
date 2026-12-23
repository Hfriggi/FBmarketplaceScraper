import os
from collections import OrderedDict
from dataclasses import dataclass
from math import isfinite
from pathlib import Path
from secrets import token_urlsafe
from threading import Lock
from time import monotonic

from dotenv import load_dotenv
from flask import Flask, Response, jsonify, request
from flask_cors import CORS

from marketplace import Marketplace, MarketplaceError
from opportunities import CONSOLE_MODELS, filter_opportunities, filter_phrase_opportunities, phrase_matches, read_rules


BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR.parent / ".env")

# Approximate centers of the municipal seats, not boundaries.
LOCATIONS = {
    "indaial": ("Indaial, SC", -26.8978, -49.2319),
    "blumenau": ("Blumenau, SC", -26.919, -49.066),
}
SORTS = {
    "suggested": None,
    "newest": "CREATION_TIME_DESCEND",
    "distance": "DISTANCE_ASCEND",
    "price_asc": "PRICE_ASCEND",
    "price_desc": "PRICE_DESCEND",
}
CONDITIONS = {"new", "used_like_new", "used_good", "used_fair"}
DELIVERY_TYPES = {"all": None, "local_pick_up": "IN_PERSON", "shipping": "SHIPPING"}
CURSOR_TTL = 900
MAX_CURSORS = 128


@dataclass(frozen=True)
class Search:
    sdk_options: dict
    location_key: str | None
    location_label: str
    limit: int
    delivery: str | None
    exact: bool
    include_details: bool

    @property
    def center(self):
        return (
            self.sdk_options["filter_location_latitude"],
            self.sdk_options["filter_location_longitude"],
        )


class ValidationError(ValueError):
    pass


def integer(payload, key, *, default=None, minimum=0, maximum=2147483647):
    value = payload.get(key)
    if value is None or value == "":
        return default
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValidationError(f"{key} deve ser um número inteiro.")
    try:
        number = int(value)
    except ValueError:
        raise ValidationError(f"{key} deve ser um número inteiro.") from None
    if not minimum <= number <= maximum:
        raise ValidationError(f"{key} deve estar entre {minimum} e {maximum}.")
    return number


def boolean(payload, key, default):
    value = payload.get(key, default)
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, str) and value.lower() in {"true", "false"}:
        return value.lower() == "true"
    raise ValidationError(f"{key} deve ser true ou false.")


def coordinate(value, key, bound):
    if isinstance(value, bool):
        raise ValidationError(f"{key} deve ser uma coordenada numérica.")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValidationError(f"{key} deve ser uma coordenada numérica.") from None
    if not isfinite(number) or abs(number) > bound:
        raise ValidationError(f"{key} deve estar entre {-bound} e {bound}.")
    return number


def parse_search(payload):
    query = payload.get("query")
    if not isinstance(query, str) or not query.strip():
        raise ValidationError("Informe uma palavra-chave em query.")

    if "latitude" in payload or "longitude" in payload:
        latitude = coordinate(payload.get("latitude"), "latitude", 90)
        longitude = coordinate(payload.get("longitude"), "longitude", 180)
        location_key, label = None, "Coordenadas informadas"
    else:
        location_key = str(payload.get("baseLocation", payload.get("location", "indaial"))).strip().lower()
        if location_key not in LOCATIONS:
            raise ValidationError("Use baseLocation indaial ou blumenau, ou informe latitude e longitude.")
        label, latitude, longitude = LOCATIONS[location_key]

    min_price = integer(payload, "minPrice", default=0)
    max_price = integer(payload, "maxPrice", default=2147483647)
    if min_price > max_price:
        raise ValidationError("minPrice não pode ser maior que maxPrice.")

    sort = str(payload.get("sortBy", "newest")).strip().lower()
    if sort not in SORTS:
        raise ValidationError(f"sortBy inválido. Use: {', '.join(SORTS)}.")
    delivery = str(payload.get("deliveryMethod", "local_pick_up")).strip().lower()
    if delivery not in DELIVERY_TYPES:
        raise ValidationError(f"deliveryMethod inválido. Use: {', '.join(DELIVERY_TYPES)}.")
    condition = payload.get("itemCondition")
    if condition is not None and (not isinstance(condition, str) or condition not in CONDITIONS):
        raise ValidationError(f"itemCondition inválido. Use: {', '.join(sorted(CONDITIONS))}.")
    availability = boolean(payload, "isStockAvailable", True)
    return Search(
        sdk_options={
            "query": query.strip(),
            "filter_location_latitude": latitude,
            "filter_location_longitude": longitude,
            "filter_price_lower_bound": min_price,
            "filter_price_upper_bound": max_price,
            "filter_radius_km": integer(payload, "radius", default=20, minimum=1, maximum=500),
            "last_n_days": integer(
                payload, "daysSinceListed",
                default=None if "daysSinceListed" in payload else 1,
                minimum=1, maximum=30,
            ),
            "sort_by": SORTS[sort],
            "item_condition": condition,
            "is_stock_available": availability,
        },
        location_key=location_key,
        location_label=label,
        limit=integer(payload, "limit", default=50, minimum=1, maximum=50),
        delivery=DELIVERY_TYPES[delivery],
        exact=bool(boolean(payload, "exact", False)),
        include_details=bool(boolean(payload, "includeDetails", False)),
    )


def parse_monitor_search(payload, query, ceiling=None):
    return parse_search({
        "query": f"console {query}" if ceiling is not None and query in CONSOLE_MODELS else query,
        "baseLocation": payload.get("baseLocation", "indaial"),
        "radius": payload.get("radius", 20),
        "daysSinceListed": payload.get("daysSinceListed", 7),
        "minPrice": 1 if ceiling is not None else None,
        "maxPrice": ceiling,
        "deliveryMethod": "all",
        "sortBy": "newest",
        "limit": 50 if ceiling is not None else 12,
    })


def create_app():
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = 16 * 1024
    app.config["TRUSTED_HOSTS"] = ["localhost", "127.0.0.1", "[::1]"]
    CORS(app, origins=["http://localhost:3000", "http://127.0.0.1:3000"])
    cookies = Path(os.getenv("FACEBOOK_COOKIES_FILE") or BASE_DIR / ".marketplace-session/cookies.json")
    if not cookies.is_absolute():
        cookies = BASE_DIR / cookies
    marketplace = Marketplace(cookies)
    cursors = OrderedDict()
    cursor_lock = Lock()

    @app.errorhandler(ValidationError)
    def invalid_request(error):
        return jsonify(erro=str(error), codigo="filtros_invalidos"), 400

    @app.errorhandler(MarketplaceError)
    def marketplace_error(error):
        return jsonify(erro=str(error), codigo=error.code), error.status

    @app.get("/health")
    def health():
        return jsonify(
            status="ok",
            provider="facebook_graphql",
            sessionConfigured=marketplace.cookies_file.is_file(),
        )

    @app.post("/scrape")
    def scrape():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            raise ValidationError("Envie um objeto JSON.")

        cursor = payload.get("cursor")
        frozen = None
        if cursor is not None:
            if not isinstance(cursor, str) or len(payload) != 1:
                raise ValidationError("Para continuar a busca, envie somente o cursor retornado.")
            with cursor_lock:
                previous = cursors.get(cursor)
            if previous is None or previous[0] <= monotonic():
                return jsonify(erro="Cursor expirado. Inicie a busca novamente.", codigo="cursor_expirado"), 410
            _, search, frozen, session_version = previous
        else:
            search = parse_search(payload)
            session_version = None

        results, continuation, session_version = marketplace.search(search, frozen, session_version)
        next_cursor = None
        if continuation is not None:
            next_cursor = token_urlsafe(24)
            with cursor_lock:
                cursors[next_cursor] = (monotonic() + CURSOR_TTL, search, continuation, session_version)
                while len(cursors) > MAX_CURSORS:
                    cursors.popitem(last=False)

        latitude, longitude = search.center
        return jsonify(
            resultados=results,
            total=len(results),
            cursor=next_cursor,
            consulta={
                "baseLocation": search.location_key,
                "baseLocationLabel": search.location_label,
                "latitude": latitude,
                "longitude": longitude,
                "radiusKm": search.sdk_options["filter_radius_km"],
                "distanceIsApproximate": True,
                "avisoDistancia": "Distância em linha reta, somente quando o anúncio fornece coordenadas.",
            },
        )

    @app.get("/listings/<listing_id>")
    def listing_details(listing_id):
        if not listing_id.isascii() or not listing_id.isdecimal() or len(listing_id) > 32:
            raise ValidationError("Informe um ID numérico de anúncio.")
        return jsonify(marketplace.details(listing_id))

    @app.get("/oportunidades/regras")
    def opportunity_rules():
        rules = read_rules(BASE_DIR / "monitor.json")
        return jsonify(
            regras=[{"modelo": model, "precoTeto": ceiling} for model, ceiling in rules["precos"].items()],
            frases=rules["frases"],
        )

    def search_below_ceiling(search, model, ceiling, configured_models):
        listings, _, _ = marketplace.search(search, None, None)
        return filter_opportunities(listings, model, ceiling, configured_models)

    @app.post("/oportunidades/consultar")
    def opportunity_scan():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            raise ValidationError("Envie um objeto JSON.")
        model = payload.get("modelo")
        phrase = payload.get("frase")
        rules = read_rules(BASE_DIR / "monitor.json")
        if phrase is not None:
            if model is not None or not isinstance(phrase, str) or phrase not in rules["frases"]:
                raise ValidationError("Informe apenas uma frase cadastrada no monitor.")
            search = parse_monitor_search(payload, phrase)
        else:
            if not isinstance(model, str) or model not in rules["precos"]:
                raise ValidationError("Informe um modelo cadastrado no monitor.")
            ceiling = rules["precos"][model]
            search = parse_monitor_search(payload, model, ceiling)
        if phrase is not None:
            def needs_description(data):
                return not data.get("is_sold") and not phrase_matches(rules["frases"], data.get("title"), data.get("description"))

            listings, _, _ = marketplace.search(search, None, None, enrich_if=needs_description)
            results = filter_phrase_opportunities(listings, rules["frases"])
        else:
            results = search_below_ceiling(search, model, ceiling, rules["precos"])
            for result in results:
                result["frasesEncontradas"] = phrase_matches(
                    rules["frases"], result.get("titulo"), result.get("descricao"),
                )
        return jsonify(resultados=results, total=len(results))

    @app.post("/oportunidades/consultar-baratos")
    def scan_cheap_listings():
        payload = request.get_json(silent=True) if request.get_data() else {}
        if not isinstance(payload, dict):
            raise ValidationError("Envie um objeto JSON.")
        prices = read_rules(BASE_DIR / "monitor.json")["precos"]
        searches = [(model, ceiling, parse_monitor_search(payload, model, ceiling)) for model, ceiling in prices.items()]

        def scan_events():
            seen = set()
            successful = 0
            yield {"tipo": "regras", "regras": [
                {"modelo": model, "precoTeto": ceiling} for model, ceiling in prices.items()
            ]}
            for index, (model, ceiling, search) in enumerate(searches, start=1):
                yield {"tipo": "progresso", "modelo": model, "atual": index, "modelos": len(searches)}
                try:
                    matches = search_below_ceiling(search, model, ceiling, prices)
                except MarketplaceError as error:
                    yield {"tipo": "erro", "modelo": model, "erro": str(error), "codigo": error.code, "status": error.status}
                    if error.status in {401, 403, 429, 503}:
                        break
                    continue
                results = []
                for listing in matches:
                    if listing["id"] not in seen:
                        seen.add(listing["id"])
                        results.append(listing)
                successful += 1
                yield {"tipo": "resultados", "resultados": results}
            yield {"tipo": "fim", "total": len(seen), "concluidas": successful, "modelos": len(searches)}

        if request.accept_mimetypes.best == "application/x-ndjson":
            return Response(
                (app.json.dumps(event) + "\n" for event in scan_events()),
                mimetype="application/x-ndjson",
                headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
            )

        results, errors = [], []
        for event in scan_events():
            if event["tipo"] == "resultados":
                results.extend(event["resultados"])
            elif event["tipo"] == "erro":
                errors.append({key: event[key] for key in ("modelo", "erro", "codigo", "status")})
        if errors and event["concluidas"] == 0:
            first = errors[0]
            return jsonify(erro=first["erro"], codigo=first["codigo"], falhas=errors), first["status"]
        return jsonify(resultados=results, total=len(results), concluidas=event["concluidas"], falhas=errors)

    return app


app = create_app()


if __name__ == "__main__":
    app.run(host=os.getenv("FLASK_HOST", "127.0.0.1"), port=5000)
