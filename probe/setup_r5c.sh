#!/bin/sh
# setup_r5c.sh - chuan bi NanoPi R5C (FriendlyWrt / OpenWrt 25.12) cho cac bai test cua dashboard.
#
# Chay TREN LAPTOP (SSH qua dia chi DAY 192.168.10.2 - khong phai dia chi WiFi, vi script co the
# lam WiFi khoi dong lai):
#     ssh root@192.168.10.2 'sh -s' < setup_r5c.sh
# Bat cac tuy chon bang bien moi truong, vd:
#     ssh root@192.168.10.2 'AP_SSID=R5C-TEST COUNTRY=VN sh -s' < setup_r5c.sh
#
# Co the chay lai nhieu lan (da co gi thi bo qua).
#
# MAC DINH chi lam 2 viec it rui ro:
#   1. Mo tuong lua cho luong multicast / IGMP tu phia router vao (de ffmpeg o nut 5, 9 nhan duoc luong).
#   2. Tat dich vu udpxy mac dinh cua goi cai (dashboard tu bat udpxy rieng cua no tren cong khac).
# Roi IN BAO CAO (khong sua gi) ve: WiFi (cong suat, ma quoc gia, kha nang chay AP+client), LXC/ipvlan
# (nut 7), tuong lua, ARP.
#
# TUY CHON (mac dinh TAT):
#   AP_SSID=<ten>   tao AP phy0-ap0 cho nut 6 tren cung radio voi ket noi WiFi client (mat khau AP_KEY,
#                   mac dinh 12345678). AP thuoc mang lan (br-lan, 192.168.2.0/24).
#   COUNTRY=VN      dat ma quoc gia cho radio (anh huong cong suat / kenh 5 GHz).
#   ARP_FIX=1       dat arp_ignore=1, arp_announce=2 VINH VIEN (sysctl.d). Chi can neu muon do rieng duong
#                   day / WiFi khi ca hai cung dai mang (nut 8 co tuy chon tam thoi rieng).

AP_SSID=${AP_SSID:-}
AP_KEY=${AP_KEY:-12345678}
COUNTRY=${COUNTRY:-}
ARP_FIX=${ARP_FIX:-0}

FW_CHANGED=0
WIFI_CHANGED=0

say() { echo "[r5c] $*"; }

# ------------------------------------------------------------------ 1. tuong lua
has_rule() { uci -q show firewall | grep -q "name='$1'"; }

if ! has_rule Allow-Multicast-WAN; then
  uci add firewall rule >/dev/null
  uci set firewall.@rule[-1].name='Allow-Multicast-WAN'
  uci set firewall.@rule[-1].src='wan'
  uci set firewall.@rule[-1].proto='udp'
  uci set firewall.@rule[-1].family='ipv4'
  uci set firewall.@rule[-1].dest_ip='224.0.0.0/4'
  uci set firewall.@rule[-1].target='ACCEPT'
  FW_CHANGED=1
  say "Da them quy tac tuong lua Allow-Multicast-WAN (cho multicast tu phia router vao)."
else
  say "Quy tac Allow-Multicast-WAN da co - bo qua."
fi

if ! uci -q show firewall | grep -qi "proto='igmp'"; then
  uci add firewall rule >/dev/null
  uci set firewall.@rule[-1].name='Allow-IGMP-WAN'
  uci set firewall.@rule[-1].src='wan'
  uci set firewall.@rule[-1].proto='igmp'
  uci set firewall.@rule[-1].family='ipv4'
  uci set firewall.@rule[-1].target='ACCEPT'
  FW_CHANGED=1
  say "Da them quy tac tuong lua Allow-IGMP-WAN."
else
  say "Da co quy tac cho IGMP - bo qua."
fi

if ! has_rule Allow-SSH-WAN; then
  say "CHU Y: chua co quy tac Allow-SSH-WAN (SSH tu phia router). Them thu cong neu SSH qua dia chi day/WiFi bi chan."
fi

if [ "$FW_CHANGED" = 1 ]; then
  uci commit firewall
  [ -x /etc/init.d/firewall ] && /etc/init.d/firewall restart >/dev/null 2>&1
  say "Da ap dung tuong lua."
fi

# ------------------------------------------------------------------ 2. udpxy mac dinh
if [ -x /etc/init.d/udpxy ]; then
  /etc/init.d/udpxy stop >/dev/null 2>&1
  /etc/init.d/udpxy disable >/dev/null 2>&1
  say "Da tat dich vu udpxy mac dinh (dashboard tu bat udpxy rieng khi chay bai test)."
else
  say "Khong co dich vu udpxy mac dinh - bo qua."
fi

# ------------------------------------------------------------------ 3. tuy chon: ma quoc gia
if [ -n "$COUNTRY" ]; then
  for r in $(uci show wireless 2>/dev/null | grep '=wifi-device' | cut -d. -f2 | cut -d= -f1); do
    if [ "$(uci -q get wireless.$r.country)" != "$COUNTRY" ]; then
      uci set wireless.$r.country="$COUNTRY"
      WIFI_CHANGED=1
      say "Dat ma quoc gia $COUNTRY cho $r."
    fi
  done
fi

# ------------------------------------------------------------------ 4. tuy chon: AP cho nut 6
if [ -n "$AP_SSID" ]; then
  STA_SEC=""; RADIO=""
  for s in $(uci show wireless 2>/dev/null | grep '=wifi-iface' | cut -d. -f2 | cut -d= -f1); do
    if [ "$(uci -q get wireless.$s.mode)" = sta ]; then STA_SEC=$s; RADIO=$(uci -q get wireless.$s.device); break; fi
  done
  if [ -z "$RADIO" ]; then
    say "KHONG tao duoc AP: chua co ket noi WiFi client de biet radio nao (hay noi WiFi truoc)."
  elif uci -q show wireless | grep -q "wireless.[^.]*.mode='ap'"; then
    say "Da co AP (mode=ap) - bo qua tao AP."
  else
    uci add wireless wifi-iface >/dev/null
    uci set wireless.@wifi-iface[-1].device="$RADIO"
    uci set wireless.@wifi-iface[-1].mode='ap'
    uci set wireless.@wifi-iface[-1].network='lan'
    uci set wireless.@wifi-iface[-1].ssid="$AP_SSID"
    uci set wireless.@wifi-iface[-1].encryption='psk2'
    uci set wireless.@wifi-iface[-1].key="$AP_KEY"
    WIFI_CHANGED=1
    say "Da them AP '$AP_SSID' tren $RADIO (mang lan). Kiem tra muc 'WiFi' ben duoi xem card co chay AP + client dong thoi duoc khong."
  fi
fi

# ------------------------------------------------------------------ 5. tuy chon: ARP
if [ "$ARP_FIX" = 1 ]; then
  mkdir -p /etc/sysctl.d
  printf 'net.ipv4.conf.all.arp_ignore=1\nnet.ipv4.conf.all.arp_announce=2\n' > /etc/sysctl.d/99-lantest-arp.conf
  sysctl -p /etc/sysctl.d/99-lantest-arp.conf >/dev/null 2>&1
  say "Da dat arp_ignore=1, arp_announce=2 (vinh vien; go bo: rm /etc/sysctl.d/99-lantest-arp.conf roi khoi dong lai)."
fi

# ------------------------------------------------------------------ ap dung WiFi
if [ "$WIFI_CHANGED" = 1 ]; then
  uci commit wireless
  say "Dang khoi dong lai WiFi (khoang 15-20 giay; SSH qua dia chi DAY van giu)..."
  wifi reload >/dev/null 2>&1
  sleep 20
fi

# ------------------------------------------------------------------ BAO CAO
echo
echo "================ BAO CAO R5C ================"
echo "--- Route (cong day eth0 va WiFi cung dai mang; route mac dinh di qua cong nao?) ---"
ip route
echo
echo "--- WiFi ---"
iw dev 2>/dev/null | grep -E "Interface|type|channel|txpower|ssid" || echo "(khong co interface WiFi)"
echo "Ma quoc gia hien tai:"; iw reg get 2>/dev/null | grep -m2 -E "country|phy#" || echo "(khong doc duoc)"
echo "Tinh trang AP + client dong thoi (valid interface combinations):"
iw phy 2>/dev/null | sed -n '/valid interface combinations/,/Device supports/p' | head -12 || true
echo
echo "--- Nut 7 (LXC / ipvlan) ---"
for c in lxc-start lxc-create lxc-attach; do printf '%s: ' "$c"; command -v "$c" || echo "THIEU"; done
printf 'ipvlan (module): '; if lsmod 2>/dev/null | grep -q '^ipvlan'; then echo "da nap"; elif modprobe ipvlan 2>/dev/null; then echo "nap duoc"; else echo "KHONG co/khong nap duoc"; fi
printf 'ldd: '; command -v ldd || echo "THIEU"
echo
echo "--- Tuong lua & ARP ---"
uci -q show firewall | grep -E "name='(Allow-Multicast-WAN|Allow-IGMP-WAN|Allow-SSH-WAN)'" 
for k in net.ipv4.conf.all.rp_filter net.ipv4.conf.all.arp_ignore net.ipv4.conf.all.arp_announce; do printf '%s = ' "$k"; sysctl -n "$k" 2>/dev/null || echo "?"; done
echo "============================================"
