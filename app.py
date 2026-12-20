# -*- coding: utf-8 -*-
"""생기부 특기사항 출력기 — Flask + SQLite(DATA_DIR, 배포 시 /data)

설정(안내문구·글자크기·레이아웃·시트 주소·배경 이미지/투명도/위치)을 SQLite에 저장해
새로고침·재배포 뒤에도 그대로 남는다. 학생 자료는 서버에 저장하지 않고 브라우저에만 둔다.
"""

import csv
import io
import json
import os
import re
import sqlite3
import time
import urllib.error
import urllib.request

from flask import Flask, Response, jsonify, request, send_file, send_from_directory

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR") or BASE_DIR
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, "saenggibu.db")
UPLOAD_DIR = os.path.join(DATA_DIR, "uploads")
os.makedirs(UPLOAD_DIR, exist_ok=True)

MAX_UPLOAD_BYTES = 6 * 1024 * 1024
MAX_SHEET_BYTES = 6 * 1024 * 1024
MAX_ROWS = 3000
ALLOWED_IMAGE_EXT = {".png", ".jpg", ".jpeg", ".svg", ".webp", ".gif"}

PER_PAGE_MAX = 20
# 예전 버전의 4칸 프리셋 값도 같은 칸 수로 읽는다.
LEGACY_PER_PAGE = {"grid4": "4", "col4": "4"}
ORIENTATIONS = {"portrait", "landscape"}
# G열 본문 글자체(무료 한글 웹폰트) — index.html의 FONTS 목록과 같은 키를 쓴다.
FONT_KEYS = {
    "batang",        # 바탕(기본 · 시스템 글꼴)
    "noto-serif",    # 본명조 Noto Serif KR
    "noto-sans",     # 본고딕 Noto Sans KR
    "nanum-myeongjo",  # 나눔명조
    "nanum-gothic",  # 나눔고딕
    "gowun-batang",  # 고운바탕
    "gowun-dodum",   # 고운돋움
    "song-myung",    # 송명 Song Myung
    "hahmlet",       # 함렛 Hahmlet
    "ibm-plex",      # IBM Plex Sans KR
    "maruburi",      # 마루부리
}
MARGINS = {"narrow", "normal", "wide"}
LOGO_POSITIONS = {"center", "bottom-right"}

DEFAULT_SETTINGS = {
    "sheet_url": "",
    "skip_header": True,
    "include_blank": False,
    "flag_filter": "O",
    "per_page": "2",
    "grid_cols": "1",
    "orientation": "portrait",
    "margin": "normal",
    "font_size": 11.0,
    "body_font": "batang",
    "show_count": True,
    "memo_side": "수정할 내용은 빨간색, 추가 내용은 검은색",
    "memo_footer": "타학생과 공유 금지, 공유하다 적발시 내용이 변경됨",
    "show_memo_side": True,
    "show_memo_footer": True,
    "logo_url": "",
    "logo_name": "",
    "logo_opacity": 12,
    "logo_position": "center",
}

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 14 * 1024 * 1024


# --------------------------------------------------------------------------
# 저장소
# --------------------------------------------------------------------------

def db():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at REAL NOT NULL)"
    )
    return conn


FLAG_SEP_RE = re.compile(r"[,，\s]+")
FLAG_MAX_TOKENS = 30


def normalize_flag_filter(value):
    """F열 출력 조건 — 쉼표·공백으로 구분해 기호를 정리한다.
    앞뒤 공백 제거, 대소문자 무시 중복 제거, 기호는 입력한 그대로 둔다."""
    tokens = []
    seen = set()
    for t in FLAG_SEP_RE.split(str(value or "").strip()):
        t = t.strip()
        if not t:
            continue
        k = t.upper()
        if k in seen:
            continue
        seen.add(k)
        tokens.append(t)
        if len(tokens) >= FLAG_MAX_TOKENS:
            break
    return ", ".join(tokens)[:200]


def coerce_value(key, value):
    dv = DEFAULT_SETTINGS[key]
    if isinstance(dv, bool):
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(value)
        return str(value).strip().lower() in ("1", "true", "yes", "on", "y", "예", "ㅇ")
    if key == "font_size":
        try:
            f = float(value)
        except (TypeError, ValueError):
            f = dv
        return max(6.0, min(24.0, round(f * 2) / 2))
    if key == "logo_opacity":
        try:
            i = int(round(float(value)))
        except (TypeError, ValueError):
            i = dv
        return max(0, min(100, i))
    s = "" if value is None else str(value)
    if key == "per_page":
        if s == "auto":
            return "auto"
        try:
            n = int(LEGACY_PER_PAGE.get(s, s))
        except (TypeError, ValueError):
            return dv
        return str(max(1, min(PER_PAGE_MAX, n)))
    if key == "grid_cols":
        return s if s in ("1", "2") else dv
    if key == "body_font":
        return s if s in FONT_KEYS else dv
    if key == "orientation":
        return s if s in ORIENTATIONS else dv
    if key == "margin":
        return s if s in MARGINS else dv
    if key == "logo_position":
        return s if s in LOGO_POSITIONS else dv
    if key in ("sheet_url", "logo_url"):
        return s.strip()[:2000]
    if key == "logo_name":
        return s.strip()[:200]
    if key == "flag_filter":
        return normalize_flag_filter(s)
    return s[:400]


def coerce_settings(raw):
    src = raw if isinstance(raw, dict) else {}
    return {k: coerce_value(k, src.get(k, DEFAULT_SETTINGS[k])) for k in DEFAULT_SETTINGS}


def get_settings():
    stored = {}
    try:
        conn = db()
        for key, value in conn.execute("SELECT key, value FROM settings"):
            if key in DEFAULT_SETTINGS:
                try:
                    stored[key] = json.loads(value)
                except Exception:
                    pass
        conn.close()
    except Exception:
        pass
    return coerce_settings(stored)


def save_settings(patch):
    settings = get_settings()
    if isinstance(patch, dict):
        for key in DEFAULT_SETTINGS:
            if key in patch:
                settings[key] = coerce_value(key, patch[key])
    now = time.time()
    conn = db()
    with conn:
        for key, value in settings.items():
            conn.execute(
                "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (key, json.dumps(value, ensure_ascii=False), now),
            )
    conn.close()
    return settings


# --------------------------------------------------------------------------
# 구글 스프레드시트 주소 → 내보내기 주소
# --------------------------------------------------------------------------

SHEET_ID_RE = re.compile(r"/spreadsheets/d/([A-Za-z0-9_-]{10,})")
PUB_ID_RE = re.compile(r"/spreadsheets/d/e/([A-Za-z0-9_-]{10,})")
GID_RE = re.compile(r"[#?&]gid=(\d+)")


def sheet_urls(url):
    """입력 주소에서 CSV 내보내기 주소를 만든다. 실패하면 (None, 오류)."""
    url = (url or "").strip()
    if not url:
        return None, {
            "code": "empty",
            "message": "시트 주소가 비어 있습니다. 구글 스프레드시트 주소를 붙여넣어 주세요.",
        }
    if not url.lower().startswith("http"):
        url = "https://" + url

    gid_m = GID_RE.search(url)
    gid = gid_m.group(1) if gid_m else "0"

    pub = PUB_ID_RE.search(url)
    if pub:
        return (
            "https://docs.google.com/spreadsheets/d/e/%s/pub?gid=%s&single=true&output=csv"
            % (pub.group(1), gid),
            None,
        )

    m = SHEET_ID_RE.search(url)
    if not m:
        if url.lower().endswith(".csv") or "format=csv" in url:
            return url, None
        return None, {
            "code": "notsheet",
            "message": "구글 스프레드시트 주소가 아닙니다. 주소창의 "
            "https://docs.google.com/spreadsheets/d/... 주소를 그대로 붙여넣어 주세요.",
        }

    return (
        "https://docs.google.com/spreadsheets/d/%s/export?format=csv&gid=%s" % (m.group(1), gid),
        None,
    )


PRIVATE_MESSAGE = (
    "이 시트는 비공개로 설정되어 있습니다. 구글 시트 오른쪽 위 [공유] → "
    "'일반 액세스: 링크가 있는 모든 사용자(뷰어)'로 바꾼 뒤 다시 [불러오기]를 눌러 주세요."
)


def http_get(url, timeout=15):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/122.0 Safari/537.36",
            "Accept": "text/csv,text/html;q=0.9,*/*;q=0.8",
            "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(MAX_SHEET_BYTES + 1)
            ctype = resp.headers.get("Content-Type", "") or ""
        if len(raw) > MAX_SHEET_BYTES:
            return None, None, {
                "code": "toolarge",
                "message": "시트 내용이 너무 큽니다. 출력할 범위만 남기고 줄여 주세요.",
            }
        return raw, ctype, None
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            return None, None, {"code": "private", "message": PRIVATE_MESSAGE}
        if e.code == 404:
            return None, None, {
                "code": "notfound",
                "message": "시트를 찾을 수 없습니다(404). 주소가 정확한지, 시트가 삭제되지 않았는지 확인해 주세요.",
            }
        if e.code == 400:
            return None, None, {
                "code": "bad",
                "message": "시트 주소 형식이 올바르지 않습니다(400). 주소 전체를 다시 복사해 붙여넣어 주세요.",
            }
        return None, None, {
            "code": "http",
            "message": "시트를 불러오지 못했습니다 (HTTP %d). 잠시 뒤 다시 시도해 주세요." % e.code,
        }
    except urllib.error.URLError:
        return None, None, {
            "code": "network",
            "message": "시트 서버에 연결하지 못했습니다. 인터넷 연결을 확인해 주세요.",
        }
    except Exception:
        return None, None, {
            "code": "network",
            "message": "시트를 불러오는 중 문제가 생겼습니다. 잠시 뒤 다시 시도해 주세요.",
        }


MIN_COLS = 7


def normalize_rows(rows):
    out = []
    for row in rows:
        row = ["" if c is None else str(c) for c in row]
        if len(row) < MIN_COLS:
            row = row + [""] * (MIN_COLS - len(row))
        out.append(row)
    while out and all(not str(c).strip() for c in out[-1]):
        out.pop()
    return out[:MAX_ROWS]


def detect_delimiter(text):
    first = text.split("\n", 1)[0]
    return "\t" if first.count("\t") > first.count(",") else ","


def parse_delimited(text, delimiter=None):
    text = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    delim = delimiter or detect_delimiter(text)
    reader = csv.reader(io.StringIO(text), delimiter=delim)
    rows = [[(c.strip() if i < 6 else c.lstrip("\n").rstrip()) for i, c in enumerate(row)] for row in reader]
    return normalize_rows(rows)


def fetch_rows(url):
    """주소에서 행 목록을 가져온다. (rows, error)"""
    csv_url, err = sheet_urls(url)
    if err:
        return None, err
    raw, _ctype, err = http_get(csv_url)
    if raw is None:
        return None, err
    text = raw.decode("utf-8-sig", errors="replace")
    if text.lstrip()[:1] == "<":
        return None, {"code": "private", "message": PRIVATE_MESSAGE}
    rows = parse_delimited(text)
    if not rows:
        return None, {
            "code": "empty",
            "message": "시트에서 읽은 내용이 없습니다. 시트 탭과 열 범위를 확인해 주세요.",
        }
    return rows, None


# --------------------------------------------------------------------------
# 라우트
# --------------------------------------------------------------------------

@app.get("/")
def index():
    resp = send_file(os.path.join(BASE_DIR, "index.html"), mimetype="text/html")
    resp.headers["Cache-Control"] = "no-store, max-age=0"
    return resp


@app.get("/api/health")
def health():
    return jsonify(ok=True, service="saenggibu-printer", data_dir=DATA_DIR)


@app.get("/api/settings")
def api_get_settings():
    return jsonify(ok=True, settings=get_settings())


@app.post("/api/settings")
def api_post_settings():
    body = request.get_json(silent=True)
    if isinstance(body, dict) and isinstance(body.get("settings"), dict):
        body = body["settings"]
    if not isinstance(body, dict):
        return jsonify(ok=False, error={"code": "bad", "message": "잘못된 요청입니다."}), 400
    settings = save_settings(body)
    return jsonify(ok=True, settings=settings)


@app.post("/api/sheet")
def api_sheet():
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        body = {}
    url = str(body.get("url") or "").strip()
    rows, err = fetch_rows(url)
    if err:
        status = 400
        if err.get("code") == "private":
            status = 403
        elif err.get("code") == "notfound":
            status = 404
        return jsonify(ok=False, error=err), status
    return jsonify(ok=True, rows=rows, count=len(rows))


def _image_ok(data, ext):
    if ext == ".png":
        return data[:8] == b"\x89PNG\r\n\x1a\n"
    if ext in (".jpg", ".jpeg"):
        return data[:3] == b"\xff\xd8\xff"
    if ext == ".gif":
        return data[:6] in (b"GIF87a", b"GIF89a")
    if ext == ".webp":
        return data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    if ext == ".svg":
        head = data[:400].lstrip().lower()
        return head.startswith(b"<svg") or (head.startswith(b"<?xml") and b"<svg" in data[:2000].lower())
    return False


def _remove_upload(rel_url):
    rel_url = (rel_url or "").strip()
    if not rel_url.startswith("/uploads/"):
        return
    name = os.path.basename(rel_url)
    path = os.path.join(UPLOAD_DIR, name)
    try:
        if os.path.isfile(path):
            os.remove(path)
    except OSError:
        pass


@app.post("/api/logo")
def api_logo():
    f = request.files.get("file")
    if f is None or not f.filename:
        return jsonify(ok=False, error={"code": "nofile", "message": "이미지 파일을 선택해 주세요."}), 400
    ext = os.path.splitext(f.filename)[1].lower()
    if ext not in ALLOWED_IMAGE_EXT:
        return jsonify(ok=False, error={
            "code": "ext",
            "message": "PNG · JPG · SVG · WebP · GIF 이미지만 올릴 수 있습니다.",
        }), 400
    data = f.read(MAX_UPLOAD_BYTES + 1)
    if not data:
        return jsonify(ok=False, error={"code": "empty", "message": "빈 파일입니다."}), 400
    if len(data) > MAX_UPLOAD_BYTES:
        return jsonify(ok=False, error={
            "code": "big",
            "message": "이미지는 6MB 이하만 올릴 수 있습니다. 크기를 줄여 다시 올려 주세요.",
        }), 400
    if not _image_ok(data, ext):
        return jsonify(ok=False, error={
            "code": "broken",
            "message": "이미지 파일을 읽지 못했습니다. 다른 파일로 다시 시도해 주세요.",
        }), 400

    name = "logo_%d_%s%s" % (int(time.time() * 1000), os.urandom(4).hex(), ext)
    with open(os.path.join(UPLOAD_DIR, name), "wb") as fh:
        fh.write(data)

    before = get_settings()
    _remove_upload(before.get("logo_url", ""))
    settings = save_settings({
        "logo_url": "/uploads/" + name,
        "logo_name": os.path.basename(f.filename)[:200],
    })
    return jsonify(ok=True, settings=settings)


@app.post("/api/logo/remove")
def api_logo_remove():
    before = get_settings()
    _remove_upload(before.get("logo_url", ""))
    settings = save_settings({"logo_url": "", "logo_name": ""})
    return jsonify(ok=True, settings=settings)


@app.get("/uploads/<path:name>")
def uploaded(name):
    path = os.path.join(UPLOAD_DIR, os.path.basename(name))
    if not os.path.isfile(path):
        return Response("not found", status=404, content_type="text/plain")
    resp = send_from_directory(UPLOAD_DIR, os.path.basename(name))
    resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return resp


@app.errorhandler(413)
def too_large(_e):
    return jsonify(ok=False, error={
        "code": "big",
        "message": "올린 파일이 너무 큽니다. 6MB 이하 이미지만 올릴 수 있습니다.",
    }), 413


@app.errorhandler(404)
def not_found(_e):
    if request.path.startswith("/api/"):
        return jsonify(ok=False, error={"code": "notfound", "message": "없는 주소입니다."}), 404
    return Response("not found", status=404, content_type="text/plain")


if __name__ == "__main__":
    port = int(os.environ.get("PORT") or 5000)
    app.run(host="0.0.0.0", port=port, debug=False)
