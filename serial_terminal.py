import os
import tkinter as tk
from collections import deque
from pathlib import Path
from queue import Full, Queue
from tkinter import filedialog, messagebox, ttk
from typing import TextIO

from serial.tools.list_ports import comports

from terminal_core import (
    FLOW_CONTROL, HISTORY_LIMIT, LINE_ENDINGS, LinkState, Macro, PortSettings, Preferences,
    SentMessage, SerialSession, TextDecoder, Traffic, coalesce, encode_command,
)


APP_NAME = "Serial Terminal"
POLL_MS = 25
SCROLLBACK = 2000


class TerminalApp:
    def __init__(self, root: tk.Tk, settings_path: Path) -> None:
        self.root = root
        self.settings_path = settings_path
        self.status = tk.StringVar(value="Disconnected")
        try:
            self.prefs = Preferences.load(settings_path)
        except (OSError, ValueError, TypeError) as error:
            self.prefs = Preferences()
            self.status.set(f"Could not read settings. {error}")

        self.events: Queue[Traffic | LinkState | SentMessage] = Queue()
        self.session: SerialSession | None = None
        self.connected = False
        self.closing = False
        self.log: TextIO | None = None
        self.records: deque[Traffic] = deque(maxlen=SCROLLBACK)
        self.decoder = TextDecoder()
        self.rx = self.tx = 0
        self.history_position = 0
        self.history_draft = ("", "Text", "CRLF")
        self.hide_duplicates = tk.BooleanVar(value=False)
        self.sent_rows: dict[str, SentMessage] = {}
        self._macro_source: SentMessage | None = None
        self.port = tk.StringVar(value=self.prefs.port.port)
        self.baud = tk.StringVar(value=str(self.prefs.port.baudrate))
        self.bits = tk.StringVar(value=str(self.prefs.port.bytesize))
        self.parity = tk.StringVar(value=self.prefs.port.parity)
        self.stopbits = tk.StringVar(value=f"{self.prefs.port.stopbits:g}")
        self.flow = tk.StringVar(value=self.prefs.port.flow)
        self.mode = tk.StringVar(value="Text")
        self.ending = tk.StringVar(value="CRLF")
        self.command = tk.StringVar()
        self.display = tk.StringVar(value="Text")
        self.autoscroll = tk.BooleanVar(value=True)
        self.counter = tk.StringVar(value="RX 0 B   TX 0 B")
        self.log_status = tk.StringVar(value="")
        self.macro_buttons: list[ttk.Button] = []

        root.title(APP_NAME)
        root.geometry("1030x610")
        root.minsize(830, 500)
        root.protocol("WM_DELETE_WINDOW", self.close)
        self._build()
        self.refresh_ports()
        self._set_controls()
        root.after(POLL_MS, self._poll)

    def _build(self) -> None:
        root = self.root
        frame = ttk.Frame(root, padding=12)
        frame.pack(fill="both", expand=True)
        connection = ttk.LabelFrame(frame, text="Serial Connection", padding=8)
        connection.pack(fill="x", pady=(0, 9))
        settings = (
            ("COM Port", self.port, (), 9),
            ("Baud Rate", self.baud, (9600, 19200, 38400, 57600, 115200, 230400, 256000, 460800, 921600), 10),
            ("Data Bits", self.bits, (5, 6, 7, 8), 5),
            ("Parity", self.parity, ("N", "E", "O", "M", "S"), 5),
            ("Stop Bits", self.stopbits, (1, 1.5, 2), 6),
            ("Flow Control", self.flow, FLOW_CONTROL, 11),
        )
        self.connection_inputs = []
        for column, (label, variable, values, width) in enumerate(settings):
            ttk.Label(connection, text=label).grid(row=0, column=column, sticky="w", padx=(0, 8))
            combo = ttk.Combobox(connection, values=values, textvariable=variable, width=width,
                                 state="normal" if variable is self.baud else "readonly")
            combo.grid(row=1, column=column, sticky="w", padx=(0, 8), pady=(4, 0))
            self.connection_inputs.append(combo)
        self.port_list = self.connection_inputs[0]
        self.refresh_button = ttk.Button(connection, text="Refresh", command=self.refresh_ports)
        self.refresh_button.grid(row=1, column=6, padx=(0, 6), pady=(4, 0))
        self.connect_button = ttk.Button(connection, text="Connect", command=self.toggle_connection)
        self.connect_button.grid(row=1, column=7, pady=(4, 0))

        history_panel = ttk.LabelFrame(frame, text="Sent Messages", padding=5)
        history_panel.pack(fill="x", pady=(0, 8))
        ttk.Checkbutton(history_panel, text="Hide Duplicates", variable=self.hide_duplicates,
                        command=self._refresh_sent_view).pack(anchor="w", pady=(0, 4))
        history_scroll = ttk.Scrollbar(history_panel)
        history_scroll.pack(side="right", fill="y")
        self.sent_view = ttk.Treeview(
            history_panel, columns=("time", "port", "mode", "command"),
            show="headings", selectmode="browse", height=4, yscrollcommand=history_scroll.set,
        )
        self.sent_view.pack(fill="x", expand=True)
        history_scroll.configure(command=self.sent_view.yview)
        for column, label, width in (
            ("time", "Time", 150), ("port", "Port", 80),
            ("mode", "Mode", 55), ("command", "Message", 400),
        ):
            self.sent_view.heading(column, text=label, anchor="w")
            self.sent_view.column(column, width=width, stretch=column == "command")
        self._refresh_sent_view()
        self.sent_menu = tk.Menu(self.sent_view, tearoff=False)
        self.sent_menu.add_command(label="Add to Macros",
                                   command=lambda: self.edit_macro(message=self._macro_source))
        self.sent_view.bind("<Double-1>", self._load_sent_row)
        self.sent_view.bind("<Return>", self._load_sent_row)
        self.sent_view.bind("<Button-3>", self._show_sent_menu)
        self.sent_view.bind("<Shift-F10>", self._show_sent_menu)

        monitor_tools = ttk.Frame(frame)
        monitor_tools.pack(fill="x", pady=(0, 5))
        ttk.Label(monitor_tools, text="RX/TX Monitor").pack(side="left", padx=(0, 8))
        view = ttk.Combobox(monitor_tools, textvariable=self.display, values=("Text", "Hex"),
                            width=6, state="readonly")
        view.pack(side="left", padx=(0, 8))
        view.bind("<<ComboboxSelected>>", self.redraw_log)
        ttk.Checkbutton(monitor_tools, text="Auto-scroll", variable=self.autoscroll,
                        command=self.follow_log).pack(side="left")
        self.log_button = ttk.Button(monitor_tools, text="Record Log…", command=self.toggle_log)
        self.log_button.pack(side="right")
        ttk.Button(monitor_tools, text="Clear", command=self.clear_log).pack(side="right", padx=5)
        ttk.Button(monitor_tools, text="Copy", command=self.copy_log).pack(side="right")

        center = ttk.Frame(frame)
        center.pack(fill="both", expand=True)
        center.columnconfigure(0, weight=1)
        center.rowconfigure(0, weight=1)
        monitor_frame = ttk.Frame(center)
        monitor_frame.grid(row=0, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(monitor_frame)
        scrollbar.pack(side="right", fill="y")
        self.monitor = tk.Text(
            monitor_frame, wrap="char", state="disabled", yscrollcommand=scrollbar.set,
            background="#111820", foreground="#E2E8F0", selectbackground="#356385",
            selectforeground="#FFFFFF", font=("Consolas", 11), relief="flat", padx=10, pady=8,
            width=1, height=1, takefocus=True,
        )
        self.monitor.tag_configure("RX", foreground="#BCE9FF")
        self.monitor.tag_configure("TX", foreground="#FFD4A1")
        self.monitor.pack(fill="both", expand=True)
        scrollbar.configure(command=self.monitor.yview)

        macro_panel = ttk.LabelFrame(center, text="Macros", padding=6)
        macro_panel.grid(row=0, column=1, padx=(9, 0), sticky="ns")
        ttk.Button(macro_panel, text="Add Macro…", command=self.edit_macro).pack(fill="x", pady=(0, 4))
        macro_scroll = ttk.Scrollbar(macro_panel)
        macro_scroll.pack(side="right", fill="y")
        canvas = tk.Canvas(macro_panel, width=205, height=1, borderwidth=0, highlightthickness=0,
                           yscrollcommand=macro_scroll.set)
        canvas.pack(side="left", fill="both", expand=True)
        macro_scroll.configure(command=canvas.yview)
        self.macro_rows = ttk.Frame(canvas)
        rows_window = canvas.create_window((0, 0), window=self.macro_rows, anchor="nw")
        canvas.bind("<Configure>", lambda event: canvas.itemconfigure(rows_window, width=event.width))
        self.macro_rows.bind("<Configure>", lambda _: canvas.configure(scrollregion=canvas.bbox("all")))

        compose = ttk.Frame(frame)
        compose.pack(fill="x", pady=(8, 6))
        self.mode_select = ttk.Combobox(compose, textvariable=self.mode, values=("Text", "Hex"),
                                        width=6, state="readonly")
        self.mode_select.pack(side="left")
        self.mode_select.bind("<<ComboboxSelected>>", self._set_ending)
        ttk.Label(compose, text="Line Ending").pack(side="left", padx=(8, 4))
        self.ending_select = ttk.Combobox(compose, textvariable=self.ending, values=tuple(LINE_ENDINGS),
                                         width=6, state="readonly")
        self.ending_select.pack(side="left", padx=(0, 8))
        self.input = ttk.Entry(compose, textvariable=self.command)
        self.input.pack(side="left", fill="x", expand=True)
        self.input.bind("<Return>", self.send_input)
        self.input.bind("<Up>", lambda _: self.recall(-1))
        self.input.bind("<Down>", lambda _: self.recall(1))
        self.send_button = ttk.Button(compose, text="Send", command=self.send_input)
        self.send_button.pack(side="left", padx=(6, 0))

        footer = ttk.Frame(frame)
        footer.pack(fill="x")
        ttk.Label(footer, textvariable=self.counter).pack(side="right")
        ttk.Label(footer, textvariable=self.log_status).pack(side="right", padx=10)
        ttk.Label(footer, textvariable=self.status, wraplength=630).pack(side="left")
        self._draw_macros()

    def refresh_ports(self) -> None:
        try:
            ports = [item.device for item in sorted(comports())]
        except OSError as error:
            self.status.set(f"Could not list COM ports. {error}")
            return
        self.port_list.configure(values=ports)
        if self.port.get() not in ports:
            self.port.set(ports[0] if ports else "")

    def _set_controls(self) -> None:
        active = self.session is not None
        for widget in (*self.connection_inputs, self.refresh_button):
            widget.state(["disabled" if active else "!disabled"])
        self.connect_button.configure(text="Disconnect" if active else "Connect")
        for button in (self.send_button, *self.macro_buttons):
            button.state(["!disabled" if self.connected else "disabled"])
        self._set_ending()

    def _set_ending(self, _event=None) -> None:
        self.ending_select.state(["disabled" if self.mode.get() == "Hex" else "!disabled"])

    def toggle_connection(self) -> None:
        if self.session:
            self.connected = False
            self.session.stop()
            self.status.set("Disconnecting…")
            self._set_controls()
            return
        if not self.port.get():
            self.status.set("Select a COM port. Click Refresh after plugging in an adapter.")
            return
        try:
            settings = PortSettings(self.port.get(), int(self.baud.get()), int(self.bits.get()),
                                    self.parity.get(), float(self.stopbits.get()), self.flow.get())
        except ValueError:
            self.status.set("Invalid port settings. Check the baud rate and other settings.")
            return
        self.session = SerialSession(settings, self.events)
        self.status.set(f"Opening {settings.port}…")
        self._set_controls()
        self.session.start()

    def _connection_event(self, event: LinkState) -> None:
        if event.connected:
            if self.closing or not self.session or self.session.stopping:
                return
            self.connected = True
            self.prefs.port = self.session.settings
            self.status.set(f"Connected to {self.prefs.port.port}   {self.prefs.port.baudrate} baud")
            self._save_preferences()
            self.input.focus_set()
        else:
            self.session = None
            self.connected = False
            self.status.set(f"Disconnected. {event.error}".rstrip())
        self._set_controls()

    def _send(self, command: str, mode: str, ending: str) -> bool:
        if not self.connected or not self.session:
            self.status.set("Connect to a COM port before sending.")
            return False
        try:
            self.session.send(command, mode, ending)
        except ValueError as error:
            self.status.set(str(error))
            return False
        except Full:
            self.status.set("Send queue is full. Wait for earlier commands to finish sending.")
            return False
        self.status.set(f"Connected to {self.prefs.port.port}   {self.prefs.port.baudrate} baud")
        return True

    def send_input(self, _event=None) -> str:
        if self._send(self.command.get(), self.mode.get(), self.ending.get()):
            self.command.set("")
        return "break"

    def recall(self, step: int) -> str:
        history = list(reversed(self.sent_rows.values()))
        if self.history_position == len(history):
            self.history_draft = (self.command.get(), self.mode.get(), self.ending.get())
        self.history_position = min(len(history), max(0, self.history_position + step))
        if self.history_position == len(history):
            self._fill_command(*self.history_draft)
        else:
            message = history[self.history_position]
            self._fill_command(message.command, message.mode, message.ending)
        return "break"

    def _fill_command(self, command: str, mode: str, ending: str) -> None:
        self.command.set(command)
        self.mode.set(mode)
        self.ending.set(ending)
        self._set_ending()
        self.input.icursor("end")

    def _refresh_sent_view(self) -> None:
        hide_duplicates = self.hide_duplicates.get()
        seen = set()
        rows = {}
        for message in reversed(self.prefs.history):
            if hide_duplicates:
                key = (message.port, encode_command(message.command, message.mode, message.ending))
                if key in seen:
                    continue
                seen.add(key)
            row = str(id(message))
            rows[row] = message
            if row not in self.sent_rows:
                self.sent_view.insert("", "end", iid=row, values=(
                    message.when.replace("T", " ", 1), message.port, message.mode, message.command,
                ))
        removed = self.sent_rows.keys() - rows.keys()
        if removed:
            self.sent_view.delete(*removed)
        self.sent_view.set_children("", *rows)
        self.sent_rows = rows
        self.history_position = len(rows)

    def _sent_row_at_event(self, event) -> str:
        return self.sent_view.identify_row(event.y) if event.type == tk.EventType.ButtonPress else self.sent_view.focus()

    def _load_sent_row(self, event) -> str | None:
        message = self.sent_rows.get(self._sent_row_at_event(event))
        if message is not None:
            self._fill_command(message.command, message.mode, message.ending)
            self.history_position = len(self.sent_rows)
            self.input.focus_set()
            return "break"
        return None

    def _show_sent_menu(self, event) -> str | None:
        row = self._sent_row_at_event(event)
        message = self.sent_rows.get(row)
        if message is None:
            return None
        self.sent_view.selection_set(row)
        self.sent_view.focus(row)
        self.sent_view.focus_set()
        self._macro_source = message
        x, y = event.x_root, event.y_root
        if event.type == tk.EventType.KeyPress:
            self.sent_view.see(row)
            left, top, _, height = self.sent_view.bbox(row) or (0, 0, 0, 0)
            x, y = self.sent_view.winfo_rootx() + left, self.sent_view.winfo_rooty() + top + height
        try:
            self.sent_menu.tk_popup(x, y)
        finally:
            self.sent_menu.grab_release()
        return "break"

    def _save_preferences(self) -> None:
        try:
            self.prefs.save(self.settings_path)
        except OSError as error:
            self.status.set(f"Could not save settings. {error}")

    def _draw_macros(self) -> None:
        for widget in self.macro_rows.winfo_children():
            widget.destroy()
        self.macro_buttons = []
        self.macro_rows.columnconfigure(0, weight=1)
        for index, macro in enumerate(self.prefs.macros):
            button = ttk.Button(self.macro_rows, text=macro.name, width=16,
                                command=lambda m=macro: self._send(m.command, m.mode, m.ending))
            button.grid(row=index, column=0, sticky="ew", pady=2)
            button.state(["!disabled" if self.connected else "disabled"])
            self.macro_buttons.append(button)
            ttk.Button(self.macro_rows, text="Edit", width=5,
                       command=lambda i=index: self.edit_macro(i)).grid(row=index, column=1, padx=(3, 0))

    def edit_macro(self, index: int | None = None, *, message: SentMessage | None = None) -> None:
        existing = self.prefs.macros[index] if index is not None else None
        source = existing or message
        dialog = tk.Toplevel(self.root)
        dialog.title("Edit Macro" if existing else "Add Macro")
        dialog.transient(self.root)
        dialog.resizable(False, False)
        form = ttk.Frame(dialog, padding=12)
        form.pack(fill="both", expand=True)
        name = tk.StringVar(value=existing.name if existing else "")
        mode = tk.StringVar(value=source.mode if source else self.mode.get())
        ending = tk.StringVar(value=source.ending if source else self.ending.get())
        command = tk.StringVar(value=source.command if source else "")
        error = tk.StringVar()

        def save() -> None:
            try:
                macro = Macro(name.get().strip(), mode.get(), command.get(), ending.get())
                if any(other.name.casefold() == macro.name.casefold() and position != index
                       for position, other in enumerate(self.prefs.macros)):
                    raise ValueError("A macro with that name already exists.")
            except ValueError as problem:
                error.set(str(problem))
                return
            if index is None:
                self.prefs.macros.append(macro)
            else:
                self.prefs.macros[index] = macro
            self._save_preferences()
            self._draw_macros()
            dialog.destroy()

        def remove() -> None:
            if index is not None and messagebox.askyesno("Delete Macro", f"Delete {existing.name}?", parent=dialog):
                del self.prefs.macros[index]
                self._save_preferences()
                self._draw_macros()
                dialog.destroy()

        for row, (label, variable, values) in enumerate((
            ("Name", name, ()), ("Mode", mode, ("Text", "Hex")),
            ("Line Ending", ending, tuple(LINE_ENDINGS)), ("Command", command, ()),
        )):
            ttk.Label(form, text=label).grid(row=row, column=0, sticky="w", padx=(0, 8), pady=4)
            field = (ttk.Combobox(form, textvariable=variable, values=values, state="readonly", width=35)
                     if values else ttk.Entry(form, textvariable=variable, width=37))
            field.grid(row=row, column=1, sticky="ew", pady=4)
            if row == 0:
                field.focus_set()
        ttk.Label(form, textvariable=error, wraplength=315).grid(row=4, columnspan=2, sticky="w")
        buttons = ttk.Frame(form)
        buttons.grid(row=5, columnspan=2, sticky="ew", pady=(8, 0))
        ttk.Button(buttons, text="Save", command=save).pack(side="right")
        ttk.Button(buttons, text="Cancel", command=dialog.destroy).pack(side="right", padx=5)
        if existing:
            ttk.Button(buttons, text="Delete", command=remove).pack(side="left")
        dialog.bind("<Return>", lambda _: save())
        dialog.bind("<Escape>", lambda _: dialog.destroy())
        dialog.grab_set()

    def _drain_events(self, limit: int) -> None:
        received = []
        history_changed = False
        for _ in range(min(limit, self.events.qsize())):
            event = self.events.get_nowait()
            if isinstance(event, LinkState):
                self._connection_event(event)
            elif isinstance(event, SentMessage):
                self.prefs.history.append(event)
                history_changed = True
            else:
                received.append(event)
        if history_changed:
            del self.prefs.history[:-HISTORY_LIMIT]
            self._refresh_sent_view()
            self._save_preferences()
        if not received:
            return
        batch = coalesce(received)
        self.rx += sum(len(record.data) for record in batch if record.direction == "RX")
        self.tx += sum(len(record.data) for record in batch if record.direction == "TX")
        self.counter.set(f"RX {self.rx:,} B   TX {self.tx:,} B")
        if self.log:
            try:
                self.log.write("".join(f"{record.when.isoformat(timespec='milliseconds')} {record.direction} "
                                       f"{record.data.hex(' ').upper()}\n" for record in batch))
                self.log.flush()
            except OSError as error:
                self._stop_log()
                self.status.set(f"Log recording stopped. {error}")
        overflow = max(0, len(self.records) + len(batch) - SCROLLBACK)
        self.records.extend(batch)
        self._append_log(batch, overflow)

    def _append_log(self, batch: list[Traffic], overflow: int) -> None:
        at_end = self.monitor.yview()[1] >= 0.999
        self.monitor.configure(state="normal")
        args = []
        for record in batch:
            # The decoders also consume bytes in hex mode so split UTF-8 works on the next update.
            text = self.decoder.format(record)
            rendered = record.data.hex(" ").upper() if self.display.get() == "Hex" else text
            args.extend((f"{record.when:%H:%M:%S.%f}"[:-3] + f"  {record.direction}  {rendered}\n", record.direction))
        if args:
            self.monitor.insert("end", *args)
        if overflow:
            self.monitor.delete("1.0", f"{overflow + 1}.0")
        self.monitor.configure(state="disabled")
        if at_end and self.autoscroll.get():
            self.monitor.see("end")

    def _erase_view(self) -> None:
        self.decoder = TextDecoder()
        self.monitor.configure(state="normal")
        self.monitor.delete("1.0", "end")
        self.monitor.configure(state="disabled")

    def redraw_log(self, _event=None) -> None:
        top, bottom = self.monitor.yview()
        self._erase_view()
        self._append_log(list(self.records), 0)
        if bottom < 0.999 or not self.autoscroll.get():
            self.monitor.yview_moveto(top)

    def follow_log(self) -> None:
        if self.autoscroll.get():
            self.monitor.see("end")

    def clear_log(self) -> None:
        self._drain_events(self.events.qsize())
        self.records.clear()
        self._erase_view()

    def copy_log(self) -> None:
        selection = self.monitor.tag_ranges("sel")
        text = self.monitor.get(*selection) if selection else self.monitor.get("1.0", "end-1c")
        if text:
            self.root.clipboard_clear()
            self.root.clipboard_append(text)

    def toggle_log(self) -> None:
        if self.log:
            self._drain_events(self.events.qsize())
            self._stop_log()
            return
        path = filedialog.asksaveasfilename(parent=self.root, title="Record RX/TX Log", defaultextension=".log",
                                            filetypes=(("Log Files", "*.log"), ("All Files", "*.*")))
        if not path:
            return
        self._drain_events(self.events.qsize())
        try:
            self.log = Path(path).open("a", encoding="utf-8")
        except OSError as error:
            self.status.set(f"Could not open log file. {error}")
            return
        self.log_button.configure(text="Stop Recording")
        self.log_status.set("Recording log")

    def _stop_log(self) -> None:
        handle, self.log = self.log, None
        if handle:
            try:
                handle.close()
            except OSError as error:
                self.status.set(f"Could not close log file. {error}")
        self.log_button.configure(text="Record Log…")
        self.log_status.set("")

    def _poll(self) -> None:
        self._drain_events(256)
        if self.closing and not self.session:
            self._stop_log()
            self.root.destroy()
        else:
            self.root.after(POLL_MS, self._poll)

    def close(self) -> None:
        self.closing = True
        if self.session:
            self.toggle_connection()


def main() -> None:
    settings_folder = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "SerialTerminal"
    root = tk.Tk()
    TerminalApp(root, settings_folder / "settings.json")
    root.mainloop()


if __name__ == "__main__":
    main()
