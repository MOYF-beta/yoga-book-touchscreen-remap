#!/usr/bin/env python3
"""
Touchscreen Virtual Device Remapper

Creates virtual touchscreen devices with unique vendor:product IDs so that
mutter/dconf can independently map each physical touchscreen to the correct
output display — without patching mutter source code.

How it works:
  1. Opens the physical touchscreen event devices directly via evdev
  2. Creates virtual uinput touchscreen devices with distinct USB IDs
  3. Forwards all touch events from physical → virtual device in real-time
  4. Optionally applies 180° rotation to coordinate values

Physical devices are expected to be ignored by libinput via udev rule
(LIBINPUT_IGNORE_DEVICE=1), so mutter only sees the virtual devices.

Example: Lenovo Yoga Book 9 (two touchscreens, same USB ID 17ef:6161)
  Physical Top    → Virtual 17ef:6162  (with 180° rotation)
  Physical Bottom → Virtual 17ef:6163  (no rotation)

dconf configuration for the virtual devices:
  dconf write /org/gnome/desktop/peripherals/touchscreens/17ef:6162/output \
    "['SDC', '0x4167', '0x00000000']"
  dconf write /org/gnome/desktop/peripherals/touchscreens/17ef:6163/output \
    "['SDC', '0x4182', '0x00000000']"
"""

import evdev
from evdev import ecodes as e
import select
import sys
import os
import signal
import logging
import argparse

log = logging.getLogger("touchscreen-remap")

# ──────────────────────────── Configuration ────────────────────────────
# Edit this section to match your hardware setup.

# Physical device name matching (str in device name → config key)
# For each key, define the match string and virtual device properties.
DEVICE_CONFIGS = {
    "top": {
        "name_match":    "Touchscreen Top",
        "virtual_name":  "Yoga Book 9 Touchscreen Top",
        "virtual_product": 0x6162,
        "rotate_180":    True,
    },
    "bottom": {
        "name_match":    "Touchscreen Bottom",
        "virtual_name":  "Yoga Book 9 Touchscreen Bottom",
        "virtual_product": 0x6163,
        "rotate_180":    False,
    },
}

VIRTUAL_VENDOR = 0x17ef   # Lenovo

# ────────────────────────── End of configuration ───────────────────────


def setup_logging(verbose: bool):
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def find_physical_devices() -> dict:
    """Scan /dev/input/event* and return matching devices keyed by config key."""
    devices: dict = {}
    for path in evdev.list_devices():
        try:
            dev = evdev.InputDevice(path)
        except (PermissionError, OSError) as exc:
            log.warning("Cannot open %s: %s", path, exc)
            continue

        for key, cfg in DEVICE_CONFIGS.items():
            if cfg["name_match"] in dev.name:
                devices[key] = dev
                log.info(
                    "Found %s: \"%s\" at %s  [%04x:%04x]",
                    key, dev.name, path,
                    dev.info.vendor, dev.info.product,
                )
                break
        else:
            dev.close()

    return devices


def _copy_abs_info(phys: evdev.InputDevice, code: int):
    """Return (code, AbsInfo) for the given axis, or None.

    evdev 1.9.3 + Python 3.14 reject tuple-form absinfo in UInput setup
    with EINVAL, so the AbsInfo namedtuple object must be used instead.

    Axes where min == max are skipped: libinput treats them as a kernel bug
    ("device has min == max on ABS_...") and refuses to process the device.
    """
    try:
        info = phys.absinfo(code)
        if info.min == info.max:
            return None
        return (code, info)
    except (KeyError, OSError):
        return None


def create_virtual_device(phys: evdev.InputDevice, name: str,
                          product: int) -> evdev.UInput:
    """Create a uinput virtual touchscreen cloning physical device capabilities."""

    # Essential axes for a modern multi-touch touchscreen (Type B)
    abs_codes = [
        e.ABS_X, e.ABS_Y,
        e.ABS_MT_POSITION_X, e.ABS_MT_POSITION_Y,
        e.ABS_MT_SLOT, e.ABS_MT_TRACKING_ID,
    ]
    # Optional but common MT axes
    for code in (e.ABS_MT_TOUCH_MAJOR, e.ABS_MT_TOUCH_MINOR,
                 e.ABS_MT_WIDTH_MAJOR, e.ABS_MT_WIDTH_MINOR,
                 e.ABS_MT_PRESSURE, e.ABS_MT_ORIENTATION):
        if code not in abs_codes:
            abs_codes.append(code)

    abs_list = []
    for code in abs_codes:
        info = _copy_abs_info(phys, code)
        if info:
            abs_list.append(info)

    capabilities = {
        e.EV_KEY: [e.BTN_TOUCH],
        e.EV_ABS: abs_list,
    }

    # Copy any other capabilities the physical device has (e.g. EV_MSC).
    # evdev returns (code, AbsInfo) tuples for EV_ABS and plain int codes for
    # every other type; both must be handled (int is not iterable, so the old
    # "[c for c, *_ in codes]" comprehension crashed on EV_MSC).
    phys_caps = phys.capabilities()
    for ev_type, codes in phys_caps.items():
        if ev_type in (e.EV_KEY, e.EV_ABS, e.EV_SYN):
            continue
        if not codes:
            continue
        capabilities[ev_type] = [
            c[0] if isinstance(c, tuple) else c for c in codes
        ]

    ui = evdev.UInput(
        name=name,
        vendor=VIRTUAL_VENDOR,
        product=product,
        version=phys.info.version,
        bustype=phys.info.bustype,
        input_props=[e.INPUT_PROP_DIRECT],
        events=capabilities,
    )
    log.info("  → Virtual device \"%s\" (%04x:%04x)", name,
             VIRTUAL_VENDOR, product)
    return ui


class DeviceForwarder:
    """Reads from a physical evdev device and writes to a virtual uinput device."""

    def __init__(self, phys: evdev.InputDevice, ui: evdev.UInput,
                 rotate_180: bool = False):
        self.phys = phys
        self.ui = ui
        self.rotate = rotate_180

        # Get display size for rotation
        self.max_x = 0
        self.max_y = 0
        try:
            self.max_x = phys.absinfo(e.ABS_X).max
            self.max_y = phys.absinfo(e.ABS_Y).max
        except (KeyError, OSError):
            pass

        if rotate_180:
            log.info("   180° rotation active  (max_x=%d, max_y=%d)",
                     self.max_x, self.max_y)

    def _transform(self, code: int, value: int) -> int:
        """Apply 180° rotation: x' = max - x, y' = max - y."""
        if not self.rotate:
            return value
        if code in (e.ABS_X, e.ABS_MT_POSITION_X):
            return self.max_x - value
        if code in (e.ABS_Y, e.ABS_MT_POSITION_Y):
            return self.max_y - value
        return value

    def forward_all(self) -> None:
        """Read all pending events from the physical device and forward them."""
        for event in self.phys.read():
            if event.type == e.EV_SYN:
                self.ui.write(e.EV_SYN, e.SYN_REPORT, event.value)
            elif event.type == e.EV_KEY and event.code == e.BTN_TOUCH:
                self.ui.write(e.EV_KEY, e.BTN_TOUCH, event.value)
            elif event.type == e.EV_ABS:
                self.ui.write(e.EV_ABS, event.code,
                              self._transform(event.code, event.value))
            else:
                # Forward other event types as-is (e.g. EV_MSC)
                self.ui.write(event.type, event.code, event.value)

    def close(self):
        self.ui.close()
        self.phys.close()


def main():
    parser = argparse.ArgumentParser(
        description="Touchscreen Virtual Device Remapper")
    parser.add_argument("-v", "--verbose", action="store_true",
                        help="Enable debug logging")
    args = parser.parse_args()
    setup_logging(args.verbose)

    log.info("=== Touchscreen Virtual Device Remapper ===")

    # 1. Find physical touchscreens
    physical = find_physical_devices()
    if not physical:
        log.error(
            "No matching physical touchscreen devices found. "
            "Check DEVICE_CONFIGS name_match values."
        )
        sys.exit(1)

    # 2. Create virtual devices and forwarders
    forwarders: dict[int, DeviceForwarder] = {}
    for key, cfg in DEVICE_CONFIGS.items():
        if key not in physical:
            log.warning("Config \"%s\" has no matching physical device, skipping", key)
            continue
        phys = physical[key]
        ui = create_virtual_device(phys, cfg["virtual_name"],
                                   cfg["virtual_product"])
        fw = DeviceForwarder(phys, ui, cfg["rotate_180"])
        forwarders[phys.fd] = fw

    if not forwarders:
        log.error("No forwarders were created. Exiting.")
        sys.exit(1)

    # 3. Signal handling for graceful shutdown
    running = True

    def handle_signal(sig, frame):
        nonlocal running
        log.info("Signal received, shutting down...")
        running = False

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    # 4. Main event loop: poll physical devices, forward to virtual
    log.info("Forwarding events (PID %d)...", os.getpid())
    try:
        while running:
            r, _w, _x = select.select(list(forwarders.keys()), [], [], 1.0)
            for fd in r:
                forwarders[fd].forward_all()
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        log.error("Unexpected error: %s", exc)
    finally:
        for fw in forwarders.values():
            fw.close()
        log.info("All devices closed. Goodbye.")


if __name__ == "__main__":
    main()
