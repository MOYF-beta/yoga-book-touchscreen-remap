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

A lightweight systemd daemon that:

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
 │  LIBINPUT_IGNORE_DEVICE=1                           │
 │         │                                           │
 │    ┌────▼────┐   forward +   ┌───────────────────┐  │
 │    │ evdev   │   180° rotate │ Virtual Top       │  │
 │    │ grab    │ ───────────►  │ 17ef:6162         │──┼──► mutter → eDP-1
 │    └─────────┘               └───────────────────┘  │
 │                                                     │
 │  Physical Bottom (17ef:6161)                        │
 │  LIBINPUT_IGNORE_DEVICE=1                           │
 │         │                                           │
 │    ┌────▼────┐               ┌───────────────────┐  │
 │    │ evdev   │   forward     │ Virtual Bottom    │  │
 │    │ grab    │ ───────────►  │ 17ef:6163         │──┼──► mutter → eDP-2
 │    └─────────┘               └───────────────────┘  │
 └─────────────────────────────────────────────────────┘
```

## Requirements

- Linux with uinput kernel module support
- Python 3.10+
- `python-evdev` (Arch: `python-evdev`, pip: `evdev`)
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

Edit the `DEVICE_CONFIGS` dict at the top of
[`src/touchscreen-remap.py`](src/touchscreen-remap.py):

```python
DEVICE_CONFIGS = {
    "top": {
        "name_match":      "Touchscreen Top",        # substring of kernel name
        "virtual_name":    "Yoga Book 9 Touchscreen Top",
        "virtual_product": 0x6162,                   # must be unique
        "rotate_180":      True,                     # flip X/Y coordinates
    },
    "bottom": {
        "name_match":      "Touchscreen Bottom",
        "virtual_name":    "Yoga Book 9 Touchscreen Bottom",
        "virtual_product": 0x6163,
        "rotate_180":      False,
    },
}
VIRTUAL_VENDOR = 0x17ef   # used for all virtual devices
```

After changing configuration, redeploy and restart:

```bash
sudo cp src/touchscreen-remap.py /usr/local/bin/touchscreen-remap.py
sudo systemctl restart touchscreen-remap.service
```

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
an axis with zero range — libinput rejects it. Ensure
[`_copy_abs_info()`](src/touchscreen-remap.py) skips such axes.

## Repository Structure

```
yoga-book-touchscreen-remap/
├── src/
│   ├── touchscreen-remap.py    # Main daemon: grab + forward + rotate
│   └── touch-diagnostic.py     # Interactive GTK4 touch event diagnostic
├── systemd/
│   └── touchscreen-remap.service
├── udev/
│   └── 70-touchscreen-remap.rules   # LIBINPUT_IGNORE_DEVICE on physical devs
├── modules-load/
│   └── uinput.conf             # Load uinput kernel module at boot
├── scripts/
│   └── show-monitors.sh        # Print monitor connector/EDID IDs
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

2. **The daemon** uses `python-evdev` to:
   - Open each physical device and call `EVIOCGRAB` for exclusive access
   - Create a uinput virtual device that clones the physical device's
     capabilities — but with a **unique** `vendor:product` pair
   - Set `INPUT_PROP_DIRECT` so the device is recognized as a direct-touch
     screen (not a touchpad)
   - Forward events in real-time via a `select()` loop

3. **dconf mapping** maps each virtual device's unique ID to the correct
   monitor using GNOME's standard touchscreen settings.

### Key bugs fixed during development

| Bug | Cause | Fix |
|---|---|---|
| `TypeError: cannot unpack non-iterable int` | evdev returns `(code, AbsInfo)` tuples for `EV_ABS` but plain `int` for other types (e.g. `EV_MSC`) | Handle both: `c[0] if isinstance(c, tuple) else c` |
| `OSError: [Errno 22] Invalid argument` | `AbsInfo` passed as tuple instead of namedtuple in evdev 1.9+ / Python 3.14 | Pass `phys.absinfo(code)` object directly |
| libinput rejects device (`min == max on ABS_*`) | Virtual device advertised axes like `ABS_MT_TOUCH_MAJOR` with `min=max=0` from the physical device | Skip any axis where `info.min == info.max` in `_copy_abs_info()` |

## Uninstallation

```bash
./uninstall.sh
```

## License

GPL-2.0-or-later
