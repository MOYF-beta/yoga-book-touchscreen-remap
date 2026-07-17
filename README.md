# Yoga Book Touchscreen Remap

Dual-touchscreen mapping fix for **Lenovo Yoga Book 9 13IRU8** (and similar
dual-screen devices) on GNOME Wayland — **no mutter patch required**.

## The Problem

The Yoga Book 9 has two touchscreens that share the **same USB vendor:product
ID** (`17ef:6161`):

| Device Name | Event Node | Display |
|---|---|---|
| INGENIC Gadget Serial and keyboard Touchscreen **Top** | event4 | eDP-1 |
| INGENIC Gadget Serial and keyboard Touchscreen **Bottom** | event5 | eDP-2 |

GNOME/mutter identifies touchscreen devices by `vendor:product` alone. Since
both panels have identical IDs, mutter cannot distinguish them — both get mapped
to the same display. Additionally, the top screen is physically installed
upside-down, requiring 180° coordinate rotation.

## The Solution

A lightweight C++ systemd daemon that:

1. **Grabs** the physical touchscreen event devices (so libinput/mutter stops
   receiving them directly)
2. Creates **virtual uinput** touchscreen devices with **unique** USB IDs
   (`17ef:6162`, `17ef:6163`)
3. Forwards all touch events in real-time from physical → virtual
4. Applies **180° rotation** to the top screen if needed

GNOME then sees two distinct virtual touchscreens that can be independently
mapped to the correct monitors via standard `dconf` settings.

```
 ┌─────────────────────────────────────────────────────┐
 │  Physical Top (17ef:6161)                           │
 │  EVIOCGRAB (exclusive)                              │
 │         │                                           │
 │    ┌────▼────┐   forward +   ┌───────────────────┐  │
 │    │ evdev   │   180° rotate │ Virtual Top       │  │
 │    │ grab    │ ───────────►  │ 17ef:6162         │──┼──► mutter → eDP-1
 │    └─────────┘               └───────────────────┘  │
 │                                                     │
 │  Physical Bottom (17ef:6161)                        │
 │  EVIOCGRAB (exclusive)                              │
 │         │                                           │
 │    ┌────▼────┐               ┌───────────────────┐  │
 │    │ evdev   │   forward     │ Virtual Bottom    │  │
 │    │ grab    │ ───────────►  │ 17ef:6163         │──┼──► mutter → eDP-2
 │    └─────────┘               └───────────────────┘  │
 └─────────────────────────────────────────────────────┘
```

## Requirements

- Linux with uinput kernel module support
- C++17 compatible compiler (g++ or clang++)
- systemd
- GNOME on Wayland (tested with mutter 49–50)

## Installation

```bash
git clone https://github.com/YOUR_USERNAME/yoga-book-touchscreen-remap.git
cd yoga-book-touchscreen-remap
./install.sh
```

Then write the dconf mappings for the virtual devices:

```bash
# Top screen → eDP-1 (vendor SDC, product 0x4167)
dconf write /org/gnome/desktop/peripherals/touchscreens/17ef:6162/output \
  "['SDC', '0x4167', '0x00000000']"

# Bottom screen → eDP-2 (vendor SDC, product 0x4182)
dconf write /org/gnome/desktop/peripherals/touchscreens/17ef:6163/output \
  "['SDC', '0x4182', '0x00000000']"
```

> **Find your monitor IDs:** Run `./scripts/show-monitors.sh` or
> `gdbus call --session --dest org.gnome.Mutter.DisplayConfig ...`

**Log out and back in** (or reboot) for gnome-shell to detect the virtual
devices cleanly.

## Configuration

Edit `/etc/touchscreen-remap.conf` (INI format):

```ini
[general]
virtual_vendor = 0x17ef       # Used for all virtual devices

[top]
name_match      = Touchscreen Top
virtual_name    = Yoga Book 9 Touchscreen Top
virtual_product = 0x6162      # Must be unique
rotate_180      = true

[bottom]
name_match      = Touchscreen Bottom
virtual_name    = Yoga Book 9 Touchscreen Bottom
virtual_product = 0x6163
rotate_180      = false
```

After changing configuration, restart:

```bash
sudo systemctl restart touchscreen-remap.service
```

A sample config is available at
[touchscreen-remap.conf.example](touchscreen-remap.conf.example).

## Diagnostics

### Interactive test

```bash
python3 src/touch-diagnostic.py --monitor 0
```

Opens a fullscreen window with target circles. Touch them and watch the
terminal output to see where events appear (or don't):

| Output | Meaning |
|---|---|
| `[RAW phys]` | Events from physical device (proves hardware works) |
| `[RAW virt]` | Events on virtual device (proves forwarder works) |
| `[GTK]` | Events delivered to GTK4 (proves mutter processes touch) |

### Service logs

```bash
journalctl -u touchscreen-remap.service -f
```

### Check libinput errors

```bash
journalctl -b /usr/bin/gnome-shell | grep -i 'libinput error'
```

If you see `device has min == max on ABS_*`, the virtual device is advertising
an axis with zero range — libinput rejects it. The C++ daemon automatically
skips such axes (same fix as the original Python version).

## Repository Structure

```
yoga-book-touchscreen-remap/
├── Makefile                          # Build system
├── src/
│   ├── touchscreen-remap.cpp         # Main daemon: grab + forward + rotate (C++)
│   └── touch-diagnostic.py           # Interactive GTK4 touch event diagnostic
├── systemd/
│   └── touchscreen-remap.service
├── udev/
│   └── 70-touchscreen-remap.rules    # LIBINPUT_IGNORE_DEVICE on physical devs
├── modules-load/
│   └── uinput.conf                   # Load uinput kernel module at boot
├── scripts/
│   └── show-monitors.sh              # Print monitor connector/EDID IDs
├── touchscreen-remap.conf.example    # Example configuration file
├── install.sh
├── uninstall.sh
├── LICENSE
└── README.md
```

## How It Works (Technical Details)

### Why not patch mutter?

The previous approach patched mutter's `meta-input-mapper.c` and
`meta-input-settings.c` to disambiguate devices by name suffix. This required
rebuilding mutter on every GNOME update and maintaining an `IgnorePkg` in
`pacman.conf`.

### The virtual device approach

1. **udev rule** sets `LIBINPUT_IGNORE_DEVICE=1` on the physical touchscreens,
   so libinput (and therefore mutter) never processes them.

2. **The daemon** (C++17, zero external dependencies) does:
   - Opens each physical device, reads its capabilities via `EVIOCG*` ioctls,
     and grabs it exclusively with `EVIOCGRAB`
   - Creates a uinput virtual device via `/dev/uinput` — sets up its identity
     with `UI_DEV_SETUP`, copies absolute axis ranges with `UI_ABS_SETUP`,
     enables `INPUT_PROP_DIRECT`, then calls `UI_DEV_CREATE`
   - Forwards events using a `poll()`-based event loop, with a key performance
     optimization: **batch I/O** — reads up to 64 events at once, transforms
     coordinates in-place for 180° rotation if needed, then writes the entire
     batch in a single `write()` syscall, preserving original kernel timestamps

3. **dconf mapping** maps each virtual device's unique ID to the correct
   monitor using GNOME's standard touchscreen settings.

### Key design decisions

| Choice | Rationale |
|---|---|
| **Raw ioctl** over libevdev wrapper | Zero dependencies, maximum control over batch I/O; libevdev wraps individual events, defeating the batch optimization |
| **C++17** over Rust | Rust toolchain may not be available on all targets; C++ is universally available on Linux and produces equally performant code |
| **INI config** over editing source | Compiled binaries can't be edited in place; separated configuration from code |
| **batch read/write** | Reading 64 events at once and writing them as one buffer reduces syscall overhead by 10–60× under load vs. per-event I/O |

### What changed from the original Python version

| Aspect | Python | C++ |
|---|---|---|
| Event forwarding | Per-event `write()` syscall | Batch `write()` — up to 64 events per syscall |
| Timestamps | Reconstructed with `time.time()` | Original kernel timestamps preserved |
| Device grabbing | Relied solely on udev `LIBINPUT_IGNORE_DEVICE` | `EVIOCGRAB` for exclusive access + udev rule |
| Configuration | Edit Python source dict | `/etc/touchscreen-remap.conf` (INI) |
| Dependencies | Python + `python-evdev` | None (only libc + kernel headers) |
| Startup time | ~50–200ms (interpreter + import) | < 1ms (native binary) |
| Binary size | — | 40 KB |
| Memory (runtime) | ~8–15 MB (Python + evdev C ext) | ~350 KB |

### Key bugs fixed during development

| Bug | Cause | Fix |
|---|---|---|
| libinput rejects device (`min == max on ABS_*`) | Virtual device advertised axes like `ABS_MT_TOUCH_MAJOR` with `min=max=0` from the physical device | Skip any axis where `info.minimum == info.maximum` |

## Uninstallation

```bash
./uninstall.sh
```

## License

GPL-2.0-or-later
