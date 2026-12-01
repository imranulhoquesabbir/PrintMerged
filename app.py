import os, sys, json, time, threading, urllib.request
if sys.stdout is None: sys.stdout = open(os.devnull, "w")
if sys.stderr is None: sys.stderr = open(os.devnull, "w")
import logging
logging.getLogger("werkzeug").setLevel(logging.ERROR)

# NOTE: server (flask, fitz, PIL, printer libraries) and updatemgr are imported inside main(), AFTER we know that this
# is the first window. Every later start (Image Fixer Ctrl+P, 'Open with', 'Send to') only hands its files to the open window
# and quits: before, it loaded all the heavy libraries first, which made the PC hang and the window appear late.
make_server = server = updatemgr = None
CFG_DIR = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "PCPrint")   # same folder as server.CFG_DIR

MUTEX = None   # keeps the "one window only" lock alive
EXTS = (".pdf", ".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".tif", ".tiff")
tray = None
QUIT = {"v": False}
EXIT = threading.Event()       # set -> the background part shuts down (tray "Quit", update, or the window closed and there is no tray)
UIP = {"p": None}              # the window is a SEPARATE process (see ui_main). Closing it frees all its memory; this process stays
UILOCK = threading.Lock()      # (tray + phone server) and starts a new window on demand.
UI_TOKEN = os.urandom(8).hex()
UI_TITLE = "PC Print"
QR_TITLE = "PC Print - Phone QR"
QRP = {"p": None}              # the small QR window (also its own process, opened from the tray icon)
TRAY_HINT = {"shown": False}


def tray_image():
    """Small icon for the system tray."""
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((0, 0, 63, 63), radius=14, fill=(37, 99, 235))
    d.rectangle((20, 10, 44, 26), fill="white")
    d.rounded_rectangle((12, 24, 52, 46), radius=4, fill="white")
    d.rectangle((20, 38, 44, 54), fill="white", outline=(37, 99, 235), width=2)
    d.rectangle((24, 43, 40, 45), fill=(37, 99, 235))
    return img


def native_front(pid, title=None):
    """Windows does not let a program that runs in the background take the front: the window only blinks in the task bar.
    The tap on ALT lifts that rule for this moment (same trick as printing.py).
    `pid` = the window process (the window lives in its own process, see ui_main).
    Runs in a Flask thread, so it must never WAIT for the window's own (UI) thread: FindWindowW (no message),
    ShowWindowAsync (posts, does not wait).  Returns True when the window was found."""
    try:
        import ctypes
        from ctypes import wintypes
        u = ctypes.windll.user32
        u.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
        u.FindWindowW.restype = wintypes.HWND
        u.IsIconic.argtypes = [wintypes.HWND]
        u.ShowWindowAsync.argtypes = [wintypes.HWND, ctypes.c_int]
        u.SetForegroundWindow.argtypes = [wintypes.HWND]
        u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        hwnd = u.FindWindowW(None, title or UI_TITLE)
        if not hwnd:
            return False
        p = wintypes.DWORD()
        u.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
        if p.value != pid:                    # another program has a window with the same title
            return False
        u.ShowWindowAsync(hwnd, 9 if u.IsIconic(hwnd) else 5)     # SW_RESTORE / SW_SHOW
        u.keybd_event(0x12, 0, 0, 0)                              # ALT down / up
        u.keybd_event(0x12, 0, 2, 0)
        u.SetForegroundWindow(hwnd)
        return True
    except Exception:
        return False


def ui_alive():
    p = UIP["p"]
    return p is not None and p.poll() is None


def spawn_ui():
    """Start the window process (if none is open). The file list, red crosses, settings, PIN... all live in THIS process, so a new
    window shows the same state as the old one and the phone."""
    import subprocess
    with UILOCK:
        if ui_alive():
            return UIP["p"]
        if getattr(sys, "frozen", False):
            cmd = [sys.executable]
        else:
            cmd = [sys.executable, os.path.abspath(__file__)]
        cmd += ["--ui"]
        env = dict(os.environ, PCPRINT_UI_TOKEN=UI_TOKEN, PCPRINT_HOST_PID=str(os.getpid()))
        flags = 0x08000000 if os.name == "nt" else 0             # CREATE_NO_WINDOW (the window itself is a normal window)
        p = subprocess.Popen(cmd, env=env, creationflags=flags, close_fds=True)
        UIP["p"] = p
        try:                                                     # this process just got a click / request: the new window may take the front
            import ctypes
            ctypes.windll.user32.AllowSetForegroundWindow(p.pid)
        except Exception:
            pass
        return p


def front():
    """Show the window: bring the open one forward, or open a new one (the program may be only in the tray)."""
    try:
        if ui_alive():
            native_front(UIP["p"].pid)       # false = still starting, it shows itself
        else:
            spawn_ui()
    except Exception:
        pass


def spawn_qr():
    """Small window with only the phone QR (own process, closes with its X). Much lighter than the full window."""
    import subprocess
    with UILOCK:
        p = QRP["p"]
        if p is not None and p.poll() is None:
            return p
        cmd = [sys.executable] if getattr(sys, "frozen", False) else [sys.executable, os.path.abspath(__file__)]
        cmd += ["--qr"]
        flags = 0x08000000 if os.name == "nt" else 0
        p = subprocess.Popen(cmd, env=dict(os.environ, PCPRINT_HOST_PID=str(os.getpid())), creationflags=flags, close_fds=True)
        QRP["p"] = p
        try:
            import ctypes
            ctypes.windll.user32.AllowSetForegroundWindow(p.pid)
        except Exception:
            pass
        return p


def front_qr():
    try:
        p = QRP["p"]
        if p is not None and p.poll() is None:
            native_front(p.pid, QR_TITLE)
        else:
            spawn_qr()
    except Exception:
        pass


def kill_ui():
    p = QRP["p"]
    if p is not None and p.poll() is None:
        try:
            p.terminate()
        except Exception:
            pass
    p = UIP["p"]
    if p is not None and p.poll() is None:
        try:
            p.terminate()
            p.wait(3)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass


def quit_app(*a):
    """Really quit: window process + phone server + tray (tray 'Quit', and the updater before it copies the new files)."""
    QUIT["v"] = True
    kill_ui()
    EXIT.set()


def traymode_get():
    """True (default) = the window's X only closes the window, the program stays in the tray. False = X quits everything."""
    try:
        with open(os.path.join(CFG_DIR, "traymode.txt")) as fh:
            return fh.read().strip() != "0"
    except Exception:
        return True


def traymode_set(on):
    os.makedirs(CFG_DIR, exist_ok=True)
    with open(os.path.join(CFG_DIR, "traymode.txt"), "w") as fh:
        fh.write("1" if on else "0")


def ui_watch():
    """Watches the window process. Window closed -> only the tray + phone server stay (no window, no browser engine in memory).
    Without a tray icon there would be no way to open it again or to quit, so then the program ends with the window."""
    while not EXIT.is_set():
        time.sleep(0.7)
        p = UIP["p"]
        if p is None or p.poll() is None:
            continue
        UIP["p"] = None
        if QUIT["v"]:
            return
        if tray and traymode_get():
            if not TRAY_HINT["shown"]:
                TRAY_HINT["shown"] = True
                notify("PC Print", "Still running in the tray: the phone QR keeps working. Click the icon to open the window.")
        else:
            EXIT.set()
            return


def notify(title, text):
    """Windows tray message (used by auto update). Does nothing when there is no tray icon."""
    try:
        if tray:
            tray.notify(text, title)
    except Exception:
        pass


def start_tray():
    """System tray icon: click = open, menu = Open / Quit. Returns True if it worked."""
    global tray
    try:
        import pystray
        import pystray._win32  # noqa: makes PyInstaller bundle the Windows backend
        items = [pystray.MenuItem("Show phone QR", lambda icon, item: front_qr(), default=True),     # a click on the icon = the QR
                 pystray.MenuItem("Open PC Print window", lambda icon, item: front())]
        if getattr(sys, "frozen", False):
            items.append(pystray.MenuItem("Start with Windows", lambda icon, item: autostart_set(not autostart_get()),
                                          checked=lambda item: autostart_get()))
        items.append(pystray.MenuItem("Quit (stops phone printing)", lambda icon, item: quit_app()))
        menu = pystray.Menu(*items)
        tray = pystray.Icon("PCPrint", tray_image(), "PC Print - Imranul Hoque Sabbir", menu)
        tray.run_detached()
        return True
    except Exception:
        tray = None
        return False


def argv_paths():
    return [os.path.abspath(a) for a in sys.argv[1:] if not a.startswith("--") and os.path.isfile(a)]


def port_file():
    return os.path.join(CFG_DIR, "port.txt")


def pid_file():
    return os.path.join(CFG_DIR, "pid.txt")


def write_pid():
    """The first window writes who it is and when it started (used to find a stuck first window, see primary_stuck)."""
    try:
        os.makedirs(CFG_DIR, exist_ok=True)
        with open(pid_file(), "w") as fh:
            fh.write("%d,%d" % (os.getpid(), int(time.time())))
    except Exception:
        pass


def read_pid():
    try:
        with open(pid_file()) as fh:
            a, b = fh.read().strip().split(",")
        return int(a), int(b)
    except Exception:
        return None


def primary_stuck():
    """pid of the first window when it does not answer although it is NOT just starting (started more than 45 s ago).
    A window that was closed but whose process never ended looks like this: it keeps the 'one window' lock, so every
    later double click found it, got no answer and nothing opened."""
    info = read_pid()
    if not info or time.time() - info[1] < 45:
        return None
    return info[0]


def kill_if_ours(pid):
    """Ends process `pid` ONLY when it is this very program (same .exe), so a reused pid can never hit another program."""
    if not getattr(sys, "frozen", False):
        return False
    try:
        import ctypes
        from ctypes import wintypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.OpenProcess.restype = wintypes.HANDLE
        k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
        k.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        h = k.OpenProcess(0x1000 | 0x0001, False, pid)       # QUERY_LIMITED_INFORMATION | TERMINATE
        if not h:
            return False
        try:
            buf = ctypes.create_unicode_buffer(1024)
            n = wintypes.DWORD(1024)
            if not k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
                return False
            if os.path.normcase(os.path.abspath(buf.value)) != os.path.normcase(os.path.abspath(sys.executable)):
                return False
            return bool(k.TerminateProcess(h, 1))
        finally:
            k.CloseHandle(h)
    except Exception:
        return False


def is_primary():
    """True for the first launch. Later launches (Windows starts one process per file)
    hand their files to the first window. Uses a Windows mutex, which is reliable
    (two programs can share a TCP port on Windows, so the port is not used for this)."""
    global MUTEX
    try:
        import ctypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateMutexW.restype = ctypes.c_void_p
        k.CloseHandle.argtypes = [ctypes.c_void_p]
        h = k.CreateMutexW(None, False, "Local\\PCPrintSingleWindow")
        if ctypes.get_last_error() == 183:      # 183 = already exists: another process is the first window
            if h:
                k.CloseHandle(h)                # our own handle must not keep the lock alive after that process ends
            return False
        MUTEX = h
        return True
    except Exception:
        return True


def ping(port):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=1) as r:
            return json.load(r).get("app") == "pcprint"
    except Exception:
        return False


def allow_foreground():
    """This (new) process was just started by the user's click, so Windows lets it hand the front to the open window."""
    try:
        import ctypes
        ctypes.windll.user32.AllowSetForegroundWindow(-1)        # ASFW_ANY
    except Exception:
        pass


def forward(paths, tries=60):
    """Send files to the window that is already open (waits until it is ready: tries x 0.5 s)."""
    allow_foreground()
    for _ in range(tries):
        try:
            with open(port_file()) as fh:
                port = int(fh.read().strip())
            if ping(port):
                req = urllib.request.Request(f"http://127.0.0.1:{port}/api/add",
                                             data=json.dumps({"paths": paths}).encode(),
                                             headers={"Content-Type": "application/json"})
                urllib.request.urlopen(req, timeout=5).read()
                return True
        except Exception:
            pass
        time.sleep(0.5)
    return False


RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "PCPrint"


def autostart_get():
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, RUN_NAME)
            return True
    except Exception:
        return False


def autostart_set(on):
    """Start with Windows (current user only, no admin needed). Launched with --startup."""
    import winreg
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
        if on:
            winreg.SetValueEx(k, RUN_NAME, 0, winreg.REG_SZ, f'"{sys.executable}" --startup')
        else:
            try:
                winreg.DeleteValue(k, RUN_NAME)
            except FileNotFoundError:
                pass


def make_send_to():
    """'Send to > PC Print' for many files at once (Windows then starts the app one time)."""
    try:
        folder = os.path.join(os.environ["APPDATA"], "Microsoft", "Windows", "SendTo")
        lnk = os.path.join(folder, "PC Print.lnk")
        if os.path.exists(lnk):
            try:   # the exe was moved? then make the shortcut again
                import win32com.client
                import pythoncom
                pythoncom.CoInitialize()
                try:
                    cur = win32com.client.Dispatch("WScript.Shell").CreateShortCut(lnk).TargetPath
                finally:
                    pythoncom.CoUninitialize()
                if os.path.normcase(cur) == os.path.normcase(sys.executable):
                    return
            except Exception:
                return
        import win32com.client
        import pythoncom
        pythoncom.CoInitialize()
        try:
            sc = win32com.client.Dispatch("WScript.Shell").CreateShortCut(lnk)
            sc.TargetPath = sys.executable
            sc.WorkingDirectory = os.path.dirname(sys.executable)
            sc.save()
        finally:
            pythoncom.CoUninitialize()
    except Exception:
        pass


def register_open_with():
    """Adds 'PC Print' to the right-click > Open with menu (current user only, no admin)."""
    import winreg
    exe = sys.executable
    name = os.path.basename(exe)
    cmd = f'"{exe}" "%1"'

    def open_with_ready():
        try:
            base = r"Software\Classes\Applications" + "\\" + name
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, base + r"\shell\open\command") as k:
                if winreg.QueryValueEx(k, "")[0] != cmd:
                    return False
            for ext in EXTS:
                winreg.CloseKey(winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                               r"Software\Classes" + "\\" + ext + r"\OpenWithList" + "\\" + name))
            return True
        except OSError:
            return False

    if open_with_ready():
        return          # everything is there already: do not touch the registry or bother Explorer on every start

    def setv(path, value_name, value):
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, path) as k:
            winreg.SetValueEx(k, value_name, 0, winreg.REG_SZ, value)

    base = r"Software\Classes\Applications" + "\\" + name
    setv(base, "FriendlyAppName", "PC Print")
    setv(base + r"\shell\open\command", "", f'"{exe}" "%1"')
    for ext in EXTS:
        setv(base + r"\SupportedTypes", ext, "")
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER,
                              r"Software\Classes" + "\\" + ext + r"\OpenWithList" + "\\" + name):
            pass
    try:
        import ctypes
        # SHCNF_FLUSHNOWAIT: do not wait for Explorer (waiting for it could freeze the start for seconds)
        ctypes.windll.shell32.SHChangeNotify(0x08000000, 0x3000, None, None)
    except Exception:
        pass


def unregister_open_with():
    import winreg
    name = os.path.basename(sys.executable)

    def kill(path):
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as k:
                subs = [winreg.EnumKey(k, i) for i in range(winreg.QueryInfoKey(k)[0])]
            for sub in subs:
                kill(path + "\\" + sub)
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, path)
        except Exception:
            pass

    try:
        os.remove(os.path.join(os.environ["APPDATA"], "Microsoft", "Windows", "SendTo", "PC Print.lnk"))
    except Exception:
        pass
    try:
        autostart_set(False)
    except Exception:
        pass
    kill(r"Software\Classes\Applications" + "\\" + name)
    for ext in EXTS:
        kill(r"Software\Classes" + "\\" + ext + r"\OpenWithList" + "\\" + name)


SRV = {"s": None}


def bind(port):
    """Listen on the LAN (phones) + this PC. If the port is busy, fall back to this PC only."""
    old = SRV["s"]
    if old:
        try:
            old.shutdown()
            old.server_close()
        except Exception:
            pass
    try:
        s = make_server("0.0.0.0", port, server.app, threaded=True)
        server.PH["ok"] = True
    except OSError:
        s = make_server("127.0.0.1", 0, server.app, threaded=True)
        server.PH["ok"] = False
    SRV["s"] = s
    server.PH["port"] = s.server_port
    threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        os.makedirs(server.CFG_DIR, exist_ok=True)
        with open(port_file(), "w") as fh:
            fh.write(str(s.server_port))
    except Exception:
        pass
    return s.server_port


def read_port():
    try:
        with open(port_file()) as fh:
            return int(fh.read().strip())
    except Exception:
        return 0


def ui_call(what):
    """Host side: the file / folder dialogs belong to the window, so they are opened by the window process
    (it listens on a small local port and tells us which one in /api/ui/register)."""
    b = server.UIBR
    if not b.get("port"):
        raise RuntimeError("The window is not ready yet")
    req = urllib.request.Request(f"http://127.0.0.1:{b['port']}/{what}", data=b"{}",
                                 headers={"X-Token": UI_TOKEN, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=900) as r:
        return json.load(r)


def ui_main(mode="ui"):
    """The WINDOW process (started with --ui by the main process). It only shows http://127.0.0.1:<port>/ - every piece of data
    (file list, red crosses, settings, phone...) stays in the main process, so closing this process loses nothing that matters,
    and a new window shows the same state again. It ends by itself when the main process is gone."""
    import webview
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    me = os.getpid()
    port = read_port()
    if mode == "qr":
        win = webview.create_window(QR_TITLE, f"http://127.0.0.1:{port}/qr", width=400, height=660, min_size=(340, 480))
    else:
        win = webview.create_window(UI_TITLE, f"http://127.0.0.1:{port}/", width=1120, height=820, min_size=(480, 400))

    def dialog(kind):
        if kind == "pick":
            k = webview.FileDialog.OPEN if hasattr(webview, "FileDialog") else webview.OPEN_DIALOG
            r = win.create_file_dialog(
                k, allow_multiple=True,
                file_types=("PDF and images (*.pdf;*.jpg;*.jpeg;*.png;*.webp;*.bmp;*.gif;*.tif;*.tiff)",))
            return {"paths": list(r or [])}
        k = webview.FileDialog.FOLDER if hasattr(webview, "FileDialog") else webview.FOLDER_DIALOG
        r = win.create_file_dialog(k)
        return {"path": str(list(r)[0]) if r else ""}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            try:
                if self.headers.get("X-Token") != os.environ.get("PCPRINT_UI_TOKEN", "x") or self.path.strip("/") not in ("pick", "pickdir"):
                    self.send_response(403)
                    self.end_headers()
                    return
                body = json.dumps(dialog(self.path.strip("/"))).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except Exception as e:
                try:
                    self.send_response(500)
                    self.end_headers()
                    self.wfile.write(str(e).encode()[:200])
                except Exception:
                    pass

    bridge = ThreadingHTTPServer(("127.0.0.1", 0), H)
    if mode != "qr":
        threading.Thread(target=bridge.serve_forever, daemon=True).start()

    def register():
        for _ in range(60):
            try:
                req = urllib.request.Request(f"http://127.0.0.1:{read_port()}/api/ui/register",
                                             data=json.dumps({"port": bridge.server_port}).encode(),
                                             headers={"Content-Type": "application/json"})
                urllib.request.urlopen(req, timeout=3).read()
                return
            except Exception:
                time.sleep(0.5)

    if mode != "qr":
        threading.Thread(target=register, daemon=True).start()

    def watchdog():
        bad = 0
        while True:
            time.sleep(2)
            p = read_port()
            bad = 0 if (p and ping(p)) else bad + 1
            if bad >= 5:                         # the main process is gone (quit / update / crash): this window has no data source any more
                os._exit(0)

    threading.Thread(target=watchdog, daemon=True).start()

    def on_shown(*a):
        def lift():
            time.sleep(0.3)
            native_front(me, QR_TITLE if mode == "qr" else None)
        threading.Thread(target=lift, daemon=True).start()

    try:
        win.events.shown += on_shown
    except Exception:
        pass

    def note(what):            # tiny log (settings folder, ui_log.txt) - shows where a slow / hanging window loses its time
        try:
            os.makedirs(CFG_DIR, exist_ok=True)
            with open(os.path.join(CFG_DIR, "ui_log.txt"), "a", encoding="utf-8") as fh:
                fh.write("%s  %s  pid %d  %s\n" % (time.strftime("%H:%M:%S"), mode, me, what))
        except Exception:
            pass

    note("window process started")
    for ev, txt in (("shown", "window shown"), ("loaded", "page loaded")):
        try:
            getattr(win.events, ev).__iadd__(lambda *a, t=txt: note(t))
        except Exception:
            pass

    def on_closed(*a):
        t = threading.Timer(5, lambda: os._exit(0))     # never stay behind as a hidden process
        t.daemon = True
        t.start()

    try:
        win.events.closed += on_closed
    except Exception:
        pass
    try:
        webview.start(private_mode=False, storage_path=os.path.join(CFG_DIR, "webview"))
    except TypeError:      # an old pywebview without these options
        webview.start()
    os._exit(0)


def qr_main():
    """The small QR window from the tray icon. Plain tkinter (no browser engine, no .NET): opens almost at once.
    It asks the main process for the link / PIN and draws the QR itself. Raises ImportError if tkinter is missing."""
    import tkinter as tk
    import base64, io
    import qrcode
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)      # sharp text on high-DPI screens
    except Exception:
        pass
    root = tk.Tk()
    root.title(QR_TITLE)
    root.configure(bg="white")
    root.geometry("360x%d" % 520)
    root.minsize(320, 300)
    FG, MUT = "#111827", "#6b7280"
    tk.Label(root, text="Print from your phone", bg="white", fg=FG, font=("Segoe UI", 13, "bold")).pack(pady=(12, 4))

    def block(title):
        box = tk.Frame(root, bg="white")
        tk.Label(box, text=title, bg="white", fg=MUT, font=("Segoe UI", 9, "bold")).pack()
        img = tk.Label(box, bg="white")
        img.pack(pady=4)
        url = tk.Label(box, bg="white", fg=FG, font=("Consolas", 9), wraplength=330)
        url.pack()
        pin = tk.Label(box, bg="white", fg=MUT, font=("Segoe UI", 9))
        pin.pack(pady=(2, 8))
        return {"box": box, "img": img, "url": url, "pin": pin, "last": None, "photo": None}

    lan, net = block("Same Wi-Fi"), block("Internet link")
    lan["box"].pack(fill="x")

    def draw(b, text, pin_text):
        if text and text != b["last"]:
            buf = io.BytesIO()
            qrcode.make(text, box_size=5, border=2).save(buf, "PNG")
            b["photo"] = tk.PhotoImage(data=base64.b64encode(buf.getvalue()))
            b["img"].configure(image=b["photo"])
            b["last"] = text
        b["url"].configure(text=text or "")
        b["pin"].configure(text=pin_text)

    def info():
        port = read_port()
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/phone/info", timeout=2) as r:
            return json.load(r)

    bad = [0]

    def refresh():
        try:
            d = info()
            bad[0] = 0
            if d.get("active"):
                draw(lan, d.get("url"), ("PIN needed: " + str(d.get("pin"))) if d.get("pw_on") else "No PIN")
            else:
                lan["img"].configure(image="")
                lan["last"] = None
                draw(lan, "This port is busy, so the phone link is off.", "")
            n = d.get("net") or {}
            if n.get("state") and n.get("state") != "off":
                net["box"].pack(fill="x")
                if n.get("url"):
                    draw(net, n["url"], ("PIN needed: " + str(d.get("net_pin"))) if d.get("net_pw_on") else "No PIN")
                else:
                    net["img"].configure(image="")
                    net["last"] = None
                    draw(net, n.get("error") or "Making the link...", "")
            else:
                net["box"].pack_forget()
        except Exception:
            bad[0] += 1
            if bad[0] >= 3:                      # the main process is gone (quit / update / crash)
                root.destroy()
                return
        root.after(3000, refresh)

    refresh()
    root.update_idletasks()
    root.geometry("360x%d" % max(300, min(root.winfo_reqheight() + 10, 900)))
    root.lift()
    root.attributes("-topmost", True)
    root.after(400, lambda: root.attributes("-topmost", False))
    root.mainloop()
    os._exit(0)


def main():
    if "--ui" in sys.argv:             # the window process (see ui_main)
        ui_main()
        return
    if "--qr" in sys.argv:             # the small phone-QR window (opened from the tray icon)
        try:
            qr_main()                  # light: plain tkinter window
        except ImportError:
            ui_main("qr")              # no tkinter in this build: the (slower) browser-engine window
        return
    if "--unregister" in sys.argv:
        unregister_open_with()
        return
    paths = argv_paths()

    startup = "--startup" in sys.argv   # started by Windows: open minimized
    if not is_primary():
        if startup:
            return
        if forward(paths, tries=6):                 # a working window answers at once
            return
        pid = primary_stuck()
        recovered = False
        info = read_pid()
        if pid and info and info[0] == pid and kill_if_ours(pid):
            for _ in range(40):                     # the lock is free as soon as the old process is gone
                time.sleep(0.25)
                if is_primary():
                    recovered = True                # this launch is the first window now
                    break
        if not recovered:
            forward(paths)                          # a window that is still starting (or another launch recovered): wait for it
            return
    write_pid()

    global make_server, server, updatemgr
    from werkzeug.serving import make_server
    import server
    import updatemgr

    port = bind(server.ph_cfg()["port"])
    server.HOOKS["rebind"] = bind

    if getattr(sys, "frozen", False):
        # registry + 'Send to' shortcut are not needed to show the window: do them in the background
        def shell_setup():
            try:
                register_open_with()
            except Exception:
                pass
            make_send_to()
        threading.Thread(target=shell_setup, daemon=True).start()
    if paths:
        server.register(paths, sort=True)

    tray_ok = start_tray()
    server.HOOKS["pick"] = lambda: ui_call("pick").get("paths") or []
    server.HOOKS["pickdir"] = lambda: ui_call("pickdir").get("path") or ""
    updatemgr.HOOKS["quit"] = quit_app
    updatemgr.HOOKS["notify"] = notify
    server.HOOKS["front"] = front
    server.HOOKS["traymode_get"] = traymode_get
    server.HOOKS["traymode_set"] = traymode_set
    if getattr(sys, "frozen", False):
        server.HOOKS["autostart_get"] = autostart_get
        server.HOOKS["autostart_set"] = autostart_set
    updatemgr.start()      # auto update: looks for a new build a few seconds after start (if switched on)

    # Started by Windows with the tray icon working: NO window at all, only the tray + the phone server (very little memory).
    # Otherwise (normal start, or no tray icon) the window opens now.
    if not (startup and tray_ok):
        spawn_ui()
    threading.Thread(target=ui_watch, daemon=True).start()

    while not EXIT.wait(1):            # the main process lives on: tray + phone server, with or without a window
        pass

    t = threading.Timer(5, lambda: os._exit(0))        # if one of the steps below hangs, end the process anyway
    t.daemon = True
    t.start()
    kill_ui()
    if tray:
        try:
            tray.stop()
        except Exception:
            pass
    try:
        SRV["s"].shutdown()
    except Exception:
        pass
    server.cleanup()
    os._exit(0)                                         # the lock is released now; nothing may keep the process alive


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, str(e), "PC Print", 0x10)
        except Exception:
            pass
