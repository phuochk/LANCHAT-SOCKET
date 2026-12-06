#!/usr/bin/env python3
"""
LAN Chat & File Sharing (command line) - UDP discovery + TCP chat/file transfer
===============================================================================

Run (one instance per user):
    python lanchat.py --name Quan
    python lanchat.py --name Minh --port 5002          # 2nd instance, same PC

Test on ONE machine without a network:
    python lanchat.py --name Quan --port 5001 --bcast 127.255.255.255
    python lanchat.py --name Minh --port 5002 --bcast 127.255.255.255

Protocol summary (see README.md / the study guide for details)
--------------------------------------------------------------
UDP (port 9999, text, one datagram):
    HELLO|<name>|<tcp_port>|<status>        every 3 s  (status = online | away)
    GOODBYE|<name>|<tcp_port>               on /quit   (optional fast "offline")

TCP (header line ended by '\\n', then an optional binary body):
    CHAT|<name>|<tcp_port>\\n                first frame of a CHAT connection
    MSG|<length>\\n<utf-8 bytes>             one chat message (length in BYTES)
    BYE|\\n                                 graceful close of a chat connection

    FILE|<sender>|<quoted filename>|<size>\\n   first frame of a FILE connection
    READY|\\n  /  ERR|<reason>\\n              receiver -> sender, only AFTER the user typed /accept
                                         (no accept = no bytes: ERR|Rejected / ERR|No answer)
    <size raw bytes>
    OK|<size>\\n  /  ERR|<reason>\\n           receiver -> sender, after the bytes

Threads: main (keyboard) | UDP broadcaster | UDP listener | TCP acceptor |
         one receiver per TCP connection | one sender per file transfer.
"""
import argparse
import atexit
import codecs
import ipaddress
import itertools
import os
import re
import select
import shutil
import socket
import sys
import threading
import time
from collections import deque
from urllib.parse import quote, unquote

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
UDP_PORT = 9999
BROADCAST_INTERVAL = 3      # seconds between HELLO packets
PEER_TIMEOUT = 10           # a peer silent for this long is "offline"
MAX_HEADER = 1024           # longest allowed header line (bytes)
MAX_MSG = 1_000_000         # longest allowed chat message (bytes)
CHUNK = 64 * 1024           # file transfer chunk size
CONNECT_TIMEOUT = 3         # seconds to wait when connecting
IO_TIMEOUT = 15             # seconds without data before a transfer is aborted
OFFER_TIMEOUT = 60          # seconds the receiver has to answer a file offer
WAIT_FOR_ACCEPT = 90        # sender waits at most this long for READY (> OFFER_TIMEOUT)
MAX_OFFERS = 10             # pending offers at once (stops offer-spam)
RISKY_EXT = {".exe", ".msi", ".bat", ".cmd", ".com", ".scr", ".ps1", ".vbs", ".vbe", ".js",
             ".jse", ".wsf", ".hta", ".jar", ".lnk", ".dll", ".reg", ".apk", ".sh", ".py"}
STATUSES = ("online", "away")
PROMPT = "> "

NAME_RE = re.compile(r"^[\w.\-]{1,32}$")          # no spaces, no '|'
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")       # strip terminal escape tricks


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
class ConnectionClosed(Exception):
    """The peer closed the TCP connection."""


class ProtocolError(Exception):
    """The peer sent something that does not follow our protocol."""


class TransferError(Exception):
    """A file transfer was refused or failed."""


def human_size(n):
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{int(size)} B" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024


def clean(text):
    """Remove control characters (an incoming message must not move our cursor)."""
    return CONTROL_RE.sub("", text)


def describe(exc):
    if isinstance(exc, ConnectionClosed):
        return "connection closed by the other side"
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return "timed out"
    if isinstance(exc, ConnectionRefusedError):
        return "connection refused"
    return str(exc) or exc.__class__.__name__


def safe_filename(name):
    """Keep only a harmless base name (no folders -> no path traversal)."""
    name = os.path.basename(name.replace("\\", "/")).strip()
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)[:200]
    return name if name not in ("", ".", "..") else "file"


def unique_path(folder, filename):
    path = os.path.join(folder, filename)
    base, ext = os.path.splitext(filename)
    i = 1
    while os.path.exists(path) or os.path.exists(path + ".part"):
        path = os.path.join(folder, f"{base} ({i}){ext}")
        i += 1
    return path


def local_ipv4s():
    """IPv4 addresses of this computer (no 127.x), using only the standard library."""
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    try:                       # a UDP connect() sends nothing; the OS just picks the interface
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.connect(("8.8.8.8", 80))
        ips.add(probe.getsockname()[0])
        probe.close()
    except OSError:
        pass
    return sorted(ip for ip in ips if not ip.startswith(("127.", "169.254.")))


def directed_broadcast(ip):
    """192.168.1.5 -> 192.168.1.255 (assumes a /24 network, true for most home/hotspot LANs)."""
    return ".".join(ip.split(".")[:3] + ["255"])


# ---------------------------------------------------------------------------
# Framing: read exact amounts of bytes from a TCP stream
# ---------------------------------------------------------------------------
class Reader:
    """TCP has no message boundaries, so we keep our own buffer and read
    'one header line' or 'exactly n bytes' (looping on recv())."""

    def __init__(self, sock):
        self.sock = sock
        self.buf = bytearray()

    def _fill(self):
        chunk = self.sock.recv(65536)
        if not chunk:
            raise ConnectionClosed()
        self.buf += chunk

    def read_header(self):
        while True:
            i = self.buf.find(b"\n")
            if i >= 0:
                line = bytes(self.buf[:i])
                del self.buf[:i + 1]
                return line.decode("utf-8", "replace").split("|")
            if len(self.buf) > MAX_HEADER:
                raise ProtocolError("header too long")
            self._fill()

    def read_exact(self, n):
        while len(self.buf) < n:
            self._fill()
        data = bytes(self.buf[:n])
        del self.buf[:n]
        return data

    def read_some(self, n):
        """Up to n bytes (at least 1). Used for big file bodies."""
        if not self.buf:
            self._fill()
        data = bytes(self.buf[:n])
        del self.buf[:n]
        return data


# ---------------------------------------------------------------------------
# Console: "last line = input line, everything above = history"
# ---------------------------------------------------------------------------
class Console:
    echo_input = False   # does the program have to echo commands itself?

    def start(self): pass
    def close(self): pass
    def read_line(self): raise NotImplementedError
    def println(self, text): raise NotImplementedError

    def live(self, key, text, final=False, minor=False):
        """A line that is updated IN PLACE while it is the last line above the
        prompt (progress bars, unread counters). Falls back to println."""
        self.println(text)


class PlainConsole(Console):
    """Fallback (pipes, IDE consoles): ordinary input(); incoming messages may
    visually interrupt typing, but nothing breaks."""

    def __init__(self):
        self.lock = threading.Lock()

    def read_line(self):
        try:
            return input(PROMPT)
        except (EOFError, KeyboardInterrupt):
            return None

    def println(self, text):
        with self.lock:
            print(text, flush=True)

    def live(self, key, text, final=False, minor=False):
        if minor and not final:      # no spam of 1%,2%,3%... in plain mode
            return
        self.println(text)


class ManualConsole(Console):
    """Raw key reading + manual redraw (option b of the assignment).

    Invariant: the prompt and the text typed so far (`buffer`) are ALWAYS the
    last thing on the screen. To print a message from any thread we
        1. erase the input line      (\\r + ANSI erase)
        2. print the message + newline
        3. redraw "> " + buffer
    all under `lock`, so two threads never write to the screen together."""

    echo_input = True

    def __init__(self):
        self.lock = threading.RLock()
        self.buffer = ""
        self.live_key = None          # which live line is right above the prompt
        self._old_term = None
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        if os.name == "nt":
            os.system("")             # enable ANSI escape codes on Windows 10+
        else:
            import termios
            import tty
            fd = sys.stdin.fileno()
            self._old_term = termios.tcgetattr(fd)
            tty.setcbreak(fd)         # keys arrive one by one, no echo
        atexit.register(self.close)

    # -- terminal setup / teardown ------------------------------------------
    def start(self):
        with self.lock:
            sys.stdout.write(PROMPT)
            sys.stdout.flush()

    def close(self):
        if self._old_term is not None:
            import termios
            try:
                termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, self._old_term)
            except Exception:
                pass
            self._old_term = None

    # -- drawing ------------------------------------------------------------
    @staticmethod
    def _cols():
        return max(20, shutil.get_terminal_size((80, 24)).columns)

    def _erase_input(self):
        """Move to the start of the input line (even if it wrapped over several
        rows) and erase it. For a short line this is exactly "\\r\\033[K"."""
        n = len(PROMPT) + len(self.buffer)
        up = (n - 1) // self._cols()
        sys.stdout.write("\r" + (f"\033[{up}A" if up else "") + "\033[J")

    def _draw_prompt(self):
        sys.stdout.write(PROMPT + self.buffer)
        sys.stdout.flush()

    def println(self, text):
        with self.lock:
            self._erase_input()
            sys.stdout.write(text + "\n")
            self.live_key = None
            self._draw_prompt()

    def live(self, key, text, final=False, minor=False):
        with self.lock:
            text = text[: self._cols() - 1]
            self._erase_input()
            if self.live_key == key:                 # still the line right above us
                sys.stdout.write("\033[A\r\033[K")   # go up and overwrite it
            sys.stdout.write(text + "\n")
            self.live_key = None if final else key
            self._draw_prompt()

    # -- keyboard -----------------------------------------------------------
    def _get_key(self):
        if os.name == "nt":
            import msvcrt
            ch = msvcrt.getwch()
            if ch in ("\x00", "\xe0"):       # arrows / F-keys send 2 codes
                msvcrt.getwch()
                return None
            return ch
        fd = sys.stdin.fileno()
        while True:
            b = os.read(fd, 1)
            if not b:
                return "\x04"                # EOF
            if b == b"\x1b":                 # arrow keys etc.: swallow the sequence
                self._skip_escape(fd)
                return None
            s = self._decoder.decode(b)      # UTF-8 (Vietnamese!) arrives byte by byte
            if s:
                return s

    @staticmethod
    def _skip_escape(fd):
        def ready():
            return select.select([fd], [], [], 0.03)[0]
        if not ready():
            return
        c = os.read(fd, 1)
        if c == b"[":
            while ready():
                c = os.read(fd, 1)
                if 0x40 <= c[0] <= 0x7E:
                    break
        elif c == b"O" and ready():
            os.read(fd, 1)

    def read_line(self):
        """Blocks until Enter. Returns the line, or None for Ctrl+C / Ctrl+D."""
        while True:
            try:
                ch = self._get_key()
            except KeyboardInterrupt:
                return None
            if ch is None:
                continue
            with self.lock:
                if ch in ("\r", "\n"):
                    self._erase_input()
                    text, self.buffer = self.buffer, ""
                    if text:
                        self.live_key = None
                    self._draw_prompt()
                    return text
                if ch == "\x03" or (ch == "\x04" and not self.buffer):
                    return None
                if ch in ("\x7f", "\b"):                 # Backspace
                    if self.buffer:
                        self._erase_input()
                        self.buffer = self.buffer[:-1]
                        self._draw_prompt()
                elif ch == "\x15":                       # Ctrl+U: clear the line
                    self._erase_input()
                    self.buffer = ""
                    self._draw_prompt()
                elif ch.isprintable():
                    self.buffer += ch
                    sys.stdout.write(ch)
                    sys.stdout.flush()


def make_console(kind):
    interactive = sys.stdin.isatty() and sys.stdout.isatty()
    if kind == "plain" or (kind == "auto" and not interactive):
        return PlainConsole()
    return ManualConsole()


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------
class Offer:
    """An incoming file waiting for the user's decision (/accept or /reject)."""

    def __init__(self, offer_id, sender, ip, fname, size, folder):
        self.id, self.sender, self.ip = offer_id, sender, ip
        self.fname, self.size, self.folder = fname, size, folder
        self.risky = os.path.splitext(fname)[1].lower() in RISKY_EXT
        self.event = threading.Event()
        self.accepted = False


class Peer:
    """A user discovered through UDP."""

    def __init__(self, name, ip, port, status):
        self.name, self.ip, self.port, self.status = name, ip, port, status
        self.last_seen = time.monotonic()


class ChatConn:
    """One TCP chat connection to one peer."""

    def __init__(self, name, ip, port, sock):
        self.name, self.ip, self.port, self.sock = name, ip, port, sock
        self.send_lock = threading.Lock()
        self.closed_locally = False       # we closed it -> no "connection lost" notice

    def send_msg(self, text):
        body = text.encode("utf-8")
        with self.send_lock:
            self.sock.sendall(b"MSG|%d\n" % len(body) + body)

    def send_bye(self):
        try:
            with self.send_lock:
                self.sock.sendall(b"BYE|\n")
        except OSError:
            pass

    def close(self):
        for fn in (lambda: self.sock.shutdown(socket.SHUT_RDWR), self.sock.close):
            try:
                fn()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# The application
# ---------------------------------------------------------------------------
class LanChat:
    def __init__(self, name, tcp_port, udp_port, bcast, downloads, file_delay, console,
                 peers=(), offer_timeout=OFFER_TIMEOUT):
        self.name, self.tcp_port, self.udp_port = name, tcp_port, udp_port
        self.offer_timeout = offer_timeout
        self.offers = {}                 # id -> Offer (files waiting for /accept or /reject)
        self.offer_hook = None           # GUI sets this to show a dialog instead of text
        self._offer_ids = itertools.count(1)
        self.bcast, self.downloads, self.file_delay = bcast, downloads, file_delay
        # "auto" = broadcast through EVERY network card (best for PCs with VPN/VMware cards)
        self.auto_bcast = (bcast or "auto").lower() in ("auto", "255.255.255.255")
        self.peer_ips = list(peers)      # computers we always send our presence to directly
        self.learned = set()             # IPs we heard from: we answer them directly too
        self.local_ips = set()
        self._senders = {}               # local ip -> UDP socket bound to that network card
        self.rx_sources = {}             # ip -> number of UDP packets received (for /net)
        self.console = console
        self.status = "online"

        self.state = threading.RLock()   # protects ALL shared data below
        self.peers = {}                  # name -> Peer      (online users)
        self.conns = {}                  # name -> ChatConn  (open chats)
        self.history = {}                # name -> deque of lines
        self.unread = {}                 # name -> unread counter
        self.current = None              # name of the current chat partner

        self.stop = threading.Event()
        self.udp = self.tcp = None
        self._transfer_ids = itertools.count(1)
        self._bcast_warned = False
        self._dup_warned = False

    # ======================================================================
    # Start / stop
    # ======================================================================
    def start(self):
        self.tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if os.name != "nt":              # on Windows REUSEADDR would allow port stealing
            self.tcp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.tcp.bind(("", self.tcp_port))
        self.tcp.listen(16)

        self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        # Several instances on ONE machine must share the UDP port -> set BEFORE bind
        self.udp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT") and sys.platform != "linux":   # macOS/BSD
            try:
                self.udp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except OSError:
                pass
        self.udp.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        self.udp.bind(("", self.udp_port))
        self._refresh_senders()

        for target in (self._udp_broadcaster, self._udp_listener, self._tcp_acceptor):
            threading.Thread(target=target, daemon=True).start()

    def shutdown(self):
        self.stop.set()
        self._send_udp(f"GOODBYE|{self.name}|{self.tcp_port}")
        with self.state:
            conns = list(self.conns.values())
            self.conns.clear()
        for c in conns:
            c.closed_locally = True
            c.send_bye()
            c.close()
        for s in (self.tcp, self.udp, *self._senders.values()):
            try:
                s.close()
            except (OSError, AttributeError):
                pass

    # ======================================================================
    # UDP: presence (broadcaster + listener)
    # ======================================================================
    def _refresh_senders(self):
        """One UDP socket per network card, bound to that card's IP: on Windows this makes
        the broadcast leave through THAT card (the default route may be a VPN adapter)."""
        ips = local_ipv4s()
        self.local_ips = set(ips)
        if not self.auto_bcast:
            return
        for ip in ips:
            if ip not in self._senders:
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                try:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                    sock.bind((ip, 0))
                    self._senders[ip] = sock
                except OSError:
                    sock.close()
        for ip in list(self._senders):
            if ip not in ips:
                self._senders.pop(ip).close()

    def _udp_destinations(self):
        """(socket, (address, port)) for every place our presence packet must go."""
        port, out = self.udp_port, []
        if self.auto_bcast:
            out.append((self.udp, ("255.255.255.255", port)))
            for ip, sock in list(self._senders.items()):
                out.append((sock, ("255.255.255.255", port)))
                out.append((sock, (directed_broadcast(ip), port)))
        else:
            out.append((self.udp, (self.bcast, port)))
        for ip in self.peer_ips + sorted(self.learned):      # direct (unicast) fallback
            out.append((self.udp, (ip, port)))
        return out

    def _send_udp(self, text):
        data = text.encode("utf-8")
        sent, error = False, None
        for sock, dest in self._udp_destinations():
            try:
                sock.sendto(data, dest)
                sent = True
            except OSError as e:
                error = e
        if sent:
            self._bcast_warned = False
        elif error and not self._bcast_warned and not self.stop.is_set():
            self._bcast_warned = True
            self.console.println(f"[!] Cannot send presence packets: {describe(error)} "
                                 f"(try --bcast <subnet>.255 or --peer <other PC's IP>)")

    def _send_hello(self):
        self._send_udp(f"HELLO|{self.name}|{self.tcp_port}|{self.status}")

    def _udp_broadcaster(self):
        cycle = 0
        while not self.stop.is_set():
            if cycle and cycle % 5 == 0:          # network cards can change (Wi-Fi reconnect)
                self._refresh_senders()
            self._send_hello()
            cycle += 1
            self.stop.wait(BROADCAST_INTERVAL)

    def _udp_listener(self):
        self.udp.settimeout(1.0)         # wake up every second to expire old peers
        while not self.stop.is_set():
            try:
                data, addr = self.udp.recvfrom(1024)
                self.rx_sources[addr[0]] = self.rx_sources.get(addr[0], 0) + 1
                self._handle_datagram(data, addr[0])
            except socket.timeout:
                pass
            except ConnectionResetError:  # Windows: ICMP "port unreachable" noise
                continue
            except OSError:
                if self.stop.is_set():
                    break
                time.sleep(0.2)
            self._expire_peers()

    def _handle_datagram(self, data, ip):
        parts = data.decode("utf-8", "replace").strip().split("|")
        try:
            if parts[0] == "HELLO" and len(parts) == 4:
                kind, name, port, status = parts[0], parts[1], int(parts[2]), parts[3]
                if status not in STATUSES:
                    return
            elif parts[0] == "GOODBYE" and len(parts) == 3:
                kind, name, port, status = parts[0], parts[1], int(parts[2]), None
            else:
                return
        except ValueError:
            return
        if not NAME_RE.match(name) or not 0 < port < 65536:
            return

        if name == self.name:            # our own broadcast (we hear ourselves)
            if port != self.tcp_port and not self._dup_warned:
                self._dup_warned = True
                self.console.println(f"[!] Another user on the LAN also uses the name '{name}'. "
                                     f"Names must be unique!")
            return

        if (kind == "HELLO" and ip not in self.local_ips and not ip.startswith("127.")
                and ip not in self.peer_ips):
            self.learned.add(ip)         # answer this computer directly from now on

        event = None
        with self.state:
            if kind == "GOODBYE":
                gone = self.peers.pop(name, None)
                if gone:
                    self.learned.discard(gone.ip)
                    event = f"[*] {name} went offline"
            else:
                peer = self.peers.get(name)
                if peer is None:
                    self.peers[name] = Peer(name, ip, port, status)
                    event = f"[*] {name} is online ({ip}:{port}, {status})"
                else:
                    if peer.status != status:
                        event = f"[*] {name} is now {status}"
                    peer.ip, peer.port, peer.status = ip, port, status
                    peer.last_seen = time.monotonic()
        if event:
            self.console.println(event)

    def _expire_peers(self):
        now = time.monotonic()
        with self.state:
            gone = [n for n, p in self.peers.items() if now - p.last_seen > PEER_TIMEOUT]
            for n in gone:
                self.learned.discard(self.peers[n].ip)
                del self.peers[n]
        for n in gone:
            self.console.println(f"[*] {n} went offline (no heartbeat for {PEER_TIMEOUT}s)")

    # ======================================================================
    # TCP: acceptor + one receiver thread per connection
    # ======================================================================
    def _tcp_acceptor(self):
        self.tcp.settimeout(1.0)
        while not self.stop.is_set():
            try:
                sock, addr = self.tcp.accept()
            except socket.timeout:
                continue
            except OSError:
                if self.stop.is_set():
                    break
                time.sleep(0.2)
                continue
            threading.Thread(target=self._serve_connection, args=(sock, addr),
                             daemon=True).start()

    def _serve_connection(self, sock, addr):
        """Receiver thread. The FIRST frame says what this connection is for:
        a chat (CHAT|...) or one file (FILE|...)."""
        reader = Reader(sock)
        try:
            sock.settimeout(IO_TIMEOUT)          # must introduce itself quickly
            header = reader.read_header()
            if header[0] == "CHAT" and len(header) == 3:
                name, port = header[1], int(header[2])
                if not NAME_RE.match(name) or not 0 < port < 65536:
                    raise ProtocolError("bad CHAT header")
                sock.settimeout(None)            # chats may stay idle for hours
                conn = ChatConn(name, addr[0], port, sock)
                self._register(conn, incoming=True)
                self._chat_loop(conn, reader)
            elif header[0] == "FILE" and len(header) == 4:
                self._receive_file(sock, reader, header, addr[0])
        except (ConnectionClosed, ProtocolError, ValueError, OSError):
            pass                                 # bad/unknown client: just drop it
        finally:
            try:
                sock.close()
            except OSError:
                pass

    def _register(self, conn, incoming):
        with self.state:
            old = self.conns.get(conn.name)
            self.conns[conn.name] = conn
            self.history.setdefault(conn.name, deque(maxlen=500))
            is_current = self.current == conn.name
        if incoming and old is None and not is_current:
            self.console.println(f"[*] {conn.name} opened a chat with you "
                                 f"(type /chat {conn.name} to answer)")

    def _chat_loop(self, conn, reader):
        """Receive frames from one chat connection until it ends."""
        reason = "lost"
        try:
            while True:
                header = reader.read_header()
                if header[0] == "MSG" and len(header) == 2:
                    n = int(header[1])
                    if not 0 <= n <= MAX_MSG:
                        raise ProtocolError("bad length")
                    text = reader.read_exact(n).decode("utf-8", "replace")
                    self._deliver(conn.name, text)
                elif header[0] == "BYE":
                    reason = "left"
                    break
                else:
                    raise ProtocolError("unknown frame " + header[0][:20])
        except (ProtocolError, ValueError):
            reason = "protocol"
        except (ConnectionClosed, OSError):
            reason = "lost"
        self._drop_connection(conn, reason)

    def _drop_connection(self, conn, reason):
        conn.close()
        with self.state:
            registered = self.conns.get(conn.name) is conn
            if registered:
                del self.conns[conn.name]
            was_current = registered and self.current == conn.name
            if was_current:
                self.current = None
        if not registered or conn.closed_locally:
            return
        text = {"left": f"[*] {conn.name} left the chat",
                "lost": f"[!] Connection with {conn.name} lost",
                "protocol": f"[!] Protocol error from {conn.name} - connection closed"}[reason]
        if was_current:
            text += "\n[*] Chat closed. Use /list and /chat <name> to talk to someone."
        self.console.println(text)

    def _deliver(self, name, text):
        """An incoming chat message (called by a receiver thread)."""
        line = f"[{name}] {clean(text)}"
        with self.state:
            self.history[name].append(line)
            is_current = self.current == name
            if not is_current:
                self.unread[name] = self.unread.get(name, 0) + 1
            n = self.unread.get(name, 0)
        if is_current:
            self.console.println(line)
        else:
            self.console.live(f"unread:{name}", f"[*] New message from {name} ({n} unread)")

    # ======================================================================
    # File transfer: sender thread (client) and receiver (server side)
    # ======================================================================
    def _send_file(self, path, to, ip, port, size):
        fname = os.path.basename(path)
        key = f"send:{next(self._transfer_ids)}"
        label = f"[*] Sending {fname} ({human_size(size)}) to {to} ..."
        say = self.console.live
        sock = None
        try:
            say(key, f"{label} waiting for {to} to accept", minor=True)
            sock = socket.create_connection((ip, port), timeout=CONNECT_TIMEOUT)
            sock.settimeout(IO_TIMEOUT)
            reader = Reader(sock)
            sock.sendall(f"FILE|{self.name}|{quote(fname)}|{size}\n".encode("utf-8"))
            sock.settimeout(WAIT_FOR_ACCEPT)      # a human has to click "accept"
            reply = reader.read_header()
            sock.settimeout(IO_TIMEOUT)
            if reply[0] != "READY":
                raise TransferError(reply[1] if len(reply) > 1 else "refused by receiver")
            sent, last = 0, -1
            with open(path, "rb") as f:
                while sent < size:
                    chunk = f.read(min(CHUNK, size - sent))
                    if not chunk:
                        raise TransferError("file changed while sending")
                    sock.sendall(chunk)
                    sent += len(chunk)
                    pct = sent * 100 // size
                    if pct != last:
                        last = pct
                        say(key, f"{label} {pct}%", minor=True)
                    if self.file_delay:
                        time.sleep(self.file_delay)
            reply = reader.read_header()               # wait for the receiver's OK
            if reply[0] != "OK":
                raise TransferError(reply[1] if len(reply) > 1 else "receiver reported an error")
            say(key, f"{label} 100%  Done.", final=True)
        except (OSError, ConnectionClosed, ProtocolError, TransferError) as e:
            say(key, f"[!] Sending {fname} to {to} failed: {describe(e)}", final=True)
        finally:
            if sock:
                sock.close()

    @staticmethod
    def _peer_gone(sock):
        """True if the sender closed the connection while we wait (it sends nothing before READY)."""
        try:
            if select.select([sock], [], [], 0)[0]:
                return sock.recv(1, socket.MSG_PEEK) == b""
        except OSError:
            return True
        return False

    def _await_decision(self, sock, sender, ip, fname, size):
        """Ask the user. NOTHING is written to disk (and the sender sends no data) until
        they type /accept. Returns True only if the file was accepted."""
        with self.state:
            offer = None
            if len(self.offers) < MAX_OFFERS:
                offer = Offer(next(self._offer_ids), sender, ip, fname, size,
                              os.path.abspath(self.downloads))
                self.offers[offer.id] = offer
        if offer is None:
            self._reply(sock, "ERR|receiver has too many pending file offers")
            return False
        if self.offer_hook:                                   # GUI: dialog
            self.offer_hook(offer)
        else:
            lines = [f'[*] File offer #{offer.id} from {sender} ({ip}): "{fname}" '
                     f'({human_size(size)})']
            if offer.risky:
                lines.append(f"[!] Warning: {os.path.splitext(fname)[1].lower()} files can run "
                             f"programs and may contain malware. Accept only from someone you trust.")
            lines.append(f'    /accept {offer.id}  to save it in "{self.downloads}",   '
                         f'/reject {offer.id}  to refuse.   (expires in {int(self.offer_timeout)} s)')
            self.console.println("\n".join(lines))

        outcome = "expired"
        deadline = time.monotonic() + self.offer_timeout
        while time.monotonic() < deadline and not self.stop.is_set():
            if offer.event.wait(0.5):
                outcome = "accepted" if offer.accepted else "rejected"
                break
            if self._peer_gone(sock):
                outcome = "cancelled"
                break
        with self.state:
            self.offers.pop(offer.id, None)
        if outcome == "accepted":
            return True
        if outcome == "rejected":
            self._reply(sock, f"ERR|Rejected by {self.name}")
        elif outcome == "expired":
            self.console.println(f"[*] File offer #{offer.id} ({fname}) expired - no answer.")
            self._reply(sock, "ERR|No answer (offer expired)")
        else:
            self.console.println(f"[*] {sender} cancelled sending {fname}.")
        return False

    @staticmethod
    def _reply(sock, text):
        try:
            sock.sendall((text + "\n").encode("utf-8"))
        except OSError:
            pass

    def _receive_file(self, sock, reader, header, ip=""):
        _, sender, quoted, size_text = header
        size = int(size_text)                           # ValueError -> dropped by caller
        if size < 0:
            raise ProtocolError("negative size")
        sender = clean(sender)[:32]
        fname = safe_filename(unquote(quoted))
        if not self._await_decision(sock, sender, ip, fname, size):
            return
        os.makedirs(self.downloads, exist_ok=True)
        dest = unique_path(self.downloads, fname)
        tmp = dest + ".part"
        key = f"recv:{next(self._transfer_ids)}"
        label = f"[*] Receiving {fname} ({human_size(size)}) from {sender} ..."
        say = self.console.live
        out, saved = None, False
        try:
            try:
                out = open(tmp, "wb")
            except OSError as e:
                sock.sendall(f"ERR|cannot write file: {e.strerror}\n".encode("utf-8"))
                raise
            sock.sendall(b"READY|\n")
            got, last = 0, -1
            say(key, f"{label} 0%", minor=True)
            while got < size:
                chunk = reader.read_some(min(CHUNK, size - got))
                out.write(chunk)
                got += len(chunk)
                pct = got * 100 // size
                if pct != last:
                    last = pct
                    say(key, f"{label} {pct}%", minor=True)
            out.close()
            out = None
            os.replace(tmp, dest)
            saved = True
            try:
                sock.sendall(f"OK|{size}\n".encode("utf-8"))
            except OSError:
                pass
            say(key, f"{label} 100%  Done. Saved as {dest}", final=True)
        except (OSError, ConnectionClosed) as e:
            say(key, f"[!] Receiving {fname} from {sender} failed: {describe(e)} "
                     f"(partial file deleted)", final=True)
        finally:
            if out:
                out.close()
            if not saved:
                try:
                    os.remove(tmp)
                except OSError:
                    pass

    # ======================================================================
    # Commands typed by the user (main thread)
    # ======================================================================
    HELP = (
        "Commands:\n"
        "  /list                   show online users (number, name, address, status)\n"
        "  /chat <name|number>     open a chat with a user\n"
        "  <any text>              send a message to the current chat partner\n"
        "  /send <file>            send a file to the current chat partner\n"
        "  /accept [number]        accept an incoming file offer (nothing is saved before this)\n"
        "  /reject [number]        refuse an incoming file offer\n"
        "  /leave                  close the current chat\n"
        "  /status <online|away>   change your status\n"
        "  /net                    network diagnostics (why can't I see the other PC?)"
        "\n"
        "  /help                   show this help\n"
        "  /quit                   exit"
    )

    def handle_line(self, line):
        """Returns False when the program should exit."""
        line = line.strip()
        if not line:
            return True
        if not line.startswith("/"):
            self._send_chat(line)
            return True
        if self.console.echo_input:
            self.console.println(PROMPT + line)
        cmd, _, arg = line.partition(" ")
        cmd, arg = cmd.lower(), arg.strip()
        if cmd == "/list":
            self._cmd_list()
        elif cmd == "/chat":
            self._cmd_chat(arg)
        elif cmd == "/send":
            self._cmd_send(arg)
        elif cmd == "/leave":
            self._cmd_leave()
        elif cmd == "/status":
            self._cmd_status(arg)
        elif cmd in ("/accept", "/reject"):
            self._cmd_decide(arg, cmd == "/accept")
        elif cmd == "/net":
            self._cmd_net()
        elif cmd == "/help":
            self.console.println(self.HELP)
        elif cmd in ("/quit", "/exit"):
            return False
        else:
            self.console.println(f"[!] Unknown command: {clean(cmd)[:30]}\n"
                                 f"    Commands: /list /chat /send /accept /reject /leave /status /net /help /quit")
        return True

    def _sorted_peers(self):
        return sorted(self.peers.values(), key=lambda p: p.name.lower())

    def _cmd_list(self):
        with self.state:
            peers = [(p.name, p.ip, p.port, p.status) for p in self._sorted_peers()]
            unread, current = dict(self.unread), self.current
        if not peers:
            self.console.println("[*] Nobody else is online.")
            return
        rows = []
        for i, (name, ip, port, status) in enumerate(peers, 1):
            row = f"  {i}. {name:<12} ({ip}:{port})  {status}"
            if name == current:
                row += "   <- chatting"
            if unread.get(name):
                row += f"   [{unread[name]} unread]"
            rows.append(row)
        self.console.println("\n".join(rows))

    def _resolve(self, arg):
        """'2' / 'minh' / 'mi' -> (name, ip, port) or None."""
        with self.state:
            peers = self._sorted_peers()
            if arg.isdigit():
                i = int(arg)
                return (peers[i - 1].name, peers[i - 1].ip, peers[i - 1].port) \
                    if 1 <= i <= len(peers) else None
            exact = [p for p in peers if p.name.lower() == arg.lower()]
            prefix = [p for p in peers if p.name.lower().startswith(arg.lower())]
            match = exact or (prefix if len(prefix) == 1 else [])
            if match:
                return match[0].name, match[0].ip, match[0].port
            # not in the UDP list any more, but a TCP chat may still be open
            for name, c in self.conns.items():
                if name.lower() == arg.lower():
                    return name, c.ip, c.port
        return None

    def _cmd_chat(self, arg):
        if not arg:
            self.console.println("[!] Usage: /chat <name|number>   (see /list)")
            return
        target = self._resolve(arg)
        if target is None:
            self.console.println(f"[!] No online user '{clean(arg)[:30]}'. Type /list.")
            return
        name, ip, port = target
        with self.state:
            conn = self.conns.get(name)
        opened = False
        if conn is None:
            self.console.println(f"[*] Connecting to {name} ({ip}:{port}) ...")
            try:
                conn = self._connect(name, ip, port)
            except OSError as e:
                self.console.println(f"[!] Cannot connect to {name}: {describe(e)}. "
                                     f"The user may have gone offline.")
                return
            opened = True
        with self.state:
            self.current = name
            n = self.unread.pop(name, 0)
            history = list(self.history.get(name, ()))
        lines = []
        if opened:
            lines.append(f"[*] Connected to {name} ({conn.ip}:{conn.port})")
        if n:
            lines.append(f"[*] Switched to {name} - {n} unread:")
            lines += history[-n:]
        elif not opened:
            lines.append(f"[*] Switched to {name}")
            lines += history[-5:]
        self.console.println("\n".join(lines))

    def _connect(self, name, ip, port):
        sock = socket.create_connection((ip, port), timeout=CONNECT_TIMEOUT)
        try:
            sock.settimeout(IO_TIMEOUT)
            sock.sendall(f"CHAT|{self.name}|{self.tcp_port}\n".encode("utf-8"))
            sock.settimeout(None)
        except OSError:
            sock.close()
            raise
        conn = ChatConn(name, ip, port, sock)
        self._register(conn, incoming=False)
        threading.Thread(target=self._chat_loop, args=(conn, Reader(sock)),
                         daemon=True).start()
        return conn

    def _send_chat(self, text):
        with self.state:
            name = self.current
            conn = self.conns.get(name) if name else None
        if name is None or conn is None:
            self.console.println("[!] No chat partner. Use /chat <name|number> first (see /list).")
            return
        if len(text.encode("utf-8")) > MAX_MSG:
            self.console.println("[!] Message too long.")
            return
        try:
            conn.send_msg(text)
        except OSError:
            self._drop_connection(conn, "lost")
            return
        line = f"[{self.name}] {text}"
        with self.state:
            self.history[name].append(line)
        self.console.println(line)

    def _cmd_send(self, arg):
        with self.state:
            name = self.current
            conn = self.conns.get(name) if name else None
        if conn is None:
            self.console.println("[!] No chat partner. Use /chat <name|number> first.")
            return
        if not arg:
            self.console.println("[!] Usage: /send <file>")
            return
        path = os.path.expanduser(arg.strip("\"'"))
        if not os.path.exists(path):
            self.console.println(f"[!] File not found: {path}")
            return
        if not os.path.isfile(path):
            self.console.println(f"[!] Not a regular file: {path}")
            return
        try:
            size = os.path.getsize(path)
            open(path, "rb").close()                    # can we read it?
        except OSError as e:
            self.console.println(f"[!] Cannot read {path}: {e.strerror}")
            return
        threading.Thread(target=self._send_file, args=(path, name, conn.ip, conn.port, size),
                         daemon=True).start()

    def _cmd_leave(self):
        with self.state:
            name = self.current
            conn = self.conns.pop(name, None) if name else None
            self.current = None
        if name is None:
            self.console.println("[!] You are not in a chat.")
            return
        if conn:
            conn.closed_locally = True
            conn.send_bye()
            conn.close()
        self.console.println(f"[*] Left the chat with {name}.")

    def _cmd_decide(self, arg, accept):
        with self.state:
            offers = sorted(self.offers.values(), key=lambda o: o.id)
        wanted = None
        if not offers:
            self.console.println("[!] No file offers are waiting.")
            return
        if arg:
            wanted = next((o for o in offers if str(o.id) == arg.lstrip("#")), None)
            if wanted is None:
                self.console.println(f"[!] No waiting offer '{clean(arg)[:20]}'.")
                return
        elif len(offers) == 1:
            wanted = offers[0]
        else:
            self.console.println("[!] Several offers are waiting, say which one: " + ", ".join(
                f"#{o.id} {o.fname} from {o.sender}" for o in offers))
            return
        wanted.accepted = accept
        wanted.event.set()
        self.console.println(f"[*] {'Accepted' if accept else 'Rejected'} {wanted.fname} "
                             f"from {wanted.sender}.")

    def _cmd_net(self):
        seen = dict(self.rx_sources)
        others = {ip: n for ip, n in seen.items()
                  if ip not in self.local_ips and not ip.startswith("127.")}
        targets = sorted({dest[0] for _, dest in self._udp_destinations()})
        lines = [f"[*] This computer: {', '.join(sorted(self.local_ips)) or 'unknown'}",
                 f"[*] Presence packets are sent to: {', '.join(targets)}",
                 f"[*] UDP packets received so far: {sum(seen.values())}"]
        if others:
            lines[-1] += " - from other computers: " + ", ".join(
                f"{ip} ({n})" for ip, n in sorted(others.items()))
        else:
            lines.append("[!] Nothing heard from another computer yet (normal if you test on one PC).\n"
                         "    Otherwise check: same Wi-Fi? Windows Firewall (allow Python / LANChat on "
                         "Private networks)? Then start with --peer <IP of the other PC>.")
        self.console.println("\n".join(lines))

    def _cmd_status(self, arg):
        arg = arg.lower()
        if arg not in STATUSES:
            self.console.println(f"[!] Usage: /status <online|away>   (now: {self.status})")
            return
        self.status = arg
        self._send_hello()                  # tell everybody NOW, not in 3 seconds
        self.console.println(f"[*] Status set to {arg}")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description="LAN Chat & File Sharing (UDP discovery, TCP chat)")
    ap.add_argument("--name", default=socket.gethostname().split(".")[0], help="your user name")
    ap.add_argument("--port", type=int, default=5000, help="TCP port to listen on (default 5000)")
    ap.add_argument("--udp-port", type=int, default=UDP_PORT, help="UDP discovery port (default 9999)")
    ap.add_argument("--bcast", default="auto",
                    help="broadcast address. 'auto' (default) = every network card; "
                         "127.255.255.255 = one PC offline; 192.168.1.255 = a specific subnet")
    ap.add_argument("--peer", action="append", default=[], metavar="IP",
                    help="IP of another computer to contact directly even if broadcast is "
                         "blocked (can be repeated). One side is enough.")
    ap.add_argument("--downloads", default="downloads", help="folder for received files")
    ap.add_argument("--ui", choices=("auto", "manual", "plain"), default="auto",
                    help="manual = redraw input line (default on a terminal), plain = simple input()")
    ap.add_argument("--offer-timeout", type=float, default=OFFER_TIMEOUT,
                    help="seconds you have to answer a file offer (default 60)")
    ap.add_argument("--file-delay", type=float, default=0.0,
                    help="demo aid: sleep this many seconds after each 64 KB chunk sent")
    args = ap.parse_args()

    if not NAME_RE.match(args.name):
        sys.exit("Invalid --name: use 1-32 letters/digits/._- (no spaces, no '|').")
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        if not sys.stdin.isatty():       # piped input (tests, scripts): Windows would use cp1252
            sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

    for ip in args.peer:
        try:
            ipaddress.IPv4Address(ip)
        except ValueError:
            sys.exit(f"Invalid --peer '{ip}': give an IPv4 address such as 192.168.1.7")

    console = make_console(args.ui)
    app = LanChat(args.name, args.port, args.udp_port, args.bcast,
                  args.downloads, args.file_delay, console, peers=args.peer,
                  offer_timeout=args.offer_timeout)
    try:
        app.start()
    except OSError as e:
        console.close()
        sys.exit(f"[!] Cannot start: {describe(e)}  (is TCP port {args.port} already used? "
                 f"try --port {args.port + 1})")

    console.start()
    where = "every network card" if app.auto_bcast else args.bcast
    console.println(f"[*] Listening on TCP port {args.port}\n"
                    f"[*] Broadcasting presence on UDP port {args.udp_port} -> {where}"
                    + (f" + directly to {', '.join(args.peer)}" if args.peer else "") + "\n"
                    f"[*] This computer: {', '.join(sorted(app.local_ips)) or 'unknown'}\n"
                    f"[*] You are '{args.name}'. Type /help for commands.")
    try:
        while True:
            line = console.read_line()
            if line is None or not app.handle_line(line):
                break
    except KeyboardInterrupt:
        pass
    finally:
        app.shutdown()
        console.close()
        print("\n[*] Bye!")


if __name__ == "__main__":
    main()
