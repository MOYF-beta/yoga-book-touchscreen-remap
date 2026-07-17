// SPDX-License-Identifier: GPL-2.0-or-later
//
// Touchscreen Virtual Device Remapper (C++ version)
//
// Creates virtual touchscreen devices with unique vendor:product IDs so that
// mutter/dconf can independently map each physical touchscreen to the correct
// output display — without patching mutter source code.
//
// How it works:
//   1. Opens the physical touchscreen event devices directly via evdev
//   2. Grabs each physical device exclusively (EVIOCGRAB)
//   3. Creates virtual uinput touchscreen devices with distinct USB IDs
//   4. Forwards all touch events from physical → virtual device in real-time
//      using batch read()/write() for minimal latency
//   5. Optionally applies 180° rotation to coordinate values
//
// Build:  make
// Install: make install   (or see install.sh)

#include <cstdarg>
#include <cerrno>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <strings.h>  // strcasecmp

#include <dirent.h>
#include <fcntl.h>
#include <signal.h>
#include <sys/ioctl.h>
#include <sys/poll.h>
#include <unistd.h>

#include <linux/input.h>
#include <linux/uinput.h>

#include <array>
#include <string>
#include <vector>

// ──────────────────────────── Logging ────────────────────────────

static bool g_verbose = false;

static void log_msg(const char* level, const char* fmt, ...) {
    va_list ap;
    va_start(ap, fmt);

    time_t now = time(nullptr);
    struct tm tm_buf;
    struct tm* lt = localtime_r(&now, &tm_buf);
    char ts[32];
    strftime(ts, sizeof(ts), "%Y-%m-%d %H:%M:%S", lt);

    fprintf(stderr, "%s [%s] ", ts, level);
    vfprintf(stderr, fmt, ap);
    fputc('\n', stderr);
    fflush(stderr);

    va_end(ap);
}

#define LOG_INFO(...)  log_msg("INFO",  __VA_ARGS__)
#define LOG_WARN(...)  log_msg("WARN",  __VA_ARGS__)
#define LOG_ERROR(...) log_msg("ERROR", __VA_ARGS__)
#define LOG_DEBUG(...) do { if (g_verbose) log_msg("DEBUG", __VA_ARGS__); } while (0)

// ──────────────────────────── Configuration ────────────────────────────

struct DeviceConfig {
    std::string key;
    std::string name_match;
    std::string virtual_name;
    uint16_t    virtual_product = 0;
    bool        rotate_180 = false;
};

// Default configuration — matches the Lenovo Yoga Book 9 13IRU8.
// Can be overridden via config file (--config <path>).
static std::vector<DeviceConfig> g_configs = {
    {"top",    "Touchscreen Top",    "Yoga Book 9 Touchscreen Top",    0x6162, true},
    {"bottom", "Touchscreen Bottom", "Yoga Book 9 Touchscreen Bottom", 0x6163, false},
};

static uint16_t g_virtual_vendor = 0x17ef;  // Lenovo

// ──────────────────────────── Helpers ────────────────────────────

static bool test_bit(const unsigned long* bits, int nr) {
    return (bits[nr / (sizeof(long) * 8)] >> (nr % (sizeof(long) * 8))) & 1UL;
}

static std::string evio_name(int fd) {
    char buf[256] = {};
    if (ioctl(fd, EVIOCGNAME(sizeof(buf)), buf) < 0)
        return {};
    return std::string(buf);
}

// ──────────────────────────── Config File ────────────────────────────

// Minimal INI parser: [section] / key=value
// Lines starting with # or ; are comments.
static bool load_config(const std::string& path) {
    FILE* fp = fopen(path.c_str(), "r");
    if (!fp) {
        LOG_WARN("Cannot open config file %s: %s", path.c_str(), strerror(errno));
        return false;
    }

    DeviceConfig* cur = nullptr;
    std::string section;
    char line[512];

    while (fgets(line, sizeof(line), fp)) {
        // strip trailing newline
        size_t len = strlen(line);
        while (len > 0 && (line[len-1] == '\n' || line[len-1] == '\r'))
            line[--len] = '\0';

        // skip leading whitespace
        char* p = line;
        while (*p == ' ' || *p == '\t') p++;
        if (*p == '\0' || *p == '#' || *p == ';')
            continue;

        if (*p == '[') {
            char* end = strchr(p, ']');
            if (!end) continue;
            *end = '\0';
            section = p + 1;
            // Find or create a config for this section
            cur = nullptr;
            for (auto& c : g_configs) {
                if (c.key == section) { cur = &c; break; }
            }
            if (!cur) {
                g_configs.push_back({});
                cur = &g_configs.back();
                cur->key = section;
            }
            continue;
        }

        // key = value
        char* eq = strchr(p, '=');
        if (!eq) continue;
        *eq = '\0';
        char* key = p;
        char* val = eq + 1;
        // trim spaces
        while (*key == ' ' || *key == '\t') key++;
        char* kend = key + strlen(key);
        while (kend > key && (kend[-1] == ' ' || kend[-1] == '\t')) *--kend = '\0';
        while (*val == ' ' || *val == '\t') val++;
        char* vend = val + strlen(val);
        while (vend > val && (vend[-1] == ' ' || vend[-1] == '\t')) *--vend = '\0';

        if (section == "general") {
            if (strcmp(key, "virtual_vendor") == 0)
                g_virtual_vendor = (uint16_t)strtoul(val, nullptr, 0);
            continue;
        }

        if (!cur) continue;
        if      (strcmp(key, "name_match") == 0)     cur->name_match = val;
        else if (strcmp(key, "virtual_name") == 0)   cur->virtual_name = val;
        else if (strcmp(key, "virtual_product") == 0) cur->virtual_product = (uint16_t)strtoul(val, nullptr, 0);
        else if (strcmp(key, "rotate_180") == 0)
            cur->rotate_180 = (strcasecmp(val, "true") == 0 ||
                               strcasecmp(val, "1") == 0 ||
                               strcasecmp(val, "yes") == 0);
    }

    fclose(fp);
    LOG_INFO("Loaded config from %s", path.c_str());
    return true;
}

// ──────────────────────────── Device Discovery ────────────────────────────

// Scan /dev/input/event* and return {fd, name} for devices whose name
// contains any of the match strings. Caller owns the fds.
struct FoundDevice {
    int         fd;
    std::string name;
    std::string path;
};

static std::vector<FoundDevice> find_physical_devices() {
    std::vector<FoundDevice> result;

    DIR* dir = opendir("/dev/input");
    if (!dir) {
        LOG_ERROR("Cannot open /dev/input: %s", strerror(errno));
        return result;
    }

    for (struct dirent* ent; (ent = readdir(dir)) != nullptr; ) {
        if (strncmp(ent->d_name, "event", 5) != 0)
            continue;

        std::string path = std::string("/dev/input/") + ent->d_name;
        int fd = open(path.c_str(), O_RDWR | O_NONBLOCK);
        if (fd < 0) {
            LOG_WARN("Cannot open %s: %s", path.c_str(), strerror(errno));
            continue;
        }

        std::string name = evio_name(fd);
        if (name.empty()) {
            close(fd);
            continue;
        }

        for (const auto& cfg : g_configs) {
            if (!cfg.name_match.empty() &&
                name.find(cfg.name_match) != std::string::npos) {
                struct input_id id = {};
                ioctl(fd, EVIOCGID, &id);
                LOG_INFO("Found %s: \"%s\" at %s  [%04x:%04x]",
                         cfg.key.c_str(), name.c_str(), path.c_str(),
                         id.vendor, id.product);
                result.push_back({fd, name, path});
                goto next;  // match found, don't check other configs
            }
        }

        close(fd);  // no match
    next:;
    }

    closedir(dir);
    return result;
}

// ──────────────────────────── Physical Device ────────────────────────────

struct AbsAxis {
    int                code;
    struct input_absinfo info;
};

struct PhysDevice {
    int  fd = -1;
    std::string name;
    struct input_id id = {};
    std::vector<AbsAxis> abs_axes;           // axes with valid range (min != max)
    unsigned long ev_bits[(EV_CNT + sizeof(long)*8 - 1) / (sizeof(long)*8)] = {};
    unsigned long abs_bits[(ABS_CNT + sizeof(long)*8 - 1) / (sizeof(long)*8)] = {};
    unsigned long key_bits[(KEY_CNT + sizeof(long)*8 - 1) / (sizeof(long)*8)] = {};
    unsigned long msc_bits[(MSC_CNT + sizeof(long)*8 - 1) / (sizeof(long)*8)] = {};
    int max_x = 0;
    int max_y = 0;
};

static bool open_phys_device(FoundDevice& found, PhysDevice& dev) {
    dev.fd   = found.fd;
    dev.name = found.name;

    if (ioctl(dev.fd, EVIOCGID, &dev.id) < 0) {
        LOG_WARN("EVIOCGID failed on %s: %s", found.path.c_str(), strerror(errno));
        memset(&dev.id, 0, sizeof(dev.id));
    }

    // Read capability bitmaps
    ioctl(dev.fd, EVIOCGBIT(EV_SYN, sizeof(dev.ev_bits)),  dev.ev_bits);
    ioctl(dev.fd, EVIOCGBIT(EV_ABS, sizeof(dev.abs_bits)), dev.abs_bits);
    ioctl(dev.fd, EVIOCGBIT(EV_KEY, sizeof(dev.key_bits)), dev.key_bits);
    ioctl(dev.fd, EVIOCGBIT(EV_MSC, sizeof(dev.msc_bits)), dev.msc_bits);

    // Read ABS axis info, skip axes where min == max (libinput rejects them)
    for (int code = 0; code < ABS_CNT; ++code) {
        if (!test_bit(dev.abs_bits, code))
            continue;
        struct input_absinfo ai;
        if (ioctl(dev.fd, EVIOCGABS(code), &ai) < 0)
            continue;
        if (ai.minimum == ai.maximum) {
            LOG_DEBUG("  Skipping ABS_%d (min==max==%d)", code, ai.minimum);
            continue;
        }
        dev.abs_axes.push_back({code, ai});

        if (code == ABS_X)  dev.max_x = ai.maximum;
        if (code == ABS_Y)  dev.max_y = ai.maximum;
    }

    return true;
}

static bool grab_phys_device(int fd, const std::string& name) {
    if (ioctl(fd, EVIOCGRAB, 1) < 0) {
        LOG_WARN("EVIOCGRAB failed on \"%s\": %s — relying on udev LIBINPUT_IGNORE_DEVICE",
                 name.c_str(), strerror(errno));
        return false;
    }
    LOG_DEBUG("  Grabbed \"%s\" exclusively", name.c_str());
    return true;
}

static void ungrab_phys_device(int fd) {
    ioctl(fd, EVIOCGRAB, 0);
}

// ──────────────────────────── Virtual Device (uinput) ────────────────────────────

static int create_virtual_device(const PhysDevice& phys,
                                 const std::string& vname,
                                 uint16_t product) {
    int ufd = open("/dev/uinput", O_WRONLY | O_NONBLOCK);
    if (ufd < 0) {
        LOG_ERROR("Cannot open /dev/uinput: %s", strerror(errno));
        if (errno == EACCES)
            LOG_ERROR("Make sure the 'uinput' module is loaded and you have permission.");
        return -1;
    }

    // Enable event types
    if (ioctl(ufd, UI_SET_EVBIT, EV_SYN) < 0) goto setup_err;
    if (ioctl(ufd, UI_SET_EVBIT, EV_KEY) < 0) goto setup_err;
    if (ioctl(ufd, UI_SET_EVBIT, EV_ABS) < 0) goto setup_err;

    // Copy EV_MSC if physical device has it
    if (test_bit(phys.ev_bits, EV_MSC)) {
        if (ioctl(ufd, UI_SET_EVBIT, EV_MSC) < 0) goto setup_err;
        for (int code = 0; code < MSC_CNT; ++code) {
            if (test_bit(phys.msc_bits, code))
                ioctl(ufd, UI_SET_MSCBIT, code);
        }
    }

    // BTN_TOUCH (and any other keys the physical device has)
    if (test_bit(phys.key_bits, BTN_TOUCH))
        ioctl(ufd, UI_SET_KEYBIT, BTN_TOUCH);

    // ABS axes with their ranges
    for (const auto& ax : phys.abs_axes) {
        struct uinput_abs_setup as = {};
        as.code    = (uint16_t)ax.code;
        as.absinfo = ax.info;
        if (ioctl(ufd, UI_ABS_SETUP, &as) < 0) {
            LOG_WARN("UI_ABS_SETUP failed for ABS_%d: %s", ax.code, strerror(errno));
        }
    }

    // INPUT_PROP_DIRECT — marks as a direct touchscreen (not touchpad)
    if (ioctl(ufd, UI_SET_PROPBIT, INPUT_PROP_DIRECT) < 0)
        LOG_WARN("UI_SET_PROPBIT(INPUT_PROP_DIRECT) failed: %s", strerror(errno));

    // Device identity
    {
        struct uinput_setup us = {};
        us.id.bustype = phys.id.bustype ? phys.id.bustype : BUS_USB;
        us.id.vendor  = g_virtual_vendor;
        us.id.product = product;
        us.id.version = phys.id.version;
        strncpy(us.name, vname.c_str(), UINPUT_MAX_NAME_SIZE - 1);
        if (ioctl(ufd, UI_DEV_SETUP, &us) < 0) {
            LOG_ERROR("UI_DEV_SETUP failed: %s", strerror(errno));
            goto setup_err;
        }
    }

    if (ioctl(ufd, UI_DEV_CREATE) < 0) {
        LOG_ERROR("UI_DEV_CREATE failed: %s", strerror(errno));
        goto setup_err;
    }

    LOG_INFO("  → Virtual device \"%s\" (%04x:%04x)", vname.c_str(),
             g_virtual_vendor, product);
    return ufd;

setup_err:
    close(ufd);
    return -1;
}

static void destroy_virtual_device(int ufd) {
    if (ufd >= 0) {
        ioctl(ufd, UI_DEV_DESTROY);
        close(ufd);
    }
}

// ──────────────────────────── Forwarder ────────────────────────────

struct Forwarder {
    int  phys_fd = -1;
    int  virt_fd = -1;
    bool rotate  = false;
    int  max_x   = 0;
    int  max_y   = 0;

    // Batch buffer: read up to N events at once, transform in-place,
    // then write the entire batch in a single write() syscall.
    static constexpr int BATCH = 64;
    struct input_event buf[BATCH];

    void transform(struct input_event& ev) {
        if (!rotate || ev.type != EV_ABS)
            return;
        switch (ev.code) {
            case ABS_X:
            case ABS_MT_POSITION_X:
                ev.value = max_x - ev.value;
                break;
            case ABS_Y:
            case ABS_MT_POSITION_Y:
                ev.value = max_y - ev.value;
                break;
        }
    }

    // Returns false if the physical device is gone (should exit).
    bool forward_batch() {
        ssize_t n = read(phys_fd, buf, sizeof(buf));
        if (n < 0) {
            if (errno == EAGAIN || errno == EWOULDBLOCK)
                return true;   // nothing to read, fine
            if (errno == EINTR)
                return true;
            LOG_ERROR("read() on physical device failed: %s", strerror(errno));
            return false;
        }
        if (n == 0) {
            LOG_ERROR("Physical device returned EOF (disconnected?)");
            return false;
        }

        // n may not be a multiple of sizeof(input_event) if interrupted,
        // but in practice it always is on evdev.
        int count = (int)(n / sizeof(struct input_event));
        for (int i = 0; i < count; ++i)
            transform(buf[i]);

        // Write the entire batch in one syscall.
        ssize_t off = 0;
        while (off < n) {
            ssize_t w = write(virt_fd, (const char*)buf + off, n - off);
            if (w < 0) {
                if (errno == EINTR) continue;
                LOG_ERROR("write() to virtual device failed: %s", strerror(errno));
                return false;
            }
            off += w;
        }
        return true;
    }
};

// ──────────────────────────── Signal Handling ────────────────────────────

static volatile sig_atomic_t g_running = 1;

static void handle_signal(int sig) {
    (void)sig;
    g_running = 0;
}

// ──────────────────────────── Main ────────────────────────────

int main(int argc, char** argv) {
    std::string config_path;

    for (int i = 1; i < argc; ++i) {
        std::string arg = argv[i];
        if ((arg == "-v" || arg == "--verbose") )
            g_verbose = true;
        else if (arg == "--config" && i + 1 < argc)
            config_path = argv[++i];
        else if (arg == "--help" || arg == "-h") {
            printf("Usage: touchscreen-remap [OPTIONS]\n"
                   "\n"
                   "Touchscreen Virtual Device Remapper.\n"
                   "\n"
                   "Options:\n"
                   "  -v, --verbose       Enable debug logging\n"
                   "  --config <path>     Load configuration from file (INI format)\n"
                   "  -h, --help          Show this help\n");
            return 0;
        } else {
            fprintf(stderr, "Unknown option: %s\n", arg.c_str());
            return 1;
        }
    }

    LOG_INFO("=== Touchscreen Virtual Device Remapper (C++) ===");

    if (!config_path.empty())
        load_config(config_path);

    // 1. Find physical touchscreens
    auto found = find_physical_devices();
    if (found.empty()) {
        LOG_ERROR("No matching physical touchscreen devices found.");
        return 1;
    }

    // 2. Set up forwarders
    std::vector<Forwarder> forwarders;
    std::vector<PhysDevice> phys_devs;

    for (size_t i = 0; i < found.size(); ++i) {
        // Match this found device to a config by name
        const DeviceConfig* cfg = nullptr;
        for (const auto& c : g_configs) {
            if (!c.name_match.empty() &&
                found[i].name.find(c.name_match) != std::string::npos) {
                cfg = &c;
                break;
            }
        }
        if (!cfg) continue;

        PhysDevice pd;
        open_phys_device(found[i], pd);
        grab_phys_device(pd.fd, pd.name);
        phys_devs.push_back(std::move(pd));

        int vfd = create_virtual_device(phys_devs.back(), cfg->virtual_name,
                                        cfg->virtual_product);
        if (vfd < 0) {
            LOG_ERROR("Failed to create virtual device for %s", cfg->key.c_str());
            continue;
        }

        Forwarder fw;
        fw.phys_fd = phys_devs.back().fd;
        fw.virt_fd = vfd;
        fw.rotate  = cfg->rotate_180;
        fw.max_x   = phys_devs.back().max_x;
        fw.max_y   = phys_devs.back().max_y;

        if (fw.rotate)
            LOG_INFO("   180° rotation active  (max_x=%d, max_y=%d)", fw.max_x, fw.max_y);

        forwarders.push_back(std::move(fw));
    }

    if (forwarders.empty()) {
        LOG_ERROR("No forwarders were created. Exiting.");
        return 1;
    }

    // 3. Signal handling
    struct sigaction sa = {};
    sa.sa_handler = handle_signal;
    sigemptyset(&sa.sa_mask);
    sa.sa_flags = 0;
    sigaction(SIGINT,  &sa, nullptr);
    sigaction(SIGTERM, &sa, nullptr);

    // Ignore SIGPIPE (shouldn't happen with uinput but be safe)
    signal(SIGPIPE, SIG_IGN);

    // 4. Build pollfd array
    std::vector<struct pollfd> pfds;
    for (const auto& fw : forwarders) {
        struct pollfd pfd = {};
        pfd.fd = fw.phys_fd;
        pfd.events = POLLIN;
        pfds.push_back(pfd);
    }

    // 5. Main event loop
    LOG_INFO("Forwarding events (PID %d)...", (int)getpid());

    while (g_running) {
        int ret = poll(pfds.data(), pfds.size(), 1000);  // 1s timeout
        if (ret < 0) {
            if (errno == EINTR)
                continue;
            LOG_ERROR("poll() failed: %s", strerror(errno));
            break;
        }
        if (ret == 0)
            continue;  // timeout, loop back to check g_running

        for (size_t i = 0; i < pfds.size(); ++i) {
            if (pfds[i].revents & (POLLERR | POLLHUP | POLLNVAL)) {
                LOG_ERROR("Device fd %d error/hangup", pfds[i].fd);
                g_running = 0;
                break;
            }
            if (pfds[i].revents & POLLIN) {
                if (!forwarders[i].forward_batch()) {
                    g_running = 0;
                    break;
                }
            }
        }
    }

    // 6. Cleanup
    LOG_INFO("Shutting down...");
    for (auto& fw : forwarders) {
        destroy_virtual_device(fw.virt_fd);
        ungrab_phys_device(fw.phys_fd);
        close(fw.phys_fd);
    }

    LOG_INFO("All devices closed. Goodbye.");
    return 0;
}
