from collections import OrderedDict
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
from itertools import islice
from math import asin, cos, isfinite, radians, sin, sqrt
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit

from facebook_gql_scraper import FacebookContext, MarketplaceListing, SearchEngine
from facebook_gql_scraper.exceptions import (
    DtsgTokenFetchError,
    DtsgTokenStillInvalidError,
    FacebookAccessException,
    FacebookGqlScraperException,
    LoginRequiredError,
    MarketplaceListingNotFoundError,
    RateLimitExceededError,
    SessionExpiredError,
)
from requests import RequestException, Timeout
from urllib3.util import Timeout as HttpTimeout


REQUEST_BUDGET_SECONDS = 90
HTTP_TIMEOUT_SECONDS = 10
DETAIL_CACHE_SECONDS = 120
MAX_CACHED_DETAILS = 128


class LookupDeadlineExceeded(Timeout, SessionExpiredError):
    """A timeout that also stops the SDK's bundle-discovery retry loop."""


def limit_request(send, deadline):
    def send_with_deadline(method, url, **kwargs):
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise LookupDeadlineExceeded()
        timeout = min(remaining, HTTP_TIMEOUT_SECONDS)
        kwargs["timeout"] = HttpTimeout(total=timeout, connect=timeout, read=timeout)
        response = send(method, url, **kwargs)
        if monotonic() >= deadline:
            raise LookupDeadlineExceeded()
        return response

    return send_with_deadline


class MarketplaceError(RuntimeError):
    def __init__(self, code, status, message):
        super().__init__(message)
        self.code = code
        self.status = status


class Marketplace:
    def __init__(self, cookies_file):
        self.cookies_file = cookies_file
        self._operations = {}
        self._operations_lock = Lock()
        self._details_cache = OrderedDict()
        self._details_lock = Lock()

    def session_version(self):
        try:
            stat = self.cookies_file.stat()
        except OSError:
            raise MarketplaceError(
                "sessao_nao_configurada", 503,
                "Configure o arquivo local da sessão do Facebook no backend.",
            ) from None
        return (stat.st_ino, stat.st_mtime_ns, stat.st_size)

    @contextmanager
    def context(self):
        # SDK state can contain a session token; keep it outside the project,
        # separate for each request, and discard it on both success and error.
        with TemporaryDirectory(prefix="fb-marketplace-") as directory:
            try:
                context = FacebookContext(
                    cookies_file=str(self.cookies_file),
                    state_file=str(Path(directory) / "state.json"),
                    quiet=True,
                )
            except (OSError, ValueError, TypeError, KeyError):
                raise MarketplaceError(
                    "sessao_invalida", 503,
                    "O arquivo local da sessão está ausente ou inválido. Atualize-o no backend.",
                ) from None
            with context.session as session:
                if not all(session.cookies.get(name) for name in ("c_user", "xs")):
                    raise MarketplaceError(
                        "sessao_invalida", 503, "O arquivo não contém uma sessão autenticada do Facebook.",
                    )
                # The 0.13 loader discards cookie domains; don't send login
                # cookies to the CDN while the SDK loads public scripts.
                cookies = session.cookies.get_dict()
                session.cookies.clear()
                for name, value in cookies.items():
                    session.cookies.set(name, value, domain=".facebook.com", secure=True)
                del cookies
                with self._operations_lock:
                    context.operations = deepcopy(self._operations)
                deadline = monotonic() + REQUEST_BUDGET_SECONDS
                session.request = limit_request(session.request, deadline)
                context.operation_discovery.timeout_sec = 5
                session.hooks["response"].append(check_http_status)
                try:
                    yield context
                    if monotonic() >= deadline:
                        raise LookupDeadlineExceeded()
                    # Cache only operation metadata, never the SDK's session token.
                    with self._operations_lock:
                        self._operations.update(deepcopy(context.operations))
                except Timeout:
                    raise MarketplaceError(
                        "timeout_facebook", 504, "O Facebook não respondeu no tempo esperado.",
                    ) from None
                except (SessionExpiredError, LoginRequiredError, DtsgTokenFetchError, DtsgTokenStillInvalidError):
                    raise MarketplaceError(
                        "sessao_expirada", 401, "O Facebook não aceitou a sessão. Atualize-a no backend.",
                    ) from None
                except MarketplaceListingNotFoundError:
                    raise MarketplaceError(
                        "anuncio_nao_encontrado", 404, "Anúncio não encontrado ou indisponível.",
                    ) from None
                except RateLimitExceededError:
                    raise MarketplaceError(
                        "limite_facebook", 429, "O Facebook limitou as consultas. Tente novamente mais tarde.",
                    ) from None
                except FacebookAccessException:
                    raise MarketplaceError(
                        "acesso_facebook_negado", 403, "O Facebook não permitiu acessar este recurso.",
                    ) from None
                except (RequestException, FacebookGqlScraperException, ValueError, TypeError, LookupError):
                    raise MarketplaceError(
                        "falha_facebook", 502, "Não foi possível consultar o Marketplace.",
                    ) from None

    def search(self, search, frozen, previous_session_version, *, enrich_if=None):
        version = self.session_version()
        if frozen is not None and previous_session_version != version:
            raise MarketplaceError("cursor_expirado", 410, "A sessão mudou. Inicie a busca novamente.")

        with self.context() as context:
            iterator = SearchEngine(context).marketplace.search(**search.sdk_options)
            if frozen is not None:
                iterator.thaw(frozen)
            results = []
            seen = set()
            for listing in islice(iterator, search.limit):
                if listing.id in seen:
                    continue
                seen.add(listing.id)
                # SDK properties missing in a search hit trigger detail requests.
                # Read the pinned model's parsed summary without doing that implicitly.
                data = listing._asdict()
                if search.include_details or (enrich_if is not None and enrich_if(data)):
                    try:
                        listing.ensure_full_metadata()
                    except MarketplaceListingNotFoundError:
                        pass  # The summary can outlive the detail page.
                    data.update({key: value for key, value in listing._asdict().items() if value is not None})
                result = normalize_listing(data, search.center)
                if matches_search(result, search):
                    results.append(result)
            continuation = iterator.freeze()
        if not continuation.has_next_page and not continuation.remaining_raw:
            continuation = None
        return results, continuation, version

    def details(self, listing_id):
        key = (self.session_version(), listing_id)
        with self._details_lock:
            cached = self._details_cache.get(key)
            if cached is not None:
                expires_at, details = cached
                if monotonic() < expires_at:
                    self._details_cache.move_to_end(key)
                    return details
                del self._details_cache[key]

        with self.context() as context:
            listing = MarketplaceListing.from_listing_id(context, listing_id)
            details = normalize_listing(listing._asdict())
        with self._details_lock:
            self._details_cache[key] = (monotonic() + DETAIL_CACHE_SECONDS, details)
            self._details_cache.move_to_end(key)
            if len(self._details_cache) > MAX_CACHED_DETAILS:
                self._details_cache.popitem(last=False)
        return details


def check_http_status(response, **_):
    if response.status_code == 429:
        raise RateLimitExceededError()
    if response.status_code == 401:
        raise SessionExpiredError()
    if response.status_code == 403:
        raise FacebookAccessException()
    response.raise_for_status()


def matches_search(result, search):
    if search.exact and search.sdk_options["query"].casefold() not in result["titulo"].casefold():
        return False
    delivery = result["tiposEntrega"]
    if search.delivery and delivery and search.delivery not in delivery:
        return False
    price = result["precoNumerico"]
    lower = search.sdk_options["filter_price_lower_bound"]
    upper = search.sdk_options["filter_price_upper_bound"]
    if price is None:
        return lower == 0 and upper == 2147483647
    return lower <= price <= upper


def safe_url(value):
    if not isinstance(value, str) or not value:
        return ""
    try:
        url = urlsplit(value)
        if url.scheme == "https" and url.hostname and not url.username:
            return value
    except ValueError:
        pass
    return ""


def numeric_value(value):
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if isfinite(number) else None


def format_price(price, currency):
    if price is None:
        return "Preço não informado"
    if currency == "BRL":
        formatted = f"{price:,.2f}".translate(str.maketrans({",": ".", ".": ","}))
        return f"R$ {formatted}"
    return f"{currency or ''} {price:g}".strip()


def distance_km(center, latitude, longitude):
    if center is None or latitude is None or longitude is None:
        return None
    if abs(latitude) > 90 or abs(longitude) > 180:
        return None
    lat1, lon1, lat2, lon2 = map(radians, (*center, latitude, longitude))
    chord = sin((lat2 - lat1) / 2) ** 2 + cos(lat1) * cos(lat2) * sin((lon2 - lon1) / 2) ** 2
    return round(6371 * 2 * asin(sqrt(min(chord, 1))), 1)


def publication_date(timestamp):
    try:
        return datetime.fromtimestamp(float(timestamp), tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def normalize_listing(data, center=None):
    listing_id = str(data["id"])
    currency = data.get("currency")
    price = numeric_value(data.get("price"))
    latitude = numeric_value(data.get("latitude"))
    longitude = numeric_value(data.get("longitude"))
    location = data.get("location") or {}
    city = ", ".join(part for part in (location.get("city"), location.get("state")) if part)
    main_photo = data.get("listing_photo") or {}
    photos = [url for item in data.get("photos") or [] if (url := safe_url(item.get("image_url")))]
    if not photos and (url := safe_url(main_photo.get("image_url"))):
        photos.append(url)
    attributes = data.get("attributes") or []
    condition = next(
        (attribute.get("value") for attribute in attributes
         if str(attribute.get("name", "")).casefold() in {"condition", "condição", "estado"}),
        None,
    )
    return {
        "id": listing_id,
        "postId": data.get("post_id"),
        "titulo": data.get("title") or "Sem título",
        "preco": format_price(price, currency),
        "precoNumerico": price,
        "moeda": currency,
        "precoOriginal": numeric_value(data.get("strikethrough_price")),
        "link": safe_url(data.get("url")) or f"https://www.facebook.com/marketplace/item/{listing_id}/",
        "imagem": photos[0] if photos else "",
        "imagens": photos,
        "videos": [
            {"url": safe_url(video.get("video_url")), "imagem": safe_url(video.get("thumbnail_image_url"))}
            for video in data.get("videos") or []
        ],
        "localizacao": data.get("location_text") or city or "Localização não informada",
        "latitude": latitude,
        "longitude": longitude,
        "distanciaKm": distance_km(center, latitude, longitude),
        "dataPublicacao": publication_date(data.get("creation_time")),
        "condicao": condition,
        "descricao": data.get("description") or "Descrição não informada.",
        "categoriaId": data.get("category_id"),
        "atributos": attributes,
        "tiposEntrega": data.get("delivery_types") or [],
        "envioDisponivel": data.get("is_shipping_offered"),
        "desconto": data.get("discounts_text"),
        "custoEnvio": data.get("shipping_cost_text"),
        "custoEnvioInformado": data.get("has_shipping_cost"),
        "prazoEntrega": data.get("delivery_window_text"),
        "tipoAnuncio": data.get("product_details_type"),
        "paginaProduto": safe_url(data.get("product_details_page_uri")) or None,
        "quantidadeEstoque": data.get("inventory_count"),
        "ativo": data.get("is_live"),
        "pendente": data.get("is_pending"),
        "vendido": data.get("is_sold"),
        "oculto": data.get("is_hidden"),
        "noMarketplace": data.get("is_on_marketplace"),
        "mensagensHabilitadas": data.get("messaging_enabled"),
        "compraImediataHabilitada": data.get("is_buy_now_enabled"),
        "checkoutHabilitado": data.get("is_checkout_enabled"),
        "carrinhoHabilitado": data.get("is_cart_enabled"),
        "compraProtegida": data.get("is_purchase_protected"),
    }
