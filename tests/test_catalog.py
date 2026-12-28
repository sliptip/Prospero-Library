import hashlib
import html
import io
import json
import os
import sqlite3
import ssl
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile

import httpx
from fastapi.testclient import TestClient
from PIL import Image

from backend import artwork, catalog, database, patches, scanner
from backend.main import create_app
from backend.seed import VERSION_URI

CASTLEVANIA_INFO = """[General]
  Package type: FIH Debug — installable on a PS5 in debug mode
  Content ID: JP0101-PPSA35399_00-CVBCAPP000000000
  Content type: Application / game (0x20)
  Title: Castlevania: Belmont's Curse
  App type: Game / application (gd) · DRM standard
  Version: content 01.000.000 · master 01.00
  SDK: 0x1100000000000000 (SDK 11)
  Required system software: 0x1340000000000000
[param.json]
  contentVersion: 01.000.000
  titleId: PPSA35399
  versionFileUri: """ + VERSION_URI


def game_body(game, **changes):
    fields = set(catalog.GameInput.model_fields)
    return {**{key: value for key, value in game.items() if key in fields}, **changes}


def mock_patch_requests(respond):
    factory = httpx.Client
    return patch.object(patches.httpx, "Client",
                        side_effect=lambda **kwargs: factory(transport=httpx.MockTransport(respond), **kwargs))


def restore_pre_v7_schema(db):
    db.execute("DROP TABLE dlc_updates")
    db.execute("ALTER TABLE files DROP COLUMN last_path")
    db.execute("ALTER TABLE files DROP COLUMN seen_at")
    db.execute("ALTER TABLE ps4_extras DROP COLUMN last_path")


class PortableDataTest(unittest.TestCase):
    def test_default_data_moves_with_the_program_folder(self):
        with TemporaryDirectory() as temporary, patch.dict(os.environ, {"PROSPERO_DATA": "", "PROSPERO_EMPTY_LIBRARY": "0"}):
            program = Path(temporary) / "Prospero Library"
            moved = Path(temporary) / "Другой диск"
            legacy = program.parent / "LocalAppData" / "Prospero Library"
            database.Database(legacy).initialize()
            with sqlite3.connect(legacy / "library.db") as db:
                db.execute("UPDATE games SET notes='Старая библиотека'")
            with patch.dict(os.environ, {"LOCALAPPDATA": str(legacy.parent)}), \
                    patch.object(database, "APP_DIRECTORY", program), patch("backend.main.APP_DIRECTORY", program), \
                    TestClient(create_app(), base_url="http://localhost") as client:
                self.assertNotEqual(client.get("/api/games/1").json()["notes"], "Старая библиотека")
                self.assertEqual(client.get("/api/logs").status_code, 200)
            data = program / "data"
            self.assertTrue((data / "library.db").is_file())
            self.assertTrue((data / "logs" / "prospero.log").is_file())
            self.assertTrue((data / "artwork").is_dir())
            self.assertTrue((data / "backups").is_dir())
            with sqlite3.connect(data / "library.db") as db:
                db.execute("UPDATE games SET notes='Переносимая библиотека'")
            program.rename(moved)
            with patch.object(database, "APP_DIRECTORY", moved), patch("backend.main.APP_DIRECTORY", moved), \
                    TestClient(create_app(), base_url="http://localhost") as client:
                self.assertEqual(client.get("/api/games/1").json()["notes"], "Переносимая библиотека")
            with sqlite3.connect(legacy / "library.db") as db:
                self.assertEqual(db.execute("SELECT notes FROM games").fetchone()[0], "Старая библиотека")

    def test_data_overrides_support_relative_and_absolute_paths(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            program = root / "Prospero"
            with patch.object(database, "APP_DIRECTORY", program):
                for configured, expected in (("collection/data", program / "collection/data"),
                                             (str(root / "other"), root / "other")):
                    with self.subTest(configured=configured), patch.dict(os.environ, {"PROSPERO_DATA": configured}):
                        self.assertEqual(database.app_data_directory(), expected)


class LocalCatalogTest(unittest.TestCase):
    def setUp(self):
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.data = self.root / "data"
        self.env = patch.dict(os.environ, {"PROSPERO_EMPTY_LIBRARY": "0"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.automatic_checks = patch("backend.jobs.Jobs.check_new_game")
        self.automatic_checks.start()
        self.addCleanup(self.automatic_checks.stop)
        self.client = TestClient(create_app(self.data), base_url="http://localhost")
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def initial(self):
        return self.client.get("/api/games/1").json()

    def wait_job(self, response):
        self.assertEqual(response.status_code, 202, response.text)
        return self.wait_for_job(response.json())

    def wait_for_job(self, job):
        timeout = time.monotonic() + 8
        while job["status"] in {"running", "cancelling"} and time.monotonic() < timeout:
            time.sleep(.05)
            job = self.client.get(f"/api/jobs/{job['id']}").json()
        self.assertNotIn(job["status"], {"running", "cancelling"})
        return job

    def test_initial_metadata_and_manual_add(self):
        initial = self.initial()
        self.assertEqual((initial["version"], initial["firmware"], initial["size_bytes"]),
                         ("01.000.000", "13.40", 4043482656))
        self.assertEqual(len(initial["dlc"]), 2)
        self.assertTrue(all(dlc["status"] == "included" for dlc in initial["dlc"]))
        self.assertIsNone(initial["ru_audio"])
        self.assertIsNone(initial["patch"]["latest"])
        self.assertEqual(self.client.post("/api/games", json={"title": "Ёж", "platform": "PS4",
                                                                             "title_id": "CUSA12345"}).status_code, 201)
        self.assertEqual(self.client.post("/api/games", json={"title": "Другой", "platform": "PS4",
                                                                             "title_id": "CUSA12345"}).status_code, 409)
        self.assertEqual(self.client.post("/api/games", json={"title": "Ошибка", "platform": "PS5",
                                                                             "title_id": "CUSA12345"}).status_code, 422)

    def test_remove_card(self):
        self.assertEqual(self.client.delete("/api/games/1").status_code, 200)
        self.assertEqual(self.client.get("/api/games").json(), [])
        self.assertEqual(self.client.get("/api/games/1").status_code, 404)

    def test_game_order_survives_restart_and_reused_id(self):
        def add(title_id):
            return self.client.post("/api/games", json={"title": title_id, "platform": "PS5", "title_id": title_id}).json()["id"]

        middle = add("PPSA12345")
        last = add("PPSA12346")
        self.assertEqual(self.client.post("/api/games/order", json={"source_id": 1, "target_id": last}).json(),
                         [last, middle, 1])
        self.assertEqual(self.client.post("/api/games/order", json={"source_id": 1, "target_id": 99}).status_code, 404)
        with TestClient(create_app(self.data), base_url="http://localhost") as restarted:
            self.assertEqual([game["id"] for game in restarted.get("/api/games").json()], [last, middle, 1])
        self.assertEqual(self.client.delete(f"/api/games/{last}").status_code, 200)
        self.assertEqual(add("PPSA12347"), last)
        self.assertEqual([game["id"] for game in self.client.get("/api/games").json()], [middle, 1, last])

    def test_clear_diagnostic_log_preserves_future_logging(self):
        previous = self.data / "logs" / "prospero.log.1"
        previous.write_text("Предыдущая ротация", encoding="utf-8")
        self.assertIn("Prospero Library запущена", self.client.get("/api/logs").json()["text"])
        rejected = self.client.delete("/api/logs", headers={"Origin": "http://foreign.example"})
        self.assertEqual(rejected.status_code, 403)
        self.assertEqual(self.client.delete("/api/logs").json(), {"text": ""})
        self.assertFalse(previous.exists())
        self.assertEqual(self.client.get("/api/logs?download=true").text, "")
        self.wait_job(self.client.post("/api/scan", json={}))
        after = self.client.get("/api/logs").json()["text"]
        self.assertNotIn("Prospero Library запущена", after)
        self.assertIn("Укажите папки коллекции в настройках", after)

    def test_game_about_prefers_russian_and_keeps_the_store_metadata(self):
        content_id = self.initial()["content_id"]
        product = {"id": content_id, "publisherName": "Publisher", "localizedGenres": [{"value": "Боевики"}],
                   "releaseDate": "2026-10-15T00:00:00Z",
                   "platforms": ["PS4", "PS5"], "screenLanguages": ["en", "ja"],
                   "screenLanguagesByPlatform": [{"platform": "PS4", "screenLanguages": ["ja"]},
                                                 {"platform": "PS5", "screenLanguages": ["ru", "pt_BR", "ch", "zh"]}],
                   "spokenLanguagesByPlatform": [{"platform": "PS4", "spokenLanguages": ["ru"]},
                                                 {"platform": "PS5", "spokenLanguages": ["en", "ja"]}],
                   "descriptions": [{"type": "SHORT", "value": "Краткое описание"},
                                    {"type": "LONG", "value": "<p>Вступление &amp; сюжет</p><h3>Особенности</h3>"
                                                               "<ul><li>Первый пункт</li><li>Второй пункт</li></ul>"
                                                               "<script>ignored text</script>"}]}
        product_key = "Product:" + content_id
        cache = json.dumps({"cache": {"Product:" + content_id: product}}).replace("<", "\\u003c")
        notices = json.dumps({"cache": {product_key: {"id": content_id, "compatibilityNoticesByPlatform": {
            "Common": [{"type": "NO_OF_PLAYERS", "value": "1-2"}]
        }}}})
        props = {"productId": content_id, "locale": "ru-ua", "batarangs": {
            "info": {"text": f"<script>{cache}</script>"}, "compatibility-notices": {"text": f"<script>{notices}</script>"},
        }}
        data = json.dumps({"props": {"pageProps": props}}).replace("<", "\\u003c")
        page = f'<script id="__NEXT_DATA__">{data}</script>'.encode()
        url = f"https://store.playstation.com/ru-ua/product/{content_id}"
        requests = []

        def store(request):
            requests.append(str(request.url))
            return httpx.Response(200, content=page)

        store_client = httpx.Client(transport=httpx.MockTransport(store))
        languages = {"screen": ["ru", "pt-BR", "zh-Hant", "zh-Hans"], "audio": ["en", "ja"]}
        with patch("backend.main.httpx.Client", return_value=store_client):
            response = self.client.get("/api/games/1/about")
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json(), {"description": "Вступление & сюжет\n\nОсобенности\n\n• Первый пункт\n• Второй пункт",
                                               "language": "ru", "publisher": "Publisher", "genres": ["Боевики"],
                                               "release_date": "2026-10-15", "players": "1-2", "url": url,
                                               "localization": languages})
            self.assertEqual(self.initial()["official_localization"], languages)
            self.assertEqual(self.initial()["store_release_date"], "2026-10-15")
            manual = self.client.post("/api/games", json={"title": "Manual", "platform": "PS5", "title_id": "PPSA12345"}).json()
            self.assertIsNone(self.client.get(f"/api/games/{manual['id']}/about").json())
        self.assertEqual(requests, [url])
        self.assertIsNone(artwork.playstation_description(page, "UP9000-CUSA07408_00-00000000GODOFWAR"))

        backup = self.client.post("/api/backups").json()["name"]
        with sqlite3.connect(self.data / "library.db") as db:
            db.execute("DELETE FROM store_about")
        self.assertEqual(self.client.post("/api/backups/restore", json={"name": backup}).status_code, 200)
        with patch("backend.main.httpx.Client", side_effect=AssertionError("Unexpected Store request")), \
                TestClient(create_app(self.data), base_url="http://localhost") as reopened:
            self.assertEqual(reopened.get("/api/games/1/about").json(), response.json())

    def test_game_about_falls_back_to_english_when_russian_is_unavailable(self):
        content_id = self.initial()["content_id"]
        product = {"id": content_id, "publisherName": "Publisher",
                   "descriptions": [{"type": "LONG", "value": "Official English description"}]}
        cache = json.dumps({"cache": {"Product:" + content_id: product}})
        props = {"productId": content_id, "locale": "en-us", "batarangs": {"info": {"text": f"<script>{cache}</script>"}}}
        payload = json.dumps({"props": {"pageProps": props}}).replace("<", r"\u003c")
        requests = []

        def store(request):
            requests.append(request.url.path)
            if not request.url.path.startswith("/en-us/"):
                return httpx.Response(404)
            return httpx.Response(200, content=f'<script id="__NEXT_DATA__">{payload}</script>'.encode())

        store_client = httpx.Client(transport=httpx.MockTransport(store))
        with patch("backend.main.httpx.Client", return_value=store_client):
            result = self.client.get("/api/games/1/about")
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["language"], "en")
        self.assertEqual(result.json()["description"], "Official English description")
        self.assertEqual(result.json()["localization"], {"screen": None, "audio": None})
        self.assertEqual(requests, [f"/ru-ua/product/{content_id}", f"/ja-jp/product/{content_id}",
                                    f"/en-us/product/{content_id}"])

    def test_game_about_finds_a_russian_edition_of_the_same_concept(self):
        content_id = self.initial()["content_id"]
        localized_id = "EP0101-PPSA35400_00-CVBCAPP000000000"
        concept_key = "Concept:227770"

        def fragment(cache):
            return {"text": f'<script>{json.dumps({"cache": cache})}</script>'}

        def page(props):
            payload = json.dumps({"props": {"pageProps": props}}).replace("<", r"\u003c")
            return f'<script id="__NEXT_DATA__">{payload}</script>'.encode()

        english = {"id": content_id, "releaseDate": "2026-10-15", "concept": {"__ref": concept_key},
                   "spokenLanguages": ["en"],
                   "descriptions": [{"type": "LONG", "value": "English description"}]}
        localized = {"id": localized_id, "releaseDate": "2026-10-14", "localizedGenres": [{"value": "Боевики"}],
                     "spokenLanguages": ["ru"], "screenLanguages": ["ru"],
                     "descriptions": [{"type": "LONG", "value": "Официальное описание на русском"}]}
        requests = []

        def store(request):
            requests.append(request.url.path)
            if request.url.path in {f"/ru-ua/product/{content_id}", f"/ja-jp/product/{content_id}"}:
                return httpx.Response(404)
            if request.url.path == f"/en-us/product/{content_id}":
                return httpx.Response(200, content=page({"productId": content_id, "locale": "en-us",
                    "batarangs": {"game-title": fragment({f"Product:{content_id}": english})}}))
            return httpx.Response(200, content=page({"conceptId": "227770", "locale": "ru-ua", "batarangs": {
                "info": fragment({f"Product:{localized_id}": localized,
                                  concept_key: {"defaultProduct": {"__ref": f"Product:{localized_id}"}}})}}))

        store_client = httpx.Client(transport=httpx.MockTransport(store))
        with patch("backend.main.httpx.Client", return_value=store_client):
            response = self.client.get("/api/games/1/about")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["language"], "ru")
        self.assertEqual(response.json()["release_date"], "2026-10-15")
        self.assertEqual(response.json()["localization"], {"screen": None, "audio": ["en"]})
        self.assertEqual(requests, [f"/ru-ua/product/{content_id}", f"/ja-jp/product/{content_id}",
                                    f"/en-us/product/{content_id}", "/ru-ua/concept/227770"])

    def test_store_concept_without_a_product_supplies_description_and_artwork(self):
        concept_id = "229768"
        item = {"id": concept_id, "defaultProduct": None, "name": "Безумцы™",
                "releaseDate": {"type": "DAY_MONTH_YEAR", "value": "2018-03-07T00:00:00Z"},
                "descriptions": [{"type": "LONG", "value": "Официальное описание игры"}],
                "screenLanguages": ["ru"],
                "media": [{"type": "IMAGE", "role": "MASTER", "url": "https://image.api.playstation.com/cover.jpg"},
                          {"type": "IMAGE", "role": "GAMEHUB_COVER_ART", "url": "https://image.api.playstation.com/bg.jpg"}]}
        cache = {"cache": {f"Concept:{concept_id}": item}}
        fragment = {"text": f'<script>{json.dumps(cache)}</script>'}
        props = {"conceptId": concept_id, "locale": "ru-ua", "batarangs": {"info": fragment, "media-carousel": fragment}}
        payload = json.dumps({"props": {"pageProps": props}}).replace("<", r"\u003c")
        path = f"/ru-ua/concept/{concept_id}"

        for package in ("EP9000-CUSA09638_00-0000000000000000", "EP9000-CUSA99999_00-0000000000000000"):
            with self.subTest(package=package):
                def store(request):
                    if request.url.path == path:
                        return httpx.Response(200, text=f'<script id="__NEXT_DATA__">{payload}</script>')
                    if package.startswith("EP9000-CUSA99999") and "/product/" in request.url.path:
                        return httpx.Response(302, headers={"Location": path})
                    return httpx.Response(404)

                with httpx.Client(transport=httpx.MockTransport(store)) as client:
                    info = artwork.playstation_about(client, package)
                    media = artwork.Artwork().playstation(client, "Frantics", package)
                self.assertEqual(info["description"], "Официальное описание игры")
                self.assertEqual(info["release_date"], "2018-03-07")
                self.assertEqual(info["url"], "https://store.playstation.com" + path)
                self.assertEqual(info["localization"], {"screen": None, "audio": None})
                self.assertEqual({entry["kind"] for entry in media}, {"cover", "background"})
                self.assertTrue(all(entry["source"] == artwork.PS_STORE_SOURCE for entry in media))

    def test_legacy_store_cache_survives_offline_and_picks_up_languages(self):
        content_id = self.initial()["content_id"]
        saved = {"language": "ru", "description": "Русское описание в базе"}
        with sqlite3.connect(self.data / "library.db") as db:
            db.execute("INSERT INTO store_about VALUES (?,?,?)", (content_id, "ru", json.dumps(saved)))
        offline = httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(503)))
        with patch("backend.main.httpx.Client", return_value=offline):
            self.assertEqual(self.client.get("/api/games/1/about").json(), saved)
        languages = {"screen": ["ru", "en"], "audio": ["ja"]}
        with patch("backend.main.httpx.Client"), \
                patch("backend.main.playstation_about", return_value={"language": "en", "localization": languages}):
            self.assertEqual(self.client.get("/api/games/1/about").json(), {**saved, "localization": languages})
        self.assertEqual(self.initial()["official_localization"], languages)

    def test_store_dlc_excludes_language_packs_and_returns_optional_edition_contents(self):
        base_id = self.initial()["content_id"]
        expansion = "JP0101-PPSA35399_00-EXPANSION0000001"
        language = "JP0101-PPSA35399_00-LANGUAGE00000001"
        edition = "JP0101-PPSA35399_00-PREMIUM000000001"
        foreign = "UP0101-CUSA12345_00-EXPANSION0000001"
        concept = "Concept:10018186"
        addon_items = {f"Product:{content_id}": {"id": content_id, "name": name, "platforms": [platform]}
                       for content_id, name, platform in ((expansion, "Story expansion", "PS5"),
                                                          (language, "Spanish Language Pack", "PS5"),
                                                          (foreign, "Other platform", "PS4"))}
        query = f'addOnProductsByProductIdRetrieve({{"pageArgs":{{"size":48}},"productId":"{base_id}"}})'
        addons = {**addon_items, "ROOT_QUERY": {query: {"addOnProducts": [{"__ref": ref} for ref in addon_items]}}}
        editions = {
            f"Product:{base_id}": {"id": base_id, "name": "Base title", "platforms": ["PS5"],
                                  "concept": {"__ref": concept}, "edition": {"type": "STANDARD", "features": ["Base title"]}},
            concept: {"name": "Base title", "products": [{"__ref": f"Product:{edition}"}]},
            f"Product:{edition}": {"id": edition, "platforms": ["PS5"],
                                  "edition": {"name": "Midnight Edition", "features": ["Base title", "Digital Gallery"]}},
        }

        def page(content_id, **slots):
            batarangs = {name: {"text": f"<script>{json.dumps({'cache': cache})}</script>"} for name, cache in slots.items()}
            props = {"productId": content_id, "locale": "ru-ua", "batarangs": batarangs}
            payload = json.dumps({"props": {"pageProps": props}}).replace("<", r"\u003c")
            return f'<script id="__NEXT_DATA__">{payload}</script>'.encode()

        full_description = ("Описание дополнения. " * 64) + "Последняя строка."
        description = {"id": expansion, "descriptions": [{"type": "LONG", "value": full_description}]}
        responses = {base_id: page(base_id, **{"add-ons": addons, "upsells": editions}),
                     expansion: page(expansion, info={f"Product:{expansion}": description})}
        transport = httpx.MockTransport(
            lambda request: httpx.Response(200, content=responses[request.url.path.split("/")[-1]])
        )
        clients = [httpx.Client(transport=transport), httpx.Client(transport=transport)]
        with patch("backend.main.httpx.Client", side_effect=clients):
            candidates = self.client.get("/api/games/1/store-dlc")
            self.assertEqual(candidates.status_code, 200, candidates.text)
            items = candidates.json()
            self.assertEqual([(row["kind"], row["name"]) for row in items],
                             [("dlc", "Story expansion"), ("edition", "Midnight Edition")])
            self.assertEqual(items[1]["description"], "• Digital Gallery")
            self.assertIsNone(items[1]["content_id"])
            details = self.client.get(f"/api/store-dlc/{expansion}?locale=ru-ua")
            self.assertEqual(details.json(), {"description": full_description})
        game = self.initial()
        self.assertEqual(len(game["dlc"]), 2)
        updated = game_body(game, dlc=[*game["dlc"], {"name": items[0]["name"], "content_id": expansion,
                                                   "description": full_description}])
        response = self.client.put("/api/games/1", json=updated)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.initial()["dlc"][-1]["description"], full_description)
        self.assertEqual(self.initial()["dlc"][-1]["status"], "included")

    def test_shared_store_dlc_links_to_local_ps4_package(self):
        package_id = "UP2045-CUSA27069_00-NSTW000000000000"
        base_id = "UP2045-PPSA03332_00-6824837102800807"
        store_id = "UP2045-PPSA03332_00-NSTWDLC010000000"
        local_id = "UP2045-CUSA27069_00-NSTWDLC010000000"
        exclusive = "UP2045-PPSA03332_00-EXCLUSIVE0000000"
        with sqlite3.connect(self.data / "library.db") as db:
            db.execute("UPDATE games SET title='Nobody Saves the World',platform='PS4',title_id='CUSA27069'")
            db.execute("UPDATE builds SET content_id=?", (package_id,))
            root = db.execute("INSERT INTO roots (path,state) VALUES ('fixture','online')").lastrowid
            db.execute("""INSERT INTO ps4_extras (root_id,relpath,size_bytes,mtime,title_id,kind,title,content_id)
                          VALUES (?,'Frozen Hearth.pkg',100,0,'CUSA27069','dlc','Frozen Hearth',?)""", (root, local_id))

        def product_page(content_id, slot, cache):
            props = {"productId": content_id, "locale": "en-us", "batarangs": {
                slot: {"text": f"<script>{json.dumps({'cache': cache})}</script>"},
            }}
            payload = json.dumps({"props": {"pageProps": props}}).replace("<", r"\u003c")
            return f'<script id="__NEXT_DATA__">{payload}</script>'

        query = f'addOnProductsByProductIdRetrieve({{"productId":"{base_id}"}})'
        addons = {
            "ROOT_QUERY": {query: {"addOnProducts": [{"__ref": f"Product:{item}"} for item in (store_id, exclusive)]}},
            f"Product:{store_id}": {"id": store_id, "name": "Frozen Hearth", "platforms": ["PS4", "PS5"]},
            f"Product:{exclusive}": {"id": exclusive, "name": "PS5 only", "platforms": ["PS5"]},
        }
        pages = {
            base_id: product_page(base_id, "add-ons", addons),
            store_id: product_page(store_id, "info", {f"Product:{store_id}": {
                "id": store_id, "descriptions": [{"type": "LONG", "value": "Frozen Hearth description"}],
            }}),
        }

        def respond(request):
            product = request.url.path.rsplit("/", 1)[-1]
            if product == package_id:
                return httpx.Response(302, headers={"Location": f"/en-us/product/{package_id}"})
            if product in pages and request.url.path.startswith("/en-us/"):
                return httpx.Response(200, text=pages[product])
            return httpx.Response(404)

        client = httpx.Client
        transport = httpx.MockTransport(respond)
        with patch("backend.main.httpx.Client", side_effect=lambda **kwargs: client(transport=transport, **kwargs)):
            result = self.client.get("/api/games/1/store-dlc")
            self.assertEqual(result.status_code, 200, result.text)
            items = result.json()
            self.assertEqual([(item["id"], item["content_id"]) for item in items], [(store_id, local_id)])
            details = self.client.get(f"/api/store-dlc/{items[0]['id']}?locale=en-us")
            self.assertEqual(details.json(), {"description": "Frozen Hearth description"})
        self.assertEqual(self.initial()["local_packages"][0]["content_id"], local_id)
        self.assertEqual(self.initial()["content_id"], package_id)

    def test_library_preferences_survive_restart_and_settings_edits(self):
        initial = self.client.get("/api/settings").json()
        self.assertFalse(initial["hide_recent"])
        self.assertEqual(initial["library_title"], "Моя библиотека")
        self.assertTrue(self.client.patch("/api/settings/library", json={"hide_recent": True}).json()["hide_recent"])
        saved = self.client.patch("/api/settings/library", json={"library_title": "  Моя коллекция PS5  "}).json()
        self.assertTrue(saved["hide_recent"])
        self.assertEqual(saved["library_title"], "Моя коллекция PS5")
        self.assertTrue(self.client.put("/api/settings", json={"cli_path": "fpkg-cli"}).json()["hide_recent"])
        with TestClient(create_app(self.data), base_url="http://localhost") as reopened:
            settings = reopened.get("/api/settings").json()
            self.assertTrue(settings["hide_recent"])
            self.assertEqual(settings["library_title"], "Моя коллекция PS5")
        saved = self.client.patch("/api/settings/library", json={"hide_recent": False}).json()
        self.assertFalse(saved["hide_recent"])
        self.assertEqual(saved["library_title"], "Моя коллекция PS5")
        reset = self.client.patch("/api/settings/library", json={"library_title": " "}).json()
        self.assertEqual(reset["library_title"], "Моя библиотека")
        self.assertEqual(self.client.patch("/api/settings/library", json={"library_title": "a" * 81}).status_code, 422)

    def test_store_dlc_description_prefers_russian_and_falls_back_to_listing_region(self):
        content_id = "EP0001-PPSA01506_00-DLCEXPANSION0003"
        russian_path = f"/ru-ua/product/{content_id}"
        english_path = f"/en-gb/product/{content_id}"
        paths = []

        def page(locale, description):
            info = {"id": content_id, "descriptions": [{"type": "LONG", "value": description}]}
            cache = json.dumps({"cache": {f"Product:{content_id}": info}})
            props = {"productId": content_id, "locale": locale, "batarangs": {"info": {"text": f"<script>{cache}</script>"}}}
            payload = json.dumps({"props": {"pageProps": props}}).replace("<", r"\u003c")
            return f'<script id="__NEXT_DATA__">{payload}</script>'.encode()

        pages = {russian_path: page("ru-ua", "Описание на русском"),
                 english_path: page("en-gb", "English description")}

        def respond(request):
            path = request.url.path
            paths.append(path)
            return httpx.Response(200, content=pages[path]) if path in pages else httpx.Response(404)

        transport = httpx.MockTransport(respond)
        clients = [httpx.Client(transport=transport), httpx.Client(transport=transport)]
        with patch("backend.main.httpx.Client", side_effect=clients):
            url = f"/api/store-dlc/{content_id}?locale=en-gb"
            self.assertEqual(self.client.get(url).json(), {"description": "Описание на русском"})
            del pages[russian_path]
            self.assertEqual(self.client.get(url).json(), {"description": "English description"})
        self.assertEqual(paths, [russian_path, russian_path, english_path])

    def test_store_dlc_merges_same_concept_regional_lists(self):
        base = "EP4321-PPSA12345_00-BASE000000000001"
        related = "EP4321-PPSA12346_00-BASE000000000001"
        concept = "Concept:12345"
        existing = "EP4321-PPSA12346_00-EXPANSION0000001"
        additional = "EP4321-PPSA12346_00-EXPANSION0000002"
        other_publisher = "EP9876-PPSA12346_00-EXPANSION0000002"

        def page(locale, ids, **slots):
            batarangs = {slot: {"text": f"<script>{json.dumps({'cache': cache})}</script>"} for slot, cache in slots.items()}
            props = {"locale": locale, **ids, "batarangs": batarangs}
            payload = json.dumps({"props": {"pageProps": props}}).replace("<", r"\u003c")
            return f'<script id="__NEXT_DATA__">{payload}</script>'.encode()

        def product_page(content_id, locale, names, concept_ref=concept):
            items = {f"Product:{key}": {"id": key, "name": value, "platforms": ["PS5"]} for key, value in names.items()}
            query = f'addOnProductsByProductIdRetrieve({{"productId":"{content_id}"}})'
            addons = {**items, "ROOT_QUERY": {query: {"addOnProducts": [{"__ref": key} for key in items]}}}
            title = {f"Product:{content_id}": {"id": content_id, "concept": {"__ref": concept_ref}}}
            return page(locale, {"productId": content_id}, **{"add-ons": addons, "game-title": title})

        main_path = f"/ru-ua/product/{base}"
        regional_path = f"/en-gb/product/{related}"
        pages = {
            main_path: product_page(base, "ru-ua", {existing: "Первое DLC"}),
            "/en-gb/concept/12345": page("en-gb", {"conceptId": "12345"},
                                        info={concept: {"defaultProduct": {"__ref": f"Product:{related}"}}}),
            regional_path: product_page(related, "en-gb", {
                additional: "Second expansion", existing: "First expansion", other_publisher: "Unrelated",
            }),
        }
        transport = httpx.MockTransport(lambda req: httpx.Response(
            200, content=pages[req.url.path]) if req.url.path in pages else httpx.Response(404))
        with httpx.Client(transport=transport) as client:
            first = artwork.playstation_dlc(client, base)
            self.assertEqual([(item["id"], item["name"], item["locale"]) for item in first],
                             [(existing, "Первое DLC", "ru-ua"), (additional, "Second expansion", "en-gb")])
            pages[regional_path] = product_page(related, "en-gb", {additional: "Wrong game"}, "Concept:90000")
            self.assertEqual([item["id"] for item in artwork.playstation_dlc(client, base)], [existing])

    def test_custom_localization_groups_survive_unrelated_edits_and_backup(self):
        groups = [{"source": "Команда перевода", "interface": None, "subtitles": "Русский", "audio": None},
                  {"source": None, "interface": None, "subtitles": None, "audio": "Русский, Украинский"}]
        initial = self.initial()
        updated = self.client.put("/api/games/1", json=game_body(initial, custom_localizations=[*groups, {}]))
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(updated.json()["custom_localizations"], groups)
        unrelated_edit = game_body(initial, notes="Правка примечаний")
        unrelated_edit.pop("custom_localizations")
        saved = self.client.put("/api/games/1", json=unrelated_edit)
        self.assertEqual(saved.json()["custom_localizations"], groups)
        backup = self.client.post("/api/backups").json()["name"]
        cleared = self.client.put("/api/games/1", json=game_body(initial, custom_localizations=[]))
        self.assertEqual(cleared.json()["custom_localizations"], [])
        self.assertEqual(self.client.post("/api/backups/restore", json={"name": backup}).status_code, 200)
        self.assertEqual(self.initial()["custom_localizations"], groups)
        self.assertEqual(self.client.delete("/api/games/1").status_code, 200)
        with sqlite3.connect(self.data / "library.db") as db:
            self.assertEqual(db.execute("SELECT count(*) FROM custom_localizations").fetchone()[0], 0)

    def test_version_one_database_and_backup_migrate(self):
        older = self.root / "old-data"
        older.mkdir()
        file = older / "library.db"
        with sqlite3.connect(self.data / "library.db") as current, sqlite3.connect(file) as legacy:
            current.backup(legacy)
            restore_pre_v7_schema(legacy)
            legacy.execute("DROP TABLE patch_dates")
            legacy.execute("DROP TABLE ps4_extras")
            legacy.execute("DROP TABLE custom_localizations")
            legacy.execute("DROP TABLE store_about")
            legacy.execute("PRAGMA user_version = 1")
            legacy.execute("UPDATE games SET notes='Проверка старой библиотеки' WHERE id=1")
        name = "prospero-20261125-120000-000000.zip"
        with ZipFile(self.data / "backups" / name, "w") as archive:
            archive.write(file, "library.db")
        with TestClient(create_app(older), base_url="http://localhost") as old_app:
            self.assertEqual(old_app.get("/api/games/1").json()["notes"], "Проверка старой библиотеки")
        result = self.client.post("/api/backups/restore", json={"name": name})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(self.initial()["notes"], "Проверка старой библиотеки")
        for path in (file, self.data / "library.db"):
            with sqlite3.connect(path) as db:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], database.SCHEMA_VERSION)
                self.assertEqual(db.execute("SELECT count(*) FROM store_about").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM custom_localizations").fetchone()[0], 0)

    def test_version_two_database_migrates_without_losing_the_store_cache(self):
        content_id = self.initial()["content_id"]
        cached = {"language": "ru", "description": "Описание в старой базе"}
        with sqlite3.connect(self.data / "library.db") as db:
            restore_pre_v7_schema(db)
            db.execute("DROP TABLE patch_dates")
            db.execute("DROP TABLE ps4_extras")
            db.execute("DROP TABLE custom_localizations")
            db.execute("PRAGMA user_version = 2")
            db.execute("INSERT INTO store_about VALUES (?,?,?)", (content_id, "ru", json.dumps(cached)))
        with TestClient(create_app(self.data), base_url="http://localhost") as reopened:
            self.assertEqual(reopened.get("/api/games/1").json()["custom_localizations"], [])
        with sqlite3.connect(self.data / "library.db") as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], database.SCHEMA_VERSION)
            self.assertEqual(json.loads(db.execute("SELECT details FROM store_about").fetchone()[0]), cached)

    def test_version_three_backup_restores_and_migrates(self):
        legacy = self.root / "previous.db"
        with sqlite3.connect(self.data / "library.db") as current, sqlite3.connect(legacy) as old:
            current.backup(old)
            restore_pre_v7_schema(old)
            old.execute("DROP TABLE patch_dates")
            old.execute("DROP TABLE ps4_extras")
            old.execute("PRAGMA user_version=3")
        name = "prospero-20261125-130000-000000.zip"
        with ZipFile(self.data / "backups" / name, "w") as archive:
            archive.write(legacy, "library.db")
        restored = self.client.post("/api/backups/restore", json={"name": name})
        self.assertEqual(restored.status_code, 200, restored.text)
        self.assertEqual(self.initial()["local_packages"], [])

    def test_dlc_statuses_migrate_on_startup_and_backup_restore(self):
        file = self.data / "library.db"
        rows = [
            (1, "Настроенное", "Описание", "configured", "CONFIGURED-ID"),
            (1, "Проверенное", None, "verified", "VERIFIED-ID"),
            (1, "Сомнительное", None, "unknown", "UNKNOWN-ID"),
            (1, "Исключённое", None, "absent", "ABSENT-ID"),
        ]
        with sqlite3.connect(file) as old:
            restore_pre_v7_schema(old)
            old.execute("DROP TABLE patch_dates")
            old.execute("DELETE FROM dlc")
            old.executemany("INSERT INTO dlc (game_id,name,description,status,content_id) VALUES (?,?,?,?,?)", rows)
            old.execute("PRAGMA user_version=4")
        expected = [
            dict(name=name, description=description, status=status, content_id=content_id)
            for (_, name, description, _, content_id), status in zip(rows, ("included", "included", "unknown", "not_added"))
        ]
        with TestClient(create_app(self.data), base_url="http://localhost") as reopened:
            game = reopened.get("/api/games/1").json()
            self.assertEqual(game["dlc"], expected)
            updated = reopened.put("/api/games/1", json=game_body(game, notes="Изменение карточки"))
            self.assertEqual(updated.status_code, 200, updated.text)
            self.assertEqual(updated.json()["dlc"], expected)
        prior = self.data / "backups" / "library-before-v5.db"
        self.assertTrue(prior.is_file())
        with sqlite3.connect(prior) as snapshot:
            self.assertEqual(snapshot.execute("PRAGMA user_version").fetchone()[0], 4)
            self.assertEqual(snapshot.execute("SELECT status FROM dlc ORDER BY id").fetchall(),
                             [(row[3],) for row in rows])
        name = "prospero-20261125-140000-000000.zip"
        with ZipFile(self.data / "backups" / name, "w") as archive:
            archive.write(prior, "library.db")
        restored = self.client.post("/api/backups/restore", json={"name": name})
        self.assertEqual(restored.status_code, 200, restored.text)
        self.assertEqual(self.initial()["dlc"], expected)
        with sqlite3.connect(file) as upgraded:
            self.assertEqual(upgraded.execute("PRAGMA user_version").fetchone()[0], database.SCHEMA_VERSION)

    def test_playstation_store_art_preserves_bytes_and_backup(self):
        content_id = self.initial()["content_id"]
        image = "https://image.api.playstation.com/vulcan/portrait.jpg"
        media = [
            {"role": "PORTRAIT_BANNER", "type": "IMAGE", "url": image},
            {"role": "MASTER", "type": "IMAGE", "url": "https://other.example/cover.jpg"},
        ]
        fragment = '<script>' + json.dumps({"cache": {f"Product:{content_id}": {"id": content_id, "media": media}}}) + '</script>'
        props = {"productId": content_id, "batarangs": {"media-carousel": {"text": fragment}}}
        payload = json.dumps({"props": {"pageProps": props}}).replace("<", r"\u003c")
        page = f'<script id="__NEXT_DATA__">{payload}</script>'.encode()
        candidates = artwork.playstation_media(artwork.playstation_props(page, content_id), content_id, "Castlevania")
        self.assertEqual([item["url"] for item in candidates], [image])
        self.assertEqual(artwork.playstation_props(page, "UP0000-PPSA99999_00-FAKEPRODUCT00000"), {})
        original = io.BytesIO()
        Image.new("RGB", (150, 150), "orange").save(original, "JPEG")
        content = original.getvalue()
        with patch.object(artwork.Artwork, "search", return_value=(candidates, [])), patch.object(
            artwork.Artwork, "download", return_value=content
        ):
            found = self.client.post("/api/games/1/artwork/search").json()
            art = self.client.post("/api/games/1/artwork/select", json={"token": found["items"][0]["token"]})
        self.assertEqual(art.status_code, 200, art.text)
        cover = self.client.get(art.json()["cover"])
        self.assertEqual(cover.headers["content-type"], "image/jpeg")
        self.assertEqual(cover.content, content)
        backup = self.client.post("/api/backups").json()["name"]
        self.assertEqual(self.client.post("/api/backups/restore", json={"name": backup}).status_code, 200)
        self.assertEqual(self.client.get(self.initial()["cover"]).content, content)

    def test_steamgriddb_key_survives_upgrade_and_stays_private(self):
        path = "/api/settings/artwork"
        keys = self.data / "artwork-keys.json"
        keys.write_text(json.dumps({
            "STEAMGRIDDB_API_KEY": "test-art-grid", "IGDB_CLIENT_SECRET": "old-secret",
        }), encoding="utf-8")
        settings = self.client.get("/api/settings")
        self.assertEqual(settings.json()["providers"], {"PlayStation Store": True, "SteamGridDB": True})
        self.assertNotIn("test-art-grid", settings.text)
        self.assertNotIn("old-secret", settings.text)
        rejected = self.client.patch(path, json={"STEAMGRIDDB_API_KEY": "invalid secret"})
        self.assertEqual(rejected.status_code, 422)
        self.assertNotIn("invalid secret", rejected.text)

        def respond(request):
            self.assertEqual(request.url.host, "www.steamgriddb.com")
            self.assertEqual(request.headers["Authorization"], "Bearer test-art-grid")
            return httpx.Response(200, json={"data": []})

        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            self.assertEqual(artwork.Artwork(self.data).steamgrid(client, "Cuphead"), ([], []))
        saved = self.client.patch(path, json={"STEAMGRIDDB_API_KEY": "new-art-grid"})
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertNotIn("new-art-grid", saved.text)
        self.assertEqual(json.loads(keys.read_text(encoding="utf-8")), {"STEAMGRIDDB_API_KEY": "new-art-grid"})
        backup = self.client.post("/api/backups").json()["name"]
        with ZipFile(self.data / "backups" / backup) as archive:
            self.assertNotIn("artwork-keys.json", archive.namelist())

    def test_steamgriddb_covers_and_heroes_can_be_previewed_and_saved(self):
        game = self.client.post("/api/games", json={"title": "Cuphead", "platform": "PS4",
                                                     "title_id": "CUSA20469"}).json()
        endpoint = f"/api/games/{game['id']}/artwork"
        self.client.patch("/api/settings/artwork", json={"STEAMGRIDDB_API_KEY": "fixture-key"})
        cover = "https://cdn2.steamgriddb.com/grid/cuphead.png"
        hero = "https://cdn.steamgriddb.com/hero/cuphead.png"
        images = {}
        for url, dimensions in ((cover, (120, 180)), (hero, (384, 124))):
            image = io.BytesIO()
            Image.new("RGB", dimensions, "yellow").save(image, "PNG")
            images[url] = image.getvalue()
        responses = {
            "/api/v2/search/autocomplete/Cuphead": {"data": [{"id": 15, "name": "Cuphead"}]},
            "/api/v2/grids/game/15": {"data": [
                {"id": 41, "url": "https://other.example/cover.png"}, {"id": 42, "url": cover}
            ]},
            "/api/v2/heroes/game/15": {"data": [{"id": 43, "url": hero}]},
        }
        hero_status = 200

        def respond(request):
            if str(request.url) in images:
                self.assertNotIn("authorization", request.headers)
                return httpx.Response(200, content=images[str(request.url)])
            self.assertEqual(request.headers["Authorization"], "Bearer fixture-key")
            if request.url.path == "/api/v2/heroes/game/15":
                self.assertNotIn("dimensions", request.url.params)
                if hero_status != 200:
                    return httpx.Response(hero_status)
            return httpx.Response(200, json=responses[request.url.path])

        client = httpx.Client
        transport = httpx.MockTransport(respond)
        with patch("backend.artwork.httpx.Client", side_effect=lambda **kwargs: client(transport=transport, **kwargs)):
            found = self.client.post(endpoint + "/search")
            self.assertEqual(found.status_code, 200, found.text)
            self.assertIn("https://cdn2.steamgriddb.com ", found.headers["content-security-policy"])
            items = found.json()["items"]
            self.assertEqual([(item["kind"], item["url"]) for item in items], [("cover", cover), ("background", hero)])
            for kind, asset in zip(("cover", "background"), items):
                saved = self.client.post(endpoint + "/select", json={"token": asset["token"]})
                self.assertEqual(saved.status_code, 200, saved.text)
                self.assertEqual(saved.json()[kind + "_source"], "SteamGridDB · " + asset["id"])
                self.assertEqual(self.client.get(saved.json()[kind]).status_code, 200)
            hero_status = 503
            partial = self.client.post(endpoint + "/search").json()
            self.assertEqual([item["url"] for item in partial["items"]], [cover])
            self.assertTrue(any("HTTP 503" in issue for issue in partial["issues"]))
            hero_status = 404
            missing = self.client.post(endpoint + "/search").json()
            self.assertEqual([item["url"] for item in missing["items"]], [cover])
            self.assertEqual(missing["issues"], [])

        denied = client(transport=httpx.MockTransport(lambda req: httpx.Response(401)))
        with patch("backend.artwork.httpx.Client", return_value=denied):
            found = self.client.post(endpoint + "/search").json()
        self.assertIn("SteamGridDB отклонил ключ (HTTP 401)", found["issues"])

    def test_store_art_uses_regional_page_for_the_same_product(self):
        content_id = "EP9000-CUSA03173_00-BLOODBORNE0000EU"
        url = "https://image.api.playstation.com/vulcan/bloodborne.jpg"
        media = [{"role": "PORTRAIT_BANNER", "type": "IMAGE", "url": url}]
        requests = []

        def store(request):
            requests.append(request.url.path)
            if request.url.path.startswith("/ru-ua/"):
                return httpx.Response(302, headers={"Location": "/ru-ua/pages/latest"})
            product = {"id": content_id, "media": media}
            cache = json.dumps({"cache": {f"Product:{content_id}": product}})
            props = {"productId": content_id, "batarangs": {"media-carousel": {"text": f"<script>{cache}</script>"}}}
            payload = json.dumps({"props": {"pageProps": props}}).replace("<", r"\u003c")
            return httpx.Response(200, text=f'<script id="__NEXT_DATA__">{payload}</script>')

        with httpx.Client(transport=httpx.MockTransport(store)) as client:
            candidates = artwork.Artwork().playstation(client, "Bloodborne", content_id)
        self.assertEqual([item["url"] for item in candidates], [url])
        self.assertEqual(requests, [f"/ru-ua/product/{content_id}", f"/en-gb/product/{content_id}"])

    def test_store_finds_standard_edition_when_pkg_content_id_has_no_page(self):
        package_id = "EP0082-PPSA08668_00-EUROPE0000000000"
        store_id = "EP0082-PPSA08668_00-0783148264580163"
        demo_id = "EP0082-PPSA08668_00-0886721485938168"
        similar_id = "EP0082-PPSA01903_00-0000000000000000"
        wrong_region_id = "UP0082-PPSA08668_00-0000000000000000"
        with sqlite3.connect(self.data / "library.db") as db:
            db.execute("UPDATE games SET title='FINAL FANTASY VII REBIRTH',title_id='PPSA08668',cover=NULL,background=NULL")
            db.execute("UPDATE builds SET content_id=?", (package_id,))

        links = f"""
            <a href="{artwork.playstation_url(similar_id)}">Standard Edition</a>
            <a href="{artwork.playstation_url(wrong_region_id)}">Standard Edition</a>
            <a href="{artwork.playstation_url(demo_id, 'en-gb')}">FINAL FANTASY VII REBIRTH DEMO</a>
            <a href="{artwork.playstation_url(store_id, 'en-gb')}"><span>FINAL FANTASY VII REBIRTH PS4™ &amp; PS5™</span></a>
        """
        cover = "https://image.api.playstation.com/vulcan/rebirth-cover.jpg"
        background = "https://image.api.playstation.com/vulcan/rebirth-background.jpg"
        image = io.BytesIO()
        Image.new("RGB", (240, 360), "blue").save(image, "JPEG")

        def slot(**fields):
            data = json.dumps({"cache": {f"Product:{store_id}": {"id": store_id, **fields}}})
            return {"text": f"<script>{data}</script>"}

        props = {"productId": store_id, "locale": "ru-ua", "batarangs": {
            "media-carousel": slot(media=[{"role": "SCREENSHOT", "type": "IMAGE", "url": background}]),
            "background-image": slot(media=[{"role": "GAMEHUB_COVER_ART", "type": "IMAGE", "url": background}]),
            "upsells": slot(media=[{"role": "MASTER", "type": "IMAGE", "url": cover}]),
            "info": slot(publisherName="Square Enix LTD", screenLanguages=["en", "ja"],
                         descriptions=[{"type": "LONG", "value": "Описание игры на русском языке."}]),
        }}
        page = json.dumps({"props": {"pageProps": props}}).replace("<", r"\u003c")
        marketing = "https://www.playstation.com/en-gb/games/final-fantasy-vii-rebirth/"
        verified = artwork.playstation_url(store_id, "ru-ua")
        requests = []

        def respond(request):
            url = str(request.url)
            requests.append(url)
            if request.url.path.endswith(package_id):
                return httpx.Response(302, headers={"Location": f"/en-us/product/{package_id}"})
            if url == marketing:
                return httpx.Response(200, text=links)
            if url == verified:
                return httpx.Response(200, text=f'<script id="__NEXT_DATA__">{page}</script>')
            if url == cover:
                return httpx.Response(200, content=image.getvalue())
            raise AssertionError(f"Unexpected Store request: {url}")

        client = httpx.Client
        providers = {"PlayStation Store": True, "SteamGridDB": False}
        with patch.object(artwork.Artwork, "providers", return_value=providers), patch.object(
            artwork.httpx, "Client", side_effect=lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs)
        ):
            found = self.client.post("/api/games/1/artwork/search").json()
            self.assertEqual(found["issues"], [])
            self.assertEqual([item["url"] for item in found["items"]], [cover, background])
            chosen = self.client.post("/api/games/1/artwork/select", json={"token": found["items"][0]["token"]})
            self.assertEqual(chosen.status_code, 200, chosen.text)
            self.assertEqual(self.client.get(chosen.json()["cover"]).content, image.getvalue())
            self.assertEqual(self.client.get("/api/games/1/about").json()["url"], verified)

        self.assertEqual(self.initial()["content_id"], package_id)
        self.assertEqual(requests, [*(artwork.playstation_url(package_id, locale)
                                      for locale in ("ru-ua", "en-gb", "en-us")),
                                    marketing, verified, cover, verified])

    def test_known_store_products_recover_existing_cards_without_changing_package_identity(self):
        cases = [
            ("Nobody Saves the World", "PS4", "CUSA27069", "UP2045-CUSA27069_00-NSTW000000000000",
             "UP2045-PPSA03332_00-6824837102800807", {"screen": ["ru"], "audio": None}, 302),
            ("It Takes Two", "PS5", "PPSA02342", "UP0006-PPSA02342_00-NUTSNA0000000000",
             "UP0006-PPSA02342_00-ITTAKESTWORETAIL", {"screen": ["en"], "audio": ["en"]}, 302),
            ("TUNIC", "PS5", "PPSA03055", "EP0403-PPSA03055_00-0000000000000000",
             "EP0403-PPSA03055_00-8262565741901804", {"screen": ["en"], "audio": ["en"]}, 302),
        ]
        cover = "https://image.api.playstation.com/vulcan/recovered-cover.jpg"
        for title, platform, title_id, package_id, store_id, languages, status in cases:
            with self.subTest(title=title):
                known = package_id in artwork.STORE_PRODUCT_ALIASES
                locale = artwork.playstation_locales(package_id)[1]
                marketing = f"https://www.playstation.com/{locale}/games/{title.lower().replace(' ', '-')}/"
                offer = html.escape(json.dumps({
                    "productId": store_id, "name": title,
                    "productType": "GAME_BUNDLE" if title == "It Takes Two" else "FULL_GAME",
                }), quote=True)
                if title in ("It Takes Two", "TUNIC"):
                    self.assertFalse(known)
                with sqlite3.connect(self.data / "library.db") as db:
                    db.execute("UPDATE games SET title=?,platform=?,title_id=?,cover=NULL,background=NULL",
                               (title, platform, title_id))
                    db.execute("UPDATE builds SET content_id=?", (package_id,))
                    db.execute("INSERT INTO store_about VALUES (?, 'ru', ?)", (package_id, json.dumps({
                        "description": None, "language": "ru", "localization": {},
                    })))
                product = {
                    "id": store_id, "screenLanguagesByPlatform": [
                        {"platform": "PS4", "screenLanguages": ["ru"]},
                        {"platform": "PS5", "screenLanguages": ["en"]},
                    ], "spokenLanguages": ["en"],
                    "descriptions": [{"type": "LONG", "value": "Store description"}],
                    "media": [{"role": "MASTER", "type": "IMAGE", "url": cover}],
                }
                fragment = {"text": "<script>" + json.dumps({"cache": {f"Product:{store_id}": product}}) + "</script>"}
                props = {"productId": store_id, "locale": "en-us",
                         "batarangs": {"info": fragment, "upsells": fragment}}
                page = json.dumps({"props": {"pageProps": props}}).replace("<", r"\u003c")
                requests = []

                def respond(request):
                    requests.append(str(request.url))
                    if str(request.url) == marketing:
                        return httpx.Response(200, text=f'<body data-product-info="{offer}"></body>')
                    if request.url.path.endswith(package_id):
                        if request.url.path.startswith("/ru-ua/"):
                            raise httpx.ReadTimeout("Temporary Store timeout", request=request)
                        return httpx.Response(status, headers={"Location": f"/en-us/product/{package_id}"})
                    if str(request.url) == artwork.playstation_url(store_id):
                        return httpx.Response(200, text=f'<script id="__NEXT_DATA__">{page}</script>')
                    if request.url.path.endswith(store_id):
                        return httpx.Response(404)
                    raise AssertionError(f"Unexpected Store request: {request.url}")

                client = httpx.Client
                providers = {"PlayStation Store": True, "SteamGridDB": False}
                with patch.object(artwork.Artwork, "providers", return_value=providers), patch.object(
                    artwork.httpx, "Client",
                    side_effect=lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs),
                ):
                    response = self.client.get("/api/games/1/about")
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(response.json()["description"], "Store description")
                    self.assertEqual(response.json()["localization"], languages)
                    self.assertEqual(requests, [
                        *(artwork.playstation_url(package_id, region) for region in artwork.playstation_locales(package_id)),
                        *([] if known else [marketing]),
                        *(artwork.playstation_url(store_id, region) for region in artwork.playstation_locales(store_id)),
                    ])
                    requests.clear()
                    self.assertEqual(self.client.get("/api/games/1/about").json(), response.json())
                    self.assertEqual(requests, [])
                    found = self.client.post("/api/games/1/artwork/search").json()
                    self.assertEqual(found["issues"], [])
                    self.assertEqual([item["url"] for item in found["items"]], [cover])
                    self.assertEqual(requests, [artwork.playstation_url(store_id, locale)
                                                for locale in artwork.playstation_locales(store_id)])
                game = self.initial()
                self.assertEqual((game["platform"], game["title_id"], game["content_id"]), (platform, title_id, package_id))

    def test_store_choice_is_shared_and_never_updates_the_local_package_identity(self):
        package = "EP0403-PPSA03055_00-0000000000000000"
        product = "EP0403-PPSA03055_00-8262565741901804"
        second = "EP0403-PPSA03055_00-8262565741901805"
        demo = "EP0403-PPSA03055_00-8262565741901806"
        friends_pass = "EP0403-PPSA03055_00-8262565741901807"
        other_platform = "EP0403-CUSA00277_00-8262565741901808"
        marketing = "https://www.playstation.com/en-gb/games/tunic/"
        concept_url = "https://store.playstation.com/en-gb/concept/10002475"
        cover = "https://image.api.playstation.com/vulcan/tunic-cover.jpg"
        with sqlite3.connect(self.data / "library.db") as db:
            db.execute("UPDATE games SET title='TUNIC', title_id='PPSA03055' WHERE id=1")
            db.execute("UPDATE builds SET content_id=? WHERE game_id=1", (package,))

        def page(locale, fields, cache):
            fragment = {"text": "<script>" + json.dumps({"cache": cache}) + "</script>"}
            props = {"locale": locale, **fields, "batarangs": {name: fragment for name in ("game-title", "upsells", "info")}}
            payload = json.dumps({"props": {"pageProps": props}}, ensure_ascii=False).replace("<", r"\u003c")
            return f'<script id="__NEXT_DATA__">{payload}</script>'

        requests = []
        default = None
        second_available = False
        active = [
            {"productId": product, "productType": "FULL_GAME", "name": "TUNIC"},
            {"productId": second, "productType": "GAME_BUNDLE", "name": "TUNIC"},
            {"productId": demo, "productType": "DEMO", "name": "TUNIC Demo"},
            {"productId": friends_pass, "productType": "FULL_GAME", "name": "TUNIC - Friend's Pass PS5™"},
        ]

        def respond(request):
            url = str(request.url)
            requests.append(url)
            if url == marketing:
                offer = html.escape(json.dumps({"conceptId": "10002475", "skus": active}), quote=True)
                return httpx.Response(200, text=f'<body data-product-info="{offer}">')
            if url == concept_url:
                root = {"defaultProduct": {"__ref": "Product:" + default}} if default else {}
                return httpx.Response(200, text=page("en-gb", {"conceptId": "10002475"}, {"Concept:10002475": root}))
            if request.url.path.endswith(package):
                return httpx.Response(302, headers={"Location": "/en-gb/error"})
            available = [product, other_platform] + ([second] if second_available else [])
            if url in [artwork.playstation_url(edition, "ru-ua") for edition in available]:
                selected = url.rsplit("/", 1)[-1]
                detail = {"id": selected, "storeDisplayClassification": "FULL_GAME",
                          "descriptions": [{"type": "LONG", "value": "Описание игры на русском языке."}],
                          "media": [{"role": "MASTER", "type": "IMAGE", "url": cover}]}
                return httpx.Response(200, text=page("ru-ua", {"productId": selected}, {"Product:" + selected: detail}))
            if request.url.path.endswith((product, second)):
                return httpx.Response(404)
            raise AssertionError(f"Unexpected Store request: {url}")

        client = httpx.Client
        providers = {"PlayStation Store": True, "SteamGridDB": False}
        with patch.object(artwork.Artwork, "providers", return_value=providers), patch.object(
            artwork.httpx, "Client", side_effect=lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs),
        ):
            about = "/api/games/1/about"
            choose = "/api/games/1/store-product"
            self.assertEqual([row["id"] for row in self.client.get(about).json()["match_options"]], [product, second])
            self.assertEqual(self.client.put(choose, json={"product_id": demo}).status_code, 409)
            default = product
            with client(transport=httpx.MockTransport(respond)) as direct:
                self.assertEqual(artwork.find_store_matches(direct, "TUNIC", package)[0], product)
            default = None
            selected = self.client.put(choose, json={"product_id": product})
            self.assertEqual(selected.status_code, 200, selected.text)
            self.assertEqual(selected.json()["url"], artwork.playstation_url(product, "ru-ua"))
            requests.clear()
            self.assertEqual(self.client.get(about).json(), selected.json())
            self.assertEqual(requests, [])
            self.assertEqual(len(self.client.post("/api/games/1/artwork/search").json()["items"]), 1)
            self.assertEqual(requests, [artwork.playstation_url(product, "ru-ua")])
            requests.clear()
            self.assertEqual(self.client.get("/api/games/1/store-dlc").json(), [])
            self.assertEqual(requests[0], artwork.playstation_url(product, "ru-ua"))
            self.assertEqual(self.initial()["content_id"], package)

            active.append({"productId": package, "productType": "FULL_GAME", "name": "TUNIC Standard Edition"})
            editions = self.client.get(choose).json()
            self.assertEqual(editions["current_product"], product)
            self.assertEqual([row["id"] for row in editions["match_options"]], [product, second, package])
            self.assertEqual(self.client.put(choose, json={"product_id": second}).status_code, 502)
            self.assertEqual(self.client.get(about).json(), selected.json())
            self.assertEqual(self.client.get(choose).json()["current_product"], product)
            second_available = True
            switched = self.client.put(choose, json={"product_id": second})
            self.assertEqual(switched.status_code, 200, switched.text)
            self.assertEqual(self.client.get(about).json()["url"], artwork.playstation_url(second, "ru-ua"))
            self.assertEqual(self.client.get(choose).json()["current_product"], second)
            self.assertEqual(self.initial()["content_id"], package)

            active[:] = [{"productId": other_platform, "productType": "FULL_GAME", "name": "TUNIC"}]
            self.assertEqual(self.client.put(choose, json={"product_id": other_platform}).status_code, 200)
            requests.clear()
            self.assertEqual(self.client.get("/api/games/1/store-dlc").status_code, 409)
            self.assertFalse(any(url.endswith(other_platform) for url in requests))

    def test_fih_game_type_and_package_exclusions(self):
        metadata = scanner.parse_metadata(CASTLEVANIA_INFO, Path("Castlevania.pkg"))
        self.assertEqual((metadata["title_id"], metadata["title"], metadata["version"], metadata["firmware"]),
                         ("PPSA35399", "Castlevania: Belmont's Curse", "01.000.000", "13.40"))
        self.assertEqual(metadata["version_uri"], VERSION_URI)
        patch = CASTLEVANIA_INFO.replace("Game / application (gd)", "Game patch (gp)")
        dlc = CASTLEVANIA_INFO.replace("Application / game (0x20)", "Additional Content (0x00000021)")
        self.assertIsNone(scanner.parse_metadata(patch, Path("Update.pkg")))
        self.assertIsNone(scanner.parse_metadata(dlc, Path("DLC.pkg")))
        with self.assertRaises(scanner.MetadataError):
            scanner.parse_metadata("Package type: FIH Debug\nTitle ID: PPSA35399", Path("Unknown.pkg"))

    def test_imported_castlevania_uses_bundled_publisher_metadata(self):
        self.client.delete("/api/games/1")
        folder = self.root / "Games"
        folder.mkdir()
        file = folder / "Castlevania [PPSA35399].pkg"
        file.write_bytes(b"local parser test fixture")
        os.utime(file, (time.time() - 15,) * 2)
        self.client.post("/api/roots", json={"path": str(folder)})
        with patch.object(scanner, "cli_path", return_value=Path("fpkg-cli")), patch.object(
            scanner, "invoke", side_effect=[(0, CASTLEVANIA_INFO), (1, "No art")]
        ), patch.object(artwork.Artwork, "providers", return_value={"SteamGridDB": False}):
            self.assertEqual(self.wait_job(self.client.post("/api/scan", json={}))["report"]["added"], 1)
        game = self.initial()
        self.assertEqual(game["file_state"], "online")
        self.assertEqual(game["release_date"], "2026-10-15")
        self.assertEqual(game["cover_source"], "PlayStation Store")
        self.assertEqual(game["cover"], "/art/castlevania-cover.jpg")
        self.assertEqual(game["background"], "/art/castlevania-background.jpg")
        self.assertEqual(self.client.get(game["cover"]).status_code, 200)
        self.assertEqual(self.client.get(game["background"]).status_code, 200)
        self.assertIsNone(game["notes"])
        self.assertEqual(game["dlc"], [])
        saved = self.client.put("/api/games/1", json=game_body(game, release_date=None))
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertIsNone(self.initial()["release_date"])

    def test_copy_cli_and_use_local_copy(self):
        installed = self.root / "FPKG Builder"
        installed.mkdir()
        source = installed / scanner.CLI_FILENAME
        source.write_bytes(b"local CLI test fixture")
        (installed / "LibProsperoPkg.dll").write_bytes(b"dependency fixture")
        self.client.put("/api/settings", json={"cli_path": str(source), "ps5_firmware": "13.60"})
        local = self.root / "Prospero Library" / "tools" / "fpkg-cli"
        with patch.object(scanner, "LOCAL_CLI_DIRECTORY", local), patch.object(scanner, "invoke", return_value=(0, "FPKG")) as invoke:
            response = self.client.post("/api/settings/cli/copy")
            self.assertEqual(response.status_code, 200, response.text)
            self.assertTrue(response.json()["cli_local"])
            self.assertEqual(invoke.call_args.args[1], ["--help"])
            self.assertEqual((local / scanner.CLI_FILENAME).read_bytes(), source.read_bytes())
            self.assertEqual((local / "LibProsperoPkg.dll").read_bytes(), b"dependency fixture")
            installed.rename(self.root / "Moved FPKG Builder")
            check = self.client.post("/api/settings/cli")
            self.assertTrue(check.json()["available"])
            self.assertEqual(invoke.call_args.args[0], local / scanner.CLI_FILENAME)

    def test_patch_diagnostics_distinguish_network_and_bad_xml(self):
        def dns_error(_):
            raise httpx.ConnectError("[Errno 11001] getaddrinfo failed")

        def tls_error(_):
            raise httpx.ConnectError("Handshake failed") from ssl.SSLCertVerificationError(1, "untrusted issuer")

        for transport, expected in (
            (dns_error, "DNS не смог разрешить адрес Sony CDN"),
            (tls_error, "Не удалось проверить TLS-сертификат Sony CDN (untrusted issuer)"),
            (lambda _: httpx.Response(200, content=b"<malformed"), "Некорректный XML манифеста Sony CDN"),
        ):
            with self.subTest(expected=expected):
                with mock_patch_requests(transport):
                    job = self.wait_job(self.client.post("/api/updates?game_id=1"))
                self.assertEqual(job["report"]["errors"], 1)
                self.assertIn(expected, job["report"]["issues"][0])
                self.assertIn(expected, self.client.get("/api/logs").json()["text"])

    def test_manifest_log_includes_underlying_connection_error(self):
        def proxy_error(_):
            raise httpx.ConnectError("Proxy https://demo:secret@proxy.example failed") from OSError(
                10061, "Connection refused"
            )

        with mock_patch_requests(proxy_error):
            self.wait_job(self.client.post("/api/updates?game_id=1"))
        log = self.client.get("/api/logs").json()["text"]
        self.assertIn("GET XML " + VERSION_URI, log)
        self.assertIn("[Errno 10061] Connection refused", log)
        self.assertIn("https://[скрыто]@proxy.example", log)
        self.assertNotIn("demo:secret", log)

    def test_sony_ps5_manifest_trust_is_isolated_and_dlc_versions_are_separate(self):
        cid = "JP0101-PPSA35399_00-ADDON00000000001"
        xml = f"""<title_patch nptitleid="PPSA35399_00">
            <app_tag content_ver="01.004.000" system_ver="337641479"/>
            <ac_tag content_id="{cid}" content_ver="01.007.000" metadata_ver="2">
                <package content_ver="01.099.000" pfs_revision="3" system_ver="337641479"/>
            </ac_tag>
            <ac_tag content_id="JP0101-PPSA12345_00-ADDON00000000001" content_ver="09.000.000"/>
        </title_patch>"""
        manifest_ok = True
        requests = []
        client_factory = httpx.Client

        def make_client(*, verify, **kwargs):
            pinned = isinstance(verify, ssl.SSLContext)
            if pinned:
                self.assertIn(patches.SONY_CA.read_bytes(), verify.get_ca_certs(binary_form=True))
                self.assertEqual(verify.verify_mode, ssl.CERT_REQUIRED)
                self.assertTrue(verify.check_hostname)
                self.assertEqual(verify.minimum_version, ssl.TLSVersion.TLSv1_2)

            def respond(request):
                requests.append(request.url.host)
                self.assertFalse(kwargs["follow_redirects"])
                if pinned:
                    self.assertEqual(request.url.host, patches.PS5_HOST)
                    if manifest_ok:
                        return httpx.Response(200, text=xml)
                    return httpx.Response(404)
                self.assertEqual(request.url.host, patches.PATCH_SITE_HOST)
                return httpx.Response(404)

            return client_factory(transport=httpx.MockTransport(respond), **kwargs)

        with patch.object(patches, "manifest_verifier", return_value=True), patch.object(
            patches.httpx, "Client", side_effect=make_client
        ):
            self.wait_job(self.client.post("/api/updates?game_id=1"))
            self.assertEqual(requests, [patches.PS5_HOST, patches.PATCH_SITE_HOST])
            game = self.initial()
            self.assertEqual(game["patch"]["latest"]["version"], "01.004.000")
            self.assertEqual(game["patch"]["latest"]["source"], patches.SOURCE)
            self.assertNotIn(cid, [item["content_id"] for item in game["dlc"]])
            row, = game["patch"]["dlc_updates"]
            self.assertEqual((row["content_id"], row["version"], row["metadata_ver"], row["pfs_revision"]),
                             (cid, "01.099.000", "2", "3"))
            manifest_ok = False
            self.wait_job(self.client.post("/api/updates?game_id=1"))
            self.assertEqual(self.initial()["patch"]["dlc_updates"], [row])
        backup = self.client.post("/api/backups").json()["name"]
        response = self.client.post("/api/backups/restore", json={"name": backup})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.initial()["patch"]["dlc_updates"], [row])

    def test_sony_ps5_verifier_rejects_a_modified_certificate(self):
        invalid = self.root / "modified.der"
        invalid.write_bytes(patches.SONY_CA.read_bytes() + b"x")
        with patch.object(patches, "SONY_CA", invalid), self.assertRaisesRegex(ValueError, "Отпечаток"):
            patches.sony_ps5_verifier()

    def test_store_retries_enhanced_game_using_the_base_slug_and_exact_id(self):
        package = "UP4162-PPSA25286_00-0206770389642527"
        official = "UP4162-PPSA25286_00-0653729629077452"
        other = "UP4162-PPSA12345_00-0653729629077452"
        requests = []

        def respond(request):
            requests.append(request.url.path)
            if request.url.path.endswith("/crimson-desert-enhanced/"):
                return httpx.Response(404)
            offers = [{"productId": cid, "productType": "FULL_GAME", "name": "Crimson Desert Enhanced"}
                      for cid in (official, other)]
            return httpx.Response(200, text='<body data-product-info="'
                                  + html.escape(json.dumps({"skus": offers}), quote=True) + '">')

        with httpx.Client(transport=httpx.MockTransport(respond), follow_redirects=False) as client:
            product, options = artwork.find_store_matches(client, "Crimson Desert Enhanced", package)
        self.assertEqual(requests, ["/en-us/games/crimson-desert-enhanced/", "/en-us/games/crimson-desert/"])
        self.assertEqual(product, official)
        self.assertEqual([option["id"] for option in options], [official])

    def test_store_uses_matching_premium_edition_without_another_region_or_picker(self):
        package = "EP4497-PPSA04021_00-0000000000GOTY11"
        cover = "https://image.api.playstation.com/vulcan/cover.png"
        product = {
            "id": package, "storeDisplayClassification": "PREMIUM_EDITION",
            "name": "Ведьмак 3: Дикая Охота — Обновлённое издание",
            "descriptions": [{"type": "LONG", "value": "Описание игры на русском языке."}],
            "media": [{"role": "PORTRAIT_BANNER", "type": "IMAGE", "url": cover}],
        }
        cache = json.dumps({"cache": {"Product:" + package: product}})
        slot = {"text": f"<script>{cache}</script>"}
        props = {"productId": package, "locale": "ru-ua", "batarangs": {"game-title": slot, "info": slot}}
        payload = json.dumps({"props": {"pageProps": props}}).replace("<", r"\u003c")

        def respond(request):
            self.assertEqual(str(request.url), artwork.playstation_url(package, "ru-ua"))
            return httpx.Response(200, text=f'<script id="__NEXT_DATA__">{payload}</script>')

        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            details = artwork.playstation_about(client, package)
            items = artwork.Artwork().playstation(client, "The Witcher 3: Wild Hunt — Remastered", package)
        self.assertEqual(details["language"], "ru")
        self.assertEqual(details["description"], product["descriptions"][0]["value"])
        self.assertEqual([item["url"] for item in items], [cover])

    def test_remastered_store_fallback_requires_choice_for_another_title_id(self):
        package = "EP4497-PPSA04021_00-0000000000GOTY11"
        product = "EP4497-PPSA03977_00-00000000000GOTY8"
        title = "The Witcher 3 Wild Hunt Remastered"
        with sqlite3.connect(self.data / "library.db") as db:
            db.execute("UPDATE games SET title=?, title_id='PPSA04021' WHERE id=1", (title,))
            db.execute("UPDATE builds SET content_id=? WHERE game_id=1", (package,))
        requests = []

        def respond(request):
            path = request.url.path
            requests.append(path)
            if path.endswith(package):
                return httpx.Response(302, headers={"Location": "/en-us/product/" + package})
            if path == "/en-gb/games/the-witcher-3-wild-hunt-remastered/":
                return httpx.Response(404)
            if path == "/en-gb/games/the-witcher-3-wild-hunt/":
                return httpx.Response(200, text='<meta name="conceptId" content="204794">')
            if path == "/en-gb/concept/204794":
                record = {"id": product, "storeDisplayClassification": "PREMIUM_EDITION",
                          "name": "The Witcher 3: Wild Hunt — Remastered"}
                cache = {"Product:" + product: record, "Concept:204794": {"defaultProduct": {"__ref": "Product:" + product}}}
                fields = {"conceptId": "204794"}
            elif path == "/ru-ua/product/" + product:
                cache = {"Product:" + product: {"id": product, "storeDisplayClassification": "FULL_GAME",
                         "descriptions": [{"type": "LONG", "value": "Описание игры на русском языке."}],
                         "media": [{"role": "MASTER", "type": "IMAGE", "url": "https://image.api.playstation.com/cover.jpg"}]}}
                fields = {"productId": product, "locale": "ru-ua"}
            else:
                raise AssertionError(path)
            slot = {"text": "<script>" + json.dumps({"cache": cache}) + "</script>"}
            props = {**fields, "batarangs": {"info": slot, "game-title": slot}}
            page = json.dumps({"props": {"pageProps": props}}).replace("<", r"\u003c")
            return httpx.Response(200, text=f'<script id="__NEXT_DATA__">{page}</script>')

        client = httpx.Client
        with patch.object(artwork.httpx, "Client", side_effect=lambda **kw: client(transport=httpx.MockTransport(respond), **kw)):
            about = "/api/games/1/about"
            options = self.client.get(about).json()["match_options"]
            self.assertEqual([option["id"] for option in options], [product])
            self.assertFalse(any(path.endswith(product) for path in requests))
            choice = self.client.put("/api/games/1/store-product", json={"product_id": product})
            self.assertEqual(choice.json()["language"], "ru")
            requests.clear()
            self.assertEqual(self.client.get(about).json(), choice.json())
            self.assertEqual(requests, [])
            items = self.client.post("/api/games/1/artwork/search").json()["items"]
            self.assertEqual(items[0]["url"], "https://image.api.playstation.com/cover.jpg")
            self.assertEqual(self.initial()["content_id"], package)
            self.assertEqual(self.initial()["title_id"], "PPSA04021")

    def test_store_shortens_only_trailing_editions_and_filters_unrelated_offers(self):
        package = "EP0001-PPSA12345_00-0000000000000000"
        product = "EP0001-PPSA23456_00-0000000000000001"
        requests = []

        def respond(request):
            requests.append(request.url.path)
            if request.url.path.endswith("-complete-edition/"):
                data = html.escape(json.dumps({"productId": package, "name": "Remastered Tales", "productType": "FULL_GAME"}))
                return httpx.Response(200, text=f'<body data-product-info="{data}">')
            if request.url.path.endswith("-definitive-edition/"):
                return httpx.Response(410)
            offers = [{"productId": product, "name": "Remastered Tales", "productType": "FULL_GAME"},
                      {"productId": "EP0001-PPSA99999_00-0000000000000002", "name": "Another Game", "productType": "FULL_GAME"},
                      {"productId": "EP0001-PPSA11111_00-0000000000000003", "name": "Remastered Tales", "productType": "DEMO"}]
            data = html.escape(json.dumps({"skus": offers}), quote=True)
            return httpx.Response(200, text=f'<body data-product-info="{data}">')

        title = "Remastered Tales Definitive Edition Complete Edition PS5"
        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            match, options = artwork.find_store_matches(client, title, package)
        self.assertIsNone(match)
        self.assertEqual([option["id"] for option in options], [product])
        self.assertEqual(requests, ["/en-gb/games/remastered-tales-definitive-edition-complete-edition/",
                                    "/en-gb/games/remastered-tales-definitive-edition/", "/en-gb/games/remastered-tales/"])
        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            _, choices = artwork.find_store_matches(client, title, package, all_editions=True)
        self.assertEqual([option["id"] for option in choices], [package, product])

    def test_windows_manifest_verifier_keeps_tls_checks(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(patches.sys, "platform", "win32"):
            verifier = patches.manifest_verifier()
            self.assertIsInstance(verifier, patches.truststore.SSLContext)
            self.assertEqual(verifier.verify_mode, ssl.CERT_REQUIRED)
            self.assertTrue(verifier.check_hostname)
            with patch.dict(os.environ, {"SSL_CERT_FILE": "custom-ca.pem"}):
                self.assertIs(patches.manifest_verifier(), True)
            with patch.dict(os.environ, {"SSL_CERT_DIR": "custom-ca"}):
                self.assertIs(patches.manifest_verifier(), True)

    def test_origin_and_manifest_validation(self):
        data = game_body(self.initial(), notes="Не должно сохраниться")
        response = self.client.put("/api/games/1", json=data, headers={"Origin": "http://another.example"})
        self.assertEqual(response.status_code, 403)
        response = self.client.put("/api/games/1", json={**data, "manifest_uri": "https://example.org/manifest.xml"})
        self.assertEqual(response.status_code, 422)
        response = self.client.put("/api/games/1", json={**data, "manifest_uri": VERSION_URI})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["version_uri"], VERSION_URI)
        self.assertEqual(self.client.get("/api/health", headers={"Host": "another.example"}).status_code, 400)

    def test_backup_restore_and_integrity(self):
        item = self.initial()
        uploaded = io.BytesIO()
        Image.new("RGB", (280, 600), "orange").save(uploaded, "PNG")
        response = self.client.post("/api/games/1/artwork?kind=cover",
            files={"file": ("image.png", uploaded.getvalue(), "image/png")})
        self.assertEqual(response.status_code, 200, response.text)
        url = response.json()["cover"]
        with Image.open(io.BytesIO(self.client.get(url).content)) as stored:
            self.assertEqual(stored.size, (280, 600))
        name = self.client.post("/api/backups").json()["name"]
        archive = self.client.get("/api/backups/" + name)
        self.assertEqual(archive.status_code, 200)
        with ZipFile(io.BytesIO(archive.content)) as zf:
            self.assertEqual(set(zf.namelist()), {"library.db", "artwork/" + url.split("/")[-1]})
        response = self.client.put("/api/games/1", json=game_body(item, notes="После бэкапа"))
        self.assertEqual(response.status_code, 200, response.text)
        restored = self.client.post("/api/backups/restore", json={"name": name})
        self.assertEqual(restored.status_code, 200, restored.text)
        self.assertEqual(self.initial()["notes"], item["notes"])
        self.assertEqual(self.initial()["cover"], url)
        self.assertEqual(len(self.client.get("/api/backups").json()), 2)

    def test_delete_only_the_selected_backup_archive(self):
        game = self.initial()
        first = self.client.post("/api/backups").json()["name"]
        second = self.client.post("/api/backups").json()["name"]
        backup_dir = self.data / "backups"
        other = backup_dir / "unrelated.zip"
        other.write_bytes(b"unrelated file")
        url = "/api/backups/" + first
        self.assertEqual(self.client.delete(url, headers={"Origin": "http://another.example"}).status_code, 403)
        self.assertTrue((backup_dir / first).is_file())
        self.assertEqual(self.client.delete("/api/backups/unrelated.zip").status_code, 404)
        self.assertEqual(other.read_bytes(), b"unrelated file")
        self.assertEqual(self.client.delete(url).status_code, 204)
        self.assertFalse((backup_dir / first).exists())
        self.assertEqual(self.client.delete(url).status_code, 404)
        self.assertEqual(self.client.get("/api/backups").json(), [second])
        self.assertEqual(self.client.get("/api/backups/" + second).status_code, 200)
        self.assertEqual(self.initial(), game)

    def test_scan_import_relink_offline_and_preserve_edits(self):
        folder = self.root / "Коллекция"
        folder.mkdir()
        base = folder / "Castlevania. Belmont's Curse [PPSA35399] [01.001.000].pkg"
        ps4 = folder / "Ёж [CUSA12345] [01.00].PKG"
        separate_dlc = folder / "Дополнение [PPSA44444].pkg"
        invalid = folder / "Повреждённый.pkg"
        skipped = folder / "_WorkHard"
        skipped.mkdir()
        paths = (base, ps4, separate_dlc, invalid, skipped / "Ignore.pkg")
        for path in paths:
            path.write_bytes(b"local parser test fixture")
            os.utime(path, (time.time() - 15,) * 2)
        digests = {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}
        self.assertEqual(self.client.post("/api/roots", json={"path": str(skipped)}).status_code, 422)
        root_id = self.client.post("/api/roots", json={"path": str(folder)}).json()["id"]
        saved = self.client.put("/api/games/1", json=game_body(self.initial(), title="Моя Castlevania",
                                                              notes="Ручное примечание"))
        self.assertEqual(saved.status_code, 200, saved.text)

        def mock_cli(_exe, arguments, **_):
            verb, target, *_ = arguments
            if target.name == base.name and verb == "pkg-info":
                return 0, CASTLEVANIA_INFO.replace("01.000.000", "01.001.000")
            if target == ps4 and verb == "ps4-info":
                return 0, "TITLE_ID = CUSA12345\nTITLE: Ёж\nCATEGORY: gd\nAPP_VER: 01.00\nSYSTEM_VER: 0x09000000"
            if target == separate_dlc and verb == "pkg-info":
                return 0, "Content ID: JP0101-PPSA44444_00-EXAMPLEOTHER00000\nType: AC (0x21)"
            if target == invalid and verb == "pkg-info":
                return 0, "Package type: FIH Debug\nTitle ID: PPSA99999"
            return 1, "Invalid test fixture"

        with patch.object(scanner, "cli_path", return_value=self.root / "fpkg-cli"), patch.object(scanner, "invoke", side_effect=mock_cli):
            first = self.wait_job(self.client.post("/api/scan", json={}))
            self.assertEqual(first["status"], "done", first)
            report = first["report"]
            self.assertEqual((report["found"], report["added"], report["updated"], report["skipped"], report["errors"]),
                             (4, 1, 1, 1, 1), report)
            card = self.initial()
            self.assertEqual(card["title"], "Моя Castlevania")
            self.assertEqual(card["notes"], "Ручное примечание")
            self.assertEqual(card["cover_source"], "PlayStation Store")
            self.assertEqual(card["version"], "01.001.000")
            self.assertEqual(card["file_state"], "online")
            self.assertEqual(card["file_path"], str(base))
            journal = self.client.get("/api/logs").json()["text"]
            self.assertIn("fpkg-cli pkg-info: код 0, PPSA35399 01.001.000", journal)
            self.assertIn("packagetype='FIH Debug'", journal)
            self.assertIn("fpkg-cli ps4-info: код 1", journal)
            self.assertIn("ошибок 1", journal)
            download = self.client.get("/api/logs?download=true")
            self.assertIn("prospero-log.txt", download.headers["Content-Disposition"])
            self.assertEqual(download.text, journal)

            second = self.wait_job(self.client.post("/api/scan", json={}))
            self.assertEqual(second["report"]["added"], 0)
            self.assertEqual(len(self.client.get("/api/games").json()), 2)
            self.assertEqual({path: hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}, digests)
            self.assertEqual(set(card["package_fields"]), {"platform", "title_id", "version", "firmware", "size_bytes"})
            locked = self.client.put("/api/games/1", json=game_body(card, version="99.99", edit_pkg_fields=False)).json()
            self.assertEqual(locked["version"], "01.001.000")
            duplicate = self.client.put("/api/games/1", json=game_body(card, title_id="CUSA12345", platform="PS4",
                                                                     edit_pkg_fields=True))
            self.assertEqual(duplicate.status_code, 422)
            edited = self.client.put("/api/games/1", json=game_body(card, title_id="CUSA54321", platform="PS4",
                                                                  version="01.002.000", edit_pkg_fields=True))
            self.assertEqual(edited.status_code, 200, edited.text)
            self.assertEqual(edited.json()["package_identity"], {"platform": "PS5", "title_id": "PPSA35399"})
            forced = self.wait_job(self.client.post("/api/scan", json={"force": True}))
            self.assertEqual(forced["report"]["added"], 0)
            self.assertEqual(len(self.client.get("/api/games").json()), 2)
            self.assertEqual((self.initial()["title_id"], self.initial()["version"]), ("CUSA54321", "01.002.000"))

            def patch_response(request):
                self.assertEqual(str(request.url), VERSION_URI)
                return httpx.Response(200, content=b'<titlepatch><package content_ver="01.003.000" system_ver="337641479" release_date="2026-11-13"/></titlepatch>')

            with mock_patch_requests(patch_response):
                self.assertEqual(self.wait_job(self.client.post("/api/updates?game_id=1"))["report"]["updated"], 1)
            self.assertEqual(self.initial()["patch"]["target"], "13.60")
            moved = self.root / "Перенесённая коллекция"
            folder.rename(moved)
            self.wait_job(self.client.post("/api/scan", json={}))
            self.assertEqual(self.initial()["file_state"], "offline")
            self.assertEqual(self.initial()["file_path"], str(base))
            self.assertEqual(self.initial()["patch"]["state"], "available")
            self.assertEqual(len(self.client.get("/api/games").json()), 2)
            self.assertEqual(self.client.put(f"/api/roots/{root_id}", json={"path": str(moved)}).status_code, 200)
            self.assertEqual(self.initial()["file_path"], str(base))
            self.wait_job(self.client.post("/api/scan", json={}))
            self.assertEqual(self.initial()["file_state"], "online")
            self.assertEqual(self.initial()["file_path"], str(moved / base.name))

            relocated = moved / "Другой каталог"
            relocated.mkdir()
            (moved / base.name).rename(relocated / base.name)
            self.wait_job(self.client.post("/api/scan", json={}))
            self.assertEqual(self.initial()["file_path"], str(relocated / base.name))
            self.assertEqual(self.initial()["file_state"], "online")
            (relocated / base.name).rename(relocated / "hidden.old")
            self.wait_job(self.client.post("/api/scan", json={}))
            self.assertEqual(self.initial()["file_path"], str(relocated / base.name))
            self.assertEqual(self.initial()["file_state"], "offline")

    def test_scan_multiple_roots_and_continue_without_removable_disk(self):
        removable = self.root / "Съёмный диск"
        local = self.root / "Коллекция"

        def write_package(root, title_id):
            directory = root / "PS4" / "Games"
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / f"{title_id}.pkg"
            path.write_bytes(b"package fixture")
            os.utime(path, (time.time() - 15,) * 2)

        write_package(removable, "CUSA10001")
        write_package(local, "CUSA10002")
        routes = "/api/roots/batch"
        response = self.client.post(routes, json={"roots": [{"path": f'"{removable}"'}, {"path": str(local)}]})
        self.assertEqual(response.status_code, 201, response.text)
        removable_id, _ = response.json()["ids"]
        repeated = self.client.post(routes, json={"roots": [{"path": str(self.root / "Extra")}, {"path": str(local)}]})
        self.assertEqual(repeated.status_code, 409)
        self.assertEqual(len(self.client.get("/api/settings").json()["roots"]), 2)

        def read_metadata(_executable, path, _stop):
            return scanner.parse_metadata(f"Title ID: {path.stem}\nTitle: {path.stem}\nCategory: gd\nApp ver: 01.00", path)

        with patch.object(scanner, "cli_path", return_value=self.root / "fpkg-cli"), patch.object(
            scanner, "read_metadata", side_effect=read_metadata
        ) as parse, patch.object(scanner, "enrich_import"):
            def scan_collection():
                return self.wait_job(self.client.post("/api/scan", json={}))["report"]

            first = scan_collection()
            self.assertEqual((first["found"], first["added"]), (2, 2))
            moved = self.root / "Другой диск"
            removable.rename(moved)
            write_package(local, "CUSA10003")
            second = scan_collection()
            self.assertEqual((second["found"], second["added"]), (2, 1))
            self.assertIn(str(removable), " ".join(second["issues"]))
            games = {game["title_id"]: game for game in self.client.get("/api/games").json()}
            self.assertEqual(games["CUSA10001"]["file_state"], "offline")
            self.assertEqual(games["CUSA10001"]["file_path"], str(removable / "PS4" / "Games" / "CUSA10001.pkg"))
            self.assertEqual(games["CUSA10003"]["file_state"], "online")
            self.assertEqual(self.client.put(f"/api/roots/{removable_id}", json={"path": str(moved)}).status_code, 200)
            resumed = scan_collection()
            self.assertEqual((resumed["found"], resumed["added"], parse.call_count), (3, 0, 3))
            restored = self.client.get(f"/api/games/{games['CUSA10001']['id']}").json()
            self.assertEqual(restored["file_state"], "online")
            self.assertEqual(restored["file_path"], str(moved / "PS4" / "Games" / "CUSA10001.pkg"))

    def test_scan_ps4_base_patch_and_dlc_in_one_folder(self):
        folder = self.root / "PS4"
        folder.mkdir()
        content_id = "EP0101-CUSA12345_00-BASE000000000001"

        def ps4_info(title, title_id, package_id, category, version):
            fields = {"Title": title, "Title ID": title_id, "Content ID": package_id,
                      "Category": category, "VERSION": version, "VERSION (master)": "01.00",
                      "Size": "128 bytes", "Passcode matches": "Yes", "FPKG key recoverable": "Yes"}
            return "\n".join(f"  {label:26} {value}" for label, value in fields.items())

        examples = {
            "01 patch.pkg": ps4_info("Example: Edition", "CUSA12345", content_id, "gp", "01.10"),
            "02 dlc.pkg": ps4_info("Bonus: Level", "", "EP0101-CUSA12345_00-EXPANSION0000001", "ac", "01.00"),
            "03 language.pkg": ps4_info("French Language Pack", "", "EP0101-CUSA12345_00-LANGUAGE00000001", "ac", ""),
            "04 orphan.pkg": ps4_info("", "CUSA12346", "", "gp", "02.00"),
            "05 old update.pkg": ps4_info("", "CUSA12345", content_id, "gp", "01.02"),
        }
        for name in examples:
            path = folder / name
            path.write_bytes(b"\x7fCNT test fixture")
            os.utime(path, (time.time() - 15,) * 2)
        self.client.post("/api/roots", json={"path": str(folder)})

        def invoke(_exe, arguments, **_):
            command, path = arguments
            self.assertEqual(command, "ps4-info")
            return 0, examples[path.name]

        with patch.object(scanner, "cli_path", return_value=self.root / "fpkg-cli"), patch.object(
            scanner, "invoke", side_effect=invoke
        ) as cli, patch.object(scanner, "enrich_import"):
            def scan():
                return self.wait_job(self.client.post("/api/scan", json={}))["report"]

            self.assertEqual(scan()["added"], 0)
            self.assertEqual(len(self.client.get("/api/games").json()), 1)
            base = folder / "99 original.pkg"
            examples[base.name] = ps4_info("Example: Edition", "CUSA12345", content_id, "gd", "01.00")
            base.write_bytes(b"\x7fCNT base fixture")
            os.utime(base, (time.time() - 15,) * 2)
            self.automatic_checks.stop()
            official_patch = {"version": "01.10", "firmware": None, "size_bytes": None}
            with mock_patch_requests(lambda req: httpx.Response(404)), \
                    patch.object(patches, "retrieve_patch_site", return_value=[official_patch]) as archive:
                self.assertEqual(scan()["added"], 1)
                automatic = self.wait_for_job(self.client.get("/api/jobs/latest").json())
            self.assertEqual((automatic["kind"], automatic["report"]["updated"]), ("updates", 1),
                             self.client.get("/api/logs").json()["text"])
            self.assertEqual(archive.call_args.args[1], "CUSA12345")
            game = next(game for game in self.client.get("/api/games").json() if game["title_id"] == "CUSA12345")
            url = f"/api/games/{game['id']}"
            self.assertEqual(game["title"], "Example: Edition")
            self.assertEqual((game["version"], game["collection_version"]), ("01.00", "01.10"))
            self.assertEqual(game["size_bytes"], base.stat().st_size)
            self.assertEqual(game["file_path"], str(base))
            self.assertEqual([(item["kind"], item["relpath"], item["file_state"]) for item in game["local_packages"]],
                             [("dlc", "02 dlc.pkg", "online"), ("patch", "01 patch.pkg", "online"),
                              ("patch", "05 old update.pkg", "online")])
            self.assertEqual(game["local_packages"][0]["title"], "Bonus: Level")
            self.assertEqual(game["local_packages"][1]["file_path"], str(folder / "01 patch.pkg"))
            self.assertEqual(cli.call_count, 7)
            self.assertEqual(scan()["skipped"], 6)
            self.assertEqual(cli.call_count, 8)
            self.assertEqual(self.client.get(url).json()["patch"]["state"], "current")
            self.assertEqual(self.client.get("/api/jobs/latest").json()["kind"], "scan")

            unplugged = folder.with_name("Disconnected PS4")
            folder.rename(unplugged)
            scan()
            disconnected = self.client.get(url).json()
            self.assertEqual(disconnected["file_path"], str(base))
            self.assertEqual(disconnected["local_packages"][1]["file_path"], str(folder / "01 patch.pkg"))
            dlc_file = disconnected["local_packages"][0]
            self.assertFalse(dlc_file["missing"])
            forget_url = url + "/local-dlc"
            old_dlc = {"root_id": dlc_file["root_id"], "relpath": dlc_file["relpath"]}
            self.assertEqual(self.client.request("DELETE", forget_url, json=old_dlc).status_code, 409)
            self.assertEqual(disconnected["file_state"], "offline")
            self.assertEqual(disconnected["collection_version"], "01.10")
            self.assertEqual(disconnected["patch"]["state"], "current")
            self.assertEqual(disconnected["patch"]["latest"]["version"], "01.10")
            unplugged.rename(folder)
            scan()
            self.assertEqual(self.client.get(url).json()["patch"]["state"], "current")

            patch_folder = self.root / "PS4 updates"
            patch_folder.mkdir()
            patch_file = folder / "01 patch.pkg"
            patch_file.rename(patch_folder / patch_file.name)
            self.client.post("/api/roots", json={"path": str(patch_folder)})
            scan()
            self.assertEqual(self.client.get(url).json()["patch"]["state"], "current")
            patch_folder.rename(unplugged)
            scan()
            disconnected = self.client.get(url).json()
            self.assertEqual(disconnected["file_state"], "online")
            self.assertEqual(disconnected["collection_version"], "01.10")
            self.assertEqual(disconnected["patch"]["state"], "current")
            unplugged.rename(patch_folder)
            (patch_folder / patch_file.name).unlink()
            scan()
            offline = self.client.get(url).json()
            self.assertEqual(offline["collection_version"], "01.02")
            self.assertEqual(offline["patch"]["state"], "available")
            self.assertEqual(offline["local_packages"][1]["file_state"], "offline")
            name = self.client.post("/api/backups").json()["name"]
            self.assertEqual(self.client.post("/api/backups/restore", json={"name": name}).status_code, 200)
            self.assertEqual(self.client.get(url).json()["local_packages"], offline["local_packages"])

            renamed = folder / "New DLC name.pkg"
            examples[renamed.name] = examples[old_dlc["relpath"]]
            (folder / old_dlc["relpath"]).rename(renamed)
            scan()
            copies = [row for row in self.client.get(url).json()["local_packages"] if row["kind"] == "dlc"]
            self.assertEqual({item["relpath"]: item["missing"] for item in copies}, {"02 dlc.pkg": True, renamed.name: False})
            self.assertEqual(self.client.request("DELETE", forget_url, json={**old_dlc, "relpath": renamed.name}).status_code, 409)
            response = self.client.request("DELETE", forget_url, json=old_dlc)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual([row["relpath"] for row in response.json()["local_packages"] if row["kind"] == "dlc"], [renamed.name])
            self.assertTrue(renamed.is_file())
            self.assertEqual(self.client.request("DELETE", forget_url, json=old_dlc).status_code, 404)

    def test_patch_versions_and_network_errors(self):
        game = self.initial()
        self.assertTrue(catalog.version_key("01.010.000") > catalog.version_key("01.002.000"))
        self.assertEqual(catalog.version_key("1.02"), catalog.version_key("01.002.000"))
        xml = b'<titlepatch><patch version="01.010.000" system_ver="0x1361000000000000"/>' \
              b'<patch version="01.002.000" requiredSystemSoftwareVersion="13.40"/></titlepatch>'
        requests = []
        def response(req):
            requests.append(req.url)
            return httpx.Response(200, content=xml)
        with mock_patch_requests(response):
            job = self.wait_job(self.client.post("/api/updates?game_id=1"))
        self.assertEqual(job["report"]["updated"], 1, job)
        self.assertEqual(str(requests[0]), VERSION_URI)
        update = self.initial()["patch"]
        self.assertEqual((update["state"], update["latest"]["version"], update["compatible"]["version"]),
                         ("available", "01.010.000", "01.002.000"))
        self.assertIsNotNone(update["check"]["last_success"])
        self.assertIsNone(update["latest_date"])

        for status, expected in [(429, "error"), (404, "unknown")]:
            with mock_patch_requests(lambda _: httpx.Response(status)):
                self.wait_job(self.client.post("/api/updates?game_id=1"))
            update = self.initial()["patch"]
            self.assertEqual(update["check"]["state"], expected)
            self.assertEqual(update["state"], "available")
            self.assertTrue(update["cached"])
            self.assertEqual(update["latest"]["version"], "01.010.000")
            self.assertEqual(update["compatible"]["version"], "01.002.000")
            self.assertIsNotNone(update["check"]["last_success"])

        with sqlite3.connect(self.data / "library.db") as db:
            db.execute("UPDATE checks SET latest_version=NULL WHERE game_id=1")
        self.assertEqual(self.initial()["patch"]["latest"]["version"], "01.010.000")

        def timeout(_):
            raise httpx.ReadTimeout("fixture")
        with mock_patch_requests(timeout):
            self.wait_job(self.client.post("/api/updates?game_id=1"))
        self.assertEqual(self.initial()["patch"]["state"], "available")
        self.assertTrue(self.initial()["patch"]["cached"])

        xml = b'<titlepatch><patch version="01.012.000"/></titlepatch>'
        with mock_patch_requests(lambda _: httpx.Response(200, content=xml)):
            self.wait_job(self.client.post("/api/updates?game_id=1"))
        update = self.initial()["patch"]
        self.assertEqual(update["latest"]["version"], "01.012.000")
        self.assertIsNone(update["latest"]["firmware"])
        self.assertIsNone(update["compatible"])
        self.assertEqual(len(update["history"]), 3)
        response = self.client.put("/api/games/1", json=game_body(game, official_version="01.014.000",
                                                                   official_firmware="13.60"))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["patch"]["manual"]["source"], "Вручную")
        self.assertEqual(response.json()["patch"]["latest"]["version"], "01.012.000")
        self.assertTrue(response.json()["patch"]["manual_active"])

    def test_latest_patch_date_matches_version_and_survives_failed_checks(self):
        title = "PPSA35399"
        key = "a" * 64
        patch_xml = '<titlepatch><patch version="01.004.000" /></titlepatch>'
        sony_xml = patch_xml
        archive_versions = [
            {"content_ver": "01.009.000", "import_date": "2026-11-17 17:35:06"},
            {"content_ver": "1.4", "import_date": "2026-10-01 09:20:12"},
            {"content_ver": "01.003.000", "import_date": "2026-09-30 01:11:00"},
        ]
        archive_hits = []

        def respond(request):
            if request.url.host == patches.PS5_HOST:
                return httpx.Response(200, text=sony_xml) if sony_xml else httpx.Response(503)
            archive_hits.append(request.method)
            if not sony_xml:
                return httpx.Response(503)
            if request.method == "GET":
                return httpx.Response(200, text=f'<div id="dynpatch" data-titleid="{title}" data-key="{key}"></div>')
            return httpx.Response(200, json={"success": True, "titleid": title, "patches": archive_versions})

        def check():
            with mock_patch_requests(respond):
                self.wait_job(self.client.post("/api/updates?game_id=1"))
            return self.initial()["patch"]

        first = check()
        self.assertEqual(first["latest"]["source"], patches.SOURCE)
        self.assertEqual(first["latest"]["version"], "01.004.000")
        self.assertEqual(first["latest_date"], {"date": "2026-10-01", "kind": "archived"})
        self.assertEqual(archive_hits, ["GET", "POST"])
        self.assertEqual(check()["latest_date"], first["latest_date"])
        self.assertEqual(archive_hits, ["GET", "POST"])

        sony_xml = '<titlepatch><patch version="01.004.000" release_date="2026-09-29T17:00:00Z"/></titlepatch>'
        stated = check()
        self.assertEqual(stated["latest_date"], {"date": "2026-09-29", "kind": "released"})
        sony_xml = ""
        cached = check()
        self.assertTrue(cached["cached"])
        self.assertEqual(cached["latest_date"], stated["latest_date"])

        sony_xml = '<titlepatch><patch version="01.005.000" release_date="2026-11-31"/></titlepatch>'
        result = check()
        self.assertEqual(result["latest"]["version"], "01.005.000")
        self.assertIsNone(result["latest_date"])

    def test_version_five_migration_preserves_patch_history_and_dlc(self):
        db_path = self.data / "library.db"
        original_dlc = self.initial()["dlc"]
        with sqlite3.connect(db_path) as db:
            patches.save_check(db, 1, "ok", "2026-11-27T00:00:00Z", None, "01.001.000", [{
                "version": "01.001.000", "firmware": "13.60", "size_bytes": None,
            }])
            restore_pre_v7_schema(db)
            db.execute("DROP TABLE patch_dates")
            db.execute("PRAGMA user_version=5")
        with TestClient(create_app(self.data), base_url="http://localhost") as restarted:
            game = restarted.get("/api/games/1").json()
        self.assertEqual(game["dlc"], original_dlc)
        self.assertEqual(game["patch"]["latest"]["version"], "01.001.000")
        self.assertIsNone(game["patch"]["latest_date"])
        with sqlite3.connect(self.data / "backups" / "library-before-v6.db") as snapshot:
            self.assertEqual(snapshot.execute("PRAGMA user_version").fetchone()[0], 5)

    def test_version_six_migration_keeps_paths_for_offline_windows_packages(self):
        with sqlite3.connect(self.data / "library.db") as db:
            root = db.execute("INSERT INTO roots (path,state) VALUES (?,'offline')", (r"F:\Games",)).lastrowid
            game_id = db.execute("""INSERT INTO games (title,platform,title_id,added_at)
                                       VALUES ('Path test','PS4','CUSA12345','2026-11-28')""").lastrowid
            build = db.execute("INSERT INTO builds (game_id,identity,version) VALUES (?,'fixture','01.00')",
                               (game_id,)).lastrowid
            db.execute("INSERT INTO files (root_id,relpath,size_bytes,mtime,build_id) VALUES (?,'PS4/Game.pkg',100,0,?)",
                       (root, build))
            db.execute("""INSERT INTO ps4_extras (root_id,relpath,size_bytes,mtime,title_id,kind,title,version)
                          VALUES (?,'PS4/Update.pkg',100,0,'CUSA12345','patch','Update','01.01')""", (root,))
            restore_pre_v7_schema(db)
            db.execute("PRAGMA user_version=6")
        with TestClient(create_app(self.data), base_url="http://localhost") as restarted:
            card = restarted.get(f"/api/games/{game_id}").json()
            self.assertEqual(card["file_path"], r"F:\Games\PS4\Game.pkg")
            self.assertEqual(card["file_state"], "offline")
            self.assertEqual(card["local_packages"][0]["file_path"], r"F:\Games\PS4\Update.pkg")
            self.assertEqual(card["local_packages"][0]["file_state"], "offline")

    def test_manual_patch_survives_failed_checks_and_defers_to_confirmed_versions(self):
        url = "/api/games/1/manual-patch"

        def check_again(online_version=None):
            def respond(_):
                if online_version is None:
                    raise httpx.ReadTimeout("fixture")
                return httpx.Response(200, content=(
                    f'<titlepatch><package content_ver="{online_version}" system_ver="337641479"/></titlepatch>'
                ).encode())

            with mock_patch_requests(respond):
                self.wait_job(self.client.post("/api/updates?game_id=1"))
            return self.initial()["patch"]

        self.assertEqual(check_again()["state"], "error")
        self.assertEqual(self.client.put(url, json={"version": "invalid"}).status_code, 422)
        self.assertEqual(self.client.put(url, json={"version": None, "firmware": "13.60"}).status_code, 422)
        self.assertEqual(self.client.put("/api/games/999/manual-patch", json={"version": "01.05"}).status_code, 404)

        response = self.client.put(url, json={"version": "01.000.000"})
        self.assertEqual(response.status_code, 200, response.text)
        update = response.json()["patch"]
        self.assertEqual(update["state"], "current")
        self.assertTrue(update["manual_active"])
        self.assertIsNone(update["latest"])
        self.assertIsNone(update["compatible"])
        self.assertFalse(update["cached"])

        response = self.client.put(url, json={"version": "01.014.000", "firmware": "13.60"})
        self.assertEqual(response.status_code, 200, response.text)
        update = response.json()["patch"]
        self.assertEqual(update["state"], "available")
        self.assertEqual(update["compatible"], update["manual"])
        self.assertEqual(update["history"], [])
        self.assertEqual(check_again()["manual"], update["manual"])
        with TestClient(create_app(self.data), base_url="http://localhost") as restarted:
            self.assertEqual(restarted.get("/api/games/1").json()["patch"]["manual"], update["manual"])

        older = check_again("01.012.000")
        self.assertTrue(older["manual_active"])
        self.assertEqual(older["latest"]["version"], "01.012.000")
        equal = check_again("1.14")
        self.assertFalse(equal["manual_active"])
        self.assertEqual(equal["latest"]["source"], patches.SOURCE)
        newer = check_again("01.016.000")
        self.assertFalse(newer["manual_active"])
        self.assertEqual(newer["manual"], update["manual"])
        self.assertEqual(newer["latest"]["version"], "01.016.000")
        self.assertEqual(self.client.put(url, json={"version": "01.018.000"}).json()["patch"]["state"], "available")
        self.assertEqual(self.client.put(url, json={"version": None}).status_code, 200)
        removed = self.client.put(url, json={"version": None}).json()["patch"]
        self.assertIsNone(removed["manual"])
        self.assertFalse(removed["manual_active"])
        self.assertEqual(removed["latest"], newer["latest"])
        self.assertEqual(removed["history"], newer["history"])

    def test_manual_patch_uses_ps4_collection_version(self):
        response = self.client.post("/api/games", json={
            "title": "PS4 test", "platform": "PS4", "title_id": "CUSA12345", "version": "01.05",
        })
        game_id = response.json()["id"]
        url = f"/api/games/{game_id}/manual-patch"
        state = self.client.put(url, json={"version": "01.06", "firmware": "99.99"}).json()["patch"]
        self.assertEqual(state["state"], "available")
        self.assertIsNone(state["compatible"])
        state = self.client.put(url, json={"version": "1.5"}).json()["patch"]
        self.assertEqual(state["state"], "current")
        self.assertIsNone(state["compatible"])

    def test_prosperopatches_online_fallback(self):
        key = "a" * 64
        title = "PPSA35399"
        page = f'<div id="dynpatch" data-titleid="{title}" data-key="{key}"></div>'
        entries = [
            {"content_ver": "01.001.000", "required_firmware": "14.00.00.39"},
            {"content_ver": "01.001.004", "required_firmware": "14.20.00.07", "import_date": "2026-11-17 17:35:06"},
            {"content_ver": "01.001.002", "required_firmware": "14.10.00.03"},
        ]

        requests = []

        def respond(request):
            requests.append((request.method, str(request.url)))
            if request.url.host == patches.PS5_HOST:
                raise httpx.ConnectError("untrusted root")
            if request.method == "GET":
                return httpx.Response(200, text=page)
            self.assertEqual(json.loads(request.content), {"titleid": title, "key": key})
            return httpx.Response(200, json={"success": True, "titleid": title, "patches": entries})

        with mock_patch_requests(respond):
            self.assertEqual(self.wait_job(self.client.post("/api/updates?game_id=1"))["report"]["updated"], 1)
        site_url = f"https://{patches.PATCH_SITE_HOST}"
        self.assertEqual(requests, [("GET", VERSION_URI), ("GET", f"{site_url}/{title}"),
                                    ("POST", f"{site_url}/api/internal/loadpatches")])
        result = self.initial()["patch"]
        self.assertEqual(result["check"]["source"], "ProsperoPatches")
        self.assertEqual(result["latest"]["firmware"], "14.20.00.07")
        self.assertEqual(result["latest"]["version"], "01.001.004")
        self.assertEqual(result["latest_date"], {"kind": "archived", "date": "2026-11-17"})
        self.assertEqual(len(result["history"]), 3)
        self.assertIsNone(result["compatible"])
        self.assertEqual(patches.decode_manifest_firmware("systemver", "337641479", title), "14.20.00.07")

    def test_orbispatches_checks_ps4_games_without_a_sony_manifest(self):
        title = "CUSA20469"
        key = "b" * 64
        entries = [{"version": "01.01", "required_firmware": "7.51", "creation_date": "2019-11-31"},
                   {"version": "01.05", "required_firmware": "9.60", "creation_date": "2020-02-13"}]
        paths = []

        def respond(request):
            self.assertEqual(request.url.host, patches.ORBIS_PATCH_HOST)
            paths.append((request.method, request.url.path))
            if request.method == "GET":
                return httpx.Response(200, text=f"""<div id="dynpatch"
                    data-loadparams="{{ 'titleid': '{title}', 'key': '{key}' }}"></div>""")
            self.assertEqual(json.loads(request.content), {"titleid": title, "key": key})
            return httpx.Response(200, json={"success": True, "titleid": title, "patches": entries})

        client = httpx.Client(transport=httpx.MockTransport(respond))
        self.automatic_checks.stop()
        with patch.object(patches.httpx, "Client", return_value=client):
            saved = self.client.post("/api/games", json={"title": "Cuphead", "platform": "PS4",
                                                       "title_id": title, "version": "01.05"})
            self.assertEqual(saved.status_code, 201, saved.text)
            game_id = saved.json()["id"]
            report = self.wait_for_job(self.client.get("/api/jobs/latest").json())["report"]
        self.assertEqual((report["updated"], report["errors"]), (1, 0), report)
        self.assertEqual(paths, [("GET", "/" + title), ("POST", "/api/internal/loadpatches")])
        update = self.client.get(f"/api/games/{game_id}").json()["patch"]
        self.assertEqual(update["state"], "current")
        self.assertEqual(update["latest"]["source"], "OrbisPatches")
        self.assertEqual(update["latest"]["version"], "01.05")
        self.assertEqual(update["latest"]["firmware"], "9.60")
        self.assertEqual(update["latest_date"], {"kind": "created", "date": "2020-02-13"})
