/*
 * Privileged switch/input actuator for Panasonic 360-degree convertibles.
 *
 * The system service keeps a 3 s software lease alive by writing heartbeat
 * bytes to stdin.  The relay aggregates the physical SW_TABLET_MODE switch
 * with that software request and exposes exactly one switch-only uinput
 * device to the desktop. Hardware monitoring follows the real switch, with a
 * non-renewable two-second display handoff after its falling edge.
 *
 * stdin  (v4): '1' = software control, '0' = hardware monitoring; both refresh
 *              the existing 3 s lease. Newlines are ignored. EOF, lease expiry
 *              or an invalid byte releases. 'w' requests one contact-backed
 *              wake without refreshing the lease or changing the command.
 * --touch-only accepts only '0' heartbeats and 'w' requests. It never
 * opens a switch for control or grabs internal input.
 * --switch-only accepts only '1' heartbeats. It publishes a verified
 * folded boot until the native switch appears, without grabbing input.
 * stdout (v4): one JSON object per line, see common.h.
 */
#include "common.h"
#include "input.h"
#include "switch.h"
#include "uinput.h"

#include <linux/input.h>
#include <signal.h>
#include <sys/ioctl.h>
#include <sys/poll.h>
#include <sys/prctl.h>
#include <time.h>

#ifndef SW_TABLET_MODE
#define SW_TABLET_MODE 0x01
#endif

#define RELAY_ERROR_NONE 0
#define RELAY_ERROR_INPUT_GRAB 1

static volatile sig_atomic_t stopping;

static void handle_signal(int signal_number) {
    (void)signal_number;
    stopping = 1;
}

static double monotonic_now(void) {
    struct timespec value;

    if (clock_gettime(CLOCK_MONOTONIC, &value) < 0) {
        /* CLOCK_MONOTONIC cannot fail on Linux; keep the loop bounded anyway. */
        return 0.0;
    }
    return (double)value.tv_sec + (double)value.tv_nsec / 1e9;
}

static void sleep_milliseconds(int milliseconds) {
    struct timespec request;

    request.tv_sec = milliseconds / 1000;
    request.tv_nsec = (long)(milliseconds % 1000) * 1000000L;
    while (nanosleep(&request, &request) < 0 && errno == EINTR && !stopping) {
        /* Resume the remaining delay. */
    }
}

enum relay_mode { RELAY_NORMAL, RELAY_RECOVER, RELAY_TOUCH_ONLY, RELAY_SWITCH_ONLY };

struct options {
    enum relay_mode mode;
    const char *switch_name;
    const char *keyboard_name;
    const char *touchpad_name;
};

static int parse_options(int argc, char **argv, struct options *options) {
    int index;

    memset(options, 0, sizeof *options);
    if (argc > 1 && strcmp(argv[1], "--touch-only") == 0) {
        /* Repeating this flag is harmless. Mixing roles is not. */
        for (index = 2; index < argc; index++) {
            if (strcmp(argv[index], argv[1]) != 0)
                return -1;
        }
        options->mode = RELAY_TOUCH_ONLY;
        return 0;
    }
    if (argc == 2 && strcmp(argv[1], "--switch-only") == 0) {
        options->mode = RELAY_SWITCH_ONLY;
        return 0;
    }
    for (index = 1; index < argc; index++) {
        if (strcmp(argv[index], "--recover") == 0) {
            options->mode = RELAY_RECOVER;
        } else if (strcmp(argv[index], "--switch-name") == 0 && index + 1 < argc) {
            options->switch_name = argv[++index];
        } else if (strcmp(argv[index], "--keyboard-name") == 0 && index + 1 < argc) {
            options->keyboard_name = argv[++index];
        } else if (strcmp(argv[index], "--touchpad-name") == 0 && index + 1 < argc) {
            options->touchpad_name = argv[++index];
        } else {
            relay_log("unknown or incomplete argument %s", argv[index]);
            return -1;
        }
    }
    return 0;
}

/* --- JSON protocol (stdout, one object per line) -------------------------- */

static void emit_ready(int physical) {
    printf("{\"protocol\":%d,\"kind\":\"ready\",\"physical\":%s}\n",
           RELAY_PROTOCOL, physical ? "true" : "false");
}

static void emit_physical(int present) {
    printf("{\"protocol\":%d,\"kind\":\"physical\",\"present\":%s}\n",
           RELAY_PROTOCOL, present ? "true" : "false");
}

static void emit_released(int code) {
    printf("{\"protocol\":%d,\"kind\":\"released\",\"exit\":%d}\n",
           RELAY_PROTOCOL, code);
}

/* --- Relay state ---------------------------------------------------------- */

struct relay_state {
    struct options options;
    int virtual_fd;
    int monitor_fd;
    int physical;
    int hardware_state; /* 1 when the physical switch is ON, else 0 */
    int software;       /* set once the service refreshes the lease */
    int monitor;
    unsigned int request;
    unsigned char command;
    int handoff_armed;
    int handoff_active;
    double handoff_until;
    int output;         /* last value emitted through the virtual switch */
    int reported_hardware;
    int reported_physical;
    int reported_error;
    int reported_input;
    int reported_tablet;
    int reported_once;
    int input_error;
    int input_waiting;
    int attach_failures;
    int scan_failures;
    int release_requested;
    struct input_set inputs;
    double lease;
    double next_scan;
    double next_input;
    double last_report;
    int touch_fd;
    int wake_fd;
    int touch_desynchronized;
    unsigned int touch_serial;
    unsigned int touch_consumed;
    double last_touch;
    double next_touch_scan;
};

static void relay_init(struct relay_state *relay, const struct options *options) {
    memset(relay, 0, sizeof *relay);
    relay->options = *options;
    relay->virtual_fd = -1;
    relay->monitor_fd = -1;
    relay->touch_fd = -1;
    relay->wake_fd = -1;
    relay->hardware_state = 0;
    relay->output = -1;
    relay->reported_hardware = -1;
    relay->reported_physical = -1;
    relay->reported_error = -1;
    relay->reported_input = -1;
    relay->reported_tablet = -1;
    relay->input_error = RELAY_ERROR_NONE;
    relay->input_waiting = 0;
    input_init(&relay->inputs);
}

static int relay_tablet_state(const struct relay_state *relay) {
    if (relay->options.mode == RELAY_SWITCH_ONLY)
        return relay->output == 1;
    return relay->hardware_state || relay->software || relay->handoff_active;
}

static void update_handoff(struct relay_state *relay, double now) {
    relay->handoff_active = 0;
    if (!relay->monitor || !relay->physical || now >= relay->lease) {
        relay->handoff_armed = 0;
        relay->handoff_until = 0.0;
        return;
    }
    if (relay->hardware_state) {
        relay->handoff_armed = 1;
        relay->handoff_until = 0.0;
    } else if (relay->handoff_armed) {
        relay->handoff_armed = 0;
        relay->handoff_until = now + RELAY_HANDOFF_SECONDS;
        relay_log("hardware exit: holding desktop tablet state for at most 2 s");
    }
    relay->handoff_active = now < relay->handoff_until;
}

static int relay_input_disabled(const struct relay_state *relay) {
    return input_ready(&relay->inputs);
}

static void emit_applied(const struct relay_state *relay) {
    int desired = relay_tablet_state(relay);
    int input_disabled = relay_input_disabled(relay);
    int input_error = !input_disabled && (relay->software || relay->hardware_state) &&
                      relay->input_error == RELAY_ERROR_INPUT_GRAB;

    printf("{\"protocol\":%d,\"kind\":\"applied\",\"hardware\":%s,"
           "\"tablet\":%s,\"input_disabled\":%s,\"physical\":%s,"
           "\"error\":%s,\"request\":%u,\"touch_serial\":%u}\n",
           RELAY_PROTOCOL,
           relay->hardware_state ? "true" : "false",
           desired ? "true" : "false",
           input_disabled ? "true" : "false",
           relay->physical ? "true" : "false",
           input_error
                   ? "\"input-grab-failed\""
                   : "null", relay->request, relay->touch_serial);
}

static void emit_if_changed(struct relay_state *relay, double now) {
    if (relay->reported_once &&
        relay->reported_hardware == relay->hardware_state &&
        relay->reported_physical == relay->physical &&
        relay->reported_error == relay->input_error &&
        relay->reported_input == relay_input_disabled(relay) &&
        relay->reported_tablet == relay_tablet_state(relay) &&
        now - relay->last_report < RELAY_REPORT_SECONDS)
        return;
    emit_applied(relay);
    relay->reported_hardware = relay->hardware_state;
    relay->reported_physical = relay->physical;
    relay->reported_error = relay->input_error;
    relay->reported_input = relay_input_disabled(relay);
    relay->reported_tablet = relay_tablet_state(relay);
    relay->reported_once = 1;
    relay->last_report = now;
}

/* --- Physical switch ownership ------------------------------------------- */

static void close_monitor_fd(struct relay_state *relay) {
    if (relay->monitor_fd >= 0) {
        (void)ioctl(relay->monitor_fd, EVIOCGRAB, 0);
        close(relay->monitor_fd);
        relay->monitor_fd = -1;
    }
}

static void release_monitor(struct relay_state *relay, int announce) {
    close_monitor_fd(relay);
    relay->hardware_state = 0;
    relay->output = -1;
    relay->reported_hardware = -1;
    relay->reported_physical = -1;
    relay->reported_input = -1;
    relay->reported_once = 0;
    if (relay->physical) {
        relay->physical = 0;
        if (announce)
            emit_physical(0);
    }
}

static int attach_monitor(struct relay_state *relay, const struct switch_hardware *scan,
                          int announce) {
    int state;
    int candidate;

    candidate = switch_monitor(relay->options.switch_name);
    if (candidate < 0)
        return -1;
    if (!switch_matches(candidate, scan)) {
        close(candidate);
        return -1;
    }
    if (ioctl(candidate, EVIOCGRAB, 1) < 0) {
        relay_log_errno("cannot grab the physical tablet switch");
        close(candidate);
        return -1;
    }
    state = switch_read_state(candidate);
    if (state < 0) {
        (void)ioctl(candidate, EVIOCGRAB, 0);
        close(candidate);
        return -1;
    }
    relay->monitor_fd = candidate;
    relay->physical = 1;
    relay->hardware_state = state;
    relay->output = -1;
    relay->reported_hardware = -1;
    relay->reported_physical = -1;
    relay->reported_input = -1;
    relay->reported_once = 0;
    relay_log("attached to the physical tablet switch");
    if (announce)
        emit_physical(1);
    return 0;
}

/*
 * Choose the final virtual-switch state while the relay is shutting down.
 * A completed enumeration is authoritative: absence, ambiguity or a read
 * error must fail safe to OFF because leaving consumers in touch mode locks
 * the internal input devices.  If enumeration itself failed, the live monitor
 * state is the best evidence available; without either, emit OFF.
 */
static int relay_cleanup_state(int monitor_state, int scan_result,
                               const struct switch_hardware *scan) {
    if (scan_result == 0) {
        if (scan == NULL)
            return 0;
        if (scan->error == 0 && scan->present == 1 && scan->value >= 0)
            return scan->value == 1;
        return 0;
    }
    if (monitor_state >= 0)
        return monitor_state == 1;
    return 0;
}

static int read_cleanup_state(struct relay_state *relay) {
    struct switch_hardware hardware;
    int monitor_state = -1;
    int scan_result;

    if (relay->monitor_fd >= 0)
        monitor_state = switch_read_state(relay->monitor_fd);
    scan_result =
            switch_read_hardware(relay->options.switch_name, &hardware);
    if (scan_result != 0) {
        relay_log("cleanup: cannot enumerate the physical switch; %s",
                  monitor_state >= 0 ? "using the live monitor state"
                                     : "emitting OFF");
    } else if (hardware.error != 0) {
        relay_log("cleanup: physical switch is unreadable; emitting OFF");
    } else if (hardware.present > 1) {
        relay_log("cleanup: physical switch is ambiguous; emitting OFF");
    }
    return relay_cleanup_state(monitor_state, scan_result, &hardware);
}

/* Startup: the first enumeration already told us a switch is present.
 * One initial attempt plus RELAY_SWITCH_RETRY_LIMIT retries (6 attempts total,
 * matching the runtime "6 consecutive failures" limit). */
static int initial_attach(struct relay_state *relay) {
    int attempt;

    for (attempt = 0; attempt <= RELAY_SWITCH_RETRY_LIMIT; attempt++) {
        struct switch_hardware scan;

        if (switch_read_hardware(relay->options.switch_name, &scan) < 0 ||
            scan.error != 0 || scan.present > 1)
            return RELAY_EXIT_HARDWARE;
        if (scan.present == 0) {
            relay_log("physical tablet switch disappeared during startup");
            relay->hardware_state = 0;
            return RELAY_EXIT_OK;
        }
        if (attach_monitor(relay, &scan, 0) == 0)
            return RELAY_EXIT_OK;
        if (attempt < RELAY_SWITCH_RETRY_LIMIT)
            sleep_milliseconds(RELAY_ATTACH_RETRY_MILLISECONDS);
    }
    relay_log("physical tablet switch present but cannot be grabbed");
    return RELAY_EXIT_SWITCH;
}

/*
 * Periodic hotplug/revalidation check: enumerate the physical switches,
 * detach when the owned device changed, and attach when one appears.
 */
static int maintain_switch(struct relay_state *relay) {
    struct switch_hardware scan;

    if (switch_read_hardware(relay->options.switch_name, &scan) != 0) {
        if (relay->physical && relay->monitor_fd < 0)
            return RELAY_EXIT_HARDWARE;
        relay->scan_failures++;
        relay_log("physical tablet switch re-read failed (%d/%d)",
                  relay->scan_failures, RELAY_SWITCH_RETRY_LIMIT);
        if (relay->scan_failures > RELAY_SWITCH_RETRY_LIMIT)
            return RELAY_EXIT_HARDWARE;
        return RELAY_EXIT_OK;
    }
    relay->scan_failures = 0;
    /* Enumeration completed but the selected source cannot be trusted.
     * Continuing with the old monitor could acknowledge the wrong posture. */
    if (scan.error)
        return RELAY_EXIT_HARDWARE;
    if (scan.present > 1) {
        relay_log("multiple physical tablet switches found; refusing to guess");
        return RELAY_EXIT_HARDWARE;
    }
    if (relay->physical) {
        if (relay->monitor_fd >= 0 && switch_matches(relay->monitor_fd, &scan))
            return RELAY_EXIT_OK;
        /* A newly preferred device must be verified, grabbed and sampled
         * before the main loop can report or act on the new selection. */
        release_monitor(relay, scan.present == 0);
        if (scan.present == 0)
            return RELAY_EXIT_HARDWARE;
        if (attach_monitor(relay, &scan, 0) < 0)
            return RELAY_EXIT_SWITCH;
        relay->attach_failures = 0;
        return RELAY_EXIT_OK;
    }
    if (scan.present == 0) {
        relay->attach_failures = 0;
        relay->hardware_state = 0;
        return RELAY_EXIT_OK;
    }
    if (attach_monitor(relay, &scan, 1) == 0) {
        relay->attach_failures = 0;
        return RELAY_EXIT_OK;
    }
    relay->attach_failures++;
    if (relay->attach_failures > RELAY_SWITCH_RETRY_LIMIT) {
        relay_log("physical tablet switch present but cannot be grabbed");
        return RELAY_EXIT_SWITCH;
    }
    return RELAY_EXIT_OK;
}

/* --- Internal input grabbing ---------------------------------------------- */

static void maintain_input(struct relay_state *relay, double now) {
    int desired = relay->software || relay->hardware_state;
    int acquired;

    if (!desired) {
        input_release(&relay->inputs);
        relay->next_input = 0.0;
        relay->input_error = RELAY_ERROR_NONE;
        relay->input_waiting = 0;
        return;
    }
    if (input_ready(&relay->inputs)) {
        relay->input_waiting = 0;
        if (now >= relay->next_input) {
            relay->next_input = now + RELAY_INPUT_RECHECK_SECONDS;
            if (input_lost(&relay->inputs)) {
                relay_log("held internal input changed; releasing grabs");
                input_release(&relay->inputs);
                relay->input_error = RELAY_ERROR_INPUT_GRAB;
                relay->next_input = now + RELAY_INPUT_RETRY_SECONDS;
            }
        }
        return;
    }
    if (now < relay->next_input)
        return;
    relay->next_input = now + RELAY_INPUT_RETRY_SECONDS;
    acquired = input_acquire(&relay->inputs, relay->options.keyboard_name,
                             relay->options.touchpad_name);
    if (acquired == PPM_INPUT_ACQUIRE_BUSY) {
        if (!relay->input_waiting)
            relay_log("internal input is in use; waiting before grabbing");
        relay->input_waiting = 1;
        return;
    }
    relay->input_waiting = 0;
    if (acquired < 0) {
        if (relay->input_error != RELAY_ERROR_INPUT_GRAB)
            relay_log("cannot grab the internal keyboard/touchpad; retrying");
        relay->input_error = RELAY_ERROR_INPUT_GRAB;
    } else {
        relay_log("grabbed the internal keyboard and touchpad");
        relay->input_error = RELAY_ERROR_NONE;
    }
}

/* --- Main loop I/O -------------------------------------------------------- */

static void close_touch(struct relay_state *relay) {
    if (relay->touch_fd >= 0)
        close(relay->touch_fd);
    relay->touch_fd = -1;
    uinput_destroy(relay->wake_fd);
    relay->wake_fd = -1;
    relay->touch_desynchronized = 0;
    relay->touch_consumed = relay->touch_serial;
    relay->last_touch = 0.0;
}

static int touch_enabled(const struct relay_state *relay) {
    if (relay->options.mode == RELAY_TOUCH_ONLY)
        return relay->command == '0';
    return relay->software && !relay->hardware_state && relay_input_disabled(relay);
}

static void maintain_touch(struct relay_state *relay, double now) {
    int previous;

    if (!touch_enabled(relay)) {
        close_touch(relay);
        relay->next_touch_scan = 0.0;
        return;
    }
    if (now < relay->next_touch_scan)
        return;
    relay->next_touch_scan = now + RELAY_SCAN_SECONDS;
    previous = relay->touch_fd;
    relay->touch_fd = input_refresh_touchscreen(previous);
    if (previous != relay->touch_fd) {
        relay->touch_desynchronized = 0;
        relay->touch_consumed = relay->touch_serial;
        relay->last_touch = 0.0;
    }
    if (relay->touch_fd < 0) {
        close_touch(relay);
        return;
    }
    if (relay->wake_fd < 0)
        relay->wake_fd = uinput_create_wake();
}

static int relay_can_wake(const struct relay_state *relay, double now) {
    return touch_enabled(relay) &&
           !relay->release_requested && now < relay->lease &&
           relay->touch_fd >= 0 && relay->wake_fd >= 0 &&
           relay->touch_serial != relay->touch_consumed &&
           now >= relay->last_touch && now - relay->last_touch <= RELAY_TOUCH_SECONDS;
}

static void request_wake(struct relay_state *relay, double now) {
    if (!relay_can_wake(relay, now))
        return;
    relay->touch_consumed = relay->touch_serial;
    if (uinput_emit_wake(relay->wake_fd) < 0) {
        relay_log_errno("touch wake failed");
        close_touch(relay);
    }
}

static void handle_touch(struct relay_state *relay, short revents) {
    double now = monotonic_now();
    int contact;

    if ((revents & (POLLERR | POLLHUP | POLLNVAL)) != 0) {
        close_touch(relay);
        return;
    }
    contact = input_touch_activity(relay->touch_fd, &relay->touch_desynchronized);
    if (contact < 0) {
        close_touch(relay);
    } else if (contact && relay->wake_fd >= 0 &&
               (relay->touch_serial == 0 || now - relay->last_touch >= 0.5)) {
        relay->touch_serial++;
        if (relay->touch_serial == 0)
            relay->touch_serial = 1;
        relay->last_touch = now;
        relay->reported_once = 0;
    }
}

static void detach_switch(struct relay_state *relay) {
    relay_log("physical tablet switch went away; detaching");
    /* Keep the last published presence until the forced scan. A replacement
     * may already be registered when poll reports the old fd hung up. */
    close_monitor_fd(relay);
    relay->attach_failures = 0;
    relay->next_scan = 0.0;
}

static int handle_stdin(struct relay_state *relay, short revents) {
    enum relay_mode mode = relay->options.mode;
    char buffer[64];
    ssize_t length;
    ssize_t index;

    /* A dead owner's queued commands must not start a grab or wake the screen. */
    if ((revents & POLLIN) && !(revents & (POLLHUP | POLLERR | POLLNVAL))) {
        length = read(STDIN_FILENO, buffer, sizeof buffer);
        if (length < 0) {
            if (errno == EAGAIN || errno == EINTR)
                return RELAY_EXIT_OK;
            relay_log_errno("read stdin");
            return RELAY_EXIT_PROTOCOL;
        }
        if (length == 0) {
            relay_log("stdin closed; releasing");
            relay->release_requested = 1;
            return RELAY_EXIT_OK;
        }
        for (index = 0; index < length; index++) {
            unsigned char byte = (unsigned char)buffer[index];

            if (byte == '\n')
                continue;
            if (byte == 'w' && mode != RELAY_SWITCH_ONLY) {
                request_wake(relay, monotonic_now());
                continue;
            }
            if ((byte != '1' && byte != '0') || (mode == RELAY_SWITCH_ONLY && byte != '1') ||
                (mode == RELAY_TOUCH_ONLY && byte != '0')) {
                relay_log("invalid stdin byte 0x%02x", (unsigned int)byte);
                return RELAY_EXIT_PROTOCOL;
            }
            relay->lease = monotonic_now() + RELAY_LEASE_SECONDS;
            if (byte == relay->command)
                continue;
            relay->request++;
            relay->command = byte;
            relay->reported_once = 0;
            if (mode == RELAY_NORMAL) {
                relay->software = byte == '1';
                relay->monitor = byte == '0';
                if (relay->monitor)
                    relay->next_scan = 0.0; /* Discover a newly created switch now. */
                relay_log("control mode: %s (request=%u)",
                          relay->monitor ? "hardware" : "software", relay->request);
            }
        }
        return RELAY_EXIT_OK;
    }
    relay_log("stdin hangup; releasing");
    relay->release_requested = 1;
    return RELAY_EXIT_OK;
}

static void handle_monitor_event(struct relay_state *relay, short revents) {
    if (relay->monitor_fd < 0)
        return;
    if ((revents & POLLIN) != 0) {
        struct input_event events[16];
        ssize_t length = read(relay->monitor_fd, events, sizeof events);

        if (length < 0) {
            if (errno != EAGAIN && errno != EINTR) {
                detach_switch(relay);
                return;
            }
        } else if (length == 0) {
            detach_switch(relay);
            return;
        }
        /* Payload is ignored: the state is re-read with EVIOCGSW. */
    }
    if ((revents & (POLLERR | POLLHUP | POLLNVAL)) != 0)
        detach_switch(relay);
}

static void handle_input_event(struct relay_state *relay) {
    relay_log("held internal input went away; releasing grabs");
    input_release(&relay->inputs);
    relay->input_error = RELAY_ERROR_INPUT_GRAB;
    relay->next_input = monotonic_now() + RELAY_INPUT_RETRY_SECONDS;
}

static int poll_timeout(const struct relay_state *relay) {
    double deadline, milliseconds;
    int whole;

    /* Only the normal relay needs periodic live switch reads. Restricted
     * modes still wake immediately for commands, contacts and disconnects. */
    if (relay->options.mode == RELAY_NORMAL || !relay->command)
        return RELAY_POLL_MILLISECONDS;
    if (relay->options.mode == RELAY_TOUCH_ONLY) {
        deadline = relay->next_touch_scan;
        if (relay->last_report + RELAY_REPORT_SECONDS < deadline)
            deadline = relay->last_report + RELAY_REPORT_SECONDS;
    } else {
        deadline = relay->next_scan;
    }
    if (relay->lease < deadline)
        deadline = relay->lease;
    /* Account for time spent enumerating devices. Round up to avoid spinning
     * in the last fraction of a millisecond before a deadline. */
    milliseconds = deadline * 1000.0 - monotonic_now() * 1000.0;
    if (milliseconds <= 0.0)
        return 0;
    whole = (int)milliseconds;
    return whole + (whole < milliseconds);
}

static int poll_events(struct relay_state *relay) {
    /* poll ignores negative descriptors, so absent devices keep their slots. */
    enum { COMMAND, MONITOR, TOUCH, INPUTS, COUNT = INPUTS + PPM_INPUT_DEVICES };
    struct pollfd fds[COUNT] = {
        [COMMAND] = {.fd = STDIN_FILENO, .events = POLLIN},
        [MONITOR] = {.fd = relay->monitor_fd, .events = POLLIN},
        [TOUCH] = {.fd = relay->touch_fd, .events = POLLIN},
    };
    int slot, ready, timeout;

    /* Only detect lost inputs. Never request keyboard or touchpad data. */
    for (slot = 0; slot < PPM_INPUT_DEVICES; slot++)
        fds[INPUTS + slot].fd = relay->inputs.fds[slot];

    timeout = poll_timeout(relay);
    if (stopping)
        return RELAY_EXIT_OK;
    ready = poll(fds, COUNT, timeout);
    if (ready < 0) {
        if (errno == EINTR)
            return RELAY_EXIT_OK;
        relay_log_errno("poll");
        return RELAY_EXIT_POLL;
    }
    if (ready == 0)
        return RELAY_EXIT_OK;

    if (fds[COMMAND].revents)
        return handle_stdin(relay, fds[COMMAND].revents);
    if (fds[MONITOR].revents)
        handle_monitor_event(relay, fds[MONITOR].revents);
    for (slot = 0; slot < PPM_INPUT_DEVICES; slot++) {
        if (fds[INPUTS + slot].revents & (POLLERR | POLLHUP | POLLNVAL)) {
            handle_input_event(relay);
            break; /* Both grabs have been released. */
        }
    }
    if (fds[TOUCH].revents)
        handle_touch(relay, fds[TOUCH].revents);
    return RELAY_EXIT_OK;
}

/* --- Entry points --------------------------------------------------------- */

static int install_signal_handlers(void) {
    struct sigaction action;

    memset(&action, 0, sizeof action);
    action.sa_handler = handle_signal;
    sigemptyset(&action.sa_mask);
    action.sa_flags = 0;
    if (sigaction(SIGINT, &action, NULL) < 0 ||
        sigaction(SIGTERM, &action, NULL) < 0) {
        relay_log_errno("sigaction");
        return -1;
    }
    return 0;
}

static int run_recover(const struct options *options) {
    struct switch_hardware hardware;
    int final_state = 0;
    int virtual_fd;
    int result = RELAY_EXIT_OK;

    /*
     * Read the hardware once before UI_DEV_CREATE so the relay cannot
     * mistake its own output for physical state. Default to OFF when the
     * switch is missing, unreadable or ambiguous to clear stale tablet mode.
     */
    if (switch_read_hardware(options->switch_name, &hardware) != 0) {
        relay_log("recovery: cannot enumerate physical switches; emitting OFF");
    } else if (hardware.error != 0) {
        relay_log("recovery: physical switch unreadable; emitting OFF");
    } else if (hardware.present > 1) {
        relay_log("recovery: physical switch ambiguous; emitting OFF");
    } else if (hardware.present == 1 && hardware.value == 1) {
        final_state = 1;
    }

    virtual_fd = uinput_create_switch();
    if (virtual_fd < 0) {
        emit_released(RELAY_EXIT_UINPUT);
        return RELAY_EXIT_UINPUT;
    }
    /*
     * A new uinput switch starts OFF. Consumers may coalesce a second OFF,
     * leaving GNOME in tablet mode. Emit ON first to make the transition to
     * OFF observable. For a folded device the repeated ON is harmless.
     */
    if (uinput_emit_switch(virtual_fd, 1) < 0) {
        result = RELAY_EXIT_EMIT;
    } else {
        sleep_milliseconds(RELAY_RECOVER_TRANSITION_MILLISECONDS);
        if (uinput_emit_switch(virtual_fd, final_state) < 0) {
            result = RELAY_EXIT_EMIT;
        } else {
            sleep_milliseconds(RELAY_EVENT_DELAY_MILLISECONDS);
        }
    }
    uinput_destroy(virtual_fd);
    emit_released(result);
    return result;
}

/* A verified boot fold needs a temporary output only until the first native
 * switch appears, even if it reports the same posture. */
static int maintain_boot_switch(struct relay_state *relay, double now) {
    struct switch_hardware scan;

    if (relay->command != '1' || now < relay->next_scan)
        return RELAY_EXIT_OK;
    if (switch_read_hardware(NULL, &scan) != 0 || scan.error || scan.present > 1)
        return RELAY_EXIT_HARDWARE;
    if (scan.present || stopping || monotonic_now() >= relay->lease) {
        relay->release_requested = 1;
        return RELAY_EXIT_OK;
    }
    if (relay->virtual_fd < 0) {
        relay->virtual_fd = uinput_create_switch();
        if (relay->virtual_fd < 0)
            return RELAY_EXIT_UINPUT;
        /* Poll for EOF during desktop enumeration and recheck absence before ON. */
        relay->next_scan = monotonic_now() + RELAY_EVENT_DELAY_MILLISECONDS / 1000.0;
        return RELAY_EXIT_OK;
    }
    if (relay->output != 1 && uinput_emit_switch(relay->virtual_fd, 1) < 0)
        return RELAY_EXIT_EMIT;
    relay->output = 1;
    relay->next_scan = now + RELAY_SCAN_SECONDS;
    emit_if_changed(relay, now);
    return RELAY_EXIT_OK;
}

static int release_boot_switch(struct relay_state *relay, int result) {
    if (relay->virtual_fd < 0)
        return result;
    /* A short write might have sent ON without SYN_REPORT. Recheck the
     * native switch even then, so cleanup never overrides a real ON. */
    if ((relay->output == 1 || result == RELAY_EXIT_EMIT) && !read_cleanup_state(relay)) {
        if (uinput_emit_switch(relay->virtual_fd, 0) < 0)
            result = RELAY_EXIT_EMIT;
        sleep_milliseconds(RELAY_EVENT_DELAY_MILLISECONDS);
    }
    uinput_destroy(relay->virtual_fd);
    return result;
}

/* Neither mode may attach a switch monitor or grab internal input. */
static int run_restricted(const struct options *options) {
    struct relay_state relay;
    int result = RELAY_EXIT_OK;

    relay_init(&relay, options);
    if (install_signal_handlers() < 0)
        return RELAY_EXIT_USAGE;
    relay.lease = monotonic_now() + RELAY_LEASE_SECONDS;
    emit_ready(0);
    while (!stopping && !relay.release_requested) {
        double now = monotonic_now();
        if (now >= relay.lease)
            break;
        if (options->mode == RELAY_TOUCH_ONLY) {
            maintain_touch(&relay, now);
            emit_if_changed(&relay, now);
        } else {
            result = maintain_boot_switch(&relay, now);
            if (result != RELAY_EXIT_OK || relay.release_requested)
                break;
        }
        result = poll_events(&relay);
        if (result != RELAY_EXIT_OK)
            break;
    }
    if (options->mode == RELAY_TOUCH_ONLY)
        close_touch(&relay);
    else
        result = release_boot_switch(&relay, result);
    emit_released(result);
    return result;
}

static int run_relay(const struct options *options) {
    struct relay_state relay;
    struct switch_hardware hardware;
    int result = RELAY_EXIT_OK;
    int early;
    int final_state;

    relay_init(&relay, options);

    /* Hardware is enumerated before the virtual switch exists; every
     * discovery path also excludes the virtual device by identity. */
    if (switch_read_hardware(options->switch_name, &hardware) != 0 ||
        hardware.error != 0 || hardware.present > 1) {
        relay_log("physical tablet switch is unreadable or ambiguous");
        emit_released(RELAY_EXIT_HARDWARE);
        return RELAY_EXIT_HARDWARE;
    }
    relay.hardware_state =
            (hardware.present == 1 && hardware.value == 1) ? 1 : 0;

    if (install_signal_handlers() < 0) {
        emit_released(RELAY_EXIT_USAGE);
        return RELAY_EXIT_USAGE;
    }
    relay.virtual_fd = uinput_create_switch();
    if (relay.virtual_fd < 0) {
        emit_released(RELAY_EXIT_UINPUT);
        return RELAY_EXIT_UINPUT;
    }
    if (hardware.present == 1) {
        early = initial_attach(&relay);
        if (early != RELAY_EXIT_OK) {
            result = early;
            goto cleanup;
        }
    }

    relay.lease = monotonic_now() + RELAY_LEASE_SECONDS;
    relay.next_scan = monotonic_now();
    emit_ready(relay.physical != 0);

    while (!stopping) {
        double now = monotonic_now();
        int desired;

        if (relay.release_requested) {
            relay_log("release requested; shutting down");
            break;
        }
        if (now >= relay.lease) {
            relay_log("software lease expired; releasing");
            break;
        }
        if (now >= relay.next_scan) {
            relay.next_scan = now + RELAY_SCAN_SECONDS;
            result = maintain_switch(&relay);
            if (result != RELAY_EXIT_OK)
                break;
        }
        if (relay.monitor_fd >= 0) {
            int state = switch_read_state(relay.monitor_fd);
            if (state < 0) {
                result = RELAY_EXIT_HARDWARE;
                break;
            }
            relay.hardware_state = state;
        }
        if (relay.monitor && !relay.physical) {
            result = RELAY_EXIT_HARDWARE;
            break;
        }
        update_handoff(&relay, now);
        maintain_input(&relay, now);
        maintain_touch(&relay, now);

        desired = relay_tablet_state(&relay);
        if (relay.output != desired) {
            if (uinput_emit_switch(relay.virtual_fd, desired) < 0) {
                result = RELAY_EXIT_EMIT;
                break;
            }
            relay.output = desired;
        }
        emit_if_changed(&relay, now);

        result = poll_events(&relay);
        if (result != RELAY_EXIT_OK)
            break;
    }

cleanup:
    /*
     * Do not trust the event-loop cache here.  stdin EOF and a physical OFF
     * transition can be ready in the same poll cycle; poll processes stdin
     * first and exits before the monitor event/state is refreshed.  Re-read
     * the physical switch so a software release cannot leave the virtual
     * switch ON after the device has returned to laptop mode.
     */
    final_state = read_cleanup_state(&relay);
    close_touch(&relay);
    input_release(&relay.inputs);
    release_monitor(&relay, 0);
    if (relay.virtual_fd >= 0) {
        /* Leave the virtual switch in the physical state so GNOME does not
         * keep the software tablet mode after the device disappears. */
        if (relay.output != final_state &&
            uinput_emit_switch(relay.virtual_fd, final_state) < 0 &&
            result == RELAY_EXIT_OK)
            result = RELAY_EXIT_EMIT;
        sleep_milliseconds(RELAY_EVENT_DELAY_MILLISECONDS);
        uinput_destroy(relay.virtual_fd);
        relay.virtual_fd = -1;
    }
    emit_released(result);
    return result;
}

int main(int argc, char **argv) {
    struct options options;

    setbuf(stdout, NULL);
    if (parse_options(argc, argv, &options) < 0)
        return RELAY_EXIT_USAGE;
    if (geteuid() != 0) {
        relay_log("must run as root");
        return RELAY_EXIT_USAGE;
    }
    if (signal(SIGPIPE, SIG_IGN) == SIG_ERR) {
        relay_log_errno("signal SIGPIPE");
        return RELAY_EXIT_USAGE;
    }
    if (prctl(PR_SET_PDEATHSIG, SIGTERM) < 0)
        relay_log_errno("prctl(PR_SET_PDEATHSIG)");

    if (options.mode == RELAY_TOUCH_ONLY || options.mode == RELAY_SWITCH_ONLY)
        return run_restricted(&options);
    if (options.mode == RELAY_RECOVER)
        return run_recover(&options);
    return run_relay(&options);
}
