#!/usr/bin/env python3
"""Thử nhanh: nhập tên bài hát -> tìm lời trên LRCLIB -> Qwen3 chọn 3 màu -> in JSON.

Không cần HomePod hay MQTT, chỉ cần Ollama đang chạy và Pi có Internet.

Cách dùng:
    python3 try_song.py                              # hỏi tên bài liên tục, Enter để thoát
    python3 try_song.py "Someone Like You" -a Adele  # chạy một bài rồi thoát
    python3 try_song.py "Happy" -a "Pharrell Williams" --no-lyrics   # bỏ qua lời, so sánh kết quả

Nếu có config.yaml, script dùng các mục `lrclib` và `ollama` trong đó; nếu không thì dùng mặc định.
"""
from __future__ import annotations

import argparse
import copy
import json
import logging
import sys
import time
from pathlib import Path
from typing import Any, Optional

import requests
import yaml

import song_lights as sl

DEFAULT_USER_AGENT = f"SongLights-try v{sl.__version__} (https://github.com/lehungmt94/song-lights)"


def load_settings(path: str | Path) -> dict[str, Any]:
    """Lấy mục lrclib/ollama từ config.yaml (nếu có), còn lại dùng mặc định."""
    cfg = {
        "lrclib": copy.deepcopy(sl.DEFAULT_CONFIG["lrclib"]),
        "ollama": copy.deepcopy(sl.DEFAULT_CONFIG["ollama"]),
    }
    path = Path(path)
    palettes = None
    if path.exists():
        with path.open(encoding="utf-8") as f:
            user_cfg = yaml.safe_load(f) or {}
        if isinstance(user_cfg, dict):
            for section in ("lrclib", "ollama"):
                if isinstance(user_cfg.get(section), dict):
                    cfg[section].update(user_cfg[section])
            palettes = user_cfg.get("palettes")
    cfg["palettes"] = sl.build_palettes(palettes)
    if not str(cfg["lrclib"].get("user_agent") or "").strip():
        cfg["lrclib"]["user_agent"] = DEFAULT_USER_AGENT
    return cfg


def analyze(
    title: str,
    artist: str,
    lrclib: Optional[sl.LrclibClient],
    picker: sl.ColorPicker,
) -> dict[str, Any]:
    """Tìm lời (nếu có lrclib) rồi hỏi model 3 màu. Trả về dict để in ra JSON."""
    song = sl.NowPlaying(title=title.strip(), artist=artist.strip())

    started = time.monotonic()
    lyrics = lrclib.fetch(song) if lrclib else sl.LyricsResult()
    lrclib_seconds = time.monotonic() - started

    started = time.monotonic()
    choice = picker.pick(song, lyrics.lyrics, lyrics.instrumental)
    ollama_seconds = time.monotonic() - started

    return {
        "title": song.title,
        "artist": song.artist,
        "lyrics_found": bool(lyrics.lyrics),
        "lyrics_source": lyrics.source or None,  # "get", "search" hoặc null
        "lyrics_chars": len(lyrics.lyrics) if lyrics.lyrics else 0,
        "instrumental": lyrics.instrumental,
        "mood": choice.mood,
        "category": choice.category,
        "colors": choice.colors,
        "seconds": {"lrclib": round(lrclib_seconds, 1), "ollama": round(ollama_seconds, 1)},
    }


def run_one(title: str, artist: str, lrclib, picker, ollama_url: str, model: str) -> bool:
    """Chạy một bài, in JSON. Trả về False nếu lỗi."""
    if not title.strip():
        print("Cần nhập tên bài hát.", file=sys.stderr)
        return False
    try:
        result = analyze(title, artist, lrclib, picker)
    except requests.ConnectionError:
        print(
            f"Không kết nối được Ollama ở {ollama_url}. Kiểm tra: systemctl status ollama",
            file=sys.stderr,
        )
        return False
    except requests.HTTPError as exc:
        if exc.response is not None and exc.response.status_code == 404:
            print(f"Ollama chưa có model {model}. Chạy: ollama pull {model}", file=sys.stderr)
        else:
            print(f"Ollama báo lỗi: {exc}", file=sys.stderr)
        return False
    except requests.Timeout:
        print("Ollama trả lời quá lâu (timeout). Thử lại hoặc giảm max_lyrics_chars.", file=sys.stderr)
        return False
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return True


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Nhập tên bài hát, in ra JSON 3 mã màu.")
    parser.add_argument("title", nargs="?", help="tên bài hát (bỏ trống để nhập liên tục)")
    parser.add_argument("-a", "--artist", default="", help="ca sĩ (giúp tìm đúng lời hơn)")
    parser.add_argument("--config", default="config.yaml", help="file cấu hình (không bắt buộc)")
    parser.add_argument("--no-lyrics", action="store_true", help="không tìm lời, chỉ đoán theo tên bài")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(message)s")

    try:
        cfg = load_settings(args.config)
    except sl.ConfigError as exc:
        print(f"Lỗi cấu hình: {exc}", file=sys.stderr)
        return 2
    lrclib = None if args.no_lyrics else sl.LrclibClient(cfg["lrclib"])
    picker = sl.ColorPicker(cfg["ollama"], palettes=cfg["palettes"])
    ollama_url, model = cfg["ollama"]["url"], cfg["ollama"]["model"]

    if args.title:
        ok = run_one(args.title, args.artist, lrclib, picker, ollama_url, model)
        return 0 if ok else 1

    print(f"Model: {model}. Nhập tên bài hát (Enter ở dòng tên bài để thoát).")
    while True:
        try:
            title = input("\nTên bài hát: ").strip()
            if not title:
                return 0
            artist = input("Ca sĩ (có thể bỏ trống): ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        print("Đang tìm lời và chọn màu...", file=sys.stderr)
        run_one(title, artist, lrclib, picker, ollama_url, model)


if __name__ == "__main__":
    sys.exit(main())
