import json
import re
import tempfile
from codecs import getincrementaldecoder
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from queue import Empty, Queue
from threading import Event, Thread
from typing import Literal

import serial


LINE_ENDINGS = {"None": b"", "CR": b"\r", "LF": b"\n", "CRLF": b"\r\n"}
FLOW_CONTROL = ("None", "RTS/CTS", "XON/XOFF")
CHUNK_BYTES = 4096
HISTORY_LIMIT = 100


def encode_command(command: str, mode: str, ending: str) -> bytes:
    if mode not in ("Text", "Hex") or ending not in LINE_ENDINGS:
        raise ValueError("Invalid send mode or line ending.")
    if mode == "Hex":
        if not command.strip():
            raise ValueError("Enter hex bytes, for example 00 0D FF.")
        try:
            return bytes.fromhex(command)
        except ValueError as error:
            raise ValueError("Enter hex bytes as pairs from 00 to FF.") from error
    data = command.encode("utf-8") + LINE_ENDINGS[ending]
    if not data:
        raise ValueError("Enter text to send.")
    return data


@dataclass(frozen=True)
class PortSettings:
    port: str = ""
    baudrate: int = 115200
    bytesize: int = 8
    parity: str = "N"
    stopbits: float = 1
    flow: str = "None"

    def __post_init__(self) -> None:
        if (not isinstance(self.port, str) or type(self.baudrate) is not int
                or not 0 < self.baudrate <= 0xFFFFFFFF or type(self.bytesize) is not int
                or self.bytesize not in (5, 6, 7, 8) or type(self.stopbits) not in (int, float)
                or self.parity not in ("N", "E", "O", "M", "S")
                or self.stopbits not in (1, 1.5, 2) or self.flow not in FLOW_CONTROL):
            raise ValueError("Invalid port configuration.")


@dataclass(frozen=True)
class Macro:
    name: str
    mode: str
    command: str
    ending: str

    def __post_init__(self) -> None:
        if not all(isinstance(value, str) for value in asdict(self).values()):
            raise ValueError("Invalid macro data.")
        if not self.name.strip() or self.ending not in LINE_ENDINGS:
            raise ValueError("Enter a macro name and select a valid line ending.")
        encode_command(self.command, self.mode, self.ending)


@dataclass(frozen=True)
class SentMessage:
    port: str
    command: str
    mode: str
    ending: str
    when: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))

    def __post_init__(self) -> None:
        if not all(isinstance(value, str) for value in (self.port, self.command, self.mode, self.ending, self.when)):
            raise ValueError("Invalid message history data.")
        encode_command(self.command, self.mode, self.ending)


@dataclass
class Preferences:
    port: PortSettings = field(default_factory=PortSettings)
    macros: list[Macro] = field(default_factory=list)
    history: list[SentMessage] = field(default_factory=list)

    @classmethod
    def load(cls, path: Path) -> "Preferences":
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return cls()
        if not isinstance(saved, dict) or not isinstance(saved.get("macros", []), list):
            raise ValueError("Invalid settings format.")
        macros = saved.get("macros", [])
        history = saved.get("history", [])
        if not isinstance(history, list):
            raise ValueError("Invalid message history format.")
        history = history[-HISTORY_LIMIT:]
        for entries in (macros, history):
            for entry in entries:
                if isinstance(entry, dict) and entry.get("mode") == "Teks":
                    entry["mode"] = "Text"
        return cls(
            PortSettings(**saved.get("port", {})),
            [Macro(**item) for item in macros],
            [SentMessage(**item) for item in history],
        )

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        saved = asdict(self)
        # Older builds need the original text-mode value to read these settings.
        for entries in (saved["macros"], saved["history"]):
            for entry in entries:
                if entry["mode"] == "Text":
                    entry["mode"] = "Teks"
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
                temporary = Path(handle.name)
                json.dump(saved, handle, ensure_ascii=False, indent=2)
            temporary.replace(path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)


@dataclass(frozen=True)
class Traffic:
    direction: Literal["RX", "TX"]
    data: bytes
    when: datetime = field(default_factory=datetime.now)
    stream: object | None = None


@dataclass(frozen=True)
class LinkState:
    connected: bool
    error: str = ""


def coalesce(records: list[Traffic]) -> list[Traffic]:
    batches = []
    data = bytearray()
    current = None
    for record in records:
        if (current is None or current.direction != record.direction or current.stream is not record.stream
                or len(data) + len(record.data) > CHUNK_BYTES):
            if current is not None:
                batches.append(Traffic(current.direction, bytes(data), current.when, current.stream))
            current, data = record, bytearray()
        data.extend(record.data)
    if current is not None:
        batches.append(Traffic(current.direction, bytes(data), current.when, current.stream))
    return batches


class TextDecoder:
    def __init__(self) -> None:
        decoder = getincrementaldecoder("utf-8")
        self._decoders = {direction: decoder(errors="backslashreplace") for direction in ("RX", "TX")}
        self._stream = None

    def format(self, record: Traffic) -> str:
        if record.stream is not self._stream:
            for decoder in self._decoders.values():
                decoder.reset()
            self._stream = record.stream
        decoded = self._decoders[record.direction].decode(record.data)
        return re.sub(r"[\x00-\x1f\x7f-\x9f]", self._escape, decoded)

    @staticmethod
    def _escape(match: re.Match[str]) -> str:
        char = match[0]
        return {"\r": r"\r", "\n": r"\n", "\t": r"\t"}.get(char, rf"\x{ord(char):02X}")


class SerialSession:
    def __init__(self, settings: PortSettings, events: Queue[Traffic | LinkState | SentMessage]) -> None:
        self.settings = settings
        self.events = events
        self._stopping = Event()
        self._stream = object()
        self._outgoing: Queue[tuple[bytes, str, str, str]] = Queue(maxsize=64)
        self._write_error = ""
        self._reader = Thread(target=self._run, name="serial-reader")

    def start(self) -> None:
        self._reader.start()

    def send(self, command: str, mode: str, ending: str) -> None:
        data = encode_command(command, mode, ending)
        self._outgoing.put_nowait((data, command, mode, ending))

    def stop(self) -> None:
        self._stopping.set()

    @property
    def stopping(self) -> bool:
        return self._stopping.is_set()

    def _run(self) -> None:
        cfg = self.settings
        error = ""
        try:
            with serial.serial_for_url(
                cfg.port, baudrate=cfg.baudrate, bytesize=cfg.bytesize, parity=cfg.parity,
                stopbits=cfg.stopbits, rtscts=cfg.flow == "RTS/CTS", xonxoff=cfg.flow == "XON/XOFF",
                timeout=0.025, write_timeout=1,
            ) as port:
                if self._stopping.is_set():
                    return
                writer = Thread(target=self._write, args=(port,), name="serial-writer")
                writer.start()
                self.events.put(LinkState(True))
                try:
                    while not self._stopping.is_set():
                        data = port.read(min(CHUNK_BYTES, port.in_waiting or 1))
                        if data:
                            self.events.put(Traffic("RX", data, stream=self._stream))
                finally:
                    self._stopping.set()
                    writer.join()
        except (OSError, ValueError) as failure:
            error = str(failure)
        finally:
            self._stopping.set()
            self.events.put(LinkState(False, self._write_error or error))

    def _write(self, port: serial.Serial) -> None:
        # Limit each write to about 250 ms at the selected speed.
        chunk_size = max(1, min(CHUNK_BYTES, self.settings.baudrate // 48))
        try:
            while not self._stopping.is_set():
                try:
                    data, command, mode, ending = self._outgoing.get(timeout=0.05)
                except Empty:
                    continue
                offset = 0
                while offset < len(data) and not self._stopping.is_set():
                    written = port.write(data[offset:offset + chunk_size])
                    if not written:
                        raise serial.SerialTimeoutException("The port could not accept data.")
                    self.events.put(Traffic("TX", data[offset:offset + written], stream=self._stream))
                    offset += written
                if offset == len(data):
                    self.events.put(SentMessage(self.settings.port, command, mode, ending))
        except (OSError, ValueError) as error:
            self._write_error = f"Transmission stopped. Some bytes may have been sent. {error}"
            self._stopping.set()
