#!/bin/sh
# setup_pc2_pc3.sh
# Tao (hoac khoi phuc sau reboot) 2 container LXC "pc2" va "pc3" tren miniPC,
# TOAN BO nam tren tmpfs (/tmp) de khong dung dia /dev/root (chi con ~19MB
# trong). Idempotent: chay lai nhieu lan khong sao, container da co roi thi
# bo qua buoc tao, chi dam bao dang chay.
#
# Cach dung:
#   1) Chep file nay len miniPC (scp setup_pc2_pc3.sh root@<ip-mini-pc>:/root/)
#   2) chmod +x /root/setup_pc2_pc3.sh
#   3) Chay: /root/setup_pc2_pc3.sh
#   4) Sau MOI LAN REBOOT miniPC, chay lai buoc 3 truoc khi bam nut #7 tren
#      dashboard (vi /tmp mat het du lieu khi mat dien/reboot).
#      Co the tu dong hoa bang cach them dong sau vao /etc/rc.local (truoc
#      dong "exit 0"):
#         /root/setup_pc2_pc3.sh >/root/setup_pc2_pc3.log 2>&1 &

set -e

# IP TINH gan cho pc2/pc3 (doi tu macvlan sang ipvlan nen KHONG con dung
# udhcpc duoc nua - xem giai thich o ham assign_static_ip ben duoi). Sua lai
# 2 gia tri nay truoc khi chay neu bi trung voi thiet bi khac trong mang.
PC2_IP=192.168.10.220
PC3_IP=192.168.10.221

# Cong CUA HOST noi toi router that (dai 192.168.10.0/24), noi pc2/pc3 se gan ipvlan.
# NanoPi R5C (FriendlyWrt): cong WAN = eth0 (MiniPC cu: eth1). KHONG dung cong LAN (eth1, nam trong br-lan).
HOST_IF=eth0

LXC_DIR=/tmp/lxc
CACHE_DIR=/tmp/lxc-cache
# Dung THANG file ffmpeg tinh dang co san o /tmp/ffmpeg-static/ffmpeg (tmpfs)
# - KHONG copy sang /dev/root vi ffmpeg tinh thuong nang vai chuc MB, trong
# khi /dev/root chi con ~19MB trong. Bind-mount thi khong ton them dung
# luong nao ca (chi la 1 tham chieu, khong copy).
FFMPEG_STATIC=/tmp/ffmpeg-static/ffmpeg

ARCH=$(uname -m)
case "$ARCH" in
  x86_64) LXC_ARCH=amd64 ;;
  aarch64) LXC_ARCH=arm64 ;;
  armv7l|armv7) LXC_ARCH=armhf ;;
  *) LXC_ARCH="$ARCH" ;;
esac

mkdir -p "$LXC_DIR" "$CACHE_DIR"

echo "== Kien truc: $ARCH -> template arch: $LXC_ARCH =="

echo "== Kiem tra module kernel ipvlan (can cho mang cua container) =="
# Doi tu macvlan sang ipvlan: da xac nhan thuc te macvlan (che do bridge) bi
# loi khi 2 container cung join 1 nhom multicast tren chung 1 NIC vat ly -
# container khoi dong SAU (pc3) khong bao gio nhan duoc goi tin, du IGMP van
# bao join thanh cong ("/proc/net/igmp" dung, nhung goi tin thuc te khong
# duoc driver macvlan chuyen tiep dung). ipvlan khong dung bang bam theo MAC
# nhu macvlan nen tranh duoc loi nay.
if ! lsmod | grep -q '^ipvlan' 2>/dev/null; then
  modprobe ipvlan 2>/dev/null || true
fi
if lsmod | grep -q '^ipvlan' 2>/dev/null; then
  echo "ipvlan: OK (da load)"
else
  echo "[!] Chua co module ipvlan. Thu cai:"
  echo "      apk update && apk add kmod-ipvlan        (OpenWrt >= 25.12 dung apk)"
  echo "      opkg update && opkg install kmod-ipvlan  (ban cu dung opkg)"
  echo "    LUU Y: FriendlyWrt dung kernel rieng cua FriendlyELEC; neu goi kmod tren khong"
  echo "    cai duoc hoac khong khop kernel thi nut #7 (dung ipvlan) KHONG chay duoc tren may nay."
  echo "    Roi chay lai script nay."
fi

echo "== Kiem tra xung dot IP tinh du dinh gan ($PC2_IP, $PC3_IP) =="
echo "(Luu y: neu pc2/pc3 dang chay tu LAN CHAY TRUOC voi dung IP nay, chinh no"
echo " se tra loi ping - khong phai xung dot that. Chi dang lo neu ban CHUA TUNG"
echo " chay script nay tren mang hien tai ma van thay canh bao.)"
for IP in "$PC2_IP" "$PC3_IP"; do
  if ping -c 1 -W 1 "$IP" >/dev/null 2>&1; then
    echo "[!] CANH BAO: $IP dang PHAN HOI ping - co the da co thiet bi khac"
    echo "    dung dia chi nay trong mang! Sua lai PC2_IP/PC3_IP o dau file"
    echo "    nay cho khac roi chay lai, tranh xung dot IP."
  else
    echo "$IP: khong thay phan hoi (co ve an toan de dung)."
  fi
done

create_container_if_missing() {
  NAME="$1"
  if [ -d "$LXC_DIR/$NAME" ]; then
    echo "[$NAME] Da ton tai trong $LXC_DIR, bo qua buoc tao."
    return
  fi
  echo "[$NAME] Chua co - dang tao container tren tmpfs (khong dung /dev/root)..."
  set +e
  LXC_CACHE_PATH="$CACHE_DIR" lxc-create -P "$LXC_DIR" -n "$NAME" -t download -- \
    -d openwrt -r snapshot -a "$LXC_ARCH"
  RC=$?
  set -e
  if [ $RC -ne 0 ]; then
    echo ""
    echo "[$NAME][LOI] Tao container that bai (release 'snapshot' co the khong"
    echo "ton tai cho kien truc $LXC_ARCH, hoac khong co Internet). Chay lenh"
    echo "sau de xem danh sach release/kien truc THUC SU co san tren mirror:"
    echo ""
    echo "    LXC_CACHE_PATH=$CACHE_DIR lxc-create -P $LXC_DIR -n $NAME -t download -- --list"
    echo ""
    echo "Roi chay lai voi -r <release-dung> -a <arch-dung> thay cho 'snapshot'."
    exit 1
  fi
}

set_or_replace_line() {
  # $1 = duong dan file config, $2 = ten key (vd "lxc.net.0.link"),
  # $3 = gia tri mong muon. Neu key da co (voi bat ky gia tri nao, kien ca
  # gia tri sai do template tu sinh nhu "lxcbr0") -> GHI DE lai cho dung.
  # Neu chua co -> them moi. Lam vay de idempotent du config cu the nao.
  CFG="$1"; KEY="$2"; VAL="$3"
  if grep -q "^${KEY}[[:space:]]*=" "$CFG" 2>/dev/null; then
    sed -i "s#^${KEY}[[:space:]]*=.*#${KEY} = ${VAL}#" "$CFG"
  else
    echo "${KEY} = ${VAL}" >> "$CFG"
  fi
}

configure_network_if_needed() {
  NAME="$1"
  IP="$2"
  CFG="$LXC_DIR/$NAME/config"
  echo "[$NAME] Dam bao eth0 -> ipvlan che do l2 tren $HOST_IF (KHONG dung br-lan -"
  echo "         do la LAN rieng cua chinh miniPC, khong lien quan mang that"
  echo "         192.168.10.0/24). Che do l2 (khong phai l3) de van nhan duoc"
  echo "         broadcast/multicast giong nhu macvlan bridge truoc day."
  set_or_replace_line "$CFG" "lxc.net.0.type" "ipvlan"
  set_or_replace_line "$CFG" "lxc.net.0.link" "$HOST_IF"
  set_or_replace_line "$CFG" "lxc.net.0.ipvlan.mode" "l2"
  set_or_replace_line "$CFG" "lxc.net.0.flags" "up"
  set_or_replace_line "$CFG" "lxc.net.0.name" "eth0"
  set_or_replace_line "$CFG" "lxc.net.0.ipv4.address" "${IP}/24"
  # KHONG dat "lxc.net.0.ipv4.gateway = auto" o day: LXC chi ho tro gateway
  # tu dong cho loai mang veth/macvlan, dat gia tri nay cho ipvlan se lam
  # container ABORTING ngay khi spawn ("Automatic gateway detection is only
  # supported for veth and macvlan" - da gap loi nay thuc te). Gateway se
  # duoc tu tay gan sau, luc container da chay, boi ham assign_static_ip()
  # ben duoi (dung "ip route add default via ..." qua lxc-attach).
  sed -i "/^lxc.net.0.ipv4.gateway/d" "$CFG" 2>/dev/null || true
  # ipvlan KHONG ho tro MAC rieng cho tung container (dung chung MAC voi
  # cong host) - khac macvlan. Xoa cac dong cau hinh macvlan cu (neu container
  # duoc tao tu ban script truoc, dang nang cap) de idempotent.
  sed -i "/^lxc.net.0.macvlan.mode/d;/^lxc.net.0.hwaddr/d;/^lxc.net.0.veth.pair/d" "$CFG" 2>/dev/null || true
}

clean_redundant_mounts() {
  # Don lai cac dong "lxc.mount.entry" TRO TOI file DA CO SAN trong rootfs
  # cua chinh container (vi du ld-musl-x86_64.so.1, libgcc_s.so.1 do 1 lan
  # chay truoc lo ghi de) - nhung dong nay nguy hiem (co the lech phien ban
  # voi ban goc, gay ABORTING khi khoi dong) va khong can thiet (container
  # da co san ban rieng cua no roi). Idempotent - sua duoc config da lo hong
  # tu truoc, khong chi ngan them moi.
  NAME="$1"
  CFG="$LXC_DIR/$NAME/config"
  ROOTFS="$LXC_DIR/$NAME/rootfs"
  [ -f "$CFG" ] || return
  TMP="${CFG}.tmp.$$"
  : > "$TMP"
  while IFS= read -r LINE; do
    case "$LINE" in
      "lxc.mount.entry = "*)
        REL=$(echo "$LINE" | awk '{print $4}')
        if [ -n "$REL" ] && [ -s "$ROOTFS/$REL" ]; then
          echo "[$NAME] Bo dong mount thua/nguy hiem (container da co san): $LINE"
          continue
        fi
        ;;
    esac
    echo "$LINE" >> "$TMP"
  done < "$CFG"
  mv "$TMP" "$CFG"
}

bind_mount_static_bins() {
  NAME="$1"
  CFG="$LXC_DIR/$NAME/config"
  clean_redundant_mounts "$NAME"
  # ffmpeg tinh (static) - bind thang tu /tmp/ffmpeg-static, khong copy,
  # khong ton dung luong /dev/root. Ca 2 container dung chung 1 file nay.
  # Ffmpeg static KHONG can bind them thu vien .so nao (khong phu thuoc).
  if [ -f "$FFMPEG_STATIC" ] && ! grep -q "usr/bin/ffmpeg" "$CFG" 2>/dev/null; then
    echo "lxc.mount.entry = $FFMPEG_STATIC usr/bin/ffmpeg none bind,ro,create=file 0 0" >> "$CFG"
  fi
  # tcpdump: binary DONG (dynamic) tren host - can bind ca binary LAN cac
  # thu vien .so no phu thuoc (vd libpcap.so.1), neu khong container thieu
  # thu vien se bao loi "symbol not found" khi chay.
  if [ -x /usr/bin/tcpdump ]; then
    if ! grep -q "usr/bin/tcpdump" "$CFG" 2>/dev/null; then
      echo "lxc.mount.entry = /usr/bin/tcpdump usr/bin/tcpdump none bind,ro,create=file 0 0" >> "$CFG"
    fi
    bind_mount_deps_for "$NAME" /usr/bin/tcpdump
  fi
  # udpxy: chi can trong PC3, cung la binary dong nen can bind them .so.
  if [ "$NAME" = "pc3" ] && [ -x /usr/bin/udpxy ]; then
    if ! grep -q "usr/bin/udpxy" "$CFG" 2>/dev/null; then
      echo "lxc.mount.entry = /usr/bin/udpxy usr/bin/udpxy none bind,ro,create=file 0 0" >> "$CFG"
    fi
    bind_mount_deps_for "$NAME" /usr/bin/udpxy
  fi
}

bind_mount_deps_for() {
  # Doc "ldd <binary>" tren host, CHI bind-mount nhung thu vien .so con
  # THIEU trong rootfs container (vi du libpcap.so.1 - thu vien rieng cua
  # goi tcpdump, khong co san trong rootfs OpenWRT toi thieu). TUYET DOI
  # KHONG dong de cac thu vien loi da co san trong container (vd chinh
  # ld-musl-x86_64.so.1, libgcc_s.so.1...) - de nguyen ban goc cua chinh
  # container, vi ghi de bang ban tren host co the lech phien ban va lam
  # hong luon kha nang khoi dong cua container (da gap loi nay thuc te).
  NAME="$1"; BIN="$2"
  CFG="$LXC_DIR/$NAME/config"
  ROOTFS="$LXC_DIR/$NAME/rootfs"
  ldd "$BIN" 2>/dev/null | grep '=>' | awk '{print $3}' | grep -E '^/' | sort -u | \
  while read -r LIB; do
    [ -f "$LIB" ] || continue
    REL="${LIB#/}"
    if [ -s "$ROOTFS/$REL" ]; then
      continue   # container da co san ban rieng cua no - KHONG ghi de
    fi
    if ! grep -qF "lxc.mount.entry = $LIB " "$CFG" 2>/dev/null; then
      echo "lxc.mount.entry = $LIB $REL none bind,ro,create=file 0 0" >> "$CFG"
    fi
  done
}

echo "== Kiem tra ffmpeg tinh (bind-mount truc tiep, khong copy) =="
if [ ! -f "$FFMPEG_STATIC" ]; then
  echo "[!] Khong thay $FFMPEG_STATIC - hay dam bao file nay ton tai TRUOC KHI"
  echo "    khoi dong container (chay lai buoc chuan bi ffmpeg tinh ban dang"
  echo "    dung cho cac bai test khac, vi /tmp la tmpfs nen mat sau reboot)."
fi

for NAME in pc2 pc3; do
  create_container_if_missing "$NAME"
done

configure_network_if_needed pc2 "$PC2_IP"
configure_network_if_needed pc3 "$PC3_IP"

for NAME in pc2 pc3; do
  bind_mount_static_bins "$NAME"
done

for NAME in pc2 pc3; do
  echo "[$NAME] Dung (neu dang chay) roi khoi dong lai de ap dung dung cau hinh moi nhat..."
  lxc-stop -P "$LXC_DIR" -n "$NAME" >/dev/null 2>&1 || true
  sleep 1
  lxc-start -P "$LXC_DIR" -n "$NAME" || echo "[$NAME][LOI] lxc-start that bai - chay 'lxc-start -F -P $LXC_DIR -n $NAME' de xem chi tiet."
done

sleep 2

# QUAN TRONG: container OpenWRT tai ve la 1 he thong OpenWRT day du, tu co
# san UCI mac dinh gan eth0 = "lan" IP TINH 192.168.1.1 (giong het nhau o
# ca 2 container - SAI hoan toan so voi mang that 192.168.10.0/24, va se
# GHI DE len IP tinh ma LXC da gan luc khoi dong container). Phai tat han
# netifd/dnsmasq/firewall cua container, xoa IP sai, roi TU GAN LAI IP tinh
# dung (KHONG con dung udhcpc nhu truoc - vi ipvlan dung chung MAC voi cong host
# nen 2 container gui DHCP request tu "cung 1 MAC" de gay nham lan/tu choi
# o phia DHCP server). Lam idempotent - chay lai nhieu lan khong sao.
HOST_GW=$(ip route show default 2>/dev/null | awk '{for(i=1;i<=NF;i++) if ($i=="via") {print $(i+1); exit}}')
if [ -z "$HOST_GW" ]; then
  echo "[!] Khong tim thay default gateway tren host - container se khong co"
  echo "    route mac dinh (van nhan multicast binh thuong, nhung lenh ping"
  echo "    gateway trong bai test #7 se khong hoat dong)."
fi

assign_static_ip() {
  NAME="$1"; IP="$2"
  echo "[$NAME] Gan lai IP tinh $IP/24 (gateway: ${HOST_GW:-khong co})..."
  # QUAN TRONG: truoc day lenh "ip addr add" bi "2>/dev/null" nuot loi va
  # KHONG kiem tra ket qua - da gap thuc te truong hop eth0 vua len (UP,
  # LOWER_UP) nhung chua san sang nhan lenh "ip addr add" ngay lap tuc, lam
  # gan IP that bai TRONG IM LANG (script van in ra nhu thanh cong, container
  # chay nhung khong co IP/route, chi phat hien duoc khi ping that bai o buoc
  # sau). Gio thu lai toi da 5 lan, moi lan cach 1s, VA kiem tra that bang
  # "ip -4 addr show" sau moi lan thu - chi bao "OK" khi xac nhan IP da len
  # that, canh bao ro rang neu het luot thu van chua co.
  TRIES=5
  i=1
  while [ "$i" -le "$TRIES" ]; do
    lxc-attach -P "$LXC_DIR" -n "$NAME" -- ip addr add "${IP}/24" dev eth0 2>/dev/null || true
    if lxc-attach -P "$LXC_DIR" -n "$NAME" -- sh -c "ip -4 addr show eth0 2>/dev/null | grep -q 'inet '"; then
      break
    fi
    sleep 1
    i=$((i + 1))
  done
  if ! lxc-attach -P "$LXC_DIR" -n "$NAME" -- sh -c "ip -4 addr show eth0 2>/dev/null | grep -q 'inet '"; then
    echo "[$NAME][LOI] Gan IP tinh THAT BAI sau $TRIES lan thu - eth0 van chua co dia chi."
    echo "    Kiem tra thu cong: lxc-attach -P $LXC_DIR -n $NAME -- ip addr add ${IP}/24 dev eth0"
    return 1
  fi
  if [ -n "$HOST_GW" ]; then
    lxc-attach -P "$LXC_DIR" -n "$NAME" -- ip route add default via "$HOST_GW" dev eth0 2>/dev/null
  fi
  echo "[$NAME] Gan IP tinh: OK (da xac nhan)."
}

stop_container_network_stack() {
  # PHAT HIEN MOI: kill -9 truc tiep vao netifd/dnsmasq/odhcpd KHONG dung -
  # da xac nhan thuc te ca pc2 lan pc3 (khong chi 1 container nhu tuong ban
  # dau) deu bi cac dich vu nay SONG LAI sau khi bi kill, kha nang cao la do
  # "procd" (init ben trong container) tu dong RESPAWN netifd (dich vu loi
  # duoc procd giam sat) - tu goc do procd, bi kill -9 nhin giong het 1 vu
  # crash, nen no tu khoi dong lai, roi netifd moi lai doc UCI va tu dong
  # cau hinh/xin DHCP cho eth0 y het ban dau. Kill mai cung chi thang duoc
  # vai giay roi thua lai truoc procd.
  #
  # Cach sua dung goc: KHONG danh nhau voi procd nua, ma xoa han cau hinh
  # UCI de netifd (du co respawn bao nhieu lan) cung KHONG CON LY DO gi de
  # dung vao eth0 - ghi de /etc/config/network thanh 1 file toi gian chi co
  # loopback, roi restart network 1 lan cho ap dung. Voi cau hinh nay,
  # netifd se khong tao udhcpc/odhcpd/dnsmasq nao lien quan eth0 nua, du
  # song lai bao nhieu lan cung khong dong gi den IP tinh minh gan tay sau
  # do (assign_static_ip).
  NAME="$1"
  CFG_DIR="$LXC_DIR/$NAME/rootfs/etc/config"

  # QUAN TRONG: file nay chay voi "set -e" o dau. Cac lenh init.d/restart
  # ben duoi RAT DE tra ve exit code khac 0 trong tinh huong binh thuong
  # (vd "disable" mot service da disable san, "restart" luc dang chuyen
  # trang thai) - neu de set -e "an" thi CHI 1 LENH loi nho se giet chet
  # TOAN BO script ngay lap tuc, bo qua het pc3 phia sau (da gap thuc te
  # dung 1 lan nhu vay). Tam tat set -e trong pham vi ham nay, bat lai o
  # cuoi, giong cach create_container_if_missing() da lam.
  set +e
  lxc-attach -P "$LXC_DIR" -n "$NAME" -- sh -c '
    cat > /etc/config/network <<EOF
config interface "loopback"
	option device "lo"
	option proto "static"
	option ipaddr "127.0.0.1"
	option netmask "255.0.0.0"
EOF
    # Xoa cau hinh dhcp (odhcpd) va firewall lien quan eth0/lan - khong con
    # interface "lan" nao de tham chieu toi nua nen de trong la an toan.
    : > /etc/config/dhcp
    : > /etc/config/firewall
    /etc/init.d/odhcpd stop   >/dev/null 2>&1
    /etc/init.d/dnsmasq stop  >/dev/null 2>&1
    /etc/init.d/firewall stop >/dev/null 2>&1
    /etc/init.d/odhcpd disable   >/dev/null 2>&1
    /etc/init.d/dnsmasq disable  >/dev/null 2>&1
    /etc/init.d/firewall disable >/dev/null 2>&1
    /etc/init.d/network restart >/dev/null 2>&1
  ' 2>/dev/null

  # /etc/init.d/network restart can vai giay de procd dung het udhcpc/netifd
  # cu roi len lai voi config moi (khong con quan ly eth0) - doi va xac nhan
  # that bang ps, thu lai toi da 5 lan neu chua kip on dinh.
  TRIES=5
  i=1
  while [ "$i" -le "$TRIES" ]; do
    sleep 1
    STILL=$(lxc-attach -P "$LXC_DIR" -n "$NAME" -- sh -c 'ps -w 2>/dev/null | grep -E "udhcpc -.*-i eth0|odhcp6c.*eth0|dnsmasq|odhcpd" | grep -v grep')
    if [ -z "$STILL" ]; then
      break
    fi
    i=$((i + 1))
  done
  lxc-attach -P "$LXC_DIR" -n "$NAME" -- sh -c '
    ip addr flush dev eth0 >/dev/null 2>&1
    ip link set eth0 up    >/dev/null 2>&1
  ' 2>/dev/null
  STILL=$(lxc-attach -P "$LXC_DIR" -n "$NAME" -- sh -c 'ps -w 2>/dev/null | grep -E "udhcpc -.*-i eth0|odhcp6c.*eth0|dnsmasq|odhcpd" | grep -v grep')
  if [ -n "$STILL" ]; then
    echo "[$NAME][LOI] Van con dich vu mang lien quan eth0 song sau $TRIES lan thu:"
    echo "$STILL" | sed "s/^/    /"
    echo "    IP tinh se KHONG on dinh (co the bi flush lai). Kiem tra thu cong."
    set -e
    return 1
  fi
  echo "[$NAME] Da vo hieu hoa netifd/dnsmasq/odhcpd quan ly eth0 (da xac nhan)."
  set -e
}


for NAME in pc2 pc3; do
  echo "[$NAME] Tat network/dnsmasq/firewall mac dinh cua OpenWRT ben trong container, xoa IP tinh sai..."
  stop_container_network_stack "$NAME"
done
assign_static_ip pc2 "$PC2_IP"
assign_static_ip pc3 "$PC3_IP"
echo "== Trang thai container =="
lxc-ls -P "$LXC_DIR" --fancy

echo ""
echo "== Kiem tra nhanh cac binary can thiet =="
for NAME in pc2 pc3; do
  echo "--- $NAME ---"
  lxc-attach -P "$LXC_DIR" -n "$NAME" -- sh -c '
    command -v ffmpeg  >/dev/null 2>&1 && echo "  ffmpeg  : OK"  || echo "  ffmpeg  : THIEU"
    command -v tcpdump >/dev/null 2>&1 && echo "  tcpdump : OK"  || echo "  tcpdump : THIEU"
  '
done
lxc-attach -P "$LXC_DIR" -n pc3 -- sh -c '
  command -v udpxy >/dev/null 2>&1 && echo "  udpxy   : OK" || echo "  udpxy   : THIEU"
'

echo ""
echo "Xong. Neu tat ca deu OK, co the bam nut #7 tren dashboard."
echo "Luu y: /tmp/lxc va /tmp/lxc-cache nam tren tmpfs - se MAT khi reboot,"
echo "chay lai script nay sau moi lan reboot truoc khi dung nut #7."
