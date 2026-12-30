/* Discovery and contact tests replace every device operation with fakes. */
#include "../common.h"
#include <assert.h>
#include <glob.h>
#include <signal.h>
#include <sys/poll.h>
#include <time.h>

struct fake_panel {
    int direct, contact, keyboard, own, readable, identity;
};

static struct fake_panel panels[4];
static unsigned long switches[4];
static int grabs;
static int panel_count;
static int failed_panel = -1;
static int fail_read_after_grab = -1;
static int off_panel = -1;
static int hidden_keys = -1;
static unsigned int failed_request;
static int prop_queries, key_queries, abs_queries, switch_queries;
static int fd_panel[1024];
static char *fake_paths[] = {"panel0", "panel1", "panel2", "panel3"};
static int fake_open(const char *path);
static int fake_identity(int fd, const char *path);
static int fake_ioctl(int fd, unsigned long request, ...);
static int fake_glob(const char *pattern, int flags,
                     int (*error)(const char *, int), glob_t *paths);
static void fake_globfree(glob_t *paths);

static int fake_fstat(int fd, struct stat *node) {
    if (fstat(fd, node) < 0)
        return -1;
    node->st_ino = (ino_t)fd_panel[fd] + 1;
    return 0;
}

#define relay_open_event_device fake_open
#define relay_identity_matches_sysfs fake_identity
#define ioctl fake_ioctl
#define glob fake_glob
#define globfree fake_globfree
#define fstat fake_fstat
#include "../input.c"
#include "../switch.c"

/* Exercise the restricted loop using a command pipe, a virtual clock
 * and the same discovery fixtures as the normal relay. */
enum switch_event { NO_EVENT, FOLDED, UNFOLDED, HINGE_ERROR, DISCONNECT, INTERRUPT, NO_UINPUT, WRITE_FAIL };
static enum switch_event next_event;
static int elapsed_ms, event_ms, created_ms, switch_fd, idle_waits;
static void handle_signal(int signal_number);
static int fake_create_switch(void) {
    assert(created_ms < 0);
    created_ms = elapsed_ms;
    return dup(switch_fd);
}

static int fake_clock(clockid_t id, struct timespec *now) {
    assert(id == CLOCK_MONOTONIC);
    now->tv_sec = elapsed_ms / 1000;
    now->tv_nsec = (elapsed_ms % 1000) * 1000000L;
    return 0;
}

static int fake_poll(struct pollfd *fds, nfds_t count, int timeout) {
    int result = poll(fds, count, 0);
    if (!result) {
        assert(timeout > 0);
        idle_waits++;
        elapsed_ms += timeout;
    }
    assert(elapsed_ms < 5000);
    if (elapsed_ms >= event_ms) {
        if (next_event == INTERRUPT) {
            elapsed_ms = event_ms;
            handle_signal(SIGTERM);
            errno = EINTR;
            return -1;
        }
        if (next_event == DISCONNECT) {
            elapsed_ms = event_ms;
            fds[0].revents |= POLLHUP;
            return 1;
        }
        panel_count = next_event == FOLDED || next_event == UNFOLDED || next_event == HINGE_ERROR;
    }
    return result;
}

#define uinput_create_switch fake_create_switch
#define uinput_create_wake() (abort(), -1)
#define uinput_destroy(fd) ((void)close(fd))
#define clock_gettime fake_clock
#define poll fake_poll
#define main relay_program_main
#include "../relay.c"
#undef main
#undef poll
#undef clock_gettime
#undef uinput_destroy
#undef uinput_create_wake
#undef uinput_create_switch
#undef fstat
#undef relay_open_event_device
#undef relay_identity_matches_sysfs
#undef ioctl
#undef glob
#undef globfree

static struct device_info devices[4];

static int fake_open(const char *path) {
    int index = path[5] - '0';
    int fd;

    if (!panels[index].readable)
        return -1;
    fd = open("/dev/null", O_RDONLY | O_CLOEXEC);
    assert(fd >= 0 && fd < 1024);
    fd_panel[fd] = index;
    return fd;
}

static int fake_identity(int fd, const char *path) {
    (void)path;
    return panels[fd_panel[fd]].identity;
}

static void set_bit(unsigned char *bits, int bit) {
    bits[bit / 8] |= (unsigned char)(1u << (bit % 8));
}

static int fake_ioctl(int fd, unsigned long request, ...) {
    struct fake_panel *panel = &panels[fd_panel[fd]];
    struct device_info *device = &devices[fd_panel[fd]];
    va_list args;
    void *result;
    size_t size = _IOC_SIZE(request);

    va_start(args, request);
    if (request == EVIOCGRAB) {
        if (fd_panel[fd] == failed_panel && _IOC_NR(request) == failed_request) {
            va_end(args);
            errno = EBUSY;
            return -1;
        }
        int grabbing = va_arg(args, int);
        if (grabbing && fd_panel[fd] == fail_read_after_grab) {
            failed_panel = fail_read_after_grab;
            failed_request = _IOC_NR(EVIOCGSW(0));
        }
        grabs += grabbing ? 1 : -1;
        va_end(args);
        return 0;
    }
    result = va_arg(args, void *);
    va_end(args);
    if (fd_panel[fd] == failed_panel && _IOC_NR(request) == failed_request)
        return -1;
    memset(result, 0, size);
    switch (_IOC_NR(request)) {
    case 0x06: /* EVIOCGNAME */
        snprintf(result, size, "%s", panel->own ? WAKE_NAME :
                 device->name[0] ? device->name : "Touchscreen");
        break;
    case 0x07: /* EVIOCGPHYS */
        snprintf(result, size, "%s", device->phys[0] ? device->phys : "usb-panel");
        break;
    case 0x02: /* EVIOCGID */
        ((struct input_id *)result)->bustype = device->id.bustype ? device->id.bustype : BUS_USB;
        break;
    case 0x09: /* EVIOCGPROP */
        prop_queries++;
        if (panel->direct)
            set_bit(result, INPUT_PROP_DIRECT);
        break;
    case 0x18: /* EVIOCGKEY: idle */
        break;
    case 0x1b: /* EVIOCGSW */
        switch_queries++;
        if (fd_panel[fd] == off_panel)
            break;
        /* fall through */
    case 0x25: /* EVIOCGBIT(EV_SW) */
        *(unsigned long *)result = switches[fd_panel[fd]];
        break;
    case 0x20: /* EVIOCGBIT(0) */
        if (switches[fd_panel[fd]])
            set_bit(result, EV_SW);
        if (panel->keyboard || panel->contact)
            set_bit(result, EV_KEY);
        if (!panel->keyboard && !switches[fd_panel[fd]])
            set_bit(result, EV_ABS);
        break;
    case 0x21: /* EVIOCGBIT(EV_KEY) */
        key_queries++;
        if (panel->contact)
            set_bit(result, BTN_TOUCH);
        if (panel->keyboard || fd_panel[fd] == hidden_keys) {
            set_bit(result, KEY_A);
            set_bit(result, KEY_Z);
        }
        break;
    case 0x23: /* EVIOCGBIT(EV_ABS) */
        abs_queries++;
        if (!panel->keyboard && !switches[fd_panel[fd]]) {
            set_bit(result, ABS_MT_POSITION_X);
            set_bit(result, ABS_MT_POSITION_Y);
        }
        break;
    default:
        return -1;
    }
    return 0;
}

static int fake_glob(const char *pattern, int flags,
                     int (*error)(const char *, int), glob_t *paths) {
    (void)pattern;
    (void)flags;
    (void)error;
    paths->gl_pathc = (size_t)panel_count;
    paths->gl_pathv = fake_paths;
    return panel_count ? 0 : GLOB_NOMATCH;
}

static void fake_globfree(glob_t *paths) {
    assert(paths->gl_pathv == fake_paths);
    paths->gl_pathv = NULL;
}

static void test_discovery(void) {
    int fd;

    panels[0] = (struct fake_panel){1, 1, 0, 0, 1, 1};
    panel_count = 1;
    fd = input_refresh_touchscreen(-1);
    assert(fd >= 0);
    assert(input_refresh_touchscreen(fd) == fd);
    panels[1] = panels[0];
    panel_count = 2;
    assert(input_refresh_touchscreen(fd) == -1);
    assert(fcntl(fd, F_GETFD) == -1 && errno == EBADF);
    panels[1].readable = 0;
    assert(input_refresh_touchscreen(-1) == -1);
    panel_count = 1;
    panels[0].identity = 0;
    assert(input_refresh_touchscreen(-1) == -1);
    panels[0].identity = 1;
    panels[0].direct = 0;
    assert(input_refresh_touchscreen(-1) == -1);
    panels[0].direct = 1;
    panels[0].contact = 0;
    assert(input_refresh_touchscreen(-1) == -1);
    panels[0].contact = 1;
    panels[0].keyboard = 1;
    assert(input_refresh_touchscreen(-1) == -1);
    panels[0].keyboard = 0;
    panels[0].own = 1;
    assert(input_refresh_touchscreen(-1) == -1);
}

static void test_touchpad_requires_known_indirect_input(void) {
    struct device_info internal = {.name = "ELAN", .phys = "i2c-ELAN",
                                   .id.bustype = BUS_I2C};
    int fd;

    panels[0] = (struct fake_panel){1, 1, 0, 0, 1, 1};
    fd = fake_open("panel0");
    assert(touchpad_candidate(fd, &internal) == 0);
    failed_panel = 0;
    failed_request = _IOC_NR(EVIOCGPROP(sizeof(unsigned long)));
    assert(touchpad_candidate(fd, &internal) < 0);
    failed_panel = -1;
    panels[0].direct = 0;
    prop_queries = 0;
    assert(touchpad_candidate(fd, &internal) == 1);
    assert(prop_queries == 1);
    internal.id.bustype = BUS_USB;
    assert(touchpad_candidate(fd, &internal) == 0);
    close(fd);
}

static void test_keyboard_capabilities(void) {
    struct device_info info = {.name = "Keyboard", .phys = "i8042"};
    int fd;

    panels[0] = (struct fake_panel){0, 0, 1, 0, 1, 1};
    fd = fake_open("panel0");
    key_queries = 0;
    assert(keyboard_candidate(fd, &info) == 1);
    assert(key_queries == 1);
    failed_panel = 0;
    failed_request = _IOC_NR(EVIOCGBIT(EV_KEY, 0));
    assert(keyboard_candidate(fd, &info) < 0);
    failed_panel = -1;
    info.id.bustype = BUS_BLUETOOTH;
    assert(keyboard_candidate(fd, &info) == 0);
    close(fd);
}

static void test_touchscreen_requires_unambiguous_capabilities(void) {
    const unsigned int queries[] = {
        _IOC_NR(EVIOCGPROP(sizeof(unsigned long))),
        _IOC_NR(EVIOCGBIT(EV_KEY, 0)),
        _IOC_NR(EVIOCGBIT(EV_ABS, 0)),
    };
    size_t index;
    int fd;

    panels[0] = panels[1] = (struct fake_panel){1, 1, 0, 0, 1, 1};
    panel_count = 1;
    prop_queries = key_queries = abs_queries = 0;
    fd = input_refresh_touchscreen(-1);
    assert(fd >= 0);
    assert(prop_queries == 1 && key_queries == 1 && abs_queries == 1);
    panel_count = 2;
    failed_panel = 1;
    for (index = 0; index < sizeof queries / sizeof queries[0]; index++) {
        failed_request = queries[index];
        fd = input_refresh_touchscreen(fd);
        assert(fd == -1);
    }
    failed_panel = -1;
}

static void test_contact(void) {
    int fds[2], desynchronized = 0;
    struct input_event events[4] = {0};

    assert(pipe(fds) == 0);
    events[0].type = EV_ABS;
    events[0].code = ABS_MT_POSITION_X;
    events[0].value = 100;
    events[1].type = EV_KEY;
    events[1].code = BTN_TOUCH;
    events[1].value = 1;
    assert(write(fds[1], events, sizeof events) == sizeof events);
    assert(input_touch_activity(fds[0], &desynchronized) == 1);
    events[1].value = 0;
    assert(write(fds[1], events, sizeof events) == sizeof events);
    assert(input_touch_activity(fds[0], &desynchronized) == 0);
    events[0].type = EV_SYN;
    events[0].code = SYN_DROPPED;
    events[1].value = 1;
    assert(write(fds[1], events, sizeof events) == sizeof events);
    assert(input_touch_activity(fds[0], &desynchronized) == 0);
    events[0].code = SYN_REPORT;
    assert(write(fds[1], events, sizeof events) == sizeof events);
    assert(input_touch_activity(fds[0], &desynchronized) == 1);
    close(fds[1]);
    assert(input_touch_activity(fds[0], &desynchronized) == -1);
    close(fds[0]);
}

static void test_input_preferences(void) {
    struct input_set inputs;
    input_init(&inputs);
    panel_count = 2;
    panels[0] = (struct fake_panel){0, 0, 1, 0, 1, 1};
    panels[1] = (struct fake_panel){0, 1, 0, 0, 1, 1};
    devices[0] = (struct device_info){.name = "KBD OEM", .phys = "i2c-KBD", .id.bustype = BUS_I2C};
    devices[1] = (struct device_info){.name = "ELAN", .phys = "i2c-ELAN", .id.bustype = BUS_I2C};
    assert(input_acquire(&inputs, NULL, NULL) == PPM_INPUT_ACQUIRE_OK);
    assert(!input_lost(&inputs));
    input_release(&inputs);
    assert(input_acquire(&inputs, "Old keyboard", "Old touchpad") == PPM_INPUT_ACQUIRE_OK);
    assert(grabs == 2);
    input_release(&inputs);
    devices[0].id.bustype = BUS_HOST;
    strcpy(devices[0].phys, "platform/input0");
    assert(input_acquire(&inputs, "Old keyboard", NULL) == PPM_INPUT_ACQUIRE_OK);
    input_release(&inputs);
    devices[0].id.bustype = BUS_BLUETOOTH;
    assert(input_acquire(&inputs, "KBD OEM", NULL) == PPM_INPUT_ACQUIRE_FAILED);
    devices[0].id.bustype = BUS_I2C;
    strcpy(devices[0].phys, "i2c-KBD");
    panel_count = 3;
    panels[2] = panels[0];
    devices[2] = (struct device_info){.name = "KBD 2", .phys = "i2c-KBD2", .id.bustype = BUS_I2C};
    assert(input_acquire(&inputs, "missing", "ELAN") == PPM_INPUT_ACQUIRE_FAILED);
    failed_panel = 2;
    failed_request = _IOC_NR(EVIOCGBIT(EV_KEY, 0));
    assert(input_acquire(&inputs, "KBD 2", NULL) == PPM_INPUT_ACQUIRE_FAILED);
    failed_panel = -1;
    panels[2].identity = 0;
    assert(input_acquire(&inputs, "KBD 2", NULL) == PPM_INPUT_ACQUIRE_FAILED);
    panels[2].identity = 1;
    assert(input_acquire(&inputs, "KBD 2", NULL) == PPM_INPUT_ACQUIRE_OK);
    assert(strcmp(inputs.names[PPM_INPUT_KEYBOARD], "KBD 2") == 0);
    input_release(&inputs);
    devices[2] = devices[0];
    assert(input_acquire(&inputs, "KBD OEM", NULL) == PPM_INPUT_ACQUIRE_FAILED);
    panels[2] = panels[1];
    devices[2] = (struct device_info){.name = "Other", .phys = "i2c-Other", .id.bustype = BUS_I2C};
    assert(input_acquire(&inputs, NULL, "missing") == PPM_INPUT_ACQUIRE_FAILED);
    assert(input_acquire(&inputs, NULL, "ELAN") == PPM_INPUT_ACQUIRE_OK);
    input_release(&inputs);
    panel_count = 2;
    devices[0].id.bustype = BUS_USB;
    assert(input_acquire(&inputs, "KBD OEM", "ELAN") == PPM_INPUT_ACQUIRE_FAILED);
    devices[0].id.bustype = BUS_VIRTUAL;
    strcpy(devices[0].name, "Virtual Keyboard");
    assert(input_acquire(&inputs, NULL, NULL) == PPM_INPUT_ACQUIRE_FAILED);
    devices[0].id.bustype = BUS_I2C;
    devices[1].id.bustype = BUS_VIRTUAL;
    assert(input_acquire(&inputs, NULL, "ELAN") == PPM_INPUT_ACQUIRE_FAILED);
    devices[1].id.bustype = BUS_I2C;
    switches[0] = 1UL << SW_TABLET_MODE;
    assert(input_acquire(&inputs, "KBD OEM", "ELAN") == PPM_INPUT_ACQUIRE_FAILED);
    switches[0] = 0;
    panels[1].direct = 1;
    assert(input_acquire(&inputs, NULL, "ELAN") == PPM_INPUT_ACQUIRE_FAILED);
    assert(grabs == 0);
}

static void test_switch_preferences(void) {
    struct switch_hardware scan;
    int fd;

    panels[0] = panels[1] = panels[2] = (struct fake_panel){0, 0, 0, 0, 1, 1};
    devices[0] = (struct device_info){.name = "New hinge"};
    devices[1] = (struct device_info){.name = "Other hinge"};
    devices[2] = (struct device_info){.name = "Preferred"};
    switches[0] = switches[1] = switches[2] = 1UL << SW_TABLET_MODE;
    panel_count = 1;
    assert(switch_read_hardware("Old hinge", &scan) == 0 && scan.present == 1 && scan.value == 1);
    fd = switch_monitor("Old hinge");
    assert(fd >= 0 && fd_panel[fd] == 0);
    close(fd);
    panel_count = 2;
    assert(switch_read_hardware("Preferred", &scan) == 0 && scan.present == 2 && scan.value == -1);
    assert(switch_monitor("Preferred") < 0);
    panel_count = 3;
    assert(switch_read_hardware("Preferred", &scan) == 0 && scan.present == 1 && scan.value == 1);
    fd = switch_monitor("Preferred");
    assert(fd >= 0 && fd_panel[fd] == 2);
    assert(switch_matches(fd, &scan));
    scan.inode++;
    assert(!switch_matches(fd, &scan));
    close(fd);
    failed_panel = 2;
    failed_request = _IOC_NR(EVIOCGSW(0));
    assert(switch_read_hardware("Preferred", &scan) == 0 && scan.error);
    assert(switch_monitor("Preferred") < 0);
    failed_panel = -1;
    panels[2].identity = 0;
    assert(switch_monitor("Preferred") < 0);
    panels[2].identity = 1;
    devices[1] = devices[2];
    assert(switch_monitor("Preferred") < 0);
    panel_count = 1;
    panels[0].keyboard = 1;
    assert(switch_monitor("New hinge") < 0);
    assert(switch_read_hardware("New hinge", &scan) == 0 && scan.error);
    panels[0].keyboard = 0;
    hidden_keys = 0;
    assert(switch_monitor("New hinge") < 0);
    hidden_keys = -1;
    devices[0].id.bustype = BUS_VIRTUAL;
    assert(switch_read_hardware("New hinge", &scan) == 0 && scan.present == 0 && !scan.error);
    assert(switch_monitor(NULL) < 0);
    devices[0].id.bustype = BUS_HOST;
    panels[0].own = 1;
    assert(switch_monitor(NULL) < 0);
}

static void test_switch_replacement(void) {
    struct options options = {.switch_name = "Preferred"};
    enum { MONITOR, SOFTWARE, HANGUP, FAILED_SCAN_READ, FAILED_GRAB, FAILED_READ, DISAPPEARED };

    panels[0] = panels[1] = (struct fake_panel){0, 0, 0, 0, 1, 1};
    devices[0] = (struct device_info){.name = "Fallback", .id.bustype = BUS_HOST};
    devices[1] = (struct device_info){.name = "Preferred", .id.bustype = BUS_HOST};
    switches[0] = switches[1] = 1UL << SW_TABLET_MODE;
    off_panel = 0;
    for (int scenario = MONITOR; scenario <= DISAPPEARED; scenario++) {
        struct relay_state relay;
        int output[2], saved, result;
        char byte;

        panel_count = 1;
        relay_init(&relay, &options);
        relay.monitor = scenario == MONITOR || scenario == HANGUP;
        relay.software = !relay.monitor;
        assert(initial_attach(&relay) == RELAY_EXIT_OK);
        assert(relay.physical && !relay.hardware_state && grabs == 1);
        panel_count = scenario == DISAPPEARED ? 0 : 2;
        if (scenario == FAILED_GRAB || scenario == FAILED_SCAN_READ) {
            failed_panel = 1;
            failed_request = scenario == FAILED_GRAB ? _IOC_NR(EVIOCGRAB) : _IOC_NR(EVIOCGSW(0));
        }
        if (scenario == FAILED_READ)
            fail_read_after_grab = 1;
        assert(pipe(output) == 0);
        saved = dup(STDOUT_FILENO);
        assert(saved >= 0 && dup2(output[1], STDOUT_FILENO) >= 0);
        close(output[1]);
        if (scenario == HANGUP) {
            relay.next_scan = 1.0;
            handle_monitor_event(&relay, POLLHUP);
            assert(relay.next_scan == 0.0);
        }
        result = maintain_switch(&relay);
        fflush(stdout);
        assert(dup2(saved, STDOUT_FILENO) >= 0);
        close(saved);
        if (scenario == MONITOR || scenario == SOFTWARE || scenario == HANGUP) {
            assert(result == RELAY_EXIT_OK && relay.monitor_fd >= 0);
            assert(fd_panel[relay.monitor_fd] == 1 && relay.physical && relay.hardware_state);
            assert(grabs == 1);
        } else {
            assert(result != RELAY_EXIT_OK);
        }
        if (scenario != DISAPPEARED)
            assert(read(output[0], &byte, 1) == 0); /* No false disappearance. */
        close(output[0]);
        failed_panel = -1;
        fail_read_after_grab = -1;
        release_monitor(&relay, 0);
        assert(grabs == 0);
    }
    off_panel = -1;
    switches[0] = switches[1] = 0;
}

static void test_touch_interrupts_idle_wait(void) {
    struct relay_state relay;
    struct options options = {.mode = RELAY_TOUCH_ONLY};
    struct input_event contact = {.type = EV_KEY, .code = BTN_TOUCH, .value = 1};
    int commands[2], touch[2], saved = dup(STDIN_FILENO);

    assert(saved >= 0 && pipe(commands) == 0 && pipe(touch) == 0);
    assert(dup2(commands[0], STDIN_FILENO) >= 0);
    close(commands[0]);
    relay_init(&relay, &options);
    next_event = NO_EVENT;
    elapsed_ms = 300;
    relay.command = '0';
    relay.lease = RELAY_LEASE_SECONDS;
    relay.next_touch_scan = RELAY_SCAN_SECONDS;
    relay.touch_fd = touch[0];
    relay.wake_fd = touch[1];
    assert(write(touch[1], &contact, sizeof contact) == sizeof contact);
    assert(poll_events(&relay) == RELAY_EXIT_OK);
    assert(elapsed_ms == 300 && relay.touch_serial == 1);
    /* A contact report changes the report deadline, not the scan deadline. */
    relay.last_report = monotonic_now();
    assert(poll_events(&relay) == RELAY_EXIT_OK && elapsed_ms == 1000);
    relay.next_touch_scan += RELAY_SCAN_SECONDS;
    assert(poll_events(&relay) == RELAY_EXIT_OK && elapsed_ms == 1300);
    close_touch(&relay);
    close(commands[1]);
    assert(dup2(saved, STDIN_FILENO) >= 0);
    close(saved);
}

static void test_restricted_modes(void) {
    const struct {
        enum relay_mode mode;
        const char *commands;
        enum switch_event event;
        int at_ms, expected, events;
    } cases[] = {
        {RELAY_TOUCH_ONLY, "0w", FOLDED, 0, RELAY_EXIT_OK, 0},
        {RELAY_TOUCH_ONLY, "0", INTERRUPT, 350, RELAY_EXIT_OK, 0},
        {RELAY_TOUCH_ONLY, "1", FOLDED, 0, RELAY_EXIT_PROTOCOL, 0},
        {RELAY_SWITCH_ONLY, "", NO_EVENT, 0, RELAY_EXIT_OK, 0},
        {RELAY_SWITCH_ONLY, "0", NO_EVENT, 0, RELAY_EXIT_PROTOCOL, 0},
        {RELAY_SWITCH_ONLY, "1w", NO_EVENT, 0, RELAY_EXIT_PROTOCOL, 0},
        {RELAY_SWITCH_ONLY, "1", DISCONNECT, 0, RELAY_EXIT_OK, 0},
        {RELAY_SWITCH_ONLY, "1", DISCONNECT, 100, RELAY_EXIT_OK, 0},
        {RELAY_SWITCH_ONLY, "1", DISCONNECT, 500, RELAY_EXIT_OK, 2},
        {RELAY_SWITCH_ONLY, "1", INTERRUPT, 350, RELAY_EXIT_OK, 2},
        {RELAY_SWITCH_ONLY, "1", FOLDED, 0, RELAY_EXIT_OK, 0},
        {RELAY_SWITCH_ONLY, "1", UNFOLDED, 100, RELAY_EXIT_OK, 0},
        {RELAY_SWITCH_ONLY, "1", HINGE_ERROR, 100, RELAY_EXIT_HARDWARE, 0},
        {RELAY_SWITCH_ONLY, "1", FOLDED, 500, RELAY_EXIT_OK, 1},
        {RELAY_SWITCH_ONLY, "1", UNFOLDED, 500, RELAY_EXIT_OK, 2},
        {RELAY_SWITCH_ONLY, "1", HINGE_ERROR, 500, RELAY_EXIT_HARDWARE, 2},
        {RELAY_SWITCH_ONLY, "1\n1\n", NO_EVENT, 0, RELAY_EXIT_OK, 2},
        {RELAY_SWITCH_ONLY, "1", NO_UINPUT, 0, RELAY_EXIT_UINPUT, 0},
        {RELAY_SWITCH_ONLY, "1", WRITE_FAIL, 0, RELAY_EXIT_EMIT, 0},
    };
    int saved_in = dup(STDIN_FILENO), saved_out = dup(STDOUT_FILENO);

    assert(saved_in >= 0 && saved_out >= 0);
    switches[0] = 1UL << SW_TABLET_MODE;
    devices[0] = (struct device_info){.name = "Intel HID switches"};
    for (size_t i = 0; i < sizeof cases / sizeof cases[0]; i++) {
        struct options options = {.mode = cases[i].mode};
        int commands[2], reports[2], output[2];
        struct input_event events[6];
        char report[2048] = {0};
        size_t length = strlen(cases[i].commands);

        assert(pipe(commands) == 0 && pipe(reports) == 0 && pipe(output) == 0);
        assert(dup2(commands[0], STDIN_FILENO) >= 0);
        assert(dup2(reports[1], STDOUT_FILENO) >= 0);
        close(commands[0]);
        close(reports[1]);
        assert(write(commands[1], cases[i].commands, length) == (ssize_t)length);
        next_event = cases[i].event;
        event_ms = cases[i].at_ms;
        switch_fd = next_event == WRITE_FAIL ? output[0] : output[1];
        if (next_event == NO_UINPUT)
            switch_fd = -1;
        stopping = idle_waits = elapsed_ms = 0;
        created_ms = -1;
        panel_count = 0;
        panels[0] = (struct fake_panel){.readable = next_event != HINGE_ERROR, .identity = 1};
        off_panel = next_event == UNFOLDED ? 0 : -1;
        prop_queries = switch_queries = 0;
        assert(run_restricted(&options) == cases[i].expected);
        assert(grabs == 0);
        if (next_event == DISCONNECT || next_event == INTERRUPT)
            assert(elapsed_ms == event_ms);
        if (next_event == NO_EVENT && length && cases[i].expected == RELAY_EXIT_OK)
            assert(idle_waits == 4); /* Initial publication, two scans, expiry. */
        if (next_event == FOLDED && event_ms == 500)
            assert(elapsed_ms == RELAY_EVENT_DELAY_MILLISECONDS + 1000);
        if (next_event == NO_EVENT && cases[i].expected == RELAY_EXIT_OK)
            assert(elapsed_ms == RELAY_LEASE_SECONDS * 1000);
        if (!length || (event_ms == 0 && (next_event == FOLDED || next_event == DISCONNECT)))
            assert(created_ms == -1);
        fflush(stdout);
        assert(dup2(saved_in, STDIN_FILENO) >= 0 && dup2(saved_out, STDOUT_FILENO) >= 0);
        close(commands[1]);
        close(output[1]);
        assert(read(reports[0], report, sizeof report - 1) > 0);
        assert(read(output[0], events, sizeof events) ==
               (ssize_t)(cases[i].events * 2 * sizeof events[0]));
        if (options.mode == RELAY_TOUCH_ONLY) {
            assert(created_ms == -1 && !switch_queries);
            assert(!strstr(report, "\"tablet\":true"));
            if (next_event == FOLDED && cases[i].expected == RELAY_EXIT_OK) {
                assert(elapsed_ms == RELAY_LEASE_SECONDS * 1000);
                assert(idle_waits == 3); /* One wait per report including expiry. */
                assert(prop_queries && strstr(report, "\"request\":1"));
            }
        } else if (cases[i].events) {
            assert(!prop_queries);
            assert(created_ms >= 0 && elapsed_ms - created_ms >= RELAY_EVENT_DELAY_MILLISECONDS);
            assert(strstr(report, "\"kind\":\"applied\",\"hardware\":false,\"tablet\":true,"
                           "\"input_disabled\":false,\"physical\":false,\"error\":null,"
                           "\"request\":1,\"touch_serial\":0"));
            for (int j = 0; j < cases[i].events; j++) {
                struct input_event *pair = events + 2 * j;
                assert(pair[0].type == EV_SW && pair[0].code == SW_TABLET_MODE);
                assert(pair[0].value == (j == 0));
                assert(pair[1].type == EV_SYN && pair[1].code == SYN_REPORT);
            }
        } else {
            assert(!strstr(report, "\"kind\":\"applied\""));
        }
        close(output[0]);
        close(reports[0]);
    }
    close(saved_in);
    close(saved_out);
    off_panel = -1;
    switches[0] = 0;
}

int main(void) {
    test_discovery();
    test_keyboard_capabilities();
    test_touchpad_requires_known_indirect_input();
    test_touchscreen_requires_unambiguous_capabilities();
    test_contact();
    test_switch_replacement();
    test_input_preferences();
    test_switch_preferences();
    test_touch_interrupts_idle_wait();
    test_restricted_modes();
    puts("touch input C tests passed");
    return 0;
}
