/*
 * common.h - helpers shared by the four host-side collectors
 * (wifi_ping_test, lan_ping_test, wifi_speedtest, lan_speedtest).
 *
 * Each collector:
 *   - samples network metrics on a fixed interval,
 *   - rewrites a complete .xlsx snapshot after every scan (atomically),
 *   - optionally listens for control commands on an MQTT topic and
 *     publishes every result as JSON on a status topic.
 */
#ifndef LANTEST_COMMON_H
#define LANTEST_COMMON_H

#include <stddef.h>
#include <stdint.h>
#include <stdatomic.h>

struct mosquitto;

/* ------------------------------------------------------------ strings / time */
void  now_str(char *buf, size_t n);          /* "YYYY-MM-DD HH:MM:SS" (local time) */
char *str_trim(char *s);                     /* trims in place, returns s          */
int   valid_token(const char *s);            /* only [A-Za-z0-9._:-], no leading '.'
                                                -> safe to put in a shell command  */
void  json_escape(const char *in, char *out, size_t n);

/* ---------------------------------------------------------- shell / sysfs / net */
int   run_capture(const char *cmd, char *out, size_t cap);   /* stdout+stderr, exit code or -1 */
int   read_text_file(const char *path, char *out, size_t cap);
int   read_u64_file(const char *path, uint64_t *v);
int   iface_exists(const char *iface);
int   iface_is_wireless(const char *iface);
void  iface_operstate(const char *iface, char *out, size_t n);   /* "up", "down", ... */
int   detect_wired_iface(char *out, size_t n);               /* 0 = found */
int   detect_wifi_iface(char *out, size_t n);                /* 0 = found */
int   detect_gateway(const char *iface, char *out, size_t n);/* iface may be NULL; 0 = found */

typedef struct {
    uint64_t rx_bytes, tx_bytes, rx_packets, tx_packets;
    uint64_t rx_errors, tx_errors, rx_dropped, tx_dropped;
} counters_t;
int   read_counters(const char *iface, counters_t *c);       /* /sys/class/net/<if>/statistics */
/* Reads the counters, waits `window` seconds (abortable), reads them again.
 * Returns the real elapsed time in seconds, or 0 when the counters could not be read. */
struct control;
double sample_counters(struct control *c, const char *iface, int window,
                       counters_t *before, counters_t *after);
/* Rates over `secs` seconds; counter resets give 0 instead of a huge number. */
double rate_mbps(uint64_t before, uint64_t after, double secs);
double rate_pps(uint64_t before, uint64_t after, double secs);

/* ------------------------------------------------------------------- ping */
typedef struct {
    int    tx, rx;
    double loss;                     /* percent */
    int    has_rtt;
    double rtt_min, rtt_avg, rtt_max, rtt_mdev;
} ping_res_t;
/* Runs "ping [-I iface] -c count -W timeout host" and parses the summary. 0 = ran. */
int   ping_host(const char *iface, const char *host, int count, int timeout, ping_res_t *r);

/* ------------------------------------------------------------ Ookla speedtest */
typedef struct {
    int    ran;
    char   server[160];
    double latency, jitter, down, up, loss;
    int    has_latency, has_jitter, has_down, has_up, has_loss;
    char   url[256];
} ookla_t;
/* Runs the official Ookla CLI (optionally bound to iface / a server id). 0 = got a result. */
int   ookla_run(const char *iface, int server_id, ookla_t *r);

/* -------------------------------------------------- result table -> .xlsx file */
typedef struct {
    char   kind;                     /* 0 = empty, 's' = string, 'n' = number */
    double num;
    char   str[160];
} cell_t;

typedef struct {
    int     ncols, nrows, cap;
    cell_t *cells;
} table_t;

void    table_init(table_t *t, int ncols);
cell_t *table_add_row(table_t *t);                  /* pointer to ncols cells; valid until next add */
void    table_free(table_t *t);
void    cell_set_s(cell_t *c, const char *s);
void    cell_set_n(cell_t *c, double v);
/* Writes <path>.tmp then renames over <path>, so readers never see a half-written file. */
int     table_write_xlsx(const table_t *t, const char *path, const char *sheet,
                         const char *const *headers);

/* --------------------------------------------------------------- tiny JSON writer */
typedef struct { char buf[3072]; size_t len; int first; } jb_t;
void jb_begin(jb_t *j);
void jb_str(jb_t *j, const char *key, const char *val);
void jb_num(jb_t *j, const char *key, int valid, double v, int decimals);   /* invalid -> null */
void jb_int(jb_t *j, const char *key, long long v);
void jb_bool(jb_t *j, const char *key, int v);
void jb_obj(jb_t *j, const char *key);              /* opens a nested object */
void jb_obj_end(jb_t *j);
void jb_end(jb_t *j);

/* --------------------------------------------- scan scheduler + MQTT control link */
typedef struct control control_t;
typedef int (*control_extra_fn)(control_t *c, const char *cmd, void *user);  /* 1 = handled */

struct control {
    atomic_int       keep_alive;     /* 0 -> leave the main loop                    */
    atomic_int       running;        /* 1 -> scan periodically                      */
    atomic_int       scan_now;       /* 1 -> scan once, right away                  */
    atomic_int       interval_sec;
    struct mosquitto *mosq;          /* NULL when no broker is reachable            */
    char             status_topic[64];
    char             control_topic[64];
    control_extra_fn extra;          /* program specific commands (optional)        */
    void            *extra_user;
};

void control_init(control_t *c, int interval_sec);
/* Connects to the broker; returns 0 on success. The program keeps working without MQTT. */
int  control_mqtt_start(control_t *c, const char *host, int port, const char *topic_prefix,
                        control_extra_fn extra, void *extra_user);
void control_publish(control_t *c, const char *json);
void control_stop(control_t *c);
void control_install_signals(control_t *c);          /* SIGINT / SIGTERM -> keep_alive = 0 */
void control_sleep(control_t *c, int seconds);       /* sleeps in 1 s steps, aborts on exit */
/* Main loop: scans immediately, then every interval_sec, until keep_alive == 0.
 * Commands: start | stop | scan_now | interval:<sec> | exit  (+ program specific ones). */
void control_loop(control_t *c, void (*scan)(void *), void *user);

#endif
