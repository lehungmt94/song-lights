# 🎵 Song Lights

Đèn trong nhà đổi màu theo bài hát đang phát trên HomePod.

Chương trình chạy trên Raspberry Pi và làm 4 việc:

1. **Hỏi HomePod** xem đang phát bài gì (tên bài và ca sĩ), **3 phút một lần**.
2. **Lấy lời bài hát** từ [LRCLIB](https://lrclib.net/docs).
3. **Đưa lời cho `qwen3:0.6b`** (chạy local qua Ollama) để chọn ra **3 màu** hợp với nội dung bài.
4. **Bật 3 đèn Zigbee** qua **Zigbee2MQTT**, mỗi đèn một màu. Đèn nào để trống trong file cấu hình thì bỏ qua màu tương ứng.

```
 HomePod ──(pyatv, 3 phút/lần)──► tên bài + ca sĩ
                                      │
                                      ▼
                         LRCLIB API ──► lời bài hát
                                      │
                                      ▼
                      Ollama qwen3:0.6b ──► ["#RRGGBB", "#RRGGBB", "#RRGGBB"]
                                      │
                                      ▼
                 MQTT ──► zigbee2mqtt/<đèn>/set ──► 💡 💡 💡
```

---

## Yêu cầu

| Thành phần | Ghi chú |
|---|---|
| Raspberry Pi 5 (khuyên dùng) hoặc Pi 4 | Pi 4 vẫn chạy được nhưng chậm hơn |
| Python 3.10+ | |
| [Ollama](https://ollama.com) và model `qwen3:0.6b` | Khoảng 0,5 GB RAM |
| HomePod / HomePod mini | Cùng mạng LAN với Pi |
| Zigbee2MQTT và MQTT broker (Mosquitto) | Đèn phải hỗ trợ màu (RGB / color_xy) |

---

## Cài đặt

```bash
# 1. Ollama và model
curl -fsSL https://ollama.com/install.sh | sh
ollama pull qwen3:0.6b

# 2. Tải mã nguồn
git clone https://github.com/lehungmt94/song-lights.git
cd song-lights

# 3. Thư viện Python
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 4. Tạo file cấu hình từ file mẫu
cp config.example.yaml config.yaml
```

`config.yaml` có thể chứa mật khẩu MQTT nên đã nằm trong `.gitignore` và không bị đẩy lên GitHub.

---

## Kết nối HomePod

Chương trình dùng [pyatv](https://pyatv.dev) để đọc thông tin "Đang phát" từ HomePod.

```bash
# Tìm HomePod trong mạng, ghi lại Name hoặc Identifier
atvremote scan
```

Nếu kết quả scan báo một giao thức cần ghép đôi (`Pairing: Mandatory`), hãy ghép đôi một lần:

```bash
atvremote --id <IDENTIFIER> --protocol airplay pair
```

pyatv tự lưu thông tin đăng nhập, những lần chạy sau không phải ghép lại.

Kiểm tra nhanh xem đã đọc được bài đang phát chưa:

```bash
atvremote --id <IDENTIFIER> playing
```

> Tên bài và ca sĩ chỉ có khi HomePod đang phát nhạc (Apple Music, AirPlay từ iPhone...). Với một số nguồn phát qua AirPlay, thông tin có thể bị thiếu.

---

## Cấu hình — `config.yaml`

Nội dung giống file mẫu `config.example.yaml`:

```yaml
homepod:
  name: "HomePod Phòng khách"   # tên hiển thị trong `atvremote scan`
  id: ""                        # (tùy chọn) Identifier; nếu có thì ưu tiên dùng id
  poll_interval: 180            # số giây giữa 2 lần kiểm tra (mặc định 3 phút)

lrclib:
  base_url: "https://lrclib.net"
  # BẮT BUỘC: tên app + phiên bản + link dự án hoặc email
  user_agent: "SongLights v1.0 (https://github.com/lehungmt94/song-lights)"
  retry_missing_hours: 24       # bài chưa có lời: thử lấy lại sau 24 giờ

ollama:
  url: "http://localhost:11434"
  model: "qwen3:0.6b"
  num_ctx: 4096                 # đủ chỗ cho lời bài hát dài
  max_lyrics_chars: 3000        # lời dài hơn sẽ bị cắt
  temperature: 0.3
  keep_alive: "10m"             # giữ model trong RAM giữa các lần kiểm tra

mqtt:
  host: "localhost"
  port: 1883
  username: ""
  password: ""
  base_topic: "zigbee2mqtt"     # trùng với base_topic trong Zigbee2MQTT

# 3 vị trí đèn ứng với 3 màu (màu 1, màu 2, màu 3).
# Để friendly_name trống ("") thì màu đó bị BỎ QUA.
lights:
  - friendly_name: "den_phong_khach"   # nhận màu 1
    brightness: 200                    # 0–254
    transition: 2                      # số giây chuyển màu
  - friendly_name: ""                  # trống → bỏ qua màu 2
  - friendly_name: "den_ban_lam_viec"  # nhận màu 3
    brightness: 150
    transition: 2

# (tùy chọn) đổi bảng màu của từng nhóm cảm xúc, xem mục "Chọn màu" bên dưới
# palettes:
#   buon:
#     - ["#000080", "#4B0082", "#87CEEB"]

cache_file: "song_colors_cache.json"
```

**Quy tắc ghép đèn với màu:**

- Thứ tự đèn trong `lights` chính là thứ tự màu mà model trả về: đèn thứ nhất nhận màu 1, và cứ thế tiếp tục.
- Nếu `friendly_name` để trống, hoặc vị trí đó bị xóa khỏi danh sách, thì màu ở vị trí đó không được gửi đi. Các đèn còn lại vẫn giữ đúng màu của mình.
- `friendly_name` phải trùng với tên thiết bị trong giao diện Zigbee2MQTT.
- `brightness` và `transition` có thể bỏ qua. Khi đó chương trình dùng 200 và 2.

---

## Chạy

```bash
python3 song_lights.py --config config.yaml
```

Các tùy chọn:

| Tùy chọn | Ý nghĩa |
|---|---|
| `--config <file>` | Đường dẫn file cấu hình (mặc định `config.yaml`) |
| `--dry-run` | Chỉ in màu ra màn hình, không điều khiển đèn |
| `--once` | Kiểm tra một lần rồi thoát, dùng khi thử nghiệm |
| `--refresh` | Bỏ qua cache, phân tích lại bài đang phát |
| `-v`, `--verbose` | In thêm log chi tiết (kể cả log của pyatv) |

Lần đầu nên chạy thử với `--once --dry-run` để kiểm tra HomePod, LRCLIB và Ollama trước khi điều khiển đèn thật:

```bash
python3 song_lights.py --once --dry-run
```

### Thử nhanh với một bài hát (không cần HomePod)

`try_song.py` nhận tên bài, tự tìm lời trên LRCLIB, hỏi Qwen3 rồi in kết quả dạng JSON. Script không điều khiển đèn.

```bash
python3 try_song.py                              # nhập tên bài liên tục, Enter để thoát
python3 try_song.py "Someone Like You" -a Adele  # chạy một bài rồi thoát
python3 try_song.py "Happy" --no-lyrics          # bỏ qua lời, chỉ đoán theo tên bài
```

```json
{
  "title": "Someone Like You",
  "artist": "Adele",
  "lyrics_found": true,
  "lyrics_source": "get",
  "lyrics_chars": 1789,
  "instrumental": false,
  "mood": "buồn, chia tay",
  "category": "buon",
  "colors": ["#1E3A8A", "#4C1D95", "#60A5FA"],
  "seconds": {"lrclib": 0.8, "ollama": 6.3}
}
```

Nếu có `config.yaml`, script dùng các mục `lrclib` và `ollama` trong đó. Không có file thì script dùng giá trị mặc định.

### Ví dụ kết quả của `song_lights.py`

```
[09:30:00] Đang phát: Nơi này có anh — Sơn Tùng M-TP
[09:30:01] Đã lấy lời từ LRCLIB (1.842 ký tự)
[09:30:09] Cảm xúc: lãng mạn, ngọt ngào
[09:30:09] Màu: #FF69B4 #FFB6C1 #9370DB
[09:30:09] den_phong_khach   ← #FF69B4
[09:30:09] (vị trí 2 trống)  — bỏ qua #FFB6C1
[09:30:09] den_ban_lam_viec  ← #9370DB
[09:33:00] Vẫn bài cũ, không đổi màu.
```

---

## Cách hoạt động chi tiết

### 1. Lấy bài đang phát (HomePod)
- Cứ `poll_interval` giây (mặc định 180), chương trình đọc `title`, `artist`, `album` và `total_time` (thời lượng bài) từ HomePod. Album và thời lượng giúp LRCLIB tìm đúng bài hơn.
- Nếu HomePod đang dừng hoặc không phát gì thì chương trình bỏ qua lượt đó.
- Nếu vẫn là bài vừa xử lý thì đèn giữ nguyên màu, không gọi lại model.

> Vì 3 phút mới kiểm tra một lần, đèn có thể đổi màu chậm tới 3 phút sau khi chuyển bài, và bài ngắn hơn 3 phút có thể bị bỏ qua. Muốn phản hồi nhanh hơn thì giảm `poll_interval`, ví dụ 30.

### 2. Lấy lời bài hát (LRCLIB)
Theo [tài liệu API của LRCLIB](https://lrclib.net/docs). Không cần API key.

**Bước 1: tìm chính xác bằng `GET /api/get`.**

```
GET /api/get?track_name=<tên bài>&artist_name=<ca sĩ>&album_name=<album>&duration=<giây>
```

- `track_name` và `artist_name` là bắt buộc. `album_name` và `duration` không bắt buộc nhưng giúp khớp đúng bài hơn.
- Khi có `duration`, LRCLIB chỉ trả lời nếu thời lượng lệch không quá **±2 giây**. Giá trị phải nằm trong khoảng 1–3600 giây; thời lượng ngoài khoảng này (ví dụ radio phát liên tục) thì không gửi.

**Bước 2: nếu bước 1 trả về `404 TrackNotFound`, tìm rộng hơn bằng `GET /api/search`.**

```
GET /api/search?track_name=<tên bài>&artist_name=<ca sĩ>
```

- API trả về tối đa 20 kết quả. Chương trình chọn bản có `plainLyrics`, ưu tiên bản có `duration` gần với bài đang phát nhất.

**Đọc kết quả:**
- Lấy trường `plainLyrics` (lời không có mốc thời gian).
- Nếu `instrumental: true` thì bài không có lời (`plainLyrics` là `null`). Khi đó, hoặc khi không tìm thấy lời, model chỉ đoán theo tên bài và ca sĩ.

**Cache và thử lại:**
- Kết quả phân tích từ lời bài hát được lưu vĩnh viễn trong cache.
- Kết quả đoán theo tên bài (vì thiếu lời) chỉ được giữ `retry_missing_hours` giờ. Theo tài liệu, LRCLIB có thể tự tìm lời cho bài còn thiếu ở chế độ nền, nên lần sau có thể đã có lời.

**Gọi API cho đúng quy định:**
- **Luôn gửi `User-Agent`** gồm tên app, phiên bản và link dự án hoặc email, ví dụ `SongLights v1.0 (https://github.com/lehungmt94/song-lights)`. Đây là yêu cầu bắt buộc của LRCLIB.
- Gọi lần lượt từng request, không gọi song song. Với tối đa 2 request mỗi 3 phút, chương trình nằm rất xa giới hạn khoảng 90 request/phút dành cho client có `User-Agent`.
- Khi gặp **`429 RateLimitExceeded`** hoặc **`503 ServerOverloaded`**, chờ đúng số giây trong header `Retry-After`, cộng thêm một khoảng ngẫu nhiên (tới 30%), rồi mới thử lại. Bỏ qua `Retry-After` có thể bị chặn tạm thời.
- Kiểm tra mã HTTP và `Content-Type` trước khi đọc JSON. Lỗi do sai tham số và lỗi bị chặn ở tầng mạng có thể trả về văn bản thường, không phải JSON.
- Đăng ký ứng dụng (`Lrclib-App-Id` / `Lrclib-Api-Key`) không bắt buộc. Dùng ẩn danh là đủ cho dự án này.

### 3. Chọn màu (Qwen3-0.6B + bảng màu)
Model 0,6B nhận ra cảm xúc khá tốt nhưng tự nghĩ mã màu rất kém: nó hay chép nguyên mã màu trong ví dụ, nên bài nào cũng ra cùng 3 màu. Vì vậy việc chọn màu được chia làm hai bước:

1. **Model chỉ chọn nhóm cảm xúc.** Tên bài, ca sĩ và lời bài hát được gửi tới Ollama. `format` (JSON schema có `enum`) ép model trả về một trong 9 nhóm:
   ```json
   { "mood": "thênh thang, tự do", "category": "hy_vong" }
   ```
2. **Code lấy màu từ bảng màu của nhóm đó.** Mỗi nhóm có 3 bộ màu. Bộ nào được dùng thì chọn cố định theo tên bài, nên cùng một bài luôn ra cùng màu, còn hai bài khác nhau trong cùng nhóm thường ra màu khác nhau.

| Nhóm | Cảm xúc | Tông màu |
|---|---|---|
| `buon` | buồn, chia tay, cô đơn | xanh dương đậm, tím, xanh nhạt |
| `lang_man` | yêu đương, lãng mạn | hồng, đỏ hồng, tím hồng |
| `vui_tuoi` | vui, sôi động, hạnh phúc | vàng, cam, hồng |
| `hy_vong` | hy vọng, tự do, tuổi trẻ, rực rỡ | xanh trời, vàng, xanh ngọc |
| `nhe_nhang` | nhẹ nhàng, thư giãn, bình yên | xanh mint, xanh ngọc, vàng kem |
| `hoai_niem` | hoài niệm, kỷ niệm, giao mùa | hổ phách, cam đất, vàng nhạt |
| `manh_me` | mạnh mẽ, rock, giận dữ | đỏ, cam đậm, trắng |
| `huyen_ao` | huyền ảo, mơ màng, đêm | tím, xanh lam, hồng tím |
| `le_hoi` | Giáng sinh, Tết, lễ hội | đỏ, xanh lá, vàng |

- Tắt chế độ suy luận (`think: false`) để trả lời nhanh hơn.
- Nếu model trả về nhóm không hợp lệ, chương trình đoán nhóm từ chữ trong `mood`. Đoán không ra thì dùng `nhe_nhang`.
- Cache chỉ lưu **nhóm cảm xúc**, không lưu mã màu, nên sửa bảng màu là có hiệu lực ngay cả với bài đã có trong cache. Cache kiểu cũ (lưu thẳng mã màu) được bỏ qua và phân tích lại.

**Đổi bảng màu:** thêm mục `palettes` vào `config.yaml`. Nhóm nào không khai báo thì giữ bảng mặc định. Mỗi bộ phải có đúng 3 mã `#RRGGBB`, ứng với đèn 1, 2, 3:

```yaml
palettes:
  buon:
    - ["#000080", "#4B0082", "#87CEEB"]
    - ["#191970", "#483D8B", "#B0C4DE"]
  le_hoi:
    - ["#FF0000", "#00A651", "#FFD700"]
```

### 4. Điều khiển đèn (Zigbee2MQTT)
Với mỗi đèn có `friendly_name`, chương trình publish lên topic `zigbee2mqtt/<friendly_name>/set`:

```json
{ "state": "ON", "color": { "hex": "#FF69B4" }, "brightness": 200, "transition": 2 }
```

---

## Chạy tự động khi khởi động Pi (systemd)

`/etc/systemd/system/song-lights.service`:

```ini
[Unit]
Description=Song Lights
After=network-online.target ollama.service
Wants=network-online.target

[Service]
User=pi
WorkingDirectory=/home/pi/song-lights
ExecStart=/home/pi/song-lights/.venv/bin/python song_lights.py --config config.yaml
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now song-lights
journalctl -u song-lights -f     # xem log
```

---

## Xử lý sự cố

| Hiện tượng | Cách xử lý |
|---|---|
| Không tìm thấy HomePod | Kiểm tra Pi và HomePod có cùng mạng/VLAN không và mDNS có bị chặn không; chạy lại `atvremote scan` |
| Có kết nối nhưng không có tên bài | Phát nhạc trực tiếp trên HomePod (Apple Music) để thử; ghép đôi lại bằng `atvremote ... pair` |
| Không có lời bài hát | Bài chưa có trên LRCLIB (hay gặp với V-pop ít phổ biến); chương trình sẽ thử lại sau `retry_missing_hours`; có thể tự đóng góp lời qua [LRCGET](https://github.com/tranxuanthang/lrcget) |
| Tìm ra lời của bài khác | Bản trên LRCLIB có thời lượng lệch nhiều hơn ±2 giây nên `/api/get` không khớp và chương trình phải dùng `/api/search`; chạy `--refresh` để phân tích lại, hoặc xoá mục của bài đó trong `song_colors_cache.json` |
| Log báo `429` hoặc `503` | Server LRCLIB đang giới hạn hoặc quá tải; chương trình tự chờ theo `Retry-After`. Nếu lỗi lặp lại thường xuyên, kiểm tra xem có tiến trình nào khác trên Pi cũng đang gọi LRCLIB không |
| Màu không hợp bài | Chạy `--refresh` để phân tích lại; sửa `palettes` trong `config.yaml` (tông màu) hoặc mô tả nhóm trong `MOOD_CATEGORIES` của `song_lights.py` (cách phân nhóm); giảm `temperature` |
| `không kết nối được MQTT broker` | Kiểm tra Mosquitto đang chạy (`systemctl status mosquitto`), `mqtt.host`, `mqtt.port`, tài khoản MQTT |
| Model trả lời chậm | Kiểm tra `think: false`; giảm `max_lyrics_chars`; gắn tản nhiệt cho Pi |
| Đèn không đổi màu | Kiểm tra `friendly_name` và `base_topic`; thử publish tay: `mosquitto_pub -t zigbee2mqtt/den_phong_khach/set -m '{"color":{"hex":"#FF0000"}}'` |

---

## Cấu trúc thư mục

```
song-lights/
├── song_lights.py            # chương trình chính
├── try_song.py               # thử nhanh: tên bài -> JSON màu
├── config.example.yaml       # cấu hình mẫu, chép thành config.yaml
├── config.yaml               # cấu hình thật (không đưa lên git)
├── requirements.txt
├── requirements-dev.txt      # thêm pytest để chạy test
├── tests/
│   └── test_song_lights.py
├── song_colors_cache.json    # tự tạo khi chạy (không đưa lên git)
└── README.md
```

---

## Chạy test

Các test không cần HomePod, Ollama hay MQTT. LRCLIB và model đều được giả lập.

```bash
pip install -r requirements-dev.txt
python3 -m pytest -q
```

---

## Ghi chú về lời bài hát

Lời bài hát lấy từ LRCLIB chỉ được dùng để phân tích cảm xúc trên máy và không được lưu hay hiển thị lại. Bản quyền lời bài hát thuộc về tác giả và nhà phát hành.
