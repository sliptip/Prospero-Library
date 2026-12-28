import hashlib
import io
import json
import logging
import os
import re
import tempfile
import time
import unicodedata
from datetime import date
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx
from PIL import Image, ImageOps, UnidentifiedImageError

MAX_IMAGE = 16 * 1024 * 1024
IMAGE_SUFFIXES = {"PNG": ".png", "JPEG": ".jpg", "WEBP": ".webp"}
ART_NAME = re.compile(r"[a-f0-9]{64}\.(?:webp|png|jpg)")
PS_STORE_HOST = "image.api.playstation.com"
PS_STORE_SOURCE = "PlayStation Store"
STORE_PRODUCT_SETTING = "store_product:"
CONFIRMED_STORE_PRODUCT = "confirmed:"
STORE_FULL_GAME_TYPES = {"FULL_GAME", "GAME_BUNDLE", "PREMIUM_EDITION"}
STORE_FRIENDS_PASS = re.compile(r"(?:^| )friends pass$")
STORE_EDITION_SUFFIX = re.compile(
    r" (?:(?:ps5 pro )?enhanced|remastered|goty|"
    r"(?:definitive|complete|ultimate|digital deluxe|deluxe|special|standard|gold|"
    r"game of the year|goty|remastered|enhanced|anniversary|premium|legendary) edition)$"
)
PS_STORE_PRODUCT = re.compile(r"[A-Z]{2}[0-9]{4}-(?:PPSA|CUSA)[0-9]{5}_00-[A-Z0-9]{16}")
STORE_PRODUCT_ALIASES = {
    "UP2045-CUSA27069_00-NSTW000000000000": "UP2045-PPSA03332_00-6824837102800807",
}
# Confirmed PlayStation Store game pages for disc releases without a live product page.
STORE_DISC_CONCEPTS = {"CUSA09638": "229768"}  # Frantics
LANGUAGE_PACK = re.compile(
    r"language pack|voice pack|voice[- ]?over pack|audio language|языков\w* пакет|пакет (?:язык\w*|озвучки)|"
    r"sprachpaket|pack de (?:idiomas?|langues?)|pacote de idioma|pacchetto lingu|言語パック|语言包|語言包|언어 팩", re.I,
)
IMAGE_HOSTS = {"cdn.steamgriddb.com", "cdn2.steamgriddb.com", PS_STORE_HOST}
STEAMGRIDDB_SOURCE = "SteamGridDB"
ARTWORK_KEYS = ("STEAMGRIDDB_API_KEY",)
logger = logging.getLogger(__name__)


def store_image(database, content, kind, *, original=False):
    if len(content) > MAX_IMAGE:
        raise ValueError("Изображение больше 16 МБ")
    try:
        with Image.open(io.BytesIO(content)) as image:
            if image.format not in IMAGE_SUFFIXES or image.width * image.height > 25_000_000:
                raise ValueError("Нужен PNG, JPEG или WebP до 25 мегапикселей")
            if min(image.size) < 32:
                raise ValueError("Изображение слишком маленькое")
            if original:
                suffix = IMAGE_SUFFIXES[image.format]
                image.load()
                data = content
            else:
                image = ImageOps.exif_transpose(image).convert("RGB")
                image.thumbnail((1000, 1500) if kind == "cover" else (1920, 1200))
                converted = io.BytesIO()
                image.save(converted, format="WEBP", quality=91)
                data, suffix = converted.getvalue(), ".webp"
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as error:
        raise ValueError("Не удалось прочитать изображение") from error
    name = hashlib.sha256(data).hexdigest() + suffix
    destination = database.media / name
    if not destination.exists():
        with tempfile.NamedTemporaryFile(dir=database.media, delete=False) as temp:
            temp.write(data)
            path = temp.name
        try:
            os.replace(path, destination)
        finally:
            if os.path.exists(path):
                os.unlink(path)
    return "/media/" + name


def bounded_get(client, url, maximum):
    with client.stream("GET", url) as response:
        return bounded_body(response, maximum)


def bounded_body(response, maximum):
    response.raise_for_status()
    data = bytearray()
    for piece in response.iter_bytes():
        if len(data) + len(piece) > maximum:
            raise ValueError("Ответ источника слишком большой")
        data.extend(piece)
    return bytes(data)


def image_url(url):
    parts = urlsplit(url)
    return (parts.scheme == "https" and parts.netloc in IMAGE_HOSTS and
            not parts.fragment and len(parts.path) < 512)


def comparable(title):
    title = unicodedata.normalize("NFKC", title).casefold()
    title = re.sub(r"[’'™®]", "", title)
    return re.sub(r"[^\w]+", " ", title).strip()


def playstation_url(content_id, locale="en-us"):
    if content_id and PS_STORE_PRODUCT.fullmatch(content_id):
        return f"https://store.playstation.com/{locale}/product/{content_id}"
    return None


def playstation_locales(content_id):
    preferred = {"EP": "en-gb", "JP": "ja-jp", "HP": "en-hk"}.get(content_id[:2], "en-us")
    return tuple(dict.fromkeys(("ru-ua", preferred, "en-us")))


def redirected_concept(response):
    match = re.fullmatch(r"(?:https://store\.playstation\.com)?/[a-z]{2}-[a-z]{2}/concept/([0-9]{1,12})/?(?:\?[^#]*)?",
                         response.headers.get("location", ""))
    return match[1] if match else None


def store_concept_pages(client, content_id, concept_id):
    concept_id = concept_id or STORE_DISC_CONCEPTS.get(content_id[7:16])
    if not concept_id:
        return
    for locale in playstation_locales(content_id):
        url = f"https://store.playstation.com/{locale}/concept/{concept_id}"
        try:
            props = playstation_props(bounded_get(client, url, 3_000_000))
        except (httpx.HTTPError, KeyError, TypeError, ValueError, AttributeError):
            continue
        if isinstance(props, dict) and str(props.get("conceptId")) == concept_id:
            yield props, concept_id, locale, url


def same_store_title(content_id, candidate):
    return bool(candidate and PS_STORE_PRODUCT.fullmatch(candidate)
                and candidate.partition("_")[0] == content_id.partition("_")[0])


def store_platform(content_id):
    return "PS5" if "-PPSA" in content_id else "PS4"


def store_title_label(title):
    name = comparable(title.replace("™", "").replace("®", ""))
    return re.sub(r"(?:\s+(?:and|и|en|et|und))?(?:\s+ps[45])(?:\s+(?:(?:and|и|en|et|und)\s+)?ps[45])?$",
                  "", name)


class PlayStationEditionLinks(HTMLParser):
    def __init__(self, title, content_id, *, include_package=False):
        super().__init__()
        self.content_id = content_id
        self.include_package = include_package
        self.labels = {title, "standard edition", title + " standard edition", "通常版"}
        self.product = None
        self.text = []
        self.matches = set()
        self.offer = {}
        self.concept_id = None

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "body" and (value := attributes.get("data-product-info")):
            try:
                offer = json.loads(value)
                if isinstance(offer, dict):
                    self.offer = offer
            except ValueError:
                pass
        if tag == "meta" and attributes.get("name") == "conceptId":
            self.concept_id = attributes.get("content")
        if tag == "a":
            url = urlsplit(attributes.get("href") or "")
            product = url.path.rstrip("/").rsplit("/", 1)[-1]
            if (url.scheme == "https" and url.netloc == "store.playstation.com"
                    and re.fullmatch(r"/[a-z]{2}-[a-z]{2}/product/[^/]+/?", url.path)
                    and (self.include_package or product != self.content_id)
                    and same_store_title(self.content_id, product)):
                self.product = product
                self.label = attributes.get("aria-label") or ""
                self.text = []

    def handle_data(self, data):
        if self.product:
            self.text.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self.product:
            if any(store_title_label(label) in self.labels for label in (self.label, " ".join(self.text))):
                self.matches.add(self.product)
            self.product = None


class StoreMatchRequired(ValueError):
    def __init__(self, options, message="Выберите карточку PlayStation Store в разделе «Об игре»"):
        super().__init__(message)
        self.options = options


def full_store_offer(data, *, product_id=None):
    name = data.get("name")
    kind = data.get("storeDisplayClassification") or data.get("productType")
    product = data.get("id") or data.get("productId")
    if (isinstance(name, str) and name.strip() and isinstance(product, str) and playstation_url(product)
            and (product_id is None or product == product_id) and isinstance(kind, str) and kind in STORE_FULL_GAME_TYPES
            and not STORE_FRIENDS_PASS.search(store_title_label(name))):
        return {"id": product, "name": name[:256], "platform": store_platform(product)}
    return None


def store_title_variants(name):
    # Keep the original URL first and bound retries for stacked edition labels.
    yield name
    for _ in range(3):
        shorter = STORE_EDITION_SUFFIX.sub("", name)
        if shorter == name:
            break
        yield shorter
        name = shorter


def find_store_matches(client, title, content_id, *, all_editions=False):
    name = store_title_label(title)
    locale = {"EP": "en-gb", "JP": "ja-jp", "HP": "en-hk"}.get(content_id[:2], "en-us")
    editions = {}
    for candidate in store_title_variants(name):
        if not candidate or candidate == content_id[7:16].lower():
            break
        slug = quote(candidate.replace(" ", "-"), safe="-")
        links = PlayStationEditionLinks(candidate, content_id, include_package=all_editions)
        links.labels.add(name)
        try:
            page = bounded_get(client, f"https://www.playstation.com/{locale}/games/{slug}/", 4_000_000)
            links.feed(page.decode("utf-8", errors="replace"))
            links.close()
        except httpx.HTTPStatusError as error:
            logger.info("PlayStation: %s для %s вернул HTTP %s", slug, content_id, error.response.status_code)
            if not (error.response.is_redirect or error.response.status_code in (404, 410)):
                break
            continue
        except (httpx.HTTPError, ValueError) as error:
            logger.info("PlayStation: поиск страницы для %s не удался (%s)", content_id, type(error).__name__)
            break
        product, options = store_page_matches(client, links, locale, title, candidate, all_editions)
        # Manual selection must reach the same fallback even if the original PKG is listed.
        editions.update((option["id"], option) for option in options)
        if any(item != content_id for item in editions):
            return product, list(editions.values())
    return None, list(editions.values())


def store_page_matches(client, links, locale, title, candidate, all_editions):
    name = store_title_label(title)
    content_id = links.content_id

    def eligible(offer):
        product = offer["id"]
        if product == content_id and not all_editions:
            return False
        if candidate == name or same_store_title(content_id, product):
            return True
        # A shortened slug can lead to another game. Only offer matching titles for manual selection.
        return candidate in store_title_variants(store_title_label(offer["name"]))

    choices = {}
    entries = links.offer.get("skus")
    for entry in [links.offer, *(entries[:20] if isinstance(entries, list) else [])]:
        if isinstance(entry, dict) and (offer := full_store_offer(entry)) and eligible(offer):
            choices[offer["id"]] = offer
    for product in sorted(links.matches):
        choices.setdefault(product, {"id": product, "name": title, "platform": store_platform(product)})
    exact = [product for product in choices if same_store_title(content_id, product)]
    if not all_editions and len(exact) == 1:
        return exact[0], [choices[exact[0]]]

    concept = links.offer.get("conceptId") or links.concept_id
    if isinstance(concept, (str, int)) and re.fullmatch(r"[0-9]{1,12}", str(concept)):
        ref = f"Concept:{concept}"
        try:
            props = playstation_props(bounded_get(client, f"https://store.playstation.com/{locale}/concept/{concept}", 3_000_000))
            default = concept_default_product(props, ref)
            if str(props.get("conceptId")) == str(concept):
                for slot in ("game-title", "upsells"):
                    for key, entry in playstation_cache(props, slot).items():
                        if key.startswith("Product:") and isinstance(entry, dict) and (
                            offer := full_store_offer(entry, product_id=key.removeprefix("Product:"))
                        ):
                            if eligible(offer):
                                choices[offer["id"]] = offer
                if (not all_editions and default in choices and same_store_title(content_id, default)
                        and store_title_label(choices[default]["name"]) == name):
                    return default, list(choices.values())
        except (httpx.HTTPError, KeyError, TypeError, ValueError, AttributeError):
            pass
    if all_editions:
        return None, list(choices.values())
    exact = [product for product in choices if same_store_title(content_id, product)]
    if len(exact) == 1:
        return exact[0], list(choices.values())
    same_name = [product for product in exact if store_title_label(choices[product]["name"]) == name]
    if len(same_name) == 1:
        return same_name[0], list(choices.values())
    return None, [choices[product] for product in exact or choices][:12]


def playstation_props(page, content_id=None):
    script = re.search(rb'<script\b[^>]*\bid="__NEXT_DATA__"[^>]*>(.*?)</script>', page, re.S)
    if not script:
        return {}
    props = json.loads(script[1])["props"]["pageProps"]
    return props if content_id is None or props.get("productId") == content_id else {}


def playstation_cache(props, slot):
    fragment = props.get("batarangs", {}).get(slot, {}).get("text", "")
    payload = re.search(r"<script\b[^>]*>(.*?)</script>", fragment, re.S)
    if not payload:
        return {}
    return json.loads(payload[1]).get("cache", {})


def playstation_slot(props, slot, item_id, *, entity="Product"):
    item = playstation_cache(props, slot).get(f"{entity}:{item_id}", {})
    return item if isinstance(item, dict) and str(item.get("id")) == item_id else {}


def store_base_game(props, product_id):
    product = playstation_slot(props, "game-title", product_id)
    classification = product.get("storeDisplayClassification")
    name = product.get("name")
    return ((classification is None or isinstance(classification, str) and classification in STORE_FULL_GAME_TYPES)
            and not (isinstance(name, str) and STORE_FRIENDS_PASS.search(store_title_label(name))))


def playstation_media(props, item_id, title, *, entity="Product"):
    role_urls = {}
    for slot in ("media-carousel", "background-image", "game-title", "upsells"):
        record = playstation_slot(props, slot, item_id, entity=entity)
        for item in record.get("media") or []:
            if (isinstance(item, dict) and item.get("type") == "IMAGE"
                    and isinstance(item.get("url"), str) and image_url(item["url"])
                    and urlsplit(item["url"]).netloc == PS_STORE_HOST):
                role_urls.setdefault(item.get("role"), item["url"])
    roles = (
        ("cover", "PORTRAIT_BANNER"), ("cover", "MASTER"),
        ("background", "GAMEHUB_COVER_ART"), ("background", "SIXTEEN_BY_NINE_BANNER"),
    )
    return [
        {"title": title, "id": f"{item_id}/{role}", "kind": kind,
         "source": PS_STORE_SOURCE, "url": role_urls[role], "exact": True}
        for kind, role in roles if role in role_urls
    ]


class DescriptionText(HTMLParser):
    blocks = {"p", "div", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6"}

    def __init__(self):
        super().__init__()
        self.parts = []
        self.ignored_tag = None

    def handle_starttag(self, tag, attrs):
        if self.ignored_tag:
            return
        if tag in {"script", "style", "template"}:
            self.ignored_tag = tag
        elif tag == "br":
            self.parts.append("\n")
        elif tag == "li":
            self.parts.append("\n• ")
        elif tag in self.blocks:
            self.parts.append("\n\n")

    def handle_endtag(self, tag):
        if self.ignored_tag:
            if tag == self.ignored_tag:
                self.ignored_tag = None
        elif tag in self.blocks:
            self.parts.append("\n\n")

    def handle_data(self, data):
        if not self.ignored_tag:
            self.parts.append(data)

    def text(self):
        lines = "\n".join(line.strip() for line in "".join(self.parts).splitlines())
        return re.sub(r"\n{3,}", "\n\n", lines).strip()


def description_text(descriptions):
    for kind in ("LONG", "SHORT"):
        for entry in descriptions:
            if not isinstance(entry, dict) or entry.get("type") != kind:
                continue
            value = entry.get("value")
            if not isinstance(value, str) or not value.strip():
                continue
            parser = DescriptionText()
            parser.feed(value)
            parser.close()
            if text := parser.text():
                return text
    return None


def store_languages(info, field, platform, *, allow_shared=True):
    by_platform = info.get(field + "ByPlatform") or []
    codes = next((row[field] for row in by_platform if isinstance(row, dict)
                  and row.get("platform") == platform and isinstance(row.get(field), list) and row[field]), None)
    if codes is None and (info.get("platforms") == [platform] or (allow_shared and not info.get("platforms"))):
        codes = info.get(field)
    if not isinstance(codes, list):
        return None
    aliases = {"ch": "zh-Hant", "zh": "zh-Hans"}
    normalized = list(dict.fromkeys(aliases.get(code.lower(), code.replace("_", "-")) for code in codes
                                   if isinstance(code, str) and re.fullmatch(r"[A-Za-z]{2,3}(?:[-_][A-Za-z0-9]{2,8})*", code)))
    return normalized or None


def prefer_languages(about, metadata):
    if metadata:
        for key, languages in metadata["localization"].items():
            about["localization"][key] = languages or about["localization"][key]


def playstation_details(props, content_id, locale, *, platform=None, concept_id=None):
    item_id = concept_id or content_id
    entity = "Concept" if concept_id else "Product"
    info = playstation_slot(props, "info", item_id, entity=entity)
    title = playstation_slot(props, "game-title", item_id, entity=entity)
    if not (info or title):
        return None

    description = description_text([*(info.get("descriptions") or []), *(title.get("descriptions") or [])])
    genre_values = info.get("localizedGenres") or title.get("localizedGenres") or []
    genres = list(dict.fromkeys(genre["value"] for genre in genre_values
                                if isinstance(genre, dict) and isinstance(genre.get("value"), str) and genre["value"]))
    publisher = info.get("publisherName") or title.get("publisherName")
    release = info.get("releaseDate") or title.get("releaseDate")
    if concept_id and isinstance(release, dict):
        release = release.get("value")
    try:
        release_date = date.fromisoformat(release[:10]).isoformat() if isinstance(release, str) else None
    except ValueError:
        release_date = None
    notices = playstation_slot(props, "compatibility-notices", item_id, entity=entity).get("compatibilityNoticesByPlatform") or {}
    players = next((entry["value"] for entry in (notices.get("Common") or [])
                    if isinstance(entry, dict) and entry.get("type") == "NO_OF_PLAYERS"
                    and isinstance(entry.get("value"), str) and re.fullmatch(r"\d+(?:[-–]\d+)?", entry["value"])), None)
    actual_locale = props.get("locale") or locale
    russian = actual_locale.startswith("ru-") and bool(description and
                  len(re.findall("[А-Яа-яЁё]", description)) > len(re.findall("[A-Za-z]", description)))
    product_platform = store_platform(content_id)
    platform = platform or product_platform
    allow_shared = not concept_id and platform == product_platform
    languages = {
        kind: store_languages(info, field, platform, allow_shared=allow_shared)
        or store_languages(title, field, platform, allow_shared=allow_shared)
        for kind, field in (("screen", "screenLanguages"), ("audio", "spokenLanguages"))
    }
    return {
        "description": description, "language": "ru" if russian else "en",
        "publisher": publisher if isinstance(publisher, str) else None, "genres": genres,
        "release_date": release_date, "players": players,
        "localization": languages,
        "url": playstation_url(content_id, actual_locale if actual_locale in ("ru-ua", "en-us") else locale),
    }


def playstation_description(page, content_id, locale="en-us"):
    return playstation_details(playstation_props(page, content_id), content_id, locale)


def playstation_dlc_description(client, content_id, locale):
    fallback = None
    for region in dict.fromkeys(("ru-ua", locale)):
        url = playstation_url(content_id, region)
        try:
            info = playstation_description(bounded_get(client, url, 3_000_000), content_id, region)
        except (httpx.HTTPError, KeyError, TypeError, ValueError, AttributeError):
            continue
        if info and info["description"]:
            if info["language"] == "ru" or region == locale:
                return info["description"]
            fallback = info["description"]
    return fallback


def playstation_dlc_candidates(props, content_id, *, platform=None):
    platform = platform or store_platform(content_id)
    addons = playstation_cache(props, "add-ons")
    related = []
    for key, value in addons.get("ROOT_QUERY", {}).items():
        if key.startswith("addOnProductsByProductIdRetrieve(") and f'"productId":"{content_id}"' in key:
            related.extend(value.get("addOnProducts", []))
    locale = props.get("locale")
    if locale not in ("ru-ua", "en-us", "en-gb", "ja-jp", "en-hk"):
        locale = "en-us"
    candidates = []
    for ref in dict.fromkeys(item.get("__ref", "") for item in related):
        item = addons.get(ref, {})
        product_id = item.get("id")
        name = item.get("name")
        if (product_id != content_id and playstation_url(product_id) and isinstance(name, str) and name.strip()
                and platform in (item.get("platforms") or [])
                and item.get("storeDisplayClassification") != "LANGUAGE_PACK"
                and not any(LANGUAGE_PACK.search(text or "") for text in (name, item.get("invariantName")))):
            candidates.append({"id": product_id, "kind": "dlc", "name": name[:256], "description": None,
                               "content_id": product_id, "locale": locale})

    editions = playstation_cache(props, "upsells")
    product = editions.get("Product:" + content_id, {})
    concept = editions.get((product.get("concept") or {}).get("__ref"), {})
    products = [editions.get(ref.get("__ref"), {}) for ref in concept.get("products", [])]
    standard = next((item for item in products if (item.get("edition") or {}).get("type") == "STANDARD"
                     and platform in (item.get("platforms") or [])), product)
    names = (concept.get("name"), standard.get("name"), standard.get("invariantName"),
             *((standard.get("edition") or {}).get("features") or []))
    base_names = {comparable(name) for name in names if isinstance(name, str)}
    base_names.update(("main game", "base game", "full game", "основная игра", "полная игра"))
    for item in products:
        edition = item.get("edition") or {}
        name = edition.get("name")
        edition_id = item.get("id")
        if (not playstation_url(edition_id) or not isinstance(name, str) or not name.strip()
                or platform not in (item.get("platforms") or [])
                or item.get("storeDisplayClassification") in ("DEMO", "TRIAL")
                or edition.get("type") == "STANDARD"):
            continue
        features = [feature.strip() for feature in (edition.get("features") or [])
                    if isinstance(feature, str) and feature.strip() and comparable(feature) not in base_names
                    and not LANGUAGE_PACK.search(feature)]
        if features:
            candidates.append({"id": edition_id, "kind": "edition", "name": name[:245],
                               "description": "\n".join("• " + feature for feature in features),
                               "content_id": None, "locale": locale})
    return candidates


def playstation_dlc(client, content_id, *, platform=None):
    failure = None
    source = None
    candidates = []
    for locale in playstation_locales(content_id):
        url = playstation_url(content_id, locale)
        try:
            props = playstation_props(bounded_get(client, url, 3_000_000), content_id)
            if props and store_base_game(props, content_id):
                source = props, locale
                candidates = playstation_dlc_candidates(props, content_id, platform=platform)
                if candidates:
                    break
        except httpx.HTTPStatusError as error:
            if not (error.response.is_redirect or error.response.status_code in (404, 410)):
                failure = error
        except (httpx.HTTPError, KeyError, TypeError, ValueError, AttributeError) as error:
            failure = error
    if source is None:
        if failure:
            raise failure
        return None
    props, locale = source
    items = {(item["kind"], item["id"]): item for item in candidates}
    for item in related_store_dlc(client, props, content_id, locale, platform=platform):
        items.setdefault((item["kind"], item["id"]), item)
    return list(items.values())


def link_local_dlc(items, package_id, local_packages):
    store_product = STORE_PRODUCT_ALIASES.get(package_id)
    if not store_product or store_platform(store_product) == store_platform(package_id):
        return items

    local_ids = {item["content_id"] for item in local_packages if item["kind"] == "dlc"}
    store_prefix = store_product.partition("_")[0]
    package_prefix = package_id.partition("_")[0]
    linked = []
    for item in items:
        source = item["content_id"] or ""
        prefix, _, suffix = source.partition("_")
        local = f"{package_prefix}_{suffix}"
        linked.append({**item, "content_id": local} if prefix == store_prefix and local in local_ids else item)
    return linked


def product_concept(props, content_id):
    concept = playstation_slot(props, "game-title", content_id).get("concept") or {}
    ref = concept.get("__ref", "")
    return ref if re.fullmatch(r"Concept:[0-9]{1,12}", ref) else None


def concept_default_product(props, ref):
    if str(props.get("conceptId")) != ref.split(":", 1)[1]:
        return None
    for slot in ("info", "game-title"):
        entry = playstation_cache(props, slot).get(ref, {})
        product_ref = (entry.get("defaultProduct") or {}).get("__ref", "")
        if product_ref.startswith("Product:"):
            return product_ref.removeprefix("Product:")
    return None


def related_store_dlc(client, props, content_id, source_locale, *, platform=None):
    ref = product_concept(props, content_id)
    if not ref:
        return []
    concept_id = ref.split(":", 1)[1]
    for locale in playstation_locales(content_id):
        if locale == source_locale:
            continue
        try:
            url = f"https://store.playstation.com/{locale}/concept/{concept_id}"
            concept = playstation_props(bounded_get(client, url, 3_000_000))
            related_id = concept_default_product(concept, ref)
            if not playstation_url(related_id) or related_id[:11] != content_id[:11]:
                continue
            url = playstation_url(related_id, locale)
            related = playstation_props(bounded_get(client, url, 3_000_000), related_id)
            if product_concept(related, related_id) != ref:
                continue
            candidates = [item for item in playstation_dlc_candidates(related, related_id, platform=platform)
                          if item["kind"] == "dlc" and item["id"][:6] == content_id[:6]]
            if candidates:
                return candidates
        except (httpx.HTTPError, KeyError, TypeError, ValueError, AttributeError):
            continue
    return []


def russian_concept(client, product_props, content_id, *, platform=None):
    ref = product_concept(product_props, content_id)
    if not ref:
        return None
    concept_id = ref.split(":", 1)[1]
    url = f"https://store.playstation.com/ru-ua/concept/{concept_id}"
    props = playstation_props(bounded_get(client, url, 3_000_000))
    localized_id = concept_default_product(props, ref)
    if not playstation_url(localized_id) or localized_id[7:11] != content_id[7:11]:
        return None
    result = playstation_details(props, localized_id, "ru-ua", platform=platform)
    if result and result["language"] == "ru":
        result["url"] = url
        if localized_id != content_id:
            result["localization"] = {"screen": None, "audio": None}
        return result
    return None


def playstation_about(client, content_id, *, platform=None):
    metadata, failure = None, None
    concept_id = None
    for locale in playstation_locales(content_id):
        url = playstation_url(content_id, locale)
        try:
            props = playstation_props(bounded_get(client, url, 3_000_000), content_id)
            about = (playstation_details(props, content_id, locale, platform=platform)
                     if store_base_game(props, content_id) else None)
        except httpx.HTTPStatusError as error:
            if error.response.is_redirect:
                concept_id = concept_id or redirected_concept(error.response)
            if not (error.response.is_redirect or error.response.status_code in (404, 410)):
                failure = error
            continue
        except (httpx.HTTPError, KeyError, TypeError, ValueError, AttributeError) as error:
            failure = error
            continue
        if not about:
            continue
        if locale == "ru-ua" and about["language"] != "ru":
            metadata = about
            continue
        if locale != "ru-ua":
            try:
                localized = russian_concept(client, props, content_id, platform=platform)
            except (httpx.HTTPError, KeyError, TypeError, ValueError, AttributeError):
                localized = None
            if localized:
                for key in ("release_date", "players"):
                    localized[key] = about[key] or localized[key]
                prefer_languages(localized, about)
                prefer_languages(localized, metadata)
                return localized
        if about["description"]:
            if metadata:
                for key in ("publisher", "genres", "release_date", "players"):
                    about[key] = metadata[key] or about[key]
                prefer_languages(about, metadata)
            return about
        metadata = metadata or about
    for props, concept, locale, url in store_concept_pages(client, content_id, concept_id):
        about = playstation_details(props, content_id, locale, platform=platform, concept_id=concept)
        if about and about["description"]:
            about["url"] = url
            prefer_languages(about, metadata)
            return about
    if metadata is None and failure:
        raise failure
    return metadata


class Artwork:
    def __init__(self, directory=None, *, database=None):
        self.database = database
        if database is not None:
            directory = database.directory
        self.keys_file = directory / "artwork-keys.json" if directory is not None else None

    def saved_keys(self):
        if self.keys_file is None:
            return {}
        try:
            data = json.loads(self.keys_file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        if not isinstance(data, dict):
            raise ValueError("Некорректный файл ключей оформления")
        return {key: data[key] for key in ARTWORK_KEYS if isinstance(data.get(key), str)}

    def save_keys(self, changes):
        data = self.saved_keys()
        for key, value in changes.items():
            if value is None:
                data.pop(key, None)
            else:
                data[key] = value
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.keys_file.parent, delete=False) as stream:
            staged = Path(stream.name)
            try:
                json.dump(data, stream)
                stream.close()
                staged.replace(self.keys_file)
            finally:
                staged.unlink(missing_ok=True)

    def credentials(self):
        return {**{key: os.getenv(key) for key in ARTWORK_KEYS}, **self.saved_keys()}

    def providers(self):
        return {PS_STORE_SOURCE: True, STEAMGRIDDB_SOURCE: bool(self.credentials()["STEAMGRIDDB_API_KEY"])}

    def steamgrid(self, client, title, *, kinds=("cover", "background"), exact_only=False):
        headers = {"Authorization": "Bearer " + (self.credentials()["STEAMGRIDDB_API_KEY"] or "")}
        base = "https://www.steamgriddb.com/api/v2"
        response = client.get(base + "/search/autocomplete/" + quote(title, safe=""), headers=headers)
        if response.status_code == 404:
            return [], []
        response.raise_for_status()
        matches = response.json().get("data", [])
        exact = [row for row in matches if comparable(row.get("name", "")) == comparable(title)]
        if exact_only and len(exact) != 1:
            return [], []
        sources = (("cover", "grids", {"dimensions": "600x900"}, 6), ("background", "heroes", {}, 4))
        result, issues = [], []
        for game in (exact or matches)[:2]:
            game_id = int(game["id"])
            for kind, endpoint, filters, limit in sources:
                if kind not in kinds:
                    continue
                params = {"types": "static", "nsfw": "false", "humor": "false", **filters}
                try:
                    response = client.get(f"{base}/{endpoint}/game/{game_id}", headers=headers, params=params)
                    if response.status_code == 404:
                        continue
                    response.raise_for_status()
                    images = [item for item in response.json().get("data", []) if image_url(item.get("url", ""))]
                    for item in images[:limit]:
                        result.append({"title": game["name"], "id": str(item["id"]), "kind": kind,
                                       "source": STEAMGRIDDB_SOURCE, "url": item["url"], "exact": len(exact) == 1})
                except httpx.HTTPStatusError as error:
                    if error.response.status_code == 401:
                        raise
                    issues.append(f"{STEAMGRIDDB_SOURCE}: {endpoint} вернул HTTP {error.response.status_code}")
                except (httpx.HTTPError, KeyError, TypeError, ValueError, AttributeError):
                    issues.append(f"{STEAMGRIDDB_SOURCE}: не удалось загрузить {endpoint}")
                finally:
                    time.sleep(0.3)
        return result, list(dict.fromkeys(issues))

    def store_lookup(self, client, title, content_id, fetch, *, allow_cross_platform=False, same_title_for_dlc=False,
                     is_usable=None):
        setting = STORE_PRODUCT_SETTING + content_id
        known = STORE_PRODUCT_ALIASES.get(content_id)
        if known and not allow_cross_platform and store_platform(known) != store_platform(content_id):
            known = None
        cached = None
        confirmed = False
        other_dlc_edition = False
        if self.database is not None:
            with self.database.connect() as db:
                row = db.execute("SELECT value FROM settings WHERE key=?", (setting,)).fetchone()
            if row:
                value = row["value"]
                confirmed = value.startswith(CONFIRMED_STORE_PRODUCT)
                product = value.removeprefix(CONFIRMED_STORE_PRODUCT)
                other_dlc_edition = (confirmed and same_title_for_dlc and product != known
                                     and not same_store_title(content_id, product))
                if (product == known or same_store_title(content_id, product)
                        or (confirmed and not same_title_for_dlc and playstation_url(product)
                            and (allow_cross_platform or store_platform(product) == store_platform(content_id)))):
                    cached = product

        first_choices = dict.fromkeys(product for product in (cached, content_id, known) if product)

        options = []

        def products():
            yield from first_choices
            alternate, choices = find_store_matches(client, title, content_id)
            if not alternate:
                options.extend(choices)
            if alternate and alternate not in first_choices:
                yield alternate

        failure, partial = None, None
        for product in products():
            try:
                result = fetch(client, product)
            except httpx.HTTPStatusError as error:
                if not (error.response.is_redirect or error.response.status_code in (404, 410)):
                    raise
                failure = error
                continue
            except (httpx.TimeoutException, httpx.ConnectError) as error:
                failure = error
                continue
            if result is None:
                continue
            if is_usable is not None and not is_usable(result):
                if partial is None:
                    partial = result
                continue
            if product not in (cached, content_id) and self.database is not None and not (confirmed and cached):
                with self.database.connect() as db:
                    changed = db.execute(
                        """INSERT INTO settings VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value
                           WHERE settings.value NOT LIKE ?""",
                        (setting, product, CONFIRMED_STORE_PRODUCT + "%"),
                    ).rowcount
                if changed:
                    logger.info("PlayStation Store: для PKG %s найдена карточка %s", content_id, product)
            return result
        if partial is not None:
            return partial
        if other_dlc_edition:
            raise StoreMatchRequired([], "Проверенная карточка PlayStation Store относится к другому изданию. "
                                          "DLC можно связать с локальным PKG вручную.")
        if options:
            raise StoreMatchRequired(options)
        if failure:
            raise failure
        return None

    def playstation(self, client, title, content_id):
        if not playstation_url(content_id):
            return []
        return self.store_lookup(client, title, content_id, lambda client, product: self.store_media(client, title, product),
                                 allow_cross_platform=True, is_usable=bool) or []

    def store_media(self, client, title, content_id):
        failure = None
        found = False
        concept_id = None
        for locale in playstation_locales(content_id):
            url = playstation_url(content_id, locale)
            try:
                page = bounded_get(client, url, 3_000_000)
            except httpx.HTTPStatusError as error:
                if error.response.is_redirect:
                    concept_id = concept_id or redirected_concept(error.response)
                if not (error.response.is_redirect or error.response.status_code in (404, 410)):
                    raise
                failure = error
                continue
            except httpx.TimeoutException as error:
                failure = error
                continue
            if (props := playstation_props(page, content_id)) and store_base_game(props, content_id):
                found = True
                if candidates := playstation_media(props, content_id, title):
                    return candidates
        for props, concept, _, _ in store_concept_pages(client, content_id, concept_id):
            if candidates := playstation_media(props, concept, title, entity="Concept"):
                return candidates
        if not found and failure:
            raise failure
        return [] if found else None

    def search(self, title, content_id=None):
        available = self.providers()
        found, issues = [], []
        with httpx.Client(timeout=7, follow_redirects=False) as client:
            sources = ((PS_STORE_SOURCE, lambda: (self.playstation(client, title, content_id), [])),
                       (STEAMGRIDDB_SOURCE, lambda: self.steamgrid(client, title)))
            for label, obtain in sources:
                if not available[label]:
                    continue
                try:
                    items, source_issues = obtain()
                    found.extend(items)
                    issues.extend(source_issues)
                    if label == STEAMGRIDDB_SOURCE and not items and not source_issues:
                        issues.append("SteamGridDB не нашёл подходящих обложек или фонов")
                except httpx.HTTPStatusError as error:
                    status = error.response.status_code
                    if label == STEAMGRIDDB_SOURCE and status == 401:
                        issues.append(f"{label} отклонил ключ (HTTP {status})")
                    else:
                        issues.append(f"{label} вернул HTTP {status}")
                except StoreMatchRequired as error:
                    issues.append(str(error))
                except (httpx.HTTPError, KeyError, TypeError, ValueError, AttributeError):
                    issues.append(f"{label} временно недоступен или вернул ошибку")
        return found, issues

    def download(self, candidate):
        url = candidate["url"]
        if not image_url(url):
            raise ValueError("Неизвестный источник изображения")
        with httpx.Client(timeout=8, follow_redirects=False) as client:
            return bounded_get(client, url, MAX_IMAGE)
