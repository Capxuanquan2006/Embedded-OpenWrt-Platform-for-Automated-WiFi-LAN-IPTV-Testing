# -*- coding: utf-8 -*-
"""
mqtt_devices.py - Phat hien / quan ly thiet bi test qua MQTT thay vi quet dai IP.

Laptop chay dashboard cung chay 1 broker Mosquitto (dashboard tu bat khi khoi
dong). Moi thiet bi test (vd MiniPC OpenWRT) chay 1 "agent" nho, ket noi toi
broker nay va tu bao cao trang thai. Chi thiet bi co tai khoan MQTT moi xuat
hien trong danh sach - thiet bi la trong mang KHONG bi quet ra nua.

Dashboard theo doi 2 nguon:
  1. Trang thai do thiet bi tu bao  <prefix>/devices/<id>/status  (retained +
     Last Will): {"online":true,"hostname":..,"lan_ip":..,"ips":[..],..}. Day la
     nguon chinh, ben vung (retained -> mo lai dashboard van thay thiet bi
     dang online; Last Will -> tu chuyen "offline" khi mat ket noi dot ngot).
  2. Log ket noi cua broker tren system topic  $SYS/broker/log/N  (bat bang
     "log_dest topic"): dong "New client connected from <IP>:<port> as <id>"
     cho biet IP LAN that cua thiet bi ngay luc ket noi - thay duoc ca thiet
     bi chua cai agent. LUU Y: $SYS cua Mosquitto KHONG liet ke tung client
     (chi co so lieu tong), nen khong the doc danh sach thiet bi truc tiep
     tu $SYS - phai di qua log nhu tren.
"""
import atexit
import datetime
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time

DEFAULT_CFG = {
    "enabled": True,
    "port": 1884,                 # tranh 1883 - dich vu mosquitto he thong (neu co) hay chiem cong nay
    "bind": "0.0.0.0",
    "topic_prefix": "lantest",
    "mosquitto_bin": "mosquitto",
    "mosquitto_passwd_bin": "mosquitto_passwd",
    "advertise_host": "",         # dia chi laptop ma THIET BI dung de toi broker; rong = tu do IP laptop
    "lan_iface": "eth0",          # interface tren thiet bi dung de bao IP SSH (agent)
    "heartbeat_sec": 30,
    "stale_sec": 100,             # qua so giay nay khong co heartbeat -> coi nhu offline
    "dashboard_user": "lantest-dashboard",
    "device_user": "lantest-device",
    "dashboard_client_id": "lantest-dashboard",
}

RE_CONN = re.compile(
    r"New client connected from (?P<addr>\S+) as (?P<id>\S+) "
    r"\(p\d+, c\d+, k\d+(?:, u'(?P<user>[^']*)')?\)"
)
RE_DISC = re.compile(
    # "disconnected, not authorised" = ket noi BI TU CHOI (sai/thieu tai khoan) -> khong phai thiet bi cua minh
    r"Client (?P<id>\S+) (?:disconnected(?!, not authorised)|closed its connection|has exceeded timeout, disconnecting)"
)


def parse_log_line(text):
    """Phan tich 1 dong log cua broker (payload $SYS/broker/log/N).
    -> ("connect", id, ip, user) | ("disconnect", id) | None"""
    m = RE_CONN.search(text)
    if m:
        addr = m.group("addr").rsplit(":", 1)[0]
        if addr.startswith("::ffff:"):
            addr = addr[7:]
        return ("connect", m.group("id"), addr, m.group("user"))
    m = RE_DISC.search(text)
    if m:
        return ("disconnect", m.group("id"))
    return None


def _now_iso(ts=None):
    return datetime.datetime.fromtimestamp(ts or time.time()).strftime("%Y-%m-%d %H:%M:%S")


def _port_open(host, port, timeout=0.5):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


# ---------------------------------------------------------------------------
# Script agent chay tren thiet bi (OpenWRT/BusyBox ash). Dung MOT ket noi
# "mosquitto_pub -l" duy nhat: moi dong in ra la 1 ban tin retained (heartbeat),
# kem Last Will -> neu ket noi dut hoac thiet bi chet, broker tu dat
# {"online":false}. Khong can thu vien nao ngoai mosquitto-client.
# ---------------------------------------------------------------------------
AGENT_TEMPLATE = r'''#!/bin/sh
# lantest_agent.sh - bao trang thai thiet bi len broker MQTT cua dashboard.
BROKER='__BROKER__'
PORT='__PORT__'
MQ_USER='__USER__'
MQ_PASS='__PASS__'
PREFIX='__PREFIX__'
LAN_IFACE="${LAN_IFACE:-__LAN_IFACE__}"
INTERVAL=__INTERVAL__

MAC=$(cat /sys/class/net/$LAN_IFACE/address 2>/dev/null)
HOST=$(cat /proc/sys/kernel/hostname 2>/dev/null)
SUFFIX=$(printf '%s' "$MAC" | tr -d ':' | tail -c 6)
# ID duy nhat va on dinh: hostname + 6 so cuoi cua MAC (nhieu may OpenWRT cung ten "OpenWrt")
ID=$(printf '%s' "${DEVICE_ID:-$HOST-$SUFFIX}" | tr -c 'A-Za-z0-9._-' '_')
TOPIC="$PREFIX/devices/$ID/status"
FIFO="/tmp/lantest-agent-$ID.fifo"

status_json() {
  IP=$(ip -4 -o addr show "$LAN_IFACE" 2>/dev/null | awk '{split($4,a,"/"); print a[1]; exit}')
  IPS=$(ip -4 -o addr show 2>/dev/null | awk '$2!="lo"{split($4,a,"/"); printf "%s\"%s=%s\"", s, $2, a[1]; s=","}')
  UP=$(cut -d. -f1 /proc/uptime 2>/dev/null)
  printf '{"online":true,"id":"%s","hostname":"%s","mac":"%s","lan_iface":"%s","lan_ip":"%s","ips":[%s],"ssh_user":"root","uptime":%s,"ts":%s}\n' \
    "$ID" "$HOST" "$MAC" "$LAN_IFACE" "$IP" "$IPS" "${UP:-0}" "$(date +%s)"
}

cleanup() { kill $FEED $PUB 2>/dev/null; rm -f "$FIFO"; exit 0; }
trap cleanup TERM INT HUP

while true; do
  rm -f "$FIFO"; mkfifo "$FIFO"
  ( while true; do status_json; sleep "$INTERVAL"; done > "$FIFO" ) &
  FEED=$!
  mosquitto_pub -h "$BROKER" -p "$PORT" -u "$MQ_USER" -P "$MQ_PASS" -i "$ID" -k 30 -q 1 -r -t "$TOPIC" -l \
    --will-topic "$TOPIC" --will-payload '{"online":false}' --will-qos 1 --will-retain < "$FIFO" &
  PUB=$!
  wait $PUB
  kill $FEED 2>/dev/null
  sleep 5
done
'''

INIT_TEMPLATE = r'''#!/bin/sh /etc/rc.common
START=95
USE_PROCD=1
start_service() {
  procd_open_instance
  procd_set_param command /root/lantest_agent.sh
  procd_set_param respawn
  procd_close_instance
}
'''

INSTALL_TEMPLATE = r'''#!/bin/sh
# Cai agent MQTT len thiet bi OpenWRT. Chay TREN MAY TINH (khong phai tren thiet bi):
#   ssh root@<ip-thiet-bi> 'sh -s' < install_agent.sh
set -e
echo "[1/4] Kiem tra mosquitto_pub..."
if ! command -v mosquitto_pub >/dev/null 2>&1; then
  if command -v opkg >/dev/null 2>&1; then
    opkg update </dev/null; opkg install mosquitto-client-nossl </dev/null
  elif command -v apk >/dev/null 2>&1; then
    apk update </dev/null; apk add mosquitto-client-nossl </dev/null
  else
    echo "Khong thay opkg/apk - hay cai goi mosquitto-client tay roi chay lai"; exit 1
  fi
fi
echo "[2/4] Ghi /root/lantest_agent.sh"
cat > /root/lantest_agent.sh <<'LANTEST_AGENT_EOF'
__AGENT__
LANTEST_AGENT_EOF
chmod 700 /root/lantest_agent.sh
echo "[3/4] Ghi dich vu khoi dong cung may /etc/init.d/lantest-agent"
cat > /etc/init.d/lantest-agent <<'LANTEST_INIT_EOF'
__INIT__
LANTEST_INIT_EOF
chmod +x /etc/init.d/lantest-agent
echo "[4/4] Bat va khoi dong agent"
/etc/init.d/lantest-agent enable
/etc/init.d/lantest-agent restart
echo "Xong. Thiet bi se xuat hien trong danh sach cua dashboard sau vai giay."
'''


class MqttDeviceManager:
    def __init__(self, app_dir, cfg=None, advertise_resolver=None, log=print):
        self.cfg = {**DEFAULT_CFG, **(cfg or {})}
        self.app_dir = app_dir
        self.dir = os.path.join(app_dir, "mqtt")
        self.devices_path = os.path.join(app_dir, "known_devices", "mqtt_devices.json")
        self.advertise_resolver = advertise_resolver   # callable -> IP laptop (khi cfg khong chi dinh)
        self.log = log
        self.lock = threading.RLock()
        self.devices = {}          # id -> record
        self.status = {"broker": "chua-khoi-dong", "connected": False, "error": "",
                       "port": self.cfg["port"], "sys_connected": None}
        self._proc = None
        self._client = None
        self._dirty = False
        self._stop = threading.Event()
        self.creds = {}

    # ------------------------------------------------------------------ broker
    def _paths(self):
        d = self.dir
        return {k: os.path.join(d, v) for k, v in
                {"conf": "mosquitto.conf", "passwd": "passwd", "acl": "acl",
                 "creds": "credentials.json", "data": "data", "logfile": "broker.log"}.items()}

    def _load_or_create_creds(self):
        p = self._paths()
        os.makedirs(self.dir, exist_ok=True)
        creds = {}
        if os.path.exists(p["creds"]):
            try:
                with open(p["creds"], "r", encoding="utf-8") as f:
                    creds = json.load(f)
            except Exception:
                creds = {}
        changed = False
        for k in ("dashboard_pass", "device_pass"):
            if not creds.get(k):
                creds[k] = secrets.token_urlsafe(12)
                changed = True
        if changed:
            with open(p["creds"], "w", encoding="utf-8") as f:
                json.dump(creds, f, indent=2)
            os.chmod(p["creds"], 0o600)
        self.creds = creds

    def _write_broker_files(self):
        p, c = self._paths(), self.cfg
        os.makedirs(p["data"], exist_ok=True)
        pw = shutil.which(c["mosquitto_passwd_bin"])
        for i, (u, secret) in enumerate([(c["dashboard_user"], self.creds["dashboard_pass"]),
                                         (c["device_user"], self.creds["device_pass"])]):
            args = [pw, "-b"] + (["-c"] if i == 0 else []) + [p["passwd"], u, secret]
            subprocess.run(args, check=True, capture_output=True, timeout=15)
        os.chmod(p["passwd"], 0o600)
        pre = c["topic_prefix"]
        # Thiet bi chi duoc GHI trang thai cua minh; chi dashboard doc/ghi tat ca va doc $SYS.
        with open(p["acl"], "w", encoding="utf-8") as f:
            f.write(f"user {c['dashboard_user']}\ntopic readwrite #\ntopic read $SYS/#\n\n"
                    f"user {c['device_user']}\ntopic write {pre}/devices/+/status\n"
                    f"topic read {pre}/cmd/#\n")
        os.chmod(p["acl"], 0o600)
        with open(p["conf"], "w", encoding="utf-8") as f:
            f.write(
                # Chay bang root thi Mosquitto tu ha quyen xuong user "mosquitto" va khong doc duoc
                # file mat khau (chmod 600) -> giu nguyen user hien tai.
                ("user root\n" if hasattr(os, "geteuid") and os.geteuid() == 0 else "") +
                f"listener {c['port']} {c['bind']}\n"
                "allow_anonymous false\n"
                f"password_file {p['passwd']}\n"
                f"acl_file {p['acl']}\n"
                "persistence true\n"
                f"persistence_location {p['data']}/\n"
                "sys_interval 10\n"
                "log_dest stderr\n"
                "log_dest topic\n"       # day log ket noi ra $SYS/broker/log/N de dashboard doc
                "log_type error\nlog_type warning\nlog_type notice\n"
                "connection_messages true\n"
            )

    def _spawn_broker(self, binary):
        """Chay broker bang file 'binary'; cho toi ~6 giay den khi cong mo.
        Tra ve (ok, doan_cuoi_cua_log_loi)."""
        c, p = self.cfg, self._paths()
        open(p["logfile"], "wb").close()          # log moi cho moi lan thu, de doc dung loi cua lan nay
        logf = open(p["logfile"], "ab")
        self._proc = subprocess.Popen([binary, "-c", p["conf"]], stdout=logf, stderr=logf)
        for _ in range(40):
            if self._proc.poll() is not None:
                break
            if _port_open("127.0.0.1", c["port"]):
                return True, ""
            time.sleep(0.15)
        if self._proc.poll() is None:             # van song nhung khong mo cong
            self._proc.terminate()
        tail = ""
        try:
            with open(p["logfile"], "r", encoding="utf-8", errors="replace") as f:
                tail = " | ".join(f.read().strip().splitlines()[-3:])
        except Exception:
            pass
        return False, tail

    def _ensure_broker(self):
        c, p = self.cfg, self._paths()
        binary = shutil.which(c["mosquitto_bin"])
        if not binary or not shutil.which(c["mosquitto_passwd_bin"]):
            self.status.update(broker="missing", error="Chua cai Mosquitto tren laptop: sudo apt install mosquitto")
            return False
        self._load_or_create_creds()
        try:
            self._write_broker_files()
        except Exception as e:
            self.status.update(broker="failed", error=f"Khong tao duoc cau hinh broker: {e}")
            return False
        if _port_open("127.0.0.1", c["port"]):
            self.status.update(broker="external", error="")
            self.log(f"[MQTT] Cong {c['port']} da co broker chay san - dung lai (khong tu bat).")
            return True
        real = os.path.realpath(binary)
        ok, tail = self._spawn_broker(binary)
        if not ok and "Unable to open" in tail and not real.startswith("/snap/"):
            # AppArmor (Ubuntu) chi cho /usr/sbin/mosquitto doc file o vai thu muc he thong nen khong
            # mo duoc file cau hinh nam trong thu muc du an. Chay 1 BAN SAO cua chinh file mosquitto
            # trong thu muc du an - duong dan khac nen khong bi profile do rang buoc.
            copy = os.path.join(self.dir, "mosquitto_run")
            try:
                shutil.copy2(real, copy)
                os.chmod(copy, 0o700)
                self.log("[MQTT] Mosquitto he thong khong doc duoc file cau hinh (nhieu kha nang do AppArmor) "
                         "- thu lai bang ban sao trong thu muc du an.")
                ok, tail = self._spawn_broker(copy)
            except Exception as e:
                tail = f"{tail} | khong tao duoc ban sao: {e}"
        if ok:
            self.status.update(broker="started", error="")
            self.log(f"[MQTT] Da bat broker Mosquitto (cong {c['port']}).")
            return True
        hint = ""
        if real.startswith("/snap/"):
            hint = (" Mosquitto cai bang snap bi han che truy cap file - hay go ban snap va cai ban apt: "
                    "sudo snap remove mosquitto && sudo apt install mosquitto")
        elif "Unable to open" in tail:
            hint = (f" Kiem tra: sudo dmesg | grep -i apparmor | tail -5  (file: {p['conf']}, "
                    f"mosquitto: {real})")
        self.status.update(broker="failed", error=f"Broker khong khoi dong duoc: {tail[:300]}.{hint}")
        return False

    # ------------------------------------------------------------- mqtt client
    def _start_client(self):
        import paho.mqtt.client as mqtt
        cid = self.cfg["dashboard_client_id"]
        try:
            client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=cid)
        except AttributeError:               # paho-mqtt 1.x
            client = mqtt.Client(client_id=cid)
        client.username_pw_set(self.cfg["dashboard_user"], self.creds["dashboard_pass"])
        client.on_connect = self._on_connect
        client.on_disconnect = self._on_disconnect
        client.on_message = self._on_message
        client.reconnect_delay_set(1, 10)
        client.connect_async("127.0.0.1", self.cfg["port"], keepalive=30)
        client.loop_start()
        self._client = client

    def _on_connect(self, client, userdata, flags, rc, *rest):
        failed = rc.is_failure if hasattr(rc, "is_failure") else (rc != 0)
        if failed:
            self.status.update(connected=False, error=f"Dashboard khong dang nhap duoc broker MQTT: {rc}")
            return
        self.status.update(connected=True, error="")
        pre = self.cfg["topic_prefix"]
        for t in (f"{pre}/devices/+/status", "$SYS/broker/log/#", "$SYS/broker/clients/connected"):
            client.subscribe(t, qos=1)

    def _on_disconnect(self, client, userdata, *args):
        self.status["connected"] = False

    def _on_message(self, client, userdata, msg):
        try:
            self.handle_message(msg.topic, msg.payload.decode("utf-8", "replace"))
        except Exception as e:           # 1 ban tin hong khong duoc lam chet luong nhan
            self.log(f"[MQTT] Loi xu ly ban tin {msg.topic}: {e}")

    # ----------------------------------------------------------------- registry
    def _ignored(self, cid):
        return cid.startswith(self.cfg["dashboard_client_id"])

    def _rec(self, dev_id):
        r = self.devices.get(dev_id)
        if r is None:
            r = {"id": dev_id, "hostname": None, "mac": None, "ip": None, "ips": {}, "ssh_user": "root",
                 "role": None, "user": None, "has_status": False, "source": "log",
                 "first_seen": _now_iso(), "last_seen": None,
                 "online_flag": False, "hb_time": 0.0}
            self.devices[dev_id] = r
        return r

    def handle_message(self, topic, payload, now=None):
        """Xu ly 1 ban tin MQTT (tach rieng de test duoc khong can broker)."""
        now = now or time.time()
        pre = self.cfg["topic_prefix"]
        with self.lock:
            if topic.startswith("$SYS/broker/log/"):
                ev = parse_log_line(payload)
                if not ev or self._ignored(ev[1]):
                    return
                if ev[0] == "disconnect":
                    r = self.devices.get(ev[1])   # chi cap nhat thiet bi DA BIET, khong tao moi tu su kien ngat
                    if r is not None and not r["has_status"]:
                        r["online_flag"] = False
                        self._dirty = True
                    return
                r = self._rec(ev[1])
                if ev[0] == "connect":
                    r["user"] = ev[3] or r["user"]
                    if not r["ip"]:
                        r["ip"] = ev[2]
                    r["last_conn_ip"] = ev[2]
                    if not r["has_status"]:      # nguon status (neu co) moi la nguon chinh
                        r["online_flag"], r["hb_time"], r["last_seen"] = True, now, _now_iso(now)
                self._dirty = True
            elif topic == "$SYS/broker/clients/connected":
                try:
                    self.status["sys_connected"] = int(payload)
                except ValueError:
                    pass
            elif topic.startswith(pre + "/devices/") and topic.endswith("/status"):
                dev_id = topic[len(pre) + len("/devices/"):-len("/status")]
                if not dev_id or "/" in dev_id:
                    return
                try:
                    data = json.loads(payload)
                except ValueError:
                    return
                r = self._rec(dev_id)
                r["has_status"], r["source"] = True, "agent"
                r["online_flag"] = bool(data.get("online"))
                if r["online_flag"]:
                    r["hb_time"], r["last_seen"] = now, _now_iso(now)
                    for k in ("hostname", "mac", "ssh_user"):
                        if data.get(k):
                            r[k] = data[k]
                    ips = {}
                    for item in data.get("ips") or []:
                        if "=" in str(item):
                            k, v = str(item).split("=", 1)
                            ips[k] = v
                    if ips:
                        r["ips"] = ips
                    r["ip"] = data.get("lan_ip") or r["ip"] or r.get("last_conn_ip")
                self._dirty = True

    def _effective_online(self, r, now):
        if not r["online_flag"]:
            return False
        if r["has_status"]:     # co heartbeat -> qua han thi coi la offline (vd broker/laptop bi tat)
            return (now - r["hb_time"]) <= self.cfg["stale_sec"]
        return True

    def snapshot(self):
        now = time.time()
        with self.lock:
            out = [{
                "id": r["id"], "ip": r["ip"] or "", "hostname": r["hostname"] or r["id"],
                "mac": r["mac"] or "", "online": self._effective_online(r, now),
                "ifaces": [f"{k}={v}" for k, v in sorted(r["ips"].items())],
                "role": r["role"], "first_seen": r["first_seen"], "last_seen": r["last_seen"],
                "source": r["source"], "user": r["user"],
            } for r in self.devices.values()]
        out.sort(key=lambda d: (not d["online"], d["hostname"].lower()))
        return out

    def set_role(self, dev_id, role):
        with self.lock:
            if dev_id not in self.devices:
                return False
            if role == "minipc":
                for r in self.devices.values():
                    if r["role"] == "minipc":
                        r["role"] = None
            self.devices[dev_id]["role"] = role
            self._dirty = True
        self.save()
        return True

    def forget(self, dev_id):
        with self.lock:
            existed = self.devices.pop(dev_id, None) is not None
            self._dirty = True
        self.save()
        return existed

    # -------------------------------------------------------------- persistence
    PERSIST_KEYS = ("id", "hostname", "mac", "ip", "ips", "ssh_user", "role", "user",
                    "has_status", "source", "first_seen", "last_seen")

    def _load_devices(self):
        try:
            with open(self.devices_path, "r", encoding="utf-8") as f:
                saved = json.load(f)
        except Exception:
            return
        with self.lock:
            for dev_id, data in saved.items():
                r = self._rec(dev_id)
                r.update({k: data[k] for k in self.PERSIST_KEYS if k in data})
                r["online_flag"], r["hb_time"] = False, 0.0   # trang thai that do broker bao ve sau

    def save(self):
        with self.lock:
            data = {i: {k: r.get(k) for k in self.PERSIST_KEYS} for i, r in self.devices.items()}
            self._dirty = False
        os.makedirs(os.path.dirname(self.devices_path), exist_ok=True)
        tmp = self.devices_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.devices_path)

    def _saver_loop(self):
        while not self._stop.wait(3):
            if self._dirty:
                try:
                    self.save()
                except Exception:
                    pass

    # ---------------------------------------------------------------- lifecycle
    def start(self):
        if not self.cfg["enabled"]:
            self.status.update(broker="disabled", error="MQTT dang tat (mqtt.enabled=false)")
            return
        try:
            import paho.mqtt.client  # noqa: F401
        except ImportError:
            self.status.update(broker="missing", error="Thieu thu vien paho-mqtt: pip install paho-mqtt")
            return
        self._load_devices()
        if self._ensure_broker():
            self._start_client()
            self.write_agent_files()
        threading.Thread(target=self._saver_loop, daemon=True).start()
        atexit.register(self.stop)

    def stop(self):
        self._stop.set()
        try:
            self.save()
        except Exception:
            pass
        if self._client is not None:
            try:
                self._client.loop_stop()
                self._client.disconnect()
            except Exception:
                pass
            self._client = None
        if self._proc is not None and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._proc.kill()
        self._proc = None

    # ------------------------------------------------------------ agent scripts
    def advertise_host(self):
        h = (self.cfg.get("advertise_host") or "").strip()
        if h:
            return h
        if self.advertise_resolver:
            try:
                h = self.advertise_resolver()
            except Exception:
                h = None
        return h or "<IP-LAPTOP>"

    def agent_script(self):
        c = self.cfg
        return (AGENT_TEMPLATE
                .replace("__BROKER__", self.advertise_host())
                .replace("__PORT__", str(c["port"]))
                .replace("__USER__", c["device_user"])
                .replace("__PASS__", self.creds.get("device_pass", ""))
                .replace("__PREFIX__", c["topic_prefix"])
                .replace("__LAN_IFACE__", c["lan_iface"])
                .replace("__INTERVAL__", str(int(c["heartbeat_sec"]))))

    def install_script(self):
        return (INSTALL_TEMPLATE
                .replace("__AGENT__", self.agent_script().rstrip("\n"))
                .replace("__INIT__", INIT_TEMPLATE.rstrip("\n")))

    def write_agent_files(self):
        """Ghi san 2 file (mat khau nam trong do nen chmod 600) de nguoi dung chi
        viec 'ssh ... < install_agent.sh'. Goi lai khi IP laptop doi."""
        try:
            for name, text in (("lantest_agent.sh", self.agent_script()),
                               ("install_agent.sh", self.install_script())):
                path = os.path.join(self.dir, name)
                with open(path, "w", encoding="utf-8", newline="\n") as f:
                    f.write(text)
                os.chmod(path, 0o600)
        except Exception as e:
            self.log(f"[MQTT] Khong ghi duoc file agent: {e}")

    def public_status(self):
        s = dict(self.status)
        s.update(advertise_host=self.advertise_host(),
                 install_script=os.path.join(self.dir, "install_agent.sh"),
                 devices_online=sum(1 for d in self.snapshot() if d["online"]))
        return s
