"""
The app's look: Trust Circle colours, Windows 11 fonts and icons, and sharp text on high-resolution screens.

Plain Tkinter/ttk only (no extra packages), so the app stays simple to package.
Sizes in pixels go through Theme.px() so the layout keeps its proportions at 100%, 150% or 200% display scaling.
"""
import ctypes
import os
import sys
import tkinter as tk
from tkinter import font as tkfont
from tkinter import ttk

import appdirs_local

# Trust Circle brand palette
FOREST = "#0B1F1A"
DEEP = "#12302B"
SLATE = "#314C4B"
SAGE = "#617572"
MIST = "#C2C8C0"
CREAM = "#F2F1E7"
GOLD = "#FBBF18"
INK = "#14302C"

# Working colours derived from the palette
CARD = "#FFFFFF"
LINE = "#DDDACB"
SUBTLE = "#F8F7F0"
GOLD_SOFT = "#FDF3D3"
GOLD_HOVER = "#EAAE00"
GOLD_TEXT = "#7A5600"   # gold dark enough to read as text on white ("needs attention")
RED = "#B42318"
RED_SOFT = "#FBEAE8"
DISABLED_BG = "#ECE9DC"
DISABLED_FG = "#9AA39F"

# Segoe Fluent Icons (Windows 11) / Segoe MDL2 Assets (Windows 10) glyphs
ICON = {
    "document": "",
    "check": "",
    "warning": "",
    "error": "",
    "folder": "",
    "copy": "",
    "down": "",
    "up": "",
    "info": "",
}


APP_ID = "TrustCircle.SijilatAssistant.3"


def enable_sharp_text() -> None:
    """
    Tells Windows the app draws at the screen's real resolution. Without this, Windows stretches the window on
    scaled displays (125%, 150%) and everything looks blurry and old. Must be called before the first Tk().
    """
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # per-monitor aware
    except Exception:  # noqa: BLE001 - older Windows
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:  # noqa: BLE001
            pass
    try:  # own taskbar icon and grouping, instead of Python's. Windows caches the taskbar icon per ID, so the ID
        # changes when the icon does (an older blurry icon stayed cached under the old ID)
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
    except Exception:  # noqa: BLE001
        pass


def asset(name: str) -> str | None:
    """Path of a file in assets/, whether running from source or from the packaged app."""
    for base in (getattr(sys, "_MEIPASS", None), appdirs_local.program_dir()):
        if base:
            path = os.path.join(base, "assets", name)
            if os.path.isfile(path):
                return path
    return None


def color_title_bar(window: tk.Misc, background: str = FOREST, text: str = CREAM) -> None:
    """Windows 11: paints the title bar in the brand colour so it joins the header. Ignored elsewhere."""
    if sys.platform != "win32":
        return
    try:
        window.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(window.winfo_id())

        def colorref(hex_color: str) -> ctypes.c_int:
            r, g, b = (int(hex_color[i:i + 2], 16) for i in (1, 3, 5))
            return ctypes.c_int(r | (g << 8) | (b << 16))

        for attribute, value in ((35, colorref(background)), (36, colorref(text))):  # caption and text colour
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attribute, ctypes.byref(value), ctypes.sizeof(value))
    except Exception:  # noqa: BLE001 - purely cosmetic
        pass


def set_window_icon(window: tk.Misc) -> None:
    """
    Windows only: gives the window the large (256 px) and small icons straight from the .ico file.
    Tk hands Windows a 32 px icon, which the taskbar enlarges and blurs at 150-200% display scaling.
    """
    path = asset("app_icon.ico")
    if sys.platform != "win32" or not path:
        return
    try:
        window.update_idletasks()
        user32 = ctypes.windll.user32
        user32.LoadImageW.restype = ctypes.c_void_p
        user32.LoadImageW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint, ctypes.c_int, ctypes.c_int,
                                      ctypes.c_uint]
        user32.SendMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p]
        hwnd = user32.GetParent(window.winfo_id())
        try:
            dpi = user32.GetDpiForWindow(hwnd) or 96
        except AttributeError:
            dpi = 96
        # The Windows 11 taskbar draws the small icon at 24 logical pixels (48 at 200%), so it is loaded at that
        # size; the title bar scales it down cleanly
        small = round(24 * dpi / 96)
        image_icon, load_from_file, wm_seticon = 1, 0x10, 0x80
        big_icon = user32.LoadImageW(None, path, image_icon, 256, 256, load_from_file)
        small_icon = user32.LoadImageW(None, path, image_icon, small, small, load_from_file)
        if big_icon:
            user32.SendMessageW(hwnd, wm_seticon, 1, big_icon)   # ICON_BIG: taskbar, Alt+Tab
        if small_icon:
            user32.SendMessageW(hwnd, wm_seticon, 0, small_icon)  # ICON_SMALL: title bar
    except Exception:  # noqa: BLE001 - purely cosmetic
        pass


class Theme:
    """Fonts, sizes and ttk styles for one Tk root."""

    def __init__(self, root: tk.Tk):
        self.root = root
        # Tk reports pixels per point; 96 dpi (100% scaling) is 4/3
        self.scale = max(1.0, float(root.tk.call("tk", "scaling")) / (96 / 72))
        families = set(tkfont.families(root))

        def pick(*names: str) -> str:
            return next((n for n in names if n in families), names[-1])

        display = pick("Segoe UI Variable Display Semib", "Segoe UI Semibold", "Segoe UI")
        text = pick("Segoe UI Variable Text", "Segoe UI")
        text_semi = pick("Segoe UI Variable Text Semibold", "Segoe UI Semibold", "Segoe UI")
        mono = pick("Cascadia Mono", "Consolas", "Courier New")
        self.icon_font = pick("Segoe Fluent Icons", "Segoe MDL2 Assets", "Segoe UI Symbol")
        self.fonts = {
            "title": (display, 15),
            "h2": (display, 12),
            "status": (display, 13),
            "body": (text, 10),
            "body_bold": (text_semi, 10),
            "small": (text, 9),
            "button": (text_semi, 10),
            "mono": (mono, 9),
            "icon": (self.icon_font, 11),
            "icon_small": (self.icon_font, 9),
        }
        self._styles()
        root.configure(bg=CREAM)
        root.option_add("*Font", self.fonts["body"])
        self._set_icon(root)

    def _set_icon(self, root: tk.Tk) -> None:
        """
        Window and taskbar icon. Every size is given as a picture, largest first, so Windows uses a sharp one for
        the taskbar at 150-200% scaling instead of stretching the 32-pixel icon (which looked blurry).
        """
        icon = asset("app_icon.ico")
        if icon:
            try:
                root.iconbitmap(default=icon)
            except tk.TclError:
                pass
        self._icons = []
        for size in (256, 128, 64, 48, 40, 32, 24, 20, 16):
            path = asset(f"app_icon_{size}.png")
            if path:
                try:
                    self._icons.append(tk.PhotoImage(master=root, file=path))
                except tk.TclError:
                    pass
        if self._icons:
            try:
                root.iconphoto(True, *self._icons)
            except tk.TclError:
                pass

    def px(self, n: float) -> int:
        return int(round(n * self.scale))

    def logo(self, height: int, dark: bool = False) -> tk.PhotoImage | None:
        """The Trust Circle logo at the size closest to height (logical pixels) on this screen."""
        sizes = (28, 36, 44, 56, 72)
        want = self.px(height)
        best = min(sizes, key=lambda s: abs(s - want))
        path = asset(f"logo_{'dark' if dark else 'cream'}_{best}.png")
        return tk.PhotoImage(master=self.root, file=path) if path else None

    def _styles(self) -> None:
        s = ttk.Style(self.root)
        s.theme_use("clam")
        f, px = self.fonts, self.px

        s.configure(".", background=CREAM, foreground=INK, font=f["body"], bordercolor=LINE,
                    lightcolor=CARD, darkcolor=LINE, troughcolor=SUBTLE, focuscolor=GOLD)

        def button(name: str, bg: str, fg: str, hover: str, border: str | None = None, pad=(18, 9)):
            s.configure(name, background=bg, foreground=fg, bordercolor=border or bg, lightcolor=bg, darkcolor=bg,
                        font=f["button"], padding=(px(pad[0]), px(pad[1])), relief="flat", focusthickness=0,
                        focuscolor=bg)
            s.map(name,
                  background=[("disabled", DISABLED_BG), ("pressed", hover), ("active", hover)],
                  foreground=[("disabled", DISABLED_FG)],
                  bordercolor=[("disabled", DISABLED_BG), ("active", border or hover)],
                  lightcolor=[("disabled", DISABLED_BG), ("active", hover)],
                  darkcolor=[("disabled", DISABLED_BG), ("active", hover)])

        button("Primary.TButton", GOLD, INK, GOLD_HOVER, pad=(24, 11))
        button("Forest.TButton", FOREST, CREAM, DEEP)
        button("Secondary.TButton", CARD, INK, SUBTLE, border=LINE)
        button("Small.TButton", CARD, SLATE, SUBTLE, border=LINE, pad=(10, 4))
        s.configure("Small.TButton", font=f["small"])
        button("Link.TButton", CREAM, SLATE, CREAM, pad=(4, 4))
        s.map("Link.TButton", foreground=[("active", FOREST), ("disabled", DISABLED_FG)])
        # The same link look on the light file-choice panel ("Add a folder…")
        button("ZoneLink.TButton", SUBTLE, SLATE, SUBTLE, pad=(4, 1))
        s.configure("ZoneLink.TButton", font=f["small"])
        s.map("ZoneLink.TButton", foreground=[("active", FOREST), ("disabled", DISABLED_FG)],
              background=[("disabled", SUBTLE), ("active", SUBTLE)], bordercolor=[("disabled", SUBTLE)],
              lightcolor=[("disabled", SUBTLE)], darkcolor=[("disabled", SUBTLE)])
        # Buttons on the gold banners (sign in, continue last batch)
        button("Banner.TButton", GOLD_SOFT, SLATE, "#F8E7B0", border=GOLD, pad=(14, 7))

        # Segmented choice (looks like a row of pills; the chosen one is forest green)
        s.layout("Seg.TRadiobutton", s.layout("Toolbutton"))
        s.configure("Seg.TRadiobutton", background=CARD, foreground=INK, bordercolor=LINE, lightcolor=CARD,
                    darkcolor=CARD, font=f["body"], padding=(px(14), px(7)), relief="flat", anchor="center")
        s.map("Seg.TRadiobutton",
              background=[("disabled", "selected", DISABLED_BG), ("selected", FOREST), ("active", SUBTLE),
                          ("disabled", CARD)],
              foreground=[("disabled", DISABLED_FG), ("selected", CREAM)],
              bordercolor=[("selected", FOREST)],
              lightcolor=[("selected", FOREST)], darkcolor=[("selected", FOREST)])

        s.configure("TCombobox", fieldbackground=CARD, background=CARD, foreground=INK, arrowcolor=SLATE,
                    bordercolor=LINE, lightcolor=CARD, darkcolor=CARD, padding=(px(8), px(6)), arrowsize=px(12))
        s.map("TCombobox", fieldbackground=[("disabled", SUBTLE), ("readonly", CARD)],
              foreground=[("disabled", DISABLED_FG)], arrowcolor=[("disabled", DISABLED_FG)],
              selectbackground=[("disabled", SUBTLE), ("readonly", CARD)],
              selectforeground=[("disabled", DISABLED_FG), ("readonly", INK)], bordercolor=[("focus", SLATE)])
        self.root.option_add("*TCombobox*Listbox.background", CARD)
        self.root.option_add("*TCombobox*Listbox.foreground", INK)
        self.root.option_add("*TCombobox*Listbox.selectBackground", FOREST)
        self.root.option_add("*TCombobox*Listbox.selectForeground", CREAM)
        self.root.option_add("*TCombobox*Listbox.font", f["body"])

        s.configure("Brand.Horizontal.TProgressbar", troughcolor="#E7E4D6", background=GOLD, bordercolor="#E7E4D6",
                    lightcolor=GOLD, darkcolor=GOLD, thickness=px(6))

        s.configure("Check.TCheckbutton", background=CARD, foreground=INK, font=f["body"],
                    indicatorbackground=CARD, indicatorforeground=CREAM, indicatormargin=(0, px(2), px(10), 0),
                    indicatorsize=px(16), bordercolor=MIST)
        s.map("Check.TCheckbutton", indicatorbackground=[("selected", FOREST), ("active", SUBTLE)],
              background=[("active", CARD)], foreground=[("selected", SAGE)])

        # Thin scrollbars without arrow buttons, like current Windows apps
        thin = [("Vertical.Scrollbar.trough", {"sticky": "ns", "children": [
            ("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})]})]
        for name, thumb, trough in (("Vertical.TScrollbar", MIST, CARD), ("Log.Vertical.TScrollbar", SLATE, DEEP)):
            s.layout(name, thin)
            s.configure(name, background=thumb, troughcolor=trough, bordercolor=trough, lightcolor=thumb,
                        darkcolor=thumb, gripcount=0, arrowsize=px(8))
            s.map(name, background=[("active", SAGE)])

    # ---- small building blocks ----

    def card(self, parent: tk.Misc, **pack) -> tk.Frame:
        """A white panel with a hairline border."""
        frame = tk.Frame(parent, bg=CARD, highlightthickness=1, highlightbackground=LINE, highlightcolor=LINE)
        if pack:
            frame.pack(**pack)
        return frame

    def label(self, parent: tk.Misc, text: str = "", style: str = "body", fg: str = INK, bg: str | None = None,
              fit: bool = False, **kw) -> tk.Label:
        """A text label. fit=True wraps the text to whatever width the label gets, so it never runs off the edge."""
        label = tk.Label(parent, text=text, font=self.fonts[style], fg=fg,
                         bg=bg if bg is not None else parent.cget("bg"), **kw)
        if fit:
            label.bind("<Configure>", lambda e: label.configure(wraplength=max(e.width - 4, 50)))
        return label

    def icon(self, parent: tk.Misc, name: str, fg: str = SLATE, bg: str | None = None, small: bool = False) -> tk.Label:
        return tk.Label(parent, text=ICON[name], font=self.fonts["icon_small" if small else "icon"], fg=fg,
                        bg=bg if bg is not None else parent.cget("bg"))


class StepList(tk.Frame):
    """
    The filing steps as a vertical list with a status marker each:
    pending (ring), current (gold, gently pulsing), done (forest tick), problem (red '!').
    """

    def __init__(self, parent: tk.Misc, theme: Theme):
        super().__init__(parent, bg=parent.cget("bg"))
        self.theme = theme
        self.rows: dict[str, tuple[tk.Canvas, tk.Label]] = {}
        self.states: dict[str, str] = {}
        self._pulse = False
        self._pulse_job = None

    def set_steps(self, steps: list[tuple[str, str]]) -> None:
        for child in self.winfo_children():
            child.destroy()
        self.rows.clear()
        self.states.clear()
        px = self.theme.px
        for key, text in steps:
            row = tk.Frame(self, bg=self.cget("bg"))
            row.pack(fill="x", pady=px(3))
            size = px(20)
            canvas = tk.Canvas(row, width=size, height=size, bg=self.cget("bg"), highlightthickness=0)
            canvas.pack(side="left")
            label = self.theme.label(row, text, "body", fg=SAGE)
            label.pack(side="left", padx=(px(10), 0))
            self.rows[key] = (canvas, label)
            self._draw(key, "pending")

    def set_state(self, key: str, state: str) -> None:
        if key in self.rows:
            self._draw(key, state)
        if state == "current" and self._pulse_job is None:
            self._tick()

    def current(self) -> str | None:
        return next((k for k, s in self.states.items() if s == "current"), None)

    def _draw(self, key: str, state: str) -> None:
        self.states[key] = state
        canvas, label = self.rows[key]
        canvas.delete("all")
        size = int(canvas.cget("width"))
        pad = max(2, size // 10)
        box = (pad, pad, size - pad, size - pad)
        f = self.theme.fonts
        if state == "pending":
            canvas.create_oval(*box, outline=MIST, width=max(1, size // 12))
            label.configure(fg=SAGE, font=f["body"])
        elif state == "current":
            fill = GOLD if not self._pulse else "#FCD25E"
            canvas.create_oval(*box, fill=fill, outline=fill)
            canvas.create_oval(size * 0.38, size * 0.38, size * 0.62, size * 0.62, fill=INK, outline=INK)
            label.configure(fg=INK, font=f["body_bold"])
        elif state == "done":
            canvas.create_oval(*box, fill=FOREST, outline=FOREST)
            canvas.create_text(size / 2, size / 2 + 0.5, text=ICON["check"], fill=CREAM, font=f["icon_small"])
            label.configure(fg=INK, font=f["body"])
        elif state == "problem":
            canvas.create_oval(*box, fill=RED, outline=RED)
            canvas.create_text(size / 2, size / 2, text="!", fill=CARD, font=f["body_bold"])
            label.configure(fg=RED, font=f["body_bold"])

    def _tick(self) -> None:
        key = self.current()
        if key is None:
            self._pulse_job = None
            return
        self._pulse = not self._pulse
        self._draw(key, "current")
        self._pulse_job = self.after(700, self._tick)


def post(widget: tk.Misc, fn, *args) -> None:
    """
    Runs fn(*args) on the window's own thread as soon as it is free. Work threads use it to update the window
    (Tk may only be touched from its own thread).

    Kept here, outside the modules where Stop can take effect (app_gui.OWN_MODULES), so a Stop never fires
    half-way through handing an update to the window.
    """
    if getattr(widget, "_closed", False):
        return  # the window is closed (the app sets _closed on its root): calling Tk now can hang this thread
    try:
        widget.after(0, lambda: fn(*args))
    except (RuntimeError, tk.TclError):
        pass  # the window is already closed


def elide(label: tk.Label, text: str, keep: int | None = None) -> None:
    """
    Shows text on one line, shortened with '…' to whatever width the label gets, so long file names never make
    the window taller or wider. keep=None cuts the end; keep=n keeps the first n characters and the end of the
    text and cuts just after the n characters (for 'Looks like: annual report · C:/…/Client reports', where
    the folder's own name matters most). Give the label width=1 and fill="x" so the layout sets its width.
    """
    label._full_text = (text, keep)
    if not getattr(label, "_elide_bound", False):
        label.bind("<Configure>", lambda e: _fit_one_line(label, e.width), add="+")
        label._elide_bound = True
    _fit_one_line(label, label.winfo_width())


def _cut(text: str, keep: int | None, n: int) -> str:
    """text shortened to about n characters plus '…'."""
    if keep is None:
        return text[:n].rstrip() + "…"
    keep = min(keep, n)
    return text[:keep] + "…" + text[len(text) - (n - keep):] if n > keep else text[:keep].rstrip() + "…"


def _fit_one_line(label: tk.Label, width: int) -> None:
    text, keep = getattr(label, "_full_text", ("", None))
    room = width - 2 * int(label.cget("padx") or 0) - 6
    font = tkfont.Font(root=label, font=label.cget("font"))
    if width <= 1 or font.measure(text) <= room:
        label.configure(text=text)
        return
    lo, hi = 0, len(text)
    while lo < hi:  # the longest cut that still fits
        n = (lo + hi + 1) // 2
        if font.measure(_cut(text, keep, n)) <= room:
            lo = n
        else:
            hi = n - 1
    label.configure(text=_cut(text, keep, lo))


# The marks a document can have in the batch list and the batch summary
MARKS = ("queued", "reading", "read", "current", "partial", "drafted", "attention", "error", "skipped")


def draw_mark(canvas: tk.Canvas, state: str, fonts: dict, phase: int = 0) -> None:
    """
    Draws one status mark in a square canvas:
    queued (ring), reading (turning arc), read (ring with a dot), current (gold, pulsing), partial (stopped
    part-way: gold ring with a pause sign), drafted (forest tick), attention (gold '!'), error (red '!'),
    skipped (grey dash).
    """
    canvas.delete("all")
    size = int(canvas.cget("width"))
    pad = max(2, size // 10)
    box = (pad, pad, size - pad, size - pad)
    line = max(1, size // 12)
    mid = size / 2
    if state == "reading":
        canvas.create_oval(*box, outline=LINE, width=line)
        canvas.create_arc(*box, start=90 - (phase % 8) * 45, extent=110, style="arc", outline=SLATE,
                          width=line + 1)
    elif state == "read":
        canvas.create_oval(*box, outline=SAGE, width=line)
        canvas.create_oval(size * 0.4, size * 0.4, size * 0.6, size * 0.6, fill=SAGE, outline=SAGE)
    elif state == "current":
        fill = GOLD if phase % 2 == 0 else "#FCD25E"
        canvas.create_oval(*box, fill=fill, outline=fill)
        canvas.create_oval(size * 0.38, size * 0.38, size * 0.62, size * 0.62, fill=INK, outline=INK)
    elif state == "partial":
        canvas.create_oval(*box, fill=GOLD_SOFT, outline=GOLD, width=line + 1)
        bar_w, gap, top, bottom = max(1, size * 0.09), size * 0.08, size * 0.33, size * 0.67
        for x in (mid - gap - bar_w, mid + gap):
            canvas.create_rectangle(x, top, x + bar_w, bottom, fill=INK, outline=INK)
    elif state == "drafted":
        canvas.create_oval(*box, fill=FOREST, outline=FOREST)
        canvas.create_text(mid, mid + 0.5, text=ICON["check"], fill=CREAM, font=fonts["icon_small"])
    elif state == "attention":
        canvas.create_oval(*box, fill=GOLD, outline=GOLD)
        canvas.create_text(mid, mid, text="!", fill=INK, font=fonts["body_bold"])
    elif state == "error":
        canvas.create_oval(*box, fill=RED, outline=RED)
        canvas.create_text(mid, mid, text="!", fill=CARD, font=fonts["body_bold"])
    elif state == "skipped":
        canvas.create_oval(*box, fill=DISABLED_BG, outline=DISABLED_BG)
        canvas.create_line(size * 0.32, mid, size * 0.68, mid, fill=DISABLED_FG, width=line + 1)
    else:  # queued
        canvas.create_oval(*box, outline=MIST, width=line)


class ScrollArea(tk.Frame):
    """
    A vertically scrolling panel: put rows in .content. The thin scrollbar only appears when the rows are
    taller than the panel, and the mouse wheel scrolls it while the pointer is over it.
    """

    def __init__(self, parent: tk.Misc, bg: str = CARD):
        super().__init__(parent, bg=bg)
        self.canvas = tk.Canvas(self, bg=bg, highlightthickness=0, height=1, width=1)
        self.scroll = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.content = tk.Frame(self.canvas, bg=bg)
        self._window = self.canvas.create_window((0, 0), window=self.content, anchor="nw")
        self.canvas.configure(yscrollcommand=self.scroll.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        self.content.bind("<Configure>", self._fit)
        self.canvas.bind("<Configure>", self._resize)
        self.bind("<Enter>", lambda e: self.bind_all("<MouseWheel>", self._wheel))
        self.bind("<Leave>", lambda e: self.unbind_all("<MouseWheel>"))

    def _resize(self, event) -> None:
        self.canvas.itemconfigure(self._window, width=event.width)
        self._fit()

    def _fit(self, _event=None) -> None:
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))
        if self.content.winfo_reqheight() > self.canvas.winfo_height() > 1:
            if not self.scroll.winfo_ismapped():
                self.scroll.pack(side="right", fill="y", before=self.canvas)
        elif self.scroll.winfo_ismapped():
            self.scroll.pack_forget()
            self.canvas.yview_moveto(0)

    def _wheel(self, event) -> None:
        if self.scroll.winfo_ismapped():
            self.canvas.yview_scroll(int(-event.delta / 120), "units")

    def see(self, widget: tk.Misc) -> None:
        """Scrolls just enough to show widget (a row in .content)."""
        self.update_idletasks()
        total = self.content.winfo_height()
        view = self.canvas.winfo_height()
        if total <= view or total <= 0:
            return
        top, bottom = widget.winfo_y(), widget.winfo_y() + widget.winfo_height()
        first = self.canvas.yview()[0] * total
        if top < first:
            self.canvas.yview_moveto(top / total)
        elif bottom > first + view:
            self.canvas.yview_moveto((bottom - view) / total)


class _QueueRow:
    """The widgets of one document in the QueueList."""

    def __init__(self, queue: "QueueList", key: str):
        t, px = queue.theme, queue.theme.px
        self.key = key
        self.frame = tk.Frame(queue.area.content, bg=CARD, cursor="hand2")
        self.frame.pack(fill="x")
        self.accent = tk.Frame(self.frame, bg=CARD, width=max(2, px(3)))
        self.accent.pack(side="left", fill="y")
        body = tk.Frame(self.frame, bg=CARD, cursor="hand2")
        body.pack(side="left", fill="x", expand=True, padx=(px(10), px(12)), pady=px(9))
        size = px(20)
        self.mark = tk.Canvas(body, width=size, height=size, bg=CARD, highlightthickness=0, cursor="hand2")
        self.mark.pack(side="left", anchor="n", pady=(px(1), 0))
        texts = tk.Frame(body, bg=CARD, cursor="hand2")
        texts.pack(side="left", fill="x", expand=True, padx=(px(12), 0))
        head = tk.Frame(texts, bg=CARD, cursor="hand2")
        head.pack(fill="x")
        self.badge = tk.Label(head, text="", font=t.fonts["small"], bg=GOLD_SOFT, fg=INK, padx=px(8), pady=px(1))
        self.title = t.label(head, "", "body_bold", anchor="w", justify="left", fit=True, cursor="hand2", width=1)
        self.title.pack(side="left", fill="x", expand=True)
        sub = tk.Frame(texts, bg=CARD, cursor="hand2")
        sub.pack(fill="x", pady=(px(1), 0))
        self.kind = t.label(sub, "", "small", fg=SLATE, anchor="w")
        self.kind.pack(side="left", anchor="n")
        self.line = t.label(sub, "", "small", fg=SAGE, anchor="w", justify="left", fit=True, cursor="hand2",
                            width=1)
        self.line.pack(side="left", fill="x", expand=True)
        self.rule = tk.Frame(queue.area.content, bg=LINE, height=1)
        self.rule.pack(fill="x", padx=px(12))
        self.body, self.texts, self.sub, self.head = body, texts, sub, head
        self.state = "queued"
        self.kind_changeable = False
        for w in (self.frame, body, self.mark, texts, head, self.title, sub, self.line, self.badge):
            w.bind("<Button-1>", lambda e: queue.on_open and queue.on_open(self.key))
        self.kind.bind("<Button-1>", lambda e: (queue.on_kind and self.kind_changeable
                                                and queue.on_kind(self.key, self.kind)) or "break")

    def paint(self, background: str) -> None:
        for w in (self.frame, self.body, self.mark, self.texts, self.head, self.title, self.sub, self.kind, self.line):
            w.configure(bg=background)


class QueueList(tk.Frame):
    """
    The batch's documents, one row each: a status mark, the company (or file) name, the document type, a short
    status line and a 'N to check' badge. Clicking a row calls on_open(key); clicking a changeable type calls
    on_kind(key, widget). Rows are updated in place, so the list does not flicker while a batch runs.
    """

    def __init__(self, parent: tk.Misc, theme: Theme, on_open=None, on_kind=None):
        super().__init__(parent, bg=parent.cget("bg"), highlightthickness=1, highlightbackground=LINE)
        self.theme = theme
        self.on_open = on_open
        self.on_kind = on_kind
        self.area = ScrollArea(self, bg=CARD)
        self.area.pack(fill="both", expand=True)
        self.rows: dict[str, _QueueRow] = {}
        self._phase = 0
        self._job = None

    def set_rows(self, infos: list[dict]) -> None:
        """Replaces every row. Each info: key, title, kind, line, mark, badge ('' for none), badge_kind
        ('check' or 'note'), kind_changeable, highlight."""
        for child in self.area.content.winfo_children():
            child.destroy()
        self.rows.clear()
        for info in infos:
            self.rows[info["key"]] = _QueueRow(self, info["key"])
            self.set_row(info)
        if infos:
            self.rows[infos[-1]["key"]].rule.pack_forget()
        self.area.canvas.yview_moveto(0)

    def set_row(self, info: dict) -> None:
        row = self.rows.get(info["key"])
        if row is None:
            return
        row.title.configure(text=info["title"])
        row.kind_changeable = bool(info.get("kind_changeable"))
        kind = info["kind"] + ("  ▾" if row.kind_changeable else "")
        row.kind.configure(text=kind + "   ·  " if info.get("line") else kind,
                           cursor="hand2" if row.kind_changeable else "arrow",
                           fg=SLATE if row.kind_changeable else SAGE)
        row.line.configure(text=info.get("line", ""), fg=info.get("line_fg", SAGE))
        badge = info.get("badge", "")
        if badge:
            row.badge.configure(text=badge, bg=GOLD_SOFT if info.get("badge_kind") == "check" else SUBTLE)
            if not row.badge.winfo_ismapped():
                row.badge.pack(side="right", anchor="n", padx=(self.theme.px(8), 0), before=row.title)
        else:
            row.badge.pack_forget()
        row.paint(SUBTLE if info.get("highlight") else CARD)
        row.accent.configure(bg=GOLD if info.get("highlight") else CARD)
        row.state = info.get("mark", "queued")
        draw_mark(row.mark, row.state, self.theme.fonts, self._phase)
        if row.state in ("reading", "current") and self._job is None:
            self._job = self.after(350, self._tick)

    def show(self, key: str) -> None:
        """Scrolls the row into view (the report being filed)."""
        row = self.rows.get(key)
        if row is not None:
            self.area.see(row.frame)

    def _tick(self) -> None:
        moving = [r for r in self.rows.values() if r.state in ("reading", "current")]
        if not moving:
            self._job = None
            return
        self._phase += 1
        for row in moving:
            if row.state == "reading" or self._phase % 2 == 0:
                draw_mark(row.mark, row.state, self.theme.fonts, self._phase // (1 if row.state == "reading" else 2))
        self._job = self.after(350, self._tick)
