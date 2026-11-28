# Embedded OpenWrt Platform for Automated WiFi/LAN/IPTV Testing

[![CI](https://github.com/Capxuanquan2006/OpenWrt-Embedded-Network-Test-Dashboard/actions/workflows/ci.yml/badge.svg)](https://github.com/Capxuanquan2006/OpenWrt-Embedded-Network-Test-Dashboard/actions/workflows/ci.yml)

A web-based orchestration platform for automated **LAN, WiFi, multicast (IPTV) and throughput testing** of home and enterprise gateways. A central dashboard drives measurement probes (the host laptop and an embedded OpenWrt/FriendlyWrt device), samples network metrics continuously, and publishes the results as **live Excel reports** and **portable SQL data** for engineers.

> Developed as an embedded software engineering internship project.

---

## Table of Contents

1. [Overview](#overview)
2. [Key Features](#key-features)
3. [System Architecture](#system-architecture)
4. [Test Catalog](#test-catalog)
5. [Data and Reporting](#data-and-reporting)
6. [Measurement Methodology](#measurement-methodology)
7. [Getting Started](#getting-started)
8. [Probe Device Setup](#probe-device-setup)
9. [Configuration Reference](#configuration-reference)
10. [Project Structure](#project-structure)
11. [Security Considerations](#security-considerations)
12. [Known Limitations](#known-limitations)
13. [License](#license)
14. [Author](#author)

---

## Overview

Validating the quality of a home network involves many independent measurements: latency to several targets, speed over wired and wireless links, multicast stream integrity, jitter, and the behavior of the WiFi link itself (signal strength, PHY rate, channel utilization). Running these tools by hand and merging their output is slow and error-prone.

This project provides a single control panel that:

- starts long-running test sessions (default: one hour, roughly one sample per minute) with one click;
- executes measurements locally or remotely over SSH on an embedded probe;
- records the **link-layer context** (RSSI, MCS, channel width, retries, airtime) next to every test result;
- consolidates everything into one **Excel workbook per day**, with charts and per-run filtering, and a matching **SQL export** for data management.

---

## Key Features

- **Central dashboard** (Flask) with nine test scenarios, live logs, cancellation and parallel execution of independent tests.
- **Remote probe execution** over SSH. Remote scripts stream CSV lines back to the dashboard, which appends them to the report in real time.
- **Daily consolidated Excel report** that updates continuously while tests run: one sheet per test, per-run labels with AutoFilter, and charts that follow the filter.
- **SQL export** (SQLite working store plus a portable `.sql` script) with a stable schema, run identifiers and idempotent re-import.
- **WiFi band control** (2.4 / 5 GHz) for the host (NetworkManager) and for the OpenWrt probe (`uci`), with pre-checks of radio support and automatic restoration of the original connection afterwards.
- **Automatic discovery** of the probe's WiFi client interface and its current IP address, so tests keep working when interface names or DHCP leases change.
- **Link telemetry** synchronized with each throughput run: signal, PHY rate, MCS, channel width, retries/BA misses, channel airtime and busy time, and wired-port throughput.
- **Multicast / IPTV analysis**: packet rate, throughput, inter-packet delay variation (IPDV), MPEG-TS continuity errors and decoder frame statistics, for both multicast and unicast (udpxy) delivery.
- **Container-based test nodes**: LXC containers emulating end-user PCs and a Docker-hosted iPerf3 server.
- **MQTT device discovery** with retained heartbeats and Last Will, so the dashboard knows which probes are online.

---

## System Architecture

```
┌─────────────────────┐        SSH / MQTT        ┌──────────────────────────────┐
│  Host laptop        │ ───────────────────────► │  Embedded probe              │
│  • Flask dashboard  │                          │  (OpenWrt / FriendlyWrt SBC) │
│  • Local tests      │                          │  • Remote test scripts       │
│  • Excel / SQL      │                          │  • LXC / Docker test nodes   │
└─────────┬───────────┘                          └──────┬───────────────┬───────┘
          │ Ethernet / WiFi                    Ethernet │               │ WiFi client
          ▼                                             ▼               ▼
                       ┌────────────────────────────────────────────────────┐
                       │   Router / Access Point  (+ multicast source)      │
                       └────────────────────────────────────────────────────┘
```

| Component | Role |
|---|---|
| **Dashboard** (`dashboard.py`) | Web UI and API, test runners, live logging, band control, device discovery |
| **Local helpers** | Ping and speedtest collectors running on the host, supervised by the dashboard |
| **Remote scripts** | Shell scripts defined in `config/test_config.json`, sent to the probe over SSH and executed with `sh -s` |
| **Probe** | Measures from the network edge: multicast reception, iPerf3 client, WiFi link statistics |
| **Reporting** (`daily_report.py`, `sparkline_xlsx.py`) | Per-run workbooks, daily consolidation and chart generation |
| **SQL export** (`sql_export.py`) | Daily SQLite store and portable SQL script |

Runner types: `local_wrapper_watch` (host binaries), `ssh_streaming` and `ssh_streaming_multi` (remote streaming, one or several result streams), and `iperf_wifi_vs_lan` (orchestrated iPerf3 sessions).

---

## Test Catalog

| # | Test | Runs on | What it measures |
|---|---|---|---|
| 1 | **WiFi – Ping** | Host | RTT, jitter and loss to several targets (plus up to five custom targets) over WiFi, with band selection and WiFi link monitoring |
| 2 | **WiFi – Speedtest** | Host | Download / upload speed over WiFi (Ookla CLI) |
| 3 | **LAN – Ping** | Host | Same as test 1 over the wired interface, with Ethernet link monitoring |
| 4 | **LAN – Speedtest** | Host | Download / upload speed over the wired interface |
| 5 | **LAN – OpenWrt Multicast** | Probe | Multicast stream reception: packets per cycle, Mbps, IPDV (avg/max), TS continuity errors, decoder errors and frame counts; gateway ping RTT, jitter and loss |
| 6 | **WiFi – OpenWrt Unicast (udpxy)** | Probe | Associated WiFi client count, gateway ping RTT and loss, active udpxy clients; supports band switching |
| 7 | **PC1 (LXC) – Multicast + Multicast/Unicast** | Probe + 2 LXC containers | Two emulated PCs: PC2 receives multicast; PC3 receives multicast and the same stream converted to unicast by udpxy (20 metrics in total) |
| 8 | **iPerf3 – Docker (LAN) → Router → WiFi → Probe** | Probe + Docker server | TCP throughput in both directions across the router and the WiFi link, with synchronized link telemetry |
| 9 | **IPDV – Multicast + Unicast** | Probe | Inter-packet delay variation (min/avg/max/stddev), throughput, TS continuity errors and frame statistics for multicast and unicast |

Tests 5, 7 and 9 accept a custom multicast `IP:port`, which the dashboard validates on the probe before starting.

---

## Data and Reporting

### Output layout

```
results/
├── <test_id>/<YYYY-MM-DD>/{bai_test|rssi}/<band>/…_<timestamp>.xlsx   # per-run working files
└── daily/
    ├── ket_qua_<YYYY-MM-DD>.xlsx      # consolidated Excel report (for presentation)
    ├── ket_qua_<YYYY-MM-DD>.sql       # portable SQL script (for data management)
    └── ket_qua_<YYYY-MM-DD>.sqlite    # working store used to generate the .sql file
```

(`ket_qua` means "results"; `bai_test` means "test".)

### Daily Excel workbook

- One workbook per day, updated every few seconds while tests are running (`sync_interval_sec`, default 20 s).
- **One sheet per test** (`T<n>_<name>`; link telemetry in `T<n>_rssi`). Charts sit next to the data in the same sheet.
- Column A (`lan_chay`) labels every run as `L<n> | HH:MM | <band>`. **Filter column A to view a single run**: the charts only plot visible rows and update with the filter.
- Multi-target data (e.g. ping to several hosts) is pivoted into one row per cycle so each metric yields a single multi-series chart.
- Hidden sheets `_runs` and `_charts` hold run counters and chart settings.

### SQL export

- `runs` table: one row per run (`run_id`, `test_id`, `test_label`, `run_label`, `started_at`, `band`, `status`, `updated_at`).
- One table per test sheet (for example `t8_iperf_wifi_vs_lan`, `t8_rssi`), containing `run_id`, `row_no` and the test columns in their **original, unpivoted form**.
- Column names are normalized (lowercase ASCII, no spaces); original names are kept as comments in each `CREATE TABLE` statement. Column types are inferred from the data.
- Standard syntax for SQLite, MySQL and PostgreSQL (`CREATE TABLE IF NOT EXISTS`, multi-row `INSERT`). Re-importing a file is safe: each run is deleted by `run_id` and reloaded.

```sql
SELECT r.run_label, AVG(t.tx_mbps) AS avg_tx_mbps, AVG(t.rx_mbps) AS avg_rx_mbps
FROM t8_iperf_wifi_vs_lan AS t
JOIN runs AS r USING (run_id)
GROUP BY r.run_label;
```

```bash
sqlite3 results.db < results/daily/ket_qua_2026-11-27.sql
```

---

## Measurement Methodology

### iPerf3 across the router (test 8)

An iPerf3 server runs in a Docker container attached to the probe's wired segment. The iPerf3 client runs on the probe, bound to its WiFi interface, so traffic traverses **container → LAN → router/AP → WiFi → probe**, and all metrics are captured at the WiFi edge. Each cycle measures both directions (`tx`: probe → container, `rx`: container → probe). The probe's WiFi interface name and IP address are re-detected on every cycle.

Per direction, the report includes receiver and sender throughput, retransmissions, RTT and congestion window (tx), throughput derived from interface byte counters, PHY rate, and driver-specific indicators where available.

### Link telemetry

For every throughput run, WiFi statistics are sampled once per second (`iw link`, `iw station dump`, `iwinfo`) and averaged, together with counter deltas before and after the run:

- **RSSI, PHY rate, MCS, channel width, link generation**
- **Throughput at the WiFi interface** and at the Ethernet port (from byte counters)
- **Block-ACK misses** from the MediaTek `mt76` debugfs statistics, used as an indicator of retransmissions on drivers that do not report `tx retries`
- **Channel airtime** from `iw survey dump`: share of time the probe transmits or receives, share of time the channel is busy, and throughput normalized by airtime

### Interpreting PHY rate

The PHY rate reported by `iw` is the rate of the **most recent frame**, not an average of the rates used, so it fluctuates strongly between samples. Application throughput depends on the PHY rate, MAC efficiency **and** the share of airtime the device obtains on a shared channel. The airtime columns exist to separate these effects; the PHY rate should be read as a trend over many rows, not row by row.

### Multicast and IPDV

A static `ffmpeg` binary probes the multicast stream while `tcpdump` captures packets. IPDV is computed as the variation of the inter-arrival gap between consecutive packets of the stream (min/avg/max/stddev). For unicast tests the same stream is converted by `udpxy` and measured on the receiving side.

---

## Getting Started

### Prerequisites

**Host (the machine running the dashboard)**

- Linux with Python 3
- OpenSSH client; `ping`; `iw`
- NetworkManager (`nmcli`) for host WiFi band switching (tests 1–2)
- [Ookla Speedtest CLI](https://www.speedtest.net/apps/cli) (the official client, not the community `speedtest-cli`)
- Mosquitto (`mosquitto`, `mosquitto_passwd`) for device discovery. Set `device_discovery` to a value other than `"mqtt"` in `config/test_config.json` to disable it.
- C toolchain and libraries to build the host collectors for tests 1–4: `gcc`, `make`, `libmosquitto-dev`, `libxlsxwriter-dev` (see [Build the C collectors](#build-the-c-collectors))

**Probe (embedded device)**

- OpenWrt-compatible Linux with SSH key authentication from the host
- `tcpdump`, `udpxy`, `iw`, `iwinfo`, and a static `ffmpeg` build
- Optional: `lxc` (test 7) and `docker` (test 8)

### Installation

```bash
git clone https://github.com/Capxuanquan2006/OpenWrt-Embedded-Network-Test-Dashboard.git
cd OpenWrt-Embedded-Network-Test-Dashboard
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt     # flask, openpyxl, paho-mqtt
```

#### Build the C collectors

The host-side collectors for tests 1–4 are written in C (`src/c/`) and built into `bin/`:

```bash
sudo apt-get install -y build-essential libmosquitto-dev libxlsxwriter-dev
make            # -> bin/wifi_ping_test, lan_ping_test, wifi_speedtest, lan_speedtest
```

Create your private configuration from the template (it holds SSIDs, passphrases and IPs and is ignored by git):

```bash
cp config/test_config.example.json config/test_config.json
# edit config/test_config.json: SSIDs/keys, probe IP (ssh_host), interface names
```

(If you skip this step, the dashboard creates the file from the template on first start and asks you to edit it.)

Set up passwordless SSH to the probe:

```bash
ssh-keygen -t ed25519
ssh-copy-id root@<probe-ip>
```

### Run

```bash
python3 src/dashboard.py
```

Open **http://localhost:5000**, choose a test card (optionally a frequency band or custom targets) and click **Run**. Tests run in the background; the log appears below each card, and results are written under `results/`.

---

## Probe Device Setup

### 1. Base preparation (`setup_r5c.sh`)

Prepares a FriendlyWrt/OpenWrt device. It is idempotent and prints a readiness report (routes, WiFi capabilities, LXC/ipvlan support, firewall and ARP settings).

```bash
ssh root@<probe-ip> 'sh -s' < probe/setup_r5c.sh
# optional features:
ssh root@<probe-ip> 'AP_SSID=<name> COUNTRY=<CC> ARP_FIX=1 sh -s' < probe/setup_r5c.sh
```

By default it opens the firewall for multicast and IGMP from the router side and disables the packaged `udpxy` service (the dashboard starts its own instance on dedicated ports).

### 2. ARP configuration (required for test 8)

The probe holds two addresses in the same subnet (Ethernet and WiFi). Strict ARP behavior prevents replies from leaving through the wrong interface and silently invalidating the measurement:

```bash
printf 'net.ipv4.conf.all.arp_ignore=1\nnet.ipv4.conf.all.arp_announce=2\n' \
  > /etc/sysctl.d/99-lantest-arp.conf
sysctl -p /etc/sysctl.d/99-lantest-arp.conf
```

### 3. LXC test nodes (test 7)

```bash
scp probe/setup_pc2_pc3.sh root@<probe-ip>:/root/
ssh root@<probe-ip> /root/setup_pc2_pc3.sh
```

Creates two containers (`pc2`, `pc3`) with ipvlan networking and static addresses. Containers live on tmpfs to avoid consuming flash storage, so **re-run the script after every reboot**.

### 4. Docker iPerf3 server (test 8)

```bash
printf 'FROM alpine\nRUN apk add --no-cache iperf3\n' > Dockerfile
docker build -t iperf-srv .

docker network create -d ipvlan \
  --subnet=<lan-subnet> --gateway=<router-ip> \
  -o parent=eth0 -o ipvlan_mode=l2 lan_ipvlan

docker run -d --name iperf_srv --network lan_ipvlan --ip <container-ip> \
  --restart unless-stopped iperf-srv iperf3 -s

/etc/init.d/dockerd enable
```

Then set `iperf_docker_container` and `iperf_docker_ip` for test 8 in `config/test_config.json`.

---

## Configuration Reference

All behavior is defined in `config/test_config.json` (copy of [`config/test_config.example.json`](config/test_config.example.json)).

**Global sections**

| Key | Description |
|---|---|
| `daily_report` | `enabled`, `dir`, `sync_interval_sec`, `sql_export`, `keep_run_files`, `drop_columns` (per-sheet columns to omit) |
| `device_discovery` | `"mqtt"` enables discovery |
| `mqtt` | Broker `port`, `topic_prefix`, `heartbeat_sec`, `stale_sec`, … |

**Per-test options (selection)**

| Key | Description |
|---|---|
| `type` | Runner: `local_wrapper_watch`, `ssh_streaming`, `ssh_streaming_multi`, `iperf_wifi_vs_lan` |
| `ssh_user`, `ssh_host` | Probe access (the host can also be taken from a discovered device) |
| `band_control` | `kind` (`nmcli` or `openwrt_sta`), `iface` (`"auto"` for automatic detection), per-band `ssids` and `htmodes`, `restore_after` |
| `rssi_monitors` | Link telemetry: `wifi_link`, `lan_ethtool`, `wifi_ap_assoclist`; options such as `exclude_fields` and `with_throughput` |
| `remote_script` | Shell script executed on the probe; may contain placeholders such as the multicast address |
| `default_stream_ip`, `default_stream_port` | Default multicast source |
| `iperf_*`, `minipc_lan_iface`, `minipc_wifi_iface` | iPerf3 settings for test 8 (`minipc_wifi_iface: "auto"` detects the client interface) |

---

## Project Structure

```
.
├── src/                          # Python application (run: python3 src/dashboard.py)
│   ├── dashboard.py              #   Flask app, test runners, band control, device discovery
│   ├── daily_report.py           #   Daily Excel consolidation, charts, live sync
│   ├── sql_export.py             #   SQLite store and portable SQL export
│   ├── sparkline_xlsx.py         #   Per-run Excel writer and chart helpers
│   ├── mqtt_devices.py           #   MQTT broker management and device heartbeat agent
│   └── c/                        # C collectors for host tests 1–4 (built by `make`)
│       ├── common.[ch]           #   Shared: scheduler, MQTT control link, xlsx writer, ping/speedtest/sysfs helpers
│       ├── ping_test.c           #   wifi_ping_test / lan_ping_test (one source, -DLAN_MODE)
│       ├── wifi_speedtest.c      #   WiFi link telemetry + Ookla speedtest
│       └── lan_speedtest.c       #   Ethernet link telemetry + Ookla speedtest
├── config/
│   └── test_config.example.json  # Template; copy to test_config.json (git-ignored)
├── Makefile                      # Builds the C collectors into bin/
├── bin/                          # Build output of `make` (git-ignored, see bin/README.md)
├── probe/                        # Scripts run on the embedded probe
│   ├── setup_r5c.sh              #   Probe preparation (firewall, WiFi, readiness report)
│   └── setup_pc2_pc3.sh          #   LXC test-node setup (test 7)
├── requirements.txt              # Python dependencies
└── results/                      # Generated reports (git-ignored, created at runtime)
```

---

## Security Considerations

- `config/test_config.json` may contain WiFi SSIDs, passphrases and host addresses. Only the sanitized `config/test_config.example.json` is committed; `config/test_config.json` is in `.gitignore`. Never commit the real file, and note that the `mqtt/` folder (broker credentials) is also ignored.
- Prefer SSH key authentication; the dashboard runs commands as the configured remote user (typically `root` on the probe).
- The dashboard binds to `0.0.0.0:5000` and provides no authentication. Run it only on a trusted network or place it behind a reverse proxy with access control.
- `results/` is already in `.gitignore`: reports contain network measurements and addresses of your environment.

---

## Known Limitations

- Several telemetry fields are **driver-specific**. For example, block-ACK miss counters rely on MediaTek `mt76` debugfs, and `tx retries` is not reported by every driver. Unavailable fields are left empty or omitted rather than estimated.
- Per-second WiFi samples reflect the *last frame* seen by the driver and are noisy; use averages over multiple runs.
- LXC test nodes are stored in RAM on the probe and must be recreated after a reboot.
- The documented setup was exercised on the following environment: an Ubuntu laptop as host, a **NanoPi R5C** running FriendlyWrt (OpenWrt) with a **MediaTek MT7921** USB WiFi adapter as probe. Other hardware may require adjusting interface names and remote scripts.

---

## License

Released under the [MIT License](LICENSE).

---

## Author

**Cap Xuan Quan** — Embedded Software Engineer (intern)
Electronics and Telecommunications Engineering, Ton Duc Thang University
