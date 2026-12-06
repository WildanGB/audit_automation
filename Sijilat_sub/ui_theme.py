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
        s.map("TCombobox", fieldbackground=[("readonly", CARD)], selectbackground=[("readonly", CARD)],
              selectforeground=[("readonly", INK)], bordercolor=[("focus", SLATE)])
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
