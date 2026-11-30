import importlib.util
import io
import queue
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location(
    "camera_baseline_serial", Path(__file__).resolve().parents[1] / "camera_baseline_serial.py"
)
serial_capture = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(serial_capture)


class FakePort:
    def __init__(self, respond, **settings):
        self.respond = respond
        self.settings = settings
        self.received = []
        self.output = queue.Queue()
        self.closed = False

    @property
    def in_waiting(self):
        return 1

    def read(self, size):
        try:
            return self.output.get(timeout=0.01)
        except queue.Empty:
            return b""

    def write(self, data):
        self.received.append(data)
        self.respond(self.output.put, data)
        return len(data)

    def close(self):
        self.closed = True


class SerialCaptureTests(unittest.TestCase):
    def setUp(self):
        self.console = io.StringIO()
        console = patch.object(sys, "stderr", self.console)
        console.start()
        self.addCleanup(console.stop)
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.log = Path(work.name) / "uart.log"
        self.capture = serial_capture.SerialCapture("fake", self.log, start_camera=True)
        self.marker = self.capture._marker.encode()
        self.port = None
        timeouts = patch.multiple(serial_capture, LOGIN_TIMEOUT=0.2, CLEANUP_TIMEOUT=0.2)
        timeouts.start()
        self.addCleanup(timeouts.stop)
        serial_module = patch.dict(sys.modules, {
            "serial": types.SimpleNamespace(
                Serial=self.open_port, EIGHTBITS=8, PARITY_NONE="N", STOPBITS_ONE=1, __version__="test"
            )
        })
        serial_module.start()
        self.addCleanup(serial_module.stop)
        self.addCleanup(self.capture.close)

    def open_port(self, path, **settings):
        self.assertEqual(path, "fake")
        self.port = FakePort(self.respond, **settings)
        return self.port

    def respond(self, output, data):
        if data == b"\r":
            output(b"root@board:~# ")
        elif b"id -u" in data:
            output(data + b"\r\n" + self.marker + b"_UID 0\r\n")
        elif data.startswith(b"bash -c "):
            output(data + b"\r\n" + self.marker + b"_ARMED\r\n"
                   b"k230-camera: UVC started (pid 42)\r\n")
        elif data == b"\x03":
            output(self.marker + b"_EXIT 130\r\n")

    def test_starts_and_stops_a_camera_from_an_existing_shell(self):
        self.capture.start()
        self.capture.close()
        self.assertTrue(self.port.closed)
        self.assertEqual(self.port.settings, {
            "baudrate": 115200, "bytesize": 8, "parity": "N", "stopbits": 1,
            "timeout": 0.1, "write_timeout": 1, "xonxoff": False, "rtscts": False, "dsrdtr": False,
        })
        self.assertIn(b"k230-camera --no-lcd", self.port.received[-2])
        self.assertEqual(self.port.received[-1], b"\x03")
        self.assertIn("k230-camera: UVC started (pid 42)", self.log.read_text())
        self.assertIn("Existing shell detected; no login needed", self.console.getvalue())
        self.assertIn("Root access verified", self.console.getvalue())
        self.assertIn("[UART fake] ", self.console.getvalue())

    def test_detects_root_prompt_with_terminal_control_sequences(self):
        shell_response = self.respond
        prompts = (
            (b"root@k230:~# ",),
            (b"\x1b[?2004hroot@k230:~# ",),
            (b"\x1b[?20", b"04hroot@k230:~# \x1b[", b"0m"),
            (b"\x1b]0;root@k230: ~\x07", b"\x1b[01;32mroot@k230\x1b[00m:\x1b[01;34m~\x1b[00m# "),
            (b"\x1b]0;root@k230: ~\x1b", b"\\root@k230:~# \r\n"),
        )
        for fragments in prompts:
            with self.subTest(fragments=fragments):
                self.capture = serial_capture.SerialCapture("fake", self.log, start_camera=True)
                self.addCleanup(self.capture.close)
                self.marker = self.capture._marker.encode()

                def respond(output, data):
                    if data == b"\r":
                        for fragment in fragments:
                            output(fragment)
                    else:
                        shell_response(output, data)

                self.respond = respond
                self.capture.start()
                self.capture.close()
                self.assertIn("Root access verified", self.console.getvalue())
                self.assertNotIn(b"root\r", self.port.received)
                self.assertIn(b"k230-camera --no-lcd", self.port.received[-2])
                if any(b"\x1b" in fragment for fragment in fragments):
                    self.assertIn("\x1b", self.log.read_text())
                    self.assertIn("\x1b", self.console.getvalue())

    def test_login_keeps_echoed_credentials_out_of_log(self):
        self.capture.username = "private_user"
        shell_response = self.respond

        def respond(output, data):
            if data == b"\r":
                output(b"board login: ")
            elif data == b"private_user\r":
                output(b"private_user\r\nPass")
                output(b"word: ")
            elif data == b"secret-password\r":
                output(b"secret-")
                output(b"password\r\n\x1b[?2004h\x1b[01;32mroot@board\x1b[00m:~# ")
            else:
                shell_response(output, data)

        self.respond = respond
        with patch.object(serial_capture, "_ask_password", return_value="secret-password"):
            self.capture.start()
        self.capture.close()
        log = self.log.read_text()
        self.assertNotIn("private_user", log)
        self.assertNotIn("secret", log)
        self.assertIn("UVC started", log)
        self.assertNotIn("private_user", self.console.getvalue())
        self.assertNotIn("secret", self.console.getvalue())
        self.assertIn("Authenticating; credential exchange is hidden", self.console.getvalue())
        self.assertIn("Waiting for board password entry", self.console.getvalue())

    def test_log_only_does_not_write_to_uart(self):
        self.capture.start_camera = False
        self.capture.baud = 57600
        self.capture.start()
        self.port.output.put(b"Linux ready\r\n")
        self.capture._wait_for(0, serial_capture.time.monotonic() + 1, lambda line: line == "Linux ready", "test data")
        self.capture.close()
        self.assertEqual(self.port.received, [])
        self.assertEqual(self.port.settings["baudrate"], 57600)
        self.assertRegex(self.log.read_text(), r"^\d{4}-\d\d-\d\dT.* Linux ready\n$")

    def test_does_not_interrupt_a_console_without_a_shell_prompt(self):
        self.respond = lambda output, data: output(b"U-Boot> ")
        with self.assertRaisesRegex(RuntimeError, "timed out waiting for a Linux login or shell prompt"):
            self.capture.start()
        self.capture.close()
        self.assertEqual(self.port.received, [b"\r"])

    def test_echo_streams_partial_prompts_and_fragmented_utf8_before_close(self):
        self.capture.start_camera = False
        self.capture.start()
        fragments = [b"board log", b"in: ", b"\r", b"\nBoot \xe4\xb8", b"\xad"]
        total = 0
        for fragment in fragments:
            total += len(fragment)
            self.port.output.put(fragment)
            with self.capture._condition:
                self.assertTrue(self.capture._condition.wait_for(
                    lambda: self.capture._received_bytes >= total, timeout=1,
                ))
            if total == len(fragments[0]):
                self.assertIn("[UART fake] board log", self.console.getvalue())
        self.assertIn("[UART fake] board login: \n[UART fake] Boot 中", self.console.getvalue())
        self.capture.close()
        self.assertIn("board login:", self.log.read_text())
        self.assertIn("Boot 中", self.log.read_text())

    def test_quiet_keeps_logging_and_status_messages(self):
        self.capture.quiet = True
        self.capture.start()
        self.capture.close()
        self.assertNotIn("[UART fake]", self.console.getvalue())
        self.assertIn("Waiting for a Linux login or shell prompt", self.console.getvalue())
        self.assertIn("Starting k230-camera --no-lcd", self.console.getvalue())
        self.assertIn("UVC started", self.log.read_text())

    def test_prompt_timeout_reports_port_baud_log_and_received_bytes(self):
        for output, expected in ((b"", "no UART bytes received"), (b"U-Boot> ", "received 8 UART bytes")):
            with self.subTest(output=output):
                self.capture = serial_capture.SerialCapture("fake", self.log, start_camera=True)
                self.addCleanup(self.capture.close)
                self.respond = lambda send, _data: send(output) if output else None
                with self.assertRaisesRegex(RuntimeError, "timed out waiting for a Linux login") as error:
                    self.capture.start()
                self.capture.close()
                message = str(error.exception)
                self.assertIn("port fake, 115200 baud", message)
                self.assertIn(expected, message)
                self.assertIn(str(self.log), message)

    def test_does_not_treat_echoed_probe_command_as_root_confirmation(self):
        self.respond = lambda output, data: output(b"root@board:~# " if data == b"\r" else data)
        with self.assertRaisesRegex(RuntimeError, "timed out waiting for root verification"):
            self.capture.start()
        self.capture.close()
        self.assertEqual(len(self.port.received), 2)

    def test_does_not_interrupt_an_existing_camera(self):
        shell_response = self.respond

        def respond(output, data):
            if data.startswith(b"bash -c "):
                output(b"k230-camera: another instance is running\r\n"
                       + self.marker + b"_EXIT 1\r\n")
            else:
                shell_response(output, data)

        self.respond = respond
        with self.assertRaisesRegex(RuntimeError, "exited during startup with status 1"):
            self.capture.start()
        self.capture.close()
        self.assertNotIn(b"\x03", self.port.received)
        self.assertIn("another instance is running", self.log.read_text())

    def test_cleanup_timeout_preserves_log_and_closes_port(self):
        shell_response = self.respond
        self.respond = lambda output, data: data == b"\x03" or shell_response(output, data)
        self.capture.start()
        with self.assertRaisesRegex(RuntimeError, "did not acknowledge Ctrl-C"):
            self.capture.close()
        self.assertTrue(self.port.closed)
        self.assertIn("UVC started", self.log.read_text())

    def test_cleanup_reports_camera_restore_failure(self):
        shell_response = self.respond

        def respond(output, data):
            if data == b"\x03":
                output(b"^Ck230-camera: ADB/MTP restore failed\r\n" + self.marker + b"_EXIT 130\r\n")
            else:
                shell_response(output, data)

        self.respond = respond
        self.capture.start()
        with self.assertRaisesRegex(RuntimeError, "ADB/MTP restore failed"):
            self.capture.close()
        self.assertTrue(self.port.closed)


if __name__ == "__main__":
    unittest.main()
