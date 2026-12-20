# -*- coding: utf-8 -*-
"""
모닝 증시 큐레이터 로컬 웹 서버 (server.py)
"""

import sys
import os

class SafeWriter:
    def write(self, text):
        pass
    def flush(self):
        pass

if sys.stdout is None:
    sys.stdout = SafeWriter()
elif hasattr(sys.stdout, 'reconfigure'):
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass

if sys.stderr is None:
    sys.stderr = SafeWriter()
elif hasattr(sys.stderr, 'reconfigure'):
    try:
        sys.stderr.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass

import gzip
import hashlib
import hmac
import json
import secrets
import socket
import urllib.error
import urllib.request
import webbrowser
from threading import Timer
from bottle import Bottle, run, request, response, static_file
import collector
from desktop_hud import show_desktop_hud
import tunnel_helper
import threading
import time

app = Bottle()

if getattr(sys, 'frozen', False):
    BASE_DIR = getattr(sys, '_MEIPASS', os.path.dirname(os.path.abspath(__file__)))
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))

ENV_ADMIN_PIN = (os.environ.get('MSC_ADMIN_PIN') or os.environ.get('MIL_ADMIN_PIN') or '').strip()
ADMIN_PIN = ENV_ADMIN_PIN or '1234'
MIL_VERIFY_URL = (os.environ.get('MIL_VERIFY_URL') or 'https://market-insight-lab-trli.onrender.com/api/admin/verify').strip()
IS_PRODUCTION = bool(os.environ.get('RENDER') or os.environ.get('APP_ENV', '').lower() == 'production')
_SESSION_SECRET = (os.environ.get('MSC_SESSION_SECRET') or ENV_ADMIN_PIN or secrets.token_hex(32)).encode('utf-8')
_verified_pin_cache = {'hash': '', 'expires': 0.0}
_admin_fail_tracker = {}  # ip -> {'count': int, 'locked_until': float}
_refresh_ip_tracker = {}  # ip -> float (last refresh timestamp)


def _client_ip() -> str:
    return (request.environ.get('HTTP_X_FORWARDED_FOR') or request.environ.get('REMOTE_ADDR') or 'local').split(',')[0].strip()


def _make_admin_token() -> str:
    exp = str(int(time.time()) + 86400 * 7)
    sig = hmac.new(_SESSION_SECRET, exp.encode('utf-8'), hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"


def _verify_admin_token(token: str) -> bool:
    if not token or '.' not in token:
        return False
    try:
        exp_s, sig = token.split('.', 1)
        if int(exp_s) < int(time.time()):
            return False
        expected = hmac.new(_SESSION_SECRET, exp_s.encode('utf-8'), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, expected)
    except Exception:
        return False


def _is_admin_request() -> bool:
    if not IS_PRODUCTION:
        return True
    tok = request.get_cookie('msc_admin_sess') or ''
    if _verify_admin_token(tok):
        return True
    pin_hdr = (request.headers.get('X-Admin-Pin') or '').strip()
    if pin_hdr and verify_admin_pin(pin_hdr):
        return True
    return False


@app.hook('after_request')
def add_security_headers():
    response.set_header('Strict-Transport-Security', 'max-age=31536000; includeSubDomains')
    response.set_header('X-Frame-Options', 'SAMEORIGIN')
    response.set_header('X-Content-Type-Options', 'nosniff')
    response.set_header('Referrer-Policy', 'strict-origin-when-cross-origin')
    response.set_header(
        'Content-Security-Policy',
        "default-src 'self' https: data: blob:; "
        "script-src 'self' 'unsafe-inline' 'unsafe-eval' https://cdn.tailwindcss.com https://unpkg.com https://cdnjs.cloudflare.com; "
        "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://fonts.googleapis.com https://cdnjs.cloudflare.com; "
        "img-src 'self' data: blob: https:; "
        "font-src 'self' data: https://cdn.jsdelivr.net https://fonts.gstatic.com https://cdnjs.cloudflare.com;"
    )
    if request.path.startswith('/static/'):
        response.set_header('Cache-Control', 'public, max-age=604800')
    try:
        ae = (request.headers.get('Accept-Encoding') or '').lower()
        ct = (response.content_type or '').lower()
        if 'gzip' in ae and any(k in ct for k in ('text/', 'application/json', 'application/javascript')) and not response.get_header('Content-Encoding'):
            body = response.body
            if isinstance(body, str):
                raw = body.encode('utf-8')
            elif isinstance(body, (bytes, bytearray)):
                raw = bytes(body)
            else:
                raw = None
            if raw and len(raw) >= 1024:
                compressed = gzip.compress(raw, compresslevel=5)
                if len(compressed) < len(raw):
                    response.body = compressed
                    response.set_header('Content-Encoding', 'gzip')
                    response.set_header('Content-Length', str(len(compressed)))
                    response.add_header('Vary', 'Accept-Encoding')
    except Exception:
        pass


def verify_admin_pin(pin: str) -> bool:
    pin = str(pin or '').strip()
    if not pin:
        return False
    # 1) 환경변수에 기본값('1234')이 아닌 커스텀 PIN이 직접 설정된 경우 즉시 통과
    if ENV_ADMIN_PIN and ENV_ADMIN_PIN != '1234' and pin == ENV_ADMIN_PIN:
        return True
    # 2) 최근 마켓 인사이트 랩 검증을 통과한 PIN 해시 캐시 확인 (10분 TTL, 평문 미저장)
    pin_hash = hashlib.sha256(pin.encode('utf-8')).hexdigest()
    now_ts = time.time()
    if _verified_pin_cache['hash'] == pin_hash and now_ts < _verified_pin_cache['expires']:
        return True
    # 3) 자매 사이트(마켓 인사이트 랩) 실시간 PIN 검증 API와 직접 동기화
    if MIL_VERIFY_URL:
        try:
            req = urllib.request.Request(
                MIL_VERIFY_URL,
                data=json.dumps({'pin': pin}).encode('utf-8'),
                headers={
                    'Content-Type': 'application/json',
                    'User-Agent': 'MorningStockCurator-PinSync/1.0',
                },
                method='POST',
            )
            with urllib.request.urlopen(req, timeout=25) as resp:
                if resp.status == 200:
                    body = json.loads(resp.read().decode('utf-8') or '{}')
                    if body.get('ok') is True or body.get('valid') is True:
                        _verified_pin_cache['hash'] = pin_hash
                        _verified_pin_cache['expires'] = now_ts + 600
                        return True
                return False
        except urllib.error.HTTPError as he:
            # 마켓 인사이트 랩에서 명시적으로 불일치(401/403) 응답 시 기본값 폴백 차단
            if he.code in (401, 403, 422):
                return False
        except Exception:
            # 클라우드(Render) 환경에서는 기본값 '1234' 우회를 허용하지 않음
            if os.environ.get('RENDER') and (not ENV_ADMIN_PIN or ENV_ADMIN_PIN == '1234'):
                return False
    return pin == str(ADMIN_PIN)

def json_response(data):
    response.content_type = 'application/json; charset=utf-8'
    response.set_header('Cache-Control', 'no-store, no-cache, must-revalidate, max-age=0')
    response.set_header('Pragma', 'no-cache')
    return json.dumps(data, ensure_ascii=False)

@app.route('/')
def index():
    response.set_header('Cache-Control', 'no-store, no-cache, must-revalidate, max-age=0')
    html_path = os.path.join(BASE_DIR, 'templates', 'index.html')
    if os.path.exists(html_path):
        with open(html_path, 'r', encoding='utf-8') as f:
            return f.read()
    disk_template = os.path.join(r'C:\Users\Administrator\Desktop\Overhang', 'templates', 'index.html')
    if os.path.exists(disk_template):
        with open(disk_template, 'r', encoding='utf-8') as f:
            return f.read()
    return "Template not found."

@app.route('/favicon.ico')
def serve_favicon():
    return static_file('favicon.svg', root=os.path.join(BASE_DIR, 'static'), mimetype='image/svg+xml')

@app.route('/apple-touch-icon.png')
@app.route('/apple-touch-icon-precomposed.png')
def serve_apple_touch_icon():
    return static_file('favicon.svg', root=os.path.join(BASE_DIR, 'static'), mimetype='image/svg+xml')

def _public_base_url():
    host = (request.headers.get('X-Forwarded-Host') or request.headers.get('Host') or '').strip()
    if host and 'onrender.com' in host:
        return f"https://{host}"
    return 'https://morning-stock-curator-ku7f.onrender.com'

@app.route('/robots.txt')
def serve_robots():
    response.content_type = 'text/plain; charset=utf-8'
    base = _public_base_url()
    return (
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /api/\n"
        f"Sitemap: {base}/sitemap.xml\n"
    )

@app.route('/sitemap.xml')
def serve_sitemap():
    response.content_type = 'application/xml; charset=utf-8'
    base = _public_base_url()
    urls = ['/', '/#morning', '/#sihwang', '/#charts', '/#futures', '/#calendar']
    items = ''.join(f"<url><loc>{base}{u}</loc><changefreq>hourly</changefreq></url>" for u in urls)
    return f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{items}</urlset>'

@app.route('/manifest.json')
def serve_manifest():
    return json_response({
        'name': '모닝 증시 큐레이터',
        'short_name': '모닝큐레이터',
        'start_url': '/#morning',
        'display': 'standalone',
        'background_color': '#ffffff',
        'theme_color': '#059669',
        'icons': [
            {'src': '/static/favicon.svg', 'sizes': 'any', 'type': 'image/svg+xml'}
        ]
    })

@app.route('/static/<filename:path>')
def serve_static(filename):
    return static_file(filename, root=os.path.join(BASE_DIR, 'static'))

@app.route('/api/indices')
def api_indices():
    try:
        indices = collector.get_market_indices()
        return json_response({'status': 'ok', 'data': indices})
    except Exception as e:
        return json_response({'status': 'error', 'message': str(e), 'data': []})

@app.route('/api/news')
def api_news():
    force = request.query.get('refresh', '0') == '1'
    query = request.query.getunicode('q', '').strip()
    try:
        limit = int(request.query.get('limit', '0') or 0)
    except (ValueError, TypeError):
        limit = 0
    try:
        if query:
            # 키워드가 전달되면 장중 영구 아카이브 DB에서 고속 검색
            news = collector.search_news_archive(query=query, limit=300)
        else:
            news = collector.get_all_news(force_refresh=force)
        if limit > 0:
            news = news[:limit]
        return json_response({'status': 'ok', 'count': len(news), 'news': news, 'data': news})
    except Exception as e:
        return json_response({'status': 'error', 'message': str(e), 'news': [], 'data': []})

@app.route('/api/news/archive')
def api_news_archive():
    query = request.query.getunicode('q', '').strip()
    limit = int(request.query.get('limit', 250))
    try:
        news = collector.search_news_archive(query=query, limit=limit)
        return json_response({'status': 'ok', 'count': len(news), 'news': news})
    except Exception as e:
        return json_response({'status': 'error', 'message': str(e), 'news': []})

@app.route('/api/sihwang/issues')
def api_sihwang_issues():
    force = request.query.get('refresh', '0') == '1'
    try:
        data = collector.get_sihwangkase_issues(force_refresh=force)
        return json_response(data)
    except Exception as e:
        return json_response({'status': 'error', 'message': str(e), 'hot_mentions': [], 'issues': []})

@app.route('/api/sihwang/watchlist')
def api_sihwang_watchlist():
    force = request.query.get('refresh', '0') == '1'
    try:
        data = collector.get_sihwangkase_watchlist(force_refresh=force)
        return json_response(data)
    except Exception as e:
        return json_response({'status': 'error', 'message': str(e), 'groups': []})

@app.route('/api/stock/detail')
def api_stock_detail():
    code = request.query.get('code', '').strip()
    try:
        data = collector.get_stock_detail(code)
        return json_response(data)
    except Exception as e:
        return json_response({'status': 'error', 'message': str(e)})

@app.route('/api/stock/chart')
def api_stock_chart():
    code = request.query.get('code', '').strip()
    try:
        data = collector.get_stock_chart(code)
        return json_response(data)
    except Exception as e:
        return json_response({'status': 'error', 'message': str(e), 'rows': []})

@app.route('/api/macro')
def api_macro():
    force = request.query.get('refresh', '0') == '1'
    try:
        data = collector.get_macro_data(force_refresh=force)
        return json_response(data)
    except Exception as e:
        return json_response({'status': 'error', 'message': str(e), 'items': []})

@app.route('/api/futures/indicators')
@app.route('/api/indicators')
def api_indicators():
    force = request.query.get('refresh', '0') == '1'
    try:
        data = collector.get_indicators_data(force_refresh=force)
        return json_response(data)
    except Exception as e:
        return json_response({'status': 'error', 'message': str(e)})

@app.route('/api/calendar')
def api_calendar():
    force = request.query.get('refresh', '0') == '1'
    month = request.query.get('month', '').strip()
    try:
        data = collector.get_calendar_data(month=month, force_refresh=force)
        return json_response(data)
    except Exception as e:
        return json_response({'status': 'error', 'message': str(e), 'events': []})

def get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"

@app.route('/api/network/info')
def api_network_info():
    if IS_PRODUCTION:
        response.status = 404
        return json_response({'status': 'error', 'message': 'Not available in production'})
    ip = get_local_ip()
    port = request.environ.get('SERVER_PORT', 5000)
    t_status = tunnel_helper.get_tunnel_status()
    return json_response({
        'status': 'ok',
        'local_ip': ip,
        'port': port,
        'local_url': f"http://{ip}:{port}",
        'tunnel': t_status,
        'tip': '같은 Wi-Fi(공유기)에 연결된 스마트폰, 태블릿, PC 브라우저에서 위 주소로 바로 접속할 수 있습니다.'
    })

@app.route('/api/tunnel/start')
def api_tunnel_start():
    if IS_PRODUCTION:
        response.status = 404
        return json_response({'status': 'error', 'message': 'Not available in production'})
    port = int(request.environ.get('SERVER_PORT', 5000))
    res = tunnel_helper.start_tunnel(port)
    return json_response(res)

@app.route('/api/tunnel/status')
def api_tunnel_status():
    if IS_PRODUCTION:
        response.status = 404
        return json_response({'status': 'error', 'message': 'Not available in production'})
    res = tunnel_helper.get_tunnel_status()
    return json_response(res)

@app.route('/api/tunnel/stop')
def api_tunnel_stop():
    if IS_PRODUCTION:
        response.status = 404
        return json_response({'status': 'error', 'message': 'Not available in production'})
    res = tunnel_helper.stop_tunnel()
    return json_response(res)

@app.route('/mini')
def mini_window():
    template_path = os.path.join(BASE_DIR, 'templates', 'mini.html')
    if os.path.exists(template_path):
        with open(template_path, 'r', encoding='utf-8') as f:
            return f.read()
    disk_mini = os.path.join(r'C:\Users\Administrator\Desktop\Overhang', 'templates', 'mini.html')
    if os.path.exists(disk_mini):
        with open(disk_mini, 'r', encoding='utf-8') as f:
            return f.read()
    return "Mini window template not found."

@app.route('/api/charts')
def api_charts():
    try:
        force = request.query.get('refresh', '0') == '1'
        data = collector.get_charts_data(force_refresh=force)
        return json_response(data)
    except Exception as e:
        return json_response({'status': 'error', 'message': str(e)})

@app.route('/api/closing')
def api_closing():
    if not _is_admin_request():
        response.status = 403
        return json_response({'status': 'error', 'message': '관리자 인증이 필요합니다.'})
    try:
        data = collector.get_closing_market_data()
        return json_response(data)
    except Exception as e:
        return json_response({'status': 'error', 'message': str(e)})

@app.route('/api/aftermarket')
def api_aftermarket():
    if not _is_admin_request():
        response.status = 403
        return json_response({'status': 'error', 'message': '관리자 인증이 필요합니다.'})
    force = request.query.get('refresh', '0') == '1'
    try:
        data = collector.get_aftermarket_data(force_refresh=force)
        return json_response(data)
    except Exception as e:
        return json_response({'status': 'error', 'message': str(e), 'rising': [], 'falling': []})

@app.route('/api/refresh', method=['GET', 'POST'])
def api_refresh():
    try:
        ip = _client_ip()
        now_ts = time.time()
        if IS_PRODUCTION and not _is_admin_request():
            last_ts = _refresh_ip_tracker.get(ip, 0.0)
            if now_ts - last_ts < 120:
                # 운영 환경에서 비관리자의 빈번한 전체 재수집 요청은 캐시된 데이터를 반환하고 과부하 방지
                news = collector.get_all_news(force_refresh=False)
                indices = collector.get_market_indices()
                return json_response({
                    'status': 'ok',
                    'cached': True,
                    'news_count': len(news),
                    'news': news,
                    'indices': indices,
                })
        _refresh_ip_tracker[ip] = now_ts
        collector._cache['news'] = []
        collector._cache['indices'] = {}
        collector._cache['last_news_time'] = 0
        collector._cache['last_indices_time'] = 0
        collector._aftermarket_cache['data'] = None
        collector._aftermarket_cache['last_time'] = 0
        news = collector.get_all_news(force_refresh=True)
        indices = collector.get_market_indices()
        return json_response({
            'status': 'ok',
            'news_count': len(news),
            'news': news,
            'indices': indices,
        })
    except Exception as e:
        return json_response({'status': 'error', 'message': str(e)})

@app.route('/api/admin/verify', method=['POST'])
def api_admin_verify():
    try:
        client_ip = _client_ip()
        now_ts = time.time()
        rec = _admin_fail_tracker.get(client_ip)
        if rec and rec.get('locked_until', 0) > now_ts:
            wait_sec = int(rec['locked_until'] - now_ts)
            response.status = 429
            return json_response({'status': 'error', 'valid': False, 'message': f'인증 시도가 너무 많습니다. {wait_sec}초 후 다시 시도해 주세요.'})

        payload = request.json or {}
        pin = str(payload.get('pin') or '').strip()
        if verify_admin_pin(pin):
            _admin_fail_tracker.pop(client_ip, None)
            response.set_cookie(
                'msc_admin_sess',
                _make_admin_token(),
                path='/',
                httponly=True,
                samesite='Lax',
                secure=IS_PRODUCTION,
                max_age=86400 * 7
            )
            return json_response({'status': 'ok', 'valid': True})

        fails = (rec['count'] + 1) if rec else 1
        locked_until = (now_ts + 300) if fails >= 5 else 0.0
        _admin_fail_tracker[client_ip] = {'count': fails, 'locked_until': locked_until}
        response.status = 403
        return json_response({'status': 'error', 'valid': False, 'message': '관리자 PIN이 일치하지 않습니다.'})
    except Exception as e:
        response.status = 500
        return json_response({'status': 'error', 'valid': False, 'message': str(e)})

@app.route('/api/trigger_hud', method=['GET', 'POST'])
def api_trigger_hud():
    """브라우저 또는 외부 호출을 받아 바탕화면 최상단(HTS 위)에 큼직한 HUD 속보창 표시 (운영 서버에서는 비활성화)"""
    if IS_PRODUCTION:
        response.status = 403
        return json_response({'status': 'error', 'message': 'HUD trigger is local-only'})
    try:
        remote_ip = (request.environ.get('REMOTE_ADDR') or '').strip()
        if remote_ip not in ('127.0.0.1', '::1', 'localhost'):
            pin_hdr = (request.headers.get('X-Admin-Pin') or '').strip()
            if not verify_admin_pin(pin_hdr):
                response.status = 403
                return json_response({'status': 'error', 'message': 'Unauthorized HUD request'})
        data = request.json or {}
        title = data.get('title') or request.params.get('title', '실시간 증시 속보')
        source = data.get('source') or request.params.get('source', '속보')
        link = data.get('link') or request.params.get('link', '')
        pos = data.get('position') or request.params.get('position', 'bottom-right')
        show_desktop_hud(title=title, source=source, link=link, position=pos)
        return json_response({'status': 'ok'})
    except Exception as e:
        return json_response({'status': 'error', 'message': str(e)})

_seen_news_ids = set()
_watcher_initialized = False

def background_news_watcher():
    """브라우저를 내려놓거나 닫아두어도 HTS 위로 실시간 속보창을 띄워주는 독립 백그라운드 감시기"""
    global _watcher_initialized
    time.sleep(3)
    while True:
        try:
            news_list = collector.get_all_news(force_refresh=True)
            if not _watcher_initialized:
                for it in news_list:
                    _seen_news_ids.add(it['id'])
                _watcher_initialized = True
            else:
                new_items = [it for it in news_list if it['id'] not in _seen_news_ids]
                for it in new_items:
                    _seen_news_ids.add(it['id'])
                if new_items:
                    latest = new_items[0]
                    show_desktop_hud(
                        title=latest['title'],
                        source=latest.get('source', '속보'),
                        link=latest.get('link', ''),
                        position='top-center',
                        duration_sec=7
                    )
        except Exception:
            pass
        try:
            # 평일 장중(08:40~15:50)에는 미결제약정·프로그램 비차익 일중 추이를 백그라운드 자동 누적
            from datetime import datetime as _dt
            _now = _dt.now()
            _hm = _now.hour * 100 + _now.minute
            if _now.weekday() < 5 and 840 <= _hm <= 1550:
                collector.get_indicators_data(force_refresh=True)
        except Exception:
            pass
        time.sleep(30)


import socket

def find_free_port(start_port=5000):
    for port in range(start_port, start_port + 5):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.bind(('127.0.0.1', port))
            s.close()
            return port
        except Exception:
            s.close()
            continue
    return start_port

def open_browser(port):
    webbrowser.open(f'http://localhost:{port}')

def check_already_running(port=5000):
    try:
        url = f'http://127.0.0.1:{port}/'
        req = urllib.request.Request(url, headers={'User-Agent': 'HealthCheck'})
        with urllib.request.urlopen(req, timeout=0.8) as resp:
            if resp.status == 200:
                return True
    except Exception:
        pass
    return False

if __name__ == '__main__':
    # 1. 만약 --hud 인자로 호출된 경우: 웹 서버가 아니라 단독 속보 HUD 창만 띄우고 즉시 종료!
    if len(sys.argv) > 1 and sys.argv[1] == '--hud':
        title = sys.argv[2] if len(sys.argv) > 2 else "실시간 증시 속보"
        source = sys.argv[3] if len(sys.argv) > 3 else "속보"
        link = sys.argv[4] if len(sys.argv) > 4 else ""
        pos = sys.argv[5] if len(sys.argv) > 5 else "top-center"
        dur = 7
        if len(sys.argv) > 6:
            try: dur = int(sys.argv[6])
            except Exception: pass
        from desktop_hud import run_hud_window
        run_hud_window(title, source, link, pos, dur)
        sys.exit(0)
    # 클라우드 환경(PORT 환경 변수) 우선 처리
    env_port = os.environ.get('PORT')
    if env_port:
        port = int(env_port)
    else:
        if check_already_running(5000):
            if sys.platform == 'win32':
                webbrowser.open('http://localhost:5000')
            sys.exit(0)
        port = find_free_port(5000)
        if sys.platform == 'win32' and not os.environ.get('RENDER'):
            Timer(1.5, open_browser, args=[port]).start()

    local_ip = get_local_ip()
    print("=" * 60)
    print(f"[Morning Stock Radar] 모닝 증시 큐레이터 서버 시작...")
    print(f"▶ 서버 포트: {port}")
    if sys.platform == 'win32':
        print(f"▶ 로컬 PC 브라우저 주소: http://localhost:{port}")
        print(f"▶ 같은 Wi-Fi 제자/스마트폰/태블릿 접속 주소: http://{local_ip}:{port}")
    print("=" * 60)
    
    # HTS 위 속보 오버레이 백그라운드 감시 스레드 시작
    threading.Thread(target=background_news_watcher, daemon=True).start()
    # 서버 시작 직후 야간선물·매크로 캐시 백그라운드 1회 프리워밍 (첫 탭 진입 지연 최소화)
    def _warmup_caches():
        try:
            collector.get_charts_data(force_refresh=False)
            collector.get_macro_data(force_refresh=False)
        except Exception:
            pass
    threading.Thread(target=_warmup_caches, daemon=True).start()
    
    # 멀티스레드 WSGI 서버 어댑터 (동시 접속 및 모바일 제자 접속 시 블로킹 방지)
    from wsgiref.simple_server import WSGIServer, make_server
    from socketserver import ThreadingMixIn

    class ThreadingWSGIServer(ThreadingMixIn, WSGIServer):
        daemon_threads = True

    import bottle
    class ThreadedWSGIRefServer(bottle.ServerAdapter):
        def run(self, handler):
            server = make_server(self.host, self.port, handler, server_class=ThreadingWSGIServer)
            server.serve_forever()

    # 서버 실행 (0.0.0.0으로 바인딩하여 동일 공유기/와이파이 내 모바일 및 타 기기 접근 허용)
    run(app, host='0.0.0.0', port=port, server=ThreadedWSGIRefServer, quiet=True)
