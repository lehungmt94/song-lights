"""Kiểm tra try_song.py với LRCLIB và Ollama giả lập."""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import song_lights as sl  # noqa: E402
import try_song  # noqa: E402


class FakeLrclib:
    def __init__(self, result):
        self.result = result
        self.songs = []

    def fetch(self, song):
        self.songs.append(song)
        return self.result


class FakePicker:
    def __init__(self):
        self.calls = []

    def pick(self, song, lyrics, instrumental=False):
        self.calls.append((song, lyrics, instrumental))
        return sl.ColorChoice("buồn", "buon", ["#1E3A8A", "#6B46C1", "#93C5FD"])


def test_analyze_with_lyrics():
    lrclib = FakeLrclib(sl.LyricsResult("lời bài hát", source="get"))
    picker = FakePicker()
    result = try_song.analyze("  Someone Like You ", " Adele ", lrclib, picker)
    assert lrclib.songs[0] == sl.NowPlaying("Someone Like You", "Adele")
    assert picker.calls[0][1] == "lời bài hát"
    assert result["lyrics_found"] is True and result["lyrics_source"] == "get"
    assert result["lyrics_chars"] == len("lời bài hát")
    assert result["colors"] == ["#1E3A8A", "#6B46C1", "#93C5FD"]
    assert result["category"] == "buon"
    json.dumps(result, ensure_ascii=False)  # in được ra JSON


def test_analyze_without_lrclib():
    picker = FakePicker()
    result = try_song.analyze("Happy", "", None, picker)
    assert result["lyrics_found"] is False and result["lyrics_source"] is None
    assert picker.calls[0][1] is None


def test_load_settings_defaults_and_override(tmp_path):
    cfg = try_song.load_settings(tmp_path / "khong_co.yaml")
    assert cfg["ollama"]["model"] == "qwen3:0.6b"
    assert cfg["lrclib"]["user_agent"] == try_song.DEFAULT_USER_AGENT

    path = tmp_path / "config.yaml"
    path.write_text('ollama: {model: "qwen3:1.7b"}\nlrclib: {user_agent: "X v1 (a@b.c)"}\n', encoding="utf-8")
    cfg = try_song.load_settings(path)
    assert cfg["ollama"]["model"] == "qwen3:1.7b"
    assert cfg["ollama"]["num_ctx"] == 4096  # giá trị mặc định vẫn giữ
    assert cfg["lrclib"]["user_agent"] == "X v1 (a@b.c)"


def test_example_config_is_accepted():
    cfg = try_song.load_settings(ROOT / "config.example.yaml")
    assert cfg["lrclib"]["user_agent"].startswith("SongLights")


def test_load_settings_reads_palettes(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text('palettes: {buon: [["#000001", "#000002", "#000003"]]}\n', encoding="utf-8")
    cfg = try_song.load_settings(path)
    assert cfg["palettes"]["buon"] == [["#000001", "#000002", "#000003"]]
