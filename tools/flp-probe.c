/*
 * flp-probe: drive the watch's vendor fused-location HAL (flp.default.so,
 * "u-blox FusedLocation(GNSS) library") through libhybris, to see whether the
 * sensor hub batches GPS fixes while the application processor sleeps.
 *
 *   flp-probe info
 *   flp-probe batch PERIOD_S SECONDS [--wakeup-on-full]
 *   flp-probe track PERIOD_S COLLECT_S
 *
 * Root, on the watch, with gps-nmea-daemon stopped (FLP and the GPS HAL hand
 * the receiver to each other). `batch` starts GNSS batching at PERIOD_S, holds
 * no wakelock and does not poll: it sleeps SECONDS on the alarm clock
 * (CLOCK_BOOTTIME_ALARM, so the watch may suspend and is woken at the end; a
 * plain CLOCK_BOOTTIME timer only fires at the next wake from another
 * source), then asks for the batch and flushes. Every location callback prints one line per fix:
 * arrival BOOTTIME and REALTIME, the fix's own UTC timestamp, accuracy,
 * sources, flags; in `batch` mode never coordinates. Wakelock requests from the HAL are
 * logged and honoured through /sys/power/wake_lock.
 *
 * `track` is for the all-day recorder (tools/gps-track.py), which reads its
 * stdout through a pipe: it starts batching once, then every COLLECT_S wakes
 * the watch with an alarm (CLOCK_BOOTTIME_ALARM, so a suspended watch wakes),
 * flushes the batch and prints one `LOC` line per fix, with coordinates:
 *   LOC <utc_ms> <lat> <lon> <alt_m> <acc_m> <flags>
 * then `COLLECTED n=<fixes>`. `START` and every `COLLECTED` come with a 30 s
 * timed wakelock, the recorder's window to send frames through shd. SIGTERM
 * collects once more, stops batching and switches the GPS off in the hub.
 *
 * The Android structs (hardware/fused_location.h, hardware/hardware.h) are
 * declared here for the 32-bit ARM ABI, as in sensorfw-batching/hal-probe.c.
 *
 *   arm-linux-gnueabihf-gcc -O2 -Wall -Wextra -march=armv7-a -mfpu=neon \
 *       -mfloat-abi=hard -pthread -o flp-probe flp-probe.c -ldl
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <pthread.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>

struct hw_module_t;
struct hw_device_t;
struct hw_module_methods_t {
    int (*open)(const struct hw_module_t *module, const char *id, struct hw_device_t **device);
};
struct hw_module_t {
    uint32_t tag;
    uint16_t module_api_version;
    uint16_t hal_api_version;
    const char *id;
    const char *name;
    const char *author;
    struct hw_module_methods_t *methods;
    void *dso;
    uint32_t reserved[32 - 7];
};
struct hw_device_t {
    uint32_t tag;
    uint32_t version;
    struct hw_module_t *module;
    uint32_t reserved[12];
    int (*close)(struct hw_device_t *device);
};
_Static_assert(sizeof(struct hw_module_t) == 128, "hw_module_t ABI");
_Static_assert(sizeof(struct hw_device_t) == 64, "hw_device_t ABI");

typedef int64_t FlpUtcTime; /* milliseconds since the epoch */

typedef struct {
    size_t size;
    uint16_t flags;
    double latitude;
    double longitude;
    double altitude;
    float speed;
    float bearing;
    float accuracy;
    FlpUtcTime timestamp;
    uint32_t sources_used;
} FlpLocation;

typedef struct {
    double max_power_allocation_mW;
    uint32_t sources_to_use;
    uint32_t flags;
    int64_t period_ns;
    float smallest_displacement_meters;
} FlpBatchOptions;

typedef enum { ASSOCIATE_JVM, DISASSOCIATE_JVM } ThreadEvent;

typedef struct {
    size_t size;
    void (*location_cb)(int32_t num_locations, FlpLocation **locations);
    void (*acquire_wakelock_cb)(void);
    void (*release_wakelock_cb)(void);
    int (*set_thread_event_cb)(ThreadEvent event);
    void (*flp_capabilities_cb)(int capabilities);
    void (*flp_status_cb)(int32_t status);
} FlpCallbacks;

typedef struct {
    size_t size;
    int (*init)(FlpCallbacks *callbacks);
    int (*get_batch_size)(void);
    int (*start_batching)(int id, FlpBatchOptions *options);
    int (*update_batching_options)(int id, FlpBatchOptions *new_options);
    int (*stop_batching)(int id);
    void (*cleanup)(void);
    void (*get_batched_location)(int last_n_locations);
    int (*inject_location)(FlpLocation *location);
    const void *(*get_extension)(const char *name);
    void (*flush_batched_locations)(void);
} FlpLocationInterface;

struct flp_device_t {
    struct hw_device_t common;
    const FlpLocationInterface *(*get_flp_interface)(struct flp_device_t *dev);
};

#define FLP_TECH_MASK_GNSS (1u << 0)
#define FLP_BATCH_WAKEUP_ON_FIFO_FULL 0x01u

static pthread_mutex_t out = PTHREAD_MUTEX_INITIALIZER;
static int delivered;
static int track_mode; /* print coordinates (LOC lines) instead of FIX lines */
static volatile sig_atomic_t stop_requested;

static double clk(clockid_t c)
{
    struct timespec ts;
    clock_gettime(c, &ts);
    return ts.tv_sec + ts.tv_nsec / 1e9;
}

static void write_sys(const char *path, const char *text)
{
    FILE *f = fopen(path, "w");
    if (f) {
        fputs(text, f);
        fclose(f);
    }
}

static void on_location(int32_t n, FlpLocation **locs)
{
    pthread_mutex_lock(&out);
    double boot = clk(CLOCK_BOOTTIME), real = clk(CLOCK_REALTIME);
    if (!track_mode)
        printf("CB location n=%d boot=%.1f real=%.1f\n", n, boot, real);
    for (int i = 0; i < n; i++) {
        const FlpLocation *l = locs[i];
        if (!l)
            continue;
        if (track_mode) {
            printf("LOC %lld %.7f %.7f %.1f %.1f 0x%x\n", (long long)l->timestamp, l->latitude,
                   l->longitude, l->altitude, l->accuracy, l->flags);
            delivered++;
            continue;
        }
        /* the fix's own time, and how old it is on arrival; no coordinates */
        printf("FIX ts=%.3f age=%.1f acc=%.1f src=0x%x flags=0x%x\n", l->timestamp / 1000.0,
               real - l->timestamp / 1000.0, l->accuracy, l->sources_used, l->flags);
        delivered++;
    }
    fflush(stdout);
    pthread_mutex_unlock(&out);
}

static void on_acquire(void)
{
    printf("CB acquire_wakelock boot=%.1f\n", clk(CLOCK_BOOTTIME));
    write_sys("/sys/power/wake_lock", "flp-probe-hal");
    fflush(stdout);
}

static void on_release(void)
{
    printf("CB release_wakelock boot=%.1f\n", clk(CLOCK_BOOTTIME));
    write_sys("/sys/power/wake_unlock", "flp-probe-hal");
    fflush(stdout);
}

static int on_thread(ThreadEvent e)
{
    printf("CB thread_event %d\n", (int)e);
    fflush(stdout);
    return 0;
}

static void on_caps(int caps)
{
    printf("CB capabilities 0x%x\n", caps);
    fflush(stdout);
}

static void on_status(int32_t status)
{
    printf("CB status %d boot=%.1f\n", status, clk(CLOCK_BOOTTIME));
    fflush(stdout);
}

static FlpCallbacks callbacks = {
    sizeof(FlpCallbacks), on_location, on_acquire, on_release, on_thread, on_caps, on_status,
};

/* Ask shd to deactivate a sensor handle in the hub (command 1). The HALs do
 * not always do it themselves: a GPS HAL client that dies leaves the receiver
 * streaming to the AP; run after FLP too, as nobody knows whether it does. */
static void hub_deactivate(uint32_t handle)
{
    unsigned char rec[1044] = {0}, ack[1048];
    uint32_t head[4] = {1044, handle, 0, 1};
    memcpy(rec, head, sizeof head);
    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    struct sockaddr_un sa = {.sun_family = AF_UNIX};
    strncpy(sa.sun_path, "/dev/socket/shdctl", sizeof sa.sun_path - 1);
    if (fd >= 0 && connect(fd, (struct sockaddr *)&sa, sizeof sa) == 0 &&
        write(fd, rec, sizeof rec) == (ssize_t)sizeof rec) {
        ssize_t n = read(fd, ack, sizeof ack);
        printf("hub deactivate 0x%x: ack %zd bytes\n", handle, n);
    } else {
        printf("hub deactivate 0x%x: failed\n", handle);
    }
    if (fd >= 0)
        close(fd);
}

static void sleep_boottime(double seconds)
{
    struct timespec ts;
    clock_gettime(CLOCK_BOOTTIME, &ts);
    ts.tv_sec += (time_t)seconds;
    while (clock_nanosleep(CLOCK_BOOTTIME, TIMER_ABSTIME, &ts, NULL) != 0)
        ;
}

/* Sleep on the alarm clock, which wakes a suspended watch; returns early on a signal. */
static void sleep_alarm(double seconds)
{
    struct timespec ts;
    clock_gettime(CLOCK_BOOTTIME, &ts);
    ts.tv_sec += (time_t)seconds;
    while (!stop_requested) {
        int rc = clock_nanosleep(CLOCK_BOOTTIME_ALARM, TIMER_ABSTIME, &ts, NULL);
        if (rc == 0)
            return;
        if (rc != EINTR) {
            fprintf(stderr, "flp-probe: clock_nanosleep(BOOTTIME_ALARM): %s\n", strerror(rc));
            exit(3);
        }
    }
}

static void on_term(int sig)
{
    (void)sig;
    stop_requested = 1;
}

static const FlpLocationInterface *open_flp(void)
{
    static const char *libs[] = {"libhardware.so.2", "libhardware.so", "libhybris-common.so.1", NULL};
    int (*hw_get_module)(const char *, const struct hw_module_t **) = NULL;
    for (int i = 0; libs[i] && !hw_get_module; i++) {
        void *h = dlopen(libs[i], RTLD_NOW | RTLD_GLOBAL);
        if (h)
            hw_get_module = (int (*)(const char *, const struct hw_module_t **))dlsym(h, "hw_get_module");
    }
    if (!hw_get_module) {
        fprintf(stderr, "flp-probe: no hw_get_module (%s)\n", dlerror());
        exit(2);
    }
    const struct hw_module_t *m = NULL;
    int rc = hw_get_module("flp", &m);
    if (rc || !m) {
        fprintf(stderr, "flp-probe: hw_get_module(flp) = %d\n", rc);
        exit(2);
    }
    printf("module %s / %s, api %u.%u\n", m->name ? m->name : "?", m->author ? m->author : "?",
           m->module_api_version >> 8, m->module_api_version & 0xff);
    struct hw_device_t *dev = NULL;
    rc = m->methods->open(m, "flp", &dev);
    if (rc || !dev) {
        fprintf(stderr, "flp-probe: open(flp) = %d\n", rc);
        exit(2);
    }
    const FlpLocationInterface *flp = ((struct flp_device_t *)dev)->get_flp_interface((struct flp_device_t *)dev);
    if (!flp) {
        fprintf(stderr, "flp-probe: no FLP interface\n");
        exit(2);
    }
    printf("interface size %zu (expected %zu)\n", flp->size, sizeof(FlpLocationInterface));
    rc = flp->init(&callbacks);
    printf("init = %d\n", rc);
    fflush(stdout);
    /* The HAL's read thread opens its connection to shd (CGpsSHD::open) only
     * once it runs, after init returns; start_batching before that sends its
     * set-batch and activate commands on a closed socket, which fail silently.
     * Give the thread time to connect. */
    sleep_boottime(3);
    return flp;
}

int main(int argc, char **argv)
{
    setvbuf(stdout, NULL, _IOLBF, 0);
    if (argc >= 2 && strcmp(argv[1], "info") == 0) {
        const FlpLocationInterface *flp = open_flp();
        printf("batch_size %d\n", flp->get_batch_size());
        sleep_boottime(2);
        flp->cleanup();
        hub_deactivate(0x2d);
        hub_deactivate(0x25);
        return 0;
    }
    if (argc >= 4 && strcmp(argv[1], "batch") == 0) {
        double period = atof(argv[2]), seconds = atof(argv[3]);
        int wake_full = argc >= 5 && strcmp(argv[4], "--wakeup-on-full") == 0;
        const FlpLocationInterface *flp = open_flp();
        printf("batch_size %d\n", flp->get_batch_size());
        FlpBatchOptions opt = {0};
        opt.max_power_allocation_mW = 0;
        opt.sources_to_use = FLP_TECH_MASK_GNSS;
        opt.flags = wake_full ? FLP_BATCH_WAKEUP_ON_FIFO_FULL : 0;
        opt.period_ns = (int64_t)(period * 1e9);
        opt.smallest_displacement_meters = 0;
        double t0 = clk(CLOCK_BOOTTIME), m0 = clk(CLOCK_MONOTONIC);
        printf("START boot=%.1f real=%.1f start_batching = %d\n", t0, clk(CLOCK_REALTIME),
               flp->start_batching(1, &opt));
        sleep_alarm(seconds);
        double t1 = clk(CLOCK_BOOTTIME), m1 = clk(CLOCK_MONOTONIC);
        printf("WAKE boot=%.1f slept_s=%.1f suspended_s=%.1f delivered_so_far=%d\n", t1, t1 - t0,
               (t1 - t0) - (m1 - m0), delivered);
        write_sys("/sys/power/wake_lock", "flp-probe");
        flp->get_batched_location(1000);
        sleep_boottime(5);
        flp->flush_batched_locations();
        sleep_boottime(10);
        printf("STOP stop_batching = %d delivered=%d\n", flp->stop_batching(1), delivered);
        flp->cleanup();
        hub_deactivate(0x2d);
        hub_deactivate(0x25);
        write_sys("/sys/power/wake_unlock", "flp-probe");
        return 0;
    }
    if (argc >= 4 && strcmp(argv[1], "track") == 0) {
        double period = atof(argv[2]), collect = atof(argv[3]);
        struct sigaction sa = {.sa_handler = on_term};
        sigaction(SIGTERM, &sa, NULL);
        sigaction(SIGINT, &sa, NULL);
        const FlpLocationInterface *flp = open_flp();
        track_mode = 1;
        FlpBatchOptions opt = {0};
        opt.sources_to_use = FLP_TECH_MASK_GNSS;
        opt.period_ns = (int64_t)(period * 1e9);
        write_sys("/sys/power/wake_lock", "flp-track 30000000000");
        printf("START real=%.1f start_batching = %d\n", clk(CLOCK_REALTIME), flp->start_batching(1, &opt));
        for (;;) {
            sleep_alarm(collect); /* returns early on SIGTERM: collect once more, then stop */
            write_sys("/sys/power/wake_lock", "flp-track 30000000000");
            int before = delivered;
            flp->flush_batched_locations();
            sleep_boottime(5);
            pthread_mutex_lock(&out);
            printf("COLLECTED n=%d real=%.1f\n", delivered - before, clk(CLOCK_REALTIME));
            pthread_mutex_unlock(&out);
            if (stop_requested)
                break;
        }
        printf("STOP stop_batching = %d\n", flp->stop_batching(1));
        flp->cleanup();
        hub_deactivate(0x2d);
        hub_deactivate(0x25);
        return 0;
    }
    fprintf(stderr, "usage: flp-probe info | batch PERIOD_S SECONDS [--wakeup-on-full] | track PERIOD_S COLLECT_S\n");
    return 2;
}
