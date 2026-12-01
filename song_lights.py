#!/usr/bin/env python3
"""Song Lights: đèn đổi màu theo bài hát đang phát trên HomePod.

Luồng xử lý (xem README.md):
    HomePod (pyatv) -> LRCLIB (lời bài hát) -> Ollama qwen3:0.6b (3 màu) -> Zigbee2MQTT (3 đèn)
"""
from __future__ import annotations

import argparse
import asyncio
import copy
import hashlib
import json
import logging
import os
import random
import re
import signal
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

import requests
import yaml

__version__ = "1.0.0"

log = logging.getLogger("song_lights")

# ---------------------------------------------------------------------------
# Cấu hình
# ---------------------------------------------------------------------------

DEFAULT_CONFIG: dict[str, Any] = {
    "homepod": {
        "name": "",
        "id": "",
        "poll_interval": 180,
    },
    "lrclib": {
        "base_url": "https://lrclib.net",
        "user_agent": "",
        "retry_missing_hours": 24,
        "timeout": 15,
    },
    "ollama": {
        "url": "http://localhost:11434",
        "model": "qwen3:0.6b",
        "num_ctx": 4096,
        "max_lyrics_chars": 3000,
        "temperature": 0.3,
        "keep_alive": "10m",
        "timeout": 180,
    },
    "mqtt": {
        "host": "localhost",
        "port": 1883,
        "username": "",
        "password": "",
        "base_topic": "zigbee2mqtt",
        "client_id": "song-lights",
    },
    "lights": [],
    "palettes": {},  # tuỳ chọn: thay bảng màu của từng nhóm cảm xúc
    "cache_file": "song_colors_cache.json",
}

NUM_COLORS = 3
DEFAULT_BRIGHTNESS = 200
DEFAULT_TRANSITION = 2


class ConfigError(Exception):
    """File cấu hình sai hoặc thiếu."""


def _deep_merge(base: dict, override: dict) -> dict:
    result = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


@dataclass(frozen=True)
class LightSlot:
    """Một vị trí đèn trong config, ứng với một màu (1, 2 hoặc 3)."""

    position: int
    friendly_name: str
    brightness: int = DEFAULT_BRIGHTNESS
    transition: float = DEFAULT_TRANSITION


def normalize_lights(raw: Any) -> list[Optional[LightSlot]]:
    """Chuyển mục `lights` trong config thành đúng 3 vị trí.

    Vị trí nào để trống (friendly_name rỗng, null, hoặc không khai báo) sẽ là None,
    tức là màu ở vị trí đó bị bỏ qua.
    """
    slots: list[Optional[LightSlot]] = [None] * NUM_COLORS
    if raw is None:
        return slots
    if not isinstance(raw, list):
        raise ConfigError("`lights` phải là một danh sách (tối đa 3 đèn).")
    if len(raw) > NUM_COLORS:
        log.warning("`lights` có %d mục, chỉ dùng %d mục đầu.", len(raw), NUM_COLORS)

    for index, item in enumerate(raw[:NUM_COLORS]):
        if item is None:
            continue
        if isinstance(item, str):
            item = {"friendly_name": item}
        if not isinstance(item, dict):
            raise ConfigError(f"lights[{index}] phải là tên đèn hoặc một mục có `friendly_name`.")
        name = str(item.get("friendly_name") or "").strip()
        if not name:
            continue
        try:
            brightness = int(item.get("brightness", DEFAULT_BRIGHTNESS))
            transition = float(item.get("transition", DEFAULT_TRANSITION))
        except (TypeError, ValueError) as exc:
            raise ConfigError(f"lights[{index}]: brightness/transition phải là số.") from exc
        slots[index] = LightSlot(
            position=index + 1,
            friendly_name=name,
            brightness=max(0, min(254, brightness)),
            transition=max(0.0, transition),
        )
    return slots


def load_config(path: str | Path) -> dict[str, Any]:
    """Đọc config.yaml, ghép với giá trị mặc định và kiểm tra các mục bắt buộc."""
    path = Path(path)
    try:
        with path.open(encoding="utf-8") as f:
            user_cfg = yaml.safe_load(f) or {}
    except FileNotFoundError as exc:
        raise ConfigError(
            f"Không tìm thấy {path}. Hãy chép config.example.yaml thành config.yaml rồi chỉnh sửa."
        ) from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path} không đúng cú pháp YAML: {exc}") from exc
    if not isinstance(user_cfg, dict):
        raise ConfigError(f"{path} phải là một bảng YAML (key: value).")

    cfg = _deep_merge(DEFAULT_CONFIG, user_cfg)

    homepod = cfg["homepod"]
    if not str(homepod.get("id") or "").strip() and not str(homepod.get("name") or "").strip():
        raise ConfigError("Cần khai báo `homepod.name` hoặc `homepod.id` (xem `atvremote scan`).")
    try:
        homepod["poll_interval"] = max(5, int(homepod["poll_interval"]))
    except (TypeError, ValueError) as exc:
        raise ConfigError("`homepod.poll_interval` phải là số giây.") from exc

    if not str(cfg["lrclib"].get("user_agent") or "").strip():
        raise ConfigError(
            "LRCLIB yêu cầu `lrclib.user_agent` gồm tên app, phiên bản và link dự án hoặc email, "
            'ví dụ: "SongLights v1.0 (https://github.com/lehungmt94/song-lights)".'
        )

    cfg["lights"] = normalize_lights(cfg.get("lights"))
    cfg["palettes"] = build_palettes(cfg.get("palettes"))
    return cfg


# ---------------------------------------------------------------------------
# Kiểu dữ liệu chung
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NowPlaying:
    title: str
    artist: str = ""
    album: str = ""
    duration: Optional[float] = None  # giây

    @property
    def key(self) -> str:
        """Khoá dùng cho cache và để nhận ra bài đã xử lý."""
        return f"{self.title.strip().casefold()}|{self.artist.strip().casefold()}"

    def label(self) -> str:
        return f"{self.title} — {self.artist}" if self.artist else self.title


@dataclass(frozen=True)
class LyricsResult:
    lyrics: Optional[str] = None
    instrumental: bool = False
    source: str = ""  # "get", "search" hoặc "" nếu không tìm thấy


# ---------------------------------------------------------------------------
# 1. HomePod (pyatv)
# ---------------------------------------------------------------------------


class HomePodError(Exception):
    pass


class HomePod:
    """Đọc thông tin "Đang phát" từ HomePod qua pyatv.

    Dùng chung file thông tin ghép đôi (~/.pyatv.conf) với lệnh `atvremote`.
    """

    def __init__(self, cfg: dict[str, Any]):
        self.identifier = str(cfg.get("id") or "").strip()
        self.name = str(cfg.get("name") or "").strip()
        self._atv = None
        self._storage = None

    async def _connect(self) -> None:
        import pyatv
        from pyatv.storage.file_storage import FileStorage

        loop = asyncio.get_running_loop()
        if self._storage is None:
            self._storage = FileStorage.default_storage(loop)
            await self._storage.load()

        if self.identifier:
            configs = await pyatv.scan(loop, identifier=self.identifier, storage=self._storage)
        else:
            configs = await pyatv.scan(loop, storage=self._storage)
            configs = [c for c in configs if c.name == self.name]
        if not configs:
            raise HomePodError(
                f"Không tìm thấy HomePod '{self.identifier or self.name}'. Kiểm tra bằng `atvremote scan`."
            )

        self._atv = await pyatv.connect(configs[0], loop, storage=self._storage)
        log.info("Đã kết nối HomePod: %s", configs[0].name)

    async def now_playing(self) -> Optional[NowPlaying]:
        """Trả về bài đang phát, hoặc None nếu HomePod đang dừng / không phát nhạc."""
        from pyatv.const import DeviceState

        if self._atv is None:
            await self._connect()
        try:
            playing = await self._atv.metadata.playing()
        except Exception:
            # Mất kết nối: đóng lại, lượt sau sẽ kết nối lại.
            await self.close()
            raise

        if playing.device_state != DeviceState.Playing:
            return None
        title = (playing.title or "").strip()
        if not title:
            return None
        return NowPlaying(
            title=title,
            artist=(playing.artist or "").strip(),
            album=(playing.album or "").strip(),
            duration=playing.total_time,
        )

    async def close(self) -> None:
        if self._atv is not None:
            tasks = self._atv.close()
            self._atv = None
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)


# ---------------------------------------------------------------------------
# 2. LRCLIB
# ---------------------------------------------------------------------------


def _retry_after_seconds(value: Optional[str], default: float = 5.0) -> float:
    try:
        seconds = float(value) if value is not None else default
    except ValueError:
        seconds = default
    return max(1.0, min(seconds, 300.0))


def _parse_record(record: dict[str, Any], source: str) -> Optional[LyricsResult]:
    if record.get("instrumental"):
        return LyricsResult(lyrics=None, instrumental=True, source=source)
    lyrics = record.get("plainLyrics")
    if isinstance(lyrics, str) and lyrics.strip():
        return LyricsResult(lyrics=lyrics, source=source)
    return None


def pick_best_record(records: list[Any], duration: Optional[int]) -> LyricsResult:
    """Chọn bản có lời trong kết quả /api/search, ưu tiên thời lượng gần nhất."""
    candidates = [
        r for r in records
        if isinstance(r, dict) and isinstance(r.get("plainLyrics"), str) and r["plainLyrics"].strip()
    ]
    if candidates:
        if duration:
            def distance(rec: dict[str, Any]) -> float:
                d = rec.get("duration")
                return abs(float(d) - duration) if isinstance(d, (int, float)) else float("inf")

            candidates.sort(key=distance)
        return LyricsResult(lyrics=candidates[0]["plainLyrics"], source="search")
    if any(isinstance(r, dict) and r.get("instrumental") for r in records):
        return LyricsResult(instrumental=True, source="search")
    return LyricsResult()


class LrclibClient:
    """Lấy lời bài hát theo https://lrclib.net/docs."""

    MAX_ATTEMPTS = 3

    def __init__(
        self,
        cfg: dict[str, Any],
        session: Optional[requests.Session] = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.base_url = str(cfg["base_url"]).rstrip("/")
        self.timeout = float(cfg.get("timeout", 15))
        self.session = session or requests.Session()
        self.session.headers["User-Agent"] = cfg["user_agent"]
        self._sleep = sleep

    def _get(self, path: str, params: dict[str, Any]) -> tuple[Optional[int], Any]:
        """GET có xử lý 429/503 theo Retry-After. Trả về (mã HTTP, JSON hoặc None)."""
        for attempt in range(1, self.MAX_ATTEMPTS + 1):
            try:
                resp = self.session.get(self.base_url + path, params=params, timeout=self.timeout)
            except requests.RequestException as exc:
                log.warning("LRCLIB không phản hồi (%s), lần %d/%d.", exc, attempt, self.MAX_ATTEMPTS)
                if attempt == self.MAX_ATTEMPTS:
                    return None, None
                self._sleep(2.0 * attempt)
                continue

            if resp.status_code in (429, 503):
                delay = _retry_after_seconds(resp.headers.get("Retry-After"))
                delay += random.uniform(0, delay * 0.3)  # jitter tới 30% như tài liệu khuyên
                if attempt == self.MAX_ATTEMPTS:
                    log.warning("LRCLIB trả %d, bỏ qua lần này.", resp.status_code)
                    return resp.status_code, None
                log.warning("LRCLIB trả %d, chờ %.1f giây rồi thử lại.", resp.status_code, delay)
                self._sleep(delay)
                continue

            # Chỉ đọc JSON khi đúng mã 200 và đúng Content-Type.
            if resp.status_code == 200 and "json" in resp.headers.get("Content-Type", ""):
                try:
                    return 200, resp.json()
                except ValueError:
                    return 200, None
            if resp.status_code not in (200, 404):
                log.warning("LRCLIB trả %d cho %s.", resp.status_code, path)
            return resp.status_code, None
        return None, None

    def fetch(self, song: NowPlaying) -> LyricsResult:
        duration = round(song.duration) if song.duration else None
        if duration is not None and not 1 <= duration <= 3600:
            duration = None

        # Bước 1: /api/get (cần cả tên bài và ca sĩ).
        if song.artist:
            params: dict[str, Any] = {"track_name": song.title, "artist_name": song.artist}
            if song.album:
                params["album_name"] = song.album
            if duration:
                params["duration"] = duration
            status, data = self._get("/api/get", params)
            if status == 200 and isinstance(data, dict):
                result = _parse_record(data, "get")
                if result:
                    return result

        # Bước 2: /api/search.
        params = {"track_name": song.title}
        if song.artist:
            params["artist_name"] = song.artist
        status, data = self._get("/api/search", params)
        if status == 200 and isinstance(data, list):
            return pick_best_record(data, duration)
        return LyricsResult()


# ---------------------------------------------------------------------------
# 3. Chọn màu (Ollama + Qwen3)
# ---------------------------------------------------------------------------

HEX_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
FALLBACK_COLORS = ["#FFB347", "#FF6F61", "#6A5ACD"]

# Model nhỏ (0.6B) tự nghĩ mã màu rất kém: nó hay chép nguyên màu trong ví dụ.
# Vì vậy model chỉ chọn NHÓM CẢM XÚC; màu lấy từ bảng màu dưới đây.
# Mỗi nhóm có vài bộ 3 màu, bài nào dùng bộ nào được chọn cố định theo tên bài,
# nên hai bài cùng nhóm vẫn có thể ra màu khác nhau.
MOOD_CATEGORIES: dict[str, dict[str, Any]] = {
    "buon": {
        "desc": "buồn, chia tay, cô đơn, tiếc nuối, đau lòng",
        "palettes": [
            ["#1E3A8A", "#4C1D95", "#60A5FA"],
            ["#0F172A", "#3730A3", "#7DD3FC"],
            ["#312E81", "#6B21A8", "#93C5FD"],
        ],
    },
    "lang_man": {
        "desc": "yêu đương, lãng mạn, ngọt ngào, nhớ nhung người yêu",
        "palettes": [
            ["#FF69B4", "#FFB6C1", "#C026D3"],
            ["#E11D48", "#F9A8D4", "#A855F7"],
            ["#FB7185", "#FDE68A", "#DB2777"],
        ],
    },
    "vui_tuoi": {
        "desc": "vui vẻ, sôi động, nhảy múa, hạnh phúc, tiệc tùng",
        "palettes": [
            ["#FFD700", "#FF8C00", "#FF69B4"],
            ["#FACC15", "#22D3EE", "#F472B6"],
            ["#F97316", "#FDE047", "#A3E635"],
        ],
    },
    "hy_vong": {
        "desc": "hy vọng, tự do, tuổi trẻ, ước mơ, tươi sáng, rực rỡ",
        "palettes": [
            ["#38BDF8", "#FACC15", "#34D399"],
            ["#0EA5E9", "#FB923C", "#A7F3D0"],
            ["#22D3EE", "#FDE047", "#F472B6"],
        ],
    },
    "nhe_nhang": {
        "desc": "nhẹ nhàng, thư giãn, bình yên, êm đềm",
        "palettes": [
            ["#86EFAC", "#5EEAD4", "#FEF3C7"],
            ["#A7F3D0", "#BAE6FD", "#FDE68A"],
            ["#99F6E4", "#D9F99D", "#E0F2FE"],
        ],
    },
    "hoai_niem": {
        "desc": "hoài niệm, kỷ niệm, quê hương, mùa thu, giao mùa",
        "palettes": [
            ["#D97706", "#B45309", "#FDE68A"],
            ["#C2410C", "#FCD34D", "#A16207"],
            ["#92400E", "#F59E0B", "#FEF3C7"],
        ],
    },
    "manh_me": {
        "desc": "mạnh mẽ, rock, giận dữ, quyết tâm, chiến đấu",
        "palettes": [
            ["#DC2626", "#EA580C", "#FFFFFF"],
            ["#B91C1C", "#F59E0B", "#F8FAFC"],
            ["#991B1B", "#F97316", "#FDE047"],
        ],
    },
    "huyen_ao": {
        "desc": "huyền ảo, mơ màng, bí ẩn, đêm khuya",
        "palettes": [
            ["#7C3AED", "#0EA5E9", "#EC4899"],
            ["#4C1D95", "#06B6D4", "#A78BFA"],
            ["#581C87", "#2563EB", "#F0ABFC"],
        ],
    },
    "le_hoi": {
        "desc": "Giáng sinh, Tết, lễ hội, mừng năm mới",
        "palettes": [
            ["#DC2626", "#16A34A", "#FACC15"],
            ["#B91C1C", "#FDE047", "#F59E0B"],
            ["#E11D48", "#22C55E", "#FFFFFF"],
        ],
    },
}
DEFAULT_CATEGORY = "nhe_nhang"

COLOR_SCHEMA = {
    "type": "object",
    "properties": {
        "mood": {"type": "string"},
        "category": {"type": "string", "enum": list(MOOD_CATEGORIES)},
    },
    "required": ["mood", "category"],
}

SYSTEM_PROMPT = (
    "Bạn phân loại cảm xúc của bài hát để chọn màu đèn.\n"
    "Đọc tên bài và lời bài hát (nhất là điệp khúc), rồi trả về JSON:\n"
    '{"mood": "<mô tả cảm xúc ngắn gọn, tiếng Việt>", "category": "<một mã nhóm bên dưới>"}\n'
    "Các nhóm:\n"
    + "\n".join(f"- {code}: {info['desc']}" for code, info in MOOD_CATEGORIES.items())
    + "\nChọn nhóm khớp nhất với ý nghĩa của lời bài hát, không chỉ dựa vào tên bài."
    "\nChỉ trả JSON, không giải thích."
)


@dataclass(frozen=True)
class ColorChoice:
    mood: str
    category: str
    colors: list[str]


def sanitize_colors(colors: Any) -> list[str]:
    """Giữ các mã #RRGGBB hợp lệ, bù màu dự phòng cho đủ 3 màu."""
    valid: list[str] = []
    if isinstance(colors, list):
        for color in colors:
            if not isinstance(color, str):
                continue
            color = color.strip()
            if re.fullmatch(r"[0-9A-Fa-f]{6}", color):
                color = "#" + color
            if HEX_RE.match(color):
                valid.append(color.upper())
    while len(valid) < NUM_COLORS:
        valid.append(FALLBACK_COLORS[len(valid)])
    return valid[:NUM_COLORS]


def build_palettes(overrides: Any = None) -> dict[str, list[list[str]]]:
    """Bảng màu mặc định, thay bằng mục `palettes` trong config nếu có."""
    palettes = {code: [list(p) for p in info["palettes"]] for code, info in MOOD_CATEGORIES.items()}
    if not overrides:
        return palettes
    if not isinstance(overrides, dict):
        raise ConfigError("`palettes` phải là bảng: mã nhóm -> danh sách các bộ 3 màu.")
    for code, palette_list in overrides.items():
        if code not in MOOD_CATEGORIES:
            raise ConfigError(
                f"palettes: không có nhóm '{code}'. Các nhóm: {', '.join(MOOD_CATEGORIES)}."
            )
        if not isinstance(palette_list, list) or not palette_list:
            raise ConfigError(f"palettes.{code} phải là danh sách có ít nhất một bộ 3 màu.")
        cleaned = []
        for palette in palette_list:
            if (
                not isinstance(palette, list)
                or len(palette) != NUM_COLORS
                or not all(isinstance(c, str) and HEX_RE.match(c.strip()) for c in palette)
            ):
                raise ConfigError(f"palettes.{code}: mỗi bộ phải có đúng 3 mã dạng \"#RRGGBB\".")
            cleaned.append([c.strip().upper() for c in palette])
        palettes[code] = cleaned
    return palettes


def choose_palette(category: str, song_key: str, palettes: dict[str, list[list[str]]]) -> list[str]:
    """Chọn một bộ màu của nhóm, cố định theo bài (cùng bài luôn ra cùng màu)."""
    options = palettes.get(category) or palettes[DEFAULT_CATEGORY]
    index = int(hashlib.md5(song_key.encode("utf-8")).hexdigest(), 16) % len(options)
    return list(options[index])


def guess_category(text: str) -> Optional[str]:
    """Đoán nhóm từ chữ mô tả cảm xúc, dùng khi model trả về nhóm không hợp lệ."""
    text = (text or "").casefold()
    for code, info in MOOD_CATEGORIES.items():
        if any(word.strip().casefold() in text for word in info["desc"].split(",")):
            return code
    return None


def build_messages(
    song: NowPlaying, lyrics: Optional[str], instrumental: bool, max_chars: int
) -> list[dict[str, str]]:
    text = f"Bài hát: {song.title}"
    if song.artist:
        text += f" - {song.artist}"
    if lyrics:
        text += "\nLời bài hát:\n" + lyrics.strip()[:max_chars]
    elif instrumental:
        text += "\n(Nhạc không lời. Hãy đoán cảm xúc theo tên bài và nghệ sĩ.)"
    else:
        text += "\n(Không có lời. Hãy đoán cảm xúc theo tên bài và ca sĩ.)"
    text += " /no_think"
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": text},
    ]


class ColorPicker:
    def __init__(
        self,
        cfg: dict[str, Any],
        session: Optional[requests.Session] = None,
        palettes: Optional[dict[str, list[list[str]]]] = None,
    ):
        self.cfg = cfg
        self.url = str(cfg["url"]).rstrip("/") + "/api/chat"
        self.session = session or requests.Session()
        self.palettes = palettes or build_palettes()

    def colors_for(self, category: str, song: NowPlaying) -> list[str]:
        return choose_palette(category, song.key, self.palettes)

    def pick(self, song: NowPlaying, lyrics: Optional[str], instrumental: bool = False) -> ColorChoice:
        payload = {
            "model": self.cfg["model"],
            "messages": build_messages(song, lyrics, instrumental, int(self.cfg["max_lyrics_chars"])),
            "format": COLOR_SCHEMA,
            "think": False,
            "stream": False,
            "keep_alive": self.cfg["keep_alive"],
            "options": {
                "temperature": float(self.cfg["temperature"]),
                "num_ctx": int(self.cfg["num_ctx"]),
            },
        }
        resp = self.session.post(self.url, json=payload, timeout=float(self.cfg["timeout"]))
        resp.raise_for_status()
        content = resp.json().get("message", {}).get("content", "")
        try:
            data = json.loads(content)
        except ValueError:
            log.warning("Model trả về không phải JSON: %r", content[:200])
            data = {}
        if not isinstance(data, dict):
            data = {}

        mood = str(data.get("mood") or "không rõ").strip()[:60]
        category = data.get("category")
        if category not in MOOD_CATEGORIES:
            guessed = guess_category(mood) or DEFAULT_CATEGORY
            log.warning("Model trả nhóm không hợp lệ (%r), dùng nhóm '%s'.", category, guessed)
            category = guessed
        return ColorChoice(mood=mood, category=category, colors=self.colors_for(category, song))


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------


class ColorCache:
    """Lưu màu đã chọn cho từng bài.

    - Màu chọn từ lời bài hát (hoặc bài nhạc không lời) được giữ vĩnh viễn.
    - Màu đoán theo tên bài (vì chưa có lời) chỉ giữ `retry_hours` giờ,
      vì LRCLIB có thể bổ sung lời sau.
    """

    VERSION = 2

    def __init__(self, path: str | Path, retry_hours: float, now: Callable[[], float] = time.time):
        self.path = Path(path)
        self.retry_seconds = float(retry_hours) * 3600
        self._now = now
        self.data: dict[str, dict[str, Any]] = self._load()

    def _load(self) -> dict[str, dict[str, Any]]:
        try:
            with self.path.open(encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            log.warning("Không đọc được cache %s (%s), bắt đầu cache mới.", self.path, exc)
            return {}

    def get(self, key: str) -> Optional[dict[str, Any]]:
        entry = self.data.get(key)
        if not isinstance(entry, dict):
            return None
        # Cache kiểu cũ (lưu thẳng mã màu) bị bỏ qua để phân tích lại theo nhóm cảm xúc.
        if entry.get("v") != self.VERSION or entry.get("category") not in MOOD_CATEGORIES:
            return None
        if entry.get("from_lyrics") or entry.get("instrumental"):
            return entry
        if self._now() - float(entry.get("created", 0)) < self.retry_seconds:
            return entry
        return None

    def put(self, key: str, mood: str, category: str, from_lyrics: bool, instrumental: bool) -> None:
        # Chỉ lưu nhóm cảm xúc; màu tính lại từ bảng màu mỗi lần,
        # nên sửa `palettes` trong config là có hiệu lực ngay.
        self.data[key] = {
            "v": self.VERSION,
            "mood": mood,
            "category": category,
            "from_lyrics": from_lyrics,
            "instrumental": instrumental,
            "created": self._now(),
        }
        self._save()

    def _save(self) -> None:
        directory = self.path.parent if str(self.path.parent) else Path(".")
        directory.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".cache-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)
        except OSError as exc:
            log.warning("Không ghi được cache %s: %s", self.path, exc)
            try:
                os.unlink(tmp)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# 4. Đèn (Zigbee2MQTT)
# ---------------------------------------------------------------------------


def build_payload(slot: LightSlot, color: str) -> dict[str, Any]:
    return {
        "state": "ON",
        "color": {"hex": color},
        "brightness": slot.brightness,
        "transition": slot.transition,
    }


def plan_lights(
    slots: list[Optional[LightSlot]], colors: list[str]
) -> list[tuple[int, Optional[LightSlot], str]]:
    """Ghép màu thứ i với đèn thứ i. Đèn None nghĩa là bỏ qua màu đó."""
    return [(i + 1, slots[i] if i < len(slots) else None, color) for i, color in enumerate(colors)]


class LightController:
    def __init__(self, cfg: dict[str, Any], dry_run: bool = False):
        self.cfg = cfg
        self.dry_run = dry_run
        self.base_topic = str(cfg["base_topic"]).strip("/")
        self._client = None

    def connect(self) -> None:
        if self.dry_run:
            return
        import paho.mqtt.client as mqtt

        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=str(self.cfg["client_id"]))
        if self.cfg.get("username"):
            client.username_pw_set(str(self.cfg["username"]), str(self.cfg.get("password") or ""))
        host, port = str(self.cfg["host"]), int(self.cfg["port"])
        try:
            client.connect(host, port, keepalive=60)
        except OSError as exc:
            raise OSError(f"không kết nối được MQTT broker {host}:{port} ({exc})") from exc
        client.loop_start()  # tự kết nối lại nếu broker bị ngắt
        self._client = client
        log.info("Đã kết nối MQTT %s:%s", self.cfg["host"], self.cfg["port"])

    def apply(self, slots: list[Optional[LightSlot]], colors: list[str]) -> None:
        for position, slot, color in plan_lights(slots, colors):
            if slot is None:
                log.info("%-18s — bỏ qua %s", f"(vị trí {position} trống)", color)
                continue
            topic = f"{self.base_topic}/{slot.friendly_name}/set"
            payload = json.dumps(build_payload(slot, color))
            if self.dry_run or self._client is None:
                log.info("%-18s ← %s  [dry-run] %s %s", slot.friendly_name, color, topic, payload)
                continue
            self._client.publish(topic, payload, qos=1)
            log.info("%-18s ← %s", slot.friendly_name, color)

    def close(self) -> None:
        if self._client is not None:
            self._client.loop_stop()
            self._client.disconnect()
            self._client = None


# ---------------------------------------------------------------------------
# Ghép tất cả lại
# ---------------------------------------------------------------------------


class SongLights:
    def __init__(self, cfg: dict[str, Any], dry_run: bool = False, refresh: bool = False):
        self.cfg = cfg
        self.homepod = HomePod(cfg["homepod"])
        self.lrclib = LrclibClient(cfg["lrclib"])
        self.picker = ColorPicker(cfg["ollama"], palettes=cfg.get("palettes"))
        self.cache = ColorCache(cfg["cache_file"], cfg["lrclib"]["retry_missing_hours"])
        self.lights = LightController(cfg["mqtt"], dry_run=dry_run)
        self.refresh_pending = refresh
        self.last_key: Optional[str] = None

    async def process(self, song: NowPlaying, force_refresh: bool = False) -> None:
        entry = None if force_refresh else self.cache.get(song.key)
        if entry:
            category = entry["category"]
            choice = ColorChoice(entry["mood"], category, self.picker.colors_for(category, song))
            log.info("(lấy từ cache)")
        else:
            result = await asyncio.to_thread(self.lrclib.fetch, song)
            if result.lyrics:
                log.info("Đã lấy lời từ LRCLIB (%s ký tự)", f"{len(result.lyrics):,}".replace(",", "."))
            elif result.instrumental:
                log.info("Bài nhạc không lời, đoán theo tên bài.")
            else:
                log.info("Không tìm thấy lời, đoán theo tên bài.")
            choice = await asyncio.to_thread(
                self.picker.pick, song, result.lyrics, result.instrumental
            )
            self.cache.put(
                song.key, choice.mood, choice.category, bool(result.lyrics), result.instrumental
            )

        log.info("Cảm xúc: %s (nhóm %s)", choice.mood, choice.category)
        log.info("Màu: %s", " ".join(choice.colors))
        await asyncio.to_thread(self.lights.apply, self.cfg["lights"], choice.colors)

    async def tick(self) -> None:
        song = await self.homepod.now_playing()
        if song is None:
            log.info("HomePod không phát nhạc.")
            return
        if song.key == self.last_key and not self.refresh_pending:
            log.info("Vẫn bài cũ, không đổi màu.")
            return
        log.info("Đang phát: %s", song.label())
        await self.process(song, force_refresh=self.refresh_pending)
        self.refresh_pending = False
        self.last_key = song.key  # chỉ ghi nhận khi xử lý xong, lỗi thì lượt sau thử lại

    async def run(self, once: bool = False) -> None:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop.set)
            except (NotImplementedError, RuntimeError):
                pass

        self.lights.connect()
        interval = self.cfg["homepod"]["poll_interval"]
        try:
            while not stop.is_set():
                try:
                    await self.tick()
                except Exception as exc:  # không để một lỗi làm dừng cả chương trình
                    log.error("Lỗi: %s", exc)
                    log.debug("Chi tiết lỗi", exc_info=True)
                if once:
                    break
                try:
                    await asyncio.wait_for(stop.wait(), timeout=interval)
                except asyncio.TimeoutError:
                    pass
        finally:
            await self.homepod.close()
            self.lights.close()
            log.info("Đã dừng.")


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Đổi màu đèn theo bài hát đang phát trên HomePod.")
    parser.add_argument("--config", default="config.yaml", help="đường dẫn file cấu hình (mặc định config.yaml)")
    parser.add_argument("--dry-run", action="store_true", help="chỉ in màu, không điều khiển đèn")
    parser.add_argument("--once", action="store_true", help="kiểm tra một lần rồi thoát")
    parser.add_argument("--refresh", action="store_true", help="bỏ qua cache, phân tích lại bài đang phát")
    parser.add_argument("-v", "--verbose", action="store_true", help="in thêm log chi tiết")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="[%(asctime)s] %(message)s",
        datefmt="%H:%M:%S",
    )
    if not args.verbose:
        for noisy in ("pyatv", "urllib3", "asyncio"):
            logging.getLogger(noisy).setLevel(logging.WARNING)

    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        log.error("Lỗi cấu hình: %s", exc)
        return 2

    app = SongLights(cfg, dry_run=args.dry_run, refresh=args.refresh)
    try:
        asyncio.run(app.run(once=args.once))
    except OSError as exc:  # ví dụ không kết nối được MQTT broker
        log.error("Không khởi động được: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
