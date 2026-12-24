import tempfile
import unittest
import zipfile
import json
import sys
import types
import threading
from pathlib import Path

from app import API_FETCH_JS, MUSICKIT_STATUS_JS, AppleMusicClient, AppleMusicSession, SongInput, candidate_score, parse_text, read_xlsx, safe_error_summary
from unittest.mock import patch


class PlaylistLogicTests(unittest.TestCase):
    def test_apple_music_api_requests_include_version_prefix(self):
        self.assertIn("const apiPath = path.startsWith('/v1/') ? path : '/v1' + path;", API_FETCH_JS)

    def test_safe_error_summary_redacts_tokens_and_limits_length(self):
        message = safe_error_summary("Authorization: Bearer abc.secret Music-User-Token: user-secret " + "x" * 300)
        self.assertNotIn("abc.secret", message)
        self.assertNotIn("user-secret", message)
        self.assertLessEqual(len(message), 180)

    def test_permissive_text_formats_and_artist_first(self):
        songs = parse_text("""1. 夜に駆ける - YOASOBI
Blinding Lights
歌名：青と夏 - 歌手：Mrs. GREEN APPLE
Taylor Swift - Cruel Summer
""")
        self.assertEqual(len(songs), 4)
        self.assertEqual((songs[0].title, songs[0].artist), ("夜に駆ける", "YOASOBI"))
        self.assertEqual(songs[1].title, "Blinding Lights")
        self.assertEqual((songs[2].title, songs[2].artist), ("青と夏", "Mrs. GREEN APPLE"))
        self.assertGreater(candidate_score(songs[3], {"name": "Cruel Summer", "artistName": "Taylor Swift", "albumName": "Lover"}), .9)

    def test_xlsx_header_mapping(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "sample.xlsx"
            with zipfile.ZipFile(path, "w") as z:
                z.writestr("xl/workbook.xml", '''<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets></workbook>''')
                z.writestr("xl/_rels/workbook.xml.rels", '''<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Target="worksheets/sheet1.xml" Type="x"/></Relationships>''')
                z.writestr("xl/worksheets/sheet1.xml", '''<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>
<row r="1"><c r="A1" t="inlineStr"><is><t>曲名</t></is></c><c r="B1" t="inlineStr"><is><t>Artist</t></is></c><c r="C1" t="inlineStr"><is><t>专辑</t></is></c></row>
<row r="2"><c r="A2" t="inlineStr"><is><t>晴る</t></is></c><c r="B2" t="inlineStr"><is><t>ヨルシカ</t></is></c><c r="C2" t="inlineStr"><is><t>幻燈</t></is></c></row>
</sheetData></worksheet>''')
            songs = read_xlsx(path)
            self.assertEqual(len(songs), 1)
            self.assertEqual((songs[0].title, songs[0].artist, songs[0].album), ("晴る", "ヨルシカ", "幻燈"))

    def test_exact_candidate_scores_high(self):
        score = candidate_score(SongInput("Blinding Lights", "The Weeknd"), {"name": "Blinding Lights", "artistName": "The Weeknd", "albumName": "After Hours"})
        self.assertGreater(score, .95)

    def test_add_tracks_uses_apple_music_catalog_song_identifiers(self):
        class RecordingSession:
            connected = True
            def __init__(self): self.calls = []
            def request(self, method, path, **kwargs): self.calls.append((method, path, kwargs)); return {}
        session = RecordingSession()
        client = AppleMusicClient(session, "cn")
        client.add_tracks("p.example", [{"id": "123456", "name": "Track"}])
        self.assertEqual(session.calls, [("POST", "/me/library/playlists/p.example/tracks", {"params": None, "payload": {"data": [{"id": "123456", "type": "songs"}]}, "user": True})])

    def test_mock_catalog_search_and_library_round_trip(self):
        class RecordingSession:
            connected = True
            def __init__(self): self.calls = []
            def request(self, method, path, *, params=None, payload=None, user=False):
                self.calls.append((method, path, params, payload, user))
                if "/catalog/" in path:
                    return {"results": {"songs": {"data": [{"id": "123456", "attributes": {"name": "Blinding Lights", "artistName": "The Weeknd", "albumName": "After Hours", "releaseDate": "2019-11-29"}}]}}}
                if method == "GET":
                    return {"data": [{"id": "p.existing", "attributes": {"name": "Road Trip"}}]}
                if path == "/me/library/playlists":
                    return {"data": [{"id": "p.created"}]}
                return {}
        session = RecordingSession()
        client = AppleMusicClient(session, "us")
        matches = client.search(SongInput("Blinding Lights", "The Weeknd"))
        playlists = client.playlists()
        new_id = client.create_playlist("Test list")
        client.add_tracks(new_id, [matches[0]])
        self.assertEqual(matches[0]["id"], "123456")
        self.assertEqual(playlists[0]["name"], "Road Trip")
        self.assertEqual(new_id, "p.created")
        self.assertTrue(any(call[0] == "POST" and call[1].endswith("/tracks") and call[3] == {"data": [{"id": "123456", "type": "songs"}]} for call in session.calls))
        self.assertTrue(all(call[4] for call in session.calls if "/me/" in call[1]))

    def test_playwright_session_uses_music_page_tokens_and_persistent_profile(self):
        observations = []
        class FakePage:
            def evaluate(self, script, arg=None):
                observations.append((script, arg))
                if script == MUSICKIT_STATUS_JS:
                    return {"loaded": True, "authorized": True, "storefront": "cn"}
                if script == API_FETCH_JS:
                    return {"status": 200, "json": {"data": [{"id": "p.1"}]}, "text": ""}
                raise AssertionError("unexpected browser script")
            def goto(self, url, **kwargs):
                observations.append(("goto", url, kwargs))
        class FakeContext:
            def __init__(self): self.pages = [FakePage()]
            def close(self): observations.append(("context_closed",))
        fake_context = FakeContext()
        class FakeChromium:
            def launch_persistent_context(self, profile, **kwargs):
                observations.append(("launch", profile, kwargs))
                return fake_context
        class FakePlaywright:
            chromium = FakeChromium()
        class FakeManager:
            def __enter__(self): return FakePlaywright()
            def __exit__(self, *args): return False
        fake_playwright = types.ModuleType("playwright")
        fake_sync = types.ModuleType("playwright.sync_api")
        fake_sync.sync_playwright = lambda: FakeManager()
        with patch.dict(sys.modules, {"playwright": fake_playwright, "playwright.sync_api": fake_sync}):
            session = AppleMusicSession("cn")
            session.connect(timeout=3)
            result = session.request("GET", "/v1/me/library/playlists", params={"limit": 1}, user=True)
            self.assertEqual(result["data"][0]["id"], "p.1")
            session.close()
        launch = next(x for x in observations if x[0] == "launch")
        self.assertTrue(str(launch[1]).endswith("AppleMusicPlaylistHelper\\AppleMusicProfile"))
        self.assertEqual(launch[2]["headless"], False)
        self.assertTrue(any(x[0] == "goto" and x[1] == "https://music.apple.com/cn/" for x in observations))
        api_call = next(x for x in observations if x[0] == API_FETCH_JS)
        self.assertEqual(api_call[1]["method"], "GET")
        self.assertEqual(api_call[1]["params"], {"limit": 1})
        self.assertIn("mediaUserToken", API_FETCH_JS)


if __name__ == "__main__":
    unittest.main()
