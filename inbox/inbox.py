#!/usr/bin/env python3
"""收件匣：讓 Claude Code 的 agent 把要你決定的事集中到一個網頁，你回答後答案自動回到 agent 手上。

只用 Python 標準庫（3.9 以上）。資料放在 $CLAUDE_INBOX_HOME（預設 ~/.claude-inbox）。
"""
import argparse
import base64
import gzip
import hashlib
import html
import ipaddress
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

try:
    import fcntl
except ImportError:  # 原生 Windows 沒有 fcntl
    fcntl = None
    import msvcrt

IS_WINDOWS = os.name == 'nt'

HERE = Path(__file__).resolve().parent
PAGE = HERE / 'page.html'
PLUGIN_JSON = HERE.parent / '.claude-plugin' / 'plugin.json'
DEFAULT_PORT = 7799
MAX_BODY = 64 * 1024
MAX_TEXT = 4000
IDLE_CHECK_SECONDS = 60
DELIVERED_KEEP = 200  # inbox recent 留最近幾則已交付的回覆
WAIT_RECHECK_SECONDS = 30  # inbox wait 在事件檔沒變時，多久仍重看一次（別的對話結束、逾時接手不會動到事件檔）
WATCH_POLL_SECONDS = 3  # inbox watch 多久看一次有沒有新回覆
KEEP_DAYS = 30  # 收起的題目留幾天（config 的 keep_days 可改，0 是不自動清）
PRUNE_EVERY_SECONDS = 24 * 3600
TAILSCALE_NET = ipaddress.ip_network('100.64.0.0/10')  # Tailscale 的位址範圍，連線本身有加密
TAKEOVER_HOURS = 24  # 出題的對話沒說自己結束、但這麼久沒動靜，就當它不在了（config 的 takeover_hours 可改）
NOTIFY_CHECK_SECONDS = 30  # LINE 通知執行緒多久看一次
LINE_PUSH_URL = 'https://api.line.me/v2/bot/message/push'


# ---------- 文字編碼 ----------

def use_utf8_stdio():
    """stdin／stdout／stderr 一律用 UTF-8。

    Windows 預設是系統碼頁（繁中是 CP950）：hook 印出的中文進到 agent 會變亂碼，
    碼頁裡沒有的字還會讓整個指令丟例外；hook 從 stdin 收到的 JSON 也會解錯。
    """
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, 'reconfigure'):
            try:
                stream.reconfigure(encoding='utf-8')
            except (ValueError, OSError):
                pass


# ---------- 檔案鎖 ----------

class FileLock:
    """跨平台的獨佔檔案鎖：POSIX 用 flock，Windows 用 msvcrt.locking 鎖第一個位元組。

    鎖的是獨立的 .lock 檔，不是資料檔本身：Windows 的鎖是強制的，鎖住資料檔會讓別的行程連讀都讀不了。
    """

    def __init__(self, path):
        self.path = path

    def __enter__(self):
        self.fh = open(self.path, 'a+b')
        if fcntl:
            fcntl.flock(self.fh, fcntl.LOCK_EX)
        else:
            # msvcrt 的 LK_LOCK 只重試約 10 秒就丟 OSError，所以自己用 LK_NBLCK 輪詢到拿到為止
            while True:
                self.fh.seek(0)
                try:
                    msvcrt.locking(self.fh.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    time.sleep(0.05)
        return self

    def __exit__(self, *exc):
        if fcntl:
            fcntl.flock(self.fh, fcntl.LOCK_UN)
        else:
            self.fh.seek(0)
            msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
        self.fh.close()


# ---------- 路徑與設定 ----------

def home():
    root = Path(os.environ.get('CLAUDE_INBOX_HOME') or Path.home() / '.claude-inbox')
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    (root / 'questions').mkdir(mode=0o700, exist_ok=True)
    return root


def read_config(path):
    config = {'host': '127.0.0.1', 'port': DEFAULT_PORT, 'token': '', 'idle_hours': 12,
              'takeover_hours': TAKEOVER_HOURS, 'keep_days': KEEP_DAYS}
    if path.exists():
        # utf-8-sig：Windows 的記事本、PowerShell 5 存檔時常在檔頭加 BOM，一般的 utf-8 讀了會出錯
        try:
            config.update(json.loads(path.read_text(encoding='utf-8-sig')))
        except ValueError as exc:
            sys.exit('%s 不是有效的 JSON（%s）。請修正後再試。' % (path, exc))
    return config


def load_config():
    path = home() / 'config.json'
    config = read_config(path)
    if not config.get('token'):
        with FileLock(home() / 'config.lock'):
            config = read_config(path)  # 搶到鎖後重讀，別人可能已經產生過
            if not config.get('token'):
                config['token'] = secrets.token_urlsafe(24)
                write_json(path, config)
    return config


def plugin_version():
    """這份程式所屬 plugin 的版本（讀 .claude-plugin/plugin.json），讀不到回空字串。
    網頁標題旁會顯示它：服務從哪一版啟動，網頁就是哪一版，更新 plugin 後沒重啟一看就知道。"""
    try:
        version = json.loads(PLUGIN_JSON.read_text(encoding='utf-8-sig')).get('version')
    except (OSError, ValueError, AttributeError):
        return ''
    return version if isinstance(version, str) else ''


def is_loopback(host):
    if host == 'localhost':
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def parse_public_url(raw):
    """一個對外網址整理成 (origin, host)，例如 ('https://pc.tail1234.ts.net', 'pc.tail1234.ts.net')。
    只收「協定＋主機＋埠」；格式不對回 None。"""
    if not raw or not isinstance(raw, str):
        return None
    try:
        parts = urlsplit(raw.strip())
        port = parts.port
    except ValueError:
        return None
    host = (parts.hostname or '').lower()
    if parts.scheme not in ('http', 'https') or not host or ':' in host:
        return None
    if parts.username or parts.password or parts.query or parts.fragment or parts.path not in ('', '/'):
        return None  # 帶路徑或帳密的不是我們能服務的網址
    default = 443 if parts.scheme == 'https' else 80
    netloc = host if port in (None, default) else '%s:%d' % (host, port)  # 瀏覽器送的 Host 不帶預設埠
    return '%s://%s' % (parts.scheme, netloc), netloc


def public_url_entries(config):
    """config 的 public_url 原樣攤成清單：可以寫一個字串，也可以寫成字串的清單。"""
    raw = config.get('public_url')
    if raw is None or raw == '' or raw == []:
        return []
    return list(raw) if isinstance(raw, list) else [raw]


def public_origins(config):
    """public_url 裡看得懂的網址，照寫的順序、去掉重複，每個是 (origin, host)。

    public_url 是「你在別台裝置上實際打開的網址」：前面有 Tailscale Serve、Cloudflare Tunnel 這類代理
    把它轉到本機的服務。服務本身照樣只聽本機，這個設定只是讓它多認這幾個網址。
    """
    found = []
    for raw in public_url_entries(config):
        parsed = parse_public_url(raw)
        if parsed and parsed not in found:
            found.append(parsed)
    return found


def public_origin(config):
    """排第一個的對外網址，agent 出題時給使用者的就是它。沒有就回 None。"""
    found = public_origins(config)
    return found[0] if found else None


def is_private_address(host):
    """本機，或 Tailscale 配的位址（連線本身有加密）。"""
    if is_loopback(host):
        return True
    try:
        return ipaddress.ip_address(host) in TAILSCALE_NET
    except ValueError:
        return False


def exposure_warning(config):
    """有東西會走沒加密的網路、或設定有問題時，回一段提醒；都沒有就回空字串。"""
    plain = ('注意：收件匣%s %s，走的是沒加密的 HTTP。同一個網路上的人看得到網址裡的 token，'
             '拿到 token 就能用你的名義回答，等於直接對 agent 下指令。'
             '只在你信任的網路上這樣用，或改用 Tailscale。')
    notes = []
    host = str(config.get('host', ''))
    if not is_private_address(host):
        notes.append(plain % ('開在', host))
    for raw in public_url_entries(config):
        public = parse_public_url(raw)
        if not public:
            notes.append('注意：config.json 的 public_url 看不懂這個：%s，已忽略。'
                         '請寫成「https://主機名稱」這種形式，不要帶路徑。' % json.dumps(raw, ensure_ascii=False))
        elif public[0].startswith('http://') and not is_private_address(public[1].rsplit(':', 1)[0]):
            notes.append(plain % ('的 public_url 是', public[0]))
    return '\n'.join(notes)


def warn_exposure(config):
    warning = exposure_warning(config)
    if warning:
        print(warning, file=sys.stderr)


def write_json(path, data):
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + '.')  # 預設權限 600
    with os.fdopen(fd, 'w', encoding='utf-8') as fh:
        fh.write(json.dumps(data, ensure_ascii=False, indent=2))
    replace_file(tmp, path)


def replace_file(tmp, path, attempts=80):
    """把寫好的暫存檔換上去。Windows 上別的行程正開著目標檔時換不掉（PermissionError），
    那只會持續讀一個小檔的時間，所以等一下再試；其他平台一次就成功。"""
    for left in range(attempts - 1, -1, -1):
        try:
            return os.replace(tmp, path)
        except PermissionError:
            if not IS_WINDOWS or not left:
                try:
                    os.unlink(tmp)  # 換不上去就不要留下暫存檔
                except OSError:
                    pass
                raise
            time.sleep(0.025)


def now_iso():
    return datetime.now().astimezone().isoformat(timespec='seconds')


def project_of(cwd):
    try:
        out = subprocess.run(['git', '-C', str(cwd), 'rev-parse', '--show-toplevel'],
                             capture_output=True, timeout=5,
                             encoding='utf-8', errors='replace')  # git 印的是 UTF-8，不是系統碼頁
        if out.returncode == 0 and out.stdout.strip():
            return os.path.realpath(out.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        pass
    return os.path.realpath(str(cwd))


def same_project(a, b):
    """兩個專案路徑是不是同一個。Windows 的路徑不分大小寫，磁碟代號也可能一個大寫一個小寫。"""
    return bool(a) and bool(b) and os.path.normcase(a) == os.path.normcase(b)


def base_url(config):
    host = 'localhost' if config['host'] == '127.0.0.1' else config['host']
    return 'http://%s:%s/' % (host, config['port'])


def with_token(url, config):
    return url + ('?t=' + config['token'] if config.get('token') else '')


def local_page_url(config):
    return with_token(base_url(config), config)


def page_url(config):
    """給使用者打開的網址：有設 public_url 就給那個（他多半不在這台機器前面），否則給本機的。"""
    public = public_origin(config)
    return with_token(public[0] + '/', config) if public else local_page_url(config)


def print_urls(config):
    publics = public_origins(config)
    if publics:
        for origin, _ in publics:
            print('外部：' + with_token(origin + '/', config))
        print('本機：' + local_page_url(config))
    else:
        print(page_url(config))


# ---------- session 的動靜 ----------

def session_file(session_id):
    folder = home() / 'sessions'
    folder.mkdir(mode=0o700, exist_ok=True)
    return folder / hashlib.sha256(session_id.encode('utf-8')).hexdigest()[:32]


def touch_session(session_id):
    """記下這個 session 剛剛還有動靜。不會把「已結束」改回來：背景殘留的 wait 也會走到這裡。"""
    if not session_id:
        return
    now = time.time()
    try:
        path = session_file(session_id)
        path.touch(mode=0o600)
        os.utime(path, (now, now))
    except OSError:
        pass  # 記不下來不該擋住出題或拿回答


def last_seen(session_id):
    try:
        return session_file(session_id).stat().st_mtime
    except OSError:
        return 0.0  # 沒記錄過（例如舊版出的題）


def ended_file(session_id):
    path = session_file(session_id)
    return path.with_name(path.name + '.ended')


def mark_ended(session_id):
    """Claude Code 說這個 session 結束了（SessionEnd hook）：它的回答可以馬上交給同專案的其他對話。"""
    if not session_id:
        return
    try:
        ended_file(session_id).touch(mode=0o600)
    except OSError:
        pass


def session_ended(session_id):
    return bool(session_id) and ended_file(session_id).exists()


def revive_session(session_id):
    """這個 session 確定還在用（出題、送出 prompt、被 resume、自己來拿回答）：記下動靜並取消「已結束」。"""
    if not session_id:
        return
    try:
        ended_file(session_id).unlink(missing_ok=True)
    except OSError:
        pass
    touch_session(session_id)


def takeover_seconds():
    """出題的對話多久沒動靜才讓別人接手。0 表示只認 SessionEnd，不靠時間猜。"""
    try:
        hours = float(read_config(home() / 'config.json').get('takeover_hours', TAKEOVER_HOURS))
    except (OSError, TypeError, ValueError):
        hours = TAKEOVER_HOURS
    return max(hours, 0) * 3600


# ---------- 題目與事件 ----------

def file_sig(path):
    """檔案有沒有變過的記號：不用打開檔案。不存在回 None。"""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_mtime_ns, st.st_ctime_ns, st.st_size


QUESTION_CACHE = {}  # 檔名 -> (記號, 題目)：服務和等待程式會一直重讀，沒變過的檔不再打開


def load_questions(skip=()):
    """所有題目與摘要，照放進收件匣的先後排序。

    題號裡的時間只到秒，同一秒放進來的幾則光看題號分不出先後，所以用檔案的修改時間排，
    題號只在時間完全相同時當備援。skip 是不需要的題號，連檔案都不打開（題號就是檔名）。
    回傳的題目是快取裡的那一份，呼叫端不要直接改它。
    """
    found = []
    seen = set()
    folder = str(home() / 'questions')
    try:
        entries = list(os.scandir(folder))
    except OSError:
        entries = []
    for entry in entries:
        if not entry.name.endswith('.json'):
            continue
        seen.add(entry.path)
        if entry.name[:-5] in skip:
            continue
        try:
            st = entry.stat()  # Windows 上這是列目錄時就拿到的，不用開檔
            sig = (st.st_mtime_ns, st.st_ctime_ns, st.st_size)
            cached = QUESTION_CACHE.get(entry.path)
            if not cached or cached[0] != sig:
                with open(entry.path, encoding='utf-8') as fh:
                    cached = (sig, json.load(fh))
                QUESTION_CACHE[entry.path] = cached
            found.append((st.st_mtime_ns, entry.name, cached[1]))
        except (OSError, ValueError):
            continue
    for path in [p for p in list(QUESTION_CACHE) if p not in seen]:
        QUESTION_CACHE.pop(path, None)
    return [item for _, _, item in sorted(found, key=lambda t: (t[0], t[1]))]


def events_path():
    return home() / 'events.jsonl'


class EventLog:
    """events.jsonl 的讀寫，全部包在同一把檔案鎖裡。"""

    def __enter__(self):
        self.lock = FileLock(home() / 'events.lock').__enter__()
        try:
            fd = os.open(events_path(), os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
            self.fh = os.fdopen(fd, 'a+', encoding='utf-8', newline='\n')  # 各平台都寫 LF
            if fcntl:  # 舊版只鎖資料檔本身；升級途中舊版的服務可能還在跑，這把鎖也拿，兩邊才互斥
                fcntl.flock(self.fh, fcntl.LOCK_EX)
        except BaseException:
            self.lock.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, *exc):
        if fcntl:
            fcntl.flock(self.fh, fcntl.LOCK_UN)
        self.fh.close()
        self.lock.__exit__(*exc)

    def read(self):
        self.fh.seek(0)
        out = []
        for line in self.fh:
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
        return out

    def append(self, events):
        for event in events:
            self.fh.write(json.dumps(event, ensure_ascii=False) + '\n')
        self.fh.flush()
        os.fsync(self.fh.fileno())

    def rewrite(self, events):
        """整份換掉（清理用）。直接改寫原檔：Windows 上別的行程開著檔案時換不掉，改寫原檔各平台都行。"""
        self.fh.seek(0)
        self.fh.truncate()
        self.append(events)


EVENTS_CACHE = {}  # 路徑 -> (記號, 事件)


def read_events():
    """全部事件。檔案沒變過就用上次解析好的；回傳的清單不要直接改。"""
    path = str(events_path())
    sig = file_sig(path)
    if sig is None:
        return []
    cached = EVENTS_CACHE.get(path)
    if cached and cached[0] == sig:
        return cached[1]
    with EventLog() as log:
        events = log.read()
        sig = file_sig(path)  # 在鎖裡再拿一次：和剛讀到的內容是同一版
    EVENTS_CACHE[path] = (sig, events)
    return events


def settled_ids(events):
    """已經收起、回答也都送到的題號：不會再有東西要交給 agent。"""
    closed, delivered, pending = set(), set(), set()
    for e in events:
        if e.get('kind') == 'closed':
            closed.add(e.get('question_id'))
        elif e.get('kind') == 'delivered':
            delivered.add(e.get('ref'))
    for e in events:
        if e.get('kind') == 'answer' and e.get('event_id') not in delivered:
            pending.add(e.get('question_id'))
    return closed - pending


def build_state(events=None, active_only=False):
    """active_only：略過已經了結的題目。只想知道有什麼要交給 agent 時用，不必打開幾百個舊檔。"""
    if events is None:
        events = read_events()
    skip = settled_ids(events) if active_only else ()
    questions = {q['id']: dict(q, answers=[], closed=False) for q in load_questions(skip)}
    delivered = set()
    for e in events:
        if e.get('kind') == 'delivered':
            delivered.add(e.get('ref'))
    for e in events:
        q = questions.get(e.get('question_id'))
        if not q:
            continue
        if e.get('kind') == 'answer':
            q['answers'].append(dict(e, delivered=e['event_id'] in delivered))
        elif e.get('kind') == 'closed':
            q['closed'] = True
    items = sorted(questions.values(), key=lambda q: q['created'])
    return {'questions': items}


# 這些字放在標題的「：」前面時只是說明狀態，不是主題，不能拿來分組
STATUS_WORDS = {'完成', '已完成', '更新', '進度', '進度更新', '狀態', '狀態更新', '最新狀態', '摘要', '完成摘要',
                '報告', '回報', '通知', '結果', '放棄', '擱置', '暫停', '修正', '補充',
                'done', 'update', 'status', 'report', 'summary', 'progress', 'fix', 'fixed', 'result'}


def topic_of(q):
    """這則摘要講的是哪個主題。agent 有給 --topic 就用它；沒給就取標題「：」前面那段
    （慣例是「登入頁改版：完成，已合進 main」），都沒有就用整個標題。"""
    topic = q.get('topic')
    if not (isinstance(topic, str) and topic.strip()):
        title = str(q.get('title') or '')
        head = re.split(r'：|:\s', title, maxsplit=1)[0]
        topic = title if not head.strip() or head.strip().casefold() in STATUS_WORDS else head
    return ' '.join(topic.split()).casefold()


def report_group(q):
    """同一個專案、同一個來源、同一個主題的摘要算同一組，網頁上收成一張卡。"""
    raw = json.dumps([q.get('project') or '', q.get('from') or '', topic_of(q)], ensure_ascii=False)
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()[:16]


CLOSED_PAGE = 100  # 「已收起」分頁一次給最近幾題


def page_state():
    """網頁每幾秒輪詢一次的內容：只給還沒收起的題目，收起的只給數量。

    收起的題目會一直累積（預設留 30 天），全部帶著輪詢，資料量會到 MB 級，
    網路慢時每次都逾時。收起的題目改成點開「已收起」分頁時才另外拿（closed_state）。
    """
    items = build_state()['questions']
    pending = [dict(q, group=report_group(q)) if q.get('kind') == 'report' else q
               for q in items if not q['closed']]
    # 完成摘要、回覆收起後就等著被刪，「已收起」分頁不列它們，數量也不算
    closed = sum(1 for q in items if q['closed'] and not is_read_only(q))
    return {'questions': pending, 'closed_count': closed}


def closed_state(limit=CLOSED_PAGE):
    """「已收起」分頁的內容：最近收起的在前，最多 limit 題，另附總數。"""
    closed = [q for q in build_state()['questions'] if q['closed'] and not is_read_only(q)]
    closed.reverse()  # build_state 已照出題時間排好（同一秒的照檔案先後），倒過來就是新的在前
    return {'questions': closed[:limit], 'closed_count': len(closed)}


def etag_of(body):
    return 'W/"%s"' % hashlib.sha256(body).hexdigest()[:32]


def etag_matches(header, etag):
    """If-None-Match 有沒有對到。比對時不分強弱（W/），也接受用逗號列好幾個：
    Cloudflare 這類代理壓縮回應時會把 ETag 改成弱的。"""
    if not header:
        return False
    if header.strip() == '*':
        return True
    plain = etag[2:] if etag.startswith('W/') else etag
    for tag in header.split(','):
        tag = tag.strip()
        if (tag[2:] if tag.startswith('W/') else tag) == plain:
            return True
    return False


def asker_gone(q, now, limit):
    """出題的 session 是不是不在了。

    明確結束（SessionEnd）就算；沒有明確結束的（當機、被強制關掉）看它多久沒動靜。
    只是閒置、Claude Code 還開著的對話不算不在。
    """
    asker = q.get('session')
    if session_ended(asker):
        return True
    if limit <= 0:
        return False
    seen = last_seen(asker)
    if not seen:  # 沒有動靜記錄（舊版出的題）：從出題時間起算
        try:
            seen = datetime.fromisoformat(q['created']).timestamp()
        except (KeyError, TypeError, ValueError):
            seen = 0.0
    return now - seen > limit


def deliverable(session_id, cwd, events=None, project=None):
    """這個 session 該拿到、還沒拿過的回答。project 可以先算好傳進來，省掉每次問 git。"""
    project = project or project_of(cwd)
    now = time.time()
    limit = takeover_seconds()
    out = []
    for q in build_state(events, active_only=True)['questions']:
        asker = q.get('session')
        own = bool(asker) and asker == session_id  # 出題的就是這個 session：不管現在在哪個資料夾
        if not own and not same_project(q.get('project'), project):
            continue
        if not own and asker and not asker_gone(q, now, limit):
            continue  # 出題的對話還在：只有它自己能拿
        out.extend((q, a) for a in q['answers'] if not a['delivered'])
    return out


READ_ONLY_KINDS = ('report', 'reply')  # 給使用者讀的：讀完就刪，有寫意見才送回 agent


def is_read_only(q):
    return q.get('kind') in READ_ONLY_KINDS


def format_answers(pairs):
    lines = ['收件匣：使用者回覆了 %d 則。' % len(pairs)]
    for q, a in pairs:
        lines.append('')
        if q.get('kind') == 'report':
            lines.append('【%s】完成摘要：%s' % (q['id'], q['title']))
            lines.append('使用者看完這則摘要，有意見：' + a.get('text', ''))
            continue
        if q.get('kind') == 'reply':
            lines.append('【%s】你對使用者提問的回覆：%s' % (q['id'], q['title']))
            lines.append('使用者看完回覆，追問：' + a.get('text', ''))
            continue
        lines.append('【%s】%s' % (q['id'], q['title']))
        if a.get('choice') == 'ack':
            lines.append('使用者：我知道了')
        elif a.get('choice'):
            lines.append('使用者選：%s %s' % (a['choice'], a.get('choice_label', '')))
        if a.get('text'):
            lines.append('補充：' + a['text'])
    lines.append('')
    if not all(is_read_only(q) for q, _ in pairs):
        lines.append('照回覆繼續做；這件處理完可跑 inbox close <題號> 把它收起來。')
    else:
        lines.append('照意見或追問處理；那幾則已經從使用者的畫面刪掉，不用再收。')
    return '\n'.join(lines)


def emit_answers(pairs):
    """把回答印到 stdout 並確實送出；印不出去會丟例外，呼叫端就不會把它標成已送達。"""
    sys.stdout.write(format_answers(pairs) + '\n')
    sys.stdout.flush()


def delivered_path():
    return home() / 'delivered.json'


def remember_delivered(session_id, pairs):
    """留一份交出去的原文。摘要和回覆的意見一送達就連同紀錄刪掉，萬一 agent 沒看到，要有地方找回來。
    要在 EventLog 的鎖裡呼叫。"""
    try:
        try:
            kept = json.loads(delivered_path().read_text(encoding='utf-8'))
        except (OSError, ValueError):
            kept = []
        kept = kept if isinstance(kept, list) else []
        kept += [{'at': now_iso(), 'session': session_id, 'project': q.get('project'), 'id': q['id'],
                  'text': '\n'.join(format_answers([(q, a)]).split('\n')[2:-2])} for q, a in pairs]
        write_json(delivered_path(), kept[-DELIVERED_KEEP:])
    except OSError:
        pass  # 記不下來不該擋住交付


def take(session_id, cwd, emit=None, project=None):
    """取出回答並標成已送達；同一把鎖裡做，兩個 session 不會拿到同一則。

    有給 emit 時，先把回答交出去、成功了才寫「已送達」。中途被砍掉（例如 hook 逾時）
    的話這則會留到下次再送：寧可重送一次，也不要網頁顯示已收到、agent 卻沒拿到。
    """
    with EventLog() as log:
        pairs = deliverable(session_id, cwd, log.read(), project)
        if pairs and emit:
            emit(pairs)
        if pairs:
            remember_delivered(session_id, pairs)
        log.append([{'event_id': str(uuid.uuid4()), 'kind': 'delivered', 'ref': a['event_id'],
                     'session': session_id, 'at': now_iso()} for _, a in pairs])
        # 完成摘要讀完就不留：意見已經交給 agent，這則摘要連同紀錄一起刪掉
        remove_questions(log, {q['id'] for q, _ in pairs if is_read_only(q)})
    return pairs


def remove_file(path, attempts=40):
    """刪檔。Windows 上別的行程正讀著時刪不掉，那只有一瞬間，等一下再試。"""
    for left in range(attempts - 1, -1, -1):
        try:
            return path.unlink(missing_ok=True)
        except PermissionError:
            if not IS_WINDOWS or not left:
                raise
            time.sleep(0.025)


def remove_questions(log, ids):
    """把這些題目連同它們的回答、送達、收起紀錄整個刪掉。要在 EventLog 的鎖裡呼叫。回傳刪掉幾個檔。"""
    gone = set(ids)
    if not gone:
        return 0
    events = log.read()
    answers = {e.get('event_id') for e in events
               if e.get('kind') == 'answer' and e.get('question_id') in gone}
    log.rewrite([e for e in events
                 if e.get('question_id') not in gone and e.get('ref') not in answers])
    removed = 0
    for path in (home() / 'questions').glob('*.json'):
        if path.stem in gone:
            remove_file(path)
            removed += 1
    return removed


def prune(days):
    """刪掉收起超過 days 天的題目和它們的事件，以及同樣久沒動靜的 session 記錄。回傳刪掉幾題。

    只動已經收起的題目；還沒回答、或回答了還沒收起的，放再久也不刪。
    """
    cutoff = time.time() - days * 86400
    with EventLog() as log:
        events = log.read()
        closed_at = {}
        for e in events:
            if e.get('kind') != 'closed':
                continue
            try:
                when = datetime.fromisoformat(e['at']).timestamp()
            except (KeyError, TypeError, ValueError):
                continue
            closed_at[e.get('question_id')] = max(when, closed_at.get(e.get('question_id'), 0))
        removed = remove_questions(log, {qid for qid, when in closed_at.items() if when < cutoff})
    sessions = home() / 'sessions'
    if sessions.is_dir():
        for path in sessions.iterdir():
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
            except OSError:
                continue
    return removed


def keep_days_of(config):
    """收起的題目留幾天。回 0 表示不自動清：設成 0，或設定值看不懂時（寧可不刪）。"""
    try:
        days = float(config.get('keep_days', KEEP_DAYS))
    except (TypeError, ValueError):
        return 0
    return days if days > 0 else 0


def auto_prune(days):
    """服務啟動時清一次，之後每天清一次。"""
    while True:
        try:
            removed = prune(days)
            if removed:
                print('自動清掉 %d 題（收起超過 %g 天的）' % (removed, days), flush=True)
        except Exception:
            pass  # 清不了不該影響服務，下一輪再試
        time.sleep(PRUNE_EVERY_SECONDS)


def check_revision(q, shown):
    """shown 是使用者畫面上那一版的版次。送出的當下內容已經被 inbox edit 改過，就不收：
    他看到的和現在的不是同一份。沒帶版次的（舊網頁）照收。"""
    if shown is not None and shown != q.get('rev', 0):
        raise ValueError('「%s」剛剛被更新過，請看過新內容再送一次' % q.get('title', ''))


def validate_dismissal(payload, questions):
    """使用者要直接刪掉的完成摘要。回傳確實存在、可以刪的題號；已經不在的略過（重複按不算錯）。"""
    ids = payload.get('ids') if isinstance(payload, dict) else None
    if not isinstance(ids, list) or not ids or len(ids) > 500:
        raise ValueError('ids 必須是非空陣列')
    revs = payload.get('revs')
    revs = revs if isinstance(revs, dict) else {}
    found = []
    for qid in ids:
        if not isinstance(qid, str):
            raise ValueError('題號格式不對')
        q = questions.get(qid)
        if not q:
            continue
        if not is_read_only(q):
            raise ValueError('只有完成摘要和回覆可以直接刪除；題目要回答，或由 agent 收起')
        check_revision(q, revs.get(qid))
        found.append(qid)
    return found


def validate_answers(payload, questions):
    answers = payload.get('answers') if isinstance(payload, dict) else None
    if not isinstance(answers, list) or not answers:
        raise ValueError('answers 必須是非空陣列')
    events = []
    seen = set()
    for item in answers:
        qid = item.get('question_id') if isinstance(item, dict) else None
        q = questions.get(qid) if isinstance(qid, str) else None
        if not q:
            raise ValueError('找不到題目')
        if q.get('closed'):
            raise ValueError('這題已經收起來了')
        if q.get('answers') or q['id'] in seen:
            raise ValueError('這題已經回答過了')
        check_revision(q, item.get('rev'))
        seen.add(q['id'])
        choice = item.get('choice') or ''
        text = item.get('text') or ''
        if not isinstance(choice, str) or not isinstance(text, str) or len(text) > MAX_TEXT:
            raise ValueError('欄位格式不對')
        labels = {o['key']: o['label'] for o in q.get('options', [])}
        if is_read_only(q):
            if choice not in ('', 'ack'):
                raise ValueError('完成摘要和回覆沒有選項可以選')
            if not text.strip():
                raise ValueError('沒有意見或追問的話直接刪除就好，不用送出')
            choice = 'ack'
        elif q.get('kind') == 'info':
            if choice not in ('', 'ack'):
                raise ValueError('知會題只能按「我知道了」')
            choice = 'ack'
        elif choice and choice not in labels:
            raise ValueError('選項不存在')
        if not choice and not text.strip():
            raise ValueError('沒有選擇也沒有補充')
        events.append({'event_id': str(uuid.uuid4()), 'kind': 'answer', 'question_id': q['id'],
                       'choice': choice, 'choice_label': labels.get(choice, ''),
                       'text': text.strip(), 'at': now_iso()})
    return events


# ---------- LINE 通知 ----------
#
# 有新的題目、知會題、回覆或完成摘要，而且「最新一則」放進來後 wait_minutes（預設 30）分鐘都沒有回應，
# 就推一則 LINE 給你。只推各分頁的數量和不帶 token 的網址，題目標題與內容一律不出收件匣。
# 每則項目只通知一次；勿擾時段內到期的先累積，時段結束才發。
# channel access token 放在 line.json，不放 config.json、不寫進 log。

NOTIFY_KINDS = ('ask', 'info', 'reply', 'report')
NOTIFY_WAIT_MINUTES = 30
NOTIFY_QUIET_HOURS = ('23:00', '07:00')
RETRY_KEY_HOURS = 23  # LINE 的 X-Line-Retry-Key 24 小時內有效，留一小時餘裕


def parse_clock(text):
    """'07:00' 變成一天裡的第幾分鐘；看不懂回 None。"""
    try:
        hour, minute = str(text).strip().split(':')
        hour, minute = int(hour), int(minute)
    except (ValueError, AttributeError):
        return None
    if 0 <= hour <= 23 and 0 <= minute <= 59:
        return hour * 60 + minute
    return None


def line_notify_settings(config):
    """config.json 的 line_notify 整理成固定的樣子。沒寫、或 enabled 不是 true，就是關的。

    看不懂的值用預設，不讓一個打錯的欄位把整個通知弄掉；只有網址寫錯會不放連結（寧可不放，不放錯的）。
    """
    raw = config.get('line_notify')
    raw = raw if isinstance(raw, dict) else {}
    try:
        wait = float(raw.get('wait_minutes', NOTIFY_WAIT_MINUTES))
    except (TypeError, ValueError):
        wait = NOTIFY_WAIT_MINUTES
    kinds = raw.get('kinds', list(NOTIFY_KINDS))
    if not isinstance(kinds, list):
        kinds = list(NOTIFY_KINDS)
    kinds = tuple(k for k in NOTIFY_KINDS if k in kinds)
    quiet = raw.get('quiet_hours', list(NOTIFY_QUIET_HOURS))
    if quiet is None or quiet == [] or quiet == '':
        quiet = None
    elif isinstance(quiet, list) and len(quiet) == 2 and None not in map(parse_clock, quiet):
        quiet = (parse_clock(quiet[0]), parse_clock(quiet[1]))
        if quiet[0] == quiet[1]:
            quiet = None
    else:
        quiet = (parse_clock(NOTIFY_QUIET_HOURS[0]), parse_clock(NOTIFY_QUIET_HOURS[1]))
    parsed = parse_public_url(raw.get('url'))
    return {'enabled': raw.get('enabled') is True, 'wait_seconds': max(wait, 0) * 60,
            'kinds': kinds, 'quiet': quiet, 'url': parsed[0] if parsed else '',
            'url_invalid': bool(raw.get('url')) and not parsed}


def in_quiet_hours(when, quiet):
    """when（datetime，機器的當地時間）是不是在勿擾時段裡。時段可以跨午夜，例如 23:00 到 07:00。"""
    if not quiet:
        return False
    start, end = quiet
    minute = when.hour * 60 + when.minute
    if start < end:
        return start <= minute < end
    return minute >= start or minute < end


def created_ts(q):
    try:
        return datetime.fromisoformat(q['created']).timestamp()
    except (KeyError, TypeError, ValueError):
        return 0.0  # 看不懂就當成很久以前放的：寧可早點通知，不要永遠不通知


def awaiting_response(q, kinds):
    """這則還在等你：種類在通知範圍內、沒被收起、也還沒有回答。
    完成摘要和回覆按「已讀，刪除」後檔案就不在了，自然不會出現在這裡。"""
    return q.get('kind', 'ask') in kinds and not q.get('closed') and not q.get('answers')


def due_batch(items, notified, now, settings):
    """這一輪該發的那一批；還不該發回空清單。

    items 是 build_state 的題目，notified 是已經通知過的題號，now 是 time.time()。
    以「最新一則」計時：還沒通知過的項目裡最新那則放進來滿 wait 才發，期間每進來一則就重新計時，
    發的時候把這段時間累積的全部算進去。勿擾時段內不發，時段一結束就發。
    """
    batch = [q for q in items if q['id'] not in notified and awaiting_response(q, settings['kinds'])]
    if not batch:
        return []
    newest = max(created_ts(q) for q in batch)
    if now - newest < settings['wait_seconds']:
        return []
    if in_quiet_hours(datetime.fromtimestamp(now), settings['quiet']):
        return []
    return sorted(batch, key=created_ts)


def notify_text(batch, settings, now):
    """推到 LINE 的那段字：只有各分頁的數量、最早一則的時間和網址，不帶題目標題、內容與 token。"""
    asks = sum(1 for q in batch if q.get('kind', 'ask') in ('ask', 'info'))
    replies = sum(1 for q in batch if q.get('kind') == 'reply')
    reports = len({report_group(q) for q in batch if q.get('kind') == 'report'})  # 同主題算一則，和網頁的數字一致
    parts = []
    if asks:
        parts.append('待回答 %d 題' % asks)
    if replies:
        parts.append('回覆你的問題 %d 則' % replies)
    if reports:
        parts.append('完成摘要 %d 則' % reports)
    earliest = datetime.fromtimestamp(min(created_ts(q) for q in batch))
    today = datetime.fromtimestamp(now).date()
    stamp = earliest.strftime('%H:%M') if earliest.date() == today else \
        '%d/%d %s' % (earliest.month, earliest.day, earliest.strftime('%H:%M'))
    wait = settings['wait_seconds'] / 60
    text = '收件匣：%s（最早一則 %s 放入，已超過 %s 分鐘）' % ('、'.join(parts), stamp, '%g' % wait)
    if settings['url']:
        text += '\n' + settings['url'] + '/?openExternalBrowser=1'
    return text


def line_secret_path():
    return home() / 'line.json'


def read_line_secret():
    """line.json 的 channel_access_token 和 user_id；沒有檔、讀不懂或缺欄位回 None。"""
    path = line_secret_path()
    try:
        data = json.loads(path.read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    token = data.get('channel_access_token')
    user = data.get('user_id')
    if not isinstance(token, str) or not token.strip() or not isinstance(user, str) or not user.strip():
        return None
    return {'token': token.strip(), 'user_id': user.strip()}


def secret_too_open(path):
    """POSIX 上 line.json 別人讀得到就提醒。Windows 的權限靠 ACL，這裡判斷不了，README 有 icacls 的做法。"""
    if IS_WINDOWS:
        return False
    try:
        return bool(path.stat().st_mode & 0o077)
    except OSError:
        return False


class LineError(Exception):
    """kind：retry 下一輪用同一個 retry key 再送；auth token 或收件人有問題，換了 line.json 才再試；
    quota 這個月的額度用完了，下個月才再試。"""

    def __init__(self, kind, detail):
        Exception.__init__(self, detail)
        self.kind = kind


def push_line(secret, text, retry_key, opener=None):
    """呼叫 LINE 的 push API 發一則文字給你。成功（含 409：同一個 retry key 已經送過）就回傳，失敗丟 LineError。
    錯誤訊息只留狀態碼和 LINE 回的說明，不帶 token。"""
    import urllib.error
    import urllib.request
    opener = opener or urllib.request.urlopen
    body = json.dumps({'to': secret['user_id'], 'messages': [{'type': 'text', 'text': text}]},
                      ensure_ascii=False).encode('utf-8')
    req = urllib.request.Request(LINE_PUSH_URL, data=body, method='POST', headers={
        'Content-Type': 'application/json',
        'Authorization': 'Bearer ' + secret['token'],
        'X-Line-Retry-Key': retry_key})
    try:
        with opener(req, timeout=15) as resp:
            resp.read()
        return
    except urllib.error.HTTPError as exc:
        status = exc.code
        try:
            detail = json.loads(exc.read().decode('utf-8')).get('message', '')
        except Exception:
            detail = ''
    except (OSError, ValueError) as exc:  # 連不上、逾時、DNS 等
        raise LineError('retry', '連不上 LINE（%s）' % type(exc).__name__)
    if status == 409:
        return  # 同一個 retry key 的請求 LINE 已經收過了，不會重複送
    detail = 'HTTP %d %s' % (status, str(detail)[:200])
    if status == 429 and 'monthly limit' in detail.lower():
        raise LineError('quota', detail)
    if status in (400, 401, 403, 404):
        raise LineError('auth', detail)
    raise LineError('retry', detail)  # 429 頻率限制、5xx：下一輪再試


def notify_state_path():
    return home() / 'notify-state.json'


def read_notify_state():
    try:
        data = json.loads(notify_state_path().read_text(encoding='utf-8'))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    notified = data.get('notified')
    pending = data.get('pending')
    return {'notified': [i for i in notified if isinstance(i, str)] if isinstance(notified, list) else [],
            'pending': pending if isinstance(pending, dict) else None,
            'quota_month': data.get('quota_month') if isinstance(data.get('quota_month'), str) else ''}


class LineNotifier:
    """服務裡的 LINE 通知。tick() 每輪被呼叫一次；把 now、opener 換掉就能在測試裡跑。"""

    def __init__(self, settings, opener=None, log=None):
        self.settings = settings
        self.opener = opener
        self.log = log or (lambda msg: print(msg, flush=True))
        self.warned = set()  # 同一件事只在 log 記一次
        self.auth_blocked = None  # token 有問題時記下當時 line.json 的修改時間，換了檔才再試

    def warn_once(self, key, message):
        if key not in self.warned:
            self.warned.add(key)
            self.log(message)

    def tick(self, now=None, items=None):
        """看一輪，該發就發。回傳這輪送出的項目數（沒送是 0）。"""
        now = time.time() if now is None else now
        settings = self.settings
        if not settings['enabled']:
            return 0
        path = line_secret_path()
        secret = read_line_secret()
        if not secret:
            self.warn_once('secret', 'LINE 通知已開啟，但 %s 不存在或缺 channel_access_token／user_id，先不發。' % path)
            return 0
        self.warned.discard('secret')
        if secret_too_open(path):
            self.warn_once('open', '提醒：%s 別人也讀得到，建議 chmod 600。' % path)
        if settings['url_invalid']:
            self.warn_once('url', 'line_notify 的 url 看不懂（只收 https://主機[:埠]），通知先不放連結。')
        try:
            mtime = path.stat().st_mtime_ns
        except OSError:
            mtime = None
        if self.auth_blocked is not None:
            if mtime == self.auth_blocked:
                return 0
            self.auth_blocked = None  # line.json 換過了：再試一次
        state = read_notify_state()
        month = datetime.fromtimestamp(now).strftime('%Y-%m')
        if state['quota_month'] == month:
            return 0  # 這個月額度用完了，下個月 1 日才再試
        if items is None:
            items = build_state()['questions']
        notified = set(state['notified'])
        pending = state['pending']
        if pending and now - float(pending.get('since') or 0) > RETRY_KEY_HOURS * 3600:
            pending = None  # retry key 快過期了：丟掉，下面重新組一批
        if pending:
            ids = [i for i in pending.get('ids', []) if isinstance(i, str)]
            text, key = pending.get('text', ''), pending.get('key', '')
        else:
            batch = due_batch(items, notified, now, settings)
            if not batch:
                return 0
            ids = [q['id'] for q in batch]
            text, key = notify_text(batch, settings, now), str(uuid.uuid4())
            pending = {'ids': ids, 'text': text, 'key': key, 'since': now}
        try:
            push_line(secret, text, key, self.opener)
        except LineError as exc:
            if exc.kind == 'retry':
                self.save(state, notified, pending, '')
                self.warn_once('retry:' + key, 'LINE 通知這次沒送出（%s），下一輪用同一個 retry key 再試。' % exc)
                return 0
            self.save(state, notified, None, month if exc.kind == 'quota' else state['quota_month'])
            if exc.kind == 'quota':
                self.log('LINE 這個月的免費額度用完了（%s），本月不再推，網頁收件匣照常。' % exc)
            else:
                self.auth_blocked = mtime
                self.log('LINE 拒絕這次推播（%s）：請檢查 %s 的 token 與 user_id，改好後會自動再試。' % (exc, path))
            return 0
        keep = {q['id'] for q in items}  # 已經不在的題目不用再記
        self.save(state, (notified & keep) | set(ids), None, state['quota_month'])
        self.log('LINE 通知已送出（%d 則項目）。' % len(ids))
        return len(ids)

    def save(self, state, notified, pending, quota_month):
        write_json(notify_state_path(), {'notified': sorted(notified), 'pending': pending,
                                         'quota_month': quota_month})


def watch_line_notify(notifier):
    while True:
        try:
            notifier.tick()
        except Exception as exc:  # 通知出錯不該影響收件匣本身，下一輪再試
            notifier.warn_once('crash:' + type(exc).__name__, 'LINE 通知出錯（%s），下一輪再試。' % type(exc).__name__)
        time.sleep(NOTIFY_CHECK_SECONDS)


# ---------- 網頁服務 ----------

class Handler(BaseHTTPRequestHandler):
    config = None
    last_request = 0.0  # 最後一次有人連進來的時間，閒置自動結束用

    def log_message(self, fmt, *args):
        pass

    def local_hosts(self):
        port = self.config['port']
        hosts = {'%s:%s' % (self.config['host'], port)}
        if is_loopback(self.config['host']):
            hosts |= {'localhost:%s' % port, '127.0.0.1:%s' % port}
        return hosts

    def allowed_hosts(self):
        return self.local_hosts() | {host for _, host in public_origins(self.config)}

    def allowed_origins(self):
        return {'http://' + h for h in self.local_hosts()} | {origin for origin, _ in public_origins(self.config)}

    def check(self, api):
        # Host 與 Origin 各自對白名單：前面有代理時，Host 可能是對外的名稱，也可能被代理改成本機位址
        host = self.headers.get('Host', '').lower()
        if host not in self.allowed_hosts():
            return self.send_text(403, 'Host 不符')
        origin = self.headers.get('Origin')
        if origin and origin.lower() not in self.allowed_origins():
            return self.send_text(403, 'Origin 不符')
        token = self.config.get('token')
        given = self.headers.get('X-Inbox-Token', '')
        # 轉成 bytes 再比：compare_digest 遇到非 ASCII 的字串會丟例外
        if api and token and not secrets.compare_digest(given.encode('utf-8'), token.encode('utf-8')):
            return self.send_text(401, '需要 token')
        return True

    def send_text(self, code, text, ctype='text/plain; charset=utf-8', extra=None):
        body = text.encode('utf-8')
        compress = len(body) > 1024 and 'gzip' in self.headers.get('Accept-Encoding', '').lower()
        if compress:
            body = gzip.compress(body, compresslevel=6, mtime=0)  # JSON 與頁面壓縮後只剩幾分之一
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        if compress:
            self.send_header('Content-Encoding', 'gzip')
        if len(text) > 1024:
            self.send_header('Vary', 'Accept-Encoding')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        for name, value in (extra or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)
        return False

    def send_json(self, data):
        """送 JSON，帶 ETag。網頁輪詢時把上次的 ETag 放在 If-None-Match 帶回來，
        內容沒變就只回 304、不帶內容：大部分輪詢幾乎不用傳東西。"""
        text = json.dumps(data, ensure_ascii=False)
        etag = etag_of(text.encode('utf-8'))
        if etag_matches(self.headers.get('If-None-Match'), etag):
            self.send_response(304)
            self.send_header('ETag', etag)
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            return
        self.send_text(200, text, 'application/json; charset=utf-8', extra={'ETag': etag})

    def send_page(self):
        """送出頁面。CSP 只放行這一次回應帶 nonce 的那段 script，也不准頁面連到外面：
        就算題目文字的跳脫哪天漏了，塞進來的 script 不會跑，資料也送不出去。"""
        nonce = secrets.token_urlsafe(16)
        page = PAGE.read_text(encoding='utf-8').replace('<script>', '<script nonce="%s">' % nonce, 1)
        page = page.replace('<!--version-->', html.escape(plugin_version() and 'v' + plugin_version()), 1)
        csp = "; ".join([
            "default-src 'none'", "script-src 'nonce-%s'" % nonce, "style-src 'unsafe-inline'",
            "connect-src 'self'", "base-uri 'none'", "form-action 'none'", "frame-ancestors 'none'"])
        self.send_text(200, page, 'text/html; charset=utf-8',
                       extra={'Content-Security-Policy': csp, 'X-Frame-Options': 'DENY'})

    def do_GET(self):
        Handler.last_request = time.time()
        path = self.path.split('?', 1)[0]
        if path == '/':
            if self.check(api=False):
                self.send_page()
        elif path == '/api/health':  # 給 inbox 指令確認服務活著：不讀題目，機器再忙也回得快
            if self.check(api=True):
                self.send_text(200, json.dumps({'inbox': True, 'version': plugin_version()}), 'application/json')
        elif path in ('/api/state', '/api/closed'):
            if self.check(api=True):
                if path == '/api/state':
                    state = page_state()
                else:
                    query = parse_qs(urlsplit(self.path).query)
                    try:
                        limit = max(1, min(int(query.get('limit', [CLOSED_PAGE])[0]), 1000))
                    except ValueError:
                        limit = CLOSED_PAGE
                    state = closed_state(limit)
                self.send_json(state)
        else:
            self.send_text(404, 'not found')

    def do_POST(self):
        Handler.last_request = time.time()
        try:
            length = int(self.headers.get('Content-Length') or 0)
        except ValueError:
            length = None
        # 先把請求本文讀完再回錯誤：Windows 關掉還有未讀資料的連線會送 RST，
        # 對方收不到 403／404，只看到連線被重設（WinError 10053／10054）。
        raw = self.rfile.read(length) if length and 0 < length <= MAX_BODY else None
        if self.path not in ('/api/answer', '/api/dismiss'):
            return self.send_text(404, 'not found')
        if not self.check(api=True):
            return
        if not self.headers.get('Content-Type', '').startswith('application/json'):
            return self.send_text(415, '只收 JSON')
        if length is None:
            return self.send_text(400, 'Content-Length 不是數字')
        if raw is None:
            return self.send_text(413, '內容太大或是空的')
        try:
            payload = json.loads(raw.decode('utf-8'))
            with EventLog() as log:  # 檢查和寫入在同一把鎖裡：連點兩下也只會存一則
                questions = {q['id']: q for q in build_state(log.read())['questions']}
                if self.path == '/api/dismiss':
                    removed = remove_questions(log, validate_dismissal(payload, questions))
                    return self.send_text(200, json.dumps({'removed': removed}), 'application/json')
                events = validate_answers(payload, questions)
                # 對完成摘要的意見一送出就把摘要收起：使用者這邊算讀完了，剩下的是把意見交給 agent
                closing = [{'event_id': str(uuid.uuid4()), 'kind': 'closed', 'question_id': e['question_id'],
                            'at': e['at']} for e in events if is_read_only(questions[e['question_id']])]
                log.append(events + closing)
        except ValueError as exc:
            return self.send_text(400, str(exc))
        self.send_text(200, json.dumps({'stored': len(events)}), 'application/json')


class InboxServer(ThreadingHTTPServer):
    """Windows 上不能沿用預設的 SO_REUSEADDR：那裡它允許兩個行程同時綁同一個埠，
    兩個服務會一起活著、輪流接請求。改成獨佔，搶輸的那個照樣綁不到就結束。"""
    allow_reuse_address = not IS_WINDOWS

    def server_bind(self):
        import socketserver
        if IS_WINDOWS:
            import socket
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        # 不走 HTTPServer.server_bind：它會用 getfqdn 反查主機名稱，macOS 上可能卡十幾秒，
        # 出題的那一方等不到服務就會回報「服務沒起來」。查到的名稱我們也用不到。
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def idle_too_long(last_request, now, idle_seconds, waiting):
    """沒有等使用者回答的題目，而且很久沒人連進來：服務可以收工了。"""
    return idle_seconds > 0 and waiting == 0 and now - last_request > idle_seconds


def watch_idle(server, idle_seconds):
    while True:
        time.sleep(IDLE_CHECK_SECONDS)
        try:
            waiting = sum(1 for q in build_state()['questions'] if not q['closed'] and not q['answers'])
        except Exception:
            continue  # 讀不到狀態就先不停，下一輪再看
        if idle_too_long(Handler.last_request, time.time(), idle_seconds, waiting):
            print('沒有待回答的題目，也很久沒人連線，服務自動結束；下次出題會自動再啟動。', flush=True)
            server.shutdown()
            return


def serve(config):
    Handler.config = config
    Handler.last_request = time.time()
    try:
        server = InboxServer((config['host'], config['port']), Handler)
    except PermissionError:
        if IS_WINDOWS:  # WinError 10013：埠落在 Hyper-V／WSL／Docker 保留的範圍，沒人在用也綁不到
            print('綁不到埠 %s：可能在 Windows 保留的範圍裡（用 netsh interface ipv4 show '
                  'excludedportrange protocol=tcp 查）。請在 %s 換一個 port。'
                  % (config['port'], home() / 'config.json'), flush=True)
        raise
    pidfile = home() / 'server.pid'
    pidfile.write_text(str(os.getpid()))  # 綁埠成功才寫：搶輸的不會蓋掉活著的那個
    print('收件匣服務已啟動：' + base_url(config), flush=True)  # 服務的 log 不放 token

    def on_term(signum, frame):
        raise SystemExit(0)

    if threading.current_thread() is threading.main_thread():  # 訊號只能在主執行緒設
        signal.signal(signal.SIGTERM, on_term)
    try:
        idle_seconds = float(config.get('idle_hours') or 0) * 3600
    except (TypeError, ValueError):
        idle_seconds = 0  # 設定值看不懂就當成不自動結束
    if idle_seconds > 0:
        threading.Thread(target=watch_idle, args=(server, idle_seconds), daemon=True).start()
    keep_days = keep_days_of(config)
    if keep_days:
        threading.Thread(target=auto_prune, args=(keep_days,), daemon=True).start()
    line_settings = line_notify_settings(config)
    if line_settings['enabled']:
        threading.Thread(target=watch_line_notify, args=(LineNotifier(line_settings),), daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        try:  # 結束時收掉自己的 PID 檔；已經被別的服務換掉就不動
            if pidfile.read_text().strip() == str(os.getpid()):
                pidfile.unlink()
        except OSError:
            pass


class Stamped:
    """包住 stdout／stderr，每一行前面加上時間。服務的輸出寫進 server.log，
    有了時間才對得上「什麼時候斷的、那時發生了什麼事」。"""

    def __init__(self, stream):
        self.stream = stream
        self.fresh = True

    def write(self, text):
        out = []
        for part in text.splitlines(keepends=True):
            if self.fresh:
                out.append(time.strftime('[%Y-%m-%d %H:%M:%S] '))
            out.append(part)
            self.fresh = part.endswith('\n')
        self.stream.write(''.join(out))
        return len(text)

    def flush(self):
        self.stream.flush()

    def __getattr__(self, name):
        return getattr(self.stream, name)


def cmd_serve(args):
    if not isinstance(sys.stdout, Stamped):
        sys.stdout = Stamped(sys.stdout)
        sys.stderr = Stamped(sys.stderr)
    config = load_config()
    if server_alive(config):  # 開機排程和 agent 出題可能同時想啟動：已經有一個在跑就不再起
        print('已經有收件匣服務在跑，這次不再啟動。', flush=True)
        return
    serve(config)


# ---------- 開機／登入時自動啟動（Windows 工作排程器） ----------

TASK_NAME = 'Claude Inbox'

# 排程執行的小程式，放在資料夾裡（路徑不會隨版本變）。每次執行時挑 plugin 快取裡最新的版本，
# 所以更新 plugin 後不用重新設定排程
LAUNCHER = """# 由 inbox autostart on 產生：開機或登入時啟動收件匣服務。可以刪掉，重新執行 inbox autostart on 會再產生
import os
import subprocess
import sys
from pathlib import Path

VERSIONS = %(versions)s  # plugin 快取裡各版本所在的資料夾；不是從快取裝的就是 None
FALLBACK = %(fallback)s  # 找不到任何版本時用這份


def newest():
    best = None
    if VERSIONS and Path(VERSIONS).is_dir():
        for d in Path(VERSIONS).iterdir():
            try:
                key = tuple(int(x) for x in d.name.split('.'))
            except ValueError:
                continue
            script = d / 'inbox' / 'inbox.py'
            if script.is_file() and (best is None or key > best[0]):
                best = (key, script)
    return str(best[1]) if best else FALLBACK


here = Path(__file__).resolve().parent
env = dict(os.environ, CLAUDE_INBOX_HOME=str(here))
with open(here / 'server.log', 'a', encoding='utf-8') as log:
    sys.exit(subprocess.call([sys.executable, newest(), 'serve'], stdin=subprocess.DEVNULL,
                             stdout=log, stderr=log, cwd=str(here), env=env))
"""


def task_name():
    return os.environ.get('CLAUDE_INBOX_TASK') or TASK_NAME  # 測試時換一個名字，不動到真的排程


def version_key(name):
    try:
        return tuple(int(x) for x in name.split('.'))
    except ValueError:
        return None


def write_launcher(source=None):
    """寫出排程要執行的啟動程式，回傳它的路徑。source 是這份 inbox.py 的位置：
    在 plugin 快取裡（.../<版本>/inbox/inbox.py）就記下各版本所在的資料夾。"""
    source = Path(source or __file__).resolve()
    version_dir = source.parent.parent
    versions = version_dir.parent if version_key(version_dir.name) else None
    path = home() / 'autostart.py'
    path.write_text(LAUNCHER % {'versions': repr(str(versions)) if versions else 'None',
                                'fallback': repr(str(source))}, encoding='utf-8')
    return path


def ps_quote(text):
    return "'" + str(text).replace("'", "''") + "'"


def run_powershell(script):
    """跑一段 PowerShell，回傳 (結束碼, 輸出)。用 -EncodedCommand 傳，不用煩惱引號與跳脫。"""
    # 錯誤也轉成一行純文字；不然重導向時 PowerShell 會吐一大串 CLIXML
    script = ('[Console]::OutputEncoding = [Text.Encoding]::UTF8\n'
              '$ProgressPreference = "SilentlyContinue"\n'  # 進度列會以 CLIXML 寫進 stderr
              'try {\n' + script + '\n} catch { Write-Output ("ERROR: " + $_.Exception.Message); exit 1 }\n'
              'exit 0')  # 不明講的話，PowerShell 會拿最後一個指令的 $? 當結束碼，常常是 1
    encoded = base64.b64encode(script.encode('utf-16-le')).decode('ascii')
    done = subprocess.run(['powershell', '-NoProfile', '-NonInteractive', '-EncodedCommand', encoded],
                          capture_output=True, timeout=120)
    out = done.stdout.decode('utf-8', 'replace').strip()
    if done.returncode and not out:  # 連 try 都沒進去（例如語法錯誤）才看 stderr
        out = done.stderr.decode('utf-8', 'replace').strip()
    return done.returncode, out


def windowless_python():
    """排程用 pythonw.exe：不會跳出黑色視窗。找不到就用目前這個 python。"""
    exe = Path(sys.executable)
    quiet = exe.with_name('pythonw.exe')
    return str(quiet if quiet.is_file() else exe)


def cmd_autostart(args):
    if not IS_WINDOWS:
        sys.exit('開機或登入時自動啟動目前只支援 Windows（用工作排程器）。')
    name = ps_quote(task_name())
    if args.action == 'off':
        code, out = run_powershell(
            '$t = Get-ScheduledTask -TaskName %s -ErrorAction SilentlyContinue\n'
            'if ($t) { Unregister-ScheduledTask -TaskName %s -Confirm:$false; "removed" } else { "none" }'
            % (name, name))
        if code:
            sys.exit('取消失敗：' + out)
        print('已取消自動啟動。' if out.endswith('removed') else '本來就沒有設定自動啟動。')
        return
    if args.action == 'status':
        code, out = run_powershell(
            '$t = Get-ScheduledTask -TaskName %s -ErrorAction SilentlyContinue\n'
            'if (-not $t) { "none"; exit }\n'
            '$i = Get-ScheduledTaskInfo -TaskName %s\n'
            '"state=" + $t.State\n'
            '"trigger=" + (($t.Triggers | ForEach-Object { $_.CimClass.CimClassName }) -join ",")\n'
            '"last=" + $i.LastRunTime\n'
            '"result=" + $i.LastTaskResult' % (name, name))
        if code:
            sys.exit('查詢失敗：' + out)
        if out.endswith('none'):
            print('沒有設定自動啟動。要設定就跑：inbox autostart on')
            return
        info = dict(line.split('=', 1) for line in out.splitlines() if '=' in line)
        when = '開機時' if 'Boot' in info.get('trigger', '') else '登入時'
        print('已設定：%s自動啟動收件匣服務（排程名稱「%s」，狀態 %s）' % (when, task_name(), info.get('state', '?')))
        print('上次執行：%s，結果代碼 %s' % (info.get('last') or '還沒執行過', info.get('result', '?')))
        return
    launcher = write_launcher()
    user = '$user'
    if args.at_startup:
        # S4U：不必登入、也不存密碼；開機就跑。註冊這種排程要系統管理員權限
        trigger = '$t = New-ScheduledTaskTrigger -AtStartup\n'
        principal = '$p = New-ScheduledTaskPrincipal -UserId %s -LogonType S4U -RunLevel Limited\n' % user
    else:
        trigger = '$t = New-ScheduledTaskTrigger -AtLogOn -User %s\n' % user
        principal = '$p = New-ScheduledTaskPrincipal -UserId %s -LogonType Interactive -RunLevel Limited\n' % user
    code, out = run_powershell(
        '$ErrorActionPreference = "Stop"\n'
        '$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name\n'
        '$a = New-ScheduledTaskAction -Execute %s -Argument %s -WorkingDirectory %s\n'
        % (ps_quote(windowless_python()), ps_quote('"%s"' % launcher), ps_quote(home()))
        + trigger + principal +
        # 不限執行時間（預設 3 天就會被停掉）；已經在跑就不再起第二個
        '$s = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries '
        '-DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew\n'
        'Register-ScheduledTask -TaskName %s -Action $a -Trigger $t -Settings $s -Principal $p -Force | Out-Null\n'
        '"ok"' % name)
    if code or not out.endswith('ok'):
        hint = '（開機時啟動要用「以系統管理員身分執行」的 PowerShell 來設定）' if args.at_startup else ''
        sys.exit('設定失敗%s：%s' % (hint, out))
    print('已設定：%s自動啟動收件匣服務（排程名稱「%s」）。' % ('開機時' if args.at_startup else '登入時', task_name()))
    print('它每次會挑 plugin 快取裡最新的版本，更新 plugin 後不用重新設定。現在要啟動，請跑 inbox start。')


def server_alive(config):
    import urllib.error
    import urllib.request
    host = 'localhost' if is_loopback(config['host']) else config['host']
    # 舊版服務沒有 /api/health，回 404 時改問 /api/state
    for path, key in (('/api/health', 'inbox'), ('/api/state', 'questions')):
        req = urllib.request.Request('http://%s:%s%s' % (host, config['port'], path),
                                     headers={'X-Inbox-Token': config.get('token', '')})
        try:
            with urllib.request.urlopen(req, timeout=4) as resp:
                body = json.loads(resp.read().decode('utf-8'))
                return resp.status == 200 and isinstance(body, dict) and key in body
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                return False
        except Exception:
            return False
    return False


SERVER_SLOW = '內容已經放好了，但網頁服務還沒回應（機器忙時可能只是慢，稍後跑 inbox url 再試）；記錄在 %s'


def ensure_server(config):
    if server_alive(config):
        return True
    command = [sys.executable, str(Path(__file__).resolve()), 'serve']
    # 工作目錄放在資料夾裡，不要留在出題當下的專案：Windows 上行程的工作目錄會被佔住，
    # 服務活著的期間那個專案資料夾刪不掉也改不了名。
    where = str(home())
    # 子行程拿到自己的那份 handle；這邊用完就關，否則 Windows 上 server.log 會一直被佔著、刪不掉
    with open(home() / 'server.log', 'a', encoding='utf-8') as log:
        if IS_WINDOWS:
            # 脫離目前的主控台：不跳視窗，hook 或終端機結束時也不會被一起帶走
            flags = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                     | subprocess.CREATE_NO_WINDOW)
            # 也脫離啟動它的程式所在的工作群組（job object）：Claude 把它執行的程式放在同一個群組時，
            # 那個對話或 app 一關，群組裡的程式會被一起結束，連收件匣服務也被帶走、log 裡什麼都沒留。
            # 有的群組不允許脫離（會回「存取被拒」），那就照原本的方式啟動
            try:
                subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=log, cwd=where,
                                 creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB,
                                 close_fds=True)
            except OSError:
                subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=log, cwd=where,
                                 creationflags=flags, close_fds=True)
        else:
            subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=log, cwd=where,
                             start_new_session=True)
    for _ in range(20):
        time.sleep(0.2)
        if server_alive(config):
            return True
    return False


# ---------- 指令 ----------

def parse_options(raws, recommend):
    options = []
    for raw in raws or []:
        key, sep, label = raw.partition('=')
        if not sep or not key.strip() or not label.strip():
            sys.exit('選項格式是 A=說明文字：' + raw)
        options.append({'key': key.strip(), 'label': label.strip(),
                        'recommended': key.strip() == recommend})
    if recommend and not any(o['recommended'] for o in options):
        sys.exit('--recommend 指的選項不存在')
    return options


def cmd_ask(args):
    options = parse_options(args.option, args.recommend)
    post('info' if args.info else 'ask', args, options=options, deadline=args.deadline or '')


def cmd_report(args):
    """放一則完成摘要：只給使用者看，他讀完按刪除就不見了；有意見才會送回來。"""
    post('report', args)


def cmd_reply(args):
    """把對使用者提問的回答也放一份進收件匣：他讀完按刪除就不見了；有追問才會送回來。"""
    post('reply', args)


def post(kind, args, options=(), deadline=''):
    body = Path(args.body_file).read_text(encoding='utf-8-sig') if args.body_file else (args.body or '')  # 同上，去掉 BOM
    stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
    prefix = {'report': 'r', 'reply': 'a'}.get(kind, 'q')
    q = {'id': '%s-%s-%s' % (prefix, stamp, secrets.token_hex(2)), 'kind': kind,
         'title': args.title, 'body': body, 'options': list(options), 'deadline': deadline,
         'from': args.source or os.path.basename(project_of(os.getcwd())),
         'project': project_of(os.getcwd()), 'session': os.environ.get('CLAUDE_CODE_SESSION_ID', ''),
         'created': now_iso()}
    if getattr(args, 'topic', None):
        q['topic'] = args.topic
    write_json(home() / 'questions' / (q['id'] + '.json'), q)
    revive_session(q['session'])
    config = load_config()
    up = ensure_server(config)
    print('已放進收件匣：%s' % q['id'])
    print('網址：' + page_url(config) if up else SERVER_SLOW % (home() / 'server.log'))
    warn_exposure(config)


def edited(q, args):
    """把 inbox edit 的參數套到題目上，回傳新的題目；沒有任何實際改變就回傳 None。"""
    new = dict(q)
    if args.title is not None:
        if not args.title.strip():
            sys.exit('標題不能是空的')
        new['title'] = args.title
    if args.body_file:
        new['body'] = Path(args.body_file).read_text(encoding='utf-8-sig')
    elif args.body is not None:
        new['body'] = args.body
    if (args.option or args.recommend or args.deadline is not None) and q.get('kind', 'ask') != 'ask':
        sys.exit('只有要使用者決定的題目才有選項、推薦和期限')
    if args.topic is not None:
        if q.get('kind') != 'report':
            sys.exit('只有完成摘要才有主題')
        new['topic'] = args.topic
    if args.deadline is not None:
        new['deadline'] = args.deadline
    if args.option:
        new['options'] = parse_options(args.option, args.recommend)
    elif args.recommend:
        new['options'] = parse_options(['%s=%s' % (o['key'], o['label']) for o in q.get('options', [])],
                                       args.recommend)
    if new == q:
        return None
    new['rev'] = q.get('rev', 0) + 1
    new['updated'] = now_iso()
    choices = [[(o['key'], o['label']) for o in x.get('options', [])] for x in (q, new)]
    if choices[0] != choices[1]:
        new['options_rev'] = new['rev']  # 選項換過了：網頁看到這個會清掉之前勾的
    return new


def cmd_edit(args):
    """就地修改還在等使用者的一則：編號、位置、出題的對話都不變，也不會再發 LINE。"""
    path = home() / 'questions' / (args.id + '.json')
    with EventLog() as log:  # 和收答案同一把鎖：不會一邊改、一邊收到對舊版的回答
        state = {q['id']: q for q in build_state(log.read())['questions']}.get(args.id)
        if not state:
            sys.exit('找不到：%s（使用者可能已經讀完刪掉了）' % args.id)
        if state['answers']:
            sys.exit('使用者已經回答這則，不能再改。需要的話另外放一則新的。')
        if state['closed']:
            sys.exit('這則已經收起來了，不能再改。需要的話另外放一則新的。')
        new = edited(json.loads(path.read_text(encoding='utf-8')), args)
        if new:
            stat = path.stat()
            write_json(path, new)
            # 排序看修改時間，改內容不換位置；只往後挪 1 微秒，讓快取看得出檔案變過
            os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1000))
    config = load_config()
    up = ensure_server(config)
    print('已更新：%s' % args.id if new else '內容和原本一樣，沒有更新：%s' % args.id)
    print('網址：' + page_url(config) if up else SERVER_SLOW % (home() / 'server.log'))


def cmd_show(args):
    """印出一則目前的完整內容，修改之前先看。"""
    q = {x['id']: x for x in load_questions()}.get(args.id)
    if not q:
        sys.exit('找不到：' + args.id)
    print('標題：' + q['title'])
    if q.get('topic'):
        print('主題：' + q['topic'])
    if q.get('deadline'):
        print('期限：' + q['deadline'])
    for o in q.get('options', []):
        print('選項：%s=%s%s' % (o['key'], o['label'], '（推薦）' if o.get('recommended') else ''))
    print()
    print(q.get('body', ''))


def cmd_close(args):
    ids = {q['id'] for q in load_questions()}
    missing = [i for i in args.ids if i not in ids]
    if missing:
        sys.exit('找不到：' + ' '.join(missing))
    with EventLog() as log:
        log.append([{'event_id': str(uuid.uuid4()), 'kind': 'closed', 'question_id': i,
                     'at': now_iso()} for i in args.ids])
    print('已收起 %d 題' % len(args.ids))


def cmd_take(args):
    session = os.environ.get('CLAUDE_CODE_SESSION_ID', '')
    revive_session(session)
    if not take(session, os.getcwd(), emit=emit_answers):
        print('收件匣：沒有新的回覆。')


def cmd_recent(args):
    """印出最近已經交給 agent 的回覆原文：懷疑有回覆沒收到時用。只讀，不會再交付一次。"""
    try:
        kept = json.loads(delivered_path().read_text(encoding='utf-8'))
    except (OSError, ValueError):
        kept = []
    project = project_of(os.getcwd())
    kept = [r for r in kept if args.all or same_project(r.get('project'), project)][-args.count:]
    if not kept:
        print('最近沒有交付過的回覆。')
    for r in kept:
        print('%s  交給對話 %s' % (r['at'], (r.get('session') or '?')[:8]))
        print(r['text'] + '\n')


def cmd_wait(args):
    deadline = time.time() + args.timeout
    session = os.environ.get('CLAUDE_CODE_SESSION_ID', '')
    cwd = os.getcwd()
    project = project_of(cwd)  # 只問 git 一次，不要每 3 秒起一個行程
    checked = None  # 上次看的時候事件檔的記號與時間
    while time.time() < deadline:
        if session_ended(session):  # 對話關掉後殘留的 wait：別把回答拿去印給沒人看的地方
            print('收件匣：這個對話已經結束，不再等回覆。')
            sys.exit(3)
        touch_session(session)
        sig = file_sig(events_path())
        if checked is None or sig != checked[0] or time.time() - checked[1] > WAIT_RECHECK_SECONDS:
            checked = (sig, time.time())
            if deliverable(session, cwd, project=project) and \
                    take(session, cwd, emit=emit_answers, project=project):
                return
        time.sleep(3)
    print('收件匣：等了 %d 秒沒有新回覆。' % args.timeout)
    sys.exit(2)


def read_hook_input():
    """讀 hook 從 stdin 給的 JSON；讀不懂就當成空的。"""
    try:
        # Windows PowerShell 5.1 寫 stdin 會先送一個 BOM，json.loads 遇到會失敗
        data = json.loads(sys.stdin.read().lstrip('\ufeff') or '{}')
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


def cmd_hook(args):
    """給 Claude Code hook 用：stdin 是 hook 的 JSON，stdout 會進 agent 的上下文。"""
    data = read_hook_input()
    if data.get('agent_id'):
        return  # 子代理裡觸發的：它和主對話同一個 session_id，但回覆是給主對話的，不能讓它收走
    session = data.get('session_id', '')
    if data.get('hook_event_name') == 'SessionEnd':
        mark_ended(session)  # 只記下它結束了；這時印出來的東西 agent 已經看不到，不能把回答交給它
        return
    revive_session(session)
    if data.get('hook_event_name') == 'SessionStart' and data.get('source') == 'compact':
        return  # 壓縮上下文時不交付：子代理壓縮也會觸發。主對話停下時或下一次輸入時會拿到，不會少
    take(session, data.get('cwd') or os.getcwd(), emit=emit_answers)


def watch_file(session_id):
    path = session_file(session_id)
    return path.with_name(path.name + '.watch')


def woken_file(session_id):
    path = session_file(session_id)
    return path.with_name(path.name + '.woken')


def already_woken(session_id):
    """已經為哪些回答叫醒過這個對話：同一則回答只叫一次，agent 沒拿也不會一直被叫醒。"""
    try:
        return set(woken_file(session_id).read_text(encoding='utf-8').split())
    except OSError:
        return set()


def remember_woken(session_id, answer_ids):
    try:
        with open(woken_file(session_id), 'a', encoding='utf-8') as f:
            f.write(''.join(i + '\n' for i in answer_ids))
    except OSError:
        pass


def own_status(session_id):
    """只看這個 session 自己出的題目，回傳 (還沒送到的回答, 還有沒有在等的)。
    交接給別人的回答不算，免得同專案每個對話都被叫醒。"""
    mine = [q for q in build_state(active_only=True)['questions'] if q.get('session') == session_id]
    pairs = [(q, a) for q in mine for a in q['answers'] if not a['delivered']]
    waiting = any(not q['closed'] and (not q['answers'] or any(not a['delivered'] for a in q['answers']))
                  for q in mine)
    return pairs, waiting


def watch_log(message):
    try:
        with open(home() / 'watch.log', 'a', encoding='utf-8') as log:
            log.write('%s %s\n' % (now_iso(), message))
    except OSError:
        pass  # 記不下來不該影響叫醒


def cmd_watch(args):
    """給 Stop hook（asyncRewake）用：對話停下後在背景等這個對話的新回覆。

    有回覆就把提示寫到 stderr、以 exit code 2 結束，Claude Code 會把它當提醒叫醒 agent；
    這裡不標「已送達」，答案仍由 hook 或 inbox take 交出去，叫醒沒成功也不會弄丟回答。
    """
    data = read_hook_input()
    if data.get('agent_id'):
        return  # 子代理停下不算這個對話停下
    session = data.get('session_id') or os.environ.get('CLAUDE_CODE_SESSION_ID', '')
    short = session[:8]
    if not session or session_ended(session) or not own_status(session)[1]:
        return  # 沒有在等的題目：馬上結束，不佔資源
    token = uuid.uuid4().hex
    try:
        watch_file(session).write_text(token, encoding='utf-8')
    except OSError:
        return
    turn = checked = None  # 上次看的時候，接手記號檔和事件檔的樣子
    first = True
    deadline = time.time() + args.max_seconds if args.max_seconds else None
    watch_log('watch 開始 %s pid=%d' % (short, os.getpid()))
    while True:
        try:
            now_turn = file_sig(watch_file(session))
            if now_turn != turn or now_turn is None:
                if watch_file(session).read_text(encoding='utf-8') != token:
                    watch_log('watch 被新的取代 %s' % short)
                    return  # 同一個對話又停下一次，新的 watcher 接手
                turn = now_turn
        except OSError:
            return
        if session_ended(session):
            watch_log('watch 結束：對話已結束 %s' % short)
            return
        # 回答、收起、刪除都會動到事件檔：它沒變就沒有新東西，這一輪什麼檔都不用打開
        sig = file_sig(events_path())
        pairs, waiting = [], True
        if first or sig != checked:
            first, checked = False, sig
            pairs, waiting = own_status(session)
            woken = already_woken(session)
            pairs = [(q, a) for q, a in pairs if a['event_id'] not in woken]
        if pairs:
            ids = sorted({q['id'] for q, _ in pairs})
            sys.stderr.write('收件匣：使用者剛回覆了 %d 則（%s）。請跑 inbox take 取回並照回覆處理；'
                             '如果上下文已經出現這些回覆，就直接處理。\n' % (len(pairs), '、'.join(ids)))
            sys.stderr.flush()
            remember_woken(session, [a['event_id'] for _, a in pairs])
            watch_log('watch 叫醒 %s：%s' % (short, ' '.join(ids)))
            sys.exit(2)
        if not waiting:
            watch_log('watch 結束：題目都收起了 %s' % short)
            return
        if deadline and time.time() > deadline:
            watch_log('watch 逾時 %s' % short)
            return
        time.sleep(WATCH_POLL_SECONDS)


def cmd_line_test(args):
    """發一則測試訊息到 LINE，確認 line.json 的 token、user_id 和 config 的 line_notify 都設對了。"""
    settings = line_notify_settings(load_config())
    secret = read_line_secret()
    if not secret:
        sys.exit('找不到可用的 %s：要有 channel_access_token 和 user_id 兩個欄位。' % line_secret_path())
    if not settings['enabled']:
        print('提醒：config.json 的 line_notify.enabled 不是 true，服務不會自動發通知；這次只測連線。')
    if settings['url_invalid']:
        print('提醒：line_notify.url 看不懂（只收 https://主機[:埠]），通知不會放連結。')
    elif not settings['url']:
        print('提醒：沒設 line_notify.url，通知不會放連結。')
    text = '收件匣：LINE 通知測試。之後有東西 %g 分鐘沒回應時，會在這裡通知你。' % (settings['wait_seconds'] / 60)
    if settings['url']:
        text += '\n' + settings['url'] + '/?openExternalBrowser=1'
    try:
        push_line(secret, text, str(uuid.uuid4()))
    except LineError as exc:
        sys.exit('沒送出：%s' % exc)
    print('已送出，請看手機的 LINE。')


def cmd_list(args):
    for q in build_state()['questions']:
        if q['closed'] and not args.all:
            continue
        if q.get('kind') == 'report':
            status = '摘要，意見待送' if q['answers'] else '摘要，未讀'
        elif q.get('kind') == 'reply':
            status = '回覆，追問待送' if q['answers'] else '回覆，未讀'
        else:
            status = '已收起' if q['closed'] else ('已回答' if q['answers'] else '等回答')
        print('%s  %s  %s  （%s）' % (q['id'], status, q['title'], q['from']))


def is_inbox_server(pid):
    """這個 PID 是不是收件匣服務。PID 檔可能是舊的（例如重開機後號碼被別的程式拿去用）。"""
    words = command_line_of(pid).replace('"', ' ').split()
    return 'serve' in words and any(w.endswith('inbox.py') for w in words)


def command_line_of(pid):
    """那個 PID 的完整命令列；查不到（行程不在了、沒權限、工具不存在）回空字串。"""
    if IS_WINDOWS:  # Windows 沒有 ps；tasklist 只給程式名，要命令列得問 CIM
        query = "(Get-CimInstance Win32_Process -Filter 'ProcessId=%d').CommandLine" % int(pid)
        command = ['powershell', '-NoProfile', '-NonInteractive', '-Command', query]
    else:
        command = ['ps', '-p', str(int(pid)), '-o', 'command=']
    try:
        out = subprocess.run(command, capture_output=True, timeout=20, stdin=subprocess.DEVNULL,
                             encoding='utf-8', errors='replace')
    except (OSError, subprocess.SubprocessError):
        return ''
    return out.stdout.strip() if out.returncode == 0 else ''


def cmd_prune(args):
    days = args.days
    if days is None:  # 沒指定就用設定的天數；設定是「不自動清」時，手動清用預設天數
        try:
            days = keep_days_of(read_config(home() / 'config.json')) or KEEP_DAYS
        except (OSError, ValueError):
            days = KEEP_DAYS
    if days < 1:
        sys.exit('--days 至少是 1')
    print('已清掉 %d 題（收起超過 %g 天的）' % (prune(days), days))


def cmd_start(args):
    config = load_config()
    if ensure_server(config):
        print_urls(config)
    else:
        print('啟動失敗')
    warn_exposure(config)


def cmd_url(args):
    config = load_config()
    print_urls(config)
    warn_exposure(config)


def cmd_stop(args):
    pidfile = home() / 'server.pid'
    if not pidfile.exists():
        return print('沒有記錄中的服務')
    try:
        pid = int(pidfile.read_text())
        if is_inbox_server(pid):
            os.kill(pid, signal.SIGTERM)
            print('已停止')
        else:
            print('服務本來就沒在跑')  # 不是我們的服務就不碰它
    except PermissionError:
        print('沒有權限停止 PID 檔記的那個程式，沒動它')
    except (OSError, ValueError):  # 行程剛好不在了：POSIX 是 ProcessLookupError，Windows 是一般的 OSError
        print('服務本來就沒在跑')
    pidfile.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(prog='inbox', description='Claude Code 收件匣')
    sub = parser.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('ask', help='放一題進收件匣')
    p.add_argument('--title', required=True)
    p.add_argument('--body')
    p.add_argument('--body-file')
    p.add_argument('--option', action='append', help='A=說明，可重複')
    p.add_argument('--recommend', help='推薦的選項代號')
    p.add_argument('--info', action='store_true', help='只是知會，使用者按「我知道了」')
    p.add_argument('--deadline')
    p.add_argument('--from', dest='source', help='顯示的來源名稱，預設是專案資料夾名')
    p.set_defaults(func=cmd_ask)
    p = sub.add_parser('report', help='放一則完成摘要，使用者讀完就刪')
    p.add_argument('--title', required=True)
    p.add_argument('--topic', help='主題代號，同一件事每次都用同一個；同主題的摘要在網頁上收成一張卡')
    p.add_argument('--body')
    p.add_argument('--body-file')
    p.add_argument('--from', dest='source', help='顯示的來源名稱，預設是專案資料夾名')
    p.set_defaults(func=cmd_report)
    p = sub.add_parser('reply', help='把對使用者提問的回答放一份進收件匣，使用者讀完就刪')
    p.add_argument('--title', required=True, help='使用者問了什麼，一句話')
    p.add_argument('--body', help='完整的回答')
    p.add_argument('--body-file')
    p.add_argument('--from', dest='source', help='顯示的來源名稱，預設是專案資料夾名')
    p.set_defaults(func=cmd_reply)
    p = sub.add_parser('edit', help='就地修改還沒回答、還沒讀完的一則；沒給的欄位不動')
    p.add_argument('id')
    p.add_argument('--title')
    p.add_argument('--body', help='換掉整段內文')
    p.add_argument('--body-file')
    p.add_argument('--option', action='append', help='A=說明，可重複；給了就換掉全部選項')
    p.add_argument('--recommend', help='推薦的選項代號')
    p.add_argument('--deadline', help='給空字串就是拿掉期限')
    p.add_argument('--topic', help='完成摘要的主題代號')
    p.set_defaults(func=cmd_edit)
    p = sub.add_parser('show', help='印出一則目前的完整內容')
    p.add_argument('id')
    p.set_defaults(func=cmd_show)
    p = sub.add_parser('take', help='取出這個 session 的新回覆')
    p.set_defaults(func=cmd_take)
    p = sub.add_parser('recent', help='最近已交給 agent 的回覆原文（懷疑漏收時查）')
    p.add_argument('--count', type=int, default=10)
    p.add_argument('--all', action='store_true', help='不限這個專案')
    p.set_defaults(func=cmd_recent)
    p = sub.add_parser('wait', help='等到有新回覆才結束')
    p.add_argument('--timeout', type=int, default=1800)
    p.set_defaults(func=cmd_wait)
    p = sub.add_parser('close', help='把處理完的題目收起來')
    p.add_argument('ids', nargs='+')
    p.set_defaults(func=cmd_close)
    p = sub.add_parser('list', help='列出題目')
    p.add_argument('--all', action='store_true')
    p.set_defaults(func=cmd_list)
    p = sub.add_parser('prune', help='刪掉收起很久的題目，讓資料不會一直變大')
    p.add_argument('--days', type=int, help='收起超過幾天才刪，預設用 config 的 keep_days（30）')
    p.set_defaults(func=cmd_prune)
    sub.add_parser('hook', help='給 Claude Code hook 用').set_defaults(func=cmd_hook)
    p = sub.add_parser('watch', help='給 Stop hook 用：在背景等這個對話的新回覆，有就叫醒它')
    p.add_argument('--max-seconds', type=float, default=0, help='最多等幾秒，0 表示交給 hook 的 timeout')
    p.set_defaults(func=cmd_watch)
    sub.add_parser('line-test', help='發一則測試訊息到 LINE，確認通知設定').set_defaults(func=cmd_line_test)
    sub.add_parser('serve', help='前景執行網頁服務').set_defaults(func=cmd_serve)
    sub.add_parser('start', help='背景啟動網頁服務').set_defaults(func=cmd_start)
    sub.add_parser('stop', help='停止背景服務').set_defaults(func=cmd_stop)
    sub.add_parser('url', help='印出網址').set_defaults(func=cmd_url)
    p = sub.add_parser('autostart', help='設定開機或登入時自動啟動服務（Windows）')
    p.add_argument('action', choices=['on', 'off', 'status'])
    p.add_argument('--at-startup', action='store_true', help='開機就啟動，不必登入（要系統管理員權限）')
    p.set_defaults(func=cmd_autostart)
    use_utf8_stdio()
    args = parser.parse_args(argv)
    args.func(args)


if __name__ == '__main__':
    main()
