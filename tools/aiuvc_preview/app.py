"""Interactive UVC preview. All device operations run outside the Tk event loop."""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
import queue
import subprocess
import sys
import time
import tkinter as tk
from tkinter import messagebox, ttk
import traceback

from PIL import ImageTk

from aiuvc_metadata import __version__ as SDK_VERSION
from .capture import Capture, display_frame
from .devices import UnsupportedCamera, asset, find_cameras, open_control
from .modes import closest_mode, closest_rate, dimensions, find_modes, rate_label
from .preview_log import PreviewLog
from .protocol import (ACTIVE, CAPABILITIES, CATALOG, CameraControl, ControlError,
                       editable_settings, settings_for_apply)
from .version import APP_VERSION


UNCONFIRMED = "Camera settings are unconfirmed. Apply to recover if this persists."
CAPTURE_START_TIMEOUT = 8


def confidence_percent(text):
    try:
        value = Decimal(text.strip().removesuffix("%").strip())
    except InvalidOperation as exc:
        raise ValueError("Enter a confidence threshold between 0.0 and 100.0%") from exc
    if not value.is_finite() or not 0 <= value <= 100:
        raise ValueError("Enter a confidence threshold between 0.0 and 100.0%")
    return value.copy_abs().quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)


def read_capabilities(control):
    caps = control.read(CAPABILITIES)
    if not isinstance(caps, dict) or caps.get("version") != 1:
        raise UnsupportedCamera("Camera control protocol version is unsupported")
    if "confirmed" in caps and type(caps["confirmed"]) is not bool:
        raise ControlError("Invalid camera confirmation status")
    return caps


def probe(camera):
    transport = open_control(camera)
    try:
        control = CameraControl(transport)
        return control, read_capabilities(control)
    except BaseException:
        transport.close()
        raise


def matching_session(cameras, session):
    matches = []
    for camera in cameras:
        try:
            control, caps = probe(camera)
        except (OSError, ValueError, ControlError):
            continue
        try:
            if caps.get("session") == session:
                matches.append(camera)
        finally:
            control.transport.close()
    return matches[0] if len(matches) == 1 else None


def settings_snapshot(control):
    catalog = control.read(CATALOG)
    active = editable_settings(control.read(ACTIVE))
    if not isinstance(catalog, list):
        raise ControlError("Invalid camera settings reply")
    for model in catalog:
        if not isinstance(model, dict) or not all(isinstance(model.get(key), str)
                                                  for key in ("model", "label_set_id")):
            raise ControlError("Invalid camera model catalog")
        if not isinstance(model.get("classes"), list) or not all(isinstance(c, str) for c in model["classes"]):
            raise ControlError("Invalid camera class list")
    if active.get("model") not in {model["model"] for model in catalog}:
        raise ControlError("Active model is missing from the camera catalog")
    if (any(type(active.get(k)) is not bool for k in ("ai_enabled", "overlay_enabled", "metadata_enabled"))
            or type(active.get("confidence_threshold")) not in (float, int)
            or not 0 <= active["confidence_threshold"] <= 1
            or (active.get("classes") != "all" and not isinstance(active.get("classes"), list))):
        raise ControlError("Unsupported active camera settings")
    return catalog, active


class Preview:
    log = None

    def __init__(self, root, size, fps, ffmpeg, log):
        self.root = root
        self.log = log
        self.requested_mode = size, fps
        self.size, self.fps = self.requested_mode
        self.ffmpeg = ffmpeg
        self.jobs = ThreadPoolExecutor(max_workers=1, thread_name_prefix="camera-control")
        self.events = queue.SimpleQueue()
        self.capture_stops = queue.SimpleQueue()
        self.generation = 0
        self.control = self.capture = self.session = self.active = None
        self.capabilities = {}
        self.camera = self.capture_token = self.last_working_mode = None
        self.capture_deadline = None
        self.capture_message = self.restore_error = ""
        self.modes, self.rates = {}, {}
        self.catalog, self.labels, self.cameras = [], {}, []
        self.busy = False
        self.confirmed = self.checking_confirmation = False
        self.confirmation_check_due = 0
        self.restoring = False
        self.threshold_edited = False
        self.received_before = self.displayed = 0
        self.sample_time = time.monotonic()
        self.last_status = "Waiting for camera"
        try:
            self.fallback = Path(asset("coco_labels.txt")).read_text(encoding="utf-8").splitlines()
        except OSError:
            self.fallback = []
        root.title(f"K230 AI camera preview {APP_VERSION}")
        root.geometry("1080x670")
        root.minsize(760, 500)
        root.columnconfigure(0, weight=1)
        root.rowconfigure(1, weight=1)
        top = ttk.Frame(root, padding=8)
        top.grid(row=0, column=0, columnspan=2, sticky="ew")
        top.columnconfigure(0, weight=1)
        self.picker = ttk.Combobox(top, state="readonly", width=38)
        self.picker.grid(row=0, column=0, sticky="ew")
        self.picker.bind("<<ComboboxSelected>>", lambda e: self.select(self.cameras[self.picker.current()]))
        self.refresh = ttk.Button(top, text="Find cameras", command=self.discover)
        self.refresh.grid(row=0, column=1, padx=5)
        self.show_boxes = tk.BooleanVar(value=True)
        ttk.Checkbutton(top, text="Show host boxes", variable=self.show_boxes).grid(row=0, column=2)
        ttk.Button(top, text="About / Versions", command=self.about).grid(row=0, column=3, padx=(5, 0))
        self.log_button = ttk.Button(top, text="Show log", command=self.toggle_log)
        self.log_button.grid(row=0, column=4, padx=(5, 0))
        mode = ttk.Frame(top)
        mode.grid(row=1, column=0, columnspan=5, sticky="w", pady=(6, 0))
        ttk.Label(mode, text="Resolution").pack(side="left")
        self.resolution_picker = ttk.Combobox(mode, state="disabled", width=12)
        self.resolution_picker.pack(side="left", padx=(5, 12))
        self.resolution_picker.bind("<<ComboboxSelected>>", self.select_resolution)
        ttk.Label(mode, text="FPS").pack(side="left")
        self.fps_picker = ttk.Combobox(mode, state="disabled", width=10)
        self.fps_picker.pack(side="left", padx=5)
        self.fps_picker.bind("<<ComboboxSelected>>", self.select_rate)
        self.canvas = tk.Canvas(root, bg="black", highlightthickness=0)
        self.canvas.grid(row=1, column=0, sticky="nsew")
        self.settings = ttk.Labelframe(root, text="Camera settings", padding=8)
        self.settings.grid(row=1, column=1, sticky="nsew", padx=7)
        panel = self.settings
        ttk.Label(panel, text="Model").pack(anchor="w")
        self.model = ttk.Combobox(panel, state="readonly", width=22)
        self.model.pack(fill="x")
        self.model.bind("<<ComboboxSelected>>", lambda e: self.set_classes("all"))
        self.all_classes = tk.BooleanVar(value=True)
        self.all_button = ttk.Checkbutton(panel, text="All classes", variable=self.all_classes,
                                          command=self.update_buttons)
        self.all_button.pack(anchor="w")
        box = ttk.Frame(panel)
        box.pack(fill="both", expand=True)
        self.classes = tk.Listbox(box, selectmode="multiple", exportselection=False, width=20, height=7)
        scroll = ttk.Scrollbar(box, command=self.classes.yview)
        self.classes.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.classes.pack(fill="both", expand=True)
        self.classes.bind("<<ListboxSelect>>", lambda e: self.update_buttons())
        ttk.Label(panel, text="Confidence threshold (%)").pack(anchor="w")
        self.threshold = tk.StringVar()
        self.threshold_entry = ttk.Entry(panel, textvariable=self.threshold)
        self.threshold_entry.pack(fill="x")
        self.threshold_entry.bind("<FocusOut>", self.format_threshold)
        self.flags = {}
        self.toggles = []
        for key, label in (("ai_enabled", "AI enabled"), ("overlay_enabled", "Camera overlay"),
                           ("metadata_enabled", "Embed detection metadata")):
            self.flags[key] = tk.BooleanVar()
            toggle = ttk.Checkbutton(panel, text=label, variable=self.flags[key], command=self.update_buttons)
            toggle.pack(anchor="w")
            self.toggles.append(toggle)
        self.apply = ttk.Button(panel, text="Apply", command=lambda: self.change(False))
        self.save = ttk.Button(panel, text="Save to camera", command=lambda: self.change(True))
        self.apply.pack(fill="x", pady=3)
        self.save.pack(fill="x")
        self.info = tk.StringVar()
        self.message = tk.StringVar()
        ttk.Label(root, textvariable=self.info, padding=4).grid(row=2, column=0, columnspan=2, sticky="w")
        ttk.Label(root, textvariable=self.message, wraplength=850, padding=4).grid(
            row=3, column=0, columnspan=2, sticky="w")
        self.build_log_panel()
        self.threshold.trace_add("write", self.edit_threshold)
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.after(20, self.tick)
        self.discover()

    def build_log_panel(self):
        self.log_panel = ttk.Labelframe(self.root, text="Preview log", padding=5)
        self.log_panel.grid(row=4, column=0, columnspan=2, sticky="ew", padx=7, pady=(0, 7))
        self.log_panel.columnconfigure(1, weight=1)
        enabled = tk.BooleanVar(value=False)
        self.detection_logging = enabled
        ttk.Checkbutton(self.log_panel, text="Log AI results", variable=enabled,
                        command=lambda: self.log.set_detections(enabled.get())).grid(row=0, column=0, padx=(0, 8))
        path = ttk.Entry(self.log_panel)
        path.insert(0, str(self.log.path))
        path.configure(state="readonly")
        path.grid(row=0, column=1, columnspan=2, sticky="ew")
        self.log_warning = ttk.Label(self.log_panel, foreground="#a33500", wraplength=700)
        self.log_warning.grid(row=1, column=0, columnspan=3, sticky="w")
        self.log_warning.grid_remove()
        self.log_text = tk.Text(self.log_panel, height=7, width=1, wrap="word", state="disabled")
        scroll = ttk.Scrollbar(self.log_panel, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=scroll.set)
        self.log_text.grid(row=2, column=0, columnspan=2, sticky="ew")
        scroll.grid(row=2, column=2, sticky="ns")
        self.log_cursor = 0
        self.log_panel.grid_remove()

    def toggle_log(self):
        if self.log_panel.winfo_manager():
            self.log_panel.grid_remove()
            self.log_button.configure(text="Show log")
        else:
            self.log_panel.grid()
            self.log_button.configure(text="Hide log")
            self.update_log_panel()

    def update_log_panel(self):
        if self.log.file_error:
            self.log_warning.configure(text=self.log.file_error)
            self.log_warning.grid()
            self.log_button.configure(text="Hide log" if self.log_panel.winfo_manager() else "Show log (!)")
        if self.log_panel.winfo_manager():
            lines, self.log_cursor = self.log.live_since(self.log_cursor)
            if lines:
                at_end = self.log_text.yview()[1] >= 1.0
                self.log_text.configure(state="normal")
                self.log_text.insert("end", "\n".join(lines) + "\n")
                excess = int(self.log_text.index("end-1c").split(".")[0]) - 1 - self.log.LIVE_LIMIT
                if excess > 0:
                    self.log_text.delete("1.0", f"{excess + 1}.0")
                self.log_text.configure(state="disabled")
                if at_end:
                    self.log_text.see("end")
    def poll_log_panel(self):
        self.update_log_panel()
        self.root.after(200, self.poll_log_panel)

    def log_event(self, event, message, **fields):
        if self.log is not None:
            self.log.event(event, message, **fields)

    def log_capture_stops(self):
        if self.log is None:
            return
        while True:
            try:
                size, fps, result = self.capture_stops.get_nowait()
            except queue.Empty:
                return
            forced = result.method == "forced"
            message = "Force-stopped FFmpeg" if forced else "Stopped FFmpeg cleanly"
            self.log_event("capture_stop", f"{message} at {size}, {fps} FPS.",
                           level="WARNING" if forced else "INFO", resolution=size,
                           requested_fps=fps, method=result.method, elapsed_ms=result.elapsed_ms)

    def about(self):
        caps = self.capabilities
        messagebox.showinfo("About / Versions", "\n".join((
            f"Preview app: {APP_VERSION}",
            f"Decoder SDK: {SDK_VERSION}",
            f"Camera firmware: {caps.get('firmware_version', 'Unavailable')}",
            f"USB protocol: {caps.get('version', 'Unavailable')}",
            f"Configuration schema: {caps.get('config_schema_version', 'Unavailable')}",
        )), parent=self.root)

    def submit(self, job, callback, stale=None):
        epoch = self.generation
        def run():
            try:
                result, error = job(), None
            except Exception as exc:
                result, error = None, str(exc) or type(exc).__name__
            self.events.put((epoch, callback, result, error, stale))
        self.jobs.submit(run)

    def release(self):
        self.generation += 1
        if self.capture:
            self.capture.close()
            self.jobs.submit(self.capture.wait_closed)
        if self.control:
            self.jobs.submit(self.control.transport.close)
        self.control = self.capture = self.session = self.active = None
        self.capabilities = {}
        self.camera = self.capture_token = self.last_working_mode = None
        self.capture_deadline = None
        self.capture_message = self.restore_error = ""
        self.modes = {}
        self.show_mode()
        self.labels, self.catalog = {}, []
        self.confirmed = self.checking_confirmation = False
        self.confirmation_check_due = 0
        self.canvas.delete("all")
        self.canvas.photo = None
        self.info.set("")
        self.last_status = "Waiting for camera"
        self.model.set("")
        self.model.configure(values=[])
        self.set_classes("all")
        self.threshold.set("")
        self.threshold_edited = False
        for flag in self.flags.values():
            flag.set(False)

    def discover(self, expected=None, attempts=0, automatic=True, preferred=None, notice=""):
        self.release()
        self.busy = True
        self.update_buttons()
        self.message.set(f"{notice} Looking for cameras…".strip())
        if not attempts:
            self.log_event("discovery", "Looking for a previously selected camera." if expected else
                           "Looking for cameras.", reconnect=bool(expected))
        def inventory():
            cameras = find_cameras(self.ffmpeg)
            match = matching_session(cameras, expected) if expected else None
            return cameras, match
        def done(result, error):
            self.busy = False
            self.cameras, match = result or ([], None)
            self.log_event("discovery_result", error or f"Found {len(self.cameras)} compatible camera(s).",
                           level="WARNING" if error else "INFO", count=len(self.cameras),
                           reconnect=bool(expected), matched=bool(match))
            self.picker.configure(values=[camera.display for camera in self.cameras])
            self.picker.set("")
            self.update_buttons()
            if match or (automatic and not expected and len(self.cameras) == 1):
                self.select(match or self.cameras[0], expected, preferred, notice)
            elif expected and attempts < 4:
                epoch = self.generation
                self.root.after(800, lambda: self.discover(expected, attempts + 1,
                                                         preferred=preferred, notice=notice)
                                if self.generation == epoch else None)
            else:
                status = error or ("Select a camera to open it." if self.cameras else
                                   "No K230 camera found. Connect the camera and click Find cameras.")
                self.message.set(f"{notice} {status}".strip())
        self.submit(inventory, done)

    def select(self, camera, expected=None, preferred=None, notice=""):
        self.release()
        self.camera = camera
        self.picker.set(camera.display)
        self.busy = True
        self.update_buttons()
        self.message.set("Opening camera…")
        if self.log is not None:
            self.log_event("camera_select", f"Opening {camera.name}.", backend=camera.backend,
                           camera_generation=self.generation, reconnect=bool(expected))
        def connect_control():
            try:
                control, caps = probe(camera)
            except (UnsupportedCamera, OSError, ControlError, ValueError) as exc:
                if expected:
                    raise ControlError("Camera identity changed. Select the device again.") from exc
                return None, None, [], None, {}, str(exc)
            try:
                if expected and caps.get("session") != expected:
                    raise ControlError("Camera identity changed. Select the device again.")
                try:
                    catalog, active = settings_snapshot(control)
                except (OSError, ValueError, ControlError) as exc:
                    control.transport.close()
                    return None, caps.get("session"), [], None, caps, str(exc)
                return control, caps.get("session"), catalog, active, caps, ""
            except BaseException:
                control.transport.close()
                raise

        def connect():
            try:
                modes, mode_diagnostic = find_modes(self.ffmpeg, camera), ""
            except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                modes, mode_diagnostic = {}, f"MJPEG modes unavailable ({exc}). Trying the requested mode."
            return (*connect_control(), modes, mode_diagnostic)

        def connected(result, error):
            if error:
                self.log_event("camera_open_error", error, level="WARNING")
                self.busy = False
                self.message.set(error)
                self.update_buttons()
                return
            (self.control, self.session, self.catalog, active, self.capabilities, diagnostic,
             self.modes, mode_diagnostic) = result
            self.confirmed = bool(self.control and self.capabilities.get("confirmed", True))
            self.log_event("camera_capabilities", "Read camera capabilities." if self.capabilities else
                           "No USB settings capabilities available.",
                           firmware_version=self.capabilities.get("firmware_version"),
                           usb_protocol=self.capabilities.get("version"),
                           config_schema=self.capabilities.get("config_schema_version"),
                           confirmed=self.confirmed)
            for issue in (diagnostic, mode_diagnostic):
                if issue:
                    self.log_event("camera_diagnostic", issue, level="WARNING")
            self.labels = {(m["model"], m["label_set_id"]): m["classes"] for m in self.catalog}
            if active:
                self.populate(active)
            status = diagnostic or ("Settings loaded from camera." if self.confirmed else UNCONFIRMED)
            mode = preferred or self.requested_mode
            if self.modes:
                mode = closest_mode(self.modes, *mode)
            self.start_capture(*mode, ready=" ".join(part for part in (notice, status, mode_diagnostic) if part))

        def stale(result):
            if result and result[0]:
                self.jobs.submit(result[0].transport.close)
        self.submit(connect, connected, stale)

    def show_mode(self):
        self.resolution_picker.configure(values=tuple(self.modes))
        self.resolution_picker.set(self.size if self.modes else "")
        rates = self.modes.get(self.size, ())
        self.rates = {rate_label(rate): rate for rate in rates}
        fps = rate_label(self.fps)
        if len(self.rates) != len(rates):
            self.rates = {str(rate): rate for rate in rates}
            fps = str(self.fps)
        self.fps_picker.configure(values=tuple(self.rates))
        self.fps_picker.set(fps if self.rates else "")

    def select_resolution(self, _event):
        size = self.resolution_picker.get()
        if not self.busy and size in self.modes and size != self.size:
            self.start_capture(size, closest_rate(self.modes[size], self.fps))

    def select_rate(self, _event):
        rate = self.rates.get(self.fps_picker.get())
        if not self.busy and rate is not None and rate != self.fps:
            self.start_capture(self.size, rate)

    def start_capture(self, size, fps, ready="", failed=""):
        previous = self.capture
        if previous is not None:
            previous.close()
        self.size, self.fps = size, fps
        self.capture_message = ready
        self.restore_error = failed
        self.sample_time = time.monotonic()
        self.capture_deadline = self.sample_time + CAPTURE_START_TIMEOUT
        self.received_before = self.displayed = 0
        self.last_status = "Waiting for camera"
        self.canvas.delete("frame")
        self.canvas.photo = None
        self.info.set("")
        self.busy = True
        self.show_mode()
        self.update_buttons()
        label = f"{size} at {rate_label(fps)} FPS"
        if self.log is not None:
            self.log.reset_capture()
            self.log_event("capture_start", f"{'Restoring' if failed else 'Starting'} {label}.",
                           resolution=size, requested_fps=rate_label(fps), restoring=bool(failed))
        self.message.set(f"{failed} Restoring {label}…" if failed else f"Starting {label}… {ready}".strip())
        epoch = self.generation
        token = self.capture_token = object()

        def lost(reason):
            self.events.put((epoch, self.capture_lost, (token, reason), None, None))

        def stopped(result):
            if self.log is not None:
                self.capture_stops.put((size, rate_label(fps), result))

        expected_size = dimensions(size) if self.modes else None
        self.capture = Capture(self.ffmpeg, self.camera, size, fps, lost, previous=previous,
                               expected_size=expected_size, on_stop=stopped)

    def capture_lost(self, event, _error):
        token, reason = event
        if token != self.capture_token:
            return
        self.log_event("capture_lost", reason, level="WARNING", resolution=self.size,
                       requested_fps=rate_label(self.fps), restoring=bool(self.restore_error))
        if self.capture_deadline is None:
            self.disconnected(reason)
            return
        message = f"Could not start {self.size} at {rate_label(self.fps)} FPS ({reason})."
        if self.restore_error:
            self.disconnected(f"{self.restore_error} {message}", restoring=True)
        elif self.last_working_mode:
            size, fps = self.last_working_mode
            ready = f"{message} Restored {size} at {rate_label(fps)} FPS."
            self.start_capture(size, fps, ready=ready, failed=message)
        else:
            self.disconnected(f"{message} {self.capture_message}".strip())

    def capture_ready(self):
        self.capture_deadline = None
        self.last_working_mode = self.size, self.fps
        self.busy = False
        self.update_buttons()
        self.log_event("capture_ready", self.capture_message or
                       f"Previewing {self.size} at {rate_label(self.fps)} FPS.")
        self.message.set(self.capture_message or f"Previewing {self.size} at {rate_label(self.fps)} FPS.")

    def disconnected(self, reason, restoring=False):
        session = self.session
        # Only a camera-issued session identifier permits an unattended reconnect.
        if self.last_working_mode and session:
            self.discover(session, preferred=self.last_working_mode, notice=reason if restoring else "")
        else:
            self.release()
            self.busy = False
            self.update_buttons()
            self.picker.set("")
            self.message.set(f"{reason.rstrip('.')}. Select a camera or click Find cameras.")

    def set_classes(self, selected):
        self.classes.configure(state="normal")
        self.classes.delete(0, "end")
        names = next((m["classes"] for m in self.catalog if m["model"] == self.model.get()), [])
        self.all_classes.set(selected == "all")
        for index, name in enumerate(names):
            self.classes.insert("end", name)
            if selected != "all" and name in selected:
                self.classes.selection_set(index)
        self.update_buttons()

    def populate(self, active):
        self.active = active
        self.restoring = True
        try:
            self.model.configure(values=[m["model"] for m in self.catalog])
            self.model.set(active["model"])
            self.set_classes(active["classes"])
            self.threshold.set(f"{active['confidence_threshold'] * 100:.1f}")
            self.threshold_edited = False
            for key, var in self.flags.items():
                var.set(active[key])
        finally:
            self.restoring = False
        self.update_buttons()

    def edit_threshold(self, *_args):
        if not self.restoring:
            self.threshold_edited = True
        self.update_buttons()

    def format_threshold(self, _event):
        if not self.threshold_edited:
            return
        try:
            display = str(confidence_percent(self.threshold.get()))
        except ValueError:
            return
        if display != self.threshold.get():
            self.threshold.set(display)

    def draft(self):
        threshold = self.active["confidence_threshold"]
        if self.threshold_edited:
            threshold = float(confidence_percent(self.threshold.get()) / 100)
        return dict(model=self.model.get(), classes="all" if self.all_classes.get() else
                    [self.classes.get(i) for i in self.classes.curselection()],
                    confidence_threshold=threshold, **{key: var.get() for key, var in self.flags.items()})

    def update_buttons(self):
        if self.restoring:
            return
        editable = bool(self.active and self.control and not self.busy)
        try:
            draft = self.draft() if editable else None
        except ValueError:
            draft = None
        self.model.configure(state="readonly" if editable else "disabled")
        for widget in [self.threshold_entry, self.all_button, *self.toggles]:
            widget.configure(state="normal" if editable else "disabled")
        self.classes.configure(state="normal" if editable and not self.all_classes.get() else "disabled")
        self.apply.configure(state="normal" if draft and (draft != self.active or not self.confirmed) else "disabled")
        self.save.configure(state="normal" if draft and draft == self.active and self.confirmed else "disabled")
        self.picker.configure(state="disabled" if self.busy else "readonly")
        self.refresh.configure(state="disabled" if self.busy else "normal")
        for picker in (self.resolution_picker, self.fps_picker):
            picker.configure(state="readonly" if self.modes and not self.busy else "disabled")

    def change(self, save):
        control, previous, draft = self.control, self.active, self.draft()
        self.busy = True
        self.update_buttons()
        self.message.set("Saving active configuration…" if save else "Applying camera settings…")
        operation = "save" if save else "apply"
        self.log_event("settings_start", f"Camera {operation} started.", operation=operation,
                       model=draft.get("model"))
        def perform():
            error = ""
            try:
                if save:
                    if editable_settings(control.read(ACTIVE)) != previous:
                        raise ControlError("Active camera settings changed. Review them before saving.")
                    if not read_capabilities(control).get("confirmed", True):
                        raise ControlError("Camera settings are unconfirmed. Apply to recover.")
                    control.save()
                else:
                    control.apply(settings_for_apply(draft, read_capabilities(control)))
            except (ValueError, OSError, ControlError) as exc:
                error = str(exc)
            return editable_settings(control.read(ACTIVE)), read_capabilities(control), error
        def finish(result, error):
            self.busy = False
            if result:
                active, self.capabilities, operation_error = result
                self.confirmed = self.capabilities.get("confirmed", True)
                self.populate(active)
                message = operation_error or ("Active settings saved to camera." if save else
                                              "Camera settings applied.")
                if not self.confirmed:
                    message = f"{message} {UNCONFIRMED}" if operation_error else UNCONFIRMED
                self.message.set(message)
                self.log_event("settings_result", message, operation=operation,
                               level="WARNING" if operation_error or not self.confirmed else "INFO",
                               confirmed=self.confirmed, success=not operation_error,
                               active_model=active.get("model"))
            else:
                self.active = None
                self.confirmed = False
                self.message.set(f"{error}. Reopen the camera to confirm its active settings.")
                self.log_event("settings_result", error or "Camera settings readback failed.",
                               operation=operation, level="WARNING", confirmed=False, success=False)
            self.update_buttons()
        self.submit(perform, finish)

    def refresh_confirmation(self, now):
        if (not self.control or not self.active or self.confirmed or self.busy or
                self.checking_confirmation or now < self.confirmation_check_due):
            return
        control = self.control
        self.checking_confirmation = True
        self.confirmation_check_due = now + 1

        def check():
            if read_capabilities(control).get("confirmed", True):
                return editable_settings(control.read(ACTIVE))
            return None

        def checked(active, error):
            self.checking_confirmation = False
            if active and not self.busy:
                self.confirmed = True
                if active != self.active:
                    self.populate(active)
                self.update_buttons()
                self.message.set("Active settings confirmed by camera.")
                self.log_event("settings_confirmed", "Active settings confirmed by camera.")

        self.submit(check, checked)

    def tick(self):
        self.log_capture_stops()
        while True:
            try:
                epoch, callback, value, error, stale = self.events.get_nowait()
            except queue.Empty:
                break
            if epoch == self.generation:
                callback(value, error)
            elif stale:
                stale(value)
        if self.capture:
            jpeg, count = self.capture.take()
            if count and self.capture_deadline is not None:
                self.log_capture_stops()
                self.capture_ready()
            if jpeg:
                try:
                    bounds = (max(1, self.canvas.winfo_width()), max(1, self.canvas.winfo_height()))
                    image, record = display_frame(jpeg, self.show_boxes.get(), self.labels, self.fallback, bounds)
                    photo = ImageTk.PhotoImage(image)
                    self.canvas.delete("frame")
                    self.canvas.create_image(bounds[0] // 2, bounds[1] // 2, image=photo, tags="frame")
                    self.canvas.photo = photo
                    self.displayed += 1
                    if self.log is not None:
                        self.log.frame(record, self.generation)
                    if record:
                        self.last_status = (f"AI {record['status']} · frame {record['frame_id']} · "
                                            f"{len(record['detections'])} detections · "
                                            f"board boxes {'on' if record['overlay_drawn'] else 'off'}")
                    else:
                        self.last_status = "Host boxes unavailable · no embedded metadata"
                except (ValueError, OSError) as exc:
                    if self.log is not None:
                        self.log.frame_error(exc)
                    self.last_status = str(exc)
                    self.canvas.delete("frame")
            now = time.monotonic()
            elapsed = now - self.sample_time
            if elapsed >= 1:
                received = count - self.received_before
                if self.log is not None and self.capture_deadline is None:
                    self.log.fps(self.size, rate_label(self.fps), received, self.displayed, elapsed)
                self.info.set(f"{self.size} @ {rate_label(self.fps)} · received {received/elapsed:.1f} fps"
                              f" · displayed {self.displayed/elapsed:.1f} fps · {self.last_status}")
                self.received_before, self.displayed, self.sample_time = count, 0, now
            if self.capture_deadline is not None and now >= self.capture_deadline:
                self.capture_lost((self.capture_token, "No JPEG frames arrived"), None)
        self.refresh_confirmation(time.monotonic())
        self.root.after(12, self.tick)

    def close(self):
        self.log_event("shutdown", "Closing preview.")
        self.release()
        self.jobs.shutdown(wait=False)
        self.root.destroy()


def main():
    import argparse
    parser = argparse.ArgumentParser(description="Live K230 AI camera preview")
    parser.add_argument("--version", action="store_true", help="show the preview app version and exit")
    parser.add_argument("--size", default="1280x720")
    parser.add_argument("--fps", type=int, default=30)
    parser.add_argument("--ffmpeg", default=asset("ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"))
    args = parser.parse_args()
    if args.version:
        print_version()
        return
    try:
        dimensions(args.size)
    except ValueError as exc:
        parser.error(str(exc))
    if args.fps <= 0:
        parser.error("FPS must be positive")
    log = PreviewLog()
    log.event("startup", f"K230 Camera Preview {APP_VERSION} · decoder SDK {SDK_VERSION}",
              app_version=APP_VERSION, sdk_version=SDK_VERSION, platform=sys.platform,
              requested_resolution=args.size, requested_fps=args.fps)
    try:
        root = tk.Tk()
        preview = Preview(root, args.size, args.fps, args.ffmpeg, log)

        def report_callback_exception(exc_type, exc, trace):
            log.event("ui_error", "".join(traceback.format_exception(exc_type, exc, trace)),
                      level="ERROR")
            tk.Tk.report_callback_exception(root, exc_type, exc, trace)

        root.report_callback_exception = report_callback_exception
        preview.poll_log_panel()
        root.mainloop()
        preview.jobs.shutdown(wait=True)
        preview.log_capture_stops()
    except Exception as exc:
        log.event("preview_error", str(exc), level="ERROR")
        raise
    finally:
        log.close()


def print_version():
    version = f"K230 Camera Preview {APP_VERSION}"
    if sys.stdout is not None:
        print(version)
    elif sys.platform == "win32":
        # The portable Windows executable has a GUI entry point.
        import ctypes

        ctypes.windll.kernel32.AttachConsole(-1)
        try:
            with open("CONOUT$", "w") as console:
                print(version, file=console)
        except OSError:
            messagebox.showinfo("About / Versions", version)

