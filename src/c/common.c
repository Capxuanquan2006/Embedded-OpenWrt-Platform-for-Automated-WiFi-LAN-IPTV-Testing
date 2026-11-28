#define _GNU_SOURCE
#include "common.h"

#include <ctype.h>
#include <dirent.h>
#include <errno.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#include <mosquitto.h>
#include <xlsxwriter.h>

/* =================================================================== strings / time */

void now_str(char *buf, size_t n)
{
    time_t t = time(NULL);
    struct tm tm;
    localtime_r(&t, &tm);
    strftime(buf, n, "%Y-%m-%d %H:%M:%S", &tm);
}

char *str_trim(char *s)
{
    while (*s && isspace((unsigned char)*s)) s++;
    size_t n = strlen(s);
    while (n > 0 && isspace((unsigned char)s[n - 1])) s[--n] = '\0';
    return s;
}

int valid_token(const char *s)
{
    if (!s || !*s || s[0] == '.') return 0;
    for (; *s; s++) {
        if (!(isalnum((unsigned char)*s) || *s == '.' || *s == '_' || *s == '-' || *s == ':'))
            return 0;
    }
    return 1;
}

void json_escape(const char *in, char *out, size_t n)
{
    size_t o = 0;
    for (; *in && o + 7 < n; in++) {
        unsigned char ch = (unsigned char)*in;
        if (ch == '"' || ch == '\\') {
            out[o++] = '\\';
            out[o++] = (char)ch;
        } else if (ch < 0x20) {
            o += (size_t)snprintf(out + o, n - o, "\\u%04x", ch);
        } else {
            out[o++] = (char)ch;
        }
    }
    if (n) out[o < n ? o : n - 1] = '\0';
}

/* ============================================================ shell / sysfs / net */

int run_capture(const char *cmd, char *out, size_t cap)
{
    if (cap) out[0] = '\0';
    FILE *f = popen(cmd, "r");
    if (!f) return -1;
    size_t n = 0;
    char line[512];
    while (fgets(line, sizeof line, f)) {
        size_t l = strlen(line);
        if (n + l < cap) {
            memcpy(out + n, line, l + 1);
            n += l;
        }
    }
    int st = pclose(f);
    return WIFEXITED(st) ? WEXITSTATUS(st) : -1;
}

int read_text_file(const char *path, char *out, size_t cap)
{
    FILE *f = fopen(path, "r");
    if (!f) return -1;
    if (!fgets(out, (int)cap, f)) {
        fclose(f);
        return -1;
    }
    fclose(f);
    char *t = str_trim(out);
    if (t != out) memmove(out, t, strlen(t) + 1);
    return 0;
}

int read_u64_file(const char *path, uint64_t *v)
{
    char buf[64];
    if (read_text_file(path, buf, sizeof buf) != 0) return -1;
    char *end;
    errno = 0;
    unsigned long long x = strtoull(buf, &end, 10);
    if (end == buf || errno) return -1;
    *v = x;
    return 0;
}

int iface_exists(const char *iface)
{
    char p[128];
    if (!valid_token(iface)) return 0;
    snprintf(p, sizeof p, "/sys/class/net/%s", iface);
    return access(p, F_OK) == 0;
}

int iface_is_wireless(const char *iface)
{
    char p[128];
    if (!valid_token(iface)) return 0;
    snprintf(p, sizeof p, "/sys/class/net/%s/wireless", iface);
    return access(p, F_OK) == 0;
}

void iface_operstate(const char *iface, char *out, size_t n)
{
    char p[128];
    snprintf(p, sizeof p, "/sys/class/net/%s/operstate", iface);
    if (read_text_file(p, out, n) != 0) snprintf(out, n, "unknown");
}

/* Picks the first interface accepted by `want`; interfaces that are "up" win over the rest. */
static int pick_iface(int (*want)(const char *), char *out, size_t n)
{
    DIR *d = opendir("/sys/class/net");
    if (!d) return -1;
    char fallback[64] = "";
    int found = -1;
    struct dirent *e;
    while ((e = readdir(d)) != NULL) {
        if (e->d_name[0] == '.' || strcmp(e->d_name, "lo") == 0) continue;
        if (!want(e->d_name)) continue;
        char st[32];
        iface_operstate(e->d_name, st, sizeof st);
        if (strcmp(st, "up") == 0) {
            snprintf(out, n, "%s", e->d_name);
            found = 0;
            break;
        }
        if (!fallback[0]) { strncpy(fallback, e->d_name, sizeof fallback - 1); fallback[sizeof fallback - 1] = 0; }
    }
    closedir(d);
    if (found != 0 && fallback[0]) {
        snprintf(out, n, "%s", fallback);
        found = 0;
    }
    return found;
}

static int want_wired(const char *name)
{
    char p[160];
    if (iface_is_wireless(name)) return 0;
    snprintf(p, sizeof p, "/sys/class/net/%s/device", name);   /* only physical NICs have it */
    return access(p, F_OK) == 0;
}

static int want_wifi(const char *name) { return iface_is_wireless(name); }

int detect_wired_iface(char *out, size_t n) { return pick_iface(want_wired, out, n); }
int detect_wifi_iface(char *out, size_t n)  { return pick_iface(want_wifi, out, n); }

int detect_gateway(const char *iface, char *out, size_t n)
{
    char buf[2048];
    run_capture("ip route show default 2>/dev/null", buf, sizeof buf);
    char *save = NULL;
    for (char *line = strtok_r(buf, "\n", &save); line; line = strtok_r(NULL, "\n", &save)) {
        char via[64] = "", dev[64] = "";
        char *s2 = NULL, *copy = strdup(line);
        if (!copy) continue;
        for (char *tok = strtok_r(copy, " \t", &s2); tok; tok = strtok_r(NULL, " \t", &s2)) {
            if (strcmp(tok, "via") == 0) {
                char *v = strtok_r(NULL, " \t", &s2);
                if (v) snprintf(via, sizeof via, "%s", v);
            } else if (strcmp(tok, "dev") == 0) {
                char *v = strtok_r(NULL, " \t", &s2);
                if (v) snprintf(dev, sizeof dev, "%s", v);
            }
        }
        free(copy);
        if (via[0] && (!iface || strcmp(dev, iface) == 0)) {
            snprintf(out, n, "%s", via);
            return 0;
        }
    }
    return -1;
}

int read_counters(const char *iface, counters_t *c)
{
    static const char *names[8] = { "rx_bytes", "tx_bytes", "rx_packets", "tx_packets",
                                    "rx_errors", "tx_errors", "rx_dropped", "tx_dropped" };
    uint64_t *dst[8] = { &c->rx_bytes, &c->tx_bytes, &c->rx_packets, &c->tx_packets,
                         &c->rx_errors, &c->tx_errors, &c->rx_dropped, &c->tx_dropped };
    memset(c, 0, sizeof *c);
    if (!valid_token(iface)) return -1;
    for (int i = 0; i < 8; i++) {
        char p[192];
        snprintf(p, sizeof p, "/sys/class/net/%s/statistics/%s", iface, names[i]);
        if (read_u64_file(p, dst[i]) != 0) return -1;
    }
    return 0;
}

static double mono_now(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec + (double)ts.tv_nsec / 1e9;
}

double sample_counters(struct control *c, const char *iface, int window,
                       counters_t *before, counters_t *after)
{
    if (read_counters(iface, before) != 0) return 0.0;
    double t0 = mono_now();
    control_sleep(c, window);
    if (read_counters(iface, after) != 0) return 0.0;
    double dt = mono_now() - t0;
    return dt > 0 ? dt : 0.0;
}

double rate_mbps(uint64_t before, uint64_t after, double secs)
{
    if (secs <= 0 || after < before) return 0.0;
    return (double)(after - before) * 8.0 / secs / 1e6;
}

double rate_pps(uint64_t before, uint64_t after, double secs)
{
    if (secs <= 0 || after < before) return 0.0;
    return (double)(after - before) / secs;
}

/* ======================================================================== ping */

int ping_host(const char *iface, const char *host, int count, int timeout, ping_res_t *r)
{
    memset(r, 0, sizeof *r);
    r->tx = count;
    r->loss = 100.0;
    if (!valid_token(host) || (iface && *iface && !valid_token(iface))) return -1;

    char cmd[512], out[8192];
    if (iface && *iface)
        snprintf(cmd, sizeof cmd, "ping -I %s -c %d -W %d %s 2>&1", iface, count, timeout, host);
    else
        snprintf(cmd, sizeof cmd, "ping -c %d -W %d %s 2>&1", count, timeout, host);
    run_capture(cmd, out, sizeof out);

    char *p = strstr(out, "packets transmitted");
    if (p) {
        char *ls = p;
        while (ls > out && ls[-1] != '\n') ls--;
        int tx, rx;
        if (sscanf(ls, "%d packets transmitted, %d", &tx, &rx) == 2) {
            r->tx = tx;
            r->rx = rx;
        }
    }
    if (r->tx > 0) {
        if (r->rx > r->tx) r->rx = r->tx;
        r->loss = 100.0 * (r->tx - r->rx) / r->tx;
    }

    /* iputils: "rtt min/avg/max/mdev = a/b/c/d ms"; BusyBox: "round-trip min/avg/max = a/b/c ms" */
    p = strstr(out, "min/avg/max");
    if (p && (p = strchr(p, '=')) != NULL) {
        double a, b, c, d = 0;
        int n = sscanf(p + 1, " %lf/%lf/%lf/%lf", &a, &b, &c, &d);
        if (n >= 3 && r->rx > 0) {
            r->has_rtt = 1;
            r->rtt_min = a;
            r->rtt_avg = b;
            r->rtt_max = c;
            r->rtt_mdev = (n == 4) ? d : 0.0;
        }
    }
    return 0;
}

/* ================================================================== Ookla CLI */

static int grab_double(const char *line, const char *key, double *v)
{
    const char *p = strstr(line, key);
    if (!p) return 0;
    p += strlen(key);
    char *end;
    double d = strtod(p, &end);
    if (end == p) return 0;
    *v = d;
    return 1;
}

static void grab_text(const char *line, const char *key, char *dst, size_t n)
{
    const char *p = strstr(line, key);
    if (!p) return;
    snprintf(dst, n, "%s", p + strlen(key));
    char *t = str_trim(dst);
    if (t != dst) memmove(dst, t, strlen(t) + 1);
}

int ookla_run(const char *iface, int server_id, ookla_t *r)
{
    memset(r, 0, sizeof *r);
    char cmd[256], out[16384];
    int off = snprintf(cmd, sizeof cmd, "speedtest --accept-license --accept-gdpr --progress=no");
    if (iface && *iface && valid_token(iface))
        off += snprintf(cmd + off, sizeof cmd - (size_t)off, " -I %s", iface);   /* bind to the tested NIC */
    if (server_id > 0)
        off += snprintf(cmd + off, sizeof cmd - (size_t)off, " -s %d", server_id);
    snprintf(cmd + off, sizeof cmd - (size_t)off, " 2>&1");

    int rc = run_capture(cmd, out, sizeof out);
    if (rc == 127) {
        fprintf(stderr, "[Speedtest] Khong chay duoc lenh 'speedtest'. "
                        "Kiem tra da cai Ookla Speedtest CLI chua.\n");
        return -1;
    }

    char *save = NULL;
    for (char *line = strtok_r(out, "\n", &save); line; line = strtok_r(NULL, "\n", &save)) {
        if (!r->server[0] && strstr(line, "Server:")) grab_text(line, "Server:", r->server, sizeof r->server);
        if (!r->has_latency && strstr(line, "Latency:")) {
            r->has_latency = grab_double(line, "Latency:", &r->latency);
            r->has_jitter = grab_double(line, "jitter:", &r->jitter);
        }
        if (!r->has_down && strstr(line, "Download:")) r->has_down = grab_double(line, "Download:", &r->down);
        if (!r->has_up && strstr(line, "Upload:")) r->has_up = grab_double(line, "Upload:", &r->up);
        if (!r->has_loss && strstr(line, "Packet Loss:")) r->has_loss = grab_double(line, "Packet Loss:", &r->loss);
        if (strstr(line, "Result URL:")) grab_text(line, "Result URL:", r->url, sizeof r->url);
    }
    r->ran = r->has_down || r->has_up;
    return r->ran ? 0 : -1;
}

/* ==================================================================== table */

void table_init(table_t *t, int ncols)
{
    t->ncols = ncols;
    t->nrows = 0;
    t->cap = 0;
    t->cells = NULL;
}

cell_t *table_add_row(table_t *t)
{
    if (t->nrows == t->cap) {
        int ncap = t->cap ? t->cap * 2 : 64;
        cell_t *nc = realloc(t->cells, (size_t)ncap * (size_t)t->ncols * sizeof(cell_t));
        if (!nc) return NULL;
        t->cells = nc;
        t->cap = ncap;
    }
    cell_t *row = t->cells + (size_t)t->nrows * (size_t)t->ncols;
    memset(row, 0, (size_t)t->ncols * sizeof(cell_t));
    t->nrows++;
    return row;
}

void table_free(table_t *t)
{
    free(t->cells);
    t->cells = NULL;
    t->nrows = t->cap = 0;
}

void cell_set_s(cell_t *c, const char *s)
{
    c->kind = 's';
    snprintf(c->str, sizeof c->str, "%s", s ? s : "");
}

void cell_set_n(cell_t *c, double v)
{
    c->kind = 'n';
    c->num = v;
}

int table_write_xlsx(const table_t *t, const char *path, const char *sheet,
                     const char *const *headers)
{
    char tmp[1100];
    snprintf(tmp, sizeof tmp, "%s.tmp", path);

    lxw_workbook *wb = workbook_new(tmp);
    if (!wb) return -1;
    lxw_worksheet *ws = workbook_add_worksheet(wb, sheet);

    lxw_format *fh = workbook_add_format(wb);
    format_set_bold(fh);
    format_set_font_color(fh, 0xFFFFFF);
    format_set_bg_color(fh, 0x4472C4);
    format_set_border(fh, LXW_BORDER_THIN);
    lxw_format *fgood = workbook_add_format(wb);
    format_set_font_color(fgood, 0x00803C);
    lxw_format *fbad = workbook_add_format(wb);
    format_set_font_color(fbad, 0xC00000);
    format_set_bold(fbad);

    worksheet_set_column(ws, 0, 0, 20, NULL);
    if (t->ncols > 1) worksheet_set_column(ws, 1, (lxw_col_t)(t->ncols - 1), 16, NULL);

    for (int c = 0; c < t->ncols; c++)
        worksheet_write_string(ws, 0, (lxw_col_t)c, headers[c], fh);

    for (int r = 0; r < t->nrows; r++) {
        const cell_t *row = t->cells + (size_t)r * (size_t)t->ncols;
        for (int c = 0; c < t->ncols; c++) {
            const cell_t *x = &row[c];
            lxw_row_t rr = (lxw_row_t)(r + 1);
            lxw_col_t cc = (lxw_col_t)c;
            if (x->kind == 'n') {
                worksheet_write_number(ws, rr, cc, x->num, NULL);
            } else if (x->kind == 's') {
                lxw_format *f = NULL;
                if (!strcmp(x->str, "OK") || !strcmp(x->str, "UP")) f = fgood;
                else if (!strcmp(x->str, "MAT KET NOI") || !strcmp(x->str, "DOWN")) f = fbad;
                worksheet_write_string(ws, rr, cc, x->str, f);
            }
        }
    }

    if (workbook_close(wb) != LXW_NO_ERROR) {
        remove(tmp);
        return -1;
    }
    if (rename(tmp, path) != 0) {
        remove(tmp);
        return -1;
    }
    return 0;
}

/* ============================================================== JSON writer */

static void jb_put(jb_t *j, const char *s)
{
    size_t l = strlen(s);
    if (j->len + l + 1 >= sizeof j->buf) return;
    memcpy(j->buf + j->len, s, l + 1);
    j->len += l;
}

static void jb_key(jb_t *j, const char *k)
{
    if (!j->first) jb_put(j, ",");
    j->first = 0;
    jb_put(j, "\"");
    jb_put(j, k);
    jb_put(j, "\":");
}

void jb_begin(jb_t *j)
{
    j->len = 0;
    j->buf[0] = '\0';
    j->first = 1;
    jb_put(j, "{");
}

void jb_str(jb_t *j, const char *key, const char *val)
{
    char esc[1024];
    json_escape(val ? val : "", esc, sizeof esc);
    jb_key(j, key);
    jb_put(j, "\"");
    jb_put(j, esc);
    jb_put(j, "\"");
}

void jb_num(jb_t *j, const char *key, int valid, double v, int decimals)
{
    char t[64];
    jb_key(j, key);
    if (!valid) {
        jb_put(j, "null");
        return;
    }
    snprintf(t, sizeof t, "%.*f", decimals, v);
    jb_put(j, t);
}

void jb_int(jb_t *j, const char *key, long long v)
{
    char t[32];
    jb_key(j, key);
    snprintf(t, sizeof t, "%lld", v);
    jb_put(j, t);
}

void jb_bool(jb_t *j, const char *key, int v)
{
    jb_key(j, key);
    jb_put(j, v ? "true" : "false");
}

void jb_obj(jb_t *j, const char *key)
{
    jb_key(j, key);
    jb_put(j, "{");
    j->first = 1;
}

void jb_obj_end(jb_t *j)
{
    jb_put(j, "}");
    j->first = 0;
}

void jb_end(jb_t *j) { jb_put(j, "}"); }

/* ===================================================== scheduler + MQTT control */

static control_t *g_ctl;

static void on_signal(int sig)
{
    (void)sig;
    if (g_ctl) atomic_store(&g_ctl->keep_alive, 0);
}

void control_install_signals(control_t *c)
{
    g_ctl = c;
    struct sigaction sa;
    memset(&sa, 0, sizeof sa);
    sa.sa_handler = on_signal;          /* no SA_RESTART: interrupts sleep() */
    sigemptyset(&sa.sa_mask);
    sigaction(SIGINT, &sa, NULL);
    sigaction(SIGTERM, &sa, NULL);
}

void control_init(control_t *c, int interval_sec)
{
    memset(c, 0, sizeof *c);
    atomic_init(&c->keep_alive, 1);
    atomic_init(&c->running, 1);
    atomic_init(&c->scan_now, 0);
    atomic_init(&c->interval_sec, interval_sec > 0 ? interval_sec : 60);
}

static void handle_command(control_t *c, const char *cmd)
{
    if (!strcmp(cmd, "start")) {
        atomic_store(&c->running, 1);
        atomic_store(&c->scan_now, 1);
    } else if (!strcmp(cmd, "stop")) {
        atomic_store(&c->running, 0);
    } else if (!strcmp(cmd, "scan_now")) {
        atomic_store(&c->scan_now, 1);
    } else if (!strcmp(cmd, "exit")) {
        atomic_store(&c->keep_alive, 0);
    } else if (!strncmp(cmd, "interval:", 9)) {
        int v = atoi(cmd + 9);
        if (v > 0) {
            atomic_store(&c->interval_sec, v);
            printf("[MQTT] Da doi chu ky scan sang %d giay\n", v);
        }
    } else if (!c->extra || !c->extra(c, cmd, c->extra_user)) {
        printf("[MQTT] Lenh khong hop le: %s\n", cmd);
    }
}

static void on_connect(struct mosquitto *m, void *ud, int rc)
{
    control_t *c = ud;
    if (rc == 0) mosquitto_subscribe(m, NULL, c->control_topic, 0);
}

static void on_message(struct mosquitto *m, void *ud, const struct mosquitto_message *msg)
{
    (void)m;
    control_t *c = ud;
    char cmd[128];
    size_t n = (size_t)msg->payloadlen < sizeof cmd - 1 ? (size_t)msg->payloadlen : sizeof cmd - 1;
    memcpy(cmd, msg->payload, n);
    cmd[n] = '\0';
    char *t = str_trim(cmd);
    printf("[MQTT] Nhan lenh dieu khien: %s\n", t);
    handle_command(c, t);
}

int control_mqtt_start(control_t *c, const char *host, int port, const char *prefix,
                       control_extra_fn extra, void *extra_user)
{
    snprintf(c->status_topic, sizeof c->status_topic, "%s/status", prefix);
    snprintf(c->control_topic, sizeof c->control_topic, "%s/control", prefix);
    c->extra = extra;
    c->extra_user = extra_user;

    mosquitto_lib_init();
    c->mosq = mosquitto_new(NULL, true, c);
    if (!c->mosq) {
        fprintf(stderr, "Khong tao duoc MQTT client\n");
        mosquitto_lib_cleanup();
        return -1;
    }
    mosquitto_connect_callback_set(c->mosq, on_connect);
    mosquitto_message_callback_set(c->mosq, on_message);
    if (mosquitto_connect(c->mosq, host, port, 30) != MOSQ_ERR_SUCCESS) {
        fprintf(stderr, "Khong ket noi duoc MQTT broker %s:%d "
                        "(chuong trinh van chay ping/xlsx, chi khong dieu khien duoc qua MQTT)\n",
                host, port);
        mosquitto_destroy(c->mosq);
        c->mosq = NULL;
        mosquitto_lib_cleanup();
        return -1;
    }
    mosquitto_loop_start(c->mosq);
    printf("Da ket noi MQTT broker %s:%d. Dieu khien qua topic '%s'\n", host, port, c->control_topic);
    return 0;
}

void control_publish(control_t *c, const char *json)
{
    if (c->mosq)
        mosquitto_publish(c->mosq, NULL, c->status_topic, (int)strlen(json), json, 0, false);
}

void control_stop(control_t *c)
{
    if (!c->mosq) return;
    mosquitto_disconnect(c->mosq);
    mosquitto_loop_stop(c->mosq, false);
    mosquitto_destroy(c->mosq);
    c->mosq = NULL;
    mosquitto_lib_cleanup();
}

void control_sleep(control_t *c, int seconds)
{
    for (int i = 0; i < seconds && atomic_load(&c->keep_alive); i++) sleep(1);
}

void control_loop(control_t *c, void (*scan)(void *), void *user)
{
    time_t last = 0;
    atomic_store(&c->scan_now, 1);                 /* first scan right away */
    while (atomic_load(&c->keep_alive)) {
        time_t now = time(NULL);
        int due = atomic_load(&c->running) && (now - last >= atomic_load(&c->interval_sec));
        if (atomic_exchange(&c->scan_now, 0) || due) {
            scan(user);
            last = time(NULL);
            continue;
        }
        sleep(1);
    }
}
