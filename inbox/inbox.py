#!/usr/bin/env python3
"""收件匣：讓 Claude Code 的 agent 把要你決定的事集中到一個網頁，你回答後答案自動回到 agent 手上。

只用 Python 標準庫（3.9 以上）。資料放在 $CLAUDE_INBOX_HOME（預設 ~/.claude-inbox）。
"""
import argparse
import gzip
import hashlib
import html
import ipaddress
import json
import os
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
WATCH_POLL_SECONDS = 3  # inbox watch 多久看一次有沒有新回覆
KEEP_DAYS = 30  # 收起的題目留幾天（config 的 keep_days 可改，0 是不自動清）
PRUNE_EVERY_SECONDS = 24 * 3600
TAILSCALE_NET = ipaddress.ip_network('100.64.0.0/10')  # Tailscale 的位址範圍，連線本身有加密
TAKEOVER_HOURS = 24  # 出題的對話沒說自己結束、但這麼久沒動靜，就當它不在了（config 的 takeover_hours 可改）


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

def load_questions():
    """所有題目與摘要，照放進收件匣的先後排序。

    題號裡的時間只到秒，同一秒放進來的幾則光看題號分不出先後；題目檔寫入後就不再改，
    所以用檔案的修改時間排，題號只在時間完全相同時當備援。
    """
    found = []
    for path in (home() / 'questions').glob('*.json'):
        try:
            found.append((path.stat().st_mtime_ns, path.name, json.loads(path.read_text(encoding='utf-8'))))
        except (OSError, ValueError):
            continue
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


def read_events():
    if not events_path().exists():
        return []
    with EventLog() as log:
        return log.read()


def build_state(events=None):
    questions = {q['id']: dict(q, answers=[], closed=False) for q in load_questions()}
    delivered = set()
    if events is None:
        events = read_events()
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


CLOSED_PAGE = 100  # 「已收起」分頁一次給最近幾題


def page_state():
    """網頁每幾秒輪詢一次的內容：只給還沒收起的題目，收起的只給數量。

    收起的題目會一直累積（預設留 30 天），全部帶著輪詢，資料量會到 MB 級，
    網路慢時每次都逾時。收起的題目改成點開「已收起」分頁時才另外拿（closed_state）。
    """
    items = build_state()['questions']
    pending = [q for q in items if not q['closed']]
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
    for q in build_state(events)['questions']:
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


def take(session_id, cwd, emit=None, project=None):
    """取出回答並標成已送達；同一把鎖裡做，兩個 session 不會拿到同一則。

    有給 emit 時，先把回答交出去、成功了才寫「已送達」。中途被砍掉（例如 hook 逾時）
    的話這則會留到下次再送：寧可重送一次，也不要網頁顯示已收到、agent 卻沒拿到。
    """
    with EventLog() as log:
        pairs = deliverable(session_id, cwd, log.read(), project)
        if pairs and emit:
            emit(pairs)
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


def validate_dismissal(payload, questions):
    """使用者要直接刪掉的完成摘要。回傳確實存在、可以刪的題號；已經不在的略過（重複按不算錯）。"""
    ids = payload.get('ids') if isinstance(payload, dict) else None
    if not isinstance(ids, list) or not ids or len(ids) > 500:
        raise ValueError('ids 必須是非空陣列')
    found = []
    for qid in ids:
        if not isinstance(qid, str):
            raise ValueError('題號格式不對')
        q = questions.get(qid)
        if not q:
            continue
        if not is_read_only(q):
            raise ValueError('只有完成摘要和回覆可以直接刪除；題目要回答，或由 agent 收起')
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


def server_alive(config):
    import urllib.request
    host = 'localhost' if is_loopback(config['host']) else config['host']
    req = urllib.request.Request('http://%s:%s/api/state' % (host, config['port']),
                                 headers={'X-Inbox-Token': config.get('token', '')})
    try:
        with urllib.request.urlopen(req, timeout=2) as resp:
            body = json.loads(resp.read().decode('utf-8'))
            return resp.status == 200 and isinstance(body, dict) and 'questions' in body
    except Exception:
        return False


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

def cmd_ask(args):
    options = []
    for raw in args.option or []:
        key, sep, label = raw.partition('=')
        if not sep or not key.strip() or not label.strip():
            sys.exit('選項格式是 A=說明文字：' + raw)
        options.append({'key': key.strip(), 'label': label.strip(),
                        'recommended': key.strip() == args.recommend})
    if args.recommend and not any(o['recommended'] for o in options):
        sys.exit('--recommend 指的選項不存在')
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
    write_json(home() / 'questions' / (q['id'] + '.json'), q)
    revive_session(q['session'])
    config = load_config()
    up = ensure_server(config)
    print('已放進收件匣：%s' % q['id'])
    print('網址：' + page_url(config) if up else '服務沒起來，請看 %s' % (home() / 'server.log'))
    warn_exposure(config)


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


def cmd_wait(args):
    deadline = time.time() + args.timeout
    session = os.environ.get('CLAUDE_CODE_SESSION_ID', '')
    cwd = os.getcwd()
    project = project_of(cwd)  # 只問 git 一次，不要每 3 秒起一個行程
    while time.time() < deadline:
        if session_ended(session):  # 對話關掉後殘留的 wait：別把回答拿去印給沒人看的地方
            print('收件匣：這個對話已經結束，不再等回覆。')
            sys.exit(3)
        touch_session(session)
        if deliverable(session, cwd, project=project) and take(session, cwd, emit=emit_answers, project=project):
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
    session = data.get('session_id', '')
    if data.get('hook_event_name') == 'SessionEnd':
        mark_ended(session)  # 只記下它結束了；這時印出來的東西 agent 已經看不到，不能把回答交給它
        return
    revive_session(session)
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


def has_open_items(session_id, events=None):
    """這個 session 出的題目裡，還有在等使用者回答、或回答還沒送到的嗎？"""
    return any(q.get('session') == session_id and not q['closed']
               and (not q['answers'] or any(not a['delivered'] for a in q['answers']))
               for q in build_state(events)['questions'])


def own_deliverable(session_id, cwd, project=None):
    """只看這個 session 自己出的題目的新回覆：交接給別人的回答不叫醒它，免得同專案每個對話都被叫醒。"""
    return [(q, a) for q, a in deliverable(session_id, cwd, project=project) if q.get('session') == session_id]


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
    session = data.get('session_id') or os.environ.get('CLAUDE_CODE_SESSION_ID', '')
    cwd = data.get('cwd') or os.getcwd()
    short = session[:8]
    if not session or session_ended(session) or not has_open_items(session):
        return  # 沒有在等的題目：馬上結束，不佔資源
    token = uuid.uuid4().hex
    try:
        watch_file(session).write_text(token, encoding='utf-8')
    except OSError:
        return
    project = project_of(cwd)
    deadline = time.time() + args.max_seconds if args.max_seconds else None
    watch_log('watch 開始 %s pid=%d' % (short, os.getpid()))
    while True:
        try:
            if watch_file(session).read_text(encoding='utf-8') != token:
                watch_log('watch 被新的取代 %s' % short)
                return  # 同一個對話又停下一次，新的 watcher 接手
        except OSError:
            return
        if session_ended(session):
            watch_log('watch 結束：對話已結束 %s' % short)
            return
        woken = already_woken(session)
        pairs = [(q, a) for q, a in own_deliverable(session, cwd, project) if a['event_id'] not in woken]
        if pairs:
            ids = sorted({q['id'] for q, _ in pairs})
            sys.stderr.write('收件匣：使用者剛回覆了 %d 則（%s）。請跑 inbox take 取回並照回覆處理；'
                             '如果上下文已經出現這些回覆，就直接處理。\n' % (len(pairs), '、'.join(ids)))
            sys.stderr.flush()
            remember_woken(session, [a['event_id'] for _, a in pairs])
            watch_log('watch 叫醒 %s：%s' % (short, ' '.join(ids)))
            sys.exit(2)
        if not has_open_items(session):
            watch_log('watch 結束：題目都收起了 %s' % short)
            return
        if deadline and time.time() > deadline:
            watch_log('watch 逾時 %s' % short)
            return
        time.sleep(WATCH_POLL_SECONDS)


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
    p = sub.add_parser('take', help='取出這個 session 的新回覆')
    p.set_defaults(func=cmd_take)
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
    sub.add_parser('serve', help='前景執行網頁服務').set_defaults(func=lambda a: serve(load_config()))
    sub.add_parser('start', help='背景啟動網頁服務').set_defaults(func=cmd_start)
    sub.add_parser('stop', help='停止背景服務').set_defaults(func=cmd_stop)
    sub.add_parser('url', help='印出網址').set_defaults(func=cmd_url)
    use_utf8_stdio()
    args = parser.parse_args(argv)
    args.func(args)


if __name__ == '__main__':
    main()
