"""
dashboard.py - UI trung tam cho cac bai test mang.
Chay (tu goc repo): python3 src/dashboard.py   roi mo trinh duyet: http://localhost:5000

Yeu cau cai dat (1 lan):
    pip install -r requirements.txt

Cac bai test (chinh sua duong dan/lenh/SSH trong config/test_config.json cho dung may ban;
lan chay dau file nay tu duoc tao tu config/test_config.example.json):
    1. wifi_ping         - ping cuc bo qua interface WiFi
    2. wifi_speedtest    - speedtest cuc bo qua interface WiFi
    3. lan_ping          - ping cuc bo qua interface LAN
    4. lan_speedtest     - speedtest cuc bo qua interface LAN
    5. lan_opwrt_multicast - SSH vao mini PC, do multicast qua cong WAN cua no
    6. wf_opwrt_unicast    - SSH vao mini PC, do unicast (udpxy) qua duong WiFi AP cua no
    7. pc1_lxc_mcast_unicast - SSH vao mini PC (PC1), lxc-attach vao 2 container
       LXC (PC2, PC3) bridge vao br-lan, do dong thoi multicast goc (PC2) va
       multicast + unicast qua udpxy (PC3). Dung runner "ssh_streaming_multi"
       vi 1 phien SSH sinh ra 2 luong ket qua rieng (2 file .xlsx rieng).

3 loai runner (khai bao trong "type" cua tung test trong test_config.json):
    - local_wrapper_watch : chay 1 chuong trinh ngoai tren may local, theo
      doi file .xlsx no ghi de va tu ve lai sheet Charts.
    - ssh_streaming       : SSH vao 1 may, doc cac dong "CSV,..." tren stdout,
      ghi vao 1 file .xlsx duy nhat.
    - ssh_streaming_multi : SSH vao 1 may, doc cac dong "<TAG>,..." tren
      stdout (nhieu TAG khac nhau trong cung 1 phien), moi TAG ghi ra 1 file
      .xlsx rieng - dung khi 1 bai test can lay du lieu tu nhieu container/
      nguon con cung luc.
"""
import json
import os
import shlex
import shutil
from copy import copy
import ipaddress
import re
import signal
import socket
import subprocess
import threading
import time
import datetime
import concurrent.futures
from flask import Flask, jsonify, render_template_string, request, Response

from openpyxl import load_workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter
from mqtt_devices import MqttDeviceManager
from sparkline_xlsx import ReportWriter, add_charts_sheet_to_existing, add_pivoted_charts_by_group
import daily_report


def _draw_charts_for(cfg, xlsx_path, test_id=None):
    """Chon dung cach ve chart theo cau hinh cua test: 'flat' (mac dinh,
    1 chart/cot) hoac 'pivot_by_target' (tach rieng theo cot nhom, dung
    cho file nhieu dong/1 thoi diem nhu wifi_ping_test)."""
    if test_id:
        try:
            _label_band_column(test_id, xlsx_path)   # them cot "Bang tan" truoc khi ve chart
        except Exception as e:
            log(test_id, f"[!] Chua them duoc cot Bang tan (file dang duoc ghi?): {e}")
    mode = cfg.get("chart_mode", "flat")
    if mode == "pivot_by_target":
        add_pivoted_charts_by_group(
            xlsx_path,
            group_col_name=cfg.get("group_col", "Target"),
            exclude_cols=cfg.get("chart_exclude_cols"),
        )
    else:
        add_charts_sheet_to_existing(xlsx_path)

SRC_DIR = os.path.dirname(os.path.abspath(__file__))
APP_DIR = os.path.dirname(SRC_DIR)                      # goc repo (cha cua src/)
CONFIG_DIR = os.path.join(APP_DIR, "config")
CONFIG_PATH = os.path.join(CONFIG_DIR, "test_config.json")
CONFIG_EXAMPLE_PATH = os.path.join(CONFIG_DIR, "test_config.example.json")
RESULTS_DIR = os.path.join(APP_DIR, "results")
os.makedirs(RESULTS_DIR, exist_ok=True)

# Lan chay dau tien: chua co config that (file nay khong dua len git vi chua SSID/mat khau)
# -> tao tu file mau de nguoi dung sua lai.
if not os.path.exists(CONFIG_PATH) and os.path.exists(CONFIG_EXAMPLE_PATH):
    shutil.copy(CONFIG_EXAMPLE_PATH, CONFIG_PATH)
    print(f"[!] Chua co {CONFIG_PATH} - da tao tu file mau. Hay sua SSID/mat khau/IP cho dung may ban roi chay lai.")

app = Flask(__name__)

STATE_LOCK = threading.Lock()
STATE = {}  # test_id -> {"running": bool, "started_at": str, "log": [str], "xlsx": path}

# Tien trinh (Popen) dang chay cho tung test_id - de RIENG khoi STATE vi
# STATE duoc jsonify() thang trong /api/status, khong the nhet object Popen
# vao do (se loi "not JSON serializable"). Dung chung STATE_LOCK cho gon.
PROCS = {}  # test_id -> subprocess.Popen


def register_proc(test_id, proc):
    with STATE_LOCK:
        PROCS[test_id] = proc


def unregister_proc(test_id):
    with STATE_LOCK:
        PROCS.pop(test_id, None)


def get_proc(test_id):
    with STATE_LOCK:
        return PROCS.get(test_id)


def _graceful_kill(test_id, proc):
    """Dung 1 tien trinh (va ca process group cua no, vi cac Popen deu tao
    voi preexec_fn=os.setsid) theo 3 buoc tang dan: SIGINT (xin dung nhe
    nhang, chuong trinh/ssh co co hoi tu don dep) -> doi toi 10s -> SIGTERM
    -> doi toi 5s -> SIGKILL (chac chan dung). Chay trong thread rieng de
    khong lam cho request /api/cancel bi block."""
    try:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGINT)
        except Exception:
            proc.send_signal(signal.SIGINT)
        try:
            proc.wait(timeout=10)
            return
        except subprocess.TimeoutExpired:
            pass

        log(test_id, "[!] Khong tu thoat sau 10s, buoc dung (SIGTERM).")
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except Exception:
            proc.terminate()
        try:
            proc.wait(timeout=5)
            return
        except subprocess.TimeoutExpired:
            pass

        log(test_id, "[!] Van chua thoat, buoc dung han (SIGKILL).")
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            proc.kill()
    except Exception as e:
        log(test_id, f"[LOI] Khi huy: {e}")


def load_config():
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


# Moi lan chay co 1 "ngu canh" co dinh (ngay + thu muc bang tan) duoc chot LUC BAM
# CHAY - de file bai test va file RSSI (tao cach nhau vai giay, hoac qua nua dem)
# luon nam cung 1 thu muc.
RUN_CTX = {}   # test_id -> {"date": "YYYY-MM-DD", "band_dir": "5GHz", "band_txt": "5 GHz", "start": datetime}
# Cac file xlsx do LAN CHAY HIEN TAI tao ra (de gop vao file Excel cua ngay khi bai test ket thuc) va cac thread
# phu (RSSI, band tracker, ping tuy chinh) can doi dong file truoc khi gop. Moi lan chay co list moi.
RUN_FILES = {}
RUN_AUX_THREADS = {}
DAILY_DEFAULTS = {"enabled": True, "dir": "daily", "keep_run_files": True, "sql_export": True}
WIFI_BAND_DIRS = ("2.4GHz", "5GHz", "6GHz")


def _band_dir_name(band_text):
    """Nhan bang tan ("5 GHz" / "LAN" / "?") -> ten thu muc."""
    return {"2.4 GHz": "2.4GHz", "5 GHz": "5GHz", "6 GHz": "6GHz", "LAN": "LAN"}.get(band_text, "khong_xac_dinh")


def _out_dir(test_id, kind="bai_test"):
    """results/<test_id>/<ngay>/<kind>/<bang tan>/ - kind la "bai_test" hoac "rssi".
    Bai chay qua nua dem van nam trong thu muc NGAY BAT DAU."""
    ctx = RUN_CTX.get(test_id) or {}
    day = ctx.get("date") or datetime.date.today().isoformat()
    band_dir = ctx.get("band_dir")
    if not band_dir:
        sel = SELECTED_BAND.get(test_id)
        band_dir = _band_dir_name(_band_text(sel)) if sel else "khong_xac_dinh"
    path = os.path.join(RESULTS_DIR, test_id, day, kind, band_dir)
    os.makedirs(path, exist_ok=True)
    return path


def _band_tag(test_id):
    """Hau to ten file (vd "_5GHz") cho bai test WiFi - de file van tu nhan dien
    duoc khi bi copy ra khoi thu muc bang tan. Bai test LAN khong co hau to."""
    band_dir = (RUN_CTX.get(test_id) or {}).get("band_dir")
    return f"_{band_dir}" if band_dir in WIFI_BAND_DIRS else ""


def new_output_path(test_id, base_name, kind="bai_test"):
    """Tao duong dan file ket qua MOI cho MOI LAN chay 1 bai test:
        results/<test_id>/<ngay>/<kind>/<bang tan>/<ten>_<bang tan>_<timestamp>.xlsx
    - <kind>: "bai_test" (ket qua bai test) hoac "rssi" (RSSI / toc do vat ly)
    - <bang tan>: 2.4GHz | 5GHz | 6GHz | LAN (bai test di qua day) | khong_xac_dinh
    vd "results/wifi_ping/2026-10-14/bai_test/5GHz/wifi_ping_5GHz_20261014_153000.xlsx"
    Tra ve duong dan TUYET DOI (RESULTS_DIR da la absolute path)."""
    stem, ext = os.path.splitext(base_name)
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    path = os.path.join(_out_dir(test_id, kind), f"{stem}{_band_tag(test_id)}_{ts}{ext}")
    RUN_FILES.setdefault(test_id, []).append({"path": path, "kind": kind, "base": base_name})
    return path


# ---------------------------------------------------------------------------
# Chon bang tan 2.4 / 5 GHz cho tung bai test (chi cac bai co do WiFi).
# Dashboard KHONG tu doi cau hinh AP (khong co quyen vao router) - no KIEM TRA
# bang tan AP/WiFi dang dung truoc khi chay; neu khong khop thi tu choi chay
# va bao ro, de tranh chay 1 tieng tren sai bang tan. Trong luc chay, neu
# bang tan doi giua chung (AP tu doi kenh) thi ghi canh bao vao log.
# ---------------------------------------------------------------------------
SELECTED_BAND = {}   # test_id -> "2.4" | "5" (khong co key = khong kiem tra)


def band_of_freq(mhz):
    """Tan so (MHz) -> "2.4" / "5" / "6" (hoac None neu khong xac dinh)."""
    if mhz is None:
        return None
    if 2400 <= mhz <= 2500:
        return "2.4"
    if 4900 <= mhz < 5925:
        return "5"
    if 5925 <= mhz <= 7125:
        return "6"
    return None


def _wifi_probes(test_cfg):
    """Cac interface WiFi cua bai test (lay tu rssi_monitors) - dung de biet
    bai test nay co lien quan bang tan hay khong va doc bang tan o dau."""
    return [m for m in (test_cfg.get("rssi_monitors") or [])
            if m.get("kind") in ("wifi_link", "wifi_ap_assoclist")]


def _probe_freq_mhz(test_cfg, m):
    """Doc tan so hien tai (MHz) cua 1 interface WiFi; None neu khong doc duoc."""
    iface = m["iface"]
    # wifi_link (laptop / phy0-sta0): "iw dev X link" -> "freq: 5180"
    # wifi_ap_assoclist (phy0-ap0, la AP cua chinh miniPC): "iw dev X info" ->
    #   "channel 36 (5180 MHz), width: ..."
    if m["kind"] == "wifi_link":
        cmd, rx = f"iw dev {iface} link", r"freq:\s*(\d+)"
    else:
        cmd, rx = f"iw dev {iface} info", r"channel\s+\d+\s*\((\d+)\s*MHz\)"
    try:
        if m.get("target", "local") == "local":
            out = _run_local_cmd(cmd)
        else:
            ssh_target = f"{test_cfg['ssh_user']}@{test_cfg['ssh_host']}"
            out = _run_ssh_cmd_split(ssh_target, cmd)[0]
    except Exception:
        return None
    mm = re.search(rx, out or "")
    return int(mm.group(1)) if mm else None


def check_band(test_cfg, wanted):
    """Tra ve (ok, thong_bao). ok=True neu MOI interface WiFi cua bai test dang
    o dung bang tan 'wanted'."""
    notes = []
    for m in _wifi_probes(test_cfg):
        iface = m["iface"]
        where = "tren laptop" if m.get("target", "local") == "local" else "tren MiniPC"
        mhz = _probe_freq_mhz(test_cfg, m)
        if mhz is None:
            return False, (f"Khong doc duoc bang tan cua {iface} ({where}) - WiFi chua ket noi "
                           f"hoac khong truy cap duoc thiet bi. Kiem tra roi bam Chay lai.")
        cur = band_of_freq(mhz)
        if cur != wanted:
            cur_txt = f"{cur} GHz" if cur else "khong xac dinh"
            return False, (f"Da chon {wanted} GHz nhung {iface} ({where}) dang o {cur_txt} "
                           f"({mhz} MHz). Hay chuyen AP sang {wanted} GHz roi bam Chay lai.")
        notes.append(f"{iface} ({where}): {mhz} MHz")
    return True, "; ".join(notes)


# ---------------------------------------------------------------------------
# RSSI / toc do vat ly - chay SONG SONG voi bat ky bai test nao co khai bao
# "rssi_monitors" trong config, lay mau moi 60 giay, ghi ra 1 file .xlsx
# RIENG (co Charts tu dong nho ReportWriter) trong CUNG thu muc ket qua cua
# bai test do, de de doi chieu dao dong tin hieu/toc do voi so lieu chinh.
# ---------------------------------------------------------------------------

# So cot ma moi loai "kind" sinh ra - dung de dien du "None" khi 1 lan do bi
# loi, tranh lam lech cot so voi cac dong khac trong cung file .xlsx.
RSSI_KIND_COLS = {
    # freq, rssi, rssi_avg, tx_rate, tx_mcs, tx_width, tx_link_gen, rx_rate,
    # rx_mcs, rx_width, rx_link_gen, tx_retries, tx_failed, rx_drop_misc
    "wifi_link": 14,
    # client_count, avg_rssi, avg_noise, avg_snr, avg_rx_rate, avg_tx_rate
    "wifi_ap_assoclist": 6,
    "lan_ethtool": 3,        # <prefix>_link_up, _speed_mbps, _duplex_full
}

# "The he" toc do WiFi, suy ra tu viec MCS/do rong kenh co duoc bao cao hay
# khong (0 = legacy OFDM/CCK - khong co MCS; 1 = HT/802.11n - co MCS nhung
# thuong khong co do rong kenh; 2 = VHT/HE/802.11ac+ - co day du ca 2). Them
# cot nay de nhin phat biet ngay vi sao 1 dong bi "trong" MCS/width, khong
# phai doan qua gia tri toc do.
LINK_GEN_LEGACY, LINK_GEN_HT, LINK_GEN_VHT_HE = 0, 1, 2


def _link_gen(mcs, width):
    if mcs is None:
        return LINK_GEN_LEGACY
    if width is None:
        return LINK_GEN_HT
    return LINK_GEN_VHT_HE


def _rssi_prefix(monitor):
    return re.sub(r"[^0-9a-zA-Z]+", "_", monitor.get("iface") or monitor.get("label") or "mon").strip("_")


def _rssi_headers(monitors, wifi_cols=None):
    """wifi_cols: {iface: [ten truong]} - cac cot WiFi thiet bi thuc su bao (None = day du)."""
    headers = ["timestamp"]
    for m in monitors:
        p = _rssi_prefix(m)
        if m["kind"] == "wifi_link":
            cols = (wifi_cols or {}).get(m["iface"]) or WIFI_LINK_FIELDS
            headers += [f"{p}_{c}" for c in cols]
        elif m["kind"] == "wifi_ap_assoclist":
            headers += [
                f"{p}_client_count", f"{p}_avg_rssi_dbm", f"{p}_avg_noise_dbm",
                f"{p}_avg_snr_db", f"{p}_avg_rx_rate_mbps", f"{p}_avg_tx_rate_mbps",
            ]
        elif m["kind"] == "lan_ethtool":
            headers += [f"{p}_link_up", f"{p}_speed_mbps", f"{p}_duplex_full"]
            if m.get("with_throughput"):      # chi dung cho file RSSI DONG BO voi iperf (_sync_rssi_row)
                headers += [f"{p}_tx_mbps_avg", f"{p}_rx_mbps_avg"]
        else:
            raise ValueError(f"rssi_monitors: kind khong ho tro: {m['kind']}")
    return headers


def _run_local_cmd(cmd, timeout=15):
    r = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout)
    return (r.stdout or "") + (r.stderr or "")


def _run_ssh_cmd(ssh_target, remote_cmd, timeout=20):
    r = subprocess.run(
        ["ssh", "-o", "StrictHostKeyChecking=no", "-o", "ConnectTimeout=8", ssh_target, remote_cmd],
        capture_output=True, text=True, timeout=timeout,
    )
    return (r.stdout or "") + (r.stderr or "")


def _run_ssh_cmd_split(ssh_target, remote_cmd, timeout=20):
    """Giong _run_ssh_cmd nhung giu RIENG stdout/stderr - can cho cac lenh
    ma output phai la du lieu THUAN (vd JSON cua 'iperf3 -J') de parse: neu
    gop chung nhu _run_ssh_cmd, canh bao cua chinh ssh (vd 'WARNING:
    connection is not using a post-quantum key exchange algorithm...' - in
    ra stderr tuy phien ban OpenSSH) se bi dinh vao sau noi dung that, lam
    vo parse (loi 'Extra data' kinh dien cua json.loads) - da gap thuc te."""
    r = subprocess.run(
        ["ssh", "-o", "StrictHostKeyChecking=no", "-o", "ConnectTimeout=8", ssh_target, remote_cmd],
        capture_output=True, text=True, timeout=timeout,
    )
    return r.stdout or "", r.stderr or ""


def _find_line(output, prefix):
    """Tra ve dong dau tien (da strip khoang trang dau) bat dau bang prefix,
    hoac chuoi rong neu khong co - dung de tach rieng dong 'tx bitrate:' vs
    'rx bitrate:' truoc khi doc so trong dong do (tranh doc nham MCS/do rong
    kenh cua dong kia khi ca 2 dong deu chua tu 'MCS'/'MHz')."""
    for line in output.splitlines():
        line = line.strip()
        if line.startswith(prefix):
            return line
    return ""


def _parse_rate_line(line):
    """Doc toc do (MBit/s), chi so MCS, va do rong kenh (MHz) tu 1 dong
    kieu 'tx bitrate: 292.5 MBit/s VHT-MCS 8 80MHz VHT-NSS 1' - ho tro ca
    HT-MCS/VHT-MCS/HE-MCS vi chi tim chu 'MCS' chung, khong phan biet the he
    wifi (dung cho ca card WiFi 5/6 khac nhau)."""
    m_rate = re.search(r"([\d.]+)\s*MBit/s", line)
    m_mcs = re.search(r"MCS\s+(\d+)", line)
    m_width = re.search(r"(\d+)MHz", line)
    rate = float(m_rate.group(1)) if m_rate else None
    mcs = int(m_mcs.group(1)) if m_mcs else None
    width = int(m_width.group(1)) if m_width else None
    return rate, mcs, width


WIFI_LINK_FIELDS = [
    "freq_mhz", "rssi_dbm", "rssi_avg_dbm",
    "tx_rate_mbps", "tx_mcs", "tx_width_mhz", "tx_link_gen",
    "rx_rate_mbps", "rx_mcs", "rx_width_mhz", "rx_link_gen",
    "tx_retries", "tx_failed", "rx_drop_misc",
]
# Cot BO SUNG: chi duoc them vao file khi thiet bi thuc su bao duoc (xem _detect_wifi_cols)
WIFI_LINK_EXTRA_FIELDS = ["expected_tput_mbps", "beacon_rssi_avg_dbm", "noise_dbm"]
# Cot TINH TOAN tu bo dem cong don giua 2 lan lay mau lien tiep (chieu TX khong co toc do PHY
# thi day la thong tin TX thuc te thay the): toc do TX/RX thuc te cua interface va ty le gui lai.
WIFI_LINK_DERIVED = ["tx_mbps_avg", "rx_mbps_avg", "tx_retry_pct"]
WIFI_LINK_ALL = WIFI_LINK_FIELDS + WIFI_LINK_EXTRA_FIELDS + WIFI_LINK_DERIVED


def _valid_dbm(v):
    """RSSI that luon la so AM. Mot so driver (vd Intel) bao 'signal: 0 dBm' khi
    KHONG co so lieu - gia tri 0 do khong duoc ghi nhu 1 phep do that."""
    return v if (v is not None and -120 <= v < 0) else None


def _first_dbm(pattern, text, flags=re.M):
    m = re.search(pattern, text, flags)
    return _valid_dbm(float(m.group(1))) if m else None


def _wifi_link_fields(link_out, station_out, iwinfo_out=""):
    """Gop 3 nguon cho 1 giao dien WiFi o che do CLIENT (STA) -> dict day du cac
    truong (None neu thiet bi khong bao):
      1. 'iw dev X station dump' - nguon chinh (signal/avg, tx+rx bitrate, retries...)
      2. 'iw dev X link'         - co freq; signal va tx/rx bitrate (DU PHONG khi 1. thieu)
      3. 'iwinfo X info'         - Signal, Noise, Bit Rate (DU PHONG; Bit Rate la toc do TX)
    Moi dong duoc neo DAU DONG (re.M) de khong khop nham 'beacon signal avg', 'ack signal'..."""
    f = dict.fromkeys(WIFI_LINK_ALL)
    m_freq = re.search(r"freq:\s*(\d+)", link_out)
    f["freq_mhz"] = int(m_freq.group(1)) if m_freq else None

    sig = r"^\s*signal:\s*(-?\d+)(?:\s*\[[^\]]*\])?\s*dBm"
    f["rssi_dbm"] = (_first_dbm(sig, station_out) if station_out else None)
    if f["rssi_dbm"] is None:
        f["rssi_dbm"] = _first_dbm(sig, link_out)
    if f["rssi_dbm"] is None:
        f["rssi_dbm"] = _first_dbm(r"Signal:\s*(-?\d+)\s*dBm", iwinfo_out)
    f["rssi_avg_dbm"] = _first_dbm(r"^\s*signal avg:\s*(-?\d+)\s*dBm", station_out)
    f["beacon_rssi_avg_dbm"] = _first_dbm(r"^\s*beacon signal avg:\s*(-?\d+)\s*dBm", station_out)
    f["noise_dbm"] = _first_dbm(r"Noise:\s*(-?\d+)\s*dBm", iwinfo_out)

    for d in ("tx", "rx"):
        rate = mcs = width = None
        for src in (station_out, link_out):     # station dump truoc, 'iw link' du phong
            line = _find_line(src, f"{d} bitrate:")
            if line:
                rate, mcs, width = _parse_rate_line(line)
                if rate is not None:
                    break
        gen_known = rate is not None
        if rate is None and d == "tx":          # iwinfo 'Bit Rate' = toc do TX (khong co MCS/do rong)
            m = re.search(r"Bit Rate:\s*([\d.]+)\s*MBit/s", iwinfo_out)
            rate = float(m.group(1)) if m else None
        f[f"{d}_rate_mbps"], f[f"{d}_mcs"], f[f"{d}_width_mhz"] = rate, mcs, width
        # Khong co dong bitrate cua iw (chi co toc do tu iwinfo, hoac khong co gi) -> khong biet the
        # he (None), KHONG duoc ghi 0 vi 0 nghia la "chuan cu"
        f[f"{d}_link_gen"] = _link_gen(mcs, width) if gen_known else None

    for key, pat in (("tx_retries", r"tx retries:\s*(\d+)"), ("tx_failed", r"tx failed:\s*(\d+)"),
                     ("rx_drop_misc", r"rx drop misc:\s*(\d+)")):
        m = re.search(pat, station_out)
        f[key] = int(m.group(1)) if m else None
    m = re.search(r"expected throughput:\s*([\d.]+)\s*Mbps", station_out, re.I)
    f["expected_tput_mbps"] = float(m.group(1)) if m else None
    # bo dem cong don (khoa '_...' chi dung de tinh cot DERIVED, khong phai cot)
    for key, pat in (("_tx_bytes", r"^\s*tx bytes:\s*(\d+)"), ("_rx_bytes", r"^\s*rx bytes:\s*(\d+)"),
                     ("_tx_packets", r"^\s*tx packets:\s*(\d+)")):
        m = re.search(pat, station_out, re.M)
        f[key] = int(m.group(1)) if m else None
    return f


def _wifi_derived(f, prev, now_t):
    """Tinh cot DERIVED tu bo dem cong don cua lan lay mau truoc (prev = (thoi_diem, dict)).
    Tra ve dict 3 gia tri (None neu chua co lan truoc / bo dem bi reset do ket noi lai)."""
    out = dict.fromkeys(WIFI_LINK_DERIVED)
    if not prev:
        return out
    t0, p = prev
    dt = now_t - t0
    if dt <= 0:
        return out

    def delta(key):
        a, b = f.get(key), p.get(key)
        return (a - b) if (a is not None and b is not None and a >= b) else None
    d_tx, d_rx, d_pk, d_re = delta("_tx_bytes"), delta("_rx_bytes"), delta("_tx_packets"), delta("tx_retries")
    if d_tx is not None:
        out["tx_mbps_avg"] = round(d_tx * 8 / dt / 1e6, 2)
    if d_rx is not None:
        out["rx_mbps_avg"] = round(d_rx * 8 / dt / 1e6, 2)
    if d_pk is not None and d_re is not None and (d_pk + d_re) > 0:
        out["tx_retry_pct"] = round(100.0 * d_re / (d_pk + d_re), 2)   # = retries/(packets+retries), luon 0..100
    return out


def _parse_wifi_link(link_out, station_out, iwinfo_out=""):
    """Tuong thich nguoc: tra ve tuple 14 truong co dinh (WIFI_LINK_FIELDS)."""
    f = _wifi_link_fields(link_out, station_out, iwinfo_out)
    return tuple(f[k] for k in WIFI_LINK_FIELDS)


def _sample_wifi_link(cmd_runner, iface):
    """1 lan lay mau: chay 3 lenh, tra ve (dict truong, station_out, iwinfo_out)."""
    link_out = cmd_runner(f"iw dev {iface} link")
    station_out = cmd_runner(f"iw dev {iface} station dump")
    iwinfo_out = cmd_runner(f"iwinfo {iface} info 2>/dev/null")   # khong co iwinfo (laptop) -> bo qua
    return _wifi_link_fields(link_out, station_out, iwinfo_out), station_out, iwinfo_out


def _detect_wifi_cols(test_id, m, cmd_runner, tries=3, wait=2):
    """Nhu _detect_wifi_cols_raw nhung bo them cac cot ghi trong m['exclude_fields'] (vd driver khong cap nhat
    'tx_retries', khong co so do nhieu that 'noise_dbm'): cot do luon la 0 / -100 gay hieu nham nen khong ghi."""
    cols = _detect_wifi_cols_raw(test_id, m, cmd_runner, tries, wait)
    drop = set(m.get("exclude_fields") or [])
    if drop & set(cols):
        log(test_id, f"[RSSI] {m['iface']}: theo cau hinh exclude_fields nen bo cot: {', '.join(c for c in cols if c in drop)}")
    return [c for c in cols if c not in drop]


def _detect_wifi_cols_raw(test_id, m, cmd_runner, tries=3, wait=2):
    """Lay mau thu vai lan luc bat dau de biet THIET BI NAY thuc su bao duoc cot nao,
    roi chi tao cot do trong file (bo cot khong bao gio co so lieu, them cot bo
    sung neu co). Khong ket luan duoc (chua ket noi WiFi...) -> giu day du cot."""
    seen = set()
    for i in range(tries):
        try:
            f, _, _ = _sample_wifi_link(cmd_runner, m["iface"])
            seen |= {k for k, v in f.items() if v is not None}
            if f.get("_tx_bytes") is not None:
                seen.add("tx_mbps_avg")
            if f.get("_rx_bytes") is not None:
                seen.add("rx_mbps_avg")
            if f.get("_tx_packets") is not None and f.get("tx_retries") is not None:
                seen.add("tx_retry_pct")
        except Exception:
            pass
        if i < tries - 1:
            time.sleep(wait)
    if "freq_mhz" not in seen:
        log(test_id, f"[RSSI] {m['iface']}: chua doc duoc WiFi luc bat dau - giu day du cot.")
        return list(WIFI_LINK_FIELDS)
    # Luc bat dau chua co luu luong nen 'tx/rx bitrate' thuong chi la toc do cu (khong co MCS / do rong kenh), du
    # driver van bao du khi dang truyen -> neu driver co bao toc do cua chieu nao thi GIU cot mcs / width cua chieu do
    # (dung de bo cot nham, lam cot trong du luc do co so lieu that).
    for d_ in ("tx", "rx"):
        if f"{d_}_rate_mbps" in seen or f"{d_}_link_gen" in seen:
            seen |= {f"{d_}_mcs", f"{d_}_width_mhz"}
    cols = [k for k in WIFI_LINK_ALL if k in seen or k == "freq_mhz"]
    dropped = [k for k in WIFI_LINK_FIELDS if k not in cols]
    added = [k for k in WIFI_LINK_EXTRA_FIELDS + WIFI_LINK_DERIVED if k in cols]
    if dropped:
        log(test_id, f"[RSSI] {m['iface']}: thiet bi KHONG bao cac thong tin sau nen bo cot: {', '.join(dropped)}")
    if added:
        log(test_id, f"[RSSI] {m['iface']}: them cot thong tin thiet bi co bao: {', '.join(added)}")
    return cols


def _parse_wifi_assoclist(output):
    """Output cua 'iwinfo <iface> assoclist' - giao dien dang o CHE DO AP
    (vd phy0-ap0 tren miniPC), co the co NHIEU client dang ket noi cung luc.
    Moi client 1 dong dang '-55 dBm / -95 dBm (SNR 40)' (signal/noise/SNR)
    roi 2 dong 'RX: x MBit/s ...' / 'TX: x MBit/s ...' - lay trung binh tat
    ca client dang ket noi cho tung chi so."""
    sig_noise_snr = re.findall(r"(-?\d+)\s*dBm\s*/\s*(-?\d+)\s*dBm\s*\(SNR\s*(\d+)\)", output)
    rx_list = [float(x) for x in re.findall(r"RX:\s*([\d.]+)\s*MBit/s", output)]
    tx_list = [float(x) for x in re.findall(r"TX:\s*([\d.]+)\s*MBit/s", output)]

    n = len(sig_noise_snr)
    if n:
        avg_sig = round(sum(int(s) for s, _, _ in sig_noise_snr) / n, 1)
        avg_noise = round(sum(int(z) for _, z, _ in sig_noise_snr) / n, 1)
        avg_snr = round(sum(int(r) for _, _, r in sig_noise_snr) / n, 1)
    else:
        avg_sig = avg_noise = avg_snr = None
    avg_rx = round(sum(rx_list) / len(rx_list), 1) if rx_list else None
    avg_tx = round(sum(tx_list) / len(tx_list), 1) if tx_list else None
    return n, avg_sig, avg_noise, avg_snr, avg_rx, avg_tx


def _parse_ethtool(output):
    """Output cua 'ethtool <iface>' - toc do vat ly cua cong LAN co day."""
    m_speed = re.search(r"Speed:\s*(\d+)Mb/s", output)
    m_duplex = re.search(r"Duplex:\s*(\w+)", output)
    m_link = re.search(r"Link detected:\s*(yes|no)", output)
    speed = float(m_speed.group(1)) if m_speed else None
    link_up = 1 if (m_link and m_link.group(1) == "yes") else (0 if m_link else None)
    duplex_full = 1 if (m_duplex and m_duplex.group(1) == "Full") else (0 if m_duplex else None)
    return link_up, speed, duplex_full


# ---------------------------------------------------------------------------
# COT "BANG TAN" trong moi file ket qua + DOI BANG TAN AP (chi nut co khai
# bao "band_control" trong test_config.json - hien la nut 6, vi AP phy0-ap0 la
# cua chinh MiniPC). Cac nut khac khong dieu khien duoc AP nen chi GHI NHAN
# bang tan thuc te vao cot de nhan dien.
# ---------------------------------------------------------------------------
BAND_COL_SNAKE = "bang_tan"     # file ghi bang ReportWriter (header snake_case)
BAND_COL_BINARY = "Bang tan"    # file do chuong trinh nhi phan (nut 1-4) tu ghi
BAND_NOW = {}                   # test_id -> "5 GHz" | "2.4 GHz" | "6 GHz" | "LAN" | "?"
BAND_ORIG = {}                  # test_id -> cau hinh radio goc de khoi phuc sau test
BAND_ROW_LABELS = {}            # test_id -> {khoa_dong: nhan} cho file nhi phan


def _band_text(b):
    return {"2.4": "2.4 GHz", "5": "5 GHz", "6": "6 GHz"}.get(b, "?")


def band_label(test_id):
    """Nhan bang tan hien tai de ghi vao cot (do thread run_band_tracker cap nhat)."""
    return BAND_NOW.get(test_id, "?")


def _current_band_text(test_cfg):
    probes = _wifi_probes(test_cfg)
    if not probes:
        return "LAN"  # bai test di qua day: khong co bang tan WiFi
    return _band_text(band_of_freq(_probe_freq_mhz(test_cfg, probes[0])))


def run_band_tracker(test_id, test_cfg, interval=20):
    """Cap nhat BAND_NOW moi ~20 giay trong luc bai test chay, de moi dong ghi
    vao file ket qua deu co bang tan TAI THOI DIEM do (neu AP doi kenh giua
    chung, cot se doi theo)."""
    while is_running(test_id):
        try:
            BAND_NOW[test_id] = _current_band_text(test_cfg)
        except Exception:
            BAND_NOW[test_id] = "?"
        for _ in range(interval):
            if not is_running(test_id):
                break
            time.sleep(1)


def _label_band_column(test_id, xlsx_path, header_row=1):
    """Cho file do CHUONG TRINH NHI PHAN ghi (nut 1-4, tu ghi de ca file moi
    chu ky): them cot 'Bang tan' vao cuoi sheet Data. Dong nao xuat hien lan
    dau duoc gan bang tan hien tai va NHO lai (khoa = cot 1 + cot 2), nen du
    chuong trinh co ghi de lai file thi lan sau van dien dung nhan cu."""
    wb = load_workbook(xlsx_path)
    ws = wb.worksheets[0]
    if ws.max_row <= header_row:
        return
    col = next((c for c in range(1, ws.max_column + 1)
                if ws.cell(row=header_row, column=c).value == BAND_COL_BINARY), None)
    if col is None:
        col = ws.max_column + 1
        hc = ws.cell(row=header_row, column=col, value=BAND_COL_BINARY)
        src = ws.cell(row=header_row, column=col - 1)
        if src.has_style:
            hc._style = copy(src._style)
        ws.column_dimensions[get_column_letter(col)].width = 12
    labels = BAND_ROW_LABELS.setdefault(test_id, {})
    now = band_label(test_id)
    for r in range(header_row + 1, ws.max_row + 1):
        if ws.cell(row=r, column=1).value is None:
            continue
        key = (str(ws.cell(row=r, column=1).value),
               str(ws.cell(row=r, column=2).value) if col > 2 else "")
        cell = ws.cell(row=r, column=col)
        if cell.value:
            labels.setdefault(key, cell.value)
        else:
            cell.value = labels.setdefault(key, now)
    wb.save(xlsx_path)


def _row_with_band(test_id, parts, n_base):
    """Chuan hoa dong CSV ve DUNG n_base cot du lieu (them None / cat bot) roi
    gan bang tan vao cot cuoi - de cot 'bang_tan' khong bao gio bi xe dich
    khi 1 dong CSV bi thieu/thua truong."""
    parts = list(parts)
    if len(parts) != n_base:
        log(test_id, f"[!] Dong CSV co {len(parts)} truong, header co {n_base} cot - da "
                     f"{'bo sung' if len(parts) < n_base else 'cat bot'} cho khop.")
        parts = (parts + [None] * n_base)[:n_base]
    return parts + [band_label(test_id)]


def _ssh_script(ssh_target, script, timeout=60):
    r = subprocess.run(
        ["ssh", "-o", "StrictHostKeyChecking=no", "-o", "ConnectTimeout=8", ssh_target, "sh -s"],
        input=script, capture_output=True, text=True, timeout=timeout,
    )
    return (r.stdout or ""), (r.stderr or "")


def _uci_opt(target, opt, val):
    """Lenh uci dat 1 option, hoac xoa neu gia tri goc la rong (khong khai bao)."""
    if val:
        return f"uci set wireless.{target}.{opt}={shlex.quote(val)}"
    return f"uci -q delete wireless.{target}.{opt}"


# --------- Doi bang tan = doi SSID ma thiet bi ket noi --------------------
# Router phat 2 SSID rieng cho 2 bang tan (vd SSID-2.4G = 2.4 GHz,
# SSID-5G = 5 GHz) nen chi can cho thiet bi test ket noi vao SSID tuong
# ung - KHONG dong vao cau hinh router. 2 loai thiet bi:
#   kind "nmcli"       : laptop (NetworkManager)       - nut 1, 2
#   kind "openwrt_sta" : MiniPC, interface WiFi client - nut 6, 7, 8
#                        (phy0-sta0; AP phy0-ap0 cung radio nen di theo)
BAND_OWNER = {}   # khoa thiet bi -> test_id dang giu thiet bi o bang tan da doi


def _band_device_key(test_cfg):
    bc = test_cfg["band_control"]
    if bc.get("kind") == "nmcli":
        return ("local", bc["iface"])
    return ("ssh", test_cfg.get("ssh_host"))


def _band_probe(test_cfg):
    bc = test_cfg["band_control"]
    return {"iface": bc["iface"], "kind": "wifi_link",
            "target": "local" if bc.get("kind") == "nmcli" else "ssh"}


def _wait_band(test_cfg, wanted, tries=30, step=3):
    """Cho toi ~90 giay den khi thiet bi that su ket noi o dung bang tan."""
    probe = _band_probe(test_cfg)
    for _ in range(tries):
        time.sleep(step)
        mhz = _probe_freq_mhz(test_cfg, probe)
        if band_of_freq(mhz) == wanted:
            return mhz
    return None


# Tim radio + section wifi-iface cua interface STA bang "ubus call
# network.wireless status" (khoa cap 1 = ten radio, 1 dau tab; "section" nam
# truoc "ifname" trong cung 1 interface). So khop bang substr/index thay vi
# regex co \t de chay dung ca tren awk cua BusyBox.
_UCI_STA_SCRIPT = r'''IFACE=__IFACE__
RADIO=__RADIO__
SEC=__SEC__
if [ -z "$RADIO" ] || [ -z "$SEC" ]; then
  R=$(ubus call network.wireless status 2>/dev/null | awk -v ifc="$IFACE" 'substr($0,1,1)=="\t" && substr($0,2,1)=="\"" && index($0,"\": {") {split($0,a,"\""); cur=a[2]} index($0,"\"section\": \"") {split($0,b,"\""); sec=b[4]} index($0, "\"ifname\": \"" ifc "\"") {print cur " " sec; exit}')
  [ -z "$RADIO" ] && RADIO=${R%% *}
  [ -z "$SEC" ] && SEC=${R##* }
fi
[ -n "$RADIO" ] && [ -n "$SEC" ] || { echo "ERR:khong xac dinh duoc radio/section cua $IFACE (dat 'radio' va 'section' trong band_control)"; exit 1; }
iw list 2>/dev/null | grep -E '\* __PFREQ__(\.0)? MHz' | grep -v disabled | grep -q . || { echo "ERR:radio cua MiniPC khong ho tro bang tan nay (khong thay kenh __PFREQ__ MHz trong iw list)"; exit 1; }
echo "ORIG:$RADIO|$SEC|$(uci -q get wireless.$RADIO.band)|$(uci -q get wireless.$RADIO.channel)|$(uci -q get wireless.$RADIO.htmode)|$(uci -q get wireless.$SEC.ssid)|$(uci -q get wireless.$SEC.key)|$(uci -q get wireless.$SEC.bssid)"
uci set wireless.$RADIO.band=__UBAND__
uci set wireless.$RADIO.channel=auto
uci set wireless.$RADIO.htmode=__HT__
uci set wireless.$SEC.ssid=__SSID__
uci set wireless.$SEC.key=__KEY__
uci -q delete wireless.$SEC.bssid
uci commit wireless
wifi reload 2>/dev/null || wifi
echo APPLIED
'''


def _apply_sta_uci(test_id, test_cfg, wanted):
    bc = test_cfg["band_control"]
    ssh_target = f"{test_cfg['ssh_user']}@{test_cfg['ssh_host']}"
    tgt = bc["ssids"][wanted]
    htmodes = {"2.4": "HT20", "5": "VHT80", **(bc.get("htmodes") or {})}
    script = (_UCI_STA_SCRIPT
              .replace("__IFACE__", shlex.quote(bc["iface"]))
              .replace("__RADIO__", shlex.quote(bc.get("radio") or ""))
              .replace("__SEC__", shlex.quote(bc.get("section") or ""))
              .replace("__PFREQ__", "2412" if wanted == "2.4" else "5180")
              .replace("__UBAND__", "2g" if wanted == "2.4" else "5g")
              .replace("__HT__", shlex.quote(htmodes[wanted]))
              .replace("__SSID__", shlex.quote(tgt["ssid"]))
              .replace("__KEY__", shlex.quote(tgt["key"])))
    try:
        out, err = _ssh_script(ssh_target, script)
    except Exception as e:
        return False, f"Khong chay duoc lenh doi bang tan tren MiniPC: {e}", None
    m_err = re.search(r"^ERR:(.*)$", out, re.M)
    if m_err:
        return False, f"Khong doi duoc bang tan: {m_err.group(1).strip()}", None
    m = re.search(r"ORIG:([^|\n]*)\|([^|\n]*)\|([^|\n]*)\|([^|\n]*)\|([^|\n]*)\|([^|\n]*)\|([^|\n]*)\|([^\n]*)", out)
    if not m:
        return False, f"Khong doc duoc cau hinh WiFi hien tai cua MiniPC (output: {(out + err).strip()[:200]})", None
    orig = {"kind": "openwrt_sta", "radio": m.group(1).strip(), "sec": m.group(2).strip(),
            "band": m.group(3).strip(), "channel": m.group(4).strip(), "htmode": m.group(5).strip(),
            "ssid": m.group(6).strip(), "key": m.group(7).strip(), "bssid": m.group(8).strip()}
    log(test_id, f"MiniPC {bc['iface']}: doi sang SSID '{tgt['ssid']}' ({wanted} GHz). Cau hinh GOC de khoi phuc: "
                 f"{orig['radio']} band={orig['band'] or '-'} channel={orig['channel'] or '-'} "
                 f"htmode={orig['htmode'] or '-'}; {orig['sec']} ssid={orig['ssid'] or '-'}")
    if "APPLIED" not in out:
        _restore_sta_uci(test_id, test_cfg, orig)
        return False, f"Lenh doi bang tan khong hoan tat: {(out + err).strip()[:200]}", None
    return True, f"MiniPC da ket noi SSID '{tgt['ssid']}'", orig


def _restore_sta_uci(test_id, test_cfg, orig):
    ssh_target = f"{test_cfg['ssh_user']}@{test_cfg['ssh_host']}"
    radio, sec = orig["radio"], orig["sec"]
    script = "\n".join([
        _uci_opt(radio, "band", orig["band"]),
        _uci_opt(radio, "channel", orig["channel"]),
        _uci_opt(radio, "htmode", orig["htmode"]),
        _uci_opt(sec, "ssid", orig["ssid"]),
        _uci_opt(sec, "key", orig["key"]),
        _uci_opt(sec, "bssid", orig["bssid"]),
        "uci commit wireless",
        "wifi reload 2>/dev/null || wifi",
        "echo RESTORED",
    ]) + "\n"
    try:
        out, err = _ssh_script(ssh_target, script)
        if "RESTORED" in out:
            log(test_id, f"Da khoi phuc WiFi MiniPC ve SSID goc '{orig['ssid']}' (band={orig['band'] or '-'}).")
        else:
            log(test_id, f"[!] Khoi phuc WiFi MiniPC co the that bai: {(out + err).strip()[:300]}")
    except Exception as e:
        log(test_id, f"[!] Khong khoi phuc duoc WiFi MiniPC ({orig['radio']}: band={orig['band']}, "
                     f"ssid={orig['ssid']}) - hay tu dat lai bang LuCI: {e}")


def _nmcli(args, timeout=60):
    r = subprocess.run(["nmcli"] + args, capture_output=True, text=True, timeout=timeout)
    return r.returncode, ((r.stdout or "") + (r.stderr or "")).strip()


def _apply_nmcli(test_id, test_cfg, wanted):
    bc = test_cfg["band_control"]
    iface, tgt = bc["iface"], bc["ssids"][wanted]
    if shutil.which("nmcli") is None:
        return False, "Khong tim thay 'nmcli' (NetworkManager) tren laptop nay.", None
    rc, out = _nmcli(["-g", "GENERAL.CONNECTION", "device", "show", iface])
    conn = out.strip() if rc == 0 and out.strip() not in ("", "--") else ""
    _nmcli(["device", "wifi", "rescan", "ifname", iface])
    time.sleep(3)  # cho quet xong de thay SSID dich
    _, names = _nmcli(["-g", "NAME", "connection", "show"])
    if tgt["ssid"] in names.splitlines():
        rc, out = _nmcli(["connection", "up", "id", tgt["ssid"], "ifname", iface])
    else:
        rc, out = _nmcli(["device", "wifi", "connect", tgt["ssid"], "password", tgt["key"], "ifname", iface])
    if rc != 0:
        return False, f"nmcli khong ket noi duoc '{tgt['ssid']}': {out[:200]}", None
    orig = {"kind": "nmcli", "iface": iface, "conn": conn}
    log(test_id, f"Laptop ({iface}): ket noi SSID '{tgt['ssid']}' ({wanted} GHz). Ket noi goc de khoi phuc: {conn or '-'}")
    return True, f"Laptop da ket noi SSID '{tgt['ssid']}'", orig


def _restore_nmcli(test_id, test_cfg, orig):
    if not orig.get("conn"):
        log(test_id, "[!] Khong biet ket noi WiFi goc cua laptop de khoi phuc - laptop dang o SSID cua bai test.")
        return
    try:
        rc, out = _nmcli(["connection", "up", "id", orig["conn"], "ifname", orig["iface"]])
        log(test_id, f"Da khoi phuc laptop ve ket noi goc '{orig['conn']}'." if rc == 0
            else f"[!] Khoi phuc ket noi goc '{orig['conn']}' that bai: {out[:200]}")
    except Exception as e:
        log(test_id, f"[!] Khong khoi phuc duoc ket noi WiFi goc '{orig['conn']}': {e}")


def apply_band(test_id, test_cfg, wanted):
    """Doi thiet bi test sang bang tan 'wanted' bang cach ket noi SSID cua
    bang tan do, roi XAC NHAN tan so that. That bai -> KHOI PHUC ket noi goc.
    Tra ve (ok, thong_bao). Neu thiet bi da o dung bang tan thi khong doi gi."""
    bc = test_cfg["band_control"]
    if wanted not in (bc.get("ssids") or {}):
        return False, f"Chua khai bao SSID cho bang {wanted} GHz trong band_control.ssids cua bai test."
    key = _band_device_key(test_cfg)
    owner = BAND_OWNER.get(key)
    if owner and owner != test_id and is_running(owner) and SELECTED_BAND.get(owner) != wanted:
        return False, (f"Bai test '{owner}' dang giu thiet bi nay o bang {SELECTED_BAND.get(owner)} GHz - "
                       f"khong the doi sang {wanted} GHz luc nay. Doi bai kia xong hoac bam Huy.")
    mhz = _probe_freq_mhz(test_cfg, _band_probe(test_cfg))
    if band_of_freq(mhz) == wanted:
        return True, f"thiet bi da o dung bang tan ({mhz} MHz), khong can doi"
    if bc.get("kind") == "nmcli":
        ok, msg, orig = _apply_nmcli(test_id, test_cfg, wanted)
        restore = _restore_nmcli
    else:
        ok, msg, orig = _apply_sta_uci(test_id, test_cfg, wanted)
        restore = _restore_sta_uci
    if not ok:
        return False, msg
    mhz = _wait_band(test_cfg, wanted)
    if mhz is None:
        restore(test_id, test_cfg, orig)
        return False, (f"Da doi sang SSID '{bc['ssids'][wanted]['ssid']}' nhung thiet bi khong ket noi duoc o bang "
                       f"{wanted} GHz sau ~90 giay (sai mat khau? SSID khong phat? radio khong ho tro bang tan nay?). "
                       f"Da khoi phuc ket noi goc.")
    BAND_ORIG[test_id] = orig
    BAND_OWNER[key] = test_id
    time.sleep(5)  # on dinh DHCP/ket noi truoc khi bat dau do
    return True, f"{msg} ({mhz} MHz)"


def restore_band(test_id, test_cfg, orig):
    if orig["kind"] == "nmcli":
        _restore_nmcli(test_id, test_cfg, orig)
    else:
        _restore_sta_uci(test_id, test_cfg, orig)
    key = _band_device_key(test_cfg)
    if BAND_OWNER.get(key) == test_id:
        BAND_OWNER.pop(key, None)


def _test_number(test_id):
    """So thu tu bai test (tu nhan 'N. ...' trong config, khong thi theo vi tri) - dung dat ten sheet."""
    try:
        for i, t in enumerate(load_config()["tests"]):
            if t["id"] == test_id:
                m = re.match(r"\s*(\d+)\s*\.", t.get("label", ""))
                return int(m.group(1)) if m else i + 1
    except Exception:
        pass
    return 0


ACTIVE_RUNS = {}                 # test_id -> thong tin lan chay DANG CHAY can dong bo vao file ngay
ACTIVE_RUNS_LOCK = threading.Lock()


def _daily_conf():
    conf = dict(DAILY_DEFAULTS)
    conf.update(load_config().get("daily_report") or {})
    return conf


def _daily_path(ctx, conf):
    day = ctx.get("date") or datetime.date.today().isoformat()
    return os.path.join(RESULTS_DIR, conf.get("dir", "daily"), f"ket_qua_{day}.xlsx")


def _run_signature(files):
    """Dau van cac file cua lan chay (duong dan, mtime, kich thuoc) - doi nghia la co du lieu moi."""
    sig = []
    for f in list(files):
        try:
            st = os.stat(f["path"])
            sig.append((f["path"], st.st_mtime_ns, st.st_size))
        except OSError:
            pass
    return tuple(sig)


def _daily_sources(test_id, test_cfg, files):
    """Danh sach nguon (file cua lan chay) -> sheet trong file ngay. Ten sheet xac dinh theo (so bai test, ten file)."""
    prefix = f"T{_test_number(test_id)}"
    used, sources = set(), []
    for f in list(files):
        if not os.path.exists(f["path"]) or os.path.getsize(f["path"]) == 0:
            continue
        stem = os.path.splitext(f["base"])[0]
        base = daily_report.safe_sheet_name(f"{prefix}_rssi" if f["kind"] == "rssi" else f"{prefix}_{stem}")
        sheet, k = base, 2
        while sheet in used:
            sheet = daily_report.safe_sheet_name(base[:27] + f"_{k}")
            k += 1
        used.add(sheet)
        src = {"path": f["path"], "sheet": sheet}
        if (f["kind"] == "bai_test" and test_cfg.get("chart_mode") == "pivot_by_target"
                and f["base"] == test_cfg.get("watch_xlsx")):
            src["group_col"] = test_cfg.get("group_col", "Target")
            src["exclude"] = test_cfg.get("chart_exclude_cols") or []
        sources.append(src)
    return sources


def _daily_sync(entries, conf, final=False):
    """Dong bo cac lan chay (list entry trong ACTIVE_RUNS) vao file ngay. Tra ve True neu ghi duoc."""
    by_path = {}
    for e in entries:
        by_path.setdefault(_daily_path(e["ctx"], conf), []).append(e)
    ok_all = True
    for path, group in by_path.items():
        runs, sigs = [], {}
        for e in group:
            sigs[e["run_key"]] = _run_signature(e["files"])      # lay TRUOC khi doc: neu doi trong luc doc se dong bo lai
            tid = e["test_id"]
            runs.append({"test_id": tid, "run_key": e["run_key"], "start_dt": e["ctx"].get("start") or datetime.datetime.now(),
                         "band_text": e["ctx"].get("band_txt") or "?",
                         "cancelled": bool(final and was_cancelled(tid)), "final": bool(final),
                         "test_label": e["cfg"].get("label") or tid,
                         "sources": _daily_sources(tid, e["cfg"], e["files"]),
                         "log": (lambda m, tid=tid: log(tid, m))})
        try:
            res = daily_report.sync_runs_into_daily(path, runs, sql_export_on=bool(conf.get("sql_export", True)),
                                                    drop_columns=conf.get("drop_columns"))
        except Exception as ex:
            ok_all = False
            for e in group:
                if final or time.time() - e.get("last_err_ts", 0) > 300:
                    e["last_err_ts"] = time.time()
                    log(e["test_id"], f"[!] Khong ghi duoc file ngay {path}: {ex} (se thu lai; du lieu van o file cua lan chay: "
                                      + ", ".join(f["path"] for f in e["files"]) + ")")
            continue
        for e in group:
            r = res.get(e["run_key"]) or {}
            if r.get("merged"):
                e["sig"] = sigs[e["run_key"]]
                e["synced"] = True
                set_state(e["test_id"], daily_xlsx=path)
                if r.get("new") or final:
                    log(e["test_id"], (f"Da chot ket qua lan chay vao file ngay: {path}" if final else
                                       f"Bat dau ghi vao file ngay (cap nhat lien tuc): {path}")
                        + f" | nhan '{r['label']}' | " + ", ".join(f"sheet {n} ({rows} dong)" for n, rows in r["merged"])
                        + (f" | SQL: {r['sql']}" if r.get("sql") else ""))
                if r.get("sql_error") and (final or time.time() - e.get("last_sql_err_ts", 0) > 300):
                    e["last_sql_err_ts"] = time.time()
                    log(e["test_id"], f"[!] Khong xuat duoc file SQL: {r['sql_error']} (file Excel van cap nhat binh thuong).")
            elif final:
                for p_, why in r.get("skipped", []):
                    log(e["test_id"], f"[!] Khong gop {os.path.basename(p_)} vao file ngay: {why}.")
    return ok_all


def _daily_sync_loop():
    """Luong nen: moi ~sync_interval_sec giay, bai test nao co file doi (co du lieu moi) thi cap nhat file ngay.
    Neu 1 lan dong bo mat nhieu thoi gian (file ngay lon) thi tu gian chu ky."""
    wait = 0.0
    while True:
        try:
            conf = _daily_conf()
            time.sleep(max(float(conf.get("sync_interval_sec", 20)), wait))
            if not conf.get("enabled", True):
                continue
            with ACTIVE_RUNS_LOCK:
                entries = list(ACTIVE_RUNS.values())
            due = [e for e in entries if _run_signature(e["files"]) != e.get("sig")]
            if due:
                t0 = time.time()
                _daily_sync(due, conf)
                wait = 3 * (time.time() - t0)
            else:
                wait = 0
        except Exception as ex:
            print(f"[daily_sync] loi: {ex}")
            time.sleep(10)


def register_daily_run(test_id, test_cfg):
    """Goi luc bai test bat dau: dang ky de luong nen dong bo lien tuc vao file ngay."""
    ctx = RUN_CTX.get(test_id) or {}
    with ACTIVE_RUNS_LOCK:
        ACTIVE_RUNS[test_id] = {"test_id": test_id, "cfg": test_cfg, "ctx": ctx, "files": RUN_FILES[test_id],
                                "run_key": (ctx.get("start") or datetime.datetime.now()).strftime("%Y%m%d%H%M%S%f"),
                                "sig": None}


def _finalize_daily(test_id, test_cfg, files, aux_threads, ctx):
    """Bai test ket thuc: cho cac thread phu dong file, dong bo LAN CUOI (chot ket qua, danh dau '(huy)' neu bi huy),
    ngung theo doi; xoa file rieng cua lan chay neu daily_report.keep_run_files=false va da ghi thanh cong."""
    conf = _daily_conf()
    with ACTIVE_RUNS_LOCK:
        entry = ACTIVE_RUNS.get(test_id)
    if not entry or entry["files"] is not files:       # lan chay khac da thay the (hoac khong dang ky)
        entry = {"test_id": test_id, "cfg": test_cfg, "ctx": ctx, "files": files, "sig": None,
                 "run_key": (ctx.get("start") or datetime.datetime.now()).strftime("%Y%m%d%H%M%S%f")}
    if conf.get("enabled", True):
        deadline = time.time() + 40
        for t in aux_threads:
            t.join(timeout=max(0.1, deadline - time.time()))
        ok = _daily_sync([entry], conf, final=True)
        if not entry.get("synced"):
            log(test_id, "Khong co du lieu nao cua lan chay nay de ghi vao file ngay.")
    else:
        ok = False
    with ACTIVE_RUNS_LOCK:
        if ACTIVE_RUNS.get(test_id) is entry:
            ACTIVE_RUNS.pop(test_id, None)
    if ok and entry.get("synced") and not conf.get("keep_run_files", True):
        for f in files:
            try:
                os.remove(f["path"])
            except OSError:
                pass


def _run_test_with_band_restore(runner, test_id, test_cfg):
    """Chay runner cua bai test; khi xong (het gio / Huy / loi) tra thiet bi ve
    ket noi truoc khi doi (tru khi band_control.restore_after=false), roi gop ket qua vao file Excel cua ngay."""
    files = RUN_FILES.setdefault(test_id, [])           # giu tham chieu list cua CHINH lan chay nay
    aux_threads = RUN_AUX_THREADS.setdefault(test_id, [])
    ctx = dict(RUN_CTX.get(test_id) or {})
    try:
        runner(test_id, test_cfg)
    finally:
        try:
            orig = BAND_ORIG.pop(test_id, None)
            bc = test_cfg.get("band_control") or {}
            if orig and bc.get("restore_after", True):
                restore_band(test_id, test_cfg, orig)
            elif orig:
                log(test_id, "Giu nguyen bang tan da doi (restore_after=false).")
                BAND_OWNER.pop(_band_device_key(test_cfg), None)
        except Exception as e:
            log(test_id, f"[!] Loi khi tra bang tan: {e}")
        try:
            _finalize_daily(test_id, test_cfg, files, aux_threads, ctx)
        except Exception as e:
            log(test_id, f"[!] Loi khi gop vao file ngay: {e}")


def _lan_link_cmd(iface):
    """OpenWRT thuong KHONG co 'ethtool' (nen 3 cot eth1_* luon trong). Doc
    thang /sys/class/net/<iface>/{carrier,speed,duplex} - luon co san tren
    moi Linux, khong can cai them goi nao."""
    return (f'for f in carrier speed duplex; do '
            f'echo "$f=$(cat /sys/class/net/{iface}/$f 2>/dev/null)"; done')


def _parse_lan_sysfs(output):
    """Tra ve (link_up, speed_mbps, duplex_full), cung dang voi _parse_ethtool.
    speed = -1 (hoac rong) khi day chua cam -> None."""
    def grab(key):
        m = re.search(rf"^{key}=(\S*)", output, re.M)
        return m.group(1) if m else ""
    carrier, speed, duplex = grab("carrier"), grab("speed"), grab("duplex")
    link_up = int(carrier) if carrier in ("0", "1") else None
    try:
        sp = float(speed)
        speed_mbps = sp if sp > 0 else None
    except ValueError:
        speed_mbps = None
    duplex_full = 1 if duplex == "full" else (0 if duplex == "half" else None)
    return link_up, speed_mbps, duplex_full


def run_rssi_monitor(test_id, cfg):
    """Chay SONG SONG voi runner chinh cua bai test (khoi dong tu api_start
    neu config co "rssi_monitors"). Tu dung khi bai test chinh dung (dua
    hoan toan vao is_running(test_id) - khong co co rieng, khong can xu ly
    Huy rieng vi bai test chinh da lo phan do)."""
    monitors = cfg.get("rssi_monitors") or []
    if not monitors:
        return
    ssh_target = f"{cfg['ssh_user']}@{cfg['ssh_host']}" if cfg.get("ssh_host") else None

    def runner_for(m):
        # SSH: chi lay STDOUT (stderr chua canh bao OpenSSH, de lam ban output)
        if m.get("target", "local") == "local":
            return _run_local_cmd
        return lambda c, _t=ssh_target: _run_ssh_cmd_split(_t, c)[0]

    # Biet truoc thiet bi bao duoc cot WiFi nao de khong tao cot luon trong
    wifi_cols = {m["iface"]: _detect_wifi_cols(test_id, m, runner_for(m))
                 for m in monitors if m["kind"] == "wifi_link"}
    headers = _rssi_headers(monitors, wifi_cols) + [BAND_COL_SNAKE]
    xlsx_path = new_output_path(test_id, "rssi.xlsx", kind="rssi")
    rw = ReportWriter(xlsx_path, headers=headers, title=f"RSSI / toc do vat ly - {cfg.get('label', test_id)}")
    log(test_id, f"Do song song RSSI/toc do vat ly ({len(monitors)} nguon), ghi vao {xlsx_path}")

    rssi_raw_logged = {}
    band_warned = {}
    wifi_prev = {}   # iface -> (thoi_diem, bo dem) cua lan lay mau truoc, de tinh cot DERIVED
    while is_running(test_id):
        row = [str(datetime.datetime.now())[:19]]
        for m in monitors:
            n_cols = len(wifi_cols[m["iface"]]) if m["kind"] == "wifi_link" else RSSI_KIND_COLS[m["kind"]]
            try:
                iface = m["iface"]
                cmd_runner = runner_for(m)
                if m["kind"] == "wifi_link":
                    f, station_out, iwinfo_out = _sample_wifi_link(cmd_runner, iface)
                    now_t = time.time()
                    f.update(_wifi_derived(f, wifi_prev.get(iface), now_t))
                    wifi_prev[iface] = (now_t, {k: f.get(k) for k in ("_tx_bytes", "_rx_bytes", "_tx_packets", "tx_retries")})
                    row += [f[k] for k in wifi_cols[iface]]
                    want_band = SELECTED_BAND.get(test_id)
                    if want_band and f["freq_mhz"] is not None:
                        cur_band = band_of_freq(f["freq_mhz"])
                        if cur_band != want_band and band_warned.get(iface) != cur_band:
                            band_warned[iface] = cur_band
                            log(test_id, f"[CANH BAO BANG TAN] {iface} da chuyen sang "
                                         f"{cur_band or 'khong xac dinh'} GHz ({f['freq_mhz']} MHz) trong khi "
                                         f"bai test chon {want_band} GHz - du lieu tu thoi diem nay co the lech.")
                        elif cur_band == want_band:
                            band_warned.pop(iface, None)
                    # Ghi RAW output vao log o lan do dau tien va moi khi RSSI khong doc duoc -
                    # de doi chieu neu thiet bi in khac mong doi.
                    key = (iface, "raw_logged")
                    if f["rssi_dbm"] is None or not rssi_raw_logged.get(key):
                        rssi_raw_logged[key] = True
                        log(test_id, f"[RAW {iface}] iw station dump:\n{station_out.strip()[:1500]}"
                                     + (f"\n[RAW {iface}] iwinfo info:\n{iwinfo_out.strip()[:600]}" if iwinfo_out.strip() else ""))
                elif m["kind"] == "wifi_ap_assoclist":
                    out = cmd_runner(f"iwinfo {iface} assoclist")
                    row += list(_parse_wifi_assoclist(out))
                elif m["kind"] == "lan_ethtool":
                    parsed = _parse_lan_sysfs(cmd_runner(_lan_link_cmd(iface)))
                    if parsed[0] is None:  # sysfs khong co -> thu ethtool
                        parsed = _parse_ethtool(cmd_runner(f"ethtool {iface}"))
                    row += list(parsed)
            except Exception as e:
                log(test_id, f"[!] Do RSSI loi ({m.get('label', m.get('iface'))}): {e}")
                row += [None] * n_cols
        try:
            rw.append_row(row + [band_label(test_id)])
        except Exception as e:
            log(test_id, f"[!] Ghi file RSSI loi: {e}")
        for _ in range(60):
            if not is_running(test_id):
                break
            time.sleep(1)

    rw.finalize()
    log(test_id, "Da dung do RSSI/toc do vat ly (cung luc voi bai test chinh).")


# ---------------------------------------------------------------------------
# Ping toi dia chi TUY CHINH (nguoi dung tu nhap tren UI) - CHI danh cho cac
# bai test co "custom_ping_supported": true trong config (nut 1, 3). Ly do
# phai lam RIENG the nay: wifi_ping_test/lan_ping_test la binary DA BIEN
# DICH SAN, khong co ma nguon, va lenh --help cua chinh no xac nhan KHONG
# CO co nao de them dia chi ping tuy y (chi co -b/-p/-i/-g/-o/-c/-W, 3 dich
# Facebook/Google/YouTube nam CUNG hardcode trong binary) - nen khong the
# "truyen tham so" vao binary duoc, phai tu ping rieng bang lenh he thong.
# ---------------------------------------------------------------------------

MAX_CUSTOM_PING_TARGETS = 5  # gioi han de 1 chu ky (60s) khong bi keo qua dai


def _run_local_argv(argv, timeout=15):
    """Giong _run_local_cmd nhung dung list (khong qua shell) - an toan hon
    khi tham so co the la du lieu nguoi dung tu go (dia chi ping tuy chinh),
    tranh moi rui ro shell-injection du kha nang khai thac thuc te la thap
    (chi chay tren may cua chinh nguoi dung)."""
    r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    return (r.stdout or "") + (r.stderr or "")


def _parse_ping_summary(output):
    """Doc phan tom tat cuoi cung cua lenh 'ping -c N' tren Linux, vd:
    '4 packets transmitted, 4 received, 0% packet loss, time 3005ms'
    'rtt min/avg/max/mdev = 12.345/13.456/14.567/0.789 ms'
    Dong rtt CHI xuat hien khi co it nhat 1 goi tra ve - mat 100% se khong
    co dong nay, cac gia tri rtt tra ve None."""
    m_stats = re.search(
        r"(\d+)\s+packets transmitted,\s+(\d+)\s+(?:packets\s+)?received.*?"
        r"([\d.]+)%\s+packet loss", output,
    )
    sent = int(m_stats.group(1)) if m_stats else None
    recv = int(m_stats.group(2)) if m_stats else None
    loss = float(m_stats.group(3)) if m_stats else None

    m_rtt = re.search(r"=\s*([\d.]+)/([\d.]+)/([\d.]+)/([\d.]+)", output)
    if m_rtt:
        rtt_min, rtt_avg, rtt_max, rtt_mdev = (float(x) for x in m_rtt.groups())
    else:
        rtt_min = rtt_avg = rtt_max = rtt_mdev = None
    return sent, recv, loss, rtt_min, rtt_avg, rtt_max, rtt_mdev


def run_custom_ping_monitor(test_id, cfg, targets):
    """Chay SONG SONG voi runner chinh (nut 1, 3), tu ping toi cac dia chi
    NGUOI DUNG TU NHAP tren UI - vi binary chinh khong ho tro dieu nay (xem
    ghi chu o tren). Lay mau moi 60 giay (giong chu ky cua binary chinh),
    ghi ra file .xlsx RIENG trong cung thu muc ket qua cua bai test, dung
    DUNG ten cot/thu tu cot nhu file goc cua binary de de doi chieu.
    Moi phan tu trong 'targets' co the la:
    - "tiktok.com"           -> Ten va Dia chi deu la "tiktok.com"
    - "TikTok:tiktok.com"    -> Ten = "TikTok", Dia chi = "tiktok.com"
    """
    parsed_targets = []
    for t in targets:
        t = (t or "").strip()
        if not t:
            continue
        if ":" in t:
            name, addr = t.split(":", 1)
            name, addr = name.strip(), addr.strip()
            if name and addr:
                parsed_targets.append((name, addr))
                continue
        parsed_targets.append((t, t))
    parsed_targets = parsed_targets[:MAX_CUSTOM_PING_TARGETS]
    if not parsed_targets:
        return

    iface = cfg.get("ping_iface")
    count = cfg.get("ping_count", 4)
    timeout_s = cfg.get("ping_timeout_sec", 2)

    # Dung DUNG ten cot va thu tu cot nhu file .xlsx goc cua wifi_ping_test/
    # lan_ping_test de doi chieu 2 file de dang.
    headers = ["Thoi gian", "Ten", "Dia chi", "Trang thai", "Goi gui", "Goi nhan",
               "Mat goi (%)", "RTT Min (ms)", "RTT Avg (ms)", "RTT Max (ms)", "Jitter/mdev (ms)",
               BAND_COL_BINARY]
    xlsx_path = new_output_path(test_id, "custom_ping.xlsx")
    rw = ReportWriter(xlsx_path, headers=headers, title=f"Ping tuy chinh - {cfg.get('label', test_id)}")
    log(test_id, f"Ping tuy chinh toi: {', '.join(addr for _, addr in parsed_targets)} (ghi vao {xlsx_path})")

    while is_running(test_id):
        for name, addr in parsed_targets:
            argv = ["ping"]
            if iface:
                argv += ["-I", iface]
            argv += ["-c", str(count), "-W", str(timeout_s), addr]
            ts = str(datetime.datetime.now())[:19]
            try:
                out = _run_local_argv(argv, timeout=count * timeout_s + 10)
                sent, recv, loss, rmin, ravg, rmax, rmdev = _parse_ping_summary(out)
                status = "OK" if (recv or 0) > 0 else "MAT KET NOI"
                row = [ts, name, addr, status, sent, recv, loss, rmin, ravg, rmax, rmdev]
            except Exception as e:
                log(test_id, f"[!] Ping tuy chinh loi ({addr}): {e}")
                row = [ts, name, addr, "LOI", None, None, None, None, None, None, None]
            try:
                rw.append_row(row + [band_label(test_id)])
            except Exception as e:
                log(test_id, f"[!] Ghi file ping tuy chinh loi: {e}")
        for _ in range(60):
            if not is_running(test_id):
                break
            time.sleep(1)

    rw.finalize()
    log(test_id, "Da dung ping tuy chinh (cung luc voi bai test chinh).")


# ---------------------------------------------------------------------------
# Multicast tuy chinh (nut 5, 7) - validate dinh dang + kiem tra THAT SU co
# du lieu truoc khi cho chay ca bai test 1 tieng. Nut 6 KHONG co muc nay vi
# no khong tu doc 1 dia chi multicast cu the (chi dem so client udpxy dang
# ket noi that, khong tu tao luong doc thu).
# ---------------------------------------------------------------------------

def _validate_multicast_target(ip_str, port_val):
    """Tra ve chuoi loi (str) neu khong hop le, hoac None neu hop le."""
    ip_str = (ip_str or "").strip()
    if not ip_str:
        return "chua nhap dia chi IP"
    try:
        ip_obj = ipaddress.ip_address(ip_str)
    except ValueError:
        return f"'{ip_str}' khong phai dia chi IP hop le"
    if not ip_obj.is_multicast:
        return f"'{ip_str}' khong nam trong dai multicast (224.0.0.0 - 239.255.255.255)"
    try:
        port_int = int(port_val)
    except (TypeError, ValueError):
        return f"cong '{port_val}' khong hop le"
    if not (1 <= port_int <= 65535):
        return f"cong {port_int} phai trong khoang 1-65535"
    return None


def _check_multicast_has_traffic(ssh_target, iface, ip_str, port_int, capture_sec=3):
    """Kiem tra THAT SU co du lieu multicast dang chay tai dia chi nay hay
    khong, bang cach nho mini PC tu 'ffmpeg' doc thu vai giay (giong dung
    co che ma bai test That se dung) - CHU Y: dung ffmpeg (co join dung
    multicast group o tang socket) thay vi tcpdump don thuan, vi tcpdump
    thu dong (khong join group) co the KHONG thay goi tin nao ca neu switch
    mang co bat IGMP snooping (loc goi multicast khoi cac cong chua join),
    du du lieu van dang chay that - se bao 'khong co du lieu' SAI.
    Tra ve (True, output) neu phat hien du lieu, (False, output) neu khong."""
    # KHONG dung lenh "timeout" (miniPC OpenWRT khong co - BusyBox rut gon):
    # chay ffmpeg nen + watchdog "sleep; kill" bang shell thuan. Neu khong co
    # du lieu, ffmpeg bi kill va output khong co dong "Input #0".
    # Thiet bi co 2 interface cung dai mang (day + WiFi) va route mac dinh di qua WiFi (vd NanoPi R5C) thi ffmpeg
    # join multicast theo route mac dinh -> ra WiFi. "?localaddr=<IP cua {iface}>" ep join ra dung cong can kiem tra.
    remote_cmd = (
        'FF=/tmp/ffmpeg-static/ffmpeg; [ -x "$FF" ] || FF=ffmpeg; '
        f'LIP=$(ip -4 addr show {shlex.quote(str(iface))} 2>/dev/null | grep -oE "inet [0-9.]+" | awk \'{{print $2}}\' | head -1); '
        'Q=""; [ -n "$LIP" ] && Q="?localaddr=$LIP"; '
        'L=/tmp/dash_mc_probe.$$.log; '
        f'"$FF" -v info -i "udp://@{ip_str}:{port_int}$Q" -t {capture_sec} -f null - '
        '</dev/null >"$L" 2>&1 & P=$!; '
        f'( sleep {capture_sec + 3}; kill $P 2>/dev/null ) </dev/null >/dev/null 2>&1 & W=$!; '
        'wait $P 2>/dev/null; kill $W 2>/dev/null; cat "$L"; rm -f "$L"'
    )
    try:
        out = _run_ssh_cmd(ssh_target, remote_cmd, timeout=capture_sec + 8)
    except Exception as e:
        return False, f"Khong ket noi/chay kiem tra qua SSH duoc: {e}"
    if re.search(r"Input #0", out):
        return True, out
    return False, out


# ---------------------------------------------------------------------------
# Quet thiet bi trong mang (cung dai WiFi/LAN voi may chay dashboard.py) -
# cho tinh nang ping tuy chinh (nut 1, 3) VA thay dia chi SSH cho nut 5/6/7:
# 1 danh sach thiet bi CHUNG (toan cuc, khong con tach rieng theo tung nut)
# quet tren TAT CA cac interface ma cac bai test dang dung (wlp0s20f3,
# enp0s31f6...), nguoi dung co the:
#  - Tick chon 1 thiet bi thuong -> dung lam dich ping tuy chinh (nut 1, 3)
#  - Danh dau 1 thiet bi la "MiniPC (SSH)" -> khi thiet bi do duoc tick chon,
#    dia chi SSH cua nut 5/6/7 se TU DONG doi sang dia chi thiet bi do thay
#    vi dung dia chi co dinh trong config - CHI 1 thiet bi duoc giu vai tro
#    nay tai 1 thoi diem (chon thiet bi moi se tu bo danh dau thiet bi cu),
#    tranh nham lan ap script OpenWRT/LXC dac thu vao 1 thiet bi khac.
# Danh sach duoc LUU LAI (khong chi hien thoi diem quet) trong 1 file .json
# DUY NHAT, de lan sau mo lai van thay thiet bi cu (du dang offline) - moi
# lan quet lai se cap nhat dung trang thai online/offline cho TAT CA thiet
# bi da biet, khong xoa thiet bi cu di.
# ---------------------------------------------------------------------------

DEVICES_DIR = os.path.join(APP_DIR, "known_devices")
GLOBAL_DEVICES_PATH = os.path.join(DEVICES_DIR, "global.json")


def _load_global_devices():
    if os.path.exists(GLOBAL_DEVICES_PATH):
        try:
            with open(GLOBAL_DEVICES_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def _save_global_devices(devices):
    os.makedirs(DEVICES_DIR, exist_ok=True)
    with open(GLOBAL_DEVICES_PATH, "w", encoding="utf-8") as f:
        json.dump(devices, f, ensure_ascii=False, indent=2)


def _get_iface_network(iface):
    """Doc IP/CIDR cua 1 interface LOCAL (may dang chay dashboard.py), tra
    ve (own_ip_str, ipaddress.IPv4Network) hoac (None, None) neu khong doc
    duoc (vd interface khong ton tai, chua co IP, hoac day mang chua cam -
    NO-CARRIER)."""
    try:
        out = subprocess.run(
            ["ip", "-4", "-o", "addr", "show", iface],
            capture_output=True, text=True, timeout=5,
        ).stdout
        m = re.search(r"inet\s+([\d.]+)/(\d+)", out)
        if not m:
            return None, None
        own_ip, prefix = m.group(1), int(m.group(2))
        net = ipaddress.ip_network(f"{own_ip}/{prefix}", strict=False)
        return own_ip, net
    except Exception:
        return None, None


def _ping_one(iface, ip, timeout_s=1):
    try:
        r = subprocess.run(
            ["ping", "-I", iface, "-c", "1", "-W", str(timeout_s), str(ip)],
            capture_output=True, timeout=timeout_s + 2,
        )
        return r.returncode == 0
    except Exception:
        return False


def _resolve_hostname(ip):
    """Doan ten thiet bi qua reverse-DNS/mDNS - CO THE thuong that bai tren
    mang WiFi thuong (nhieu thiet bi khong dang ky ten), khong sao ca, chi
    la thong tin tham khao them, khong anh huong den viec chon lam dich."""
    try:
        old_timeout = socket.getdefaulttimeout()
        socket.setdefaulttimeout(1)
        try:
            name, _, _ = socket.gethostbyaddr(str(ip))
            return name
        finally:
            socket.setdefaulttimeout(old_timeout)
    except Exception:
        return None


def _scan_one_iface(iface):
    """Quet 1 interface, tra ve dict {ip_str: mac_or_None}. Bo qua nhe
    nhang (tra ve {}) neu interface khong co IP (vd day LAN chua cam) -
    KHONG lam loi ca qua trinh quet nhieu interface."""
    own_ip, net = _get_iface_network(iface)
    if not net or net.num_addresses > 1024:
        return {}
    hosts = [h for h in net.hosts() if str(h) != own_ip]
    alive = set()
    with concurrent.futures.ThreadPoolExecutor(max_workers=64) as ex:
        futures = {ex.submit(_ping_one, iface, h): h for h in hosts}
        for fut in concurrent.futures.as_completed(futures):
            h = futures[fut]
            try:
                if fut.result():
                    alive.add(str(h))
            except Exception:
                pass
    mac_map = {}
    try:
        out = subprocess.run(
            ["ip", "neigh", "show", "dev", iface],
            capture_output=True, text=True, timeout=5,
        ).stdout
        for line in out.splitlines():
            parts = line.split()
            if not parts:
                continue
            ip_part = parts[0]
            state = parts[-1]
            mac = None
            if "lladdr" in parts:
                mi = parts.index("lladdr") + 1
                if mi < len(parts):
                    mac = parts[mi]
            if mac:
                mac_map[ip_part] = mac
            if state not in ("FAILED", "INCOMPLETE"):
                alive.add(ip_part)
    except Exception:
        pass
    return {ip_str: mac_map.get(ip_str) for ip_str in alive}


def scan_all_devices(ifaces):
    """Quet TAT CA interface duoc truyen vao (bo qua rieng le neu 1 cai
    khong co IP, vd day LAN chua cam), gop lai thanh 1 danh sach thiet bi
    DUY NHAT, cap nhat file luu toan cuc. Thiet bi thay o nhieu interface
    se co truong 'ifaces' liet ke tat ca."""
    per_iface = {}
    for iface in ifaces:
        per_iface[iface] = _scan_one_iface(iface)

    all_alive = {}  # ip -> {"mac":..., "ifaces": set()}
    for iface, found in per_iface.items():
        for ip_str, mac in found.items():
            entry = all_alive.setdefault(ip_str, {"mac": None, "ifaces": set()})
            entry["ifaces"].add(iface)
            if mac:
                entry["mac"] = mac

    known = _load_global_devices()
    now = str(datetime.datetime.now())[:19]

    # Cap nhat trang thai online/offline cho TAT CA thiet bi da biet tu
    # truoc - KHONG xoa thiet bi khong thay lan nay, chi danh dau offline.
    # Vai tro "role" (vd "minipc") luon duoc GIU NGUYEN qua moi lan quet.
    for ip_str, info in known.items():
        info["online"] = ip_str in all_alive
        if info["online"]:
            info["last_seen"] = now
            if all_alive[ip_str]["mac"]:
                info["mac"] = all_alive[ip_str]["mac"]
            info["ifaces"] = sorted(all_alive[ip_str]["ifaces"])
        info.setdefault("role", None)

    # Them thiet bi MOI phat hien duoc trong lan quet nay
    for ip_str, data in all_alive.items():
        if ip_str not in known:
            known[ip_str] = {
                "ip": ip_str,
                "mac": data["mac"],
                "hostname": _resolve_hostname(ip_str),
                "online": True,
                "ifaces": sorted(data["ifaces"]),
                "role": None,
                "first_seen": now,
                "last_seen": now,
            }

    _save_global_devices(known)
    return list(known.values())


def _sort_devices(devices):
    """Sap xep: online truoc, offline sau; trong moi nhom sap theo IP tang
    dan. Dung try/except rieng cho tung phan tu de 1 ban ghi hong (thieu
    truong 'ip', vd du lieu cu) khong lam vo toan bo response."""
    def key(d):
        try:
            parts = [int(x) for x in str(d.get("ip", "")).split(".")]
        except Exception:
            parts = [999, 999, 999, 999]
        return (not d.get("online"), parts)
    devices.sort(key=key)
    return devices


# --- Che do phat hien thiet bi: "mqtt" (mac dinh) hoac "ip_scan" (quet dai IP
# nhu truoc, giu lai de dung khi can). Chon bang "device_discovery" trong
# test_config.json. ---
MQTT = None   # MqttDeviceManager (khoi tao boi init_device_discovery)


def _use_mqtt():
    try:
        return load_config().get("device_discovery", "mqtt") == "mqtt"
    except Exception:
        return True


def init_device_discovery():
    """Bat broker MQTT cua dashboard (Mosquitto) va bat dau theo doi thiet bi
    ket noi. Goi 1 lan luc khoi dong dashboard."""
    global MQTT
    cfg = load_config()
    if cfg.get("device_discovery", "mqtt") != "mqtt":
        return None

    def laptop_ip():
        # IP laptop tren interface WiFi/LAN ma cac bai test khai bao - thiet bi dung dia chi nay de toi broker
        for iface in [t.get("ping_iface") for t in cfg["tests"] if t.get("ping_iface")]:
            ip, _ = _get_iface_network(iface)
            if ip:
                return ip
        return None

    MQTT = MqttDeviceManager(APP_DIR, cfg.get("mqtt"), advertise_resolver=laptop_ip,
                             log=lambda m: print(m, flush=True))
    MQTT.start()
    return MQTT


def _loopback_only():
    return request.remote_addr in ("127.0.0.1", "::1", None)


@app.route("/api/devices")
def api_get_devices():
    """Tra ve danh sach thiet bi DA BIET (nhanh, khong quet gi)."""
    try:
        if _use_mqtt():
            return jsonify({"devices": MQTT.snapshot() if MQTT else []})
        devices = _sort_devices(list(_load_global_devices().values()))
        return jsonify({"devices": devices})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/scan_devices", methods=["POST"])
def api_scan_devices():
    """Nut 'Lam moi'. Che do MQTT: khong quet mang - danh sach do thiet bi tu
    bao cao nen chi tra ve trang thai moi nhat. Che do ip_scan: quet dai IP
    nhu truoc (tat ca interface 'ping_iface' cua cac bai test)."""
    try:
        if _use_mqtt():
            return jsonify({"devices": MQTT.snapshot() if MQTT else []})
        cfg = load_config()
        ifaces = sorted({t["ping_iface"] for t in cfg["tests"] if t.get("ping_iface")})
        if not ifaces:
            return jsonify({"error": "Khong co bai test nao khai bao 'ping_iface' de quet."}), 400
        devices = _sort_devices(scan_all_devices(ifaces))
        return jsonify({"devices": devices})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/devices/role", methods=["POST"])
def api_set_device_role():
    """Danh dau (hoac bo danh dau) 1 thiet bi la 'minipc' (thiet bi test dung
    cho SSH) - CHI 1 thiet bi giu vai tro nay tai 1 thoi diem."""
    payload = request.get_json(silent=True) or {}
    role = payload.get("role")
    if role not in (None, "minipc"):
        return jsonify({"error": "role khong hop le"}), 400
    try:
        if _use_mqtt():
            dev_id = str(payload.get("id", "")).strip()
            if not MQTT or not MQTT.set_role(dev_id, role):
                return jsonify({"error": "khong tim thay thiet bi"}), 404
            return jsonify({"devices": MQTT.snapshot()})
        ip_str = str(payload.get("ip", "")).strip()
        devices = _load_global_devices()
        if ip_str not in devices:
            return jsonify({"error": "khong tim thay thiet bi"}), 404
        if role == "minipc":
            for d in devices.values():
                if d.get("role") == "minipc":
                    d["role"] = None
            devices[ip_str]["role"] = "minipc"
        else:
            devices[ip_str]["role"] = None
        _save_global_devices(devices)
        return jsonify({"devices": _sort_devices(list(devices.values()))})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/devices/forget", methods=["POST"])
def api_forget_device():
    """Xoa 1 thiet bi khoi danh sach (vd may da thanh ly). Neu no con ket noi
    thi se tu hien lai o lan bao cao ke tiep."""
    dev_id = str((request.get_json(silent=True) or {}).get("id", "")).strip()
    if not MQTT or not MQTT.forget(dev_id):
        return jsonify({"error": "khong tim thay thiet bi"}), 404
    return jsonify({"devices": MQTT.snapshot()})


@app.route("/api/mqtt/status")
def api_mqtt_status():
    if not MQTT:
        return jsonify({"broker": "disabled", "error": "MQTT dang tat (device_discovery != mqtt)"})
    return jsonify(MQTT.public_status())


@app.route("/api/mqtt/install_script")
def api_mqtt_install_script():
    """Script cai agent len thiet bi (co MAT KHAU thiet bi nam trong do) - chi
    cho phep goi tu chinh laptop (localhost), tranh may la trong mang lay duoc
    mat khau de ket noi vao broker."""
    if not _loopback_only():
        return Response("Chi truy cap duoc tu chinh laptop chay dashboard (localhost).\n", status=403, mimetype="text/plain")
    if not MQTT or not MQTT.creds:
        return Response("Broker MQTT chua san sang.\n", status=503, mimetype="text/plain")
    MQTT.write_agent_files()
    return Response(MQTT.install_script(), mimetype="text/plain")


@app.route("/api/mqtt/agent_script")
def api_mqtt_agent_script():
    if not _loopback_only():
        return Response("Chi truy cap duoc tu chinh laptop chay dashboard (localhost).\n", status=403, mimetype="text/plain")
    if not MQTT or not MQTT.creds:
        return Response("Broker MQTT chua san sang.\n", status=503, mimetype="text/plain")
    return Response(MQTT.agent_script(), mimetype="text/plain")


def log(test_id, msg):
    with STATE_LOCK:
        STATE.setdefault(test_id, {}).setdefault("log", [])
        STATE[test_id]["log"].append(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] {msg}")
        STATE[test_id]["log"] = STATE[test_id]["log"][-200:]


def set_state(test_id, **kwargs):
    with STATE_LOCK:
        STATE.setdefault(test_id, {})
        STATE[test_id].update(kwargs)


def is_running(test_id):
    with STATE_LOCK:
        return STATE.get(test_id, {}).get("running", False)


def was_cancelled(test_id):
    with STATE_LOCK:
        return STATE.get(test_id, {}).get("cancel_requested", False)


# ---------------------------------------------------------------------------
# Runner "local_wrapper_watch": chay 1 chuong trinh ngoai (vi du wifi_ping_test,
# wifi_speedtest cua ban - dung libxlsxwriter, GHI DE toan bo file moi chu ky
# scan). Vi chuong trinh ghi de ca file, dashboard se THEO DOI file (kiem tra
# moi 3s xem co thay doi khong) va TU DONG them lai sheet Charts ngay sau moi
# lan chuong trinh ghi de - nho vay chart van cap nhat gan nhu real-time.
# Sau DURATION_SEC, dashboard gui SIGINT (nhu Ctrl+C) de chuong trinh tu thoat
# gon gang (chuong trinh tu ghi lan cuoi truoc khi thoat).
# ---------------------------------------------------------------------------
def _watch_and_add_charts(test_id, cfg, xlsx_path, stop_event):
    last_mtime = None
    my_user = os.environ.get("SUDO_USER") or os.environ.get("USER") or os.getlogin()
    while not stop_event.is_set():
        try:
            if os.path.exists(xlsx_path):
                mtime = os.path.getmtime(xlsx_path)
                if mtime != last_mtime:
                    time.sleep(0.5)  # doi chuong trinh ghi xong han
                    if cfg.get("chown_after_write"):
                        r = subprocess.run(
                            ["sudo", "-n", "chown", f"{my_user}:{my_user}", xlsx_path],
                            capture_output=True, text=True,
                        )
                        if r.returncode != 0:
                            log(test_id, f"[!] sudo chown that bai (exit {r.returncode}): "
                                         f"{(r.stderr or r.stdout).strip()}")
                            log(test_id, f"[!] Kiem tra /etc/sudoers.d/: rule NOPASSWD cho chown co the "
                                         f"dang khop 1 duong dan CO DINH, khong con khop file MOI nay. "
                                         f"Can sua thanh dang wildcard, vd: "
                                         f"'{my_user} ALL=(ALL) NOPASSWD: /usr/bin/chown {my_user}:{my_user} "
                                         f"{os.path.dirname(xlsx_path)}/*'")
                    try:
                        _draw_charts_for(cfg, xlsx_path, test_id)
                        last_mtime = os.path.getmtime(xlsx_path)
                        log(test_id, "Da cap nhat sheet Charts.")
                    except Exception as e:
                        log(test_id, f"[!] Chua them duoc Charts (co the file dang duoc ghi): {e}")
        except Exception:
            pass
        stop_event.wait(3)


def _detect_gateway(iface):
    """Tu dong do gateway/router IP that su cua 1 interface cu the, bang
    cach hoi kernel routing (giong cach cac chuong trinh LAN da lam):
    'ip route get 8.8.8.8 oif <iface>' -> lay dia chi sau 'via'."""
    try:
        out = subprocess.run(
            ["ip", "route", "get", "8.8.8.8", "oif", iface],
            capture_output=True, text=True, timeout=5,
        ).stdout
        m = re.search(r"via (\d+\.\d+\.\d+\.\d+)", out)
        if m:
            return m.group(1)
    except Exception:
        pass
    return None


def run_local_wrapper_watch(test_id, cfg):
    set_state(test_id, running=True, cancel_requested=False, started_at=str(datetime.datetime.now()))
    # Moi lan chay tao 1 file MOI (khong ghi de file cu) trong thu muc rieng
    # cua test nay - "watch_xlsx" trong config gio chi la TEN FILE GOC (khong
    # con kem duong dan "results/") de suy ra ten file moi kem timestamp.
    xlsx_path = new_output_path(test_id, cfg["watch_xlsx"])
    set_state(test_id, xlsx=xlsx_path)
    duration = cfg.get("duration_sec", 3600)

    # "command" trong config gio dung placeholder {output} thay vi hardcode
    # duong dan - thay bang duong dan MOI vua tao o tren (bao trong ngoac
    # kep phong khi duong dan co khoang trang).
    command = cfg["command"].replace("{output}", f'"{xlsx_path}"')
    if cfg.get("auto_gateway_iface"):
        gw = _detect_gateway(cfg["auto_gateway_iface"])
        if gw:
            command = f"{command} -g {gw}"
            log(test_id, f"Tu dong nhan dien gateway cua {cfg['auto_gateway_iface']}: {gw}")
        else:
            log(test_id, f"[!] Khong tu nhan dien duoc gateway cho {cfg['auto_gateway_iface']} "
                          f"- chay lenh khong co -g (chuong trinh se dung gateway mac dinh cua no).")

    log(test_id, f"Chay lenh: {command}")
    stop_watch = threading.Event()
    watcher = threading.Thread(
        target=_watch_and_add_charts, args=(test_id, cfg, xlsx_path, stop_watch), daemon=True
    )
    watcher.start()

    try:
        proc = subprocess.Popen(
            # "cwd" tuong doi (vd "bin") duoc tinh tu goc repo, khong phu thuoc noi chay lenh python
            command, shell=True, cwd=os.path.join(APP_DIR, cfg.get("cwd", ".")),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
            preexec_fn=os.setsid,  # de gui SIGINT cho ca process group (vi chay qua "sudo")
        )
        register_proc(test_id, proc)

        def reader():
            for line in proc.stdout:
                log(test_id, line.rstrip())
        t = threading.Thread(target=reader, daemon=True)
        t.start()

        end_time = time.time() + duration
        while time.time() < end_time and is_running(test_id) and proc.poll() is None:
            time.sleep(1)

        if proc.poll() is None:
            reason = "Bi HUY theo yeu cau" if was_cancelled(test_id) else "Het gio"
            log(test_id, f"{reason} - gui SIGINT (nhu Ctrl+C) de chuong trinh tu thoat gon gang...")
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGINT)
            except Exception:
                proc.send_signal(signal.SIGINT)
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                log(test_id, "[!] Khong tu thoat sau 15s, buoc dung (SIGTERM).")
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                except Exception:
                    proc.terminate()
        t.join(timeout=5)
        log(test_id, f"Chuong trinh ket thuc, exit code {proc.returncode}")
    except Exception as e:
        log(test_id, f"[LOI] {e}")
    finally:
        stop_watch.set()
        time.sleep(1)
        if cfg.get("chown_after_write"):
            my_user = os.environ.get("SUDO_USER") or os.environ.get("USER") or os.getlogin()
            r = subprocess.run(["sudo", "-n", "chown", f"{my_user}:{my_user}", xlsx_path], capture_output=True, text=True)
            if r.returncode != 0:
                log(test_id, f"[!] sudo chown that bai (exit {r.returncode}): {(r.stderr or r.stdout).strip()}")
        try:
            _draw_charts_for(cfg, xlsx_path, test_id)
            log(test_id, "Da them sheet Charts lan cuoi.")
        except Exception as e:
            log(test_id, f"[!] Khong them duoc Charts lan cuoi: {e}")
        unregister_proc(test_id)
        set_state(test_id, running=False)


# ---------------------------------------------------------------------------
# Runner "ssh_streaming": SSH vao mini PC, chay script mau moi phut, doc
# stdout streaming real-time, ghi vao xlsx (co sheet Charts tu cap nhat).
# ---------------------------------------------------------------------------
def run_ssh_streaming_test(test_id, cfg):
    set_state(test_id, running=True, cancel_requested=False, started_at=str(datetime.datetime.now()))
    # "output_xlsx" trong config gio chi la TEN FILE GOC - moi lan chay tao
    # 1 file moi kem timestamp trong thu muc rieng cua test nay, khong con
    # ghi de len ket qua lan truoc.
    xlsx_path = new_output_path(test_id, cfg["output_xlsx"])
    rw = ReportWriter(xlsx_path, headers=list(cfg["headers"]) + [BAND_COL_SNAKE], title=cfg["title"])
    set_state(test_id, xlsx=xlsx_path)

    ssh_target = f"{cfg['ssh_user']}@{cfg['ssh_host']}"
    remote_script = cfg["remote_script"]

    log(test_id, f"Ket noi SSH toi {ssh_target} ...")
    cmd = ["ssh", "-o", "StrictHostKeyChecking=no", ssh_target, "sh -s"]

    try:
        proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, bufsize=1,
            preexec_fn=os.setsid,  # de nut Huy co the killpg toan bo process group
        )
        register_proc(test_id, proc)
        if not is_running(test_id):
            # Nguoi dung bam Huy ngay trong khoang thoi gian ngan truoc khi
            # proc kip tao xong (hiem, nhung ne cho chac) - dung ngay lap tuc.
            _graceful_kill(test_id, proc)
        proc.stdin.write(remote_script)
        proc.stdin.close()

        for line in proc.stdout:
            line = line.rstrip("\n")
            if not line:
                continue
            if line.startswith("CSV,"):
                parts = line.split(",")[1:]
                rw.append_row(_row_with_band(test_id, parts, len(cfg["headers"])))
                log(test_id, f"Mau moi: {parts}")
            else:
                log(test_id, line)
        proc.wait()
        log(test_id, f"SSH session ket thuc, exit code {proc.returncode}")
    except FileNotFoundError:
        log(test_id, "[LOI] Khong tim thay lenh 'ssh' tren may nay. Can cai OpenSSH client.")
    except Exception as e:
        log(test_id, f"[LOI] {e}")
    finally:
        rw.finalize()
        unregister_proc(test_id)
        set_state(test_id, running=False)


# ---------------------------------------------------------------------------
# Runner "ssh_streaming_multi": giong "ssh_streaming" nhung 1 phien SSH duy
# nhat co the sinh ra NHIEU dong CSV thuoc NHIEU "luong" (stream) khac nhau -
# dung cho bai test chay tren nhieu container LXC cung luc tren mini PC
# (vi du PC2 va PC3 ben trong PC1), moi container co bo cot rieng va duoc
# ghi ra 1 file .xlsx rieng (moi file co sheet Charts tu cap nhat rieng).
#
# remote_script quy uoc: moi dong ket qua bat dau bang "<TAG>," (TAG khop
# voi "tag" khai bao trong "streams" cua test_config.json), vi du:
#   echo "PC2,${TS},${RMIN},...".
# Cac dong khac (khong khop tag nao) chi duoc ghi vao log de xem, khong
# parse thanh du lieu.
# ---------------------------------------------------------------------------
def run_ssh_streaming_multi(test_id, cfg):
    set_state(test_id, running=True, cancel_requested=False, started_at=str(datetime.datetime.now()))

    # Ca 2 stream (PC2, PC3) thuoc CUNG 1 lan chay nut nay - dung 1 thu muc
    # rieng cho test_id nay va CHUNG 1 timestamp cho ca 2 file, de de doi
    # chieu (2 file cung 1 lan chay se co cung hau to thoi gian).
    test_dir = _out_dir(test_id, "bai_test")
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")

    writers = {}
    xlsx_paths = {}
    for s in cfg["streams"]:
        stem, ext = os.path.splitext(s["output_xlsx"])
        path = os.path.join(test_dir, f"{stem}{_band_tag(test_id)}_{ts}{ext}")
        writers[s["tag"]] = ReportWriter(path, headers=list(s["headers"]) + [BAND_COL_SNAKE],
                                         title=s.get("title", s["tag"]))
        xlsx_paths[s["tag"]] = path
    set_state(test_id, xlsx=xlsx_paths)

    ssh_target = f"{cfg['ssh_user']}@{cfg['ssh_host']}"
    remote_script = cfg["remote_script"]

    log(test_id, f"Ket noi SSH toi {ssh_target} ...")
    cmd = ["ssh", "-o", "StrictHostKeyChecking=no", ssh_target, "sh -s"]

    try:
        proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, bufsize=1,
            preexec_fn=os.setsid,  # de nut Huy co the killpg toan bo process group
        )
        register_proc(test_id, proc)
        if not is_running(test_id):
            _graceful_kill(test_id, proc)
        proc.stdin.write(remote_script)
        proc.stdin.close()

        for line in proc.stdout:
            line = line.rstrip("\n")
            if not line:
                continue
            matched = False
            for tag, rw in writers.items():
                prefix = f"{tag},"
                if line.startswith(prefix):
                    parts = line[len(prefix):].split(",")
                    n_base = len(next(s["headers"] for s in cfg["streams"] if s["tag"] == tag))
                    rw.append_row(_row_with_band(test_id, parts, n_base))
                    log(test_id, f"[{tag}] Mau moi: {parts}")
                    matched = True
                    break
            if not matched:
                log(test_id, line)
        proc.wait()
        log(test_id, f"SSH session ket thuc, exit code {proc.returncode}")
    except FileNotFoundError:
        log(test_id, "[LOI] Khong tim thay lenh 'ssh' tren may nay. Can cai OpenSSH client.")
    except Exception as e:
        log(test_id, f"[LOI] {e}")
    finally:
        for rw in writers.values():
            rw.finalize()
        unregister_proc(test_id)
        set_state(test_id, running=False)


# ---------------------------------------------------------------------------
# iPerf3 - so sanh throughput khi laptop noi qua WiFi so voi qua LAN, cung
# mot dich la MiniPC (giong cap doi WiFi/LAN da co o nut 1&3, 2&4). Khac voi
# 3 bai SSH truoc (remote_script chi in CSV ve qua 1 duong ong SSH duy
# nhat), bai nay can chinh may LAPTOP tu chay lenh "iperf3 -c" (client) tren
# CA 2 interface cua NO, con MiniPC chi dong vai tro iperf3 SERVER don gian
# (khoi dong 1 lan qua SSH luc dau, tat di luc ket thuc) - nen khong dung
# duoc khuon "ssh_streaming" san co, phai viet runner rieng.
# ---------------------------------------------------------------------------

def _get_remote_iface_ip(ssh_target, iface):
    """Giong _get_iface_network() nhung doc IP cua 1 interface TREN MAY
    XA (MiniPC) qua SSH, thay vi tren may local."""
    try:
        out = _run_ssh_cmd(ssh_target, f"ip -4 -o addr show {iface}", timeout=8)
        m = re.search(r"inet\s+([\d.]+)/(\d+)", out)
        return m.group(1) if m else None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# TU NHAN DIEN interface WiFi (client/STA) cua MiniPC. Ten interface WiFi tren OpenWRT co the
# doi (phy0-sta0 -> phy1-sta1...) khi doi radio / khoi dong lai WiFi, va IP cua no cung doi theo
# DHCP - nen khong hardcode ten trong config. Dat "auto" (hoac ten cu) trong config; dashboard
# tu hoi MiniPC xem interface WiFi che do client nao dang co IP.
# ---------------------------------------------------------------------------
_WIFI_DETECT_CMD = (
    'for d in /sys/class/net/*; do i=${d##*/}; '
    '[ -d "$d/wireless" ] || [ -d "$d/phy80211" ] || continue; '
    'T=$(iw dev "$i" info 2>/dev/null | awk \'/type/{print $2; exit}\'); '
    'IP=$(ip -4 -o addr show "$i" 2>/dev/null | awk \'{split($4,a,"/"); print a[1]; exit}\'); '
    'echo "WIF $i ${T:-?} ${IP:--}"; done'
)


def _pick_wifi_iface(output, prefer=None):
    """Chon interface WiFi CLIENT tu output cua _WIFI_DETECT_CMD (dong 'WIF <ten> <type> <ip|->').
    Uu tien: 'prefer' neu van la client va con IP > client bat ky co IP > client chua co IP.
    Tra ve (iface, ip hoac None); (None, None) neu khong co interface WiFi client nao."""
    cands = []
    for line in (output or "").splitlines():
        f = line.split()
        if len(f) == 4 and f[0] == "WIF" and f[2] in ("managed", "?"):
            cands.append((f[1], None if f[3] == "-" else f[3]))
    if not cands:
        return None, None
    if prefer:
        for name, ip in cands:
            if name == prefer and ip:
                return name, ip
    for name, ip in cands:
        if ip:
            return name, ip
    return cands[0]


def _detect_minipc_wifi_iface(ssh_target, prefer=None):
    out, _ = _run_ssh_cmd_split(ssh_target, _WIFI_DETECT_CMD, timeout=20)
    return _pick_wifi_iface(out, prefer)


def _resolve_minipc_wifi_ifaces(test_id, test_cfg):
    """Thay 'auto' / ten cu trong cac cho khai bao interface WiFi client cua MiniPC (minipc_wifi_iface,
    band_control.iface cua openwrt_sta, rssi_monitors wifi_link target ssh) bang interface that."""
    bc = test_cfg.get("band_control") or {}
    bc_sta = bc if bc.get("kind") == "openwrt_sta" else None
    mons = [m for m in (test_cfg.get("rssi_monitors") or [])
            if m.get("kind") == "wifi_link" and m.get("target", "local") != "local"]
    if not (test_cfg.get("minipc_wifi_iface") or bc_sta or mons):
        return
    declared = [test_cfg.get("minipc_wifi_iface"), bc_sta.get("iface") if bc_sta else None] + [m.get("iface") for m in mons]
    prefer = next((v for v in declared if v and str(v).lower() != "auto"), None)
    ssh_target = f"{test_cfg['ssh_user']}@{test_cfg['ssh_host']}"
    new_if, new_ip = _detect_minipc_wifi_iface(ssh_target, prefer)
    if not new_if:
        log(test_id, "[!] Khong tu nhan dien duoc interface WiFi client tren MiniPC (chua ket noi WiFi? "
                     "MiniPC khong co 'iw'?) - giu nguyen gia tri trong config.")
        return
    if test_cfg.get("minipc_wifi_iface"):
        test_cfg["minipc_wifi_iface"] = new_if
    if bc_sta:
        bc_sta["iface"] = new_if
    for m in mons:
        m["iface"] = new_if
    log(test_id, f"Tu nhan dien WiFi MiniPC: {new_if} ({new_ip or 'chua co IP'}).")


IPERF_LEGEND = ("tx = MiniPC GUI -> Laptop NHAN | rx = Laptop GUI -> MiniPC NHAN.  *_mbps = toc do ben NHAN; *_sender_mbps = ben GUI "
                "(gom ca phan gui lai).  DUONG DI: *_via = interface MiniPC thuc su mang luu luong (lan phai la eth0, wifi phai la "
                "phy0-sta0); *_via_mbps = toc do do tu bo dem byte cua interface do (phai xap xi *_sender_mbps); server_via = interface laptop.  "
                "WIFI do MOI GIAY trong luc chay iperf roi lay TRUNG BINH: *_rate_mbps = toc do PHY; *_retry_pct = ty le gui lai cua ben gui "
                "(0-100); *_phy_limit_mbps = tran PHY cua cac chang WiFi noi tiep dung chung kenh = 1/(1/r1+1/r2); "
                "*_eff_pct = toc do iperf / tran PHY (WiFi thuc te thuong dat khoang 50-65%).")

RSSI_SYNC_LEGEND = ("Moi dong = 1 chu ky do (cung timestamp + path voi file bai test), gop tu 2 luot iperf: cot tx_* lay tu luot iperf "
                    "chieu tx, cot rx_* lay tu luot chieu rx, cot chung (tan so, RSSI...) lay TRUNG BINH 2 luot. So WiFi la TRUNG BINH cua cac "
                    "anh chup lay moi giay trong luc iperf chay; tx_mbps_avg / rx_mbps_avg / tx_retry_pct tinh tu bo dem cong don truoc-sau luot do. "
                    "eth0_rx_mbps_avg = luu luong TRUNG BINH vao NanoPi qua cong LAN eth0 trong luot tx (router -> docker nhan); "
                    "eth0_tx_mbps_avg = luu luong ra khoi eth0 trong luot rx (docker gui -> router); tinh tu bo dem byte, gom ca header.")


IPERF_LEGEND_DOCKER = ("SO DO: docker (iperf3 server, tren day LAN cua NanoPi) -> LAN -> router/AP -> WiFi -> NanoPi.  "
                       "Moi so do duoc lay NGAY TAI interface WiFi cua NanoPi (CHI 1 chang WiFi).  "
                       "tx = NanoPi GUI (qua WiFi) -> docker NHAN | rx = docker GUI -> LAN -> router -> WiFi -> NanoPi NHAN.  "
                       "*_mbps = toc do ben NHAN; *_sender_mbps = ben GUI (gom ca phan gui lai).  *_via = interface NanoPi thuc su "
                       "mang luu luong (phai la interface WiFi); *_via_mbps = toc do do tu bo dem byte cua interface do.  "
                       "WIFI do MOI GIAY trong luc chay iperf roi lay TRUNG BINH: *_rate_mbps = toc do PHY cua NanoPi; "
                       "tx_ba_miss = so lan KHONG nhan duoc Block-Ack (khung gui di khong duoc xac nhan) trong luot do, doc tu debugfs "
                       "mt76 tx_stats - chi la CHI BAO GAN DUNG cho viec gui lai (driver mt7921u khong bao 'tx retries'); "
                       "tx_ba_miss_per_1k_txd = chia theo 1000 TXD (don vi gui) da gui, de so sanh giua cac luot (chieu rx ben gui la AP "
                       "nen khong do duoc); "
                       "*_phy_limit_mbps = tran PHY cua chang WiFi nay.  "
                       "*_airtime_pct = % THOI GIAN KENH NanoPi dang phat (chieu tx) / nhan (chieu rx) trong luot do, doc tu 'iw survey dump'; "
                       "*_chan_busy_pct = % thoi gian kenh bi thiet bi khac chiem (+ khung NanoPi nhan; khong gom phan NanoPi tu phat); "
                       "*_mbps_per_airtime = toc do iperf / ty le thoi gian duoc phat = toc do quy doi neu NanoPi dung 100% thoi gian kenh "
                       "(chi tinh khi airtime >= 5%). Kenh gan kin (airtime + busy gan 100%) thi toc do bi gioi han boi thoi gian kenh, "
                       "khong phai boi toc do PHY.")


def _best_rssi(snap):
    """RSSI cua 1 anh chup WiFi: 'signal' neu hop le, khong thi 'beacon signal avg' (nhieu driver Intel bao
    signal = 0 nhung van co beacon avg)."""
    if not snap:
        return None
    return snap.get("rssi_dbm") if snap.get("rssi_dbm") is not None else snap.get("beacon_rssi_avg_dbm")


def _iperf_link_cols(direction, docker=False):
    """Cot thong so WiFi do TRONG LUC chay iperf (cung dong voi ket qua)."""
    if docker:   # chi co 1 chang WiFi (NanoPi <-> AP), khong co laptop
        if direction == "tx":
            return ["tx_via_mbps", "tx_minipc_wifi_tx_rate_mbps", "tx_ba_miss", "tx_ba_miss_per_1k_txd",
                    "tx_phy_limit_mbps", "tx_airtime_pct", "tx_chan_busy_pct", "tx_mbps_per_airtime"]
        return ["rx_via_mbps", "rx_minipc_wifi_rx_rate_mbps", "rx_phy_limit_mbps",
                "rx_airtime_pct", "rx_chan_busy_pct", "rx_mbps_per_airtime"]
    if direction == "tx":   # MiniPC gui -> AP -> laptop nhan
        return ["tx_via_mbps", "tx_minipc_wifi_tx_rate_mbps", "tx_laptop_wifi_rx_rate_mbps", "tx_minipc_retry_pct",
                "tx_phy_limit_mbps", "tx_eff_pct"]
    return ["rx_via_mbps", "rx_laptop_wifi_tx_rate_mbps", "rx_minipc_wifi_rx_rate_mbps", "rx_laptop_retry_pct",
            "rx_phy_limit_mbps", "rx_eff_pct"]


def _iperf_headers(protocol, directions, docker=False):
    """Cot cho tung chieu: tx (MiniPC -> Laptop) va/hoac rx (Laptop -> MiniPC).
    RTT/cwnd chi co o chieu tx: day la so do cua BEN GUI (MiniPC, nhan duoc TCP_INFO
    cua chinh kernel nay); o chieu rx ben gui la laptop va iperf3 khong gui so nay ve.
    '*_via' / 'server_via' = interface THUC SU mang luu luong (doc tu bo dem byte truoc/sau
    moi lan do) - de biet duong 'lan'/'wifi' co di dung duong khong."""
    h = (["timestamp", "path", "minipc_ip", "server", "minipc_wifi_rssi_dbm"] if docker else
         ["timestamp", "path", "minipc_ip", "server_via", "laptop_wifi_rssi_dbm", "minipc_wifi_rssi_dbm"])
    for d in directions:
        if protocol == "udp":
            h += [f"{d}_mbps", f"{d}_jitter_ms", f"{d}_lost_percent"]
        else:
            h += [f"{d}_mbps", f"{d}_sender_mbps", f"{d}_retransmits"]
            if d == "tx":
                h += ["tx_rtt_avg_ms", "tx_rtt_max_ms", "tx_cwnd_kb"]
        h += [f"{d}_cpu_minipc_pct", f"{d}_via"] + _iperf_link_cols(d, docker)
    if docker:
        h.append("ghi_chu_loi")   # ly do 1 chieu bi trong (neu co)
    return h


def _iperf_block_len(protocol, direction, docker=False):
    return (5 if protocol == "udp" else (8 if direction == "tx" else 5)) + len(_iperf_link_cols(direction, docker))


def _split_iperf_output(out):
    """Tach output cua lenh SSH: JSON iperf3 + bo dem byte cac interface MiniPC truoc/sau + 3 anh chup
    WiFi MiniPC (truoc / GIUA luc chay / sau) + stderr. Khong co dau '@@' (kieu cu) -> chi co JSON.
    Tra ve (json, bo_dem_truoc, bo_dem_sau, stderr, {ten_muc: noi_dung})."""
    parts = re.split(r"^@@(BEFORE|AFTER|ERR|STB|STM|STA|LINK|TXB|TXA|SVB|SVA)[ \t]*$", out, flags=re.M)
    sections = dict(zip(parts[1::2], parts[2::2]))

    def counters(txt):
        res = {}
        for line in (txt or "").splitlines():
            f = line.split()
            if len(f) == 3 and f[1].isdigit() and f[2].isdigit():
                res[f[0]] = (int(f[1]), int(f[2]))        # (tx_bytes, rx_bytes)
        return res
    return (parts[0], counters(sections.get("BEFORE")), counters(sections.get("AFTER")),
            (sections.get("ERR") or "").strip(), sections)


# Doc thong ke truyen cua driver mt76 (MediaTek) trong debugfs cua phy ung voi interface WiFi cua MiniPC:
# 'BA miss count' = so lan khung gui di khong nhan duoc Block-Ack; 'AMSDU pack count of N MSDU in TXD' = so TXD da gui.
# In 1 dong 'TXS <ba_miss> <txd>' (khong in gi neu khong co file - driver khac / debugfs khong gan).
_MT76_TX_STATS_FN = r'''T() { P=$(iw dev __WIF__ info 2>/dev/null | awk '/wiphy/{print $2; exit}'); F=/sys/kernel/debug/ieee80211/phy$P/mt76/tx_stats; [ -r "$F" ] && awk '/BA miss count/{b=$4} /AMSDU pack count of/{t+=$9} END{print "TXS", b+0, t+0}' "$F"; }'''


def _parse_txs(txt):
    m = re.search(r"TXS\s+(\d+)\s+(\d+)", txt or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


def _txs_delta(before, after):
    """(so lan miss Block-Ack, miss tren moi 1000 TXD) trong khoang truoc/sau; None neu khong co so lieu."""
    if not before or not after:
        return None
    dba, dtxd = after[0] - before[0], after[1] - before[1]
    if dba < 0 or dtxd < 0:
        return None
    return (dba, round(1000.0 * dba / dtxd, 2) if dtxd > 0 else None)


# Thoi gian chiem kenh tu 'iw dev <if> survey dump' (khoi [in use], don vi ms, cong don): active = tong thoi gian do,
# busy = kenh bi chiem boi thiet bi KHAC (+ khung NanoPi nhan; KHONG gom phan NanoPi tu phat - xem do thuc te),
# receive / transmit = thoi gian NanoPi nhan / phat. In 1 dong 'SVY <active> <busy> <rx> <tx>'.
_SURVEY_FN = r'''SV() { iw dev __WIF__ survey dump 2>/dev/null | awk '/\[in use\]/{f=1;next} f&&/active time/{a=$4} f&&/busy time/{b=$4} f&&/receive time/&&!/BSS/{r=$4} f&&/transmit time/{print "SVY", a, b, r, $4; exit}'; }'''


def _parse_survey(txt):
    m = re.search(r"SVY\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)", txt or "")
    return tuple(int(x) for x in m.groups()) if m else None      # (active, busy, rx, tx) ms


def _survey_pcts(before, after):
    """% thoi gian kenh trong khoang truoc/sau: {'tx','rx','busy'}; None neu thieu so lieu hoac bo dem tu dat lai."""
    if not before or not after:
        return None
    d = [a - b for a, b in zip(after, before)]                   # active, busy, rx, tx
    if d[0] <= 0 or min(d) < 0:
        return None
    return {"tx": round(100.0 * d[3] / d[0], 1), "rx": round(100.0 * d[2] / d[0], 1),
            "busy": round(100.0 * d[1] / d[0], 1)}


def _snapshot(txt):
    """Van ban 'iw link' + 'iw station dump' + 'iwinfo info' (gop chung) -> dict truong WiFi, None neu rong."""
    return _wifi_link_fields(txt, txt, txt) if (txt or "").strip() else None


def _local_wifi_snapshot(iface):
    if not iface:
        return None
    try:
        return _wifi_link_fields(_run_local_cmd(f"iw dev {iface} link"), _run_local_cmd(f"iw dev {iface} station dump"))
    except Exception:
        return None


def _split_samples(text):
    """Phan 'STM' (nhieu anh chup, moi anh bat dau bang dong @@SAMPLE) -> danh sach dict truong WiFi."""
    snaps = [_snapshot(p) for p in (text or "").split("@@SAMPLE") if p.strip()]
    return [s for s in snaps if s]


_LAST_KEYS = ("freq_mhz", "tx_link_gen", "rx_link_gen", "tx_retries", "tx_failed", "rx_drop_misc")


def _agg_snaps(snaps):
    """Gop nhieu anh chup WiFi lay MOI GIAY trong luc chay iperf thanh 1 dict: TRUNG BINH cac so do (toc do PHY,
    MCS, do rong kenh, RSSI...), gia tri CUOI cho tan so / bo dem cong don. 'rx bitrate' cua iw chi la toc do cua
    KHUNG CUOI CUNG nhan duoc nen dao dong rat manh giua cac giay (da gap 24...526 Mbps trong cung 1 phut) - 1 anh
    chup don le khong dai dien duoc cho ca 5 giay do."""
    snaps = [s for s in snaps if s]
    if not snaps:
        return None
    out = {}
    for k in WIFI_LINK_ALL:
        vals = [s.get(k) for s in snaps if s.get(k) is not None]
        if not vals:
            out[k] = None
        elif k in _LAST_KEYS:
            out[k] = vals[-1]
        else:
            out[k] = round(sum(vals) / len(vals), 1)
    for k in ("_tx_bytes", "_rx_bytes", "_tx_packets"):
        out[k] = next((s[k] for s in reversed(snaps) if s.get(k) is not None), None)
    return out


def _retry_pct(before, after):
    """Ty le gui lai (%) giua 2 anh chup = retries / (packets + retries), luon trong 0..100. (Cach cu
    retries / packets co the vuot 100% vi 'tx retries' dem theo MPDU con 'tx packets' dem theo MSDU.)"""
    if not before or not after:
        return None
    r0, r1 = before.get("tx_retries"), after.get("tx_retries")
    p0, p1 = before.get("_tx_packets"), after.get("_tx_packets")
    if None in (r0, r1, p0, p1) or r1 < r0 or p1 < p0:
        return None
    dr, dp = r1 - r0, p1 - p0
    if r1 == 0 and dp >= 1000:
        return None   # bo dem 'tx retries' = 0 tu luc ket noi du da gui hang nghin goi => driver KHONG cap nhat bo dem nay
    return round(100.0 * dr / (dp + dr), 2) if (dp + dr) > 0 else None


def _wifi_derived_run(before, after, secs):
    """Cot tinh toan cho 1 lan do iperf (truoc/sau): toc do TX/RX thuc te qua interface WiFi va ty le gui lai."""
    out = dict.fromkeys(WIFI_LINK_DERIVED)
    if not before or not after or not secs or secs <= 0:
        return out

    def d(key):
        x, y = after.get(key), before.get(key)
        return (x - y) if (x is not None and y is not None and x >= y) else None
    dtx, drx = d("_tx_bytes"), d("_rx_bytes")
    if dtx is not None:
        out["tx_mbps_avg"] = round(dtx * 8 / secs / 1e6, 2)
    if drx is not None:
        out["rx_mbps_avg"] = round(drx * 8 / secs / 1e6, 2)
    out["tx_retry_pct"] = _retry_pct(before, after)
    return out


def _phy_limit(rates):
    """Tran toc do ly thuyet cua cac chang WiFi NOI TIEP dung chung 1 kenh (vd MiniPC -> AP -> laptop, ca hai la
    client cua cung 1 AP): moi goi chiem song LAN LUOT tung chang nen thoi gian cong lai: 1 / (1/r1 + 1/r2).
    1 chang -> chinh toc do do. Chang nao khong do duoc thi bo qua (tran tinh ra co the cao hon thuc te)."""
    rs = [r for r in rates if r and r > 0]
    return round(1.0 / sum(1.0 / r for r in rs), 1) if rs else None


def _via_mbps(before, after, via, idx, secs):
    """Toc do thuc te qua interface 'via' tinh tu bo dem byte cua kernel (gom ca header va goi gui lai) - de
    DOI CHIEU voi so cua iperf: phai xap xi *_sender_mbps (cao hon chut do header / goi gui lai)."""
    if not via or via not in before or via not in after or not secs:
        return None
    return round((after[via][idx] - before[via][idx]) * 8 / secs / 1e6, 1)


def _iperf_link_values(direction, mbps, via_mbps, lap, lap_b, lap_a, mini, mini_b, mini_a, wifi_involved, docker=False,
                       txs=None, svy=None):
    """Thong so WiFi cua 1 luot do, TRUNG BINH trong luc iperf chay (cung dong, cung thoi diem). wifi_involved:
    duong di cua MiniPC co qua WiFi khong (theo *_via) - neu di day thi cac so WiFi cua MiniPC khong co y nghia."""
    def g(snap, key):
        return snap.get(key) if snap else None
    if docker:   # docker -> LAN -> AP -> WiFi -> NanoPi: chi co chang WiFi cua NanoPi
        sv = svy if (svy and wifi_involved) else {}
        own = sv.get("tx" if direction == "tx" else "rx")          # % thoi gian kenh NanoPi phat (tx) / nhan (rx)
        busy = sv.get("busy")
        per_air = round(mbps / (own / 100.0), 1) if (mbps is not None and own is not None and own >= 5.0) else None
        if direction == "tx":
            mini_tx = g(mini, "tx_rate_mbps") if wifi_involved else None
            limit = _phy_limit([mini_tx])
            ba, per1k = (txs if (txs and wifi_involved) else (None, None))
            return [via_mbps, mini_tx, ba, per1k, limit, own, busy, per_air]
        mini_rx = g(mini, "rx_rate_mbps") if wifi_involved else None
        limit = _phy_limit([mini_rx])
        return [via_mbps, mini_rx, limit, own, busy, per_air]
    if direction == "tx":     # MiniPC gui -> AP -> laptop nhan
        mini_tx = g(mini, "tx_rate_mbps") if wifi_involved else None
        lap_rx = g(lap, "rx_rate_mbps")
        limit = _phy_limit([mini_tx, lap_rx])
        eff = round(100.0 * mbps / limit, 1) if (mbps is not None and limit) else None
        return [via_mbps, mini_tx, lap_rx, _retry_pct(mini_b, mini_a) if wifi_involved else None, limit, eff]
    lap_tx = g(lap, "tx_rate_mbps")   # laptop gui -> AP -> MiniPC nhan
    mini_rx = g(mini, "rx_rate_mbps") if wifi_involved else None
    limit = _phy_limit([lap_tx, mini_rx])
    eff = round(100.0 * mbps / limit, 1) if (mbps is not None and limit) else None
    return [via_mbps, lap_tx, mini_rx, _retry_pct(lap_b, lap_a), limit, eff]


def _sync_rssi_headers(monitors, wifi_cols):
    """Header file RSSI DONG BO voi iperf: them 'path' de noi voi dong cua file bai test. Moi chu ky 1 dong
    (khong con cot 'direction': cot tx_* / rx_* da tach san cho 2 chieu)."""
    h = _rssi_headers(monitors, wifi_cols)
    return [h[0], "path"] + h[1:] + [BAND_COL_SNAKE]


def _sync_rssi_row(monitors, wifi_cols, ts, path_name, direction, lan_link, mini, mini_b, mini_a,
                   lap, lap_b, lap_a, secs, band, lan_tput=None):
    """lan_tput = (tx_mbps, rx_mbps) trung binh cua interface LAN trong luot do (tu bo dem byte), cho monitor
    lan_ethtool co 'with_throughput'."""
    row = [ts, path_name]
    for m in monitors:
        if m["kind"] == "lan_ethtool":
            row += list(lan_link or (None, None, None))
            if m.get("with_throughput"):
                row += list(lan_tput or (None, None))
        elif m["kind"] == "wifi_link":
            if m.get("target", "local") == "local":
                agg, b, a = lap, lap_b, lap_a
            else:
                agg, b, a = mini, mini_b, mini_a
            vals = dict(agg or {})
            vals.update(_wifi_derived_run(b, a, secs))
            row += [vals.get(k) for k in wifi_cols[m["iface"]]]
        else:
            row += [None] * RSSI_KIND_COLS[m["kind"]]
    return row + [band]


def _sync_rssi_tags(monitors, wifi_cols):
    """Moi cot cua dong RSSI dong bo lay tu luot do nao khi gop 2 chieu: 'tx' (luot iperf chieu tx), 'rx' (luot chieu rx)
    hoac 'both' (cot chung -> trung binh). Cot eth0_tx_mbps_avg lay tu luot RX (docker gui ra qua eth0), eth0_rx_mbps_avg
    tu luot TX (du lieu di vao qua eth0 toi docker) - theo huong cua card mang eth0."""
    tags = ["both", "both"]                                   # timestamp, path
    for m in monitors:
        if m["kind"] == "lan_ethtool":
            tags += ["both", "both", "both"]
            if m.get("with_throughput"):
                tags += ["rx", "tx"]
        elif m["kind"] == "wifi_link":
            for k in wifi_cols[m["iface"]]:
                tags.append("tx" if k.startswith("tx_") else ("rx" if k.startswith("rx_") else "both"))
        else:
            tags += ["both"] * RSSI_KIND_COLS[m["kind"]]
    return tags + ["both"]                                    # bang tan


def _merge_rssi_rows(monitors, wifi_cols, rows_by_dir):
    """Gop dong RSSI cua luot tx va luot rx thanh 1 dong / chu ky. 1 chieu bi loi -> cot cua chieu do de trong."""
    tx, rx = rows_by_dir.get("tx"), rows_by_dir.get("rx")
    base = tx or rx
    out = []
    for i, tag in enumerate(_sync_rssi_tags(monitors, wifi_cols)):
        a = tx[i] if tx else None
        b = rx[i] if rx else None
        if tag == "tx":
            out.append(a)
        elif tag == "rx":
            out.append(b)
        elif a is not None and b is not None and a != b and all(isinstance(v, (int, float)) and not isinstance(v, bool)
                                                              for v in (a, b)):
            out.append(round((a + b) / 2.0, 1))               # cot chung (vd RSSI): trung binh 2 luot
        else:
            out.append(a if a is not None else b)
    assert len(out) == len(base), (len(out), len(base))
    return out


def _dominant_iface(before, after, idx, min_bytes=50_000):
    """Interface co luong byte tang NHIEU NHAT (idx 0 = tx, 1 = rx) trong khoang do;
    None neu khong co interface nao tang dang ke (khong xac dinh duoc)."""
    best, best_d = None, 0
    for i, (tx_rx_after) in after.items():
        if i in before:
            dlt = tx_rx_after[idx] - before[i][idx]
            if dlt > best_d:
                best, best_d = i, dlt
    return best if best_d >= min_bytes else None


def _local_if_bytes(ifaces):
    res = {}
    for i in ifaces:
        try:
            base = f"/sys/class/net/{i}/statistics"
            with open(f"{base}/tx_bytes") as f1, open(f"{base}/rx_bytes") as f2:
                res[i] = (int(f1.read()), int(f2.read()))
        except OSError:
            pass
    return res


def _local_iface_label(iface):
    """"wlp0s20f3 (WiFi 5 GHz)" hoac "enp0s31f6 (LAN)" - de biet chang cua LAPTOP la day hay WiFi."""
    if os.path.isdir(f"/sys/class/net/{iface}/wireless"):
        try:
            m = re.search(r"freq:\s*(\d+)", _run_local_cmd(f"iw dev {iface} link"))
            band = _band_text(band_of_freq(int(m.group(1)))) if m else "?"
        except Exception:
            band = "?"
        return f"{iface} (WiFi {band})"
    return f"{iface} (LAN)"


def _parse_iperf_block(data, protocol, direction):
    """JSON cua 1 lan chay iperf3 -> danh sach gia tri cua 1 khoi cot (_iperf_headers)."""
    end = data["end"]
    cpu = (end.get("cpu_utilization_percent") or {}).get("host_total")   # CPU cua client = MiniPC
    cpu = round(cpu, 1) if cpu is not None else None
    if protocol == "udp":
        sm = end["sum"]
        return [round(sm["bits_per_second"] / 1e6, 2), sm.get("jitter_ms"), sm.get("lost_percent"), cpu]
    recv = end["sum_received"]["bits_per_second"] / 1e6        # ben NHAN
    sent = end.get("sum_sent", {})                              # ben GUI
    sender = sent.get("bits_per_second")
    vals = [round(recv, 2), round(sender / 1e6, 2) if sender is not None else None, sent.get("retransmits")]
    if direction == "tx":
        snd = (end.get("streams") or [{}])[0].get("sender", {})
        rtt_mean, rtt_max, cwnd = snd.get("mean_rtt"), snd.get("max_rtt"), snd.get("max_snd_cwnd")
        vals += [round(rtt_mean / 1000, 2) if rtt_mean is not None else None,    # micro-giay -> ms
                 round(rtt_max / 1000, 2) if rtt_max is not None else None,
                 round(cwnd / 1024, 1) if cwnd is not None else None]            # byte -> KB
    vals.append(cpu)
    return vals


_DOCKER_INSPECT_FMT = "{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}{{.State.Running}}"


def _docker_server_status(ssh_target, container):
    """Hoi NanoPi ve container iperf3 server: (ip, dang_chay, van_ban_goc). IP doc lai tu 'docker inspect' nen
    container doi IP van nhan ra. ip = None neu khong tim thay container."""
    out, err = _run_ssh_cmd_split(ssh_target, "docker inspect -f '" + _DOCKER_INSPECT_FMT + "' " + container + " 2>&1", timeout=20)
    toks = (out or "").split()
    ip = next((t for t in toks if re.fullmatch(r"\d+\.\d+\.\d+\.\d+", t)), None)
    return ip, bool(toks) and toks[-1] == "true", ((out or "") + (err or "")).strip()


def _docker_ensure_server(test_id, ssh_target, container):
    """Dam bao container dang chay (docker start neu dung). Tra ve (ip, dang_chay)."""
    ip, running, raw = _docker_server_status(ssh_target, container)
    if not running:
        log(test_id, f"Container '{container}' chua chay - thu 'docker start' (daemon dockerd chay chua? "
                     f"container da tao chua?). Phan hoi: {raw[:150] or '(khong co)'}")
        _run_ssh_cmd_split(ssh_target, f"docker start {container} 2>&1", timeout=30)
        time.sleep(2)
        ip, running, raw = _docker_server_status(ssh_target, container)
    return ip, running


def run_iperf_wifi_vs_lan(test_id, cfg):
    """So sanh throughput khi MiniPC di ra mang QUA LAN (eth1) so voi QUA
    WiFi (phy0-sta0) - ca 2 duong deu toi CHUNG 1 phan doan mang vat ly
    (192.168.10.0/24) noi ca MiniPC lan laptop dang chay dashboard.py deu
    dang co mat. Vi hau het router dan dung KHONG co san iperf3 de lam
    server (va khong co SSH vao router de tu cai), giai phap kha thi la:
    dat iperf3 SERVER ngay tren CHINH LAPTOP nay (khong can cai gi them
    len router), con MiniPC dong vai CLIENT qua SSH, lan luot bind nguon
    qua tung interface cua no (-B) de kiem soat duong di. Ve mat do luong,
    ket qua tuong duong voi viec so sanh 2 duong len mang cua MiniPC, vi ca
    2 deu phai di qua dung phan doan vat ly do de toi duoc laptop."""
    set_state(test_id, running=True, cancel_requested=False, started_at=str(datetime.datetime.now()))
    ssh_target = f"{cfg['ssh_user']}@{cfg['ssh_host']}"
    port = cfg.get("iperf_port", 5201)
    duration = cfg.get("duration_sec", 3600)
    test_sec = cfg.get("iperf_test_sec", 5)
    protocol = cfg.get("protocol", "tcp")
    # iperf3 server chay tren laptop. 'iperf_server_target_iface' co the la 1 ten hoac DANH SACH
    # uu tien (vd ["enp0s31f6", "wlp0s20f3"]): dung interface DAU TIEN co IP. Nen uu tien cong
    # DAY cua laptop - neu laptop cung di qua WiFi thi chang WiFi do la nut that chung cua CA 2
    # duong 'lan' va 'wifi' cua MiniPC, ket qua khong con tach rieng duoc.
    cand = cfg.get("iperf_server_target_iface")
    cand = [cand] if isinstance(cand, str) else list(cand or [])
    server_iface = next((i for i in cand if _get_iface_network(i)[0]), cand[0] if cand else None)
    watch_local = [i for i in dict.fromkeys(cand + [server_iface]) if i]
    laptop_wifi = (cfg.get("laptop_wifi_iface")
                   or next((m["iface"] for m in cfg.get("rssi_monitors", [])
                            if m.get("kind") == "wifi_link" and m.get("target", "local") == "local"), None)
                   or next((i for i in watch_local if os.path.isdir(f"/sys/class/net/{i}/wireless")), None))
    # CHE DO DOCKER: iperf3 server la 1 container tren chinh NanoPi (day LAN), client chay tren NanoPi bind interface
    # WiFi => duong do: docker -> LAN -> router/AP -> WiFi -> NanoPi. Laptop khong nam tren duong do.
    docker_ctr = cfg.get("iperf_docker_container")
    docker_mode = bool(docker_ctr)
    if docker_mode:
        server_iface, watch_local, laptop_wifi = None, [], None
    end_time = time.time() + duration

    # Do CA 2 CHIEU cho moi duong (lan/wifi): tx = MiniPC gui -> laptop, rx = laptop gui
    # -> MiniPC (iperf3 -R). TCP khong co jitter/mat goi (chi UDP) nen thay bang so lieu
    # TCP that su co: toc do phia gui, retransmit, RTT, cwnd, CPU MiniPC.
    directions = [d for d in cfg.get("iperf_directions", ["tx", "rx"]) if d in ("tx", "rx")] or ["tx"]
    headers = _iperf_headers(protocol, directions, docker_mode)
    n_base = len(headers)   # so cot du lieu goc (cot 'bang_tan' them o cuoi)
    headers = headers + [BAND_COL_SNAKE]
    xlsx_path = new_output_path(test_id, "iperf_wifi_vs_lan.xlsx")
    rw = ReportWriter(xlsx_path, headers=headers, title=cfg.get("label", test_id))
    try:   # chu thich chieu tx/rx o dong 2 (dong trong giua tieu de va header)
        rw._ws["A2"] = IPERF_LEGEND_DOCKER if docker_mode else IPERF_LEGEND
        rw._ws["A2"].font = Font(italic=True, size=9, name="Arial", color="555555")
        rw.finalize()
    except Exception:
        pass
    set_state(test_id, xlsx=xlsx_path)

    # RSSI / toc do vat ly DONG BO voi tung luot iperf (thay cho lay mau moi phut 1 lan, khong khop thoi diem voi
    # luc iperf chay): moi luot do ghi 1 dong vao file rssi, cung timestamp + path + direction voi file bai test.
    rssi_monitors = list(cfg.get("rssi_monitors") or []) if cfg.get("rssi_sync_with_test") else []
    rw_rssi, rssi_wifi_cols = None, {}
    if rssi_monitors:
        def _mon_runner(m):
            if m.get("target", "local") == "local":
                return _run_local_cmd
            return lambda c: _run_ssh_cmd_split(ssh_target, c)[0]
        rssi_wifi_cols = {m["iface"]: _detect_wifi_cols(test_id, m, _mon_runner(m))
                          for m in rssi_monitors if m["kind"] == "wifi_link"}
        rssi_path = new_output_path(test_id, "rssi.xlsx", kind="rssi")
        rw_rssi = ReportWriter(rssi_path, headers=_sync_rssi_headers(rssi_monitors, rssi_wifi_cols),
                               title=f"RSSI / toc do vat ly DONG BO voi iperf - {cfg.get('label', test_id)}")
        try:
            rw_rssi._ws["A2"] = RSSI_SYNC_LEGEND
            rw_rssi._ws["A2"].font = Font(italic=True, size=9, name="Arial", color="555555")
            rw_rssi.finalize()
        except Exception:
            pass
        log(test_id, f"RSSI do DONG BO voi tung luot iperf, ghi vao {rssi_path}")

    server_proc = server_log_f = server_log_path = None
    server_label = None
    if docker_mode:
        server_ip, running = _docker_ensure_server(test_id, ssh_target, docker_ctr)
        server_ip = server_ip or cfg.get("iperf_docker_ip")
        if not server_ip or not running:
            log(test_id, f"[LOI] Container iperf3 server '{docker_ctr}' tren NanoPi khong chay duoc (docker ps -a de kiem tra; "
                         f"tao bang: docker run -d --name {docker_ctr} --network <ipvlan LAN> --ip <IP> --restart unless-stopped "
                         f"iperf-srv iperf3 -s).")
            set_state(test_id, running=False)
            return
        server_label = f"docker:{docker_ctr} {server_ip} (LAN)"
        log(test_id, f"iperf3 server = container '{docker_ctr}' ({server_ip}:{port}) tren day LAN cua NanoPi; "
                     f"client chay tren NanoPi bind interface WiFi.")
    else:
        server_ip, _ = _get_iface_network(server_iface)
        if not server_ip:
            log(test_id, f"[LOI] Khong doc duoc IP cua interface '{server_iface}' tren CHINH LAPTOP nay - "
                          f"khong the cho MiniPC biet phai gui du lieu iperf3 toi dau.")
            set_state(test_id, running=False)
            return

        # Diet truoc 1 ban iperf3 server CU con sot tu lan chay truoc bi ngat
        # giua chung (vd dashboard.py bi restart truoc khi kip don dep o khoi
        # "finally") - da gap dung bai hoc nay voi udpxy mo coi truoc do, nen
        # chu dong don truoc thay vi doi loi roi moi doan.
        try:
            subprocess.run(["pkill", "-f", f"iperf3 -s -p {port}"], capture_output=True, timeout=5)
            time.sleep(1)
        except Exception:
            pass

        log(test_id, f"Khoi dong iperf3 server NGAY TREN LAPTOP nay ({server_ip}:{port}, interface "
                     f"{_local_iface_label(server_iface)})...")
        if os.path.isdir(f"/sys/class/net/{server_iface}/wireless"):
            log(test_id, f"[LUU Y PHAM VI] iperf3 server dang nghe tren WiFi cua laptop ({server_iface}): chang WiFi cua "
                         f"LAPTOP la chung cho ca 2 duong 'lan' va 'wifi' nen tong toc do bi gioi han boi chang do. "
                         f"Chenh lech giua 2 dong chi phan anh phan MiniPC neu *_via cho thay 2 duong that su tach nhau. "
                         f"Cac cot *_rate_mbps / *_eff_pct cho thay chang nao dang la nut that.")
        # Ghi stdout/stderr ra FILE tren dia, KHONG dung PIPE - vi day la tien
        # trinh chay NEN SUOT 1 TIENG, neu dung PIPE ma khong ai doc, buffer
        # pipe cua he dieu hanh (thuong ~64KB) co the day len sau nhieu lan
        # client ket noi (moi chu ky 2 lan/phut x 60 phut), lam iperf3 bi TREO
        # khi no co gang ghi them - ghi file tranh han rui ro nay.
        server_log_path = os.path.join(RESULTS_DIR, f".iperf3_server_{test_id}.log")
        server_log_f = None
        try:
            server_log_f = open(server_log_path, "w")
            server_proc = subprocess.Popen(
                ["iperf3", "-s", "-p", str(port)],
                stdout=server_log_f, stderr=subprocess.STDOUT,
                preexec_fn=os.setsid,
            )
        except Exception as e:
            log(test_id, f"[LOI] Khong khoi dong duoc iperf3 server tren laptop (da cai 'iperf3' chua?): {e}")
            if server_log_f:
                try:
                    server_log_f.close()
                except Exception:
                    pass
            set_state(test_id, running=False)
            return
        time.sleep(1)
        if server_proc.poll() is not None:
            # In ra LOI THAT tu chinh iperf3 (vd "unable to start listener...:
            # Address already in use") thay vi doan chung chung - giup chan
            # doan dung nguyen nhan that ngay lan dau, khong phai thu lai mo.
            out = ""
            try:
                with open(server_log_path, "r") as f:
                    out = f.read().strip()
            except Exception:
                pass
            log(test_id, f"[LOI] iperf3 server vua khoi dong da tu thoat ngay: {out or '(khong co output)'}")
            set_state(test_id, running=False)
            return
        register_proc(test_id, server_proc)
        log(test_id, "iperf3 server tren laptop: OK.")

    # --bind-dev (iperf3 >= 3.10): ep goi ra DUNG interface. 'iperf3 -B' chi gan dia chi nguon; khi MiniPC co 2
    # interface cung dai mang (eth1 + phy0-sta0) kernel chon duong theo bang dinh tuyen nen dong 'lan' van co the
    # di qua WiFi - da gap that (ca 6 dong deu ra phy0-sta0). "auto" = dung neu iperf3 tren MiniPC ho tro.
    bd_cfg = cfg.get("iperf_bind_dev", "auto")
    bind_dev = False
    if bd_cfg:
        try:
            out, _ = _run_ssh_cmd_split(ssh_target, "iperf3 --version 2>&1 | head -1; "
                                                    "iperf3 --help 2>&1 | grep -c -e '--bind-dev'", timeout=15)
            lines = [l.strip() for l in out.strip().splitlines()]
            supported = bool(lines) and lines[-1].isdigit() and int(lines[-1]) > 0
            log(test_id, f"iperf3 tren MiniPC: {lines[0] if lines else '?'} - "
                         f"{'ho tro' if supported else 'KHONG ho tro'} --bind-dev.")
            if supported:
                bind_dev = True
            elif bd_cfg is True:
                log(test_id, "[!] iperf_bind_dev=true nhung iperf3 tren MiniPC khong co --bind-dev (can iperf3 >= 3.10) - bo qua.")
            else:
                log(test_id, "[CANH BAO PHAM VI] Khong ep duoc duong di (iperf3 tren MiniPC cu): dong 'lan' co the van di "
                             "qua WiFi. Xem cot tx_via/rx_via de biet duong that su.")
        except Exception as e:
            log(test_id, f"[!] Khong kiem tra duoc --bind-dev tren MiniPC: {e}")
    # (Tuy chon, mac dinh TAT) ARP flux: Linux tra loi ARP cho moi IP tren moi interface nen laptop co the gui du
    # lieu chieu rx toi dia chi eth1 nhung qua MAC cua WiFi -> khi da ep --bind-dev, goi toi nham interface bi bo.
    # iperf_arp_fix=true dat arp_ignore=1/arp_announce=2 TAM THOI (chi trong luc chay, tu khoi phuc khi ket thuc).
    arp_saved = {}
    if cfg.get("iperf_arp_fix", False):
        try:
            keys = ["net.ipv4.conf.all.arp_ignore", "net.ipv4.conf.all.arp_announce"]
            out, _ = _run_ssh_cmd_split(ssh_target, "; ".join(f"echo {k}=$(sysctl -n {k})" for k in keys), timeout=15)
            arp_saved = dict(l.strip().split("=", 1) for l in out.splitlines() if "=" in l)
            _run_ssh_cmd_split(ssh_target, f"sysctl -w {keys[0]}=1 {keys[1]}=2", timeout=15)
            log(test_id, f"Da dat TAM THOI arp_ignore=1, arp_announce=2 tren MiniPC (se khoi phuc ve {arp_saved} khi ket thuc).")
        except Exception as e:
            log(test_id, f"[!] Khong dat duoc arp_ignore/arp_announce: {e}")
    _scope_warns = {}
    paths = []
    if cfg.get("minipc_lan_iface") and not docker_mode:   # che do docker: LAN nam TRONG duong do, khong do rieng
        paths.append(("lan", cfg["minipc_lan_iface"]))
    if cfg.get("minipc_wifi_iface"):
        paths.append(("wifi", cfg["minipc_wifi_iface"]))

    try:
        while is_running(test_id) and time.time() < end_time:
            # Moi chu ky: nhan dien lai interface WiFi cua MiniPC (ten co the doi) va IP that cua laptop.
            # (IP cua MiniPC da duoc doc lai moi luot do ben duoi bang _get_remote_iface_ip.)
            if cfg.get("minipc_wifi_iface"):
                try:
                    cur_w = cfg["minipc_wifi_iface"]
                    new_w, _ = _detect_minipc_wifi_iface(ssh_target, prefer=cur_w)
                    if new_w and new_w != cur_w:
                        log(test_id, f"Interface WiFi MiniPC doi: {cur_w} -> {new_w} (tu nhan dien lai).")
                        cfg["minipc_wifi_iface"] = new_w
                        paths = [(pn, new_w if pn == "wifi" else ifc) for pn, ifc in paths]
                except Exception as e:
                    log(test_id, f"[!] Khong nhan dien lai duoc interface WiFi MiniPC: {e}")
            try:
                if docker_mode:
                    cur_sip, ctr_running = _docker_ensure_server(test_id, ssh_target, docker_ctr)
                    if cur_sip and cur_sip != server_ip:
                        log(test_id, f"IP container '{docker_ctr}' doi: {server_ip} -> {cur_sip}.")
                        server_ip = cur_sip
                        server_label = f"docker:{docker_ctr} {server_ip} (LAN)"
                    if not ctr_running:
                        log(test_id, f"[!] Container '{docker_ctr}' khong chay - bo qua chu ky nay.")
                        time.sleep(5)
                        continue
                else:
                    cur_sip, _ = _get_iface_network(server_iface)
                    if cur_sip and cur_sip != server_ip:
                        log(test_id, f"IP laptop ({server_iface}) doi: {server_ip} -> {cur_sip}.")
                        server_ip = cur_sip
            except Exception:
                pass
            for path_name, minipc_iface in paths:
                if not is_running(test_id):
                    break
                ts = str(datetime.datetime.now())[:19]
                minipc_ip = _get_remote_iface_ip(ssh_target, minipc_iface)
                if not minipc_ip:
                    log(test_id, f"[!] Interface '{minipc_iface}' ({path_name}) tren MiniPC khong co IP "
                                  f"luc nay (day rut/chua ket noi?) - bo qua chu ky nay.")
                    rw.append_row([ts, path_name, None] + [None] * (n_base - 3) + [band_label(test_id)])
                    continue
                blocks = {}
                errs = {}
                rssi_rows = {}          # dong RSSI cua tung chieu - gop thanh 1 dong sau khi do xong 2 chieu
                srv_via = None
                rssi_lap = rssi_mini = None
                rssi_lap_v, rssi_mini_v = [], []     # RSSI cua tung chieu -> lay TRUNG BINH (khop voi file RSSI dong bo)
                for direction in directions:
                    if not is_running(test_id):
                        break
                    if direction != directions[0]:
                        time.sleep(3)   # de server (container) dong han phien truoc truoc khi nhan phien moi
                    iperf_cmd = (
                        f"iperf3 -c {server_ip} -p {port} -B {minipc_ip} -t {test_sec} -J"
                        f"{' -u' if protocol == 'udp' else ''}{' -R' if direction == 'rx' else ''}"
                        f"{' --bind-dev ' + minipc_iface if bind_dev else ''}"
                    )
                    # 1 lan SSH duy nhat, theo dung thu tu: doc bo dem byte cac interface + chup WiFi (TRUOC) -> chay iperf3 nen
                    # -> MOI GIAY chup WiFi 1 lan trong suot luot do -> cho iperf3 xong -> chup WiFi + bo dem (SAU).
                    # Interface tang byte nhieu nhat = duong luu luong that (iperf3 -B chi gan dia chi NGUON).
                    ifs = " ".join(i for i in (cfg.get("minipc_lan_iface"), cfg.get("minipc_wifi_iface")) if i)
                    wif = cfg.get("minipc_wifi_iface")
                    lan_if = cfg.get("minipc_lan_iface")
                    st_cmd = (f"iw dev {wif} link 2>/dev/null; iw dev {wif} station dump 2>/dev/null; "
                              f"iwinfo {wif} info 2>/dev/null") if wif else "true"
                    lk_cmd = _lan_link_cmd(lan_if) if lan_if else "true"
                    n_samp = max(2, test_sec - 1)
                    t_fn = _MT76_TX_STATS_FN.replace("__WIF__", wif or "none")
                    sv_fn = _SURVEY_FN.replace("__WIF__", wif or "none")
                    remote_cmd = (
                        f'C() {{ for i in {ifs}; do echo "$i $(cat /sys/class/net/$i/statistics/tx_bytes 2>/dev/null) '
                        f'$(cat /sys/class/net/$i/statistics/rx_bytes 2>/dev/null)"; done; }}; '
                        f'{t_fn}; {sv_fn}; '
                        f'B=$(C); TB=$(T); SB=$({st_cmd}); LK=$({lk_cmd}); rm -f /tmp/.dash_samples; SVB=$(SV); '
                        f'( exec {iperf_cmd} >/tmp/.dash_iperf_out 2>/tmp/.dash_iperf_err ) & P=$!; '
                        f'( sleep {test_sec + 10}; kill $P 2>/dev/null ) >/dev/null 2>&1 & W=$!; '
                        f'i=0; while [ $i -lt {n_samp} ]; do sleep 1; {{ echo @@SAMPLE; {st_cmd}; }} >> /tmp/.dash_samples; i=$((i+1)); done; '
                        f'wait $P; kill $W 2>/dev/null; SVA=$(SV); SA=$({st_cmd}); A=$(C); TA=$(T); '
                        f'cat /tmp/.dash_iperf_out; echo "@@BEFORE"; echo "$B"; echo "@@AFTER"; echo "$A"; '
                        f'echo "@@STB"; echo "$SB"; echo "@@STM"; cat /tmp/.dash_samples 2>/dev/null; echo "@@STA"; echo "$SA"; '
                        f'echo "@@LINK"; echo "$LK"; echo "@@TXB"; echo "$TB"; echo "@@TXA"; echo "$TA"; '
                        f'echo "@@SVB"; echo "$SVB"; echo "@@SVA"; echo "$SVA"; '
                        f'echo "@@ERR"; cat /tmp/.dash_iperf_err 2>/dev/null; rm -f /tmp/.dash_iperf_out /tmp/.dash_iperf_err /tmp/.dash_samples'
                    )
                    try:
                        # Laptop: anh chup WiFi TRUOC, GIUA (hen gio, cung luc voi anh chup giua cua MiniPC), SAU
                        lap_b = _local_wifi_snapshot(laptop_wifi)
                        lap_samples, stop_evt = [], threading.Event()

                        def _lap_sampler(samples=lap_samples, stop=stop_evt, n=n_samp):
                            for _ in range(n):
                                if stop.wait(1.0):
                                    break
                                snap = _local_wifi_snapshot(laptop_wifi)
                                if snap:
                                    samples.append(snap)
                        sampler = threading.Thread(target=_lap_sampler, daemon=True)
                        sampler.start()
                        local_before = _local_if_bytes(watch_local)
                        for attempt in range(3):   # server chi phuc vu 1 phien/lan: cho phien truoc dong han
                            out, err = _run_ssh_cmd_split(ssh_target, remote_cmd, timeout=test_sec + 20)
                            json_text, m_before, m_after, iperf_err, secs = _split_iperf_output(out)
                            try:
                                data = json.loads(json_text)
                            except json.JSONDecodeError as je:
                                if attempt < 2:
                                    log(test_id, f"[!] iperf3 chieu {direction} lan {attempt + 1}/3 khong co JSON hop le - thu lai "
                                                 f"(stderr: {(iperf_err or err).strip()[:120] or '(trong)'}).")
                                    time.sleep(3)
                                    continue
                                raise RuntimeError(f"iperf3 JSON khong hop le ({je}); stderr: "
                                                   f"{(iperf_err or err).strip()[:200]}")
                            if "error" in data and attempt < 2:
                                log(test_id, f"[!] iperf3 chieu {direction} lan {attempt + 1}/3 loi: {str(data['error'])[:120]} - thu lai.")
                                time.sleep(3)
                                continue
                            break
                        stop_evt.set()
                        sampler.join(2)
                        lap_a = _local_wifi_snapshot(laptop_wifi)
                        local_after = _local_if_bytes(watch_local)
                        if "error" in data:
                            raise RuntimeError(data["error"])
                        # tx: MiniPC GUI (tx_bytes MiniPC / rx_bytes laptop); rx: nguoc lai
                        idx = 0 if direction == "tx" else 1
                        via = _dominant_iface(m_before, m_after, idx)
                        s_via = _dominant_iface(local_before, local_after, 1 if direction == "tx" else 0)
                        if docker_mode:
                            srv_via = server_label
                        elif s_via and srv_via is None:
                            srv_via = _local_iface_label(s_via)
                        end = data.get("end", {})
                        secs_run = ((end.get("sum_sent") or end.get("sum") or {}).get("seconds")) or test_sec
                        vals = _parse_iperf_block(data, protocol, direction)
                        wifi_involved = (via == cfg.get("minipc_wifi_iface")) if via else (path_name == "wifi")
                        mini = _agg_snaps(_split_samples(secs.get("STM")))
                        lap = _agg_snaps(lap_samples)
                        mini_b, mini_a = _snapshot(secs.get("STB")), _snapshot(secs.get("STA"))
                        link_vals = _iperf_link_values(
                            direction, vals[0], _via_mbps(m_before, m_after, via, idx, secs_run),
                            lap, lap_b, lap_a, mini, mini_b, mini_a, wifi_involved, docker_mode,
                            txs=_txs_delta(_parse_txs(secs.get("TXB")), _parse_txs(secs.get("TXA"))),
                            svy=_survey_pcts(_parse_survey(secs.get("SVB")), _parse_survey(secs.get("SVA"))))
                        blocks[direction] = vals + [via] + link_vals
                        if _best_rssi(lap) is not None:
                            rssi_lap_v.append(_best_rssi(lap))
                        if wifi_involved and _best_rssi(mini) is not None:
                            rssi_mini_v.append(_best_rssi(mini))
                        if rw_rssi is not None:
                            try:
                                rssi_rows[direction] = (_sync_rssi_row(
                                    rssi_monitors, rssi_wifi_cols, ts, path_name, direction,
                                    _parse_lan_sysfs(secs.get("LINK") or ""), mini, mini_b, mini_a,
                                    lap, lap_b, lap_a, secs_run, band_label(test_id),
                                    lan_tput=(_via_mbps(m_before, m_after, cfg.get("minipc_lan_iface"), 0, secs_run),
                                              _via_mbps(m_before, m_after, cfg.get("minipc_lan_iface"), 1, secs_run))))
                            except Exception as e:
                                log(test_id, f"[!] Ghi file RSSI dong bo loi: {e}")
                        if via and via != minipc_iface:
                            n = _scope_warns.get((path_name, direction), 0)
                            _scope_warns[(path_name, direction)] = n + 1
                            if n < 3 or n % 20 == 0:
                                log(test_id, f"[CANH BAO PHAM VI] duong '{path_name}' (phai di qua {minipc_iface}) nhung "
                                             f"luu luong chieu {direction} thuc te di qua '{via}' - 2 dong lan/wifi co the "
                                             f"dang do CUNG 1 duong." + ("" if bind_dev else " Can iperf3 >= 3.10 tren MiniPC de ep duong (--bind-dev)."))
                    except Exception as e:
                        errs[direction] = str(e).replace("\n", " ")[:150]
                        log(test_id, f"[!] iperf3 loi ({path_name}/{minipc_iface} tren MiniPC, chieu {direction}): {e}")
                        if bind_dev and not arp_saved and path_name == "lan":
                            log(test_id, "    Goi y: khi da ep duong (--bind-dev), goi tra ve co the toi nham interface do ARP "
                                         "(MiniPC tra loi ARP tren ca eth1 va WiFi) nen bi bo. Dat \"iperf_arp_fix\": true cho nut 8 "
                                         "trong test_config.json (doi tam thoi arp_ignore/arp_announce, tu khoi phuc khi xong).")
                rssi_lap = round(sum(rssi_lap_v) / len(rssi_lap_v), 1) if rssi_lap_v else None
                rssi_mini = round(sum(rssi_mini_v) / len(rssi_mini_v), 1) if rssi_mini_v else None
                if rw_rssi is not None and rssi_rows:
                    try:
                        rw_rssi.append_row(_merge_rssi_rows(rssi_monitors, rssi_wifi_cols, rssi_rows))
                    except Exception as e:
                        log(test_id, f"[!] Ghi file RSSI dong bo loi: {e}")
                row = ([ts, path_name, minipc_ip, srv_via, rssi_mini] if docker_mode
                       else [ts, path_name, minipc_ip, srv_via, rssi_lap, rssi_mini])
                for direction in directions:
                    row += blocks.get(direction) or [None] * _iperf_block_len(protocol, direction, docker_mode)
                if docker_mode:
                    row.append("; ".join(f"{k}: {v}" for k, v in errs.items()) or None)
                try:
                    rw.append_row(row + [band_label(test_id)])
                    parts = []
                    for direction in directions:
                        if direction in blocks:
                            b = blocks[direction]
                            parts.append(f"{direction.upper()} {b[0]} Mbps" +
                                         (f" (retransmit {b[2]})" if protocol != "udp" else f" (jitter {b[1]}ms, mat {b[2]}%)") +
                                         f" qua {b[len(b) - len(_iperf_link_cols(direction, docker_mode)) - 1] or '?'}")
                    if parts:
                        log(test_id, f"[{path_name}] " + " | ".join(parts) +
                                     (f" | server: {srv_via}" if docker_mode else f" | laptop: {srv_via or '?'}"))
                except Exception as e:
                    log(test_id, f"[!] Ghi file iperf3 loi: {e}")

            # Doi cho du 60s moi chu ky (tru thoi gian da chay iperf3 phia
            # tren, cong ca thoi gian SSH round-trip), kiem tra is_running()
            # moi giay de Huy phan hoi nhanh.
            elapsed_this_cycle = test_sec * len(paths) * len(directions)
            for _ in range(max(0, 60 - elapsed_this_cycle)):
                if not is_running(test_id) or time.time() >= end_time:
                    break
                time.sleep(1)
    finally:
        if arp_saved:
            try:
                _run_ssh_cmd_split(ssh_target, "sysctl -w " + " ".join(f"{k}={v}" for k, v in arp_saved.items()), timeout=15)
                log(test_id, f"Da khoi phuc arp_ignore/arp_announce tren MiniPC: {arp_saved}")
            except Exception as e:
                log(test_id, f"[!] KHONG khoi phuc duoc arp tren MiniPC ({arp_saved}) - tu dat lai bang sysctl: {e}")
        if server_proc is not None:
            try:
                os.killpg(os.getpgid(server_proc.pid), signal.SIGTERM)
            except Exception:
                try:
                    server_proc.terminate()
                except Exception:
                    pass
        try:
            server_log_f.close()
        except Exception:
            pass
        try:
            os.remove(server_log_path)
        except Exception:
            pass
        unregister_proc(test_id)
        rw.finalize()
        log(test_id, "Ket thuc bai test (container iperf3 van de chay)." if docker_mode
                     else "Da tat iperf3 server tren laptop, ket thuc bai test.")
        set_state(test_id, running=False)



TEST_RUNNERS = {
    "local_wrapper_watch": run_local_wrapper_watch,
    "ssh_streaming": run_ssh_streaming_test,
    "ssh_streaming_multi": run_ssh_streaming_multi,
    "iperf_wifi_vs_lan": run_iperf_wifi_vs_lan,
}


@app.route("/")
def index():
    cfg = load_config()
    tests = [dict(t, band_selectable=bool(_wifi_probes(t)),
                  band_changeable=bool(t.get("band_control")))
             for t in cfg["tests"]]
    return render_template_string(INDEX_HTML, tests=tests)


@app.route("/api/start/<test_id>", methods=["POST"])
def api_start(test_id):
    cfg = load_config()
    test_cfg = next((t for t in cfg["tests"] if t["id"] == test_id), None)
    if not test_cfg:
        return jsonify({"error": "khong tim thay bai test"}), 404
    if is_running(test_id):
        return jsonify({"error": "bai test nay dang chay roi"}), 409
    payload = request.get_json(silent=True) or {}
    custom_targets = [str(x) for x in (payload.get("custom_targets") or []) if str(x).strip()]

    # --- Doi dia chi SSH sang thiet bi duoc chon lam "MiniPC" trong khu vuc
    # thiet bi chung (neu co) - CHI ap dung cho cac bai test dua tren SSH,
    # de phong nguoi dung lo gui override cho 1 bai test local (vo hai vi
    # cac runner local khong doc "ssh_host" bao gio, nhung kiem tra cho
    # chac chan hon, tranh nham lan). ---
    ssh_host_override = str(payload.get("ssh_host_override", "")).strip()
    if ssh_host_override and test_cfg.get("uses_ssh"):
        test_cfg["ssh_host"] = ssh_host_override

    # --- Tu nhan dien interface WiFi client cua MiniPC (ten co the doi: phy0-sta0 -> phy1-sta1...) ---
    if test_cfg.get("uses_ssh"):
        try:
            _resolve_minipc_wifi_ifaces(test_id, test_cfg)
        except Exception as e:
            log(test_id, f"[!] Loi khi tu nhan dien interface WiFi MiniPC: {e}")

    # --- Bang tan 2.4 / 5 GHz (chi bai test co do WiFi) - kiem tra bang tan
    # THAT cua AP/WiFi truoc khi cho chay. ---
    band = str(payload.get("band", "")).strip()
    SELECTED_BAND.pop(test_id, None)
    BAND_NOW.pop(test_id, None)
    BAND_ROW_LABELS.pop(test_id, None)
    band_note = ""
    band_changed = False
    if band:
        if band not in ("2.4", "5"):
            return jsonify({"error": f"Bang tan khong hop le: {band}"}), 400
        if test_cfg.get("band_control"):
            # Nut co the DIEU KHIEN AP (AP cua chinh MiniPC): doi bang tan that.
            ok, band_note = apply_band(test_id, test_cfg, band)
            if not ok:
                return jsonify({"error": band_note}), 400
            band_changed = True
        elif _wifi_probes(test_cfg):
            # Nut khong dieu khien duoc AP: chi KIEM TRA bang tan hien tai.
            ok, band_note = check_band(test_cfg, band)
            if not ok:
                return jsonify({"error": band_note}), 400
        if _wifi_probes(test_cfg):
            SELECTED_BAND[test_id] = band
            test_cfg["label"] = f"{test_cfg.get('label', test_id)} [{band} GHz]"
            BAND_NOW[test_id] = _band_text(band)

    # --- Thu muc ket qua: results/<test>/<ngay>/<bai_test|rssi>/<bang tan>/ - chot ngay va
    # bang tan LUC BAM CHAY (bang tan da chon, hoac bang tan THAT dang dung neu khong chon;
    # bai test di qua day -> "LAN"). ---
    try:
        band_txt = _band_text(band) if (band and _wifi_probes(test_cfg)) else _current_band_text(test_cfg)
    except Exception:
        band_txt = "?"
    RUN_CTX[test_id] = {"date": datetime.date.today().isoformat(), "band_dir": _band_dir_name(band_txt),
                        "band_txt": band_txt, "start": datetime.datetime.now()}
    RUN_FILES[test_id] = []           # list MOI cho lan chay nay (lan chay truoc giu list cu cua no)
    RUN_AUX_THREADS[test_id] = []
    if band_txt != "?":
        BAND_NOW[test_id] = band_txt

    # --- Multicast tuy chinh (nut 5, 7) - validate + kiem tra THAT SU co du
    # lieu TRUOC KHI cho chay ca bai test 1 tieng (tranh chay suong 1 tieng
    # roi moi phat hien dia chi sai/khong co nguon phat). ---
    if test_cfg.get("custom_multicast_supported"):
        mcast = payload.get("multicast") or {}
        ip_str = str(mcast.get("ip", "")).strip()
        port_val = mcast.get("port")
        if ip_str:
            err = _validate_multicast_target(ip_str, port_val)
            if err:
                return jsonify({"error": f"Dia chi multicast khong hop le: {err}"}), 400
            port_int = int(port_val)
            ssh_target = f"{test_cfg['ssh_user']}@{test_cfg['ssh_host']}"
            iface = test_cfg.get("multicast_check_iface", "eth0")
            ok, probe_out = _check_multicast_has_traffic(ssh_target, iface, ip_str, port_int)
            if not ok:
                return jsonify({
                    "error": f"Khong phat hien du lieu multicast tai {ip_str}:{port_int} - "
                             f"kiem tra lai dia chi/nguon phat truoc khi chay bai test."
                }), 400
            stream_ip, stream_port = ip_str, port_int
        else:
            stream_ip = test_cfg.get("default_stream_ip")
            stream_port = test_cfg.get("default_stream_port")
        if "remote_script" in test_cfg:
            test_cfg["remote_script"] = (
                test_cfg["remote_script"]
                .replace("__STREAM_IP__", str(stream_ip))
                .replace("__STREAM_PORT__", str(stream_port))
            )

    # Dat running=True NGAY O DAY (truoc khi tao thread) - de thread do RSSI
    # (neu co) khong bao gio thay is_running() con la False o lan kiem tra
    # dau tien do race dieu kien voi thread runner chinh cung dang khoi dong.
    set_state(test_id, running=True, cancel_requested=False, started_at=str(datetime.datetime.now()))
    if SELECTED_BAND.get(test_id):
        verb = "DA DOI" if band_changed else "xac nhan dang o dung bang tan"
        log(test_id, f"Bang tan da chon: {SELECTED_BAND[test_id]} GHz - {verb} ({band_note}).")
    runner = TEST_RUNNERS[test_cfg["type"]]
    threading.Thread(target=_run_test_with_band_restore, args=(runner, test_id, test_cfg), daemon=True).start()
    register_daily_run(test_id, test_cfg)
    aux = RUN_AUX_THREADS[test_id]
    for target, args, wanted in (
            (run_band_tracker, (test_id, test_cfg), True),
            (run_rssi_monitor, (test_id, test_cfg),
             bool(test_cfg.get("rssi_monitors")) and not test_cfg.get("rssi_sync_with_test")),
            (run_custom_ping_monitor, (test_id, test_cfg, custom_targets),
             bool(test_cfg.get("custom_ping_supported") and custom_targets))):
        if wanted:
            th = threading.Thread(target=target, args=args, daemon=True)
            th.start()
            aux.append(th)
    return jsonify({"ok": True})


@app.route("/api/cancel/<test_id>", methods=["POST"])
def api_cancel(test_id):
    """Huy 1 bai test dang chay, khong dung den ca dashboard.py. Dat
    running=False (de vong lap cua local_wrapper_watch tu thoat binh
    thuong o lan kiem tra ke tiep) VA chu dong dung tien trinh (ssh/local)
    ngay lap tuc trong 1 thread rieng (SIGINT -> doi -> SIGTERM -> doi ->
    SIGKILL) - can thiet cho 2 runner "ssh_streaming*" vi vong lap doc
    stdout cua chung khong tu kiem tra is_running(), phai chu dong dong
    tien trinh moi thoat khoi vong lap doc duoc."""
    if not is_running(test_id):
        return jsonify({"error": "bai test nay khong dang chay"}), 409
    set_state(test_id, cancel_requested=True, running=False)
    log(test_id, "Nguoi dung bam HUY - dang dung bai test...")
    proc = get_proc(test_id)
    if proc is not None and proc.poll() is None:
        threading.Thread(target=_graceful_kill, args=(test_id, proc), daemon=True).start()
    return jsonify({"ok": True})


@app.route("/api/status")
def api_status():
    with STATE_LOCK:
        return jsonify(STATE)


INDEX_HTML = """
<!doctype html>
<html lang="vi">
<head>
<meta charset="utf-8">
<title>LAN/WiFi Test Dashboard</title>
<style>
  body { font-family: Arial, sans-serif; background:#1e1f26; color:#e8e8ea; margin:0; padding:24px; }
  h1 { font-size:20px; color:#fff; }
  .grid { display:grid; grid-template-columns: repeat(auto-fit, minmax(280px,1fr)); gap:16px; margin-top:16px; }
  .card { background:#2a2b35; border-radius:10px; padding:16px; }
  .card h3 { margin:0 0 8px 0; font-size:15px; }
  button { background:#4472C4; color:#fff; border:none; padding:8px 16px; border-radius:6px; cursor:pointer; font-size:14px; }
  button:disabled { background:#555; cursor:not-allowed; }
  button.btn-cancel { background:#c0392b; margin-left:8px; }
  button.btn-cancel:disabled { background:#555; }
  .custom-ping { margin-bottom:8px; }
  .custom-ping input { width:100%; box-sizing:border-box; background:#111219; color:#eee; border:1px solid #444; border-radius:6px; padding:6px 8px; font-size:13px; }
  .custom-ping input:disabled { opacity:0.5; }
  .custom-ping select { width:100%; box-sizing:border-box; background:#111219; color:#eee; border:1px solid #444; border-radius:6px; padding:6px 8px; font-size:13px; }
  .custom-ping select:disabled { opacity:0.5; }
  .global-device-scan { margin-bottom:20px; background:#181923; border:1px solid #333; border-radius:8px; padding:12px 16px; max-width:900px; }
  .device-scan-header { display:flex; justify-content:space-between; align-items:center; font-size:13px; color:#9ad; margin-bottom:8px; font-weight:bold; }
  .btn-scan { background:#3a5a8a; color:#fff; border:none; padding:5px 12px; border-radius:5px; cursor:pointer; font-size:12px; }
  .btn-scan:disabled { background:#555; cursor:not-allowed; }
  .device-list { max-height:220px; overflow-y:auto; display:flex; flex-direction:column; gap:2px; }
  .device-empty { font-size:12px; color:#777; font-style:italic; }
  .device-row { display:flex; align-items:center; gap:8px; font-size:12px; padding:4px 6px; border-radius:4px; }
  .device-row:hover { background:#22242f; }
  .device-row.device-offline { color:#777; }
  .device-label { flex:0 0 auto; min-width:220px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .device-mac { font-family:monospace; color:#666; font-size:11px; flex:0 0 auto; min-width:130px; }
  .device-ifaces { color:#678; font-size:10px; flex:0 0 auto; min-width:100px; }
  .dot-device-on { background:#2ecc71; }
  .dot-device-off { background:#555; }
  .device-role-btn { margin-left:auto; background:#333; color:#ccc; border:1px solid #555; border-radius:4px; padding:2px 8px; font-size:10px; cursor:pointer; }
  .device-role-btn.active { background:#c98a2b; color:#fff; border-color:#c98a2b; }
  .device-role-btn:disabled { opacity:0.4; cursor:not-allowed; }
  .device-hint { font-size:11px; color:#789; margin-top:8px; line-height:1.5; }
  .mqtt-status { font-size:12px; margin-bottom:8px; padding:4px 8px; border-radius:4px; }
  .mqtt-ok { color:#7fd48a; background:#16261a; }
  .mqtt-bad { color:#f0a0a0; background:#2a1717; }
  .mqtt-help { font-size:11px; color:#9ab; margin-top:8px; line-height:1.6; }
  .mqtt-help summary { cursor:pointer; color:#9ad; }
  .mqtt-help code { display:block; background:#111219; border:1px solid #333; border-radius:4px; padding:6px 8px; margin:4px 0; color:#cde; user-select:all; white-space:pre-wrap; word-break:break-all; }
  .status { font-size:12px; margin-top:8px; color:#9ad; }
  .log { background:#111219; border-radius:6px; padding:8px; margin-top:8px; height:140px; overflow-y:auto; font-family:monospace; font-size:11px; white-space:pre-wrap; }
  .dot { display:inline-block; width:8px; height:8px; border-radius:50%; margin-right:6px; }
  .dot.on { background:#3ecf5f; } .dot.off { background:#666; }
</style>
</head>
<body>
<h1>LAN / WiFi Test Dashboard</h1>

<div class="global-device-scan">
  <div class="device-scan-header">
    <span>Thiet bi da ket noi MQTT (dung chung cho moi bai test)</span>
    <button class="btn-scan" id="scanbtn-global" onclick="scanGlobalDevices()">Lam moi</button>
  </div>
  <div class="mqtt-status" id="mqttstatus">Dang kiem tra broker MQTT...</div>
  <div class="device-list" id="devicelist-global"><span class="device-empty">Dang tai danh sach...</span></div>
  <div class="device-hint">
    Chi thiet bi co tai khoan MQTT cua dashboard moi xuat hien o day (khong con quet dai IP).<br>
    Tick chon thiet bi thuong &rarr; dung lam dich ping tuy chinh cho nut 1/3 khi bam Chay.<br>
    Bam "Dat lam thiet bi test" tren dung thiet bi OpenWRT &rarr; khi thiet bi do duoc tick, dia chi SSH cua nut 5-9 se tu doi sang dia chi nay.
  </div>
  <details class="mqtt-help">
    <summary>Them thiet bi moi (cai agent MQTT)</summary>
    Chay lenh nay <b>tren laptop nay</b> (thiet bi can co mang va SSH vao duoc):
    <code id="mqtt-cmd">...</code>
    Thiet bi se ket noi toi broker <span id="mqtt-broker-addr">?</span> va tu hien trong danh sach sau vai giay.
    Agent tu chay lai moi khi thiet bi khoi dong.
  </details>
</div>

<div class="grid" id="grid"></div>

<script>
const TESTS = {{ tests | tojson }};

function render() {
  const grid = document.getElementById("grid");
  grid.innerHTML = "";
  TESTS.forEach(t => {
    const div = document.createElement("div");
    div.className = "card";
    div.innerHTML = `
      <h3>${t.label}</h3>
      ${t.custom_ping_supported ? `
      <div class="custom-ping">
        <input type="text" id="customtargets-${t.id}" placeholder="Dia chi ping tuy chinh, cach nhau boi dau phay - vd: tiktok.com, TikTok VN:vn.tiktok.com">
      </div>` : ""}
      ${t.custom_multicast_supported ? `
      <div class="custom-ping">
        <input type="text" id="mcastaddr-${t.id}" placeholder="Dia chi multicast tuy chinh, dang IP:port - de trong = mac dinh ${t.default_stream_ip}:${t.default_stream_port}">
      </div>` : ""}
      ${t.band_selectable ? `
      <div class="custom-ping">
        <select id="band-${t.id}" data-who="${t.band_control ? (t.band_control.kind === 'nmcli' ? 'laptop' : 'MiniPC') : ''}">
          <option value="">${t.band_changeable ? "Bang tan: giu nguyen ket noi hien tai" : "Bang tan: khong kiem tra"}</option>
          <option value="2.4">${t.band_changeable ? "Ket noi 2.4 GHz (" + t.band_control.ssids["2.4"].ssid + ") roi chay" : "Chi chay khi AP dang o 2.4 GHz"}</option>
          <option value="5">${t.band_changeable ? "Ket noi 5 GHz (" + t.band_control.ssids["5"].ssid + ") roi chay" : "Chi chay khi AP dang o 5 GHz"}</option>
        </select>
      </div>` : ""}
      <button id="btn-${t.id}" onclick="startTest('${t.id}')">Chay bai test (1 tieng)</button>
      <button id="cancel-${t.id}" class="btn-cancel" onclick="cancelTest('${t.id}')" disabled>Huy</button>
      <div class="status" id="status-${t.id}"><span class="dot off"></span>Chua chay</div>
      <div class="log" id="log-${t.id}"></div>
    `;
    grid.appendChild(div);
  });
}

async function startTest(id) {
  const input = document.getElementById(`customtargets-${id}`);
  const targets = [];
  if (input && input.value.trim()) {
    targets.push(...input.value.split(",").map(s => s.trim()).filter(Boolean));
  }
  let sshHostOverride = null;
  const globalDeviceList = document.getElementById("devicelist-global");
  if (globalDeviceList) {
    globalDeviceList.querySelectorAll(".device-checkbox:checked").forEach(cb => {
      const ip = cb.dataset.ip;
      const label = cb.dataset.label;
      if (cb.dataset.role === "minipc") {
        sshHostOverride = ip;  // thiet bi duoc danh dau MiniPC -> dung cho SSH (nut 5/6/7)
      } else {
        targets.push(label && label !== ip ? `${label}:${ip}` : ip);  // thiet bi thuong -> dich ping (nut 1/3)
      }
    });
  }
  const body = {};
  if (targets.length) {
    // Bo trung neu 1 dia chi vua go tay vua chon trong danh sach thiet bi
    body.custom_targets = [...new Set(targets)];
  }
  if (sshHostOverride) {
    body.ssh_host_override = sshHostOverride;
  }
  const mcastInput = document.getElementById(`mcastaddr-${id}`);
  if (mcastInput && mcastInput.value.trim()) {
    const raw = mcastInput.value.trim();
    const idx = raw.lastIndexOf(":");
    if (idx === -1) {
      alert(`Dia chi multicast phai co dang IP:port (vd 239.1.1.1:5000), ban nhap: "${raw}"`);
      return;
    }
    body.multicast = { ip: raw.slice(0, idx).trim(), port: raw.slice(idx + 1).trim() };
  }
  const bandSel = document.getElementById(`band-${id}`);
  if (bandSel && bandSel.value) {
    if (bandSel.dataset.who &&
        !confirm(`Dashboard se cho ${bandSel.dataset.who} ket noi WiFi bang tan ${bandSel.value} GHz (mang WiFi cua ${bandSel.dataset.who} ngat vai chuc giay) va tra ve ket noi cu khi test xong. Tiep tuc?`)) {
      return;
    }
    body.band = bandSel.value;
  }
  const btn = document.getElementById(`btn-${id}`);
  if (btn) btn.disabled = true;  // kiem tra multicast (neu co) co the mat vai giay
  let data;
  try {
    const res = await fetch(`/api/start/${id}`, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(body),
    });
    data = await res.json();
  } finally {
    if (btn && !data?.ok) btn.disabled = false;  // that bai thi mo lai nut, thanh cong thi de poll() tu quan ly
  }
  if (data.error) alert(data.error);
}

const esc = (v) => String(v == null ? "" : v).replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));

function renderGlobalDeviceList(devices) {
  const container = document.getElementById("devicelist-global");
  if (!container) return;
  // Giu nguyen cac o da tick khi danh sach tu lam moi (moi 5 giay)
  const checked = new Set(Array.from(container.querySelectorAll(".device-checkbox:checked")).map(c => c.dataset.id));
  if (!devices || devices.length === 0) {
    container.innerHTML = '<span class="device-empty">Chua co thiet bi nao ket noi MQTT. Mo "Them thiet bi moi" ben duoi de cai agent len thiet bi.</span>';
    return;
  }
  container.innerHTML = devices.map(d => {
    const label = d.ip ? `${d.hostname} (${d.ip})` : d.hostname;
    const dotClass = d.online ? "dot-device-on" : "dot-device-off";
    const ifaces = (d.ifaces || []).join(", ");
    const isMinipc = d.role === "minipc";
    const usable = d.online && d.ip;
    return `<label class="device-row ${d.online ? "" : "device-offline"}">
      <input type="checkbox" class="device-checkbox" data-id="${esc(d.id)}" data-ip="${esc(d.ip)}" data-label="${esc(d.hostname || d.ip)}" data-role="${esc(d.role || "")}" ${usable ? "" : "disabled"} ${checked.has(d.id) ? "checked" : ""}>
      <span class="dot ${dotClass}"></span>
      <span class="device-label">${esc(label)}</span>
      <span class="device-mac">${esc(d.mac)}</span>
      <span class="device-ifaces">${esc(ifaces)}</span>
      <button type="button" class="device-role-btn ${isMinipc ? "active" : ""}" data-id="${esc(d.id)}" data-role="${isMinipc ? "" : "minipc"}"
        onclick="event.preventDefault(); setDeviceRole(this.dataset.id, this.dataset.role || null)">
        ${isMinipc ? "Thiet bi test (SSH)" : "Dat lam thiet bi test"}
      </button>
      ${d.online ? "" : `<button type="button" class="device-role-btn" data-id="${esc(d.id)}" onclick="event.preventDefault(); forgetDevice(this.dataset.id)">Xoa</button>`}
    </label>`;
  }).join("");
}

async function loadGlobalDevices() {
  try {
    const res = await fetch(`/api/devices`);
    const data = await res.json();
    renderGlobalDeviceList(data.devices || []);
  } catch (e) { /* im lang - danh sach cu (neu co) van con hien, khong sao */ }
}

async function loadMqttStatus() {
  const el = document.getElementById("mqttstatus");
  if (!el) return;
  try {
    const s = await (await fetch("/api/mqtt/status")).json();
    const ok = (s.broker === "started" || s.broker === "external") && s.connected;
    const who = s.broker === "external" ? "broker co san" : "broker do dashboard bat";
    el.className = "mqtt-status " + (ok ? "mqtt-ok" : "mqtt-bad");
    el.textContent = ok
      ? `Broker MQTT dang chay (cong ${s.port}, ${who}) - ${s.devices_online} thiet bi online`
      : `Broker MQTT: ${s.error || s.broker}`;
    const cmd = document.getElementById("mqtt-cmd");
    if (cmd) cmd.textContent = `curl -s http://localhost:${location.port || 80}/api/mqtt/install_script | ssh root@<IP-thiet-bi> 'sh -s'`;
    const addr = document.getElementById("mqtt-broker-addr");
    if (addr) addr.textContent = `${s.advertise_host}:${s.port}`;
  } catch (e) { /* bo qua - lan sau thu lai */ }
}

async function scanGlobalDevices() {
  const btn = document.getElementById("scanbtn-global");
  if (btn) { btn.disabled = true; btn.textContent = "Dang tai..."; }
  try {
    const res = await fetch(`/api/scan_devices`, {method: "POST"});
    const data = await res.json();
    if (data.error) { alert(data.error); return; }
    renderGlobalDeviceList(data.devices || []);
    loadMqttStatus();
  } catch (e) {
    alert("Loi khi lam moi danh sach thiet bi: " + e);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "Lam moi"; }
  }
}

async function setDeviceRole(id, role) {
  try {
    const res = await fetch(`/api/devices/role`, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({id, role}),
    });
    const data = await res.json();
    if (data.error) { alert(data.error); return; }
    renderGlobalDeviceList(data.devices || []);
  } catch (e) {
    alert("Loi khi dat vai tro thiet bi: " + e);
  }
}

async function forgetDevice(id) {
  if (!confirm("Xoa thiet bi nay khoi danh sach? (Neu no van ket noi MQTT thi se tu hien lai.)")) return;
  try {
    const res = await fetch(`/api/devices/forget`, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({id}),
    });
    const data = await res.json();
    if (data.error) { alert(data.error); return; }
    renderGlobalDeviceList(data.devices || []);
  } catch (e) {
    alert("Loi khi xoa thiet bi: " + e);
  }
}

async function cancelTest(id) {
  if (!confirm("Huy bai test nay ngay bay gio? Du lieu da ghi duoc van giu nguyen.")) return;
  const res = await fetch(`/api/cancel/${id}`, {method:"POST"});
  const data = await res.json();
  if (data.error) alert(data.error);
}

async function poll() {
  const res = await fetch("/api/status");
  const state = await res.json();
  TESTS.forEach(t => {
    const s = state[t.id] || {};
    const btn = document.getElementById(`btn-${t.id}`);
    const cancelBtn = document.getElementById(`cancel-${t.id}`);
    const statusEl = document.getElementById(`status-${t.id}`);
    const logEl = document.getElementById(`log-${t.id}`);
    if (!btn) return;
    btn.disabled = !!s.running;
    if (cancelBtn) cancelBtn.disabled = !s.running;
    const customInput = document.getElementById(`customtargets-${t.id}`);
    if (customInput) customInput.disabled = !!s.running;
    const mcastInput = document.getElementById(`mcastaddr-${t.id}`);
    if (mcastInput) mcastInput.disabled = !!s.running;
    const bandSelect = document.getElementById(`band-${t.id}`);
    if (bandSelect) bandSelect.disabled = !!s.running;
    let fileInfo = "";
    if (s.xlsx) {
      if (typeof s.xlsx === "object") {
        fileInfo = Object.entries(s.xlsx).map(([tag, p]) => `${tag}: ${p}`).join(" | ");
      } else {
        fileInfo = s.xlsx;
      }
    }
    statusEl.innerHTML = `<span class="dot ${s.running ? 'on' : 'off'}"></span>` +
      (s.running ? `Dang chay (bat dau ${s.started_at || ''})` :
        (s.cancel_requested ? `Da HUY${fileInfo ? ' - file: ' + fileInfo : ''}` :
          (fileInfo ? `Da xong - file: ${fileInfo}` : "Chua chay")));
    if (s.log) {
      logEl.textContent = s.log.join("\\n");
      logEl.scrollTop = logEl.scrollHeight;
    }
  });
}

render();
loadGlobalDevices();
loadMqttStatus();
setInterval(() => { loadGlobalDevices(); loadMqttStatus(); }, 5000);
setInterval(poll, 2000);
poll();
</script>
</body>
</html>
"""

if __name__ == "__main__":
    init_device_discovery()
    threading.Thread(target=_daily_sync_loop, daemon=True).start()
    print("Dashboard chay tai: http://localhost:5000")
    app.run(host="0.0.0.0", port=5000, debug=False)
