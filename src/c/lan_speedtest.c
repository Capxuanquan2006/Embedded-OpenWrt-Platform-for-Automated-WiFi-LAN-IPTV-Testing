/*
 * lan_speedtest.c - wired (Ethernet) link telemetry + Ookla speedtest collector.
 *
 * Every scan: samples the interface counters for <window> seconds, reads link
 * state (ethtool, sysfs fallback), runs the Ookla speedtest bound to the interface,
 * appends one row, rewrites the .xlsx snapshot and publishes the row as JSON.
 *
 * Usage: lan_speedtest [-b broker] [-p port] [-i interval_s] [-w scan_window_s]
 *                      [-I interface] [-s ookla_server_id] [-o output.xlsx]
 * Extra MQTT commands (topic lanspeed/control): speedtest:on | speedtest:off | speedtest_now
 */
#define _GNU_SOURCE
#include "common.h"

#include <getopt.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static const char *const HEADERS[] = {
    "Timestamp", "Interface", "Router IP", "Scan(s)", "Link State", "Speed(Mbps)", "Duplex",
    "Auto-Negotiation", "MTU", "MAC Address", "RX Throughput(Mbps)", "TX Throughput(Mbps)",
    "RX pkt/s", "TX pkt/s", "RX Bytes Total", "TX Bytes Total", "RX Errors", "RX Dropped",
    "TX Errors", "TX Dropped", "Speedtest Server", "Ping Latency(ms)", "Jitter(ms)",
    "Download(Mbps)", "Upload(Mbps)", "Packet Loss(%)", "Result URL"
};
#define NCOLS ((int)(sizeof HEADERS / sizeof HEADERS[0]))

typedef struct {
    char state[16], duplex[16], autoneg[16], mac[24];
    int  has_speed, has_mtu;
    long speed, mtu;
} link_info_t;

typedef struct {
    control_t  ctl;
    table_t    table;
    char       iface[32], router[64], out_path[512];
    int        window, server_id;
    atomic_int st_enabled, st_force;
} app_t;

static const char *after(const char *line, const char *key)
{
    const char *p = strstr(line, key);
    return p ? p + strlen(key) : NULL;
}

static void link_collect(const char *iface, link_info_t *l)
{
    char cmd[160], out[4096], path[128], tmp[64], *save, *line;
    const char *v;

    memset(l, 0, sizeof *l);
    snprintf(l->duplex, sizeof l->duplex, "-");
    snprintf(l->autoneg, sizeof l->autoneg, "-");
    iface_operstate(iface, l->state, sizeof l->state);

    /* ethtool first ... */
    snprintf(cmd, sizeof cmd, "ethtool %s 2>/dev/null", iface);
    run_capture(cmd, out, sizeof out);
    for (line = strtok_r(out, "\n", &save); line; line = strtok_r(NULL, "\n", &save)) {
        if ((v = after(line, "Speed: "))) {
            if (atol(v) > 0) { l->speed = atol(v); l->has_speed = 1; }
        } else if ((v = after(line, "Duplex: "))) {
            snprintf(l->duplex, sizeof l->duplex, "%s", v);
        } else if ((v = after(line, "Auto-negotiation: "))) {
            snprintf(l->autoneg, sizeof l->autoneg, "%s", v);
        }
    }

    /* ... sysfs as fallback (ethtool missing or no permission) */
    if (!l->has_speed) {
        snprintf(path, sizeof path, "/sys/class/net/%s/speed", iface);
        if (read_text_file(path, tmp, sizeof tmp) == 0 && atol(tmp) > 0) {
            l->speed = atol(tmp);
            l->has_speed = 1;
        }
    }
    if (!strcmp(l->duplex, "-")) {
        snprintf(path, sizeof path, "/sys/class/net/%s/duplex", iface);
        if (read_text_file(path, tmp, sizeof tmp) == 0 && tmp[0]) {
            char *t = str_trim(tmp);
            t[0] = (char)(t[0] >= 'a' && t[0] <= 'z' ? t[0] - 32 : t[0]);
            snprintf(l->duplex, sizeof l->duplex, "%s", t);
        }
    }

    snprintf(path, sizeof path, "/sys/class/net/%s/mtu", iface);
    if (read_text_file(path, tmp, sizeof tmp) == 0 && atol(tmp) > 0) {
        l->mtu = atol(tmp);
        l->has_mtu = 1;
    }
    snprintf(path, sizeof path, "/sys/class/net/%s/address", iface);
    if (read_text_file(path, tmp, sizeof tmp) == 0)
        snprintf(l->mac, sizeof l->mac, "%s", str_trim(tmp));
}

#define S(v)      cell_set_s(&row[i++], (v))
#define N(v)      cell_set_n(&row[i++], (v))
#define NV(ok, v) do { if (ok) cell_set_n(&row[i], (v)); i++; } while (0)
#define SV(ok, v) do { if (ok) cell_set_s(&row[i], (v)); i++; } while (0)

static void scan(void *u)
{
    app_t *a = u;
    char ts[32];
    now_str(ts, sizeof ts);
    printf("\n===== LAN/Speedtest scan luc %s =====\n", ts);

    counters_t c0, c1;
    double secs = sample_counters(&a->ctl, a->iface, a->window, &c0, &c1);
    if (secs <= 0) memset(&c1, 0, sizeof c1);

    link_info_t l;
    link_collect(a->iface, &l);

    ookla_t st;
    memset(&st, 0, sizeof st);
    int force = atomic_exchange(&a->st_force, 0);
    if ((atomic_load(&a->st_enabled) || force) && atomic_load(&a->ctl.keep_alive)) {
        printf("--- Speedtest (%s) ---\n", a->iface);
        if (ookla_run(a->iface, a->server_id, &st) == 0)
            printf(" Result: %s\n", st.url);
    } else {
        puts("--- Speedtest: bo qua lan nay ---");
    }

    double rx_mbps = rate_mbps(c0.rx_bytes, c1.rx_bytes, secs);
    double tx_mbps = rate_mbps(c0.tx_bytes, c1.tx_bytes, secs);
    double rx_pps = rate_pps(c0.rx_packets, c1.rx_packets, secs);
    double tx_pps = rate_pps(c0.tx_packets, c1.tx_packets, secs);

    cell_t *row = table_add_row(&a->table);
    if (row) {
        int i = 0;
        S(ts); S(a->iface); S(a->router); N((double)(int)(secs + 0.5));
        S(l.state);
        NV(l.has_speed, (double)l.speed);
        S(l.duplex); S(l.autoneg);
        NV(l.has_mtu, (double)l.mtu);
        SV(l.mac[0], l.mac);
        N(rx_mbps); N(tx_mbps); N(rx_pps); N(tx_pps);
        N((double)c1.rx_bytes); N((double)c1.tx_bytes);
        N((double)c1.rx_errors); N((double)c1.rx_dropped);
        N((double)c1.tx_errors); N((double)c1.tx_dropped);
        SV(st.ran, st.server);
        NV(st.has_latency, st.latency); NV(st.has_jitter, st.jitter);
        NV(st.has_down, st.down); NV(st.has_up, st.up); NV(st.has_loss, st.loss);
        SV(st.ran, st.url);
        if (i != NCOLS) fprintf(stderr, "[loi noi bo] so cot (%d) khong khop header (%d)\n", i, NCOLS);
    }

    printf(" Interface: %-10s  Router IP: %-15s  MAC: %s\n", a->iface, a->router, l.mac);
    printf(" Link: %s  Speed: %ld Mbps  Duplex: %s  Autoneg: %s  MTU: %ld\n", l.state,
           l.has_speed ? l.speed : 0, l.duplex, l.autoneg, l.has_mtu ? l.mtu : 0);
    printf(" Rate(%ds window): RX %.3f Mbps / %.1f pkt/s   TX %.3f Mbps / %.1f pkt/s\n",
           (int)(secs + 0.5), rx_mbps, rx_pps, tx_mbps, tx_pps);
    printf(" RX Errors: %llu  RX Dropped: %llu  TX Errors: %llu  TX Dropped: %llu\n",
           (unsigned long long)c1.rx_errors, (unsigned long long)c1.rx_dropped,
           (unsigned long long)c1.tx_errors, (unsigned long long)c1.tx_dropped);
    if (st.ran) {
        printf(" Latency: %.2f ms (jitter %.2f ms)  Loss: %.1f%%\n", st.latency, st.jitter, st.loss);
        printf(" Download: %.2f Mbps   Upload: %.2f Mbps\n", st.down, st.up);
    }
    puts("========================================================");

    jb_t j;
    jb_begin(&j);
    jb_str(&j, "timestamp", ts);
    jb_str(&j, "interface", a->iface);
    jb_str(&j, "router_ip", a->router);
    jb_str(&j, "link_state", l.state);
    jb_num(&j, "speed_mbps", l.has_speed, (double)l.speed, 0);
    jb_str(&j, "duplex", l.duplex);
    jb_num(&j, "rx_throughput_mbps", 1, rx_mbps, 3);
    jb_num(&j, "tx_throughput_mbps", 1, tx_mbps, 3);
    jb_int(&j, "rx_bytes_total", (long long)c1.rx_bytes);
    jb_int(&j, "tx_bytes_total", (long long)c1.tx_bytes);
    jb_obj(&j, "speedtest");
    jb_bool(&j, "ran", st.ran);
    jb_str(&j, "server", st.server);
    jb_num(&j, "latency_ms", st.has_latency, st.latency, 2);
    jb_num(&j, "jitter_ms", st.has_jitter, st.jitter, 2);
    jb_num(&j, "download_mbps", st.has_down, st.down, 2);
    jb_num(&j, "upload_mbps", st.has_up, st.up, 2);
    jb_num(&j, "packet_loss_pct", st.has_loss, st.loss, 1);
    jb_obj_end(&j);
    jb_end(&j);
    control_publish(&a->ctl, j.buf);

    if (table_write_xlsx(&a->table, a->out_path, "LanSpeedtest", HEADERS) != 0)
        fprintf(stderr, "Khong ghi duoc file xlsx: %s\n", a->out_path);
}

static int extra_cmd(control_t *c, const char *cmd, void *user)
{
    app_t *a = user;
    if (!strcmp(cmd, "speedtest:on"))  { atomic_store(&a->st_enabled, 1); return 1; }
    if (!strcmp(cmd, "speedtest:off")) { atomic_store(&a->st_enabled, 0); return 1; }
    if (!strcmp(cmd, "speedtest_now")) {
        atomic_store(&a->st_force, 1);
        atomic_store(&c->scan_now, 1);
        return 1;
    }
    return 0;
}

int main(int argc, char **argv)
{
    static app_t app;
    const char *broker = "localhost";
    int port = 1883, interval = 60, opt;

    memset(&app, 0, sizeof app);
    app.window = 5;
    atomic_init(&app.st_enabled, 1);
    atomic_init(&app.st_force, 0);
    snprintf(app.out_path, sizeof app.out_path, "lan_speedtest.xlsx");

    while ((opt = getopt(argc, argv, "b:p:i:w:I:s:o:h")) != -1) {
        switch (opt) {
        case 'b': broker = optarg; break;
        case 'p': port = atoi(optarg); break;
        case 'i': interval = atoi(optarg); break;
        case 'w': app.window = atoi(optarg) > 0 ? atoi(optarg) : 5; break;
        case 'I': snprintf(app.iface, sizeof app.iface, "%s", optarg); break;
        case 's': app.server_id = atoi(optarg); break;
        case 'o': snprintf(app.out_path, sizeof app.out_path, "%s", optarg); break;
        default:
            fprintf(stderr, "Cach dung: %s [-b broker] [-p port] [-i interval_s] [-w scan_window_s] "
                            "[-I interface] [-s ookla_server_id] [-o output.xlsx]\n", argv[0]);
            return opt == 'h' ? 0 : 1;
        }
    }

    if (!app.iface[0] && detect_wired_iface(app.iface, sizeof app.iface) != 0) {
        fprintf(stderr, "Khong tim thay interface LAN. Dung -I de chi dinh thu cong.\n");
        return 1;
    }
    if (!valid_token(app.iface) || !iface_exists(app.iface)) {
        fprintf(stderr, "Interface khong ton tai hoac ten khong hop le: %s\n", app.iface);
        return 1;
    }
    if (detect_gateway(app.iface, app.router, sizeof app.router) != 0)
        snprintf(app.router, sizeof app.router, "-");

    table_init(&app.table, NCOLS);
    control_init(&app.ctl, interval);
    control_install_signals(&app.ctl);

    printf("File xuat: %s | interval: %ds | scan window: %ds | Ookla server: %s\n", app.out_path,
           interval, app.window, app.server_id > 0 ? "chi dinh" : "tu dong");
    if (control_mqtt_start(&app.ctl, broker, port, "lanspeed", extra_cmd, &app) != 0)
        fprintf(stderr, "Khong ket noi duoc MQTT broker %s:%d\n", broker, port);
    printf("Bat dau scan moi %d giay. Nhan Ctrl+C de thoat.\n", interval);

    control_loop(&app.ctl, scan, &app);

    puts("\nDang thoat chuong trinh...");
    control_stop(&app.ctl);
    table_free(&app.table);
    printf("Da thoat. Ket qua trong file: %s\n", app.out_path);
    return 0;
}
