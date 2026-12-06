#!/usr/bin/env python3
"""
LAN Chat & File Sharing - desktop app (Tkinter)
===============================================
Same engine as lanchat.py (UDP discovery, TCP chat, file transfer): this file only
adds a window. Keep it in the SAME folder as lanchat.py.

    python lanchat_gui.py                   # asks for name / port in a small dialog
    python lanchat_gui.py --name Quan       # no dialog

Several instances on one PC: start it several times and give each a different
name and TCP port (5000, 5001, ...). Offline test: broadcast address 127.255.255.255.

How the GUI is connected to the engine
  * The engine thinks it talks to a "console": QueueConsole.println()/live() do not draw
    anything, they put events into a queue. The Tk main thread empties the queue every
    100 ms (Tk widgets must only be touched from the main thread).
  * Everything the user does becomes the same text commands as in the CLI (/chat Minh,
    /send file, /status away, plain text = message) and is executed by ONE worker thread,
    so messages keep their order and the window never freezes (e.g. while connecting).
  * The user list is rebuilt from app.peers (under app.state lock) every 500 ms.
"""
import argparse
import ipaddress
import queue
import re
import socket
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from lanchat import NAME_RE, STATUSES, UDP_PORT, Console, LanChat, describe, human_size

FONT = "Segoe UI" if sys.platform == "win32" else "Helvetica"
PUMP_MS = 100        # how often the event queue is emptied
USERS_MS = 500       # how often the user list is refreshed
GREEN, AMBER, GREY = "#26a269", "#c88800", "#777777"


class QueueConsole(Console):
    """A 'console' that only forwards what the engine wants to show to the GUI."""
    echo_input = False

    def __init__(self):
        self.events = queue.Queue()

    def println(self, text):
        self.events.put(("line", text))

    def live(self, key, text, final=False, minor=False):
        self.events.put(("live", key, text, final))


class ChatWindow:
    def __init__(self, root, app, console):
        self.root, self.app, self.console = root, app, console
        self.shown_rows = None        # what the listbox currently displays
        self.shown_current = object()
        self.user_names = []          # user names in listbox order
        self.transfers = {}           # key -> (frame, label, progressbar)
        self.closing = False
        self.pending_offers = []      # incoming files waiting for a Yes/No answer
        self.asking = False

        self.notice = tk.StringVar(value="")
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
        bold = (FONT, 10, "bold")
        r.title(f"LAN Chat - {app.name}")
        r.geometry("900x600")
        r.minsize(680, 420)
        r.columnconfigure(1, weight=1)
        r.rowconfigure(1, weight=1)

        top = ttk.Frame(r, padding=(10, 8))
        top.grid(row=0, column=0, columnspan=2, sticky="ew")
        ttk.Label(top, text=app.name, font=(FONT, 12, "bold")).pack(side="left")
        ttk.Label(top, text=f"   TCP {app.tcp_port}  |  UDP {app.udp_port}",
                  foreground=GREY).pack(side="left")
        self.status_box = ttk.Combobox(top, values=list(STATUSES), state="readonly",
                                       width=8, textvariable=self.status_var)
        self.status_box.pack(side="right")
        self.status_box.bind("<<ComboboxSelected>>", self._on_status)
        ttk.Label(top, text="Status:").pack(side="right", padx=(0, 6))
        ttk.Button(top, text="Network info", command=lambda: self.run("/net")).pack(
            side="right", padx=(0, 14))

        left = ttk.Frame(r, padding=(10, 0, 5, 5))
        left.grid(row=1, column=0, sticky="ns")
        ttk.Label(left, text="Online users", font=bold).pack(anchor="w")
        self.users = tk.Listbox(left, width=26, exportselection=False, activestyle="none",
                                font=(FONT, 10), highlightthickness=1)
        self.users.pack(fill="both", expand=True, pady=4)
        self.users.bind("<Double-Button-1>", self._on_user_dblclick)
        ttk.Label(left, text="Double-click a user to chat", foreground=GREY).pack(anchor="w")

        right = ttk.Frame(r, padding=(5, 0, 10, 5))
        right.grid(row=1, column=1, sticky="nsew")
        right.columnconfigure(0, weight=1)
        right.rowconfigure(1, weight=1)

        head = ttk.Frame(right)
        head.grid(row=0, column=0, sticky="ew")
        self.partner_label = ttk.Label(head, text="", font=bold)
        self.partner_label.pack(side="left")
        self.leave_btn = ttk.Button(head, text="Leave chat", command=lambda: self.run("/leave"))
        self.leave_btn.pack(side="right")
        self.file_btn = ttk.Button(head, text="Send file...", command=self._on_send_file)
        self.file_btn.pack(side="right", padx=6)

        box = ttk.Frame(right)
        box.grid(row=1, column=0, sticky="nsew", pady=4)
        box.columnconfigure(0, weight=1)
        box.rowconfigure(0, weight=1)
        self.text = tk.Text(box, wrap="word", state="disabled", padx=8, pady=6,
                            font=(FONT, 10), highlightthickness=1)
        scroll = ttk.Scrollbar(box, command=self.text.yview)
        self.text.configure(yscrollcommand=scroll.set)
        self.text.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        self.text.tag_configure("me", foreground="#1a5fb4")
        self.text.tag_configure("peer", foreground="#1c1c1c")
        self.text.tag_configure("sys", foreground=GREY)
        self.text.tag_configure("err", foreground="#c01c28")

        self.xfer_frame = ttk.Frame(right)           # one progress bar per file transfer
        self.xfer_frame.grid(row=2, column=0, sticky="ew")

        inp = ttk.Frame(right)
        inp.grid(row=3, column=0, sticky="ew", pady=(4, 0))
        inp.columnconfigure(0, weight=1)
        self.entry = ttk.Entry(inp, font=(FONT, 10))
        self.entry.grid(row=0, column=0, sticky="ew", ipady=4)
        self.entry.bind("<Return>", lambda e: self._on_enter())
        ttk.Button(inp, text="Send", command=self._on_enter).grid(row=0, column=1, padx=(6, 0))
        self.entry.focus_set()

        ttk.Label(r, textvariable=self.notice, anchor="w", padding=(10, 2),
                  foreground="#444444").grid(row=2, column=0, columnspan=2, sticky="ew")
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

    def _on_status(self, _event=None):
        self.run(f"/status {self.status_var.get()}")

    def _on_send_file(self):
        path = filedialog.askopenfilename(title="Choose a file to send")
        if path:
            self.run(f'/send "{path}"')

    def _on_user_dblclick(self, event):
        i = self.users.nearest(event.y)
        box = self.users.bbox(i)
        if box and box[1] <= event.y <= box[1] + box[3] and 0 <= i < len(self.user_names):
            self.open_chat(self.user_names[i])

    def open_chat(self, name):
        self._clear_text()                  # the engine re-prints unread / recent lines
        self.notice.set("")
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
                self.notice.set(text.replace("[*] ", ""))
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
                text = (f"{o.sender} ({o.ip}) wants to send you a file:\n\n"
                        f"    {o.fname}\n    Size: {human_size(o.size)}\n\n")
                if o.risky:
                    text += ("WARNING: this type of file can run programs and may contain "
                             "malware. Accept only if you know and trust the sender.\n\n")
                text += f"If you accept, it is saved in:\n{o.folder}"
                try:
                    self.root.lift()
                except Exception:
                    pass
                yes = messagebox.askyesno("Incoming file - accept?", text, default="no",
                                          icon="warning" if o.risky else "question")
                self.run(f"/accept {o.id}" if yes else f"/reject {o.id}")
        finally:
            self.asking = False

    def _append(self, line):
        if line.startswith(f"[{self.app.name}] "):
            tag = "me"
        elif line.startswith("[!]"):
            tag = "err"
        elif line.startswith("[*]"):
            tag = "sys"
        elif line.startswith("["):
            tag = "peer"
        else:
            tag = "sys"                            # list rows, continuation lines
        self.text.configure(state="normal")
        self.text.insert("end", line + "\n", tag)
        self.text.configure(state="disabled")
        self.text.see("end")

    def _clear_text(self):
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        self.text.configure(state="disabled")

    def _transfer(self, key, text, final):
        m = re.search(r"(\d+)%", text)
        pct = int(m.group(1)) if m else 0
        if key not in self.transfers:
            frame = ttk.Frame(self.xfer_frame)
            frame.pack(fill="x", pady=1)
            bar = ttk.Progressbar(frame, maximum=100, length=180)
            bar.pack(side="right")
            label = ttk.Label(frame, anchor="w")
            label.pack(side="left", fill="x", expand=True)
            self.transfers[key] = (frame, label, bar)
        frame, label, bar = self.transfers[key]
        label.configure(text=text.replace("[*] ", ""))
        bar["value"] = pct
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
            peers = [(p.name, p.status) for p in app._sorted_peers()]
            unread, current = dict(app.unread), app.current
        rows, names = [], []
        for name, status in peers:
            label = f"\u25cf  {name}" + ("  (away)" if status == "away" else "")
            if unread.get(name):
                label += f"   [{unread[name]} new]"
            rows.append((label, GREEN if status == "online" else AMBER))
            names.append(name)

        if rows != self.shown_rows or current != self.shown_current:
            self.users.delete(0, "end")
            for i, (label, color) in enumerate(rows):
                self.users.insert("end", label)
                self.users.itemconfigure(i, foreground=color)
            if current in names:
                self.users.selection_set(names.index(current))
            self.shown_rows, self.shown_current, self.user_names = rows, current, names

            self.partner_label.configure(
                text=f"Chatting with {current}" if current else "No chat selected")
            state = "!disabled" if current else "disabled"
            self.file_btn.state([state])
            self.leave_btn.state([state])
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


# ---------------------------------------------------------------------------
# Start-up dialog and main()
# ---------------------------------------------------------------------------
def ask_settings(root, name, port, bcast, peers=""):
    """Small form shown inside the root window. Returns a dict, or None if closed."""
    root.geometry("400x350")
    frm = ttk.Frame(root, padding=22)
    frm.pack(fill="both", expand=True)
    frm.columnconfigure(1, weight=1)
    ttk.Label(frm, text="LAN Chat", font=(FONT, 18, "bold")).grid(
        row=0, column=0, columnspan=2, pady=(0, 14), sticky="w")
    fields = {}
    for i, (key, label, value) in enumerate((("name", "Your name", name),
                                              ("port", "TCP port", str(port)),
                                              ("bcast", "Broadcast address", bcast),
                                              ("peers", "Other PC's IP (optional)", peers)),
                                             start=1):
        ttk.Label(frm, text=label).grid(row=i, column=0, sticky="w", pady=4)
        fields[key] = tk.StringVar(value=value)
        ttk.Entry(frm, textvariable=fields[key]).grid(row=i, column=1, sticky="ew", padx=(10, 0))
    ttk.Label(frm, foreground=GREY, wraplength=350, justify="left",
              text="Broadcast 'auto' uses every network card. If two computers cannot see "
                   "each other, type the other computer's IP (from ipconfig). Same PC, "
                   "several windows: different name and port each.").grid(
        row=5, column=0, columnspan=2, pady=10, sticky="w")
    result, done = {}, tk.BooleanVar(value=False)

    def start():
        nm = fields["name"].get().strip()
        if not NAME_RE.match(nm):
            messagebox.showerror("Invalid name", "Use 1-32 letters/digits/._- (no spaces).")
            return
        try:
            pt = int(fields["port"].get())
            if not 1024 <= pt <= 65535:
                raise ValueError
        except ValueError:
            messagebox.showerror("Invalid port", "TCP port must be a number from 1024 to 65535.")
            return
        ips = [x for x in re.split(r"[,; ]+", fields["peers"].get()) if x]
        try:
            for ip in ips:
                ipaddress.IPv4Address(ip)
        except ValueError:
            messagebox.showerror("Invalid IP", "Other PC's IP must look like 192.168.1.7 "
                                               "(several: separate with commas).")
            return
        result.update(name=nm, port=pt, bcast=fields["bcast"].get().strip() or "auto", peers=ips)
        done.set(True)

    ttk.Button(frm, text="Start", command=start).grid(row=6, column=0, columnspan=2, sticky="ew")
    root.bind("<Return>", lambda e: start())
    root.protocol("WM_DELETE_WINDOW", lambda: done.set(True))
    root.wait_variable(done)
    root.unbind("<Return>")
    frm.destroy()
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
    args = ap.parse_args()

    if sys.platform == "win32":                  # sharp text on high-DPI screens
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass

    root = tk.Tk()
    name, port, bcast = args.name or socket.gethostname().split(".")[0], args.port, args.bcast
    peers = list(args.peer)
    ask = args.name is None
    while True:
        if ask:
            s = ask_settings(root, name, port, bcast, ", ".join(peers))
            if s is None:
                root.destroy()
                return
            name, port, bcast, peers = s["name"], s["port"], s["bcast"], s["peers"]
        elif not NAME_RE.match(name):
            sys.exit("Invalid --name: use 1-32 letters/digits/._-")
        console = QueueConsole()
        app = LanChat(name, port, args.udp_port, bcast, args.downloads, args.file_delay, console, peers=peers)
        try:
            app.start()
            break
        except OSError as e:
            for s_ in (app.tcp, app.udp):        # release whatever was already bound
                try:
                    s_.close()
                except (OSError, AttributeError):
                    pass
            messagebox.showerror("Cannot start",
                                 f"{describe(e)}\n\nIs TCP port {port} already used by another "
                                 f"window? Try another port.")
            if not ask:
                sys.exit(1)
            port += 1

    console.println(f"[*] Listening on TCP port {port}, presence on UDP {args.udp_port} -> "
                    f"{'every network card' if app.auto_bcast else bcast}"
                    + (f" + directly to {', '.join(peers)}" if peers else ""))
    console.println(f"[*] This computer: {', '.join(sorted(app.local_ips)) or 'unknown'}. "
                    f"Press 'Network info' if you cannot see another computer.")
    console.println("[*] Double-click a user on the left to chat. Text commands such as "
                    "/help also work in the input box.")
    ChatWindow(root, app, console)
    root.mainloop()


if __name__ == "__main__":
    main()
