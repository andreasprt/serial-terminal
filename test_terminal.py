import gc
import json
import tempfile
import time
import tkinter as tk
import unittest
from pathlib import Path
from queue import Queue
from unittest.mock import MagicMock, PropertyMock, patch

import serial

from serial_terminal import TerminalApp
from terminal_core import (
    HISTORY_LIMIT, LinkState, Macro, PortSettings, Preferences, SentMessage, SerialSession, TextDecoder,
    Traffic, coalesce, encode_command,
)


class TerminalTests(unittest.TestCase):
    def test_input_encoding(self):
        for ending, expected in (("None", b""), ("CR", b"\r"), ("LF", b"\n"), ("CRLF", b"\r\n")):
            self.assertEqual(encode_command("AT", "Text", ending), b"AT" + expected)
        self.assertEqual(encode_command("00 0d\n0A\tff", "Hex", "CRLF"), b"\x00\r\n\xff")
        for malformed in ("", "F", "FF XY", "0xFF"):
            with self.assertRaises(ValueError):
                encode_command(malformed, "Hex", "None")

    def test_preferences_and_batching(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "settings.json"
            state = Preferences(PortSettings("COM17"), [Macro("Test", "Hex", "00 FF", "None")])
            state.save(path)
            self.assertEqual(Preferences.load(path), state)
            legacy = json.loads(path.read_text(encoding="utf-8"))
            del legacy["history"]
            path.write_text(json.dumps(legacy), encoding="utf-8")
            self.assertEqual(Preferences.load(path), state)
            state.macros.clear()
            state.save(path)
            self.assertEqual(Preferences.load(path), state)
            self.assertEqual(list(Path(folder).iterdir()), [path])
        records = coalesce([Traffic("RX", b"ab"), Traffic("RX", b"c"), Traffic("TX", b"d")])
        self.assertEqual([(record.direction, record.data) for record in records], [("RX", b"abc"), ("TX", b"d")])
        decoder = TextDecoder()
        self.assertEqual(decoder.format(Traffic("RX", b"\xc3")), "")
        self.assertEqual(decoder.format(Traffic("RX", b"\xa9\x00\r\n\xff")), r"é\x00\r\n\xff")

    def test_legacy_text_modes_round_trip(self):
        legacy = {
            "macros": [{"name": "Café", "mode": "Teks", "command": "ATé", "ending": "CRLF"}],
            "history": [{"port": "COM17", "command": "ATé", "mode": "Teks", "ending": "LF",
                         "when": "2026-12-04T09:00:00"}],
        }
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "settings.json"
            path.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")
            state = Preferences.load(path)
            self.assertEqual(state.macros, [Macro("Café", "Text", "ATé", "CRLF")])
            self.assertEqual(state.history, [SentMessage("COM17", "ATé", "Text", "LF", "2026-12-04T09:00:00")])
            for entry, expected in ((state.macros[0], b"AT\xc3\xa9\r\n"), (state.history[0], b"AT\xc3\xa9\n")):
                self.assertEqual(encode_command(entry.command, entry.mode, entry.ending), expected)
            state.save(path)
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(saved["macros"], legacy["macros"])
            self.assertEqual(saved["history"], legacy["history"])
            self.assertEqual(Preferences.load(path), state)

    def test_failed_open_and_reconnect(self):
        events = Queue()
        failed = SerialSession(PortSettings("COM99"), events)
        with patch("terminal_core.serial.serial_for_url", side_effect=serial.SerialException("Port is busy")):
            failed.start()
            self.assertEqual(events.get(timeout=3), LinkState(False, "Port is busy"))
        reopened = SerialSession(PortSettings("loop://"), events)
        reopened.start()
        try:
            self.assertEqual(events.get(timeout=3), LinkState(True))
        finally:
            reopened.stop()
        self.assertEqual(events.get(timeout=3), LinkState(False))

    def test_disconnect_during_read_closes_the_port(self):
        events = Queue()
        session = SerialSession(PortSettings("COM99"), events)
        backend = MagicMock()
        port = backend.__enter__.return_value
        message = "Adapter unplugged"
        type(port).in_waiting = PropertyMock(side_effect=serial.SerialException(message))
        with patch("terminal_core.serial.serial_for_url", return_value=backend):
            session.start()
            self.assertEqual(events.get(timeout=3), LinkState(True))
            self.assertEqual(events.get(timeout=3), LinkState(False, message))
        backend.__exit__.assert_called_once()

    def test_partial_write_reports_bytes_without_recording_a_sent_message(self):
        events = Queue()
        session = SerialSession(PortSettings("COM99"), events)
        backend = MagicMock()
        port = backend.__enter__.return_value

        def wait_for_data(_size):
            time.sleep(0.005)
            return b""

        port.in_waiting = 0
        port.read.side_effect = wait_for_data
        port.write.side_effect = [2, serial.SerialTimeoutException("Write timed out")]
        with patch("terminal_core.serial.serial_for_url", return_value=backend):
            session.start()
            try:
                self.assertEqual(events.get(timeout=3), LinkState(True))
                session.send("00 0D 0A FF", "Hex", "None")
                traffic = events.get(timeout=3)
                self.assertIsInstance(traffic, Traffic)
                self.assertEqual((traffic.direction, traffic.data), ("TX", b"\x00\r"))
                disconnected = events.get(timeout=3)
                self.assertIsInstance(disconnected, LinkState)
                self.assertFalse(disconnected.connected)
                self.assertIn("Write timed out", disconnected.error)
                self.assertTrue(events.empty())
            finally:
                session.stop()

    def test_filtered_history_can_create_a_macro_from_the_selected_message(self):
        try:
            root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(str(error))
        self.addCleanup(gc.collect)
        root.withdraw()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "settings.json"
            messages = [
                SentMessage("COM7", "AT", "Text", "CRLF"),
                SentMessage("COM7", "AT", "Text", "LF"),
                SentMessage("COM8", "AT", "Text", "CRLF"),
                SentMessage("COM7", "41 54 0d 0a", "Hex", "None"),
            ]
            Preferences(history=messages).save(path)
            app = TerminalApp(root, path)
            try:
                all_rows = app.sent_view.get_children()
                self.assertEqual(len(all_rows), len(messages))
                self.assertEqual([app.sent_view.set(row, "mode") for row in all_rows], ["Hex", "Text", "Text", "Text"])
                app.hide_duplicates.set(True)
                app._refresh_sent_view()
                visible = app.sent_view.get_children()
                self.assertEqual(visible, all_rows[:3])
                app.recall(-1)
                self.assertEqual((app.command.get(), app.mode.get()), ("41 54 0d 0a", "Hex"))
                app.recall(-1)
                self.assertEqual((app.command.get(), app.ending.get()), ("AT", "CRLF"))
                app.recall(-1)
                self.assertEqual((app.command.get(), app.ending.get()), ("AT", "LF"))

                event = tk.Event()
                event.type = tk.EventType.ButtonPress
                event.y, event.x_root, event.y_root = 10, 100, 200
                with patch.object(app.sent_view, "identify_row", return_value=visible[0]), \
                        patch.object(app.sent_menu, "tk_popup") as popup:
                    self.assertEqual(app._show_sent_menu(event), "break")
                popup.assert_called_once_with(100, 200)
                with patch.object(tk.Toplevel, "grab_set"):
                    app.sent_menu.invoke(0)
                dialog = next(child for child in root.winfo_children() if isinstance(child, tk.Toplevel))
                form = dialog.winfo_children()[0]
                fields = [form.grid_slaves(row=row, column=1)[0] for row in range(4)]
                self.assertEqual([field.get() for field in fields], ["", "Hex", "None", "41 54 0d 0a"])
                fields[0].insert(0, "Ping hex")
                buttons = form.grid_slaves(row=5)[0].winfo_children()
                next(button for button in buttons if button.cget("text") == "Save").invoke()
                saved = Preferences.load(path)
                self.assertEqual(saved.macros, [Macro("Ping hex", "Hex", "41 54 0d 0a", "None")])
                self.assertEqual(saved.history, messages)
                app.hide_duplicates.set(False)
                app._refresh_sent_view()
                self.assertEqual(app.sent_view.get_children(), all_rows)
            finally:
                root.destroy()

    def test_loopback_from_ui_saves_log_and_macros(self):
        try:
            root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(str(error))
        self.addCleanup(gc.collect)
        root.withdraw()

        def pump_until(condition):
            deadline = time.monotonic() + 6
            while not condition():
                self.assertLess(time.monotonic(), deadline, app.status.get())
                root.update()
                time.sleep(0.005)

        with tempfile.TemporaryDirectory() as folder:
            settings = Path(folder) / "settings.json"
            log = Path(folder) / "capture.log"
            Preferences(macros=[Macro("Ping", "Text", "AT", "CRLF")]).save(settings)
            app = TerminalApp(root, settings)
            try:
                app.port.set("loop://")
                app.toggle_connection()
                pump_until(lambda: app.connected)
                with patch("serial_terminal.filedialog.asksaveasfilename", return_value=str(log)):
                    app.toggle_log()
                app.mode.set("Hex")
                app.command.set("00 0D 0A FF")
                app.send_input()
                pump_until(lambda: app.rx == app.tx == 4 and len(app.prefs.history) == 1)
                app.command.set("invalid")
                app.send_input()
                self.assertEqual(app.status.get(), "Enter hex bytes as pairs from 00 to FF.")
                app.mode.set("Text")
                app.recall(-1)
                self.assertEqual((app.command.get(), app.mode.get()), ("00 0D 0A FF", "Hex"))
                app.macro_buttons[0].invoke()
                pump_until(lambda: app.rx == app.tx == 8 and len(app.prefs.history) == 2)
                app.mode.set("Text")
                app.ending.set("CRLF")
                app.command.set("AT")
                app.send_input()
                pump_until(lambda: app.rx == app.tx == 12 and len(app.prefs.history) == 3)
                app.display.set("Hex")
                app.redraw_log()
                self.assertIn("41 54 0D 0A", app.monitor.get("1.0", "end"))
                with patch.object(root, "clipboard_clear"), patch.object(root, "clipboard_append") as copy:
                    app.copy_log()
                self.assertIn("00 0D 0A FF", copy.call_args.args[0])
                app.clear_log()
                self.assertFalse(app.records)
                app.toggle_log()
                logged = {direction: bytearray() for direction in ("RX", "TX")}
                for line in log.read_text(encoding="utf-8").splitlines():
                    _, direction, data = line.split(" ", 2)
                    logged[direction].extend(bytes.fromhex(data))
                self.assertEqual(logged["TX"], b"\x00\r\n\xffAT\r\nAT\r\n")
                self.assertEqual(logged["RX"], logged["TX"])
                saved = Preferences.load(settings)
                self.assertEqual(saved.macros[0].name, "Ping")
                self.assertEqual([(message.command, message.mode, message.ending) for message in saved.history],
                                 [("00 0D 0A FF", "Hex", "CRLF"), ("AT", "Text", "CRLF"), ("AT", "Text", "CRLF")])
                app.toggle_connection()
                pump_until(lambda: app.session is None)
                app.toggle_connection()
                pump_until(lambda: app.connected)
            finally:
                if app.session:
                    app.toggle_connection()
                    pump_until(lambda: app.session is None)
                app._stop_log()
                root.destroy()

            reopened = tk.Tk()
            reopened.withdraw()
            try:
                app = TerminalApp(reopened, settings)
                rows = app.sent_view.get_children()
                self.assertEqual([app.sent_view.set(row, "command") for row in rows], ["AT", "AT", "00 0D 0A FF"])
                app.sent_view.focus(rows[-1])
                event = tk.Event()
                event.type = tk.EventType.KeyPress
                app._load_sent_row(event)
                self.assertEqual((app.command.get(), app.mode.get(), app.ending.get()), ("00 0D 0A FF", "Hex", "CRLF"))
                self.assertEqual((app.tx, app.rx), (0, 0))
                app.recall(-1)
                self.assertEqual((app.command.get(), app.mode.get(), app.ending.get()), ("AT", "Text", "CRLF"))
                for number in range(HISTORY_LIMIT + 1):
                    app.events.put(SentMessage("COM9", f"AT{number}", "Text", "None"))
                app._drain_events(HISTORY_LIMIT + 1)
                saved = Preferences.load(settings).history
                self.assertEqual(len(saved), HISTORY_LIMIT)
                self.assertEqual((saved[0].command, saved[-1].command), ("AT1", "AT100"))
                self.assertEqual(len(app.sent_view.get_children()), HISTORY_LIMIT)
            finally:
                reopened.destroy()


if __name__ == "__main__":
    unittest.main()
