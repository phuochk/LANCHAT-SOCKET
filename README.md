# LAN Chat & File Sharing (command line)

Peer-to-peer chat for a local network. Every user runs the same program.
**UDP** is used for discovery/status, **TCP** for chat and file transfer.
Pure Python standard library - nothing to install.

## Requirements
- Python 3.8 or newer (tested on 3.12, Linux). Windows 10+, macOS and Linux terminals are supported.
- 2+ computers on the same LAN/Wi-Fi, **or** several terminals on one computer.

## Run

```bash
python lanchat.py --name Phuoc                 # TCP port 5000, UDP port 9999
python lanchat.py --name Phu --port 5002     # 2nd instance on the same PC
```

| Option | Default | Meaning |
|---|---|---|
| `--name` | host name | Your user name (letters/digits/`._-`, unique on the LAN) |
| `--port` | 5000 | TCP port you listen on (must differ per instance on one PC) |
| `--udp-port` | 9999 | UDP discovery port (must be the same for everybody) |
| `--bcast` | auto | `auto` = broadcast through **every network card** (handles VPN/VMware cards). One PC offline: `127.255.255.255`. Fixed subnet: e.g. `192.168.1.255` |
| `--peer IP` | - | IP of another computer to contact **directly** when broadcast is blocked (repeatable; one side is enough) |
| `--downloads` | downloads | Folder for received files |
| `--ui` | auto | `manual` = redraw input line (default on a terminal), `plain` = simple `input()` |
| `--offer-timeout` | 60 | Seconds you have to answer a file offer before it expires |
| `--file-delay` | 0 | Demo aid: sleep N seconds after each 64 KB chunk so a transfer is slow enough to watch |

## Commands

| Command | Description |
|---|---|
| `/list` | Online users: number, name, address, status |
| `/chat <name\|number>` | Open (or switch to) a chat; shows unread messages |
| `<any text>` | Send a message to the current partner |
| `/send <file>` | Offer a file to the current partner (sent only after they accept; progress in %) |
| `/accept [n]`, `/reject [n]` | Answer an incoming file offer `#n` (`n` can be omitted when only one is waiting) |
| `/leave` | Close the current chat |
| `/status <online\|away>` | Change status (broadcast immediately via UDP) |
| `/net` | Network diagnostics: your IPs, where presence packets go, which computers were heard |
| `/help`, `/quit` | Help / exit |

## Test on ONE computer (no network needed)
Open 3 terminals:
```bash
python lanchat.py --name Phuoc --port 5001 --bcast 127.255.255.255
python lanchat.py --name Phu --port 5002 --bcast 127.255.255.255 --downloads dl_Phu
python lanchat.py --name Thanh  --port 5003 --bcast 127.255.255.255 --downloads dl_Thanh
```
Automated test (starts real instances, ~55 s, 34 checks):
```bash
python test_lanchat.py
```

## Test on 2+ computers
1. Connect all computers to the same Wi-Fi/LAN.
2. Allow Python through the **Windows Firewall** (Private networks), otherwise UDP broadcasts and TCP connections are blocked.
3. Run `python lanchat.py --name <yourname>` on each computer. If nobody appears, type `/net` and read what it says, then start one computer with `--peer <IP of the other computer>` (IP from `ipconfig`, the Wi-Fi adapter - not a VPN adapter). The other computer learns the address automatically.
4. Guest/"AP isolation" Wi-Fi networks block peer-to-peer traffic - use a phone hotspot or a normal router.

## Protocol (details in the report)
```
UDP :9999   HELLO|<name>|<tcp_port>|<status>        every 3 s
            GOODBYE|<name>|<tcp_port>                on /quit
TCP         CHAT|<name>|<tcp_port>\n                 first frame of a chat connection
            MSG|<length-in-bytes>\n<utf-8 bytes>
            BYE|\n
            FILE|<sender>|<quoted filename>|<size>\n  first frame of a file connection
            READY|\n   ...<size raw bytes>...   OK|<size>\n      (or ERR|<reason>\n)
            READY is sent only AFTER the receiving user typed /accept (GUI: clicked Yes)
```
Header = one text line ended by `\n`; the body is read with exactly `length`/`size` bytes (loop on `recv()`).

## Thread model
Main (keyboard) - UDP broadcaster - UDP listener - TCP acceptor - one receiver per TCP connection - one sender per file transfer.
Shared data (peers, connections, history, unread) is protected by one `RLock`; screen output by one lock inside the console.

## Files
- `lanchat.py` - the program (command line); also the engine used by the GUI
- `lanchat_gui.py` - desktop app (Tkinter), `run_gui.bat` - Windows launcher
- `test_lanchat.py` - automated integration test
- `README.md` - this file

## Desktop app (GUI) - `lanchat_gui.py`
Same engine as the command-line version, in a dark "black + electric blue" window: header with the
HCMUS logo and a blue gradient line, user cards with avatars / status dots / unread badges (click to
chat), chat bubbles (yours on the right in blue), progress cards for file transfers, a dark
accept/decline dialog for incoming files, status switch (Online / Away) and a **Network info** button.
Needs Tkinter (included in the python.org Windows installer). Text commands (`/list`, `/chat`, `/send`,
`/accept`, ...) still work in the input box.

```bash
python lanchat_gui.py                  # start-up dialog: name / TCP port / broadcast / other PC's IP
python lanchat_gui.py --name Phuoc      # no dialog (same options as lanchat.py: --port, --peer, ...)
```
On Windows you can also double-click `run_gui.bat`. Several windows on one PC: give each a different
name and port (5000, 5001, ...).

**HCMUS logo:** save the official logo as `hcmus_logo.png` in the same folder as `lanchat_gui.py`. It is used in the header, the
start-up dialog and as the window icon. Without the file a text badge "HCMUS" is shown instead.

### Make a standalone .exe (optional, Windows)
```bash
py -m pip install pyinstaller
py -m PyInstaller --onefile --windowed --clean --name LANChat --add-data "hcmus_logo.png;." lanchat_gui.py
```
## File safety
- **Nothing is saved without consent.** An incoming file creates an *offer* (`File offer #1 from Quan (192.168.2.13): "photo.jpg" (2.4 MB)`). The sender transmits no data and no file or `.part` is created until the receiver types `/accept` (GUI: Yes; the dialog defaults to **No**). `/reject` or no answer within 60 s cancels it and the sender is told.
- Risky types (`.exe .msi .bat .cmd .ps1 .vbs .js .jar .lnk .dll .apk .sh .py ...`) trigger an extra malware warning.
- The sender name in an offer is claimed by the sender and not verified, so the **IP address is shown too**.
- File names are reduced to a harmless base name (no `../`), existing files are never overwritten, at most 10 offers can wait at once, and accepted files are only ever stored in the `downloads` folder (shown in the dialog). Opening a received file is still your decision: scan unknown files first.

## Known limitations
- Names must be unique on the LAN (a warning is printed if a duplicate is detected).
- No encryption/authentication: anyone on the LAN can chat with you or *offer* you files (you decide whether to accept).
- The input line is redrawn correctly across wrapped rows, but double-width (CJK) characters are not measured.
- IDE "Run" consoles (e.g. IDLE) are not real terminals: use `--ui plain` there.
