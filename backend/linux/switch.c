/*
 * Physical tablet-mode switch discovery.
 *
 * A safe aggregation source contains EV_SW but no EV_KEY and exactly the
 * tablet switch bit: other switch devices may carry lid/power events and
 * grabbing those would suppress unrelated input.  The relay's own uinput
 * switch is excluded by its fixed name/phys so the program never reads its
 * own output as hardware.
 */
#include "switch.h"

#include <glob.h>
#include <linux/input.h>
#include <string.h>
#include <sys/ioctl.h>
#include <unistd.h>

#include "common.h"
#include "uinput.h"

#ifndef SW_TABLET_MODE
#define SW_TABLET_MODE 0x01
#endif

int switch_event_index(const char *path, int *index) {
    return relay_event_index(path, index);
}

enum switch_kind { UNREADABLE = -1, OTHER, DEDICATED, MIXED };

static enum switch_kind switch_candidate(int fd, char name[256]) {
    char phys[256] = {0};
    struct input_id id;
    unsigned char keys[(KEY_CNT + 7) / 8] = {0};
    size_t index;
    unsigned long types = 0;
    unsigned long switches = 0;

    if (ioctl(fd, EVIOCGBIT(0, sizeof types), &types) < 0)
        return UNREADABLE;
    if (!(types & (1UL << EV_SW)))
        return OTHER;
    if (ioctl(fd, EVIOCGBIT(EV_SW, sizeof switches), &switches) < 0)
        return UNREADABLE;
    if (!(switches & (1UL << SW_TABLET_MODE)))
        return OTHER;
    if (ioctl(fd, EVIOCGID, &id) < 0)
        return UNREADABLE;
    if (id.bustype == BUS_VIRTUAL)
        return OTHER;
    if (ioctl(fd, EVIOCGNAME(256), name) < 0 || !name[0])
        return UNREADABLE;
    name[255] = '\0';
    if (ioctl(fd, EVIOCGPHYS(sizeof phys), phys) < 0) {
        if (errno != ENOENT)
            return UNREADABLE;
        phys[0] = '\0';
    }
    phys[sizeof phys - 1] = '\0';
    if (uinput_is_own(name, phys))
        return OTHER;
    if (switches != (1UL << SW_TABLET_MODE) || (types & (1UL << EV_KEY)))
        return MIXED;
    if (ioctl(fd, EVIOCGBIT(EV_KEY, sizeof keys), keys) < 0)
        return UNREADABLE;
    for (index = 0; index < sizeof keys; index++) {
        if (keys[index])
            return MIXED;
    }
    return DEDICATED;
}

int switch_matches(int fd, const struct switch_hardware *scan) {
    struct stat node;
    char name[256] = {0};

    return scan->present == 1 && !scan->error && fstat(fd, &node) == 0 &&
           node.st_rdev == scan->device && node.st_ino == scan->inode &&
           switch_candidate(fd, name) == DEDICATED;
}

int switch_read_state(int fd) {
    unsigned long switches = 0;

    if (fd < 0)
        return -1;
    if (ioctl(fd, EVIOCGSW(sizeof switches), &switches) < 0)
        return -1;
    return (switches & (1UL << SW_TABLET_MODE)) != 0 ? 1 : 0;
}

/* Both discovery paths must select the same physical device. Return -1 for
 * an incomplete scan and 1 if only mixed nodes advertise the tablet bit.
 * Neither failure may trigger a fallback to another device. */
static int scan_switches(const char *wanted, struct relay_match *match) {
    glob_t paths = {0};
    size_t index;
    int mixed = 0;
    int returned = glob("/dev/input/event*", 0, NULL, &paths);

    if (returned == GLOB_NOMATCH)
        return 0;
    if (returned != 0)
        return -1;
    for (index = 0; index < paths.gl_pathc; index++) {
        const char *path = paths.gl_pathv[index];
        char name[256] = {0};
        int fd = relay_open_event_device(path);
        enum switch_kind candidate;

        if (fd < 0)
            goto failed;
        candidate = switch_candidate(fd, name);
        if (candidate == UNREADABLE ||
            (candidate == DEDICATED && !relay_identity_matches_sysfs(fd, path))) {
            close(fd);
            goto failed;
        }
        if (candidate == MIXED)
            mixed = 1;
        if (candidate == DEDICATED)
            relay_consider(match, fd, name, wanted);
        else
            close(fd);
    }
    globfree(&paths);
    return mixed && !match->count;

failed:
    globfree(&paths);
    if (match->fd >= 0)
        close(match->fd);
    return -1;
}

int switch_read_hardware(const char *wanted, struct switch_hardware *out) {
    struct relay_match match = {.fd = -1};
    struct stat node;
    int result;

    if (out == NULL)
        return -1;
    *out = (struct switch_hardware){.value = -1};
    result = scan_switches(wanted, &match);
    if (result != 0) {
        out->error = 1;
        return result < 0 ? -1 : 0;
    }
    out->present = match.count;
    if (match.count == 1) {
        if (fstat(match.fd, &node) == 0) {
            out->device = node.st_rdev;
            out->inode = node.st_ino;
            out->value = switch_read_state(match.fd);
        }
        out->error = out->value < 0;
    }
    if (match.fd >= 0)
        close(match.fd);
    return 0;
}

int switch_monitor(const char *wanted) {
    struct relay_match match = {.fd = -1};

    if (scan_switches(wanted, &match) < 0)
        return -1;
    if (match.count == 1 && switch_read_state(match.fd) >= 0)
        return match.fd;
    if (match.fd >= 0)
        close(match.fd);
    return -1;
}
