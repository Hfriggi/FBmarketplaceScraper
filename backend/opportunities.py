import json
import re
from unicodedata import combining, normalize


# The search endpoint may suggest related products. Check the actual title
# before comparing the price, and reject common non-sale listing titles.
MODEL_PATTERN = re.compile(r"\bRTX[\s-]*(\d{4})(?![a-z0-9]|[\s/-]*(?:ti|super)\b)", re.IGNORECASE)
CONSOLE_MODELS = {"PS4", "PS5"}
CONSOLE_NAME = r"(?:ps|play\s*station)\s*(?P<model>[45])(?=\b|(?:slim|fat|pro)\b)"
CONSOLE_PATTERN = re.compile(r"\b" + CONSOLE_NAME)
CONSOLE_SUBJECT = re.compile(
    r"^(?:(?:vendo|vende se|vendo meu|meu|um|kit|console|videogame|video game|sony)\s+)*"
    + CONSOLE_NAME + r"\s*(?P<qualifiers>.*)$"
)
CONSOLE_QUALIFIER = re.compile(
    r"^(?:slim|fat|pro|digital|standard|console|edicao|original|usado|novo|lacrado|completo|"
    r"seminovo|semi novo|na caixa|(?:\d+\s*)?(?:gb|tb|gigas?|teras?)|"
    r"desbloqueado|funcionando|conservado|sony)(?:\b|$)"
)
ACCESSORY_TERM = re.compile(
    r"\b(?:jogos?|games?|controles?|joysticks?|controme|capas?|cabos?|suportes?|bases?|fontes?|"
    r"adaptador(?:es)?|headsets?|fones?|midia(?: digital| fisica)?|dual\s*sense|dual\s*shock|"
    r"placas? mae|conta(?: digital)?|servico|instalacao)\b"
)
CONSOLE_BUNDLE = re.compile(r"\s+(?:com|acompanha|inclui|incluso)\s+")
CANON_MODELS = {
    "CANON T3": re.compile(r"\bt\s*3\b(?!\s+i\b)"),
    "CANON T5": re.compile(r"\bt\s*5\b"),
    "CANON T3i": re.compile(r"\bt\s*3\s*i\b"),
    "CANON 60D": re.compile(r"\b60\s*d\b"),
    "CANON 70-200": re.compile(r"\b70\s+200(?:\s*mm)?\b"),
}
CANON_PRODUCT = re.compile(
    r"\bcanon\s*\d|\b(?:camera|fotografica|lente|objetiva|eos|rebel|powershot|"
    r"ixus|dslr|mirrorless|ef|efs|rf|rfs|[rsmt]\d+[a-z]*|\d{2,4}d)\b"
)
CANON_ACCESSORY = re.compile(
    r"^(?:(?:vendo|vende se|kit|original)\s+)*(?:tampa|adaptador|bateria|carregador|"
    r"parassol|filtro|bolsa|capa|alca|cabo|flash|trip[eé])\b"
    r"|\b(?:impressora|multifuncional|cartucho|toner)\b"
    r"|\b(?:para|compativel com)\s+(?:(?:camera|lente|objetiva)\s+)?(?:canon|eos|rebel)\b"
)
EXCLUDED_TITLE = re.compile(
    r"\b(?:troco|troca|entrada|parcela\w*|defeito|sucata|notebook|pc\s+gamer|"
    r"só\s+a\s+caixa|somente\s+(?:a\s+)?caixa|caixa\s+vazia|water\s*block)\b|\b\d+\s*x\s+de\b",
    re.IGNORECASE,
)


def read_rules(path):
    return json.loads(path.read_text(encoding="utf-8"))


def text_tokens(text):
    decomposed = normalize("NFKD", (text or "").casefold())
    unaccented = "".join(char for char in decomposed if not combining(char))
    return " ".join(re.findall(r"[a-z0-9]+", unaccented))


def phrase_matches(phrases, *fields):
    searchable = [f" {text_tokens(field)} " for field in fields]
    return [
        phrase for phrase in phrases
        if any(f" {text_tokens(phrase)} " in field for field in searchable)
    ]


def listing_matches_model(title, model, configured_models=()):
    if EXCLUDED_TITLE.search(title):
        return False
    if model in CONSOLE_MODELS:
        normalized_title = text_tokens(title)
        if set(CONSOLE_PATTERN.findall(normalized_title)) != {model[-1]}:
            return False
        # Only inspect the product being sold; the contents of a console kit
        # may legitimately include games, controllers and cables.
        subject = CONSOLE_BUNDLE.split(normalized_title, maxsplit=1)[0]
        match = CONSOLE_SUBJECT.fullmatch(subject)
        if not match or ACCESSORY_TERM.search(subject):
            return False
        qualifiers = match["qualifiers"]
        return not qualifiers or bool(CONSOLE_QUALIFIER.match(qualifiers))
    if model == "CANON" or model in CANON_MODELS:
        subject = CONSOLE_BUNDLE.split(text_tokens(title.split("+", 1)[0]), maxsplit=1)[0]
        if not re.search(r"\bcanon\b", subject) or CANON_ACCESSORY.search(subject):
            return False
        matches = {name for name, pattern in CANON_MODELS.items() if pattern.search(subject)}
        if model != "CANON":
            return matches == {model}
        return not matches.intersection(configured_models) and bool(matches or CANON_PRODUCT.search(subject))
    return set(MODEL_PATTERN.findall(title)) == {model.rsplit(" ", 1)[-1]}


def filter_opportunities(listings, model, ceiling, configured_models=()):
    seen = set()
    results = []
    for listing in listings:
        price = listing["precoNumerico"]
        if listing["moeda"] != "BRL" or price is None or not 0 < price < ceiling:
            continue
        if listing.get("vendido") or not listing["link"] or listing["id"] in seen:
            continue
        title = listing["titulo"]
        if not listing_matches_model(title, model, configured_models):
            continue
        seen.add(listing["id"])
        difference = round(ceiling - price, 2)
        results.append({
            **listing,
            "modeloMonitorado": model,
            "precoTeto": ceiling,
            "abaixoDoTeto": difference,
            "percentualAbaixoDoTeto": round(difference * 100 / ceiling, 2),
        })
    return results


def filter_phrase_opportunities(listings, phrases):
    results = []
    for listing in listings:
        if not listing["link"] or listing.get("vendido"):
            continue
        matches = phrase_matches(phrases, listing.get("titulo"), listing.get("descricao"))
        if matches:
            results.append({**listing, "frasesEncontradas": matches})
    return results
