from __future__ import annotations

import csv
import difflib
import json
import os
import queue
import re
import time
import threading
import unicodedata
import zipfile
from concurrent.futures import Future, TimeoutError as FutureTimeoutError
from dataclasses import dataclass, field
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
import tkinter as tk
import xml.etree.ElementTree as ET

APP_TITLE = "Apple Music 歌单助手"
API_HOST = "https://amp-api.music.apple.com"
NS_MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
NS_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
NS_PKG_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"

MUSICKIT_STATUS_JS = """() => {
  try {
    const m = window.MusicKit;
    if (!m) return {loaded:false, authorized:false};
    const i = m.getInstance();
    return {loaded:true, authorized:!!i.isAuthorized, storefront:i.storefrontId||''};
  } catch (e) { return {loaded:false, authorized:false, error:String(e)}; }
}"""

API_FETCH_JS = """async ({method, path, params, payload}) => {
  const inst = window.MusicKit && window.MusicKit.getInstance();
  if (!inst || !inst.api || !inst.api.client) throw new Error('MusicKit 会话尚未准备好');
  const c = inst.api.client;
  if (!c.mediaUserToken) throw new Error('Apple Music 用户授权已失效，请重新登录');
  const headers = {
    'Authorization': 'Bearer ' + c.developerToken,
    'Music-User-Token': c.mediaUserToken
  };
  const apiPath = path.startsWith('/v1/') ? path : '/v1' + path;
  const url = new URL(path.startsWith('https://') ? path : 'https://amp-api.music.apple.com' + apiPath);
  if (params) for (const [key, value] of Object.entries(params)) url.searchParams.set(key, String(value));
  const options = {method, headers, credentials:'omit'};
  if (payload !== null && payload !== undefined) {
    headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify(payload);
  }
  let response;
  try {
    response = await fetch(url.toString(), options);
  } catch (e) {
    throw new Error('Apple Music API 请求失败 ' + method + ' ' + url.pathname + ': ' + (e && e.message ? e.message : String(e)));
  }
  const text = await response.text();
  let data = null;
  try { data = JSON.parse(text); } catch (e) {}
  return {status:response.status, json:data, text:text.slice(0,800)};
}"""


@dataclass
class SongInput:
    title: str
    artist: str = ""
    album: str = ""
    raw: str = ""
    candidates: list[dict] = field(default_factory=list)
    chosen: dict | None = None
    score: float = 0.0
    status: str = "待匹配"


def clean_cell(value: object) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def normalize(value: str) -> str:
    value = unicodedata.normalize("NFKC", value or "").casefold()
    value = re.sub(r"\([^)]*\)|\[[^]]*\]|【[^】]*】|（[^）]*）", " ", value)
    value = re.sub(r"\b(feat(?:uring)?|ft)\.?\b.*$", " ", value)
    return "".join(ch for ch in value if ch.isalnum())


def similarity(a: str, b: str) -> float:
    na, nb = normalize(a), normalize(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    return difflib.SequenceMatcher(None, na, nb).ratio()


def safe_error_summary(error: str, limit: int = 180) -> str:
    """Keep useful API diagnostics visible without exposing credential-like values."""
    message = re.sub(r"\s+", " ", str(error or "未知错误")).strip()
    message = re.sub(
        r"(?i)\b(authorization|music-user-token|developerToken)\s*[:=]\s*(?:bearer\s+)?[^\s,;]+",
        r"\1=[已隐藏]",
        message,
    )
    message = re.sub(r"(?i)bearer\s+[A-Za-z0-9._~+/-]+=*", "Bearer [已隐藏]", message)
    return message[:limit]


def strip_prefix(line: str) -> str:
    line = clean_cell(line)
    line = re.sub(r"^\s*(?:[-*•‣▪]+\s*|\(?\d{1,3}\)?[.)、．]\s*)", "", line)
    line = re.sub(r"\s+(?:\d{1,2}:\d{2}|\d{1,2}:\d{2}:\d{2})\s*$", "", line)
    return line.strip(" \t\r\n\"'“”‘’")


def parse_text(text: str) -> list[SongInput]:
    items: list[SongInput] = []
    for rawline in (text or "").splitlines():
        line = strip_prefix(rawline)
        if not line or line.startswith("http://") or line.startswith("https://"):
            continue
        # Ignore common headings while leaving most lines available as title-only queries.
        if normalize(line) in {"playlist", "歌单", "歌曲", "曲目", "tracklist"}:
            continue
        # Structured separators are deliberately broad. A line with no clear separator
        # remains a valid title-only search instead of being rejected.
        parts = re.split(r"\s*—\s*|\s*–\s*|\s*／\s*|\s*/\s*|\s*｜\s*|\s*\|\s*|\s+-\s+|\t+|\s*；\s*", line, maxsplit=1)
        if len(parts) == 2 and all(clean_cell(p) for p in parts):
            left, right = map(clean_cell, parts)
            # Most playlists use Title - Artist. Recognize explicit artist-first hints.
            if re.search(r"\b(?:artist|歌手|演唱)\s*[:：]", left, re.I):
                artist = re.sub(r"^.*?[:：]\s*", "", left)
                title = re.sub(r"^(?:title|song|曲名|歌名)\s*[:：]\s*", "", right, flags=re.I)
            elif re.search(r"\b(?:title|song|曲名|歌名)\s*[:：]", left, re.I):
                title = re.sub(r"^.*?[:：]\s*", "", left)
                artist = re.sub(r"^(?:artist|歌手|演唱者|演唱)\s*[:：]\s*", "", right, flags=re.I)
            else:
                title, artist = left, right
            items.append(SongInput(title=title, artist=artist, raw=line))
        else:
            # Also accept “Title (Artist)” and “Title（Artist）”.
            m = re.match(r"^(.*?)\s*[（(]\s*([^()（）]{1,80})\s*[）)]\s*$", line)
            if m and (len(m.group(1)) > 1):
                items.append(SongInput(title=clean_cell(m.group(1)), artist=clean_cell(m.group(2)), raw=line))
            else:
                items.append(SongInput(title=line, raw=line))
    return items


def read_xlsx(path: Path) -> list[SongInput]:
    """Read the first worksheet with the standard library, so xlsx needs no add-on."""
    with zipfile.ZipFile(path) as zf:
        names = set(zf.namelist())
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in root.findall(f"{NS_MAIN}si"):
                shared.append("".join(t.text or "" for t in si.iter(f"{NS_MAIN}t")))
        workbook = ET.fromstring(zf.read("xl/workbook.xml"))
        rels = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
        relation_map = {r.attrib["Id"]: r.attrib["Target"] for r in rels.findall(f"{NS_PKG_REL}Relationship")}
        sheet = workbook.find(f"{NS_MAIN}sheets/{NS_MAIN}sheet")
        if sheet is None:
            return []
        rel_id = sheet.attrib.get(f"{NS_REL}id", "")
        target = relation_map.get(rel_id, "worksheets/sheet1.xml")
        sheet_path = target.lstrip("/") if target.startswith("/") else "xl/" + target.lstrip("./")
        # Normalize relative targets such as ../worksheets/sheet1.xml.
        from posixpath import normpath
        sheet_path = normpath(sheet_path)
        if sheet_path not in names:
            sheet_path = "xl/worksheets/sheet1.xml"
        root = ET.fromstring(zf.read(sheet_path))
        rows: list[list[str]] = []
        for row in root.findall(f".//{NS_MAIN}sheetData/{NS_MAIN}row"):
            cells: dict[int, str] = {}
            for cell in row.findall(f"{NS_MAIN}c"):
                ref = cell.attrib.get("r", "A1")
                col_num = 0
                for c in re.match(r"[A-Z]+", ref, re.I).group(0).upper():
                    col_num = col_num * 26 + ord(c) - 64
                col_num -= 1
                typ = cell.attrib.get("t", "")
                if typ == "inlineStr":
                    val = "".join(t.text or "" for t in cell.iter(f"{NS_MAIN}t"))
                else:
                    v = cell.find(f"{NS_MAIN}v")
                    val = v.text or "" if v is not None else ""
                    if typ == "s" and val:
                        val = shared[int(val)]
                cells[col_num] = clean_cell(val)
            if cells:
                rows.append([cells.get(i, "") for i in range(max(cells) + 1)])
        if not rows:
            return []
        aliases = {
            "title": {"title", "song", "track", "name", "曲名", "歌名", "歌曲", "歌曲名", "曲目", "音乐"},
            "artist": {"artist", "artists", "singer", "performer", "歌手", "演唱者", "艺人", "表演者"},
            "album": {"album", "专辑", "唱片"},
        }
        header_index = None
        mapping: dict[str, int] = {}
        for ri, row in enumerate(rows[:10]):
            found = {}
            for ci, value in enumerate(row):
                key = normalize(value)
                for field_name, words in aliases.items():
                    if key in {normalize(w) for w in words}:
                        found[field_name] = ci
            if "title" in found:
                header_index, mapping = ri, found
                break
        result: list[SongInput] = []
        data_rows = rows[header_index + 1:] if header_index is not None else rows
        for row in data_rows:
            if header_index is not None:
                title = clean_cell(row[mapping["title"]]) if mapping["title"] < len(row) else ""
                artist = clean_cell(row[mapping["artist"]]) if mapping.get("artist", -1) < len(row) and mapping.get("artist", -1) >= 0 else ""
                album = clean_cell(row[mapping["album"]]) if mapping.get("album", -1) < len(row) and mapping.get("album", -1) >= 0 else ""
                if title:
                    result.append(SongInput(title=title, artist=artist, album=album, raw=" | ".join(x for x in row if x)))
            else:
                values = [x for x in row if x]
                if values:
                    # Feed the entire row through the permissive text parser.
                    result.extend(parse_text(" - ".join(values)))
        return result


def load_playlist_file(path: Path) -> list[SongInput]:
    suffix = path.suffix.lower()
    if suffix == ".xlsx":
        return read_xlsx(path)
    if suffix in {".txt", ".md", ".log"}:
        return parse_text(path.read_text(encoding="utf-8-sig"))
    if suffix == ".csv":
        with path.open("r", encoding="utf-8-sig", newline="") as f:
            rows = list(csv.reader(f))
        if not rows:
            return []
        aliases = {
            "title": {"title", "song", "track", "name", "曲名", "歌名", "歌曲", "歌曲名", "曲目"},
            "artist": {"artist", "singer", "performer", "歌手", "演唱者", "艺人"},
            "album": {"album", "专辑"},
        }
        mapping = {}
        for i, val in enumerate(rows[0]):
            for k, vals in aliases.items():
                if normalize(val) in {normalize(v) for v in vals}:
                    mapping[k] = i
        if "title" in mapping:
            out = []
            for row in rows[1:]:
                title = clean_cell(row[mapping["title"]]) if mapping["title"] < len(row) else ""
                if title:
                    ai = mapping.get("artist", -1)
                    al = mapping.get("album", -1)
                    out.append(SongInput(title, clean_cell(row[ai]) if 0 <= ai < len(row) else "", clean_cell(row[al]) if 0 <= al < len(row) else "", " | ".join(row)))
            return out
        return parse_text("\n".join(" - ".join(row) for row in rows))
    raise ValueError("目前支持 .txt、.md、.csv 和 .xlsx 文件。")


def title_base(text: str) -> str:
    text = re.sub(r"\s*[（(\[].*?[）)\]]\s*", " ", text)
    text = re.sub(r"\b(?:live|remaster(?:ed)?|acoustic|remix|radio edit|demo|instrumental|version)\b", " ", text, flags=re.I)
    return clean_cell(text)


def candidate_score(item: SongInput, attrs: dict) -> float:
    title = attrs.get("name", "")
    artist = attrs.get("artistName", "")
    album = attrs.get("albumName", "")
    input_title = item.title
    t = max(similarity(input_title, title), similarity(title_base(input_title), title_base(title)) * 0.97)
    a = similarity(item.artist, artist) if item.artist else 0.62
    al = similarity(item.album, album) if item.album else 0.55
    score = t * 0.68 + a * 0.26 + al * 0.06
    # Text lists often alternate between “title - artist” and “artist - title”.
    # Score both interpretations against returned metadata so either convention works.
    if item.artist and re.search(r"\s+(?:—|–|-|／|/|｜|\|)\s+", item.raw):
        reverse = similarity(item.artist, title) * 0.68 + similarity(item.title, artist) * 0.26 + al * 0.06
        score = max(score, reverse)
    version_terms = ("live", "remix", "acoustic", "demo", "instrumental", "remaster")
    src_norm, dst_norm = normalize(input_title), normalize(title)
    for term in version_terms:
        if term in input_title.casefold() and term not in title.casefold():
            score -= 0.09
        if term in title.casefold() and term not in input_title.casefold():
            score -= 0.07
    if src_norm and dst_norm and (src_norm in dst_norm or dst_norm in src_norm):
        score += 0.02
    return max(0.0, min(score, 1.0))


class AppleMusicSession:
    """Keep a MusicKit-authorized Apple Music page alive on one Playwright thread.

    Apple Music's own page supplies its MusicKit developer and user tokens. API
    calls are evaluated in that page so credentials never leave the local browser.
    """
    def __init__(self, storefront: str = "cn"):
        self.storefront = (storefront.strip().lower() or "cn")
        self.profile_dir = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "AppleMusicPlaylistHelper" / "AppleMusicProfile"
        self.connected = False
        self._commands: queue.Queue = queue.Queue()
        self._ready = threading.Event()
        self._stop = threading.Event()
        self._startup_error: Exception | None = None
        self._thread: threading.Thread | None = None

    def connect(self, timeout: float = 900) -> None:
        if self._thread and self._thread.is_alive():
            if self.connected:
                return
            raise RuntimeError("Apple Music 浏览器正在连接。")
        self._thread = threading.Thread(target=self._run_browser, name="AppleMusicSession", daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout):
            self.close()
            raise RuntimeError("等待 Apple Music 登录超时。请重新点击连接，并在浏览器中完成登录。")
        if self._startup_error:
            raise RuntimeError(str(self._startup_error))
        if not self.connected:
            raise RuntimeError("Apple Music 会话没有完成授权。")

    def _run_browser(self) -> None:
        context = None
        try:
            from playwright.sync_api import sync_playwright
            self.profile_dir.mkdir(parents=True, exist_ok=True)
            with sync_playwright() as playwright:
                failures = []
                for channel in ("msedge", "chrome"):
                    try:
                        context = playwright.chromium.launch_persistent_context(
                            str(self.profile_dir), channel=channel, headless=False,
                            args=["--no-first-run", "--no-default-browser-check"],
                            viewport={"width": 1280, "height": 860},
                        )
                        break
                    except Exception as exc:
                        failures.append(f"{channel}: {exc}")
                if context is None:
                    raise RuntimeError("无法启动 Microsoft Edge 或 Chrome。请确认电脑已安装其中一个浏览器。\n" + "\n".join(failures[-2:]))
                page = context.pages[0] if context.pages else context.new_page()
                page.goto(f"https://music.apple.com/{self.storefront}/", wait_until="domcontentloaded", timeout=60000)
                deadline = time.monotonic() + 900
                while not self._stop.is_set() and time.monotonic() < deadline:
                    try:
                        state = page.evaluate(MUSICKIT_STATUS_JS)
                    except Exception:
                        state = {"loaded": False, "authorized": False}
                    if state.get("authorized"):
                        self.connected = True
                        self._ready.set()
                        break
                    time.sleep(1.5)
                if not self.connected:
                    if self._stop.is_set():
                        raise RuntimeError("连接已取消。")
                    raise RuntimeError("Apple Music 登录等待超时。")
                while not self._stop.is_set():
                    try:
                        command = self._commands.get(timeout=0.25)
                    except queue.Empty:
                        continue
                    if command is None:
                        break
                    method, path, params, payload, future = command
                    if future.cancelled():
                        continue
                    try:
                        result = page.evaluate(API_FETCH_JS, {
                            "method": method,
                            "path": path,
                            "params": params,
                            "payload": payload,
                        })
                        future.set_result(result)
                    except Exception as exc:
                        future.set_exception(exc)
        except Exception as exc:
            self._startup_error = exc
            self._ready.set()
            while True:
                try:
                    command = self._commands.get_nowait()
                except queue.Empty:
                    break
                if command is not None:
                    command[4].set_exception(RuntimeError(str(exc)))
        finally:
            self.connected = False
            if context is not None:
                try:
                    context.close()
                except Exception:
                    pass

    def request(self, method: str, path: str, *, params=None, payload=None, user=False):
        if not self.connected:
            raise RuntimeError("请先连接并登录 Apple Music。")
        future = Future()
        self._commands.put((method, path, params, payload, future))
        try:
            result = future.result(timeout=90)
        except FutureTimeoutError as exc:
            raise RuntimeError("Apple Music 请求超时。请检查网络或重新连接。") from exc
        status = int(result.get("status", 0))
        if status >= 400:
            detail = result.get("text", "")
            raise RuntimeError(f"Apple Music 返回 HTTP {status}。{detail}")
        if status == 0:
            raise RuntimeError("Apple Music 没有返回有效响应。")
        return result.get("json") or {}

    def close(self) -> None:
        self._stop.set()
        self._commands.put(None)
        self.connected = False
        if self._thread and self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=4)


class AppleMusicClient:
    def __init__(self, session: AppleMusicSession, storefront: str = "cn"):
        self.session = session
        self.storefront = (storefront.strip().lower() or "cn")

    def request(self, method: str, path: str, *, params=None, payload=None, user=False):
        return self.session.request(method, path, params=params, payload=payload, user=user)

    def search(self, item: SongInput) -> list[dict]:
        queries = []
        if item.artist:
            queries.append(f"{item.title} {item.artist}")
            queries.append(f"{item.artist} {item.title}")
        queries.extend([item.title, title_base(item.title)])
        if item.album:
            queries.insert(0, f"{item.title} {item.artist} {item.album}".strip())
        if item.artist:
            queries.append(item.artist)
        unique = []
        seenq = set()
        for q in queries:
            q = clean_cell(q)
            if q and q.casefold() not in seenq:
                unique.append(q)
                seenq.add(q.casefold())
        found = {}
        for term in unique[:4]:
            data = self.request("GET", f"/catalog/{self.storefront}/search", params={"term": term, "types": "songs", "limit": 20})
            for song in data.get("results", {}).get("songs", {}).get("data", []):
                attrs = song.get("attributes", {})
                score = candidate_score(item, attrs)
                candidate = {"id": song.get("id", ""), "type": "songs", "name": attrs.get("name", ""), "artist": attrs.get("artistName", ""), "album": attrs.get("albumName", ""), "releaseDate": attrs.get("releaseDate", ""), "url": attrs.get("url", ""), "score": score}
                if candidate["id"]:
                    previous = found.get(candidate["id"])
                    if previous is None or score > previous["score"]:
                        found[candidate["id"]] = candidate
        return sorted(found.values(), key=lambda x: x["score"], reverse=True)[:5]

    def playlists(self) -> list[dict]:
        path = "/me/library/playlists?limit=100"
        result = []
        while path:
            payload = self.request("GET", path, user=True)
            result.extend({"id": x.get("id"), "name": x.get("attributes", {}).get("name", "未命名歌单")} for x in payload.get("data", []))
            path = payload.get("next", "")
        return result

    def create_playlist(self, name: str) -> str:
        payload = {"attributes": {"name": name}}
        result = self.request("POST", "/me/library/playlists", payload=payload, user=True)
        data = result.get("data", [])
        if not data:
            raise RuntimeError("Apple Music 没有返回新歌单编号。")
        return data[0]["id"]

    def add_tracks(self, playlist_id: str, candidates: list[dict]) -> None:
        # Chunk requests to keep each body modest and make failures easier to explain.
        for start in range(0, len(candidates), 50):
            batch = candidates[start:start + 50]
            data = [{"id": c["id"], "type": "songs"} for c in batch]
            self.request("POST", f"/me/library/playlists/{playlist_id}/tracks", payload={"data": data}, user=True)


class PlaylistApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        root.title(APP_TITLE)
        root.geometry("1180x790")
        root.minsize(920, 650)
        self.items: list[SongInput] = []
        self.music_session: AppleMusicSession | None = None
        self.client: AppleMusicClient | None = None
        self.playlists: list[dict] = []
        self.import_snapshot: str | None = None
        self.busy = False
        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self.close)

    def _build_ui(self):
        outer = ttk.Frame(self.root, padding=12)
        outer.pack(fill="both", expand=True)
        ttk.Label(outer, text="Apple Music 歌单助手", font=("Microsoft YaHei UI", 18, "bold")).pack(anchor="w")
        ttk.Label(outer, text="粘贴歌单或导入文件。软件会搜索 Apple Music 曲库，并把候选结果交给你确认。", foreground="#555").pack(anchor="w", pady=(2, 10))

        auth = ttk.LabelFrame(outer, text="Apple Music 连接", padding=8)
        auth.pack(fill="x", pady=(0, 8))
        ttk.Label(auth, text="商店地区").grid(row=0, column=0, sticky="w")
        self.store_var = tk.StringVar(value="cn")
        ttk.Entry(auth, textvariable=self.store_var, width=7).grid(row=0, column=1, padx=5, sticky="w")
        self.connect_button = ttk.Button(auth, text="连接 Apple Music", command=self.connect_apple_music)
        self.connect_button.grid(row=0, column=2, padx=8, sticky="w")
        self.connection_label = ttk.Label(auth, text="尚未连接。首次连接会打开 Apple Music 浏览器窗口供你登录。", foreground="#805500")
        self.connection_label.grid(row=1, column=0, columnspan=3, sticky="w", pady=(6, 0))
        auth.columnconfigure(2, weight=1)

        controls = ttk.Frame(outer)
        controls.pack(fill="x", pady=(0, 6))
        ttk.Button(controls, text="导入文本 / CSV / Excel", command=self.import_file).pack(side="left")
        ttk.Button(controls, text="清空", command=self.clear).pack(side="left", padx=6)
        self.search_button = ttk.Button(controls, text="搜索匹配歌曲", command=self.search_songs)
        self.search_button.pack(side="left", padx=(10, 0))
        self.skip_button = ttk.Button(controls, text="跳过当前歌曲", command=self.skip_current)
        self.skip_button.pack(side="left", padx=6)
        self.progress = ttk.Progressbar(controls, mode="indeterminate", length=120)
        self.progress.pack(side="right")

        input_frame = ttk.LabelFrame(outer, text="歌单输入，每行一首。可写歌名、歌手 - 歌名或歌名 - 歌手", padding=6)
        input_frame.pack(fill="x")
        self.input_text = tk.Text(input_frame, height=4, wrap="word", undo=True, font=("Microsoft YaHei UI", 10))
        self.input_text.pack(fill="x")

        result_frame = ttk.LabelFrame(outer, text="匹配结果。选中歌曲后，可在下方候选列表双击改选", padding=6)
        result_frame.pack(fill="both", expand=True, pady=(8, 0))
        columns = ("source", "match", "artist", "album", "score", "state")
        self.tree = ttk.Treeview(result_frame, columns=columns, show="headings", height=7, selectmode="browse")
        heads = {"source": "输入歌名", "match": "Apple Music 候选", "artist": "歌手", "album": "专辑", "score": "匹配度", "state": "状态"}
        widths = {"source": 245, "match": 250, "artist": 190, "album": 200, "score": 80, "state": 95}
        for col in columns:
            self.tree.heading(col, text=heads[col])
            self.tree.column(col, width=widths[col], anchor="w")
        self.tree.pack(fill="both", expand=True)
        self.tree.bind("<<TreeviewSelect>>", self.show_candidates)

        candidate_frame = ttk.Frame(result_frame)
        candidate_frame.pack(fill="x", pady=(6, 0))
        ttk.Label(candidate_frame, text="备选歌曲").pack(anchor="w")
        self.candidate_tree = ttk.Treeview(candidate_frame, columns=("title", "artist", "album", "score", "date"), show="headings", height=2)
        for col, name, width in (("title", "歌名", 230), ("artist", "歌手", 190), ("album", "专辑", 200), ("score", "匹配度", 80), ("date", "发行日期", 110)):
            self.candidate_tree.heading(col, text=name)
            self.candidate_tree.column(col, width=width, anchor="w")
        self.candidate_tree.pack(fill="x")
        self.candidate_tree.bind("<Double-1>", self.choose_candidate)
        ttk.Label(result_frame, text="匹配度是自动排序参考。中文译名与曲库英文原名完全不同、且 Apple 搜索没有别名时，仍可能需要人工选候选。", foreground="#555").pack(anchor="w", pady=(5, 0))

        footer = ttk.Label(outer, text="程序借用 Apple Music 网页中的 MusicKit 会话访问歌单，不需要你提供开发者密钥。浏览器登录态保存在本机用户目录。", foreground="#666")
        footer.pack(fill="x", side="bottom", pady=(7, 0))
        destination = ttk.LabelFrame(outer, text="添加到 Apple Music 云端歌单", padding=8)
        destination.pack(fill="x", side="bottom", pady=(8, 0))
        ttk.Label(destination, text="已有歌单").grid(row=0, column=0, sticky="w")
        self.playlist_var = tk.StringVar()
        self.playlist_combo = ttk.Combobox(destination, textvariable=self.playlist_var, state="readonly", width=38)
        self.playlist_combo.grid(row=0, column=1, sticky="ew", padx=6)
        ttk.Button(destination, text="读取我的歌单", command=self.load_playlists).grid(row=0, column=2, padx=4)
        ttk.Label(destination, text="或新建歌单").grid(row=0, column=3, padx=(12, 2))
        self.new_playlist_var = tk.StringVar()
        ttk.Entry(destination, textvariable=self.new_playlist_var, width=28).grid(row=0, column=4, sticky="ew", padx=4)
        self.add_button = ttk.Button(destination, text="加入已选结果", command=self.add_selected)
        self.add_button.grid(row=0, column=5, padx=(8, 0))
        destination.columnconfigure(1, weight=1)
        destination.columnconfigure(4, weight=1)

    def set_busy(self, busy: bool, text: str | None = None):
        self.busy = busy
        if busy:
            self.progress.start(12)
        else:
            self.progress.stop()
        for button in (self.search_button, self.add_button, self.connect_button):
            button.configure(state="disabled" if busy else "normal")
        if text:
            self.connection_label.configure(text=text)

    def client_or_error(self):
        if not self.music_session or not self.music_session.connected:
            raise RuntimeError("请先点击“连接 Apple Music”，并在打开的浏览器中登录。")
        return AppleMusicClient(self.music_session, self.store_var.get())

    def connect_apple_music(self):
        if self.busy:
            return
        if self.music_session and self.music_session.connected:
            messagebox.showinfo("Apple Music", "Apple Music 已连接。若网页登录已失效，请关闭程序后重新打开并连接。")
            return
        if self.music_session:
            self.music_session.close()
        session = AppleMusicSession(self.store_var.get())
        self.music_session = session
        self.set_busy(True, "正在打开 Apple Music。请在浏览器窗口中登录，登录完成后保持窗口打开…")
        def worker():
            try:
                session.connect()
                error = None
            except Exception as exc:
                error = str(exc)
            self.root.after(0, lambda: self.finish_connect(session, error))
        threading.Thread(target=worker, daemon=True).start()

    def finish_connect(self, session, error):
        if session is not self.music_session:
            return
        if error:
            session.close()
            self.music_session = None
            self.set_busy(False, "Apple Music 尚未连接。")
            messagebox.showerror("连接 Apple Music 失败", error)
            return
        self.client = AppleMusicClient(session, self.store_var.get())
        self.set_busy(False, "Apple Music 已连接。可以搜索歌曲并读取你的歌单。")

    def close(self):
        if self.music_session:
            self.music_session.close()
        self.root.destroy()

    def import_file(self):
        name = filedialog.askopenfilename(title="选择歌单", filetypes=[("歌单文件", "*.txt *.md *.csv *.xlsx"), ("所有文件", "*.*")])
        if not name:
            return
        try:
            self.items = load_playlist_file(Path(name))
            self.input_text.delete("1.0", "end")
            self.input_text.insert("1.0", "\n".join(x.raw or (x.title + (" - " + x.artist if x.artist else "")) for x in self.items))
            self.import_snapshot = self.input_text.get("1.0", "end-1c")
            self.refresh_rows()
            self.connection_label.configure(text=f"已导入 {len(self.items)} 首候选歌曲。")
        except Exception as exc:
            messagebox.showerror("导入失败", str(exc))

    def clear(self):
        self.input_text.delete("1.0", "end")
        self.items = []
        self.import_snapshot = None
        self.refresh_rows()
        self.candidate_tree.delete(*self.candidate_tree.get_children())

    def refresh_rows(self):
        self.tree.delete(*self.tree.get_children())
        for i, item in enumerate(self.items):
            cand = item.chosen
            self.tree.insert("", "end", iid=str(i), values=(item.title, cand.get("name", "") if cand else "", cand.get("artist", "") if cand else item.artist, cand.get("album", "") if cand else item.album, f"{item.score:.0%}" if cand else "", item.status))

    def current_items_from_text(self):
        current_text = self.input_text.get("1.0", "end-1c")
        if self.import_snapshot is None or current_text != self.import_snapshot:
            self.items = parse_text(current_text)
            self.import_snapshot = None
        self.refresh_rows()

    def search_songs(self):
        if self.busy:
            return
        self.current_items_from_text()
        if not self.items:
            messagebox.showinfo("没有歌曲", "请粘贴歌单，或导入文本、CSV、Excel 文件。")
            return
        try:
            client = self.client_or_error()
        except Exception as exc:
            messagebox.showerror("无法搜索", str(exc))
            return
        self.set_busy(True, f"正在搜索 {len(self.items)} 首歌曲…")
        def worker():
            outcomes = []
            for item in self.items:
                try:
                    candidates = client.search(item)
                    outcomes.append((item, candidates, None))
                except Exception as exc:
                    outcomes.append((item, [], str(exc)))
            self.root.after(0, lambda: self.finish_search(outcomes))
        threading.Thread(target=worker, daemon=True).start()

    def finish_search(self, outcomes):
        errors = []
        for item, candidates, error in outcomes:
            item.candidates = candidates
            item.chosen = candidates[0] if candidates and candidates[0]["score"] >= 0.62 else None
            item.score = item.chosen["score"] if item.chosen else (candidates[0]["score"] if candidates else 0)
            if error:
                item.status = "搜索失败"
                errors.append(safe_error_summary(error))
            elif not candidates:
                item.status = "未找到"
            elif item.chosen and item.score >= 0.82:
                item.status = "高匹配·待确认"
            elif item.chosen:
                item.status = "候选·请确认"
            else:
                item.status = "需手动选择"
        self.refresh_rows()
        summary = f"匹配完成。{sum(1 for x in self.items if x.chosen)} 首有建议结果，请检查后再添加。"
        if errors:
            summary += " 失败原因：" + "；".join(dict.fromkeys(errors))
        self.set_busy(False, summary)
        if self.items:
            self.tree.selection_set("0")
            self.show_candidates()

    def selected_index(self):
        selected = self.tree.selection()
        return int(selected[0]) if selected else None

    def show_candidates(self, event=None):
        self.candidate_tree.delete(*self.candidate_tree.get_children())
        ix = self.selected_index()
        if ix is None or ix >= len(self.items):
            return
        item = self.items[ix]
        for j, c in enumerate(item.candidates):
            marker = "✓ " if item.chosen and item.chosen["id"] == c["id"] else ""
            self.candidate_tree.insert("", "end", iid=str(j), values=(marker + c["name"], c["artist"], c["album"], f"{c['score']:.0%}", c.get("releaseDate", "")[:10]))

    def choose_candidate(self, event=None):
        ix = self.selected_index()
        picks = self.candidate_tree.selection()
        if ix is None or not picks:
            return
        item = self.items[ix]
        c = item.candidates[int(picks[0])]
        item.chosen = c
        item.score = c["score"]
        item.status = "人工选择·待添加"
        self.refresh_rows()
        self.tree.selection_set(str(ix))
        self.show_candidates()

    def skip_current(self):
        ix = self.selected_index()
        if ix is None:
            return
        item = self.items[ix]
        item.chosen = None
        item.status = "已跳过"
        self.refresh_rows()
        self.tree.selection_set(str(ix))
        self.show_candidates()

    def load_playlists(self):
        try:
            client = self.client_or_error()
        except Exception as exc:
            messagebox.showerror("无法读取歌单", str(exc))
            return
        self.set_busy(True, "正在读取 Apple Music 歌单…")
        def worker():
            try:
                playlists = client.playlists()
                error = None
            except Exception as exc:
                playlists, error = [], str(exc)
            self.root.after(0, lambda: self.finish_playlists(playlists, error))
        threading.Thread(target=worker, daemon=True).start()

    def finish_playlists(self, playlists, error):
        self.set_busy(False, "读取歌单失败。" if error else f"已读取 {len(playlists)} 个 Apple Music 歌单。")
        if error:
            messagebox.showerror("读取歌单失败", error)
            return
        self.playlists = playlists
        self.playlist_combo["values"] = [f"{x['name']}  ·  {x['id']}" for x in playlists]
        if playlists:
            self.playlist_combo.current(0)

    def add_selected(self):
        if self.busy:
            return
        try:
            client = self.client_or_error()
        except Exception as exc:
            messagebox.showerror("无法添加", str(exc))
            return
        chosen = [x for x in self.items if x.chosen]
        if not chosen:
            messagebox.showinfo("没有已选结果", "请先搜索并选择匹配歌曲。")
            return
        new_name = self.new_playlist_var.get().strip()
        selection = self.playlist_var.get()
        playlist_id = None
        if new_name:
            destination = f"新建歌单“{new_name}”"
        elif selection:
            playlist_id = next((p["id"] for p in self.playlists if selection.endswith("·  " + p["id"])), None)
            destination = selection.split("  ·  ")[0]
            if not playlist_id:
                messagebox.showerror("歌单无效", "请重新读取并选择一个 Apple Music 歌单。")
                return
        else:
            messagebox.showerror("请选择歌单", "请读取并选择已有歌单，或填写新歌单名称。")
            return
        proceed = messagebox.askyesno("确认添加", f"准备把 {len(chosen)} 首歌曲加入{destination}。\n请确认上方匹配结果已经检查。")
        if not proceed:
            return
        self.set_busy(True, "正在添加歌曲到 Apple Music…")
        def worker():
            try:
                target_id = playlist_id or client.create_playlist(new_name)
                client.add_tracks(target_id, [x.chosen for x in chosen])
                result = (None, target_id)
            except Exception as exc:
                result = (str(exc), None)
            self.root.after(0, lambda: self.finish_add(chosen, result))
        threading.Thread(target=worker, daemon=True).start()

    def finish_add(self, chosen, result):
        error, playlist_id = result
        self.set_busy(False, "添加完成。" if not error else "添加未完成。")
        if error:
            messagebox.showerror("Apple Music 添加失败", error + "\n\n如果歌单已经创建但添加歌曲失败，它可能会保留在 Apple Music 中。")
            return
        for item in chosen:
            item.status = "已提交到 Apple Music"
        self.refresh_rows()
        messagebox.showinfo("添加完成", f"已提交 {len(chosen)} 首歌曲。Apple Music 可能需要片刻同步。")


def main():
    root = tk.Tk()
    try:
        ttk.Style().theme_use("vista")
    except tk.TclError:
        pass
    PlaylistApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
