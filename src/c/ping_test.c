/*
 * ping_test.c - periodic ping collector. Built twice:
 *   wifi_ping_test            (default build)
 *   lan_ping_test             (-DLAN_MODE: bound to a wired interface, adds Interface / Router IP columns)
 *
 * Every scan pings a fixed set of targets (Facebook, Google, YouTube, the gateway),
 * appends one row per target to an in-memory history and rewrites the .xlsx snapshot.
 *
 * Usage:
 *   wifi_ping_test [-b broker] [-p port] [-i interval_s] [-g gateway_ip] [-I iface]
 *                  [-o output.xlsx] [-c ping_count] [-W timeout_s]
 *   lan_ping_test  same options; -I selects the wired interface (auto-detected if omitted)
 */
#define _GNU_SOURCE
#include "common.h"

#include <getopt.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifdef LAN_MODE
#  define PROG         "lan_ping_test"
#  define MQTT_PREFIX  "lantest"
#  define DEFAULT_OUT  "lan_ping_results.xlsx"
#  define SHEET_NAME   "LanPingResults"
#  define KIND_TEXT    "LAN"
#else
#  define PROG         "wifi_ping_test"
#  define MQTT_PREFIX  "wifitest"
#  define DEFAULT_OUT  "ping_results.xlsx"
#  define SHEET_NAME   "PingResults"
#  define KIND_TEXT    "WiFi"
#endif

#ifdef LAN_MODE
static const char *const HEADERS[] = {
    "Thoi gian", "Interface", "Router IP", "Ten", "Dia chi", "Trang thai", "Goi gui", "Goi nhan",
    "Mat goi (%)", "RTT Min (ms)", "RTT Avg (ms)", "RTT Max (ms)", "Jitter/mdev (ms)"
};
#else
static const char *const HEADERS[] = {
    "Thoi gian", "Ten", "Dia chi", "Trang thai", "Goi gui", "Goi nhan",
    "Mat goi (%)", "RTT Min (ms)", "RTT Avg (ms)", "RTT Max (ms)", "Jitter/mdev (ms)"
};
#endif
#define NCOLS ((int)(sizeof HEADERS / sizeof HEADERS[0]))

typedef struct {
    const char *name;
    char        host[64];
} target_t;

typedef struct {
    control_t ctl;
    table_t   table;
    char      iface[32];        /* LAN: always set; WiFi: only when -I is given */
    char      out_path[512];
    int       count, timeout;
    target_t  targets[4];
} app_t;

static void add_row(app_t *a, const char *ts, const char *router, const target_t *t,
                    const ping_res_t *r)
{
    cell_t *row = table_add_row(&a->table);
    if (!row) return;
    int i = 0;
    cell_set_s(&row[i++], ts);
#ifdef LAN_MODE
    cell_set_s(&row[i++], a->iface);
    cell_set_s(&row[i++], router);
#else
    (void)router;
#endif
    cell_set_s(&row[i++], t->name);
    cell_set_s(&row[i++], t->host);
    cell_set_s(&row[i++], r->rx > 0 ? "OK" : "MAT KET NOI");
    cell_set_n(&row[i++], r->tx);
    cell_set_n(&row[i++], r->rx);
    cell_set_n(&row[i++], (double)((int)(r->loss * 10 + 0.5)) / 10.0);
    if (r->has_rtt) {
        cell_set_n(&row[i++], r->rtt_min);
        cell_set_n(&row[i++], r->rtt_avg);
        cell_set_n(&row[i++], r->rtt_max);
        cell_set_n(&row[i++], r->rtt_mdev);
    } else {
        for (int k = 0; k < 4; k++) cell_set_s(&row[i++], "-");
    }
}

static void scan(void *u)
{
    app_t *a = u;
    char ts[32];
    now_str(ts, sizeof ts);
    const char *router = a->targets[3].host;
    const char *bind_if = a->iface[0] ? a->iface : NULL;

    printf("\n===== Ket qua ping %s luc %s", KIND_TEXT, ts);
#ifdef LAN_MODE
    printf(" (if: %s, gateway: %s)", a->iface, router);
#endif
    printf(" =====\n%-10s %-16s %-6s %-6s %-8s %-8s %-8s %-8s %-8s\n", "Ten", "Dia chi", "Gui",
           "Nhan", "Loss%", "Min", "Avg", "Max", "Jitter");
    puts("-------------------------------------------------------------------------");

    for (int k = 0; k < 4 && atomic_load(&a->ctl.keep_alive); k++) {
        const target_t *t = &a->targets[k];
        ping_res_t r;
        ping_host(bind_if, t->host, a->count, a->timeout, &r);
        add_row(a, ts, router, t, &r);

        if (r.has_rtt)
            printf("%-10s %-16s %-6d %-6d %-8.1f %-8.2f %-8.2f %-8.2f %-8.2f\n", t->name, t->host,
                   r.tx, r.rx, r.loss, r.rtt_min, r.rtt_avg, r.rtt_max, r.rtt_mdev);
        else
            printf("%-10s %-16s %-6d %-6d %-8.1f %-8s %-8s %-8s %-8s\n", t->name, t->host, r.tx,
                   r.rx, r.loss, "-", "-", "-", "-");

        jb_t j;
        jb_begin(&j);
#ifdef LAN_MODE
        jb_str(&j, "interface", a->iface);
        jb_str(&j, "router_ip", router);
#endif
        jb_str(&j, "name", t->name);
        jb_str(&j, "host", t->host);
        jb_str(&j, "status", r.rx > 0 ? "OK" : "MAT KET NOI");
        jb_int(&j, "transmitted", r.tx);
        jb_int(&j, "received", r.rx);
        jb_num(&j, "packet_loss_percent", 1, r.loss, 2);
        jb_num(&j, "rtt_min_ms", r.has_rtt, r.rtt_min, 2);
        jb_num(&j, "rtt_avg_ms", r.has_rtt, r.rtt_avg, 2);
        jb_num(&j, "rtt_max_ms", r.has_rtt, r.rtt_max, 2);
        jb_num(&j, "jitter_ms", r.has_rtt, r.rtt_mdev, 2);
        jb_end(&j);
        control_publish(&a->ctl, j.buf);
    }
    puts("===========================================================================");

    if (table_write_xlsx(&a->table, a->out_path, SHEET_NAME, HEADERS) != 0)
        fprintf(stderr, "Khong tao duoc file xlsx: %s\n", a->out_path);
}

static void usage(void)
{
    fprintf(stderr,
            "Cach dung: " PROG " [-b broker] [-p port] [-i interval_s] [-I interface] "
            "[-g gateway_ip] [-o output.xlsx] [-c so_goi_ping] [-W timeout_giay]\n");
}

int main(int argc, char **argv)
{
    static app_t app;
    const char *broker = "localhost";
    int port = 1883, interval = 60, opt;
    char gateway[64] = "";

    memset(&app, 0, sizeof app);
    app.count = 4;
    app.timeout = 2;
    snprintf(app.out_path, sizeof app.out_path, "%s", DEFAULT_OUT);

    while ((opt = getopt(argc, argv, "b:p:i:I:g:o:c:W:h")) != -1) {
        switch (opt) {
        case 'b': broker = optarg; break;
        case 'p': port = atoi(optarg); break;
        case 'i': interval = atoi(optarg); break;
        case 'I': snprintf(app.iface, sizeof app.iface, "%s", optarg); break;
        case 'g': snprintf(gateway, sizeof gateway, "%s", optarg); break;
        case 'o': snprintf(app.out_path, sizeof app.out_path, "%s", optarg); break;
        case 'c': app.count = atoi(optarg) > 0 ? atoi(optarg) : 4; break;
        case 'W': app.timeout = atoi(optarg) > 0 ? atoi(optarg) : 2; break;
        default: usage(); return opt == 'h' ? 0 : 1;
        }
    }

#ifdef LAN_MODE
    if (!app.iface[0] && detect_wired_iface(app.iface, sizeof app.iface) != 0) {
        fprintf(stderr, "Khong tim thay interface LAN. Dung -I de chi dinh thu cong.\n");
        return 1;
    }
#endif
    if (app.iface[0] && !valid_token(app.iface)) {
        fprintf(stderr, "Ten interface khong hop le: %s\n", app.iface);
        return 1;
    }
    if (!gateway[0] && detect_gateway(app.iface[0] ? app.iface : NULL, gateway, sizeof gateway) != 0)
        snprintf(gateway, sizeof gateway, "192.168.1.1");
    if (!valid_token(gateway)) {
        fprintf(stderr, "Dia chi gateway khong hop le: %s\n", gateway);
        return 1;
    }

    app.targets[0] = (target_t){ "Facebook", "facebook.com" };
    app.targets[1] = (target_t){ "Google",   "google.com" };
    app.targets[2] = (target_t){ "YouTube",  "youtube.com" };
    app.targets[3] = (target_t){ "Gateway", "" };
    snprintf(app.targets[3].host, sizeof app.targets[3].host, "%s", gateway);

    table_init(&app.table, NCOLS);
    control_init(&app.ctl, interval);
    control_install_signals(&app.ctl);
    control_mqtt_start(&app.ctl, broker, port, MQTT_PREFIX, NULL, NULL);

    printf("Ket qua se duoc ghi vao file Excel: %s (cap nhat sau moi lan scan)\n", app.out_path);
    printf("Moi lan scan gui %d goi ping, timeout %d giay/goi\n", app.count, app.timeout);
    printf("Bat dau scan moi %d giay. Nhan Ctrl+C de thoat.\n", interval);

    control_loop(&app.ctl, scan, &app);

    puts("\nDang thoat chuong trinh...");
    control_stop(&app.ctl);
    table_free(&app.table);
    printf("Da thoat chuong trinh. Xem ket qua trong file: %s\n", app.out_path);
    return 0;
}
