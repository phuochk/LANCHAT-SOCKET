#!/usr/bin/env python3
"""
LAN Chat & File Sharing - desktop app (Tkinter, dark "black + electric blue" theme)
==================================================================================
Same engine as lanchat.py (UDP discovery, TCP chat, file transfer with accept/reject);
this file only adds the window. Keep it in the SAME folder as lanchat.py.

    python lanchat_gui.py                   # asks for name / port in a start-up dialog
    python lanchat_gui.py --name Quan       # no dialog

Logo: put the official HCMUS logo next to this file as  hcmus_logo.png  (PNG/GIF, about
100-250 px high, transparent background is best). Without it a text badge is shown.
For a .exe:  pyinstaller --onefile --windowed --add-data "hcmus_logo.png;." lanchat_gui.py

How the GUI is connected to the engine
  * The engine talks to a "console": QueueConsole.println()/live() draw nothing, they put
    events into a queue that the Tk main thread empties every 100 ms (Tk widgets may only
    be touched from the main thread).
  * Everything the user does becomes the same text commands as in the CLI (/chat Minh,
    /send file, /status away, /accept 1, plain text = message). ONE worker thread runs them,
    so messages keep their order and the window never freezes.
  * The user list is rebuilt from app.peers (under the app.state lock) every 500 ms.
"""
import argparse
import ipaddress
import os
import queue
import re
import socket
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from lanchat import NAME_RE, STATUSES, UDP_PORT, Console, LanChat, describe, human_size

# ----------------------------------------------------------------------------- theme
FONT = "Segoe UI" if sys.platform == "win32" else "Helvetica"
BG = "#070b14"          # window / chat background (near black)
PANEL = "#0d1424"       # header, sidebar
PANEL2 = "#121c33"      # raised: inputs, cards
BORDER = "#1c2a45"
ROW_ACTIVE = "#13264a"
ACCENT = "#2f7bff"      # electric blue
ACCENT_HI = "#5b9bff"
ACCENT2 = "#22d3ee"     # cyan (gradient end, names)
TEXT = "#e8eefc"
MUTED = "#7d8db0"
DIM = "#3b4a6b"
GOOD, WARN, BAD = "#22c55e", "#f59e0b", "#ff5d5d"
BUBBLE_ME = "#1d4ed8"
BUBBLE_PEER = "#18233d"
AVATARS = ("#2f7bff", "#0ea5a4", "#7c5cff", "#e0568a", "#d98a1c", "#3aa66b")
LOGO_NAMES = ("hcmus_logo.png", "hcmus_logo.gif", "hcmus.png", "logo.png")

PUMP_MS = 100        # how often the event queue is emptied
USERS_MS = 500       # how often the user list is refreshed


SCALE = 1.0                  # screen scaling (125 % -> 1.25): fixed pixel sizes are multiplied by it


def S(px):
    return int(round(px * SCALE))


def set_scale(root):
    global SCALE
    try:
        SCALE = max(1.0, float(root.winfo_fpixels("1i")) / 96.0)
    except Exception:
        SCALE = 1.0


def lerp_color(c1, c2, t):
    a = [int(c1[i:i + 2], 16) for i in (1, 3, 5)]
    b = [int(c2[i:i + 2], 16) for i in (1, 3, 5)]
    return "#%02x%02x%02x" % tuple(round(x + (y - x) * t) for x, y in zip(a, b))


def avatar_color(name):
    return AVATARS[sum(map(ord, name)) % len(AVATARS)]


def draw_gradient(canvas, width, height, c1=ACCENT, c2=ACCENT2):
    """Horizontal gradient strip: the blue accent line under the header."""
    canvas.delete("all")
    steps = max(1, width // 3)
    for i in range(steps):
        x0, x1 = i * width / steps, (i + 1) * width / steps + 1
        canvas.create_rectangle(x0, 0, x1, height, fill=lerp_color(c1, c2, i / steps), outline="")


def center_window(win, w, h):
    win.update_idletasks()
    x, y = (win.winfo_screenwidth() - w) // 2, (win.winfo_screenheight() - h) // 3
    win.geometry(f"{w}x{h}+{max(0, x)}+{max(0, y)}")


def fit_window(win, min_w, min_h):
    """Centre a window at least min_w x min_h that is also big enough for its content."""
    win.update_idletasks()
    center_window(win, max(S(min_w), win.winfo_reqwidth()), max(S(min_h), win.winfo_reqheight()))


def dark_titlebar(win):
    """Windows 10/11: dark title bar so the frame matches the theme (ignored elsewhere)."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        win.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(win.winfo_id())
        for attr in (20, 19):                                  # immersive dark mode
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(ctypes.c_int(1)), 4)
        rgb = int(PANEL[1:3], 16) | int(PANEL[3:5], 16) << 8 | int(PANEL[5:7], 16) << 16
        ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(ctypes.c_int(rgb)), 4)
    except Exception:
        pass


def find_logo():
    dirs = [os.path.dirname(os.path.abspath(__file__))]
    if getattr(sys, "_MEIPASS", None):                         # inside a PyInstaller .exe
        dirs.insert(0, sys._MEIPASS)
    for d in dirs:
        for name in LOGO_NAMES:
            path = os.path.join(d, name)
            if os.path.isfile(path):
                return path
    return None


def make_logo(parent, bg, height):
    """The HCMUS logo (hcmus_logo.png next to this file) or a text badge as a placeholder.
    Returns (widget, PhotoImage-or-None)."""
    height = S(height)
    path = find_logo()
    if path:
        try:
            img = tk.PhotoImage(file=path)
            factor = max(1, -(-img.height() // height))        # ceil: shrink to ~height px
            if factor > 1:
                img = img.subsample(factor)
            label = tk.Label(parent, image=img, bg=bg, bd=0)
            label.image = img                                  # keep a reference
            return label, img
        except tk.TclError:
            pass
    size = height
    cv = tk.Canvas(parent, width=size, height=size, bg=bg, highlightthickness=0, bd=0)
    cv.create_oval(2, 2, size - 2, size - 2, outline=ACCENT, width=2)
    cv.create_oval(7, 7, size - 7, size - 7, outline=ACCENT2, width=1)
    cv.create_text(size / 2, size / 2, text="HCMUS", fill=TEXT, font=(FONT, max(7, size // 7), "bold"))
    return cv, None


def flat_button(parent, text, command, primary=False, bold=False):
    bg, fg = (ACCENT, "#ffffff") if primary else (PANEL2, TEXT)
    hover = ACCENT_HI if primary else BORDER
    b = tk.Button(parent, text=text, command=command, bg=bg, fg=fg, activebackground=hover,
                  activeforeground=fg, disabledforeground=DIM, relief="flat", bd=0,
                  highlightthickness=0, padx=16, pady=7, cursor="hand2",
                  font=(FONT, 10, "bold" if (primary or bold) else "normal"))

    def paint(color):
        if str(b.cget("state")) != "disabled":
            b.configure(bg=color)
    b.bind("<Enter>", lambda e: paint(hover))
    b.bind("<Leave>", lambda e: paint(bg))
    b.base_bg = bg
    return b


def styled_entry(parent, **kw):
    return tk.Entry(parent, bg=PANEL2, fg=TEXT, insertbackground=ACCENT2, relief="flat", bd=0,
                    highlightthickness=1, highlightbackground=BORDER, highlightcolor=ACCENT,
                    font=(FONT, 11), selectbackground=ACCENT, selectforeground="#ffffff", **kw)


class QueueConsole(Console):
    """A 'console' that only forwards what the engine wants to show to the GUI."""
    echo_input = False

    def __init__(self):
        self.events = queue.Queue()

    def println(self, text):
        self.events.put(("line", text))

    def live(self, key, text, final=False, minor=False):
        self.events.put(("live", key, text, final))


# ----------------------------------------------------------------------------- small widgets
class Avatar:
    """Round coloured initial with a status dot (green online / amber away)."""

    def __init__(self, parent, name, status, bg, size=42):
        base, size = size, S(size)
        self.size = size
        self.canvas = tk.Canvas(parent, width=size, height=size, bg=bg, highlightthickness=0, bd=0)
        self.canvas.create_oval(2, 2, size - 2, size - 2, fill=avatar_color(name) if name else PANEL2,
                                outline="" if name else BORDER)
        self.canvas.create_text(size / 2, size / 2, text=(name[:1].upper() if name else "?"),
                                fill="#ffffff" if name else MUTED, font=(FONT, base // 3, "bold"))
        self.dot = None
        if name and status:
            c, r = size * 0.76, size * 0.14
            self.dot = self.canvas.create_oval(c - r, c - r, c + r, c + r, outline=bg, width=2,
                                               fill=GOOD if status == "online" else WARN)

    def set_ring(self, color):
        if self.dot is not None:
            self.canvas.itemconfigure(self.dot, outline=color)


class UserRow:
    """One card in the sidebar: avatar, name, status line, unread badge."""

    def __init__(self, parent, name, status, unread, active, on_click):
        self.bg = ROW_ACTIVE if active else PANEL
        self.hover = ROW_ACTIVE if active else PANEL2
        self.frame = tk.Frame(parent, bg=self.bg, cursor="hand2")
        self.stripe = tk.Frame(self.frame, bg=ACCENT if active else self.bg, width=3)
        self.stripe.pack(side="left", fill="y")
        self.avatar = Avatar(self.frame, name, status, self.bg)
        self.avatar.canvas.pack(side="left", padx=(10, 10), pady=9)
        self.info = tk.Frame(self.frame, bg=self.bg)
        self.info.pack(side="left", fill="x", expand=True)
        self.name = tk.Label(self.info, text=name, bg=self.bg, fg=TEXT, anchor="w",
                             font=(FONT, 11, "bold"))
        self.name.pack(fill="x")
        sub = "chatting" if active else ("away" if status == "away" else "online")
        self.sub = tk.Label(self.info, text=sub, bg=self.bg, anchor="w",
                            fg=ACCENT2 if active else (WARN if status == "away" else MUTED),
                            font=(FONT, 9))
        self.sub.pack(fill="x")
        self.badge = None
        if unread:
            self.badge = tk.Label(self.frame, text=str(unread), bg=ACCENT, fg="#ffffff",
                                  font=(FONT, 9, "bold"), padx=8, pady=1)
            self.badge.pack(side="right", padx=12)
        for w in (self.frame, self.stripe, self.avatar.canvas, self.info, self.name, self.sub,
                  self.badge):
            if w is not None:
                w.bind("<Button-1>", lambda e, n=name: on_click(n))
                w.bind("<Enter>", lambda e: self._paint(self.hover))
                w.bind("<Leave>", lambda e: self._paint(self.bg))

    def _paint(self, color):
        for w in (self.frame, self.avatar.canvas, self.info, self.name, self.sub):
            w.configure(bg=color)
        self.avatar.set_ring(color)


class Bar:
    """Slim progress bar (electric blue on dark)."""

    def __init__(self, parent, height=6):
        height = S(height)
        self.height, self.width, self.value = height, 200, 0
        self.canvas = tk.Canvas(parent, height=height, bg=BORDER, highlightthickness=0, bd=0)
        self.fill = self.canvas.create_rectangle(0, 0, 0, height, fill=ACCENT, outline="")
        self.canvas.bind("<Configure>", self._on_resize)

    def _on_resize(self, event):
        self.width = event.width
        self._redraw()

    def _redraw(self):
        self.canvas.coords(self.fill, 0, 0, self.width * self.value / 100, self.height)

    def set(self, pct):
        self.value = max(0, min(100, pct))
        self._redraw()


# ----------------------------------------------------------------------------- main window
class ChatWindow:
    def __init__(self, root, app, console):
        self.root, self.app, self.console = root, app, console
        self.shown_rows = None        # what the sidebar currently displays
        self.shown_current = object()
        self.user_names = []          # user names in sidebar order
        self.transfers = {}           # key -> (frame, label, Bar)
        self.closing = False
        self.pending_offers = []      # incoming files waiting for a Yes/No answer
        self.asking = False
        self.log = []                 # every transcript line: (raw line, kind)
        self._last_sender = None
        self.logo_img = None

        self.notice = tk.StringVar(value="Ready")
        self.status_var = tk.StringVar(value=app.status)
        self._build()

        self.commands = queue.Queue()
        threading.Thread(target=self._worker, daemon=True).start()

        # called by an engine thread when somebody wants to send us a file
        app.offer_hook = lambda offer: console.events.put(("offer", offer))

        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.after(PUMP_MS, self._pump)
        root.after(USERS_MS, self._refresh_loop)

    # ------------------------------------------------------------------ layout
    def _build(self):
        r, app = self.root, self.app
        r.title(f"LAN Chat - {app.name}")
        r.configure(bg=BG)
        r.minsize(S(820), S(520))
        center_window(r, S(1020), S(680))
        dark_titlebar(r)
        r.columnconfigure(0, weight=1)
        r.rowconfigure(2, weight=1)

        # ---- header: logo + title on the left, user / status / tools on the right
        head = tk.Frame(r, bg=PANEL, height=S(70))
        head.grid(row=0, column=0, sticky="ew")
        head.pack_propagate(False)
        logo, self.logo_img = make_logo(head, PANEL, 48)
        logo.pack(side="left", padx=(18, 12))
        if self.logo_img is not None:
            try:
                r.iconphoto(True, self.logo_img)
            except tk.TclError:
                pass
        titles = tk.Frame(head, bg=PANEL)
        titles.pack(side="left")
        tk.Label(titles, text="LAN CHAT", bg=PANEL, fg=TEXT, font=(FONT, 16, "bold")).pack(anchor="w")
        tk.Label(titles, text="University of Science  \u00b7  VNU-HCM", bg=PANEL, fg=ACCENT2,
                 font=(FONT, 9)).pack(anchor="w")

        right = tk.Frame(head, bg=PANEL)
        right.pack(side="right", padx=18)
        flat_button(right, "Network info", lambda: self.run("/net")).pack(side="right", padx=(12, 0))
        seg = tk.Frame(right, bg=PANEL2)
        seg.pack(side="right", padx=(12, 0))
        self.status_btns = {}
        for st in STATUSES:
            b = tk.Button(seg, text=("\u25cf " + st.capitalize()), relief="flat", bd=0, padx=12, pady=6,
                          highlightthickness=0, cursor="hand2", font=(FONT, 10),
                          command=lambda s=st: self._set_status(s))
            b.pack(side="left", padx=2, pady=2)
            self.status_btns[st] = b
        me = tk.Frame(right, bg=PANEL)
        me.pack(side="right")
        Avatar(me, app.name, app.status, PANEL, size=38).canvas.pack(side="left")
        who = tk.Frame(me, bg=PANEL)
        who.pack(side="left", padx=(8, 0))
        tk.Label(who, text=app.name, bg=PANEL, fg=TEXT, font=(FONT, 11, "bold")).pack(anchor="w")
        tk.Label(who, text=f"TCP {app.tcp_port}  \u00b7  UDP {app.udp_port}", bg=PANEL, fg=MUTED,
                 font=(FONT, 8)).pack(anchor="w")

        line = tk.Canvas(r, height=S(3), bg=BG, highlightthickness=0, bd=0)
        line.grid(row=1, column=0, sticky="ew")
        line.bind("<Configure>", lambda e: draw_gradient(line, e.width, S(3)))

        body = tk.Frame(r, bg=BG)
        body.grid(row=2, column=0, sticky="nsew")

        # ---- sidebar: online users
        side = tk.Frame(body, bg=PANEL, width=S(280))
        side.pack(side="left", fill="y")
        side.pack_propagate(False)
        top = tk.Frame(side, bg=PANEL)
        top.pack(fill="x", padx=16, pady=(16, 8))
        tk.Label(top, text="ONLINE", bg=PANEL, fg=MUTED, font=(FONT, 9, "bold")).pack(side="left")
        self.count_label = tk.Label(top, text="0", bg=PANEL2, fg=ACCENT2, font=(FONT, 9, "bold"),
                                    padx=8)
        self.count_label.pack(side="left", padx=8)
        holder = tk.Frame(side, bg=PANEL)
        holder.pack(fill="both", expand=True)
        self.user_canvas = tk.Canvas(holder, bg=PANEL, highlightthickness=0, bd=0)
        self.user_canvas.pack(fill="both", expand=True)
        self.user_inner = tk.Frame(self.user_canvas, bg=PANEL)
        win_id = self.user_canvas.create_window((0, 0), window=self.user_inner, anchor="nw")
        self.user_canvas.bind("<Configure>", lambda e: self.user_canvas.itemconfigure(win_id, width=e.width))
        self.user_inner.bind("<Configure>", lambda e: self.user_canvas.configure(
            scrollregion=self.user_canvas.bbox("all")))
        self.user_canvas.bind("<MouseWheel>", lambda e: self.user_canvas.yview_scroll(
            -1 if e.delta > 0 else 1, "units"))
        tk.Label(side, text="Click a user to start chatting", bg=PANEL, fg=DIM,
                 font=(FONT, 9)).pack(side="bottom", pady=10)
        tk.Frame(body, bg=BORDER, width=1).pack(side="left", fill="y")

        # ---- chat panel
        chat = tk.Frame(body, bg=BG)
        chat.pack(side="left", fill="both", expand=True)
        chead = tk.Frame(chat, bg=BG, height=S(64))
        chead.pack(fill="x")
        chead.pack_propagate(False)
        self.head_avatar_box = tk.Frame(chead, bg=BG)
        self.head_avatar_box.pack(side="left", padx=(18, 10))
        self.head_avatar = None
        info = tk.Frame(chead, bg=BG)
        info.pack(side="left")
        self.partner_label = tk.Label(info, text="", bg=BG, fg=TEXT, font=(FONT, 14, "bold"))
        self.partner_label.pack(anchor="w")
        self.partner_sub = tk.Label(info, text="", bg=BG, fg=MUTED, font=(FONT, 9))
        self.partner_sub.pack(anchor="w")
        self.leave_btn = flat_button(chead, "Leave", lambda: self.run("/leave"))
        self.leave_btn.pack(side="right", padx=(8, 18))
        self.file_btn = flat_button(chead, "Send file", self._on_send_file, primary=True)
        self.file_btn.pack(side="right")
        tk.Frame(chat, bg=BORDER, height=1).pack(fill="x")

        bottom = tk.Frame(chat, bg=BG)
        bottom.pack(side="bottom", fill="x", padx=18, pady=(6, 14))
        self.xfer_frame = tk.Frame(chat, bg=BG)               # one progress card per transfer
        self.xfer_frame.pack(side="bottom", fill="x", padx=18)
        self.entry = styled_entry(bottom)
        self.entry.pack(side="left", fill="x", expand=True, ipady=9)
        self.entry.bind("<Return>", lambda e: self._on_enter())
        flat_button(bottom, "Send  \u27a4", self._on_enter, primary=True).pack(side="left", padx=(10, 0))

        area = tk.Frame(chat, bg=BG)
        area.pack(fill="both", expand=True)
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("Dark.Vertical.TScrollbar", troughcolor=BG, background=BORDER, bordercolor=BG,
                        arrowcolor=MUTED, lightcolor=BORDER, darkcolor=BORDER, relief="flat")
        style.map("Dark.Vertical.TScrollbar", background=[("active", ACCENT)])
        scroll = ttk.Scrollbar(area, style="Dark.Vertical.TScrollbar", orient="vertical")
        scroll.pack(side="right", fill="y")
        self.text = tk.Text(area, wrap="word", state="disabled", bg=BG, fg=TEXT, bd=0, relief="flat",
                            highlightthickness=0, padx=14, pady=10, font=(FONT, 11),
                            insertbackground=BG, selectbackground=ACCENT, inactiveselectbackground=DIM,
                            yscrollcommand=scroll.set)
        scroll.configure(command=self.text.yview)
        self.text.pack(side="left", fill="both", expand=True)
        body_font, small = (FONT, 11), (FONT, 9)
        t = self.text
        t.tag_configure("me", background=BUBBLE_ME, foreground="#ffffff", justify="right", font=body_font,
                        lmargin1=S(170), lmargin2=S(170), rmargin=8, spacing1=2, spacing3=8)
        t.tag_configure("peer", background=BUBBLE_PEER, foreground=TEXT, justify="left", font=body_font,
                        lmargin1=8, lmargin2=8, rmargin=S(170), spacing1=2, spacing3=8)
        t.tag_configure("meta_me", foreground=MUTED, justify="right", font=small,
                        lmargin1=S(170), lmargin2=S(170), rmargin=10, spacing1=8)
        t.tag_configure("meta_peer", foreground=ACCENT2, justify="left", font=small,
                        lmargin1=10, lmargin2=10, rmargin=S(170), spacing1=8)
        t.tag_configure("sys", foreground=MUTED, justify="center", font=small, spacing1=4, spacing3=4)
        t.tag_configure("err", foreground=BAD, justify="center", font=small, spacing1=4, spacing3=4)
        t.tag_configure("note", foreground=MUTED, justify="left", font=(FONT, 9), lmargin1=12, lmargin2=12)

        strip = tk.Frame(r, bg=PANEL, height=S(26))
        strip.grid(row=3, column=0, sticky="ew")
        strip.pack_propagate(False)
        tk.Label(strip, textvariable=self.notice, bg=PANEL, fg=MUTED, font=(FONT, 9), anchor="w").pack(
            side="left", padx=14)
        tk.Label(strip, text="HCMUS  \u00b7  Computer Networks project", bg=PANEL, fg=DIM,
                 font=(FONT, 8)).pack(side="right", padx=14)

        self.entry.focus_set()
        self._paint_status()
        self._refresh_users_now()

    # ----------------------------------------------- user actions -> commands
    def run(self, line):
        """Queue a command line ('/chat Minh', 'hello', ...) for the worker thread."""
        self.commands.put(line)

    def _worker(self):
        while True:
            line = self.commands.get()
            try:
                if not self.app.handle_line(line):
                    self.console.events.put(("quit",))
            except Exception as e:            # never let the worker die
                self.console.println(f"[!] Internal error: {e}")

    def _on_enter(self):
        text = self.entry.get().strip()
        self.entry.delete(0, "end")
        if text:
            self.run(text)

    def _set_status(self, status):
        self.status_var.set(status)
        self._on_status()

    def _on_status(self, _event=None):
        self._paint_status()
        self.run(f"/status {self.status_var.get()}")

    def _paint_status(self):
        for st, b in self.status_btns.items():
            on = st == self.status_var.get()
            b.configure(bg=ROW_ACTIVE if on else PANEL2,
                        fg=(GOOD if st == "online" else WARN) if on else MUTED,
                        activebackground=BORDER, activeforeground=TEXT)

    def _on_send_file(self):
        path = filedialog.askopenfilename(title="Choose a file to send")
        if path:
            self.run(f'/send "{path}"')

    def _on_user_click(self, name):
        self.open_chat(name)

    def open_chat(self, name):
        self._clear_text()                  # the engine re-prints unread / recent lines
        self.notice.set("Ready")
        self.run(f"/chat {name}")

    # ------------------------------------------- engine events -> widgets
    def _pump(self):
        self.pump_once()
        if not self.closing:
            self.root.after(PUMP_MS, self._pump)

    def pump_once(self):
        try:
            while True:
                self._handle_event(self.console.events.get_nowait())
        except queue.Empty:
            pass

    def _handle_event(self, ev):
        kind = ev[0]
        if kind == "line":
            for line in ev[1].split("\n"):
                self._append(line)
        elif kind == "live":
            _, key, text, final = ev
            if key.startswith("unread:"):          # "[*] New message from X (n unread)"
                self.notice.set("\u2709  " + text.replace("[*] ", ""))
                self._refresh_users_now()
            else:
                self._transfer(key, text, final)
        elif kind == "offer":
            self.pending_offers.append(ev[1])
            self._ask_offers()
        elif kind == "quit":
            self.on_close()

    def _ask_offers(self):
        """Nothing is downloaded until the user says Yes. The dialog runs a nested Tk loop,
        so events keep being processed; offers arriving meanwhile wait in the list."""
        if self.asking:
            return
        self.asking = True
        try:
            while self.pending_offers and not self.closing:
                o = self.pending_offers.pop(0)
                self._append(f'[*] {o.sender} ({o.ip}) wants to send you "{o.fname}" '
                             f'({human_size(o.size)})')
                try:
                    self.root.lift()
                except Exception:
                    pass
                yes = self._confirm_offer(o)
                self.run(f"/accept {o.id}" if yes else f"/reject {o.id}")
        finally:
            self.asking = False

    def _confirm_offer(self, o):
        """Dark modal dialog. Returns True only if the user clicks Accept (default focus: Decline)."""
        dlg = tk.Toplevel(self.root)
        dlg.title("Incoming file")
        dlg.configure(bg=BG)
        dlg.transient(self.root)
        dlg.resizable(False, False)
        result = {"ok": False}

        def answer(ok):
            result["ok"] = ok
            dlg.destroy()

        strip = tk.Canvas(dlg, height=S(3), bg=BG, highlightthickness=0, bd=0)
        strip.pack(fill="x")
        strip.bind("<Configure>", lambda e: draw_gradient(
            strip, e.width, S(3), BAD if o.risky else ACCENT, WARN if o.risky else ACCENT2))
        box = tk.Frame(dlg, bg=BG, padx=26, pady=20)
        box.pack()
        tk.Label(box, text="Incoming file", bg=BG, fg=TEXT, font=(FONT, 16, "bold")).pack(anchor="w")
        tk.Label(box, text=f"{o.sender}  \u00b7  {o.ip}", bg=BG, fg=ACCENT2, font=(FONT, 10)).pack(
            anchor="w", pady=(2, 12))
        card = tk.Frame(box, bg=PANEL2, padx=14, pady=10)
        card.pack(fill="x")
        tk.Label(card, text=o.fname, bg=PANEL2, fg=TEXT, font=(FONT, 12, "bold"), wraplength=380,
                 justify="left").pack(anchor="w")
        tk.Label(card, text=human_size(o.size), bg=PANEL2, fg=MUTED, font=(FONT, 10)).pack(anchor="w")
        if o.risky:
            tk.Label(box, text="\u26a0  This type of file can run programs and may contain malware.\n"
                               "Accept only if you know and trust the sender.", bg=BG, fg=BAD,
                     font=(FONT, 10, "bold"), justify="left").pack(anchor="w", pady=(12, 0))
        tk.Label(box, text=f"If you accept it is saved in:\n{o.folder}", bg=BG, fg=MUTED,
                 font=(FONT, 9), justify="left", wraplength=400).pack(anchor="w", pady=(12, 16))
        row = tk.Frame(box, bg=BG)
        row.pack(fill="x")
        decline = flat_button(row, "Decline", lambda: answer(False), bold=True)
        decline.pack(side="right", padx=(10, 0))
        flat_button(row, "Accept", lambda: answer(True), primary=True).pack(side="right")
        dlg.protocol("WM_DELETE_WINDOW", lambda: answer(False))
        dlg.bind("<Escape>", lambda e: answer(False))
        dark_titlebar(dlg)
        fit_window(dlg, 470, 290)
        try:
            dlg.grab_set()
        except tk.TclError:
            pass
        decline.focus_set()
        self.root.wait_window(dlg)
        return result["ok"]

    # ------------------------------------------------------------ transcript
    @staticmethod
    def _classify(line, me):
        if line.startswith("[*]"):
            return "sys", None, line[3:].strip()
        if line.startswith("[!]"):
            return "err", None, "\u26a0  " + line[3:].strip()
        m = re.match(r"^\[([^\]]+)\] (.*)$", line)
        if m:
            return ("me" if m.group(1) == me else "peer"), m.group(1), m.group(2)
        return "note", None, line

    def _append(self, line):
        kind, sender, body = self._classify(line, self.app.name)
        self.log.append((line, kind))
        t = self.text
        t.configure(state="normal")
        if kind in ("me", "peer"):
            if sender != self._last_sender:                 # name + time once per run of messages
                who = "You" if kind == "me" else sender
                t.insert("end", f"{who}  \u00b7  {time.strftime('%H:%M')}\n", ("meta_" + kind,))
                self._last_sender = sender
            t.insert("end", f"  {body}  ", (kind,))          # spaces = bubble padding
            t.insert("end", "\n")                           # newline untagged: bubble ends at the text
        else:
            self._last_sender = None
            t.insert("end", body + "\n", (kind,))
        t.configure(state="disabled")
        t.see("end")

    def _clear_text(self):
        self._last_sender = None
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        self.text.configure(state="disabled")

    def _transfer(self, key, text, final):
        m = re.search(r"(\d+)%", text)
        pct = int(m.group(1)) if m else 0
        if key not in self.transfers:
            frame = tk.Frame(self.xfer_frame, bg=PANEL2, padx=12, pady=8)
            frame.pack(fill="x", pady=(6, 0))
            label = tk.Label(frame, bg=PANEL2, fg=TEXT, font=(FONT, 9), anchor="w")
            label.pack(fill="x")
            bar = Bar(frame)
            bar.canvas.pack(fill="x", pady=(5, 0))
            self.transfers[key] = (frame, label, bar)
        frame, label, bar = self.transfers[key]
        label.configure(text=text.replace("[*] ", ""))
        bar.set(pct)
        if final:
            self._append(text)
            self.root.after(3000, lambda k=key: self._drop_transfer(k))

    def _drop_transfer(self, key):
        item = self.transfers.pop(key, None)
        if item:
            item[0].destroy()

    # --------------------------------------------------------- user list
    def _refresh_loop(self):
        self._refresh_users_now()
        if not self.closing:
            self.root.after(USERS_MS, self._refresh_loop)

    def _refresh_users_now(self):
        app = self.app
        with app.state:                            # engine data is shared: take the lock
            peers = [(p.name, p.status, p.ip, p.port) for p in app._sorted_peers()]
            unread, current = dict(app.unread), app.current
        rows = [(n, st, unread.get(n, 0), n == current) for n, st, _, _ in peers]

        if rows != self.shown_rows or current != self.shown_current:
            for child in self.user_inner.winfo_children():
                child.destroy()
            if not rows:
                tk.Label(self.user_inner, bg=PANEL, fg=MUTED, font=(FONT, 10), justify="center",
                         text="Scanning the network...\nNobody else is online yet",
                         pady=40).pack(fill="x")
            for name, status, n_unread, active in rows:
                UserRow(self.user_inner, name, status, n_unread, active,
                        self._on_user_click).frame.pack(fill="x")
            self.shown_rows, self.shown_current = rows, current
            self.user_names = [r[0] for r in rows]
            self.count_label.configure(text=str(len(rows)))

            # chat header
            for w in self.head_avatar_box.winfo_children():
                w.destroy()
            info = next((p for p in peers if p[0] == current), None)
            self.head_avatar = Avatar(self.head_avatar_box, current, info[1] if info else None, BG)
            self.head_avatar.canvas.pack()
            self.partner_label.configure(text=current or "No chat selected")
            self.partner_sub.configure(
                text=(f"{info[1]}  \u00b7  {info[2]}:{info[3]}" if info else
                      ("connected" if current else "Pick someone from the list on the left")))
            state = "normal" if current else "disabled"
            for b in (self.file_btn, self.leave_btn):
                b.configure(state=state, bg=b.base_bg)
            total = sum(unread.values())
            self.root.title(f"LAN Chat - {app.name}" + (f"  ({total} unread)" if total else ""))

    # ------------------------------------------------------------ closing
    def on_close(self):
        if self.closing:
            return
        self.closing = True
        try:
            self.app.shutdown()
        finally:
            self.root.destroy()


# ----------------------------------------------------------------------------- start-up dialog
def ask_settings(root, name, port, bcast, peers="", error=""):
    """Dark start-up form inside the root window. Returns a dict, or None if closed."""
    root.configure(bg=BG)
    dark_titlebar(root)
    outer = tk.Frame(root, bg=BG)
    outer.pack(fill="both", expand=True)
    strip = tk.Canvas(outer, height=S(4), bg=BG, highlightthickness=0, bd=0)
    strip.pack(fill="x")
    strip.bind("<Configure>", lambda e: draw_gradient(strip, e.width, S(4)))
    card = tk.Frame(outer, bg=BG, padx=36, pady=10)
    card.pack(fill="both", expand=True)
    logo, _ = make_logo(card, BG, 72)
    logo.pack(pady=(14, 8))
    tk.Label(card, text="LAN CHAT", bg=BG, fg=TEXT, font=(FONT, 24, "bold")).pack()
    tk.Label(card, text="University of Science  \u00b7  VNU-HCM", bg=BG, fg=ACCENT2,
             font=(FONT, 10)).pack(pady=(0, 16))

    fields = {}
    for key, label, value in (("name", "Your name", name), ("port", "TCP port", str(port)),
                              ("bcast", "Broadcast address", bcast),
                              ("peers", "Other PC's IP (optional)", peers)):
        tk.Label(card, text=label.upper(), bg=BG, fg=MUTED, font=(FONT, 8, "bold"), anchor="w").pack(fill="x")
        fields[key] = tk.StringVar(value=value)
        styled_entry(card, textvariable=fields[key]).pack(fill="x", ipady=6, pady=(3, 10))
    tk.Label(card, bg=BG, fg=DIM, font=(FONT, 9), wraplength=360, justify="left",
             text="'auto' broadcasts on every network card. If two computers cannot see each other, "
                  "type the other computer's IP (from ipconfig).").pack(anchor="w")
    err = tk.StringVar(value=error)
    tk.Label(card, textvariable=err, bg=BG, fg=BAD, font=(FONT, 9, "bold"), wraplength=360,
             justify="left").pack(anchor="w", pady=(6, 0))
    result, done = {}, tk.BooleanVar(value=False)

    def start():
        nm = fields["name"].get().strip()
        if not NAME_RE.match(nm):
            err.set("Invalid name: use 1-32 letters/digits/._- (no spaces).")
            return
        try:
            pt = int(fields["port"].get())
            if not 1024 <= pt <= 65535:
                raise ValueError
        except ValueError:
            err.set("TCP port must be a number from 1024 to 65535.")
            return
        ips = [x for x in re.split(r"[,; ]+", fields["peers"].get()) if x]
        try:
            for ip in ips:
                ipaddress.IPv4Address(ip)
        except ValueError:
            err.set("Other PC's IP must look like 192.168.1.7 (several: separate with commas).")
            return
        result.update(name=nm, port=pt, bcast=fields["bcast"].get().strip() or "auto", peers=ips)
        done.set(True)

    flat_button(card, "START  \u27a4", start, primary=True).pack(fill="x", pady=(14, 8), ipady=4)
    fit_window(root, 440, 600)
    root.bind("<Return>", lambda e: start())
    root.protocol("WM_DELETE_WINDOW", lambda: done.set(True))
    root.wait_variable(done)
    root.unbind("<Return>")
    outer.destroy()
    return result or None


def main():
    ap = argparse.ArgumentParser(description="LAN Chat desktop app")
    ap.add_argument("--name", help="your user name (skips the start-up dialog)")
    ap.add_argument("--port", type=int, default=5000, help="TCP port (default 5000)")
    ap.add_argument("--udp-port", type=int, default=UDP_PORT)
    ap.add_argument("--bcast", default="auto", help="'auto' = every network card (default)")
    ap.add_argument("--peer", action="append", default=[], metavar="IP",
                    help="IP of another computer to contact directly (repeatable)")
    ap.add_argument("--downloads", default="downloads")
    ap.add_argument("--file-delay", type=float, default=0.0)
    ap.add_argument("--offer-timeout", type=float, default=60.0,
                    help="seconds you have to answer a file offer")
    args = ap.parse_args()

    if sys.platform == "win32":                  # sharp text on high-DPI screens
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass

    root = tk.Tk()
    set_scale(root)
    name, port, bcast = args.name or socket.gethostname().split(".")[0], args.port, args.bcast
    peers = list(args.peer)
    ask, error = args.name is None, ""
    while True:
        if ask:
            s = ask_settings(root, name, port, bcast, ", ".join(peers), error)
            if s is None:
                root.destroy()
                return
            name, port, bcast, peers = s["name"], s["port"], s["bcast"], s["peers"]
        elif not NAME_RE.match(name):
            sys.exit("Invalid --name: use 1-32 letters/digits/._-")
        console = QueueConsole()
        app = LanChat(name, port, args.udp_port, bcast, args.downloads, args.file_delay, console,
                      peers=peers, offer_timeout=args.offer_timeout)
        try:
            app.start()
            break
        except OSError as e:
            for s_ in (app.tcp, app.udp):        # release whatever was already bound
                try:
                    s_.close()
                except (OSError, AttributeError):
                    pass
            error = (f"Cannot start: {describe(e)}. Is TCP port {port} used by another "
                     f"window? Using the next port.")
            if not ask:
                messagebox.showerror("Cannot start", error)
                sys.exit(1)
            port += 1

    console.println(f"[*] Listening on TCP port {port}, presence on UDP {args.udp_port} -> "
                    f"{'every network card' if app.auto_bcast else bcast}"
                    + (f" + directly to {', '.join(peers)}" if peers else ""))
    console.println(f"[*] This computer: {', '.join(sorted(app.local_ips)) or 'unknown'}. "
                    f"Use 'Network info' if you cannot see another computer.")
    ChatWindow(root, app, console)
    root.mainloop()


if __name__ == "__main__":
    main()
