"""
Roblox Account Manager (Windows).

- Add as many of your own accounts as you want.
- Select one or more and click Launch: each opens in its own Roblox window.
- Multi-instance is built in (it holds Roblox's singleton mutex while open),
  so you don't need the other script running.

Saved logins are encrypted with Windows DPAPI: only your Windows user account
on this PC can decrypt them. Nothing is sent anywhere except to roblox.com.

Run:  python roblox_account_manager.py      (or double-click it)
"""

import base64
import ctypes
import json
import os
import random
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from ctypes import wintypes
from tkinter import filedialog, messagebox, ttk

# ---------------------------------------------------------------- multi-instance
k32 = ctypes.WinDLL("kernel32", use_last_error=True)
k32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
k32.CreateMutexW.restype = wintypes.HANDLE
k32.CreateEventW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
k32.CreateEventW.restype = wintypes.HANDLE
_held = []


def hold_singleton():
    """Create Roblox's singleton objects first so extra clients can start."""
    _held.append(k32.CreateMutexW(None, True, "ROBLOX_singletonMutex"))
    # A mutex (not an event) on the event's name: stops new clients from signaling old ones to quit.
    _held.append(k32.CreateMutexW(None, False, "ROBLOX_singletonEvent"))


# ---------------------------------------------------------------- encryption (DPAPI)
class DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
k32.LocalFree.argtypes = [ctypes.c_void_p]


def _in_blob(data):
    buf = ctypes.create_string_buffer(data, len(data))
    return DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf


def _out_bytes(blob):
    try:
        return ctypes.string_at(blob.pbData, blob.cbData)
    finally:
        k32.LocalFree(ctypes.cast(blob.pbData, ctypes.c_void_p))


def protect(text):
    blob, _buf = _in_blob(text.encode())
    out = DATA_BLOB()
    if not crypt32.CryptProtectData(ctypes.byref(blob), None, None, None, None, 0, ctypes.byref(out)):
        raise ctypes.WinError()
    return base64.b64encode(_out_bytes(out)).decode()


def unprotect(b64):
    blob, _buf = _in_blob(base64.b64decode(b64))
    out = DATA_BLOB()
    if not crypt32.CryptUnprotectData(ctypes.byref(blob), None, None, None, None, 0, ctypes.byref(out)):
        raise ctypes.WinError()
    return _out_bytes(out).decode()


# ---------------------------------------------------------------- storage
DATA_DIR = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "RobloxAccountManager")
DATA_FILE = os.path.join(DATA_DIR, "accounts.json")


def load():
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"place_id": "", "accounts": []}


def save(data):
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


# ---------------------------------------------------------------- Roblox web calls
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36"


def http(method, url, cookie=None, csrf=None, body=None):
    headers = {"User-Agent": UA, "Referer": "https://www.roblox.com/", "Content-Type": "application/json"}
    if cookie:
        headers["Cookie"] = f".ROBLOSECURITY={cookie}"
    if csrf:
        headers["X-CSRF-TOKEN"] = csrf
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()


def clean_cookie(raw):
    return raw.strip().strip('"').strip("'").replace("\n", "").replace(" ", "")


def get_username(cookie):
    status, _h, body = http("GET", "https://users.roblox.com/v1/users/authenticated", cookie)
    if status != 200:
        return None
    return json.loads(body).get("name")


def get_ticket(cookie):
    url = "https://auth.roblox.com/v1/authentication-ticket"
    status, headers, _ = http("POST", url, cookie, None, b"{}")
    csrf = headers.get("x-csrf-token")
    if status == 403 and csrf:
        status, headers, _ = http("POST", url, cookie, csrf, b"{}")
    ticket = headers.get("rbx-authentication-ticket")
    if not ticket:
        raise RuntimeError("Roblox didn't give a login ticket. The saved login may have expired.")
    return ticket


def launch(cookie, place_id):
    ticket = get_ticket(cookie)
    tracker = random.randint(10**10, 10**11 - 1)
    launcher = (
        "https://assetgame.roblox.com/game/PlaceLauncher.ashx?request=RequestGame"
        f"&browserTrackerId={tracker}&placeId={place_id}&isPlayTogetherGame=false"
    )
    uri = (
        f"roblox-player:1+launchmode:play+gameinfo:{ticket}+launchtime:{int(time.time() * 1000)}"
        f"+placelauncherurl:{urllib.parse.quote(launcher, safe='')}+browsertrackerid:{tracker}"
        "+robloxLocale:en_us+gameLocale:en_us+channel:+LaunchExp:InApp"
    )
    os.startfile(uri)


# ---------------------------------------------------------------- game search
def get_json(url):
    status, _h, body = http("GET", url)
    if status != 200:
        raise RuntimeError(f"Roblox returned error {status}. Wait a moment and try again.")
    return json.loads(body)


def search_games(query):
    q = urllib.parse.urlencode({"searchQuery": query, "sessionId": str(uuid.uuid4()), "pageType": "all"})
    data = get_json(f"https://apis.roblox.com/search-api/omni-search?{q}")
    games = []
    for group in data.get("searchResults", []):
        for g in group.get("contents", []):
            if g.get("rootPlaceId") and g.get("universeId"):
                games.append({"place": str(g["rootPlaceId"]), "universe": g["universeId"],
                              "name": g.get("name", "Unknown"), "playing": g.get("playerCount", 0)})
    return games[:20]


def get_icons(games):
    ids = ",".join(str(g["universe"]) for g in games)
    url = ("https://thumbnails.roblox.com/v1/games/icons?"
           f"universeIds={ids}&size=128x128&format=Png&isCircular=false")
    for attempt in range(3):
        items = get_json(url).get("data", [])
        if not any(i.get("state") == "Pending" for i in items):
            break
        time.sleep(1)  # Roblox is still making some thumbnails
    return download({i["targetId"]: i["imageUrl"] for i in items if i.get("imageUrl")})


def download(urls):
    """Fetch many pictures at once. {key: url} -> {key: base64 PNG}."""
    def one(pair):
        try:
            status, _h, png = http("GET", pair[1])
        except OSError:
            return pair[0], None
        return pair[0], base64.b64encode(png).decode() if status == 200 else None

    with ThreadPoolExecutor(10) as pool:
        return {k: v for k, v in pool.map(one, urls.items()) if v}


def get_avatars(names):
    body = json.dumps({"usernames": names, "excludeBannedUsers": False}).encode()
    status, _h, raw = http("POST", "https://users.roblox.com/v1/usernames/users", body=body)
    if status != 200:
        return {}
    ids = {u["id"]: u["requestedUsername"] for u in json.loads(raw).get("data", [])}
    if not ids:
        return {}
    items = get_json("https://thumbnails.roblox.com/v1/users/avatar-headshot?userIds="
                     f"{','.join(map(str, ids))}&size=48x48&format=Png&isCircular=true").get("data", [])
    return download({ids[i["targetId"]]: i["imageUrl"] for i in items if i.get("imageUrl")})


def continue_games(cookie):
    """The signed-in account's Continue row from the Roblox home page."""
    url = "https://apis.roblox.com/discovery-api/omni-recommendation"
    body = json.dumps({"pageType": "Home", "sessionId": str(uuid.uuid4())}).encode()
    status, headers, raw = http("POST", url, cookie, None, body)
    if status == 403 and headers.get("x-csrf-token"):
        status, headers, raw = http("POST", url, cookie, headers.get("x-csrf-token"), body)
    if status != 200:
        raise RuntimeError(f"Roblox returned error {status}")
    ids = []
    for sort in json.loads(raw).get("sorts", []):
        if sort.get("topic") in ("Continue", "Continue Playing"):
            ids = [r["contentId"] for r in sort.get("recommendationList", [])
                   if r.get("contentType") == "Game"][:20]
    if not ids:
        return []
    joined = ",".join(str(i) for i in ids)
    status, _h, raw = http("GET", f"https://games.roblox.com/v1/games?universeIds={joined}", cookie)
    if status != 200:
        raise RuntimeError(f"Roblox returned error {status}")
    found = {g["id"]: g for g in json.loads(raw).get("data", [])}
    return [{"place": str(found[i]["rootPlaceId"]), "universe": i, "name": found[i]["name"],
             "playing": found[i].get("playing", 0)} for i in ids if i in found]


# ---------------------------------------------------------------- themes
THEMES = {
    "Dark": dict(bg="#121215", panel="#191b1f", field="#272930", text="#f7f7f8", muted="#a4a7ae", accent="#335fff"),
    "Light": dict(bg="#f2f4f5", panel="#ffffff", field="#e3e5e8", text="#202227", muted="#606162", accent="#335fff"),
}


def read_theme(path):
    with open(path, encoding="utf-8-sig") as f:
        theme = json.load(f)
    for key in THEMES["Dark"]:
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", str(theme.get(key, ""))):
            raise ValueError(f'"{key}" needs a colour like "#335fff".')
    return {key: theme[key] for key in THEMES["Dark"]}


def title_bar(win):
    """Match the Windows title bar to the theme (Windows 10/11)."""
    try:
        win.update_idletasks()
        user32 = ctypes.WinDLL("user32")
        user32.GetParent.argtypes, user32.GetParent.restype = [wintypes.HWND], wintypes.HWND
        dark = ctypes.c_int(sum(int(BG[i:i + 2], 16) for i in (1, 3, 5)) < 384)
        dwm = ctypes.WinDLL("dwmapi")
        dwm.DwmSetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        dwm.DwmSetWindowAttribute(user32.GetParent(win.winfo_id()), 20, ctypes.byref(dark), 4)
    except Exception:
        pass


# ---------------------------------------------------------------- updates
SCRIPT = os.path.abspath(__file__)
UPDATE_FILE = os.path.join(os.path.dirname(SCRIPT), "update_url.txt")
UPDATE_PREFIX = "https://raw.githubusercontent.com/"


def fetch_update():
    """Return the new script if the one on GitHub differs, otherwise None."""
    with open(UPDATE_FILE, encoding="utf-8-sig") as f:
        url = f.read().strip()
    if not url.startswith(UPDATE_PREFIX):
        raise ValueError("update_url.txt must hold a raw.githubusercontent.com link.")
    with urllib.request.urlopen(url, timeout=20) as r:
        new = r.read().replace(b"\r\n", b"\n")
    with open(SCRIPT, "rb") as f:
        old = f.read().replace(b"\r\n", b"\n")
    if new == old:
        return None
    if b"Roblox Account Manager" not in new:
        raise ValueError("That link isn't this program.")
    compile(new, SCRIPT, "exec")  # refuse a broken file
    return new


# ---------------------------------------------------------------- UI
BG, PANEL, FIELD, TEXT, MUTED, BLUE = "#121215", "#191b1f", "#272930", "#f7f7f8", "#a4a7ae", "#335fff"
TILE_W, TILE_H = 144, 196
FONT = "Segoe UI"  # Roblox's own font isn't installed on Windows


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Roblox Account Manager")
        self.geometry("960x620")
        self.minsize(720, 460)
        self.data = load()
        self.games, self.images, self.search_no = [], {}, 0
        self.avatars, self.cache, self.chosen = {}, {}, None
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.build()
        if os.path.exists(UPDATE_FILE):
            self.after(1500, lambda: self.check_update(quiet=True))

    def build(self):
        global BG, PANEL, FIELD, TEXT, MUTED, BLUE
        themes = dict(THEMES, **self.data.get("custom_themes", {}))
        name = self.data.get("theme", "Dark")
        t = themes.get(name, THEMES["Dark"])
        BG, PANEL, FIELD, TEXT, MUTED, BLUE = (t[k] for k in ("bg", "panel", "field", "text", "muted", "accent"))
        for child in self.winfo_children():
            child.destroy()
        self.configure(bg=BG)
        self.style_widgets()
        title_bar(self)

        self.status = tk.StringVar(value="Search for a game, pick your accounts, then launch.")
        bottom = tk.Frame(self, bg=PANEL, padx=16, pady=12)
        bottom.pack(side="bottom", fill="x")
        self.button(bottom, "Launch", self.launch_selected, BLUE, "white").pack(side="right")
        tk.Label(bottom, textvariable=self.status, bg=PANEL, fg=MUTED, anchor="w",
                 font=(FONT, 10)).pack(side="left", fill="x", expand=True)

        left = tk.Frame(self, bg=PANEL, padx=12, pady=14, width=240)
        left.pack(side="left", fill="y")
        left.pack_propagate(False)
        tools = tk.Frame(left, bg=PANEL)
        tools.pack(side="bottom", fill="x", pady=(10, 0))
        choice = tk.StringVar(value=name if name in themes else "Dark")
        menu = tk.OptionMenu(tools, choice, *themes, command=self.set_theme)
        menu.configure(bg=FIELD, fg=TEXT, activebackground=BLUE, activeforeground="white",
                       relief="flat", highlightthickness=0, font=(FONT, 10))
        menu["menu"].configure(bg=FIELD, fg=TEXT)
        menu.pack(fill="x")
        self.button(tools, "Load theme file", self.load_theme).pack(fill="x", pady=6)
        self.button(tools, "Check for updates", self.check_update).pack(fill="x")
        tk.Label(left, text="Accounts", bg=PANEL, fg=TEXT, font=(FONT, 15, "bold")).pack(anchor="w", pady=(0, 8))
        row = tk.Frame(left, bg=PANEL)
        row.pack(side="bottom", fill="x", pady=(8, 0))
        self.button(row, "Add account", self.add_dialog).pack(side="left")
        self.button(row, "Remove", self.remove).pack(side="right")
        self.tree = ttk.Treeview(left, show="tree", selectmode="extended")
        self.tree.pack(fill="both", expand=True)
        tk.Label(left, text="Ctrl+click to pick several", bg=PANEL, fg=MUTED,
                 font=(FONT, 9)).pack(anchor="w")

        right = tk.Frame(self, bg=BG, padx=16, pady=16)
        right.pack(side="left", fill="both", expand=True)
        self.title_text = tk.StringVar(value="Continue")
        tk.Label(right, textvariable=self.title_text, bg=BG, fg=TEXT,
                 font=(FONT, 15, "bold")).pack(anchor="w", pady=(0, 8))
        bar = tk.Frame(right, bg=BG)
        bar.pack(fill="x", pady=(0, 8))
        self.query = tk.StringVar()
        entry = self.entry(bar, self.query)
        entry.pack(side="left", fill="x", expand=True, ipady=6, padx=(0, 8))
        entry.bind("<Return>", lambda _e: self.search())
        self.button(bar, "Search", self.search).pack(side="right")
        grid = tk.Frame(right, bg=BG)
        grid.pack(fill="both", expand=True)
        self.results = tk.Canvas(grid, bg=BG, highlightthickness=0, yscrollincrement=20)
        scroll = ttk.Scrollbar(grid, orient="vertical", command=self.results.yview)
        self.results.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.results.pack(side="left", fill="both", expand=True)
        self.results.bind("<Configure>", lambda _e: self.draw())
        self.results.bind("<Button-1>", self.pick_game)
        self.bind_all("<MouseWheel>", self.wheel)

        row = tk.Frame(right, bg=BG)
        row.pack(fill="x", pady=(8, 0))
        tk.Label(row, text="Place ID", bg=BG, fg=MUTED, font=(FONT, 10)).pack(side="left")
        self.place = tk.StringVar(value=self.data.get("place_id", ""))
        self.entry(row, self.place, width=18).pack(side="left", padx=8, ipady=3)

        self.refresh()
        entry.focus_set()
        self.tree.bind("<<TreeviewSelect>>", lambda _e: self.show_continue())
        self.query.trace_add("write", lambda *_: self.show_continue())  # box cleared
        self.after(100, self.show_continue)

    # ---- look
    def style_widgets(self):
        s = ttk.Style(self)
        s.theme_use("clam")
        for name, height in (("Treeview", 56),):
            s.configure(name, background=PANEL, fieldbackground=PANEL, foreground=TEXT,
                        rowheight=height, borderwidth=0, font=(FONT, 10))
            s.layout(name, [("Treeview.treearea", {"sticky": "nswe"})])  # no border
            s.map(name, background=[("selected", FIELD)], foreground=[("selected", TEXT)])

    def heading(self, parent, text):
        tk.Label(parent, text=text, bg=BG, fg=TEXT, font=(FONT, 15, "bold")).pack(anchor="w", pady=(0, 8))

    def button(self, parent, text, command, color=None, fg=None):
        return tk.Button(parent, text=text, command=command, bg=color or FIELD, fg=fg or TEXT, relief="flat", bd=0,
                         activebackground=BLUE, activeforeground="white", font=(FONT, 10, "bold"),
                         padx=18, pady=6, cursor="hand2")

    def entry(self, parent, var, **kw):
        return tk.Entry(parent, textvariable=var, bg=FIELD, fg=TEXT, insertbackground=TEXT,
                        relief="flat", font=(FONT, 11), **kw)

    # ---- themes and updates
    def set_theme(self, name):
        self.persist()
        self.data["theme"] = str(name)
        save(self.data)
        self.build()

    def load_theme(self):
        path = filedialog.askopenfilename(filetypes=[("Theme file", "*.json")])
        if not path:
            return
        try:
            theme = read_theme(path)
        except (OSError, ValueError, AttributeError) as e:
            messagebox.showerror("Theme not loaded", str(e))
            return
        name = os.path.splitext(os.path.basename(path))[0]
        if name in THEMES:
            name += " (custom)"
        self.data.setdefault("custom_themes", {})[name] = theme
        self.set_theme(name)

    def check_update(self, quiet=False):
        if not os.path.exists(UPDATE_FILE):
            messagebox.showinfo("Updates", "Put your raw GitHub link in update_url.txt next to this script.")
            return

        def worker():
            try:
                new, error = fetch_update(), None
            except Exception as e:
                new, error = None, str(e)
            self.after(0, lambda: self.finish_update(new, error, quiet))

        threading.Thread(target=worker, daemon=True).start()

    def finish_update(self, new, error, quiet):
        if new is None:
            if not quiet:
                messagebox.showinfo("Updates", error or "You're up to date.")
            return
        if not messagebox.askyesno("Update found", "Your GitHub file is different. Install it and restart?"):
            return
        self.persist()
        try:
            with open(SCRIPT, "rb") as f:
                old = f.read()
            with open(SCRIPT + ".bak", "wb") as f:
                f.write(old)
            with open(SCRIPT, "wb") as f:
                f.write(new)
        except OSError as e:
            messagebox.showerror("Update failed", str(e))
            return
        subprocess.Popen([sys.executable, SCRIPT])
        self.destroy()

    # ---- games
    def show_continue(self):
        if self.query.get().strip():
            return
        self.title_text.set("Continue")
        self.results.yview_moveto(0)
        self.search_no += 1
        sel = self.tree.selection()
        accounts = self.data["accounts"]
        if not accounts:
            self.games = []
            self.draw()
            self.status.set("Add an account to see its Continue list.")
            return
        acc = accounts[int(sel[0]) if sel else 0]
        saved = self.cache.get(acc["name"])
        if saved and time.time() - saved[0] < 60:  # reuse for a minute
            self.show_games(saved[1], self.search_no)
            self._later_icons(saved[1], self.search_no)
            return
        self.games = []
        self.draw()
        self.status.set(f"Loading {acc['name']}'s Continue list...")
        threading.Thread(target=self._continue_worker, args=(acc, self.search_no), daemon=True).start()

    def _continue_worker(self, acc, number):
        try:
            games = continue_games(unprotect(acc["cookie"]))
        except Exception as e:
            games, error = [], f"Couldn't load Continue: {e}"
        else:
            error = None if games else "No Continue games found. Search for one instead."
            self.cache[acc["name"]] = (time.time(), games)
        self.after(0, lambda: self.show_games(games, number))
        if error:
            self.after(0, lambda: number == self.search_no and self.status.set(error))
        else:
            self._load_icons(games, number)

    def _later_icons(self, games, number):
        threading.Thread(target=self._load_icons, args=(games, number), daemon=True).start()

    def _load_icons(self, games, number):
        try:
            missing = [g for g in games if g["universe"] not in self.images]
            icons = get_icons(missing) if missing else {}
            self.after(0, lambda: self.show_icons(icons, number))
        except Exception as e:
            self.set_status(f"Icons didn't load: {e}")

    def search(self):
        query = self.query.get().strip()
        if not query:
            return
        self.title_text.set("Search results")
        self.search_no += 1
        self.status.set(f"Searching for {query}...")
        threading.Thread(target=self._search_worker, args=(query, self.search_no), daemon=True).start()

    def _search_worker(self, query, number):
        try:
            games = search_games(query)
        except Exception as e:
            self.set_status(f"Search failed: {e}")
            return
        self.after(0, lambda: self.show_games(games, number))
        self._load_icons(games, number)

    def show_games(self, games, number):
        if number != self.search_no:
            return
        self.games = games
        self.results.yview_moveto(0)
        self.draw()
        self.status.set("Click a game to choose it." if games else "No games found. Try another name.")

    def show_icons(self, icons, number):
        self.images.update({u: tk.PhotoImage(data=d) for u, d in icons.items()})
        if number == self.search_no:
            self.draw()

    def draw(self):
        c = self.results
        c.delete("all")
        columns = max(1, c.winfo_width() // TILE_W)
        for i, g in enumerate(self.games):
            x, y = (i % columns) * TILE_W + 4, (i // columns) * TILE_H + 4
            outline = BLUE if g["place"] == self.chosen else BG
            c.create_rectangle(x, y, x + 136, y + 188, outline=outline, width=3)
            c.create_rectangle(x + 4, y + 4, x + 132, y + 132, fill=FIELD, width=0)
            if g["universe"] in self.images:
                c.create_image(x + 4, y + 4, anchor="nw", image=self.images[g["universe"]])
            name = g["name"] if len(g["name"]) <= 32 else g["name"][:30] + "..."
            c.create_text(x + 4, y + 136, anchor="nw", text=name, width=128, fill=TEXT, font=(FONT, 9, "bold"))
            c.create_text(x + 4, y + 172, anchor="nw", text=f"{g['playing']:,} playing", fill=MUTED, font=(FONT, 8))
        rows = -(-len(self.games) // columns)
        c.configure(scrollregion=(0, 0, columns * TILE_W, max(rows * TILE_H + 8, c.winfo_height())))

    def pick_game(self, event):
        x, y = self.results.canvasx(event.x), self.results.canvasy(event.y)
        columns = max(1, self.results.winfo_width() // TILE_W)
        column, i = int(x // TILE_W), int(y // TILE_H) * columns + int(x // TILE_W)
        if 0 <= column < columns and 0 <= i < len(self.games):
            game = self.games[i]
            self.chosen = game["place"]
            self.place.set(game["place"])
            self.status.set(f"Chosen: {game['name']}")
            self.draw()

    def wheel(self, event):
        if event.widget is self.results:
            self.results.yview_scroll(-3 if event.delta > 0 else 3, "units")

    def refresh(self):
        self.tree.delete(*self.tree.get_children())
        for i, acc in enumerate(self.data["accounts"]):
            self.tree.insert("", "end", iid=str(i), text=f"  {acc['name']}",
                             image=self.avatars.get(acc["name"], ""))
        names = [a["name"] for a in self.data["accounts"] if a["name"] not in self.avatars]
        if names:
            threading.Thread(target=self._avatar_worker, args=(names,), daemon=True).start()

    def _avatar_worker(self, names):
        try:
            found = get_avatars(names)
        except Exception as e:
            self.set_status(f"Profile pictures didn't load: {e}")
            return
        self.after(0, lambda: self.show_avatars(found))

    def show_avatars(self, found):
        self.avatars.update({n: tk.PhotoImage(data=d) for n, d in found.items()})
        for i, acc in enumerate(self.data["accounts"]):  # keeps the current selection
            if acc["name"] in self.avatars:
                self.tree.item(str(i), image=self.avatars[acc["name"]])

    def set_status(self, text):
        self.after(0, lambda: self.status.set(text))

    def persist(self):
        self.data["place_id"] = self.place.get().strip()
        save(self.data)

    def on_close(self):
        self.persist()
        self.destroy()

    # ---- add / remove
    def add_dialog(self):
        win = tk.Toplevel(self)
        win.title("Add account")
        win.geometry("480x310")
        win.configure(bg=BG)
        title_bar(win)
        win.transient(self)
        win.grab_set()
        pad = tk.Frame(win, bg=BG, padx=16, pady=16)
        pad.pack(fill="both", expand=True)
        tk.Label(
            pad, bg=BG, fg=TEXT, font=(FONT, 10),
            justify="left",
            text=(
                "Roblox blocks password logins from other programs (captcha / 2-step),\n"
                "so this uses your logged-in session cookie instead:\n\n"
                "1. Log in to the account at roblox.com in your browser.\n"
                "2. Press F12 > Application tab > Cookies > roblox.com.\n"
                "3. Copy the value of .ROBLOSECURITY and paste it below.\n\n"
                "Never share this value with anyone. It gives full access to the account."
            ),
        ).pack(anchor="w")
        cookie = tk.StringVar()
        entry = self.entry(pad, cookie, show="*")
        entry.pack(fill="x", pady=10, ipady=5)
        entry.focus_set()
        msg = tk.StringVar()
        tk.Label(pad, textvariable=msg, bg=BG, fg="#f0525f").pack(anchor="w")

        def done():
            c = clean_cookie(cookie.get())
            if not c:
                return
            msg.set("Checking...")
            win.update_idletasks()
            try:
                name = get_username(c)
            except Exception as e:
                msg.set(f"Couldn't reach Roblox: {e}")
                return
            if not name:
                msg.set("That cookie didn't work. Make sure you copied the whole value.")
                return
            self.data["accounts"] = [a for a in self.data["accounts"] if a["name"] != name]
            self.data["accounts"].append({"name": name, "cookie": protect(c)})
            self.persist()
            self.refresh()
            win.destroy()
            self.show_continue()

        self.button(pad, "Add", done, BLUE, "white").pack(anchor="e")
        win.bind("<Return>", lambda _e: done())

    def remove(self):
        sel = [int(i) for i in self.tree.selection()]
        if not sel:
            return
        if messagebox.askyesno("Remove", f"Remove {len(sel)} account(s) from this program?"):
            self.data["accounts"] = [a for i, a in enumerate(self.data["accounts"]) if i not in sel]
            self.persist()
            self.refresh()
            self.show_continue()

    # ---- launch
    def launch_selected(self):
        sel = [int(i) for i in self.tree.selection()]
        place = self.place.get().strip()
        if not sel:
            messagebox.showinfo("Launch", "Select at least one account first.")
            return
        if not place.isdigit():
            messagebox.showinfo("Launch", "Enter the game's Place ID (the number in its roblox.com URL).")
            return
        self.persist()
        accounts = [self.data["accounts"][i] for i in sel]
        threading.Thread(target=self._launch_worker, args=(accounts, place), daemon=True).start()

    def _launch_worker(self, accounts, place):
        for n, acc in enumerate(accounts):
            self.set_status(f"Launching {acc['name']}...")
            try:
                launch(unprotect(acc["cookie"]), place)
                self.set_status(f"Launched {acc['name']}.")
            except Exception as e:
                self.set_status(f"{acc['name']}: {e}")
                self.after(0, lambda m=str(e), a=acc["name"]: messagebox.showerror("Launch failed", f"{a}\n\n{m}"))
            if n < len(accounts) - 1:
                time.sleep(6)  # let each client start before the next
        self.set_status("Done. Keep this window open while you play.")


if __name__ == "__main__":
    hold_singleton()
    try:  # also close the singleton event in Roblox windows that are already open
        from roblox_multi_instance import start_watcher
        start_watcher()
    except Exception:
        pass  # keep roblox_multi_instance.py in the same folder to enable this
    App().mainloop()
