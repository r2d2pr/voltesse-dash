/*
 * Voltesse Dash - High-Speed Native C SocketCAN OBD-II Poller
 * Priority-tiered Mode 01 polling over PF_CAN (0x7DF -> 0x7E8..0x7EF)
 * with kernel-level CAN_RAW_FILTER. Outputs one JSON line per cycle (~25-30 Hz).
 *
 * Build: gcc -O2 -Wall -o native/obd_poller native/obd_poller.c
 * Usage: ./native/obd_poller [can0]
 */

#include <errno.h>
#include <linux/can.h>
#include <linux/can/raw.h>
#include <net/if.h>
#include <poll.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

static volatile sig_atomic_t g_running = 1;

static void handle_sig(int sig) {
    (void)sig;
    g_running = 0;
}

static uint64_t now_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000ULL + (uint64_t)ts.tv_nsec / 1000000ULL;
}

typedef struct {
    int connected;
    double speed_kmh;
    int rpm;
    double pedal_pct;
    double throttle_pct;
    int has_pedal;
    double load_pct;
    double coolant_c;
    double intake_c;
    double ambient_c;
    double fuel_pct;
    double voltage;
    int mil;
    int dtc_count;
    double map_kpa;
    double timing_deg;
    int run_time_s;
    double baro_kpa;
    double cat_b1_c;
    double cat_b2_c;
    double abs_load_pct;
    double ethanol_pct;
} obd_state_t;

static void apply_pid(obd_state_t *st, uint8_t pid, const uint8_t *d, int len) {
    if (len < 4) return;
    uint8_t a = d[3];
    uint8_t b = (len >= 5) ? d[4] : 0;

    switch (pid) {
        case 0x01:
            st->mil = (a & 0x80) ? 1 : 0;
            st->dtc_count = (a & 0x7F);
            break;
        case 0x04:
            st->load_pct = (a * 100.0) / 255.0;
            break;
        case 0x05:
            st->coolant_c = (double)a - 40.0;
            break;
        case 0x0B:
            st->map_kpa = (double)a;
            break;
        case 0x0C:
            if (len >= 5) st->rpm = (int)(((a << 8) | b) / 4.0);
            break;
        case 0x0D:
            st->speed_kmh = (double)a;
            break;
        case 0x0E:
            st->timing_deg = (a / 2.0) - 64.0;
            break;
        case 0x0F:
            st->intake_c = (double)a - 40.0;
            break;
        case 0x11:
            st->throttle_pct = (a * 100.0) / 255.0;
            break;
        case 0x1F:
            if (len >= 5) st->run_time_s = (a << 8) | b;
            break;
        case 0x2F:
            st->fuel_pct = (a * 100.0) / 255.0;
            break;
        case 0x33:
            st->baro_kpa = (double)a;
            break;
        case 0x3C:
            if (len >= 5) st->cat_b1_c = (((a << 8) | b) / 10.0) - 40.0;
            break;
        case 0x3D:
            if (len >= 5) st->cat_b2_c = (((a << 8) | b) / 10.0) - 40.0;
            break;
        case 0x42:
            if (len >= 5) st->voltage = ((a << 8) | b) / 1000.0;
            break;
        case 0x43:
            if (len >= 5) st->abs_load_pct = (((a << 8) | b) * 100.0) / 255.0;
            break;
        case 0x46:
            st->ambient_c = (double)a - 40.0;
            break;
        case 0x49:
            st->has_pedal = 1;
            st->pedal_pct = (a * 100.0) / 255.0;
            break;
        case 0x52:
            st->ethanol_pct = (a * 100.0) / 255.0;
            break;
        default:
            break;
    }
}

static int poll_pid(int sock, uint8_t pid, obd_state_t *st, int timeout_ms) {
    struct can_frame req;
    memset(&req, 0, sizeof(req));
    req.can_id = 0x7DF;
    req.can_dlc = 8;
    req.data[0] = 0x02;
    req.data[1] = 0x01;
    req.data[2] = pid;

    if (write(sock, &req, sizeof(req)) != sizeof(req)) {
        return 0;
    }

    uint64_t deadline = now_ms() + (uint64_t)timeout_ms;
    struct pollfd pfd = { .fd = sock, .events = POLLIN };

    while (g_running) {
        uint64_t now = now_ms();
        if (now >= deadline) break;
        int rem = (int)(deadline - now);
        int rc = poll(&pfd, 1, rem);
        if (rc <= 0) break;

        struct can_frame resp;
        ssize_t n = read(sock, &resp, sizeof(resp));
        if (n < (ssize_t)sizeof(resp)) break;

        uint32_t id = resp.can_id & CAN_SFF_MASK;
        if (id >= 0x7E8 && id <= 0x7EF && resp.can_dlc >= 4 && resp.data[1] == 0x41) {
            apply_pid(st, resp.data[2], resp.data, resp.can_dlc);
            if (resp.data[2] == pid) {
                return 1;
            }
        }
    }
    return 0;
}

int main(int argc, char **argv) {
    const char *ifname = (argc > 1 && argv[1][0] != '\0') ? argv[1] : "can0";

    signal(SIGINT, handle_sig);
    signal(SIGTERM, handle_sig);

    int sock = socket(PF_CAN, SOCK_RAW, CAN_RAW);
    if (sock < 0) {
        fprintf(stderr, "socket(PF_CAN) failed: %s\n", strerror(errno));
        return 1;
    }

    /* Kernel-level filter: only receive OBD-II responses 0x7E8..0x7EF */
    struct can_filter rfilter = {
        .can_id = 0x7E8,
        .can_mask = 0x7F8
    };
    setsockopt(sock, SOL_CAN_RAW, CAN_RAW_FILTER, &rfilter, sizeof(rfilter));

    struct ifreq ifr;
    memset(&ifr, 0, sizeof(ifr));
    snprintf(ifr.ifr_name, IFNAMSIZ, "%s", ifname);
    if (ioctl(sock, SIOCGIFINDEX, &ifr) < 0) {
        fprintf(stderr, "ioctl(SIOCGIFINDEX %s) failed: %s\n", ifname, strerror(errno));
        close(sock);
        return 1;
    }

    struct sockaddr_can addr;
    memset(&addr, 0, sizeof(addr));
    addr.can_family = AF_CAN;
    addr.can_ifindex = ifr.ifr_ifindex;

    if (bind(sock, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
        fprintf(stderr, "bind(%s) failed: %s\n", ifname, strerror(errno));
        close(sock);
        return 1;
    }

    static const uint8_t fast_pids[] = { 0x0C, 0x0D, 0x49, 0x04 };
    static const uint8_t slow_pids[] = {
        0x11, 0x05, 0x0F, 0x46, 0x2F, 0x42, 0x01,
        0x0B, 0x0E, 0x1F, 0x33, 0x3C, 0x3D, 0x43, 0x52
    };
    const size_t n_fast = sizeof(fast_pids) / sizeof(fast_pids[0]);
    const size_t n_slow = sizeof(slow_pids) / sizeof(slow_pids[0]);
    size_t slow_idx = 0;

    obd_state_t st;
    memset(&st, 0, sizeof(st));
    st.voltage = 12.6;
    st.fuel_pct = 100.0;
    st.coolant_c = 25.0;
    st.intake_c = 25.0;
    st.ambient_c = 22.0;

    uint64_t last_reply_ms = 0;

    while (g_running) {
        uint64_t cycle_start = now_ms();
        int any_reply = 0;

        for (size_t i = 0; i < n_fast && g_running; i++) {
            if (poll_pid(sock, fast_pids[i], &st, 12)) {
                any_reply = 1;
            }
        }

        if (g_running) {
            if (poll_pid(sock, slow_pids[slow_idx], &st, 12)) {
                any_reply = 1;
            }
            slow_idx = (slow_idx + 1) % n_slow;
        }

        uint64_t now = now_ms();
        if (any_reply) {
            last_reply_ms = now;
            st.connected = 1;
        } else if (st.connected && (now - last_reply_ms) > 2000) {
            st.connected = 0;
        }

        double eff_thr = st.has_pedal ? st.pedal_pct : st.throttle_pct;
        printf(
            "{\"connected\":%s,\"speed_kmh\":%.1f,\"rpm\":%d,\"throttle_pct\":%.1f,"
            "\"load_pct\":%.1f,\"coolant_c\":%.1f,\"intake_c\":%.1f,\"ambient_c\":%.1f,"
            "\"fuel_pct\":%.1f,\"voltage\":%.2f,\"mil\":%d,\"dtc_count\":%d,"
            "\"map_kpa\":%.1f,\"timing_deg\":%.1f,\"run_time_s\":%d,\"baro_kpa\":%.1f,"
            "\"cat_b1_c\":%.1f,\"cat_b2_c\":%.1f,\"abs_load_pct\":%.1f,\"ethanol_pct\":%.1f}\n",
            st.connected ? "true" : "false",
            st.speed_kmh, st.rpm, eff_thr,
            st.load_pct, st.coolant_c, st.intake_c, st.ambient_c,
            st.fuel_pct, st.voltage, st.mil, st.dtc_count,
            st.map_kpa, st.timing_deg, st.run_time_s, st.baro_kpa,
            st.cat_b1_c, st.cat_b2_c, st.abs_load_pct, st.ethanol_pct
        );
        fflush(stdout);

        uint64_t elapsed = now_ms() - cycle_start;
        if (elapsed < 35) {
            usleep((useconds_t)((35 - elapsed) * 1000));
        }
    }

    close(sock);
    return 0;
}
