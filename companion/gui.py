"""The AbleShare window: host or join a session without a terminal.

tkinter (part of Python, no extra dependency). The companion runs on its own thread with its own asyncio loop; the two
sides talk through a queue (companion -> window) and loop.call_soon_threadsafe (window -> companion).
"""

import argparse
import asyncio
import logging
import os
import queue
import sys
import threading
import tkinter as tk
from tkinter import messagebox

from . import config, install, net
from .live_link import app_dir

log = logging.getLogger("ableshare")

# Midnight
BG, PANEL, FIELD, LINE = "#0b0f1a", "#121829", "#1a2237", "#262f4a"
TEXT, DIM, ACCENT, ACCENT_HI, GOOD, BAD = "#e7eaf3", "#8a93ab", "#6d5dfc", "#8577ff", "#3ecf8e", "#ff6b6b"
GONE = "#ffa94d"  # someone left or a connection dropped
FONT = "Segoe UI"


class ToQueue(logging.Handler):
    def __init__(self, q):
        logging.Handler.__init__(self)
        self.q = q

    def emit(self, record):
        self.q.put(("log", self.format(record)))


class App(object):

    def __init__(self, run):
        self.run_companion = run  # __main__.run(args, approve=..., on_invite=...)
        self.q = queue.Queue()
        self.loop = self.task = self.thread = None
        self.mode = "host"

        self.root = tk.Tk()
        self.root.title("AbleShare")
        self.root.configure(bg=BG)
        self.root.geometry("560x600")
        self.root.minsize(480, 520)
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        icon = os.path.join(install.ROOT, "assets", "icon.png")
        if os.path.isfile(icon):
            self.icon = tk.PhotoImage(file=icon)  # kept, or Tk drops it
            self.root.iconphoto(True, self.icon)

        handler = ToQueue(self.q)
        handler.setFormatter(logging.Formatter("%(asctime)s  %(message)s", "%H:%M:%S"))
        os.makedirs(app_dir(), exist_ok=True)
        logging.basicConfig(level=logging.INFO, format="%(asctime)s AbleShare: %(message)s", handlers=[
            handler, logging.FileHandler(os.path.join(app_dir(), "companion.log"), encoding="utf-8")])

        self.start_view = self._start_view()
        self.session_view = self._session_view()
        self.start_view.pack(fill="both", expand=True)
        self._pick("host")
        for message in install.install():
            log.info("%s", message.replace("\n", " "))
        self.root.after(100, self._poll)

    # ------------------------------------------------------------------ widgets

    def _label(self, parent, text, size=10, color=TEXT, bold=False, **kw):
        return tk.Label(parent, text=text, bg=parent["bg"], fg=color, font=(FONT, size, "bold" if bold else "normal"), **kw)

    def _entry(self, parent):
        return tk.Entry(parent, bg=FIELD, fg=TEXT, insertbackground=TEXT, relief="flat", font=(FONT, 11),
                        highlightthickness=1, highlightbackground=LINE, highlightcolor=ACCENT)

    def _button(self, parent, text, command, primary=True):
        color = ACCENT if primary else FIELD
        b = tk.Button(parent, text=text, command=command, bg=color, fg=TEXT, activebackground=ACCENT_HI if primary else LINE,
                      activeforeground=TEXT, relief="flat", bd=0, font=(FONT, 11, "bold"), cursor="hand2", padx=18, pady=9)
        b.bind("<Enter>", lambda e: b.configure(bg=ACCENT_HI if primary else LINE))
        b.bind("<Leave>", lambda e: b.configure(bg=color))
        return b

    def _start_view(self):
        view = tk.Frame(self.root, bg=BG)
        card = tk.Frame(view, bg=PANEL, padx=36, pady=32, highlightthickness=1, highlightbackground=LINE)
        card.place(relx=0.5, rely=0.5, anchor="center")

        self._label(card, "AbleShare", 26, bold=True).pack()
        self._label(card, "Edit one Ableton Live set together", 10, DIM).pack(pady=(2, 22))

        tabs = tk.Frame(card, bg=FIELD, padx=3, pady=3)
        tabs.pack(fill="x", pady=(0, 20))
        self.tab = {}
        for mode, text in (("host", "Host a session"), ("join", "Join a session")):
            t = tk.Label(tabs, text=text, font=(FONT, 10, "bold"), pady=7, cursor="hand2")
            t.pack(side="left", fill="x", expand=True)
            t.bind("<Button-1>", lambda e, m=mode: self._pick(m))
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
        self.error = self._label(card, "", 9, BAD, wraplength=320, justify="left")
        self.error.pack(anchor="w", pady=(10, 0))
        self.hint = self._label(card, "Open your set in Live first, with AbleShare picked as a Control Surface.", 9, DIM,
                                wraplength=320, justify="left")
        self.hint.pack(anchor="w")
        return view

    def _session_view(self):
        view = tk.Frame(self.root, bg=BG, padx=24, pady=20)
        top = tk.Frame(view, bg=BG)
        top.pack(fill="x")
        self.dot = tk.Canvas(top, width=12, height=12, bg=BG, highlightthickness=0)
        self.dot.pack(side="left", padx=(0, 8))
        self.status = self._label(top, "", 13, bold=True)
        self.status.pack(side="left")
        self._button(top, "Leave", self.stop, primary=False).pack(side="right")

        self.invite_panel = tk.Frame(view, bg=PANEL, padx=16, pady=14, highlightthickness=1, highlightbackground=LINE)
        self._label(self.invite_panel, "Send this invite to your friends", 9, DIM, bold=True).pack(anchor="w")
        row = tk.Frame(self.invite_panel, bg=PANEL)
        row.pack(fill="x", pady=(6, 0))
        self.invite_text = tk.Entry(row, bg=FIELD, fg=TEXT, readonlybackground=FIELD, relief="flat", font=("Consolas", 9),
                                    highlightthickness=0)
        self.invite_text.pack(side="left", fill="x", expand=True, ipady=7, padx=(0, 8))
        self.copy = self._button(row, "Copy", self.copy_invite)
        self.copy.pack(side="right")

        self._label(view, "Activity", 9, DIM, bold=True).pack(anchor="w", pady=(18, 4))
        self.log = tk.Text(view, bg=PANEL, fg=DIM, relief="flat", font=("Consolas", 9), wrap="word", padx=12, pady=10,
                           highlightthickness=1, highlightbackground=LINE, state="disabled")
        self.log.pack(fill="both", expand=True)
        self.log.tag_configure("warn", foreground=BAD)
        self.log.tag_configure("good", foreground=GOOD)
        self.log.tag_configure("gone", foreground=GONE)
        self.log.tag_configure("highlight", foreground=ACCENT_HI, font=("Consolas", 9, "bold"))
        return view

    # ------------------------------------------------------------------ start view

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
        self.task = self.loop.create_task(self.run_companion(args, approve=self._approve, on_invite=self._invite))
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
                    info, future = data
                    yes = messagebox.askyesno("Someone wants to join",
                                              "%s wants to join your session.\n\nLet them in?" % info["name"], parent=self.root)
                    self.loop.call_soon_threadsafe(lambda f=future, y=yes: f.done() or f.set_result(y))
                elif kind == "stopped":
                    self._set_status("Stopped", BAD)
                    self.task = None
        except queue.Empty:
            pass
        self.root.after(100, self._poll)

    def _log(self, line):
        if "joined. In session" in line or "connected to the host" in line:
            self._set_status("Connected", GOOD)
        tag = "warn" if any(w in line for w in ("could not", "failed", "error", "refused", "gave up")) else \
            "gone" if any(w in line for w in (" left", "disconnected", "went silent", "lost the connection",
                                              "session ended", "stopped answering")) else \
            "highlight" if "Live set: " in line or "in session: " in line else \
            "good" if any(w in line for w in ("joined", "connected", "received", "sent ")) else None
        self.log.configure(state="normal")
        self.log.insert("end", line + "\n", tag)
        self.log.see("end")
        self.log.configure(state="disabled")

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
        self.session_view.pack_forget()
        self.start_view.pack(fill="both", expand=True)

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
