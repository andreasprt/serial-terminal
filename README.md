# Serial Terminal

A Windows x64 app for sending text or hex commands over a COM port and reading device responses.

## Run the app

**Windows package.** Extract `dist/SerialTerminal-windows-x64.zip` and run `SerialTerminal.exe` from the extracted folder.

**From source.** Install `uv` and Python 3.14 with Tkinter. Run these commands from the project folder.

```powershell
uv sync --locked
uv run --locked python serial_terminal.py
```

## Use the app

1. Select a COM port and its settings, then click **Connect**.
2. Select **Text** or **Hex**, enter a command, and press Enter to send it.

Use **Sent Messages** to view the last 100 sends, **Macros** to reuse commands, and **Record Log…** to write RX/TX traffic to a file.

## Build the Windows x64 package

```powershell
uv run --locked --with pyinstaller==6.20.0 python -m PyInstaller --name SerialTerminal --windowed --onedir --noconfirm --distpath .\dist --workpath .\build --specpath .\build .\serial_terminal.py
Compress-Archive -Path .\dist\SerialTerminal -DestinationPath .\dist\SerialTerminal-windows-x64.zip -Force
```

## Run tests

```powershell
uv run --locked python -m unittest -v
```
