# bin/ — host collectors (tests 1–4)

This folder holds the **build output** of `make` (the binaries are git-ignored). Sources: [`src/c/`](../src/c).

```bash
sudo apt-get install -y build-essential libmosquitto-dev libxlsxwriter-dev
make          # from the repository root
```

| Binary | Test | Description |
|---|---|---|
| `wifi_ping_test`  | 1 | Ping Facebook / Google / YouTube / gateway over WiFi |
| `wifi_speedtest`  | 2 | WiFi link telemetry (SSID, RSSI, noise, MCS, rates) + Ookla speedtest |
| `lan_ping_test`   | 3 | Same as test 1, bound to the wired interface |
| `lan_speedtest`   | 4 | Ethernet link telemetry (speed, duplex, counters) + Ookla speedtest |

The dashboard starts them according to the `command` entries in `config/test_config.json` (`"cwd": "bin"`).

Common options: `-b broker -p port -i interval_s -I interface -o output.xlsx` (speedtests also `-w window_s -s ookla_server_id`; ping tests also `-g gateway -c count -W timeout`).
Each scan rewrites the `.xlsx` snapshot atomically and publishes the row as JSON on MQTT (`wifitest|lantest|wifispeed|lanspeed/status`); MQTT is optional.

Speedtests need the official [Ookla Speedtest CLI](https://www.speedtest.net/apps/cli) and usually `sudo`.
