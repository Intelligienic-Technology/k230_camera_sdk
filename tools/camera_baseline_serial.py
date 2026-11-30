"""Optional UART capture and foreground camera control for the baseline tool."""

from collections import deque
import codecs
from datetime import datetime, timezone
import getpass
from pathlib import Path
import re
import shlex
import signal
import sys
import threading
import time
import uuid
import warnings


LOGIN_TIMEOUT = 60
START_TIMEOUT = 60
CLEANUP_TIMEOUT = 30
_TERMINAL_ESCAPE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))"
)
_LOGIN = re.compile(r"^(?:[\w.-]+ )?login:\s*$", re.IGNORECASE)
_PASSWORD = re.compile(r"^password:\s*$", re.IGNORECASE)
_SHELL = re.compile(r"^(?:[\w.-]+@[^\r\n]+|(?:ba)?sh-[\d.]+|/[^\r\n]*|)[#$]\s*$")
_UVC_STARTED = re.compile(r"^k230-camera: UVC started \(pid \d+\)$")
_CLEANUP_FAILURES = (
    "k230-camera: gadget cleanup failed",
    "k230-camera: ADB/MTP restore failed",
    "k230-camera: ADB/MTP controller was not rebound",
)


def _terminal_text(text):
    """Remove complete CSI/OSC sequences for matching, retaining raw UART logs."""
    return _TERMINAL_ESCAPE.sub("", text)


def _ask_password(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise RuntimeError("timed out waiting for serial login")

    if sys.platform == "win32":
        return _ask_windows_password(deadline)

    def timeout(_signum, _frame):
        raise RuntimeError("timed out waiting for the serial password")

    # The CLI calls this from the main thread.
    previous_handler = signal.signal(signal.SIGALRM, timeout)
    previous_timer = signal.setitimer(signal.ITIMER_REAL, remaining)
    started = time.monotonic()
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            try:
                return getpass.getpass("Board serial password: ")
            except (getpass.GetPassWarning, EOFError) as exc:
                raise RuntimeError("serial login requires a private terminal for password entry") from exc
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)
        if previous_timer[0]:
            delay = max(0.001, previous_timer[0] - (time.monotonic() - started))
            signal.setitimer(signal.ITIMER_REAL, delay, previous_timer[1])


def _ask_windows_password(deadline):
    import msvcrt

    if not sys.stdin.isatty():
        raise RuntimeError("serial login requires a private terminal for password entry")
    sys.stderr.write("Board serial password: ")
    sys.stderr.flush()
    characters = []
    try:
        while time.monotonic() < deadline:
            if not msvcrt.kbhit():
                time.sleep(0.025)
                continue
            key = msvcrt.getwch()
            if key in ("\x00", "\xe0"):
                msvcrt.getwch()
            elif key == "\x03":
                raise KeyboardInterrupt
            elif key == "\r":
                return "".join(characters)
            elif key == "\b":
                if characters:
                    characters.pop()
            else:
                characters.append(key)
        raise RuntimeError("timed out waiting for the serial password")
    finally:
        sys.stderr.write("\n")


class SerialCapture:
    def __init__(self, port, log_path, *, baud=115200, start_camera=False, username="root", quiet=False):
        self.port = port
        self.log_path = Path(log_path)
        self.baud = baud
        self.start_camera = start_camera
        self.username = username
        self.quiet = quiet
        self.pyserial_version = None
        self._serial = None
        self._log = None
        self._thread = None
        self._condition = threading.Condition()
        self._stop = threading.Event()
        self._error = None
        self._lines = deque(maxlen=256)
        self._pending = bytearray()
        self._sequence = 0
        self._private = False
        self._marker = f"K230_BASELINE_{uuid.uuid4().hex}"
        self._armed = False
        self._launch_sent = False
        self._exit_status = None
        self._uvc_started = False
        self._cleanup_failure = None
        self._received_bytes = 0
        self._console_lock = threading.Lock()
        self._console_line_open = False
        self._echo_last_cr = False
        self._echo_decoder = codecs.getincrementaldecoder("utf-8")("backslashreplace")

    def start(self):
        try:
            import serial
        except ImportError as exc:
            raise RuntimeError("serial capture requires pyserial (python3 -m pip install pyserial)") from exc
        self.pyserial_version = getattr(serial, "__version__", None)
        self._log = self.log_path.open("w", encoding="utf-8", buffering=1)
        self._serial = serial.Serial(
            self.port,
            baudrate=self.baud,
            bytesize=serial.EIGHTBITS,
            parity=serial.PARITY_NONE,
            stopbits=serial.STOPBITS_ONE,
            timeout=0.1,
            write_timeout=1,
            xonxoff=False,
            rtscts=False,
            dsrdtr=False,
        )
        self._status(f"Opened at {self.baud} baud; logging to {self.log_path}")
        self._thread = threading.Thread(target=self._read_uart, daemon=True)
        self._thread.start()
        if self.start_camera:
            self._login()
            self._start_foreground()

    def _write(self, data):
        if self._serial.write(data) != len(data):
            raise RuntimeError("incomplete UART write")

    def _log_line(self, line):
        timestamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        self._log.write(f"{timestamp} {line}\n")

    def _console_write(self, text):
        try:
            sys.stderr.write(text)
            sys.stderr.flush()
        except (OSError, UnicodeError):
            # A closed output pipe must not stop UART capture or camera cleanup.
            self.quiet = True

    def _status(self, message):
        with self._console_lock:
            prefix = "\n" if self._console_line_open else ""
            self._console_line_open = False
            self._console_write(f"{prefix}[serial {self.port}] {message}\n")

    def _echo_uart(self, data, *, final=False):
        if self.quiet or self._private:
            return
        text = self._echo_decoder.decode(data, final=final)
        with self._console_lock:
            output = []
            for character in text:
                if character == "\n" and self._echo_last_cr:
                    self._echo_last_cr = False
                    continue
                self._echo_last_cr = character == "\r"
                if character in "\r\n":
                    output.append("\n")
                    self._console_line_open = False
                else:
                    if not self._console_line_open:
                        output.append(f"[UART {self.port}] ")
                        self._console_line_open = True
                    output.append(character)
            if output:
                self._console_write("".join(output))

    def _timeout(self, purpose):
        received = (f"received {self._received_bytes} UART bytes" if self._received_bytes
                    else "no UART bytes received")
        return RuntimeError(
            f"timed out waiting for {purpose} on the serial console "
            f"(port {self.port}, {self.baud} baud; {received}; serial log: {self.log_path})"
        )

    def _handle_line(self):
        if not self._pending:
            return
        raw_line = self._pending.decode("utf-8", errors="backslashreplace")
        line = _terminal_text(raw_line)
        self._pending.clear()
        if self._private:
            if (_LOGIN.fullmatch(line) or _PASSWORD.fullmatch(line) or _SHELL.fullmatch(line)
                    or line.startswith(f"{self._marker}_UID ")):
                self._lines.append((self._sequence, line))
            return
        self._lines.append((self._sequence, line))
        if self._log is not None:
            self._log_line(raw_line)
        if line.startswith("^C"):
            line = line[2:]
        if line == f"{self._marker}_ARMED":
            self._armed = True
        if line.startswith(f"{self._marker}_EXIT "):
            status = line.split()[-1]
            if status.isdecimal():
                self._exit_status = int(status)
        if self._armed and _UVC_STARTED.fullmatch(line):
            self._uvc_started = True
        if self._armed and line in _CLEANUP_FAILURES:
            self._cleanup_failure = line

    def _read_uart(self):
        try:
            while not self._stop.is_set():
                data = self._serial.read(min(self._serial.in_waiting, 4096) or 1)
                if not data:
                    continue
                with self._condition:
                    self._sequence += 1
                    self._received_bytes += len(data)
                    self._echo_uart(data)
                    for byte in data:
                        if byte in (10, 13):
                            self._handle_line()
                        else:
                            self._pending.append(byte)
                            if len(self._pending) >= 8192:
                                self._handle_line()
                    self._condition.notify_all()
            with self._condition:
                self._echo_uart(b"", final=True)
                self._handle_line()
        except Exception as exc:
            with self._condition:
                self._error = exc
                self._condition.notify_all()

    def _send(self, data):
        with self._condition:
            cursor = self._sequence
            self._write(data)
            return cursor

    def _wait_for(self, cursor, deadline, matcher, purpose, *, allow_partial=True):
        with self._condition:
            while True:
                self._check_reader()
                for sequence, line in self._lines:
                    if sequence > cursor and matcher(line):
                        return line
                if allow_partial and self._sequence > cursor:
                    pending = _terminal_text(self._pending.decode("utf-8", errors="backslashreplace"))
                    if matcher(pending):
                        return pending
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise self._timeout(purpose)
                self._condition.wait(remaining)

    def _check_reader(self):
        if self._error is not None:
            raise RuntimeError(f"UART capture failed: {self._error}") from self._error

    def _login(self):
        if not re.fullmatch(r"[A-Za-z_][\w.-]*", self.username, flags=re.ASCII):
            raise RuntimeError("invalid board serial username")
        deadline = time.monotonic() + LOGIN_TIMEOUT
        self._status(f"Waiting for a Linux login or shell prompt (up to {LOGIN_TIMEOUT:g} s)")
        cursor = self._send(b"\r")
        prompt = self._wait_for(cursor, deadline, lambda line: _LOGIN.fullmatch(line) or _SHELL.fullmatch(line),
                                "a Linux login or shell prompt")
        if _LOGIN.fullmatch(prompt):
            with self._condition:
                self._private = True
                self._echo_decoder.reset()
                self._echo_last_cr = False
                self._lines.clear()
                self._pending.clear()
            self._status("Authenticating; credential exchange is hidden")
            cursor = self._send(self.username.encode("ascii") + b"\r")
            prompt = self._wait_for(cursor, deadline, lambda line: _PASSWORD.fullmatch(line)
                                    or _SHELL.fullmatch(line), "the password or shell prompt")
            if _PASSWORD.fullmatch(prompt):
                self._status("Waiting for board password entry")
                password = _ask_password(deadline)
                if any(ord(char) < 32 or char == "\x7f" for char in password):
                    raise RuntimeError("board serial password contains an unsupported control character")
                cursor = self._send(password.encode("utf-8") + b"\r")
                del password
                prompt = self._wait_for(cursor, deadline, lambda line: _LOGIN.fullmatch(line)
                                        or _SHELL.fullmatch(line), "the authenticated shell prompt")
                if _LOGIN.fullmatch(prompt):
                    raise RuntimeError("board serial login was rejected")
        else:
            self._status("Existing shell detected; no login needed")

        self._status("Verifying root access")
        marker_prefix, marker_suffix = self._marker.rsplit("_", 1)
        probe = f"printf '\\n%s%s_UID %s\\n' '{marker_prefix}_' '{marker_suffix}' \"$(id -u)\""
        cursor = self._send(probe.encode("ascii") + b"\r")
        prefix = f"{self._marker}_UID "
        result = self._wait_for(cursor, deadline, re.compile(re.escape(prefix) + r"\d+").fullmatch,
                                "root verification", allow_partial=False)
        if result != f"{prefix}0":
            raise RuntimeError("the board serial shell must be running as root")
        with self._condition:
            self._lines.clear()
            self._pending.clear()
            self._private = False
        self._status("Root access verified")

    def _start_foreground(self):
        self._status("Starting k230-camera --no-lcd")
        marker_prefix, marker_suffix = self._marker.rsplit("_", 1)
        marker_args = f"'{marker_prefix}_' '{marker_suffix}'"
        script = (
            f"""finish() {{ status=$?; printf '\\n%s%s_EXIT %s\\n' {marker_args} "$status"; }}; """
            "trap finish EXIT; trap 'exit 130' INT; "
            """if [ -e /run/k230-camera/lock ]; then """
            """flock -n /run/k230-camera/lock true || { echo 'k230-camera: another instance is running'; exit 1; }; fi; """
            """if [ -e /sys/kernel/config/usb_gadget/uvc_g1 ] || """
            """{ command -v pgrep >/dev/null 2>&1 && pgrep -x uvc-gadget >/dev/null; }; then """
            """echo 'k230-camera: UVC is already active'; exit 1; fi; """
            f"""printf '\\n%s%s_ARMED\\n' {marker_args}; k230-camera --no-lcd"""
        )
        command = "bash -c " + shlex.quote(script)
        with self._condition:
            self._launch_sent = True
            self._write(command.encode("ascii") + b"\r")
        deadline = time.monotonic() + START_TIMEOUT
        with self._condition:
            while not self._uvc_started:
                self._check_reader()
                if self._exit_status is not None:
                    raise RuntimeError(f"board camera exited during startup with status {self._exit_status}")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise self._timeout("the board UVC process to start")
                self._condition.wait(remaining)
            if self._exit_status is not None:
                raise RuntimeError(f"board camera exited during startup with status {self._exit_status}")
        self._status("Camera process started")

    def _stop_foreground(self):
        deadline = time.monotonic() + CLEANUP_TIMEOUT
        with self._condition:
            interrupted = False
            while self._exit_status is None:
                self._check_reader()
                if self._armed and not interrupted:
                    self._write(b"\x03")
                    interrupted = True
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    detail = "camera shell did not acknowledge Ctrl-C" if interrupted else "camera shell never acknowledged startup"
                    raise RuntimeError(f"serial camera cleanup timed out: {detail}")
                self._condition.wait(remaining)
            if self._cleanup_failure:
                raise RuntimeError(self._cleanup_failure)
            if self._uvc_started and not interrupted:
                raise RuntimeError(f"board camera exited before cleanup with status {self._exit_status}")
            if interrupted and self._exit_status not in (0, 130):
                raise RuntimeError(f"board camera cleanup exited with status {self._exit_status}")

    def close(self):
        if self._log is None:
            return
        error = None
        try:
            if self._launch_sent:
                self._stop_foreground()
            self._check_reader()
        except Exception as exc:
            error = exc
        finally:
            self._stop.set()
            try:
                if self._thread is not None and self._thread.is_alive():
                    self._thread.join(timeout=1)
                if self._serial is not None:
                    self._serial.close()
                if self._thread is not None and self._thread.is_alive():
                    self._thread.join(timeout=1)
                    if self._thread.is_alive():
                        raise RuntimeError("UART reader did not stop before the serial port was closed")
                if error is None:
                    self._check_reader()
            except Exception as exc:
                if error is not None:
                    raise RuntimeError(f"{error}; UART close failed: {exc}") from exc
                raise
            finally:
                self._log.close()
                self._log = None
                self._lines.clear()
                self._pending.clear()
        if error is not None:
            raise error
