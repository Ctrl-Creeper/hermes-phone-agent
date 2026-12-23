"""ADB-based backend for phone_use.

All subprocess calls use argument lists (never shell=True, never f-string
interpolation into shell commands). Every user-supplied string is validated
through sanitize.py before reaching subprocess.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import os
import re
import shutil
import stat
import struct
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

# Prefer defusedxml to harden against XXE / billion-laughs in the
# uiautomator XML dump. Fall back to stdlib with a warning if unavailable.
try:
    from defusedxml import ElementTree as ET  # type: ignore[import-not-found]
    _XML_HARDENED = True
except ImportError:
    import xml.etree.ElementTree as ET  # type: ignore[no-redef]
    _XML_HARDENED = False
from typing import Any, Dict, List, Optional, Tuple

from .backend import (
    ActionResult,
    CaptureResult,
    DeviceInfo,
    PhoneBackend,
    UIElement,
)
from .host_ocr import add_semantic_regions, recognize_rgba, recognize_text
from .sanitize import (
    validate_activity_name,
    validate_apk_path,
    validate_coordinate,
    validate_keycode,
    validate_package_name,
    validate_shell_command,
    validate_text_input,
)

logger = logging.getLogger(__name__)

if not _XML_HARDENED:
    logger.warning(
        "defusedxml not installed — falling back to stdlib XML parser. "
        "Install for hardened parsing: pip install defusedxml"
    )

_REMOTE_SCREENSHOT = "/data/local/tmp/hermes_screen.png"
_REMOTE_UIDUMP = "/data/local/tmp/hermes_uidump.xml"
# Android 14+ prints type=statusBars, earlier releases type=ITYPE_STATUS_BAR.
_STATUS_BAR_VISIBLE = re.compile(
    r"InsetsSource\b.*?\btype=(?:statusBars|ITYPE_STATUS_BAR)\b.*?\bvisible=(true|false)")
_HELPER_SERVICE = "com.hermes.phoneagent/.EventSocketService"
_SET_CLIPBOARD_ACTION = "com.hermes.phoneagent.SET_CLIPBOARD"


def read_attachment(path: str) -> tuple[dict, bytes]:
    """Read one bounded regular file; metadata and bytes refer to the same read."""
    source = Path(path).expanduser().resolve(strict=True)
    fd = os.open(source, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= 20 * 1024 * 1024:
            raise ValueError('Attachment must be a nonempty regular file of at most 20 MiB')
        data = stream.read(20 * 1024 * 1024 + 1)
    if not data or len(data) > 20 * 1024 * 1024:
        raise ValueError('Attachment size changed or exceeds 20 MiB')
    suffix = source.suffix.lower()
    if not re.fullmatch(r'\.[a-z0-9]{1,10}', suffix):
        suffix = '.bin'
    return {'path': str(source), 'size': len(data), 'sha256': hashlib.sha256(data).hexdigest(),
            'suffix': suffix}, data


def adb_available() -> bool:
    return shutil.which("adb") is not None


def resolve_adb_serial(serial: Optional[str] = None) -> str:
    """Resolve one authorized device, failing closed on ambiguity."""
    if not adb_available():
        raise RuntimeError(
            "adb not found on PATH. Install Android SDK platform-tools."
        )
    result = subprocess.run(
        ["adb", "devices", "-l"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if result.returncode != 0:
        raise RuntimeError(
            (result.stderr or result.stdout).strip() or "adb devices failed"
        )

    states: Dict[str, str] = {}
    for line in result.stdout.splitlines()[1:]:
        columns = line.split()
        if len(columns) >= 2:
            states[columns[0]] = columns[1]

    configured = str(serial or "").strip()
    if configured:
        state = states.get(configured)
        if state == "device":
            return configured
        if state == "unauthorized":
            raise RuntimeError(f"Android device {configured!r} is unauthorized")
        if state:
            raise RuntimeError(
                f"Android device {configured!r} is not ready (state: {state})"
            )
        raise RuntimeError(f"Android device {configured!r} is not connected")

    authorized = [device for device, state in states.items() if state == "device"]
    if len(authorized) == 1:
        return authorized[0]
    if len(authorized) > 1:
        raise RuntimeError(
            "Multiple authorized Android devices are connected; configure "
            "the Android serial in config.yaml or ANDROID_SERIAL."
        )
    if any(state == "unauthorized" for state in states.values()):
        raise RuntimeError(
            "No authorized Android device; approve the ADB connection."
        )
    raise RuntimeError(
        "No Android device/emulator connected. Start one via Android Studio "
        "or `emulator -avd <name>`."
    )


def _hierarchy_is_usable(elements: List[UIElement]) -> bool:
    for element in elements:
        left, top, right, bottom = element.bounds
        if right <= left or bottom <= top:
            continue
        if (
            element.text
            or element.content_desc
            or element.resource_id
            or element.clickable
            or element.scrollable
            or element.focusable
        ):
            return True
    return False


class AdbBackend(PhoneBackend):

    def stage_attachment(self, path: str, sha256: str) -> dict:
        """Copy exactly the approved bytes to one uniquely named Download file."""
        metadata, data = read_attachment(path)
        if metadata['sha256'] != sha256:
            raise ValueError('Attachment changed since approval; prepare it again')
        name = 'hermes-' + uuid.uuid4().hex + metadata['suffix']
        remote = '/sdcard/Download/' + name
        with tempfile.TemporaryDirectory(prefix='phone-attachment-') as directory:
            snapshot = Path(directory) / name
            snapshot.write_bytes(data)
            result = self._adb('push', str(snapshot), remote, timeout=60)
        if result.returncode:
            raise RuntimeError('Could not stage attachment on Android')
        verified = self._adb_shell('sha256sum', remote)
        if verified.returncode or verified.stdout.split()[:1] != [sha256]:
            self._adb_shell('rm', '-f', remote)
            raise RuntimeError('Android attachment checksum mismatch')
        return {'name': name, 'path': remote, 'sha256': sha256, 'size': len(data)}

    def __init__(self, serial: Optional[str] = None):
        self._serial = serial or os.environ.get("ANDROID_SERIAL")
        self._started = False
        self._device_info: Optional[DeviceInfo] = None
        self._last_elements: List[UIElement] = []

    # ── Subprocess helpers (argument-list only, never shell=True) ───

    def _adb_cmd(self, *args: str) -> List[str]:
        cmd = ["adb"]
        if self._serial:
            cmd.extend(["-s", self._serial])
        cmd.extend(args)
        return cmd

    def _adb(self, *args: str, timeout: int = 30) -> subprocess.CompletedProcess:
        return subprocess.run(
            self._adb_cmd(*args),
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def _adb_shell(self, *shell_args: str, timeout: int = 30) -> subprocess.CompletedProcess:
        """Run an adb shell command with arguments as a list (not concatenated)."""
        return subprocess.run(
            self._adb_cmd("shell", *shell_args),
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    # ── Lifecycle ───────────────────────────────────────────────────

    def start(self) -> None:
        self._serial = resolve_adb_serial(self._serial)
        self._started = True
        self._device_info = self._fetch_device_info()

    def stop(self) -> None:
        self._started = False

    def is_available(self) -> bool:
        if not adb_available():
            return False
        try:
            result = self._adb("get-state", timeout=5)
            return result.returncode == 0 and "device" in result.stdout
        except Exception:
            return False

    def device_info(self) -> DeviceInfo:
        if self._device_info is None:
            self._device_info = self._fetch_device_info()
        return self._device_info

    def _fetch_device_info(self) -> DeviceInfo:
        def prop(key: str) -> str:
            r = self._adb_shell("getprop", key)
            return r.stdout.strip() if r.returncode == 0 else ""

        model = prop("ro.product.model")
        version = prop("ro.build.version.release")
        sdk = prop("ro.build.version.sdk")
        serial = self._serial or "unknown"

        w, h, density = 0, 0, 0
        wm = self._adb_shell("wm", "size")
        if wm.returncode == 0:
            m = re.search(r"(\d+)x(\d+)", wm.stdout)
            if m:
                w, h = int(m.group(1)), int(m.group(2))
        dm = self._adb_shell("wm", "density")
        if dm.returncode == 0:
            m = re.search(r"(\d+)", dm.stdout)
            if m:
                density = int(m.group(1))

        is_emu = bool(prop("ro.kernel.qemu")) or "emulator" in serial.lower()
        return DeviceInfo(
            serial=serial, model=model, android_version=version,
            sdk_version=int(sdk) if sdk.isdigit() else 0,
            screen_width=w, screen_height=h, density=density,
            is_emulator=is_emu,
        )

    # ── Capture ─────────────────────────────────────────────────────

    def capture(self, mode: str = "som") -> CaptureResult:
        info = self.device_info()
        png_b64 = None
        elements: List[UIElement] = []
        used_host_ocr = False
        fg = self._get_foreground_app()
        status_bar_visible = self._wait_for_window_focus(fg.get("package", ""))
        # WeChat normally benefits from host OCR because its hierarchy is
        # sparse, but image inspection needs ImageView nodes and therefore
        # gets a first attempt at the real accessibility hierarchy.
        use_direct_ocr = (
            fg.get("package") == "com.tencent.mm" and mode != "image_hierarchy"
        )

        if mode in ("som", "screenshot", "image_hierarchy"):
            png_b64 = self._take_screenshot()

        if mode in ("som", "hierarchy", "image_hierarchy"):
            if not use_direct_ocr:
                elements = self._dump_ui_hierarchy()
            hierarchy_usable = _hierarchy_is_usable(elements)
            if not hierarchy_usable or mode == "image_hierarchy":
                started = time.monotonic()
                ocr_elements: List[UIElement] = []
                if mode == "hierarchy" and png_b64 is None:
                    # Nobody keeps the PNG of a text-only observation.
                    ocr_elements = self._recognize_raw_screen() or []
                if not ocr_elements:
                    ocr_png_b64 = png_b64 or self._take_screenshot()
                    if ocr_png_b64:
                        ocr_elements = recognize_text(ocr_png_b64)
                if ocr_elements:
                    if hierarchy_usable:
                        for element in ocr_elements:
                            if element.class_name != "host.vision.ImageCandidate":
                                continue
                            element.index = len(elements) + 1
                            elements.append(element)
                    else:
                        elements = ocr_elements
                        used_host_ocr = True
                    logger.info(
                        "Host vision produced %d element(s) in %.0f ms",
                        len(ocr_elements), (time.monotonic() - started) * 1000,
                    )
        if used_host_ocr:
            elements = add_semantic_regions(
                elements,
                package=fg.get("package", ""),
                width=info.screen_width,
                height=info.screen_height,
            )
        if mode in ("som", "hierarchy", "image_hierarchy"):
            self._last_elements = elements
        return CaptureResult(
            mode=mode, width=info.screen_width, height=info.screen_height,
            png_b64=png_b64 if mode != "hierarchy" else None,
            elements=elements,
            current_package=fg.get("package", ""),
            current_activity=fg.get("activity", ""),
            png_bytes_len=len(base64.b64decode(png_b64)) if png_b64 else 0,
            status_bar_visible=status_bar_visible,
        )

    def _recognize_raw_screen(self) -> Optional[List[UIElement]]:
        """OCR a raw ``screencap`` frame: no on-device PNG encode, pull or base64.

        None means the caller should take the PNG route (unusual frame format,
        adb failure, or a helper without ``--serve``).
        """
        try:
            result = subprocess.run(
                self._adb_cmd("exec-out", "screencap"), capture_output=True, timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.debug("raw screencap failed: %s", exc)
            return None
        frame = result.stdout
        if result.returncode != 0 or len(frame) < 16:
            return None
        width, height, pixel_format = struct.unpack("<III", frame[:12])
        # The header is 12 bytes before Android 13 and 16 after; format 1 is RGBA_8888.
        offset = len(frame) - width * height * 4
        if pixel_format != 1 or offset not in (12, 16):
            return None
        return recognize_rgba(memoryview(frame)[offset:], width, height)

    def _take_screenshot(self) -> Optional[str]:
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
            local_path = f.name
        try:
            self._adb_shell("screencap", "-p", _REMOTE_SCREENSHOT)
            result = self._adb("pull", _REMOTE_SCREENSHOT, local_path)
            if result.returncode != 0:
                logger.warning("screenshot pull failed: %s", result.stderr)
                return None
            self._adb_shell("rm", _REMOTE_SCREENSHOT)
            with open(local_path, "rb") as f:
                return base64.b64encode(f.read()).decode("ascii")
        except Exception as e:
            logger.warning("screenshot failed: %s", e)
            return None
        finally:
            try:
                os.unlink(local_path)
            except OSError:
                pass

    def _dump_ui_hierarchy(self) -> List[UIElement]:
        self._adb_shell("uiautomator", "dump", _REMOTE_UIDUMP)
        result = self._adb_shell("cat", _REMOTE_UIDUMP)
        if result.returncode != 0:
            logger.warning("uiautomator dump failed: %s", result.stderr)
            return []
        self._adb_shell("rm", _REMOTE_UIDUMP)
        return self._parse_hierarchy_xml(result.stdout)

    def _parse_hierarchy_xml(self, xml_str: str) -> List[UIElement]:
        elements: List[UIElement] = []
        try:
            root = ET.fromstring(xml_str)
        except ET.ParseError as e:
            logger.warning("UI hierarchy parse failed: %s", e)
            return []

        idx = 0
        for node in root.iter("node"):
            idx += 1
            bounds = self._parse_bounds(node.get("bounds", "[0,0][0,0]"))
            elements.append(UIElement(
                index=idx,
                class_name=node.get("class", ""),
                resource_id=node.get("resource-id", ""),
                text=node.get("text", ""),
                content_desc=node.get("content-desc", ""),
                bounds=bounds,
                package=node.get("package", ""),
                clickable=node.get("clickable", "false") == "true",
                scrollable=node.get("scrollable", "false") == "true",
                focusable=node.get("focusable", "false") == "true",
                enabled=node.get("enabled", "true") == "true",
                checked=(
                    node.get("checked") == "true"
                    if node.get("checked") is not None else None
                ),
            ))
        return elements

    @staticmethod
    def _parse_bounds(bounds_str: str) -> Tuple[int, int, int, int]:
        m = re.findall(r"\[(\d+),(\d+)\]", bounds_str)
        if len(m) == 2:
            return (int(m[0][0]), int(m[0][1]), int(m[1][0]), int(m[1][1]))
        return (0, 0, 0, 0)

    def _wait_for_window_focus(self, package: str, timeout: float = 2.5) -> Optional[bool]:
        """Wait until *package* owns window focus before taking a screenshot.

        Android marks an app resumed before its first frame is drawn, so a
        screenshot taken then shows the previous app (usually the launcher)
        while being labelled with the new one.

        Returns whether the status bar is showing, read from the same query;
        None if unknown.
        """
        if not package:
            return None
        deadline = time.monotonic() + timeout
        while True:
            try:
                result = self._adb_shell("dumpsys", "window")
            except (OSError, subprocess.SubprocessError) as exc:
                logger.debug("window focus query failed: %s", exc)
                return None
            status_bar = _STATUS_BAR_VISIBLE.search(result.stdout)
            visible = status_bar.group(1) == "true" if status_bar else None
            lines = [line for line in result.stdout.splitlines() if "mCurrentFocus=" in line]
            if not lines or any(f" {package}/" in line for line in lines):
                return visible  # unknown format, or focus matches
            if time.monotonic() >= deadline:
                logger.debug("window focus never reached %s; capturing anyway", package)
                return visible
            time.sleep(0.2)

    def _get_foreground_app(self) -> Dict[str, str]:
        result = self._adb_shell(
            "dumpsys", "activity", "activities"
        )
        if result.returncode == 0:
            for line in result.stdout.splitlines():
                # Android 12+ reports ``topResumedActivity`` while older
                # releases use ``mResumedActivity``/``ResumedActivity``.
                # ``mCurrentFocus`` is a useful final fallback when the
                # activity manager output is transient during a switch.
                if not any(
                    marker in line
                    for marker in (
                        "topResumedActivity=",
                        "mResumedActivity=",
                        "ResumedActivity:",
                        "mCurrentFocus=",
                    )
                ):
                    continue
                m = re.search(r"\bu\d+\s+(\S+)/(\S+)", line)
                if m:
                    return {
                        "package": m.group(1).rstrip("}"),
                        "activity": m.group(2).rstrip("}"),
                    }
        return {"package": "", "activity": ""}

    # ── Element resolution ──────────────────────────────────────────

    def _resolve_target(
        self, element: Optional[int], x: Optional[int], y: Optional[int],
    ) -> Tuple[int, int]:
        if element is not None:
            for e in self._last_elements:
                if e.index == element:
                    return e.center()
            raise ValueError(f"element #{element} not found in last capture")
        if x is not None and y is not None:
            info = self.device_info()
            validate_coordinate(x, y, info.screen_width, info.screen_height)
            return x, y
        raise ValueError("provide either 'element' or 'coordinate' [x, y]")

    # ── Touch actions ───────────────────────────────────────────────

    def tap(self, *, element: Optional[int] = None,
            x: Optional[int] = None, y: Optional[int] = None) -> ActionResult:
        tx, ty = self._resolve_target(element, x, y)
        result = self._adb_shell("input", "tap", str(tx), str(ty))
        ok = result.returncode == 0
        return ActionResult(ok=ok, action="tap", message=f"tap ({tx}, {ty})")

    def long_press(self, *, element: Optional[int] = None,
                   x: Optional[int] = None, y: Optional[int] = None,
                   duration_ms: int = 1000) -> ActionResult:
        tx, ty = self._resolve_target(element, x, y)
        duration_ms = max(100, min(duration_ms, 5000))
        result = self._adb_shell(
            "input", "swipe", str(tx), str(ty), str(tx), str(ty), str(duration_ms),
        )
        ok = result.returncode == 0
        return ActionResult(ok=ok, action="long_press",
                            message=f"long_press ({tx}, {ty}) {duration_ms}ms")

    def double_tap(self, *, element: Optional[int] = None,
                   x: Optional[int] = None, y: Optional[int] = None) -> ActionResult:
        tx, ty = self._resolve_target(element, x, y)
        self._adb_shell("input", "tap", str(tx), str(ty))
        time.sleep(0.05)
        result = self._adb_shell("input", "tap", str(tx), str(ty))
        ok = result.returncode == 0
        return ActionResult(ok=ok, action="double_tap",
                            message=f"double_tap ({tx}, {ty})")

    def swipe(self, *, direction: Optional[str] = None,
              from_xy: Optional[Tuple[int, int]] = None,
              to_xy: Optional[Tuple[int, int]] = None,
              duration_ms: int = 300,
              element: Optional[int] = None) -> ActionResult:
        info = self.device_info()
        cx, cy = info.screen_width // 2, info.screen_height // 2
        dist = min(info.screen_width, info.screen_height) // 3
        duration_ms = max(100, min(duration_ms, 5000))

        if from_xy and to_xy:
            fx, fy = from_xy
            tx, ty = to_xy
        elif direction:
            if element is not None:
                cx, cy = self._resolve_target(element, None, None)
            offsets = {
                "up": (0, -dist), "down": (0, dist),
                "left": (-dist, 0), "right": (dist, 0),
            }
            if direction not in offsets:
                return ActionResult(ok=False, action="swipe",
                                    message=f"invalid direction: {direction!r}")
            dx, dy = offsets[direction]
            fx, fy = cx, cy
            tx, ty = max(0, cx + dx), max(0, cy + dy)
        else:
            return ActionResult(ok=False, action="swipe",
                                message="provide direction or coordinates")

        result = self._adb_shell(
            "input", "swipe", str(fx), str(fy), str(tx), str(ty), str(duration_ms),
        )
        ok = result.returncode == 0
        return ActionResult(ok=ok, action="swipe",
                            message=f"swipe ({fx},{fy})→({tx},{ty}) {duration_ms}ms")

    # ── Text input ──────────────────────────────────────────────────

    def type_text(self, text: str, element: Optional[int] = None) -> ActionResult:
        validate_text_input(text)
        if element is not None:
            self.tap(element=element)
            time.sleep(0.3)
        # `adb shell` joins its arguments into a remote shell command, so an
        # argv list alone does not protect punctuation such as `&`. Use the
        # helper clipboard unless Android's input-text argument is strictly
        # shell-neutral.
        if text and re.fullmatch(r"[A-Za-z0-9._-]+", text) is None:
            encoded = base64.b64encode(text.encode("utf-8")).decode("ascii")
            clipboard = self._adb_shell(
                "am", "start-foreground-service",
                "-n", _HELPER_SERVICE,
                "-a", _SET_CLIPBOARD_ACTION,
                "--es", "text_b64", encoded,
            )
            if clipboard.returncode != 0:
                return ActionResult(
                    ok=False,
                    action="type",
                    message="helper clipboard input failed",
                )
            time.sleep(0.1)
            pasted = self._adb_shell("input", "keyevent", "279")
            time.sleep(0.4)
            return ActionResult(
                ok=pasted.returncode == 0,
                action="type",
                message=f"typed {len(text)} chars (helper clipboard)",
            )
        escaped = text.replace("%", "%%").replace(" ", "%s")
        result = self._adb_shell("input", "text", escaped)
        ok = result.returncode == 0
        return ActionResult(ok=ok, action="type",
                            message=f"typed {len(text)} chars")

    def clear_text(self, element: Optional[int] = None) -> ActionResult:
        if element is not None:
            self.tap(element=element)
            time.sleep(0.3)
        # Select all (Ctrl+A) then delete. keycombination requires API 28+
        # (our minSdk is 26, but most emulators are 28+).
        r = self._adb_shell("input", "keycombination", "KEYCODE_CTRL_LEFT", "KEYCODE_A")
        if r.returncode != 0:
            # Fallback for API 26-27: triple-tap to select all
            self._adb_shell("input", "keyevent", "KEYCODE_MOVE_HOME")
            self._adb_shell(
                "input", "swipe", "0", "0", "0", "0", "3000",
            )
        time.sleep(0.1)
        self._adb_shell("input", "keyevent", "KEYCODE_DEL")
        time.sleep(0.4)
        return ActionResult(ok=True, action="clear_text", message="cleared field")

    def set_text(self, text: str, element: Optional[int] = None) -> ActionResult:
        self.clear_text(element=element)
        time.sleep(0.1)
        return self.type_text(text, element=None)

    # ── Keyevent ────────────────────────────────────────────────────

    def keyevent(self, keycode: str) -> ActionResult:
        validated = validate_keycode(keycode)
        result = self._adb_shell("input", "keyevent", validated)
        ok = result.returncode == 0
        return ActionResult(ok=ok, action="keyevent", message=f"keyevent {validated}")

    # ── App management ──────────────────────────────────────────────

    def launch_app(self, package: str, activity: Optional[str] = None) -> ActionResult:
        validate_package_name(package)
        if activity:
            validate_activity_name(activity)
            result = self._adb_shell("am", "start", "-n", f"{package}/{activity}")
        else:
            result = self._adb_shell(
                "monkey", "-p", package,
                "-c", "android.intent.category.LAUNCHER", "1",
            )
        ok = result.returncode == 0
        return ActionResult(ok=ok, action="launch_app", message=f"launched {package}")

    def stop_app(self, package: str) -> ActionResult:
        validate_package_name(package)
        result = self._adb_shell("am", "force-stop", package)
        ok = result.returncode == 0
        return ActionResult(ok=ok, action="stop_app", message=f"stopped {package}")

    def list_apps(self, installed_only: bool = True) -> List[Dict[str, Any]]:
        args = ["pm", "list", "packages"]
        if installed_only:
            args.append("-3")
        result = self._adb_shell(*args)
        if result.returncode != 0:
            return []
        apps = []
        for line in result.stdout.strip().splitlines():
            pkg = line.replace("package:", "").strip()
            if pkg:
                apps.append({"package": pkg})
        return apps

    def current_app(self) -> Dict[str, str]:
        return self._get_foreground_app()

    def install_apk(self, apk_path: str) -> ActionResult:
        validate_apk_path(apk_path)
        if not os.path.isfile(apk_path):
            return ActionResult(ok=False, action="install_apk",
                                message=f"file not found: {apk_path}")
        result = self._adb("install", "-r", apk_path, timeout=120)
        ok = result.returncode == 0
        return ActionResult(ok=ok, action="install_apk",
                            message=result.stdout or result.stderr)

    # ── Shell (requires approval) ───────────────────────────────────

    def shell(self, command: str) -> ActionResult:
        validate_shell_command(command)
        parts = command.split()
        result = self._adb_shell(*parts, timeout=30)
        output = (result.stdout or result.stderr)[:2000]
        return ActionResult(
            ok=result.returncode == 0, action="shell", message=output,
        )
