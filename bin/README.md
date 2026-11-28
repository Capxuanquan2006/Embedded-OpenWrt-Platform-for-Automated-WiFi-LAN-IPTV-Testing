# bin/ — chương trình thu thập chạy trên laptop (bài test 1–4)

| File | Dùng cho |
|---|---|
| `wifi_ping_test`  | Bài 1 — ping qua WiFi |
| `wifi_speedtest`  | Bài 2 — speedtest qua WiFi |
| `lan_ping_test`   | Bài 3 — ping qua cổng LAN |
| `lan_speedtest`   | Bài 4 — speedtest qua cổng LAN |

Dashboard gọi các file này theo `command` trong `config/test_config.json` (với `"cwd": "bin"`).

- Là file thực thi **Linux x86-64** biên dịch bằng GCC 15 / glibc ≥ 2.38 (Ubuntu 25.10). Máy cũ hơn có thể báo `GLIBC_2.38 not found`.
- Cần thư viện chạy: `libmosquitto.so.1` và `libxlsxwriter.so.11`. Kiểm tra: `ldd bin/wifi_ping_test`.
- Bài 2, 4 cần [Ookla Speedtest CLI](https://www.speedtest.net/apps/cli) và `sudo`.
- Nếu tải repo bằng web (zip / upload) mất quyền chạy: `chmod +x bin/*`.
- Mã nguồn C của các chương trình này chưa nằm trong repo. Khi có thể, hãy thêm vào `src/c/` (kèm Makefile) để người khác tự biên dịch lại.
