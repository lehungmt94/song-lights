"""Kiểm tra các phần không cần mạng: config, màu, ghép đèn, LRCLIB (giả lập), cache."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import song_lights as sl  # noqa: E402


# --- config -----------------------------------------------------------------

def write_cfg(tmp_path, text):
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_example_config_loads():
    cfg = sl.load_config(Path(__file__).resolve().parent.parent / "config.example.yaml")
    names = [s.friendly_name if s else None for s in cfg["lights"]]
    assert names == ["den_phong_khach", None, "den_ban_lam_viec"]
    assert cfg["homepod"]["poll_interval"] == 180
    assert cfg["mqtt"]["base_topic"] == "zigbee2mqtt"


def test_config_requires_homepod(tmp_path):
    path = write_cfg(tmp_path, 'lrclib: {user_agent: "X v1 (a@b.c)"}\n')
    with pytest.raises(sl.ConfigError):
        sl.load_config(path)


def test_config_requires_user_agent(tmp_path):
    path = write_cfg(tmp_path, 'homepod: {name: "HP"}\n')
    with pytest.raises(sl.ConfigError):
        sl.load_config(path)


def test_missing_config_file(tmp_path):
    with pytest.raises(sl.ConfigError):
        sl.load_config(tmp_path / "khong_co.yaml")


def test_normalize_lights_variants():
    slots = sl.normalize_lights(["den_a", {"friendly_name": "  "}])
    assert slots[0].friendly_name == "den_a"
    assert slots[0].brightness == sl.DEFAULT_BRIGHTNESS
    assert slots[1] is None and slots[2] is None

    slots = sl.normalize_lights([None, {"friendly_name": "b", "brightness": 999, "transition": -1}])
    assert slots[0] is None
    assert slots[1].brightness == 254 and slots[1].transition == 0

    assert sl.normalize_lights(None) == [None, None, None]
    with pytest.raises(sl.ConfigError):
        sl.normalize_lights("den_a")


# --- màu & đèn ----------------------------------------------------------------

def test_sanitize_colors():
    assert sl.sanitize_colors(["#ff0000", "00ff00", "xanh"]) == ["#FF0000", "#00FF00", sl.FALLBACK_COLORS[2]]
    assert sl.sanitize_colors(None) == sl.FALLBACK_COLORS
    assert sl.sanitize_colors(["#111111"] * 5) == ["#111111"] * 3


def test_plan_lights_skips_empty_slot():
    slots = sl.normalize_lights(["a", "", "c"])
    plan = sl.plan_lights(slots, ["#111111", "#222222", "#333333"])
    assert [(p, s.friendly_name if s else None, c) for p, s, c in plan] == [
        (1, "a", "#111111"),
        (2, None, "#222222"),
        (3, "c", "#333333"),
    ]


def test_build_payload():
    slot = sl.LightSlot(1, "a", brightness=150, transition=3)
    assert sl.build_payload(slot, "#ABCDEF") == {
        "state": "ON",
        "color": {"hex": "#ABCDEF"},
        "brightness": 150,
        "transition": 3,
    }


def test_light_controller_dry_run(caplog):
    caplog.set_level("INFO")
    ctrl = sl.LightController({"base_topic": "zigbee2mqtt/", "client_id": "t"}, dry_run=True)
    ctrl.connect()
    ctrl.apply(sl.normalize_lights(["a", "", "c"]), ["#111111", "#222222", "#333333"])
    text = caplog.text
    assert "zigbee2mqtt/a/set" in text and "zigbee2mqtt/c/set" in text
    assert "bỏ qua #222222" in text


def test_build_messages_truncates_lyrics():
    song = sl.NowPlaying("Bài", "Ca sĩ")
    msgs = sl.build_messages(song, "x" * 5000, False, 100)
    last = msgs[-1]["content"]
    assert last.count("x") == 100 and last.endswith("/no_think")
    assert "không lời" in sl.build_messages(song, None, True, 100)[-1]["content"]


# --- LRCLIB (giả lập HTTP) ------------------------------------------------------

class FakeResponse:
    def __init__(self, status, data=None, headers=None, content_type="application/json"):
        self.status_code = status
        self._data = data
        self.headers = {"Content-Type": content_type, **(headers or {})}

    def json(self):
        if self._data is None:
            raise ValueError("no json")
        return self._data


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.headers = {}

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, dict(params or {})))
        return self.responses.pop(0)


def make_client(responses):
    session = FakeSession(responses)
    sleeps = []
    client = sl.LrclibClient(
        {"base_url": "https://lrclib.net/", "user_agent": "Test v1 (a@b.c)"},
        session=session,
        sleep=sleeps.append,
    )
    return client, session, sleeps


SONG = sl.NowPlaying("Tên bài", "Ca sĩ", "Album", 233.4)


def test_lrclib_get_exact_match():
    client, session, _ = make_client([FakeResponse(200, {"plainLyrics": "lời", "instrumental": False})])
    result = client.fetch(SONG)
    assert result.lyrics == "lời" and result.source == "get"
    url, params = session.calls[0]
    assert url == "https://lrclib.net/api/get"
    assert params == {"track_name": "Tên bài", "artist_name": "Ca sĩ", "album_name": "Album", "duration": 233}
    assert session.headers["User-Agent"] == "Test v1 (a@b.c)"


def test_lrclib_falls_back_to_search_and_picks_closest_duration():
    records = [
        {"plainLyrics": "xa", "duration": 300},
        {"plainLyrics": None, "duration": 233},
        {"plainLyrics": "gần", "duration": 235},
    ]
    client, session, _ = make_client([
        FakeResponse(404, {"name": "TrackNotFound"}),
        FakeResponse(200, records),
    ])
    result = client.fetch(SONG)
    assert result.lyrics == "gần" and result.source == "search"
    assert session.calls[1] == ("https://lrclib.net/api/search", {"track_name": "Tên bài", "artist_name": "Ca sĩ"})


def test_lrclib_instrumental():
    client, _, _ = make_client([FakeResponse(200, {"instrumental": True, "plainLyrics": None})])
    result = client.fetch(SONG)
    assert result.instrumental and result.lyrics is None


def test_lrclib_retry_after_on_429():
    client, session, sleeps = make_client([
        FakeResponse(429, {"name": "RateLimitExceeded"}, headers={"Retry-After": "10"}),
        FakeResponse(200, {"plainLyrics": "lời"}),
    ])
    result = client.fetch(SONG)
    assert result.lyrics == "lời"
    assert len(sleeps) == 1 and 10 <= sleeps[0] <= 13  # Retry-After + jitter tối đa 30%


def test_lrclib_non_json_body_is_ignored():
    client, _, _ = make_client([
        FakeResponse(400, None, content_type="text/plain"),
        FakeResponse(200, None, content_type="text/html"),
    ])
    assert client.fetch(SONG) == sl.LyricsResult()


def test_lrclib_skips_get_without_artist_and_bad_duration():
    client, session, _ = make_client([FakeResponse(200, [])])
    client.fetch(sl.NowPlaying("Radio", "", "", 99999))
    assert session.calls == [("https://lrclib.net/api/search", {"track_name": "Radio"})]


# --- cache -----------------------------------------------------------------------

def test_cache_keeps_lyrics_results_and_expires_guesses(tmp_path):
    clock = [1000.0]
    path = tmp_path / "cache.json"
    cache = sl.ColorCache(path, retry_hours=24, now=lambda: clock[0])
    cache.put("a|x", "buồn", "buon", from_lyrics=True, instrumental=False)
    cache.put("b|y", "đoán", "vui_tuoi", from_lyrics=False, instrumental=False)

    clock[0] += 23 * 3600
    assert cache.get("b|y") is not None
    clock[0] += 2 * 3600
    assert cache.get("b|y") is None
    assert cache.get("a|x")["mood"] == "buồn"

    reloaded = sl.ColorCache(path, retry_hours=24, now=lambda: clock[0])
    assert reloaded.get("a|x")["category"] == "buon"
    saved = json.loads(path.read_text(encoding="utf-8"))["a|x"]
    assert saved["from_lyrics"] is True and "colors" not in saved


def test_cache_ignores_old_format(tmp_path):
    path = tmp_path / "cache.json"
    old = {"a|x": {"mood": "vui", "colors": ["#FFD700", "#FF8C00", "#FF69B4"], "from_lyrics": True}}
    path.write_text(json.dumps(old), encoding="utf-8")
    assert sl.ColorCache(path, 24).get("a|x") is None


def test_cache_survives_corrupt_file(tmp_path):
    path = tmp_path / "cache.json"
    path.write_text("{hỏng", encoding="utf-8")
    assert sl.ColorCache(path, 24).data == {}


# --- vòng lặp chính (giả lập HomePod / Ollama) ---------------------------------------

class FakeHomePod:
    def __init__(self, songs):
        self.songs = list(songs)

    async def now_playing(self):
        return self.songs.pop(0)

    async def close(self):
        pass


def test_tick_processes_new_song_once(tmp_path, monkeypatch):
    import asyncio

    cfg = sl.load_config(Path(__file__).resolve().parent.parent / "config.example.yaml")
    cfg["cache_file"] = str(tmp_path / "cache.json")
    app = sl.SongLights(cfg, dry_run=True)
    song = sl.NowPlaying("Bài A", "Ca sĩ")
    app.homepod = FakeHomePod([song, song, None])

    calls = []
    monkeypatch.setattr(app.lrclib, "fetch", lambda s: sl.LyricsResult("lời", source="get"))
    monkeypatch.setattr(app.picker, "pick", lambda s, l, i: calls.append(s) or sl.ColorChoice("vui", "vui_tuoi", ["#FFD700"] * 3))

    async def run():
        await app.tick()  # bài mới -> xử lý
        await app.tick()  # vẫn bài cũ -> bỏ qua
        await app.tick()  # không phát gì

    asyncio.run(run())
    assert calls == [song]
    assert app.cache.get(song.key)["from_lyrics"] is True


# --- nhóm cảm xúc & bảng màu ------------------------------------------------------

class FakeOllamaSession:
    def __init__(self, content):
        self.content = content
        self.payloads = []

    def post(self, url, json=None, timeout=None):
        self.payloads.append(json)
        content = self.content

        class Resp:
            def raise_for_status(self):
                pass

            def json(self):
                return {"message": {"content": content}}

        return Resp()


OLLAMA_CFG = dict(sl.DEFAULT_CONFIG["ollama"])


def test_every_category_has_valid_palettes():
    assert sl.DEFAULT_CATEGORY in sl.MOOD_CATEGORIES
    for code, info in sl.MOOD_CATEGORIES.items():
        assert info["palettes"], code
        for palette in info["palettes"]:
            assert len(palette) == 3 and all(sl.HEX_RE.match(c) for c in palette), code


def test_choose_palette_is_stable_and_varies_between_songs():
    palettes = sl.build_palettes()
    first = sl.choose_palette("lang_man", "khuc giao mua|", palettes)
    assert first == sl.choose_palette("lang_man", "khuc giao mua|", palettes)
    picks = {tuple(sl.choose_palette("lang_man", f"bai {i}|", palettes)) for i in range(30)}
    assert len(picks) > 1  # nhiều bài cùng nhóm không bị ra cùng một bộ màu
    assert all(list(p) in palettes["lang_man"] for p in picks)


def test_picker_uses_category_from_model():
    session = FakeOllamaSession('{"mood": "thênh thang, tự do", "category": "hy_vong"}')
    picker = sl.ColorPicker(OLLAMA_CFG, session=session)
    song = sl.NowPlaying("Đi giữa trời rực rỡ")
    choice = picker.pick(song, "lời", False)
    assert choice.category == "hy_vong" and choice.mood == "thênh thang, tự do"
    assert choice.colors in sl.MOOD_CATEGORIES["hy_vong"]["palettes"]
    fmt = session.payloads[0]["format"]
    assert fmt["properties"]["category"]["enum"] == list(sl.MOOD_CATEGORIES)
    assert "colors" not in fmt["properties"]
    assert session.payloads[0]["think"] is False
    assert len(session.payloads[0]["messages"]) == 2  # không còn ví dụ mẫu để model chép


def test_picker_guesses_category_when_invalid():
    picker = sl.ColorPicker(OLLAMA_CFG, session=FakeOllamaSession('{"mood": "buồn, chia tay", "category": "xyz"}'))
    assert picker.pick(sl.NowPlaying("A"), None).category == "buon"
    picker = sl.ColorPicker(OLLAMA_CFG, session=FakeOllamaSession("không phải json"))
    assert picker.pick(sl.NowPlaying("A"), None).category == sl.DEFAULT_CATEGORY


def test_system_prompt_lists_all_categories():
    for code in sl.MOOD_CATEGORIES:
        assert f"- {code}:" in sl.SYSTEM_PROMPT


def test_palette_override_from_config(tmp_path):
    path = write_cfg(tmp_path, """
homepod: {name: HP}
lrclib: {user_agent: "X v1 (a@b.c)"}
palettes:
  buon:
    - ["#000080", "#4b0082", "#87ceeb"]
""")
    cfg = sl.load_config(path)
    assert cfg["palettes"]["buon"] == [["#000080".upper(), "#4B0082", "#87CEEB"]]
    assert cfg["palettes"]["vui_tuoi"] == sl.MOOD_CATEGORIES["vui_tuoi"]["palettes"]


def test_palette_override_errors():
    with pytest.raises(sl.ConfigError):
        sl.build_palettes({"khong_co": [["#000000", "#000000", "#000000"]]})
    with pytest.raises(sl.ConfigError):
        sl.build_palettes({"buon": [["#000000", "#000000"]]})
    with pytest.raises(sl.ConfigError):
        sl.build_palettes({"buon": [["xanh", "#000000", "#000000"]]})


def test_cached_category_uses_current_palette(tmp_path):
    import asyncio

    cfg = sl.load_config(Path(__file__).resolve().parent.parent / "config.example.yaml")
    cfg["cache_file"] = str(tmp_path / "cache.json")
    custom = [["#010101", "#020202", "#030303"]]
    cfg["palettes"] = sl.build_palettes({"buon": custom})
    app = sl.SongLights(cfg, dry_run=True)
    song = sl.NowPlaying("Bài buồn", "Ca sĩ")
    app.cache.put(song.key, "buồn", "buon", True, False)
    applied = []
    app.lights.apply = lambda slots, colors: applied.append(colors)
    app.picker.pick = lambda *a: pytest.fail("không được gọi model khi đã có cache")
    asyncio.run(app.process(song))
    assert applied == [custom[0]]
