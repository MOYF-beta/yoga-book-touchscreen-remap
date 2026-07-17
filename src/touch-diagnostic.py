#!/usr/bin/env python3
"""
touch-diagnostic — 交互式触屏诊断工具

在一个全屏 GTK4 窗口上显示触摸目标点（四角+中心），
同时后台监控物理和虚拟设备的原始 evdev 事件。

输出三类信息，帮助定位问题发生在哪一层：
  [RAW phys]   物理设备原始事件 (event4/event5)
  [RAW virt]   虚拟设备原始事件 (event18/event19 或自动检测)
  [GTK]        GTK4/mutter 投递的触摸事件 (证明 mutter 是否处理了设备)

用法:
  python3 touch-diagnostic.py             # 默认全屏主显示器
  python3 touch-diagnostic.py --monitor 1 # 指定显示器(0=上屏,1=下屏)
  python3 touch-diagnostic.py --timeout 60
"""

import argparse
import signal
import sys
import threading
import time
import queue
from collections import deque

import evdev
from evdev import ecodes as e

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gtk, Gdk, GLib

# ───────────────────────── 配置 ─────────────────────────

PHYS_MATCH = ["Touchscreen Top", "Touchscreen Bottom"]
VIRT_MATCH = ["Yoga Book 9 Touchscreen"]

# 原始事件节流：同一轴在 N ms 内只报告一次，避免刷屏
RAW_THROTTLE_MS = 200

# ────────────────────── evdev 后台监控 ──────────────────

log_queue: queue.Queue = queue.Queue(maxsize=5000)


def log_msg(tag: str, msg: str):
    """线程安全的日志投递，同时输出到 stdout。"""
    print(f"[{tag}] {msg}", flush=True)
    try:
        log_queue.put_nowait((tag, msg))
    except queue.Full:
        pass


def find_devices():
    """返回 {label: evdev.InputDevice}，区分物理和虚拟。"""
    result = {}
    for path in evdev.list_devices():
        try:
            dev = evdev.InputDevice(path)
        except OSError:
            continue
        name = dev.name
        is_virt = any(m in name for m in VIRT_MATCH)
        is_phys = any(m in name for m in PHYS_MATCH) and not is_virt
        if is_virt:
            label = f"RAW virt:{dev.path}:{name}"
            result[label] = dev
        elif is_phys:
            label = f"RAW phys:{dev.path}:{name}"
            result[label] = dev
    return result


def evdev_monitor_thread(label: str, dev: evdev.InputDevice, stop_flag):
    """后台线程：读取原始 evdev 事件并投递到日志队列。"""
    last_report = {}  # axis_code -> timestamp
    try:
        while not stop_flag["stop"]:
            r, _, _ = __import__("select").select([dev.fd], [], [], 0.3)
            if not r:
                continue
            for ev in dev.read():
                if ev.type == e.EV_SYN:
                    if ev.code == e.SYN_REPORT:
                        log_msg(label, "── SYN_REPORT ──")
                    continue
                if ev.type == e.EV_KEY and ev.code == e.BTN_TOUCH:
                    log_msg(label, f"BTN_TOUCH={'DOWN' if ev.value else 'UP'}")
                    continue
                if ev.type == e.EV_ABS:
                    # 节流
                    now_ms = time.monotonic() * 1000
                    key = ev.code
                    if key in last_report and now_ms - last_report[key] < RAW_THROTTLE_MS:
                        continue
                    last_report[key] = now_ms
                    axis_name = e.ABS[ev.code] if hasattr(e, "ABS") else f"ABS_{ev.code}"
                    try:
                        axis_name = e.ABS[ev.code].name
                    except Exception:
                        axis_name = f"{ev.code}"
                    log_msg(label, f"ABS {axis_name} = {ev.value}")
                elif ev.type == e.EV_MSC:
                    log_msg(label, f"MSC {ev.code} = {ev.value}")
                else:
                    log_msg(label, f"type={ev.type} code={ev.code} val={ev.value}")
    except OSError as ex:
        log_msg(label, f"[monitor error: {ex}]")
    except Exception as ex:
        log_msg(label, f"[monitor exception: {ex}]")


# ────────────────────── GTK 诊断窗口 ────────────────────

class TouchDiagnosticWindow(Gtk.ApplicationWindow):
    def __init__(self, app, monitor_idx=0, timeout=0):
        super().__init__(application=app, title="Touch Diagnostic")
        self.monitor_idx = monitor_idx
        self.timeout = timeout
        self.touch_count = 0
        self.start_time = time.monotonic()

        # 事件接收掩码：触摸 + 按键
        self.set_can_focus(True)

        # 全屏到指定显示器
        display = Gdk.Display.get_default()
        monitors = display.get_monitors()
        n = monitors.get_n_items()
        if monitor_idx < n:
            monitor = monitors.get_item(monitor_idx)
            self.fullscreen_on_monitor(monitor)

        # 主绘图区域
        self.drawing_area = Gtk.DrawingArea()
        self.drawing_area.set_draw_func(self._draw_func, None)
        self.drawing_area.set_hexpand(True)
        self.drawing_area.set_vexpand(True)

        # 事件控制器：Legacy（捕获所有事件，包括触摸）
        self.legacy_ctrl = Gtk.EventControllerLegacy.new()
        self.legacy_ctrl.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        self.legacy_ctrl.connect("event", self._on_legacy_event)
        self.drawing_area.add_controller(self.legacy_ctrl)

        # 事件控制器：鼠标点击（作为参考）
        self.click_ctrl = Gtk.GestureClick.new()
        self.click_ctrl.connect("pressed", self._on_click)
        self.drawing_area.add_controller(self.click_ctrl)

        # 键盘退出
        self.key_ctrl = Gtk.EventControllerKey.new()
        self.key_ctrl.connect("key-pressed", self._on_key)
        self.add_controller(self.key_ctrl)

        # 触摸状态记录（用于绘制）
        self.active_touches = {}  # sequence -> (x, y)

        # 布局：上方绘图区，下方日志
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.append(self.drawing_area)

        self.log_label = Gtk.Label(label="[等待触摸...]")
        self.log_label.set_wrap(True)
        self.log_label.set_xalign(0)
        self.log_label.set_margin_start(12)
        self.log_label.set_margin_end(12)
        self.log_label.add_css_class("monospace")
        self.log_label.set_size_request(-1, 200)

        scroll = Gtk.ScrolledWindow()
        scroll.set_child(self.log_label)
        scroll.set_size_request(-1, 200)
        box.append(scroll)

        self.set_child(box)
        self.set_default_size(800, 600)

        # 后台日志刷新
        self._log_lines = deque(maxlen=40)
        GLib.timeout_add(50, self._flush_logs)

        # 超时自动关闭
        if timeout > 0:
            GLib.timeout_add(timeout * 1000, lambda: app.quit())

    def _draw_func(self, area, cr, w, h, data):
        """绘制触摸目标点 + 当前触摸位置。"""
        # 背景
        cr.set_source_rgba(0.1, 0.1, 0.15, 1.0)
        cr.paint()

        # 四角 + 中心目标
        targets = [
            (w * 0.15, h * 0.15, "TL"),
            (w * 0.85, h * 0.15, "TR"),
            (w * 0.15, h * 0.85, "BL"),
            (w * 0.85, h * 0.85, "BR"),
            (w * 0.5, h * 0.5, "C"),
        ]
        for tx, ty, label in targets:
            # 外圈
            cr.set_source_rgba(0.3, 0.6, 1.0, 0.4)
            cr.arc(tx, ty, 40, 0, 2 * 3.14159)
            cr.fill()
            # 内圈
            cr.set_source_rgba(0.5, 0.8, 1.0, 0.8)
            cr.arc(tx, ty, 15, 0, 2 * 3.14159)
            cr.fill()
            # 标签
            cr.set_source_rgba(1, 1, 1, 0.9)
            cr.move_to(tx - 8, ty + 5)
            cr.show_text(label)

        # 标题
        cr.set_source_rgba(0.9, 0.9, 0.9, 0.8)
        cr.move_to(20, 30)
        cr.show_text(f"Touch Diagnostic  |  Monitor {self.monitor_idx}  |  Touch targets to test")
        cr.move_to(20, 50)
        elapsed = time.monotonic() - self.start_time
        cr.show_text(f"Touch events received: {self.touch_count}  |  Elapsed: {elapsed:.0f}s  |  Press ESC to quit")

        # 活跃触摸点
        for seq, (x, y) in self.active_touches.items():
            cr.set_source_rgba(1.0, 0.3, 0.3, 0.7)
            cr.arc(x, y, 30, 0, 2 * 3.14159)
            cr.fill()
            cr.set_source_rgba(1, 1, 1, 1)
            cr.move_to(x - 20, y - 35)
            cr.show_text(f"({x:.0f}, {y:.0f})")

    # ─── GTK 触摸事件（通过 EventControllerLegacy）───

    def _on_legacy_event(self, ctrl, ev):
        """捕获所有事件，过滤触摸事件。"""
        try:
            ev_type = ev.get_event_type()
        except Exception:
            return False

        touch_types = {
            Gdk.EventType.TOUCH_BEGIN,
            Gdk.EventType.TOUCH_UPDATE,
            Gdk.EventType.TOUCH_END,
            Gdk.EventType.TOUCH_CANCEL,
        }

        if ev_type not in touch_types:
            return False

        # 获取坐标
        try:
            ok, x, y = ev.get_position()
        except Exception:
            x, y = -1.0, -1.0

        # 获取设备信息
        try:
            dev = ev.get_device()
            dev_name = dev.get_name() if dev else "?"
            vendor = dev.get_vendor_id() if dev else "?"
            product = dev.get_product_id() if dev else "?"
        except Exception:
            dev_name, vendor, product = "?", "?", "?"

        type_names = {
            Gdk.EventType.TOUCH_BEGIN: "BEGIN",
            Gdk.EventType.TOUCH_UPDATE: "UPDATE",
            Gdk.EventType.TOUCH_END: "END",
            Gdk.EventType.TOUCH_CANCEL: "CANCEL",
        }
        tname = type_names.get(ev_type, str(ev_type))

        if ev_type == Gdk.EventType.TOUCH_BEGIN:
            self.touch_count += 1

        log_msg(
            "GTK",
            f"TOUCH {tname:6s} pos=({x:.0f},{y:.0f})  "
            f"dev=\"{dev_name}\" [{vendor}:{product}]  "
            f"⚠ mutter IS delivering touch!"
        )
        self.drawing_area.queue_draw()
        return True

    def _on_click(self, ctrl, n_press, x, y):
        log_msg("GTK", f"MOUSE CLICK   pos=({x:.1f},{y:.1f})  (reference — not touch)")

    def _on_key(self, ctrl, keyval, keycode, state):
        if keyval == 65307:  # ESC
            self.get_application().quit()
        return False

    def _flush_logs(self):
        """从队列取出日志并更新显示。"""
        changed = False
        while True:
            try:
                tag, msg = log_queue.get_nowait()
            except queue.Empty:
                break
            # 颜色标签
            if "phys" in tag:
                prefix = "🔴"
            elif "virt" in tag:
                prefix = "🔵"
            elif "GTK" in tag:
                prefix = "🟢"
            else:
                prefix = "⚪"
            self._log_lines.append(f"{prefix} [{tag}] {msg}")
            changed = True

        if changed:
            text = "\n".join(self._log_lines)
            self.log_label.set_label(text)
            # 同时输出到 stdout
            for line in self._log_lines:
                pass  # 已经输出过了
        return True


# ────────────────────── 应用入口 ────────────────────────

class DiagnosticApp(Gtk.Application):
    def __init__(self, monitor_idx=0, timeout=0):
        super().__init__(application_id="org.touch.diagnostic")
        self.monitor_idx = monitor_idx
        self.timeout = timeout
        self.stop_flag = {"stop": False}
        self.evdev_threads = []

    def do_activate(self):
        import traceback
        try:
            print("[do_activate] creating window...", flush=True)
            win = TouchDiagnosticWindow(self, self.monitor_idx, self.timeout)
            print("[do_activate] window created, presenting...", flush=True)
            win.present()
            print("[do_activate] window presented.", flush=True)
        except Exception:
            print("[do_activate] EXCEPTION:", flush=True)
            traceback.print_exc()
            self.quit()
            return

        # 启动 evdev 监控线程
        devices = {}
        try:
            devices = find_devices()
        except Exception as ex:
            log_msg("SYS", f"find_devices error: {ex}")

        if not devices:
            log_msg("SYS", "⚠ No touchscreen devices found for raw monitoring!")
        else:
            for label, dev in devices.items():
                log_msg("SYS", f"Monitoring: {label}  name=\"{dev.name}\"")
                t = threading.Thread(
                    target=evdev_monitor_thread,
                    args=(label, dev, self.stop_flag),
                    daemon=True,
                )
                t.start()
                self.evdev_threads.append(t)

        log_msg("SYS", "=" * 60)
        log_msg("SYS", "Touch the colored targets on screen.")
        log_msg("SYS", "If you see 🟢[GTK] lines, mutter IS processing touch.")
        log_msg("SYS", "If only 🔴[phys] lines appear, events don't reach mutter.")
        log_msg("SYS", "If 🔵[virt] lines appear but no 🟢, mutter ignores virtual device.")
        log_msg("SYS", "=" * 60)

    def do_shutdown(self):
        self.stop_flag["stop"] = True
        for t in self.evdev_threads:
            t.join(timeout=2)
        Gtk.Application.do_shutdown(self)


def main():
    parser = argparse.ArgumentParser(description="Touch screen diagnostic tool")
    parser.add_argument("--monitor", type=int, default=0,
                        help="Monitor index to fullscreen on (0=primary)")
    parser.add_argument("--timeout", type=int, default=0,
                        help="Auto-quit after N seconds (0=manual)")
    args = parser.parse_args()

    # 也把日志打到 stdout（同时打印到终端）
    class StdoutLogger(threading.Thread):
        def __init__(self, stop_flag):
            super().__init__(daemon=True)
            self.stop_flag = stop_flag
        def run(self):
            seen = set()
            while not self.stop_flag["stop"]:
                try:
                    tag, msg = log_queue.get(timeout=0.5)
                except queue.Empty:
                    continue
                key = (tag, msg, time.time() // 1)
                if key in seen:
                    continue
                seen.add(key)
                # 保留最近的 200 个 key
                if len(seen) > 200:
                    seen = set(list(seen)[-100:])
                print(f"[{tag}] {msg}", flush=True)

    app = DiagnosticApp(monitor_idx=args.monitor, timeout=args.timeout)
    # Ctrl-C
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    ret = app.run()
    sys.exit(ret)


if __name__ == "__main__":
    main()
