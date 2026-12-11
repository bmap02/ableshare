"""The AbleShare window: host or join a session without a terminal.

tkinter (part of Python, no extra dependency). The companion runs on its own thread with its own asyncio loop; the two
sides talk through a queue (companion -> window) and loop.call_soon_threadsafe (window -> companion).
"""

import argparse
import asyncio
import logging
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox

from . import VERSION, config, install, net, update
from .activity import describe_ops
from .live_link import app_dir, log_file

log = logging.getLogger("ableshare")

# Midnight
BG, PANEL, FIELD, LINE = "#0b0f1a", "#121829", "#1a2237", "#262f4a"
TEXT, DIM, ACCENT, ACCENT_HI, GOOD, BAD = "#e7eaf3", "#8a93ab", "#6d5dfc", "#8577ff", "#3ecf8e", "#ff6b6b"
MAX_FEED_LINES = 2000
SLOW_MS = 80  # a ping above this shows its dot orange
UNREAD = "#b9b0ff"  # the new-message dot on the Chat tab: a brighter lavender than the tab's text
# names in chat: soft colours that read on the midnight panel, one per person in the order they first speak
CHAT_COLORS = ("#8577ff", "#4fc3f7", "#f78fb3", "#ffd166", "#5eead4", "#c4a7ff", "#ff9f68", "#9be15d")
GONE = "#ffa94d"  # someone left or a connection dropped
# Windows 11's own UI fonts, falling back to Windows 10's (picked once Tk is running)
FONTS = {"text": ("Segoe UI Variable Text", "Segoe UI"),
         "semi": ("Segoe UI Variable Text Semibold", "Segoe UI Semibold"),
         "display": ("Segoe UI Variable Display Semib", "Segoe UI Semibold"),
         "mono": ("Cascadia Mono", "Consolas"),
         "mono_semi": ("Cascadia Mono SemiBold", "Consolas")}


def read_line(line):
    """An activity line -> ("set", name) for the open set, ("people", roster) for who is in the session, or
    (None, None). Only a message that starts with the marker counts, so a track named "in session: 2" doesn't."""
    message = line.split("  ", 1)[-1]  # after "HH:MM:SS  "
    if message.startswith("Live set: "):
        return "set", message[len("Live set: "):]
    for marker in ("in session: ", "joined. In session: "):
        if message.startswith(marker):
            return "people", message[len(marker):]
    return None, None


def parse_roster(roster, me):
    """"bmap (kngm), Tester (u4qh)" (host first) -> [("bmap", ["host", "you"], "kngm"), ("Tester", [], "u4qh")]
    when me is "kngm"."""
    people = []
    for i, entry in enumerate(p for p in roster.split(", ") if p):
        name, _, peer = entry.rpartition(" (")
        peer = peer.rstrip(")")
        people.append((name or entry, [t for t, on in (("host", i == 0), ("you", peer == me)) if on], peer))
    return people


def ping_text(ping):
    """{"ms": 38, "relayed": False} -> ("38 ms", good?); no ping yet -> ("", True)."""
    ms = ping.get("ms") if isinstance(ping, dict) else None
    relayed = isinstance(ping, dict) and ping.get("relayed") is True
    if not isinstance(ms, (int, float)) or isinstance(ms, bool):
        return ("relayed" if relayed else ""), not relayed
    return "%d ms%s" % (ms, " · relayed" if relayed else ""), ms < SLOW_MS and not relayed


class ToQueue(logging.Handler):
    def __init__(self, q):
        logging.Handler.__init__(self)
        self.q = q

    def emit(self, record):
        if record.name != "ableshare.ops":  # each edit's full JSON goes to companion.log only; the feed summarises it
            self.q.put(("log", self.format(record)))


class App(object):

    def __init__(self, run):
        self.run_companion = run  # __main__.run(args, approve=..., on_invite=...)
        self.q = queue.Queue()
        self.loop = self.task = self.thread = None
        self.mode = "host"
        self.release = None  # the newer release found on GitHub

        self.root = tk.Tk()
        self.root.title("AbleShare")
        installed = set(tkfont.families(self.root))
        self.font = {role: next((f for f in names if f in installed), names[-1]) for role, names in FONTS.items()}
        self.root.configure(bg=PANEL)
        self.root.resizable(False, False)  # no fixed size: Tk fits the window to whichever screen is showing
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self._dark_title_bar()
        icon = os.path.join(install.ROOT, "assets", "icon.png")
        if os.path.isfile(icon):
            self.icon = tk.PhotoImage(file=icon)  # kept, or Tk drops it
            self.root.iconphoto(True, self.icon)

        handler = ToQueue(self.q)
        handler.setFormatter(logging.Formatter("%(asctime)s  %(message)s", "%H:%M:%S"))
        logging.basicConfig(level=logging.INFO, format="%(asctime)s AbleShare: %(message)s", handlers=[
            handler, log_file()])

        self.start_view = self._start_view()
        self.session_view = self._session_view()
        self.start_view.pack(fill="both", expand=True)
        self._pick("host")
        for message in install.install():
            log.info("%s", message.replace("\n", " "))
        if getattr(sys, "frozen", False):  # only the exe can replace itself
            update.remove_old()
            threading.Thread(target=lambda: self.q.put(("update", update.latest())), daemon=True).start()
        self.root.after(100, self._poll)

    def _dark_title_bar(self):
        """Colour Windows' title bar like the window (Windows 11; Windows 10 gets its plain dark title bar)."""
        if os.name != "nt":
            return
        import ctypes
        try:
            self.root.update_idletasks()
            hwnd = ctypes.windll.user32.GetParent(self.root.winfo_id())
            colorref = lambda h: ctypes.c_int(int(h[5:7] + h[3:5] + h[1:3], 16))  # "#rrggbb" -> 0x00bbggrr
            for attribute, value in ((20, ctypes.c_int(1)), (35, colorref(PANEL)), (34, colorref(PANEL)),
                                     (36, colorref(TEXT))):  # dark mode, caption, border, caption text
                ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attribute, ctypes.byref(value), ctypes.sizeof(value))
        except Exception:
            pass  # an older Windows keeps its normal title bar

    # ------------------------------------------------------------------ widgets

    def _label(self, parent, text, size=10, color=TEXT, bold=False, **kw):
        return tk.Label(parent, text=text, bg=parent["bg"], fg=color, font=(self.font["semi" if bold else "text"], size), **kw)

    def _entry(self, parent):
        return tk.Entry(parent, bg=FIELD, fg=TEXT, insertbackground=TEXT, relief="flat", font=(self.font["text"], 11),
                        highlightthickness=1, highlightbackground=LINE, highlightcolor=ACCENT)

    def _button(self, parent, text, command, primary=True, small=False):
        rest, hover, pressed = (ACCENT, "#9083ff", "#5a48f0") if primary else (FIELD, "#2e3858", "#3a4466")
        b = tk.Button(parent, text=text, command=command, bg=rest, fg=TEXT, activebackground=pressed,
                      activeforeground=TEXT, relief="flat", bd=0, font=(self.font["semi"], 10 if small else 11), cursor="hand2",
                      padx=10 if small else 18, pady=3 if small else 9)
        b.bind("<Enter>", lambda e: b.configure(bg=hover))
        b.bind("<Leave>", lambda e: b.configure(bg=rest))
        return b

    def _start_view(self):
        view = card = tk.Frame(self.root, bg=PANEL, padx=32, pady=26)  # the window is just the card
        tk.Frame(card, bg=PANEL, width=300, height=0).pack()  # sets the card's width

        title = tk.Frame(card, bg=PANEL)
        title.pack()
        title_icon = os.path.join(install.ROOT, "assets", "icon-title.png")  # drawn at this size on the card colour
        if os.path.isfile(title_icon):
            self.title_icon = tk.PhotoImage(file=title_icon)  # kept, or Tk drops it
            tk.Label(title, image=self.title_icon, bg=PANEL, bd=0).pack(side="left", padx=(0, 10))
        tk.Label(title, text="AbleShare", bg=PANEL, fg=TEXT, font=(self.font["display"], 24)).pack(side="left")
        self._label(card, "Edit one Ableton Live set together", 10, DIM).pack(pady=(2, 18))

        # a newer release on GitHub: shown when the check finds one (see _show_update)
        self.update_panel = tk.Frame(card, bg=PANEL, padx=12, pady=10, highlightthickness=1, highlightbackground=ACCENT)
        self._label(self.update_panel, "Update available", 10, ACCENT_HI, bold=True).pack(anchor="w")
        self.update_text = self._label(self.update_panel, "", 9, DIM, wraplength=270, justify="left")
        self.update_text.pack(anchor="w", pady=(2, 8))
        row = tk.Frame(self.update_panel, bg=PANEL)
        row.pack(fill="x")
        self.update_yes = self._button(row, "Update", self.do_update, small=True)
        self.update_yes.pack(side="left")
        self.update_no = self._button(row, "Not now", self.skip_update, primary=False, small=True)
        self.update_no.pack(side="left", padx=(6, 0))
        self.version_warning = self._label(card, "", 9, GONE, wraplength=300, justify="left")

        tabs = self.tabs_anchor = tk.Frame(card, bg=FIELD, padx=3, pady=3)
        tabs.pack(fill="x", pady=(0, 16))
        self.tab = {}
        for mode, text in (("host", "Host a session"), ("join", "Join a session")):
            t = tk.Label(tabs, text=text, font=(self.font["semi"], 10), pady=7, cursor="hand2")
            t.pack(side="left", fill="x", expand=True)
            t.bind("<Button-1>", lambda e, m=mode: self._pick(m))
            t.bind("<Enter>", lambda e, m=mode: self._hover_tab(m, True))
            t.bind("<Leave>", lambda e, m=mode: self._hover_tab(m, False))
            self.tab[mode] = t

        self._label(card, "Your name", 9, DIM, bold=True).pack(anchor="w")
        self.name = self._entry(card)
        self.name.pack(fill="x", ipady=7, pady=(4, 14))
        self.name.insert(0, config.load_config()["name"])

        self.invite_box = tk.Frame(card, bg=PANEL)
        self._label(self.invite_box, "Invite code", 9, DIM, bold=True).pack(anchor="w")
        self.invite = self._entry(self.invite_box)
        self.invite.pack(fill="x", ipady=7, pady=(4, 14))
        self.invite.bind("<Return>", lambda e: self.start())

        self.go = self._button(card, "Start hosting", self.start)
        self.go.pack(fill="x", pady=(6, 0))
        self.error = self._label(card, "", 9, BAD, wraplength=300, justify="left")
        self.error.pack(anchor="w", pady=(8, 0))
        self.hint = self._label(card, "Open your set in Live first, with AbleShare picked as a Control Surface.", 9, DIM,
                                wraplength=300, justify="left")
        self.hint.pack(anchor="w")

        footer = tk.Frame(card, bg=PANEL)
        footer.pack(fill="x", pady=(14, 0))
        self._label(footer, "v" + VERSION, 8, DIM).pack(side="left")
        remove = self._label(footer, "Uninstall", 8, DIM, cursor="hand2")
        remove.pack(side="right")
        remove.bind("<Button-1>", lambda e: self.uninstall())
        remove.bind("<Enter>", lambda e: remove.configure(fg=TEXT))
        remove.bind("<Leave>", lambda e: remove.configure(fg=DIM))
        return view

    def _session_view(self):
        view = tk.Frame(self.root, bg=BG, padx=16, pady=14)
        top = tk.Frame(view, bg=BG)
        top.pack(fill="x")
        self.dot = tk.Canvas(top, width=12, height=12, bg=BG, highlightthickness=0)
        self.dot.pack(side="left", padx=(0, 8))
        self.status = self._label(top, "", 12, bold=True)
        self.status.pack(side="left")
        self._button(top, "Leave", self.stop, primary=False, small=True).pack(side="right")

        self.invite_panel = tk.Frame(view, bg=PANEL, padx=12, pady=10, highlightthickness=1, highlightbackground=LINE)
        self._label(self.invite_panel, "Send this invite to your friends", 9, DIM, bold=True).pack(anchor="w")
        row = tk.Frame(self.invite_panel, bg=PANEL)
        row.pack(fill="x", pady=(6, 0))
        self.invite_text = tk.Entry(row, bg=FIELD, fg=TEXT, readonlybackground=FIELD, relief="flat", font=(self.font["mono"], 9),
                                    highlightthickness=0, width=34)
        self.invite_text.pack(side="left", fill="both", expand=True, ipady=7, padx=(0, 6))  # as tall as Copy
        self.copy = self._button(row, "Copy", self.copy_invite, small=True)
        self.copy.pack(side="right", fill="y")

        # the current session: the open set and who is in it (filled from the companion's log lines)
        self.session_box = tk.Frame(view, bg=PANEL, padx=12, pady=8, highlightthickness=1, highlightbackground=LINE)
        self.session_box.pack(fill="x", pady=(12, 0))
        self._label(self.session_box, "Current session", 9, DIM, bold=True).pack(anchor="w")
        self.set_label = self._label(self.session_box, "", 10)
        self.people_box = tk.Frame(self.session_box, bg=PANEL)
        self.people_box.pack(fill="x", pady=(4, 0))
        self.me = config.peer_id()

        # someone asking to join: shown here, one request at a time, instead of a separate popup window
        self.asks = []  # [(info, future)] waiting for an answer, oldest first
        self.feed_key, self.feed_count = None, 0  # the last edit line, so repeats update it (see _feed)
        self.ask_panel = tk.Frame(view, bg=PANEL, padx=10, pady=6, highlightthickness=1, highlightbackground=ACCENT)
        self._button(self.ask_panel, "Decline", lambda: self._answer(False), primary=False, small=True).pack(side="right")
        self._button(self.ask_panel, "Accept", lambda: self._answer(True), small=True).pack(side="right", padx=(0, 6))
        self.ask_name = self._label(self.ask_panel, "", 10, ACCENT_HI, bold=True)  # who is asking, highlighted
        self.ask_name.pack(side="left")
        self._label(self.ask_panel, " wants to join", 10).pack(side="left")
        self.ask_more = self._label(self.ask_panel, "", 9, DIM)
        self.ask_more.pack(side="left", padx=(6, 0))

        # sending the set: a prompt (download it? where? save it?) or what's happening, with a progress bar
        self.prompts = []       # [(kind, info, future)] waiting for an answer, oldest first
        self.set_status = None  # what's happening while there's no prompt, e.g. "Downloading..."
        self.set_progress = None  # (done bytes, total bytes)
        self.set_panel = tk.Frame(view, bg=PANEL, padx=12, pady=10, highlightthickness=1, highlightbackground=ACCENT)

        # Activity | Chat: one shows at a time; a dot on Chat means messages arrived while Activity was shown
        self.activity_label = tk.Frame(view, bg=BG)
        self.activity_label.pack(fill="x", pady=(12, 6))
        tabs = tk.Frame(self.activity_label, bg=FIELD, padx=2, pady=2)  # like the Host/Join switch, slimmer
        tabs.pack(side="left")
        self.view_tab, self.view_tabs = "activity", {}
        for kind, text in (("activity", "Activity"), ("chat", "Chat")):
            t = tk.Label(tabs, text=text, font=(self.font["semi"], 8), width=8, pady=1, cursor="hand2")  # same size
            t.pack(side="left")
            t.bind("<Button-1>", lambda e, k=kind: self._show_tab(k))
            t.bind("<Enter>", lambda e, k=kind: k != self.view_tab and self._tab_bg(k, "#2e3858"))
            t.bind("<Leave>", lambda e, k=kind: k != self.view_tab and self._tab_bg(k, FIELD))
            self.view_tabs[kind] = t
        # new messages: a small dot in the Chat tab's corner, so the word stays centred
        self.badge = tk.Canvas(tabs, width=5, height=5, bg=FIELD, highlightthickness=0, cursor="hand2")
        self.badge.create_oval(0, 0, 4, 4, fill=UNREAD, outline=UNREAD)
        self.badge.bind("<Button-1>", lambda e: self._show_tab("chat"))
        self.unread = 0
        self.pane = tk.Frame(view, bg=BG)
        self.pane.pack(fill="both", expand=True)
        self.log = tk.Text(self.pane, bg=PANEL, fg=DIM, relief="flat", font=(self.font["mono"], 9), wrap="word", padx=10,
                           pady=8, highlightthickness=1, highlightbackground=LINE, state="disabled", width=52, height=14)
        self.log.pack(fill="both", expand=True)
        self.chat_box = tk.Frame(self.pane, bg=BG)
        self.chat_log = tk.Text(self.chat_box, bg=PANEL, fg=TEXT, relief="flat", font=(self.font["text"], 10),
                                wrap="word", padx=10, pady=8, highlightthickness=1, highlightbackground=LINE,
                                state="disabled", width=52, height=12)
        self.chat_log.pack(fill="both", expand=True)
        self.chat_colors = {}  # name -> its tag in chat_log
        self.chat_log.tag_configure("time", foreground=DIM, font=(self.font["mono"], 8))
        row = tk.Frame(self.chat_box, bg=BG)
        row.pack(fill="x", pady=(8, 0))
        self.chat_entry = self._entry(row)
        self.chat_entry.pack(side="left", fill="x", expand=True, ipady=6, padx=(0, 6))
        self.chat_entry.bind("<Return>", lambda e: self.send_chat())
        self._button(row, "Send", self.send_chat, small=True).pack(side="right", fill="y")
        self.chat_send = None  # the session's chat(text), once connected
        self.pings, self.roster = {}, ""  # {peer: {"ms", "relayed"}} from the host; the last list of people
        self._show_tab("activity")
        self.log.tag_configure("warn", foreground=BAD)
        self.log.tag_configure("good", foreground=GOOD)
        self.log.tag_configure("gone", foreground=GONE)
        self.log.tag_configure("highlight", foreground=ACCENT_HI, font=(self.font["mono_semi"], 9))
        return view

    # ------------------------------------------------------------------ start view

    def _hover_tab(self, mode, inside):
        if mode != self.mode:  # the chosen tab stays as it is
            self.tab[mode].configure(bg="#2e3858" if inside else FIELD, fg=TEXT if inside else DIM)

    def _pick(self, mode):
        self.mode = mode
        for m, t in self.tab.items():
            t.configure(bg=ACCENT if m == mode else FIELD, fg=TEXT if m == mode else DIM)
        if mode == "join":
            self.invite_box.pack(fill="x", before=self.go)
            self.go.configure(text="Connect to host")
        else:
            self.invite_box.pack_forget()
            self.go.configure(text="Start hosting")
        self.error.configure(text="")

    def start(self):
        name, ticket = self.name.get().strip(), self.invite.get().strip()
        if not name or len(name) > 40 or net.looks_like_ticket(name):
            return self.error.configure(text="Enter a name of up to 40 characters.")
        if self.mode == "join" and not net.looks_like_ticket(ticket):
            return self.error.configure(text="That isn't an invite code. Paste the long code that starts with \"endpoint\".")
        if name != config.load_config()["name"]:
            config.save_name(name)
        self.start_view.pack_forget()
        self.session_view.pack(fill="both", expand=True)
        self.invite_panel.pack_forget()
        self._set_status("Starting...", DIM)
        args = argparse.Namespace(mode=self.mode, ticket=ticket or None, name=name, relay=None)
        self.thread = threading.Thread(target=self._companion, args=(args,), daemon=True)
        self.thread.start()

    # ------------------------------------------------------------------ companion thread

    def _companion(self, args):
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        self.task = self.loop.create_task(self.run_companion(args, approve=self._approve, on_invite=self._invite,
                                                             on_ops=lambda ops: self.q.put(("ops", ops)), ui=self))
        try:
            self.loop.run_until_complete(self.task)
        except asyncio.CancelledError:
            pass
        except ValueError as e:
            log.error("%s", e)
        except Exception:
            log.exception("AbleShare stopped because of an error")
        finally:
            self.q.put(("stopped", None))

    def ask(self, kind, info):
        """A set prompt (called on the companion's loop): a future the window answers, or the companion settles."""
        future = self.loop.create_future()
        self.q.put(("prompt", (kind, info, future)))
        return future

    def notify(self, kind, info):
        self.q.put((kind, info))  # set, progress, chat, chat_ready, pings: handled by _poll

    async def _approve(self, info):
        future = self.loop.create_future()
        self.q.put(("ask", (info, future)))
        return await future

    def _invite(self, invite):
        self.q.put(("invite", invite))

    # ------------------------------------------------------------------ window side

    def _poll(self):
        try:
            while True:
                kind, data = self.q.get_nowait()
                if kind == "log":
                    self._log(data)
                elif kind == "invite":
                    self.invite_text.configure(state="normal")
                    self.invite_text.delete(0, "end")
                    self.invite_text.insert(0, data)
                    self.invite_text.configure(state="readonly")
                    self.invite_panel.pack(fill="x", pady=(16, 0), after=self.status.master)
                    self._set_status("Hosting", GOOD)
                elif kind == "ask":
                    self.asks.append(data)
                    self._show_ask()  # shows it, or updates the "more waiting" count
                elif kind == "ops":
                    for key, text in describe_ops(data):
                        self._feed(key, text)
                elif kind == "update" and data:
                    self.release = data
                    self.update_text.configure(text="AbleShare %s is out. You have %s." % (data["version"], VERSION))
                    self.update_panel.pack(fill="x", pady=(0, 16), before=self.tabs_anchor)
                elif kind == "updated":
                    if data is None:  # the new version is starting
                        return self.quit()
                    self.update_text.configure(text="The update didn't work: %s" % data, fg=BAD)
                    self.update_yes.configure(text="Try again", state="normal")
                    self.update_no.configure(state="normal")
                elif kind == "chat":
                    self._chat(*data)
                elif kind == "chat_ready":
                    self.chat_send = data
                elif kind == "pings":
                    self.pings = data
                    self._show_people(self.roster)
                elif kind == "prompt":
                    self.prompts.append(data)
                    self._show_set()
                elif kind in ("set", "progress"):
                    if kind == "set":
                        self.set_status, self.set_progress = data, None
                    else:
                        self.set_progress = data
                    self._show_set()
                elif kind == "stopped":
                    self._set_status("Stopped", BAD)
                    self.task = None
        except queue.Empty:
            pass
        if self.prompts and self.prompts[0][2].done():  # settled by the companion, e.g. the host saved
            self._show_set()
        if self.asks and self.asks[0][1].done():  # timed out or the session stopped: don't leave it on screen
            self._show_ask()
        self.root.after(100, self._poll)

    def _show_ask(self):
        """Show the oldest join request, or hide the panel when none are left."""
        while self.asks and self.asks[0][1].done():  # e.g. they gave up waiting
            self.asks.pop(0)
        if not self.asks:
            self.ask_panel.pack_forget()
            return
        info = self.asks[0][0]
        self.ask_name.configure(text=str(info["name"])[:40])
        self.ask_more.configure(text="+%d waiting" % (len(self.asks) - 1) if len(self.asks) > 1 else "")
        self.ask_panel.pack(fill="x", pady=(12, 0), before=self.activity_label)
        self.root.deiconify()
        self.root.lift()
        self.root.bell()

    def _answer(self, yes):
        if self.asks:
            future = self.asks.pop(0)[1]
            self.loop.call_soon_threadsafe(lambda f=future: f.done() or f.set_result(yes))
        self._show_ask()

    def _show_set(self):
        """The oldest set prompt, else what's happening with the set, else nothing."""
        while self.prompts and self.prompts[0][2].done():
            self.prompts.pop(0)
        panel = self.set_panel
        for child in panel.winfo_children():
            child.destroy()
        if not self.prompts and not self.set_status:
            panel.pack_forget()
            return
        if self.prompts:
            kind, info, _ = self.prompts[0]
            getattr(self, "_prompt_" + kind)(panel, info)
            self.root.deiconify()
            self.root.lift()
            self.root.bell()
        else:
            self._label(panel, self.set_status, 10, wraplength=360, justify="left").pack(anchor="w")
            if self.set_progress:
                done, total = self.set_progress
                bar = tk.Canvas(panel, width=360, height=6, bg=FIELD, highlightthickness=0)
                bar.pack(fill="x", pady=(8, 4))
                bar.create_rectangle(0, 0, int(360 * done / max(total, 1)), 6, fill=ACCENT, outline=ACCENT)
                self._label(panel, "%.1f of %.1f MB" % (done / 1048576.0, total / 1048576.0), 9, DIM).pack(anchor="w")
        panel.pack(fill="x", pady=(12, 0), before=self.activity_label)

    def _settle(self, value):
        if self.prompts:
            future = self.prompts.pop(0)[2]
            self.loop.call_soon_threadsafe(lambda f=future: f.done() or f.set_result(value))
        self._show_set()

    def _prompt_frame(self, panel, title, text, buttons):
        """Title, text and buttons [(label, value, primary)] (value: what the prompt answers, or a function giving it,
        or ("do", function) for a button that runs it instead), in the midnight colours."""
        self._label(panel, title, 10, ACCENT_HI, bold=True, wraplength=360, justify="left").pack(anchor="w")
        self._label(panel, text, 9, DIM, wraplength=360, justify="left").pack(anchor="w", pady=(2, 8))
        body = tk.Frame(panel, bg=PANEL)
        body.pack(fill="x")
        row = tk.Frame(panel, bg=PANEL)
        row.pack(fill="x", pady=(8, 0))
        for label, value, primary in buttons:
            command = value[1] if isinstance(value, tuple) else lambda v=value: self._settle(v() if callable(v) else v)
            self._button(row, label, command, primary=primary, small=True).pack(side="left", padx=(0, 6))
        return body

    def _prompt_download(self, panel, info):
        where = "Your Live has another set open." if info.get("open") else "AbleShare can't see a set open in your Live."
        self._prompt_frame(panel, "Download %s's set?" % info["host"],
                           "%s To edit together, download \"%s\" and AbleShare opens it in Live." % (where, info["name"]),
                           [("Download", True, True), ("No", False, False)])

    def _prompt_folder(self, panel, info):
        folder = [info["default"]]
        body = self._prompt_frame(panel, "Where should the set go?",
                                  "\"%s\" and its samples go in a folder of their own here." % info["name"],
                                  [("Download here", lambda: folder[0], True), ("Cancel", None, False)])
        fit = lambda path: path if len(path) <= 34 else "..." + path[-31:]  # a long path keeps its end
        shown = tk.Label(body, text=fit(folder[0]), bg=FIELD, fg=TEXT, font=(self.font["mono"], 9), anchor="w", padx=8,
                         pady=6, width=1)
        shown.pack(side="left", fill="x", expand=True, padx=(0, 6))

        def browse():
            picked = filedialog.askdirectory(parent=self.root, initialdir=folder[0] if os.path.isdir(folder[0])
                                             else os.path.expanduser("~"), title="Where should the set go?")
            if picked:
                folder[0] = os.path.normpath(picked)
                shown.configure(text=fit(folder[0]))
        self._button(body, "Browse...", browse, primary=False, small=True).pack(side="right")

    def _prompt_pick_set(self, panel, info):
        def browse():
            picked = filedialog.askopenfilename(parent=self.root, title="Find %s" % (info.get("name") or "your set"),
                                                filetypes=[("Live sets", "*.als")])
            if picked:
                self._settle(os.path.normpath(picked))
        self._prompt_frame(panel, "%s wants your set" % info["guest"],
                           "AbleShare couldn't find the file for \"%s\". Point it at the set's .als file "
                           "(it remembers it next time)." % (info.get("name") or "your set"),
                           [("Find the set...", ("do", browse), True), ("Don't send", None, False)])

    def _prompt_save(self, panel, info):
        self._prompt_frame(panel, "%s wants your set" % info["guest"],
                           "Save \"%s\" in Live (Ctrl+S) and it's sent right away, with everything up to now."
                           % info["name"],
                           [("Send last save", "last", False), ("Don't send", "cancel", False)])

    def _feed(self, key, text):
        """One line about your edits. The same kind of edit again replaces the last line and counts up, so a tempo
        drag is one line, not a hundred."""
        if key is not None and key == self.feed_key and self.log.compare("feed_start", "<", "end"):
            self.feed_count += 1
            self.log.configure(state="normal")
            self.log.delete("feed_start", "end-1c")
            self.log.insert("feed_start", "%s  %s  (x%d)\n" % (time.strftime("%H:%M:%S"), text, self.feed_count))
            self.log.see("end")
            self.log.configure(state="disabled")
            return
        self._log("%s  %s" % (time.strftime("%H:%M:%S"), text))
        self.log.mark_set("feed_start", "end-2l linestart")
        self.log.mark_gravity("feed_start", "left")
        self.feed_key, self.feed_count = key, 1

    def _log(self, line):
        self.feed_key = None  # anything else in between starts a new line
        kind, value = read_line(line)
        if kind == "set":
            self.set_label.configure(text="Set: " + value)
            self.set_label.pack(anchor="w", before=self.people_box, pady=(2, 0))
        elif kind == "people":
            self._show_people(value)
        if "joined. In session" in line or "connected to the host" in line:
            self._set_status("Connected", GOOD)
        tag = "warn" if any(w in line for w in ("could not", "failed", "error", "refused", "gave up")) else \
            "gone" if any(w in line for w in (" left", "disconnected", "went silent", "lost the connection", "won't line up",
                                              "session ended", "stopped answering", "not supported")) else \
            "highlight" if "Live set: " in line or "in session: " in line else \
            "good" if any(w in line for w in ("joined", "connected", "received", "sent ")) else None
        self.log.configure(state="normal")
        self.log.insert("end", line + "\n", tag)
        lines = int(self.log.index("end-1c").split(".")[0])
        if lines > MAX_FEED_LINES:  # a long session of knob tweaks would otherwise keep every line in memory
            self.log.delete("1.0", "%d.0" % (lines - MAX_FEED_LINES + 1))
        self.log.see("end")
        self.log.configure(state="disabled")

    def _show_people(self, roster):
        self.roster = roster
        for child in self.people_box.winfo_children():
            child.destroy()
        for name, tags, peer in parse_roster(roster, self.me):
            text, good = ping_text(self.pings.get(peer))  # each guest's ping to the host; the host's row has none
            row = tk.Frame(self.people_box, bg=PANEL)
            row.pack(anchor="w")
            dot = tk.Canvas(row, width=8, height=8, bg=PANEL, highlightthickness=0)
            dot.create_oval(0, 0, 7, 7, fill=GOOD if good else GONE, outline=GOOD if good else GONE)
            dot.pack(side="left", padx=(0, 6))
            self._label(row, name, 10, TEXT, bold=True).pack(side="left")
            if tags:
                self._label(row, "  " + ", ".join(tags), 9, DIM).pack(side="left")
            if text:
                self._label(row, "  " + text, 9, DIM if good else GONE).pack(side="left")

    def _show_tab(self, kind):
        self.view_tab = kind
        (self.chat_box if kind == "activity" else self.log).pack_forget()
        (self.log if kind == "activity" else self.chat_box).pack(fill="both", expand=True)
        if kind == "chat":
            self.unread = 0
            self.chat_entry.focus_set()
        for k, t in self.view_tabs.items():
            t.configure(fg=TEXT if k == kind else DIM)
            self._tab_bg(k, ACCENT if k == kind else FIELD)
        if self.unread and kind != "chat":
            self.view_tabs["chat"].configure(fg=ACCENT_HI)
            self.badge.place(in_=self.view_tabs["chat"], relx=1.0, x=-8, y=3)
        else:
            self.badge.place_forget()

    def _tab_bg(self, kind, color):
        self.view_tabs[kind].configure(bg=color)
        if kind == "chat":
            self.badge.configure(bg=color)  # the dot's corner matches the tab

    def send_chat(self):
        text = self.chat_entry.get().strip()
        if text and self.chat_send is not None and self.loop is not None:
            self.loop.call_soon_threadsafe(self.chat_send, text)
            self.chat_entry.delete(0, "end")

    def _chat(self, name, text, mine):
        self.chat_log.configure(state="normal")
        self.chat_log.insert("end", time.strftime("%H:%M") + "  ", "time")
        tag = self.chat_colors.get(name)
        if tag is None:
            tag = self.chat_colors[name] = "who%d" % len(self.chat_colors)
            self.chat_log.tag_configure(tag, foreground=CHAT_COLORS[len(self.chat_colors) % len(CHAT_COLORS) - 1],
                                        font=(self.font["semi"], 10))
        self.chat_log.insert("end", name + ":", tag)
        self.chat_log.insert("end", " " + text + "\n")
        self.chat_log.see("end")
        self.chat_log.configure(state="disabled")
        if self.view_tab != "chat" and not mine:
            self.unread += 1
            self._show_tab(self.view_tab)

    def _set_status(self, text, color):
        self.status.configure(text=text)
        self.dot.delete("all")
        self.dot.create_oval(1, 1, 11, 11, fill=color, outline=color)

    def copy_invite(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(self.invite_text.get())
        self.copy.configure(text="Copied")
        self.root.after(1500, lambda: self.copy.configure(text="Copy"))

    def stop(self):
        if self.task is not None and self.loop is not None:
            self.loop.call_soon_threadsafe(self.task.cancel)
            self.thread.join(5)
        self.asks.clear()
        self.prompts.clear()
        self.set_status = self.set_progress = None
        self.set_panel.pack_forget()
        self.ask_panel.pack_forget()
        self.set_label.pack_forget()
        self.chat_send, self.pings, self.unread, self.chat_colors = None, {}, 0, {}
        self.chat_log.configure(state="normal")
        self.chat_log.delete("1.0", "end")
        self.chat_log.configure(state="disabled")
        self._show_tab("activity")
        self._show_people("")
        self.session_view.pack_forget()
        self.start_view.pack(fill="both", expand=True)

    # ------------------------------------------------------------------ update and uninstall

    def do_update(self):
        self.update_yes.configure(text="Downloading...", state="disabled")
        self.update_no.configure(state="disabled")
        self.update_text.configure(fg=DIM)

        def download():
            try:
                update.install_update(self.release)
                self.q.put(("updated", None))
            except Exception as e:
                log.warning("update to %s failed: %s", self.release["version"], e)
                self.q.put(("updated", str(e) or e.__class__.__name__))
        threading.Thread(target=download, daemon=True).start()

    def skip_update(self):
        self.update_panel.pack_forget()
        self.version_warning.configure(
            text="You're staying on %s. Everyone in a session should run the same AbleShare version: with different "
                 "versions, friends may not be able to join, and edits to the same set can be refused or applied "
                 "differently." % VERSION)
        self.version_warning.pack(fill="x", pady=(0, 14), before=self.tabs_anchor)

    def uninstall(self):
        if not messagebox.askyesno(
                "Uninstall AbleShare?",
                "This removes the AbleShare Remote Script from Live, your AbleShare settings and logs, and this app.\n\n"
                "Samples friends sent you stay in Documents\\AbleShare\\Samples.\n\nClose Live first. Uninstall?",
                parent=self.root):
            return
        self.stop()
        logging.shutdown()  # companion.log is in the folder being removed
        logging.getLogger().handlers.clear()
        problems = install.uninstall(app_dir())
        exe = sys.executable if getattr(sys, "frozen", False) else None
        if exe and not problems:  # the exe can't delete itself while running: a hidden cmd does it once it has quit
            subprocess.Popen('cmd /c ping -n 3 127.0.0.1 >nul & del /f /q "%s" "%s.old"' % (exe, exe),
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), close_fds=True)
        if problems:
            messagebox.showwarning("AbleShare", "Some of AbleShare couldn't be removed:\n\n" + "\n".join(problems),
                                   parent=self.root)
        else:
            messagebox.showinfo("AbleShare", "AbleShare is uninstalled. In Live, set the Control Surface that used "
                                             "AbleShare back to None.", parent=self.root)
        self.root.destroy()

    def quit(self):
        self.stop()
        self.root.destroy()

    def close(self):
        if self.task is not None and not messagebox.askyesno("Leave AbleShare?", "This ends the session. Quit?",
                                                            parent=self.root):
            return
        self.stop()
        self.root.destroy()


def main(run):
    if sys.stdout is None:  # the windowed exe has no console: prints go nowhere instead of failing
        sys.stdout = sys.stderr = open(os.devnull, "w")
    App(run).root.mainloop()
