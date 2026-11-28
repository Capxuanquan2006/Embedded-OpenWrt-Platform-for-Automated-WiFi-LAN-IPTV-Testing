/*
 * wifi_speedtest.c - WiFi link telemetry + Ookla speedtest collector.
 *
 * Every scan:
 *   1. samples the interface byte/packet counters for <window> seconds (background rates),
 *   2. reads the WiFi link state (iw link / info / survey / station dump, /proc/net/wireless),
 *   3. runs the Ookla speedtest bound to the same interface (unless disabled),
 *   4. appends one row, rewrites the .xlsx snapshot and publishes the row as JSON over MQTT.
 *
 * Usage: wifi_speedtest [-b broker] [-p port] [-i interval_s] [-w scan_window_s]
 *                       [-I interface] [-s ookla_server_id] [-o output.xlsx]
 * Extra MQTT commands (topic wifispeed/control): speedtest:on | speedtest:off | speedtest_now
 */
#define _GNU_SOURCE
#include "common.h"

#include <ctype.h>
#include <getopt.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static const char *const HEADERS[] = {
    "Timestamp", "Interface", "Router IP", "Scan(s)", "Work Mode", "SSID", "BSSID", "Channel",
    "Frequency(GHz)", "Band", "Bandwidth(MHz)", "RSSI(dBm)", "Noise Floor(dBm)", "SNR(dB)",
    "Link Quality(%)", "TX Bitrate(Mbps)", "TX MCS", "TX Bandwidth", "RX Bitrate(Mbps)", "RX MCS",
    "RX Bandwidth", "Expected Throughput(Mbps)", "RX Throughput(Mbps)", "TX Throughput(Mbps)",
    "RX pkt/s", "TX pkt/s", "RX Bytes Total", "TX Bytes Total", "RX Errors", "RX Dropped",
    "TX Errors", "TX Dropped", "Speedtest Server", "Ping Latency(ms)", "Jitter(ms)",
    "Download(Mbps)", "Upload(Mbps)", "Packet Loss(%)", "Result URL"
};
#define NCOLS ((int)(sizeof HEADERS / sizeof HEADERS[0]))

typedef struct {
    int    connected;
    char   mode[16], ssid[64], bssid[32];
    int    has_freq;       double freq_mhz;
    int    channel;        int width_mhz;               /* 0 = unknown */
    int    has_rssi;       double rssi;
    int    has_noise;      double noise;
    int    has_lq;         double lq;
    int    has_tx;         double tx_rate;  int tx_mcs; char tx_bw[16];
    int    has_rx;         double rx_rate;  int rx_mcs; char rx_bw[16];
    int    has_expected;   double expected;
} wifi_info_t;

typedef struct {
    control_t  ctl;
    table_t    table;
    char       iface[32], router[64], out_path[512];
    int        window, server_id;
    atomic_int st_enabled, st_force;
} app_t;

/* ------------------------------------------------------------ iw / proc parsing */

/* "866.7 MBit/s VHT-MCS 9 80MHz short GI VHT-NSS 2" -> rate, MCS index, "80MHz" */
static void parse_bitrate(const char *s, int *has, double *rate, int *mcs, char *bw, size_t bwn)
{
    char *end;
    double r = strtod(s, &end);
    *has = (end != s);
    if (*has) *rate = r;
    const char *m = strstr(s, "MCS ");
    *mcs = m ? atoi(m + 4) : -1;
    bw[0] = '\0';
    const char *h = strstr(s, "MHz");
    if (h) {
        const char *b = h;
        while (b > s && isdigit((unsigned char)b[-1])) b--;
        size_t l = (size_t)(h - b) + 3;
        if (l < bwn) {
            memcpy(bw, b, l);
            bw[l] = '\0';
        }
    }
}

static const char *after(const char *line, const char *key)
{
    const char *p = strstr(line, key);
    return p ? p + strlen(key) : NULL;
}

static void wifi_collect(const char *iface, wifi_info_t *w)
{
    char cmd[160], out[8192], *save, *line;
    const char *v;

    memset(w, 0, sizeof *w);
    w->tx_mcs = w->rx_mcs = -1;
    snprintf(w->mode, sizeof w->mode, "-");

    /* iw dev <if> link */
    snprintf(cmd, sizeof cmd, "iw dev %s link 2>/dev/null", iface);
    run_capture(cmd, out, sizeof out);
    for (line = strtok_r(out, "\n", &save); line; line = strtok_r(NULL, "\n", &save)) {
        if ((v = after(line, "Connected to "))) {
            w->connected = 1;
            sscanf(v, "%31s", w->bssid);
        } else if ((v = after(line, "SSID: "))) {
            snprintf(w->ssid, sizeof w->ssid, "%s", v);
        } else if ((v = after(line, "freq: "))) {
            w->freq_mhz = atof(v);
            w->has_freq = w->freq_mhz > 0;
        } else if ((v = after(line, "signal: "))) {
            w->rssi = atof(v);
            w->has_rssi = 1;
        } else if ((v = after(line, "tx bitrate: "))) {
            parse_bitrate(v, &w->has_tx, &w->tx_rate, &w->tx_mcs, w->tx_bw, sizeof w->tx_bw);
        } else if ((v = after(line, "rx bitrate: "))) {
            parse_bitrate(v, &w->has_rx, &w->rx_rate, &w->rx_mcs, w->rx_bw, sizeof w->rx_bw);
        }
    }

    /* iw dev <if> info -> mode, channel, channel width */
    snprintf(cmd, sizeof cmd, "iw dev %s info 2>/dev/null", iface);
    run_capture(cmd, out, sizeof out);
    for (line = strtok_r(out, "\n", &save); line; line = strtok_r(NULL, "\n", &save)) {
        if ((v = after(line, "type "))) {
            char t[16];
            if (sscanf(v, "%15s", t) == 1) {
                t[0] = (char)toupper((unsigned char)t[0]);
                snprintf(w->mode, sizeof w->mode, "%s", t);
            }
        } else if ((v = after(line, "channel "))) {
            double f;
            int ch = 0, wd = 0;
            int n = sscanf(v, "%d (%lf MHz), width: %d", &ch, &f, &wd);
            if (n >= 1) w->channel = ch;
            if (n >= 2 && !w->has_freq) { w->freq_mhz = f; w->has_freq = 1; }
            if (n >= 3) w->width_mhz = wd;
        }
    }

    /* iw dev <if> survey dump -> noise floor of the channel in use */
    snprintf(cmd, sizeof cmd, "iw dev %s survey dump 2>/dev/null", iface);
    run_capture(cmd, out, sizeof out);
    int in_use = 0;
    for (line = strtok_r(out, "\n", &save); line; line = strtok_r(NULL, "\n", &save)) {
        if (strstr(line, "frequency:")) in_use = strstr(line, "[in use]") != NULL;
        else if (in_use && (v = after(line, "noise:"))) {
            w->noise = atof(v);
            w->has_noise = 1;
            break;
        }
    }

    /* iw dev <if> station dump -> expected throughput (driver estimate) */
    snprintf(cmd, sizeof cmd, "iw dev %s station dump 2>/dev/null", iface);
    run_capture(cmd, out, sizeof out);
    for (line = strtok_r(out, "\n", &save); line; line = strtok_r(NULL, "\n", &save)) {
        if ((v = after(line, "expected throughput:"))) {
            w->expected = atof(v);
            w->has_expected = w->expected > 0;
            break;
        }
    }

    /* /proc/net/wireless -> link quality (and RSSI / noise fallbacks) */
    FILE *f = fopen("/proc/net/wireless", "r");
    if (f) {
        char l[256], key[48];
        snprintf(key, sizeof key, "%s:", iface);
        while (fgets(l, sizeof l, f)) {
            char *t = str_trim(l);
            if (strncmp(t, key, strlen(key)) != 0) continue;
            char status[64];
            double link, level, noise;
            if (sscanf(t + strlen(key), " %63s %lf %lf %lf", status, &link, &level, &noise) == 4) {
                w->lq = link / 70.0 * 100.0;
                if (w->lq > 100) w->lq = 100;
                w->has_lq = link > 0;
                if (!w->has_rssi && level < 0 && level > -200) { w->rssi = level; w->has_rssi = 1; }
                if (!w->has_noise && noise < 0 && noise > -200) { w->noise = noise; w->has_noise = 1; }
            }
            break;
        }
        fclose(f);
    }
}

static const char *band_of(double mhz)
{
    if (mhz < 3000) return "2.4GHz";
    if (mhz < 5925) return "5GHz";
    return "6GHz";
}

/* ---------------------------------------------------------------------- scan */

#define S(v)      cell_set_s(&row[i++], (v))
#define N(v)      cell_set_n(&row[i++], (v))
#define NV(ok, v) do { if (ok) cell_set_n(&row[i], (v)); i++; } while (0)
#define SV(ok, v) do { if (ok) cell_set_s(&row[i], (v)); i++; } while (0)

static void scan(void *u)
{
    app_t *a = u;
    char ts[32];
    now_str(ts, sizeof ts);
    printf("\n===== WiFi/Speedtest scan luc %s =====\n", ts);

    counters_t c0, c1;
    double secs = sample_counters(&a->ctl, a->iface, a->window, &c0, &c1);
    if (secs <= 0) memset(&c1, 0, sizeof c1);

    wifi_info_t w;
    wifi_collect(a->iface, &w);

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
    double snr = w.rssi - w.noise;
    int has_snr = w.has_rssi && w.has_noise;
    char freq_ghz_txt[16] = "";
    if (w.has_freq) snprintf(freq_ghz_txt, sizeof freq_ghz_txt, "%.3f", w.freq_mhz / 1000.0);

    cell_t *row = table_add_row(&a->table);
    if (row) {
        int i = 0;
        S(ts); S(a->iface); S(a->router); N((double)(int)(secs + 0.5));
        S(w.mode); SV(w.connected, w.ssid); SV(w.connected, w.bssid);
        NV(w.channel > 0, w.channel);
        NV(w.has_freq, atof(freq_ghz_txt));
        SV(w.has_freq, band_of(w.freq_mhz));
        NV(w.width_mhz > 0, w.width_mhz);
        NV(w.has_rssi, w.rssi); NV(w.has_noise, w.noise); NV(has_snr, snr); NV(w.has_lq, w.lq);
        NV(w.has_tx, w.tx_rate); NV(w.tx_mcs >= 0, w.tx_mcs); SV(w.tx_bw[0], w.tx_bw);
        NV(w.has_rx, w.rx_rate); NV(w.rx_mcs >= 0, w.rx_mcs); SV(w.rx_bw[0], w.rx_bw);
        NV(w.has_expected, w.expected);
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

    printf(" Interface: %-10s  Router IP: %-15s  Mode: %s\n", a->iface, a->router, w.mode);
    printf(" SSID: %-25s BSSID: %-20s Ch: %-3d (%s, %.2f GHz)\n", w.ssid, w.bssid, w.channel,
           w.has_freq ? band_of(w.freq_mhz) : "-", w.has_freq ? w.freq_mhz / 1000.0 : 0.0);
    printf(" RSSI: %.0f dBm  Noise: %.0f dBm  SNR: %.0f dB  LinkQuality: %.0f%%\n",
           w.has_rssi ? w.rssi : 0.0, w.has_noise ? w.noise : 0.0, has_snr ? snr : 0.0,
           w.has_lq ? w.lq : 0.0);
    printf(" TX: %.1f Mbps (MCS%d, %s)   RX: %.1f Mbps (MCS%d, %s)\n", w.has_tx ? w.tx_rate : 0.0,
           w.tx_mcs, w.tx_bw[0] ? w.tx_bw : "-", w.has_rx ? w.rx_rate : 0.0, w.rx_mcs,
           w.rx_bw[0] ? w.rx_bw : "-");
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
    jb_str(&j, "ssid", w.ssid);
    jb_str(&j, "bssid", w.bssid);
    jb_num(&j, "channel", w.channel > 0, w.channel, 0);
    jb_num(&j, "frequency_ghz", w.has_freq, w.freq_mhz / 1000.0, 2);
    jb_str(&j, "band", w.has_freq ? band_of(w.freq_mhz) : "");
    jb_num(&j, "rssi_dbm", w.has_rssi, w.rssi, 0);
    jb_num(&j, "noise_floor_dbm", w.has_noise, w.noise, 0);
    jb_num(&j, "snr_db", has_snr, snr, 0);
    jb_num(&j, "link_quality_pct", w.has_lq, w.lq, 0);
    jb_num(&j, "tx_bitrate_mbps", w.has_tx, w.tx_rate, 1);
    jb_num(&j, "rx_bitrate_mbps", w.has_rx, w.rx_rate, 1);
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

    if (table_write_xlsx(&a->table, a->out_path, "WifiSpeedtest", HEADERS) != 0)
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
    snprintf(app.out_path, sizeof app.out_path, "wifi_speedtest.xlsx");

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

    if (!app.iface[0] && detect_wifi_iface(app.iface, sizeof app.iface) != 0) {
        fprintf(stderr, "Khong tim thay interface WiFi. Dung -I de chi dinh thu cong.\n");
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
    if (control_mqtt_start(&app.ctl, broker, port, "wifispeed", extra_cmd, &app) != 0)
        fprintf(stderr, "Khong ket noi duoc MQTT broker %s:%d\n", broker, port);
    printf("Bat dau scan moi %d giay. Nhan Ctrl+C de thoat.\n", interval);

    control_loop(&app.ctl, scan, &app);

    puts("\nDang thoat chuong trinh...");
    control_stop(&app.ctl);
    table_free(&app.table);
    printf("Da thoat. Ket qua trong file: %s\n", app.out_path);
    return 0;
}
