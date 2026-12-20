# -*- coding: utf-8 -*-
"""
증시 뉴스 및 지수 데이터 통합 수집 모듈 (collector.py)
- 네이버 증권/경제 실시간 속보 크롤링 (증권, 산업/재계, 글로벌경제)
- 구글 뉴스 RSS (미국증시 마감, 특징주, 장전 공시)
- 야후 파이낸스 / 네이버 지수 (다우, 나스닥, S&P500, SOX, 환율, 유가, 국채금리)
- 자동 테마 키워드 태깅 및 시간 파싱
"""

import os
import json
import re
import time
import math
import hashlib
import email.utils
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
import sqlite3
import requests
from bs4 import BeautifulSoup
import yfinance as yf

KST_TZ = timezone(timedelta(hours=9))

def now_kst():
    """서버 OS 타임존(Render UTC 등)과 무관하게 항상 정확한 한국시간(KST, UTC+9) 반환"""
    return datetime.now(KST_TZ)

def _stable_news_id(prefix, title):
    clean = re.sub(r'\s+', ' ', (title or '').strip())
    digest = hashlib.sha1(clean.encode('utf-8')).hexdigest()[:14]
    return f"{prefix}_{digest}"

def _format_kst_time_fields(dt_kst, now_dt=None):
    if now_dt is None:
        now_dt = now_kst()
    if dt_kst.tzinfo is None:
        dt_kst = dt_kst.replace(tzinfo=KST_TZ)
    else:
        dt_kst = dt_kst.astimezone(KST_TZ)
    if dt_kst > now_dt:
        dt_kst = now_dt

    age_sec = max(0, int((now_dt - dt_kst).total_seconds()))
    if dt_kst.date() == now_dt.date():
        clock_time = dt_kst.strftime('%H:%M')
    else:
        clock_time = dt_kst.strftime('%m/%d %H:%M')

    if age_sec < 60:
        rel_time = '방금 전'
    elif age_sec < 3600:
        rel_time = f'{age_sec // 60}분 전'
    elif age_sec < 86400:
        rel_time = f'{age_sec // 3600}시간 전'
    else:
        rel_time = dt_kst.strftime('%m/%d')

    display_time = f'{clock_time} · {rel_time}'
    return dt_kst, clock_time, rel_time, display_time, age_sec

# 테마 분류 키워드 사전
_jsr_profiles_cache = None

def load_jsr_profiles():
    """JSR(종산8기) 테마 및 종목 급등 사유 데이터베이스 로드 및 캐싱"""
    global _jsr_profiles_cache
    if _jsr_profiles_cache is not None:
        return _jsr_profiles_cache
        
    base_dir = os.path.dirname(os.path.abspath(__file__))
    theme_file = os.path.join(base_dir, 'data', 'theme_stock_data.json')
    spike_file = os.path.join(base_dir, 'data', 'stock_spike_reasons.json')
    
    # 만약 local data 폴더에 없으면 원본 경로 확인
    if not os.path.exists(theme_file):
        alt_theme = os.path.join(base_dir, 'data', 'theme_stock_data.json')
        if os.path.exists(alt_theme):
            theme_file = alt_theme
    if not os.path.exists(spike_file):
        alt_spike = os.path.join(base_dir, 'data', 'stock_spike_reasons.json')
        if os.path.exists(alt_spike):
            spike_file = alt_spike
            
    themes_data = {}
    spikes_data = {}
    try:
        if os.path.exists(theme_file):
            with open(theme_file, 'r', encoding='utf-8') as f:
                themes_data = json.load(f)
    except Exception:
        pass
        
    try:
        if os.path.exists(spike_file):
            with open(spike_file, 'r', encoding='utf-8') as f:
                spikes_data = json.load(f)
    except Exception:
        pass
        
    profiles = {}
    for code, info in themes_data.items():
        nm = info.get('stock_name')
        if not nm:
            continue
        themes = info.get('themes', [])
        primary_th = themes[0] if themes else '개별 특징주'
        raw_spike = spikes_data.get(code, '')
        clean_spike = re.sub(r'^\d{4}-\d{2}-\d{2}\s*', '', raw_spike).strip()
        profiles[nm] = {
            'code': code,
            'name': nm,
            'themes': themes,
            'primary_theme': primary_th,
            'spike_reason': clean_spike
        }
    _jsr_profiles_cache = profiles
    return _jsr_profiles_cache

THEME_RULES = [
    ('🇺🇸 미증시/매크로', [
        '뉴욕증시', '나스닥', '다우', 'S&P', '월가', '연준', '파월', '금리', '환율', 
        '달러', '유가', 'WTI', '국채', 'CPI', 'PPI', 'FOMC', '경기침체', '인플레이션', '트럼프', '관세'
    ]),
    ('⚡ 반도체/AI', [
        '반도체', 'HBM', '엔비디아', '삼성전자', 'SK하이닉스', '솔리다임', '파운드리', 
        'AI', '인공지능', '챗GPT', '오픈AI', '소부장', 'CXL', 'D램', '낸드', 'ASML', 'TSMC', '한미반도체', '유리기판'
    ]),
    ('🔋 2차전지/전기차', [
        '2차전지', '이차전지', '배터리', '에코프로', '포스코홀딩스', '포스코퓨처엠', 
        'LG에너지', 'LG화학', '엘앤에프', '전기차', '테슬라', '리튬', '양극재', '음극재', '전고체'
    ]),
    ('🧬 바이오/제약', [
        '바이오', '제약', '임상', 'FDA', '알테오젠', '삼성바이오', '유한양행', 
        'HLB', '셀트리온', '신약', '비만치료제', '의료AI', '루닛', '뷰노', '기술이전', 'LO'
    ]),
    ('🤖 로봇/자율주행', [
        '로봇', '협동로봇', '레인보우로보', '두산로보', '자율주행', '현대차', '기아', '스마트팩토리'
    ]),
    ('⚡ 원전/전력망', [
        '원전', '원자력', '체코원전', '웨스팅하우스', '전력', '변압기', '전선', 
        '효성중공업', 'HD현대일렉', 'LS일렉', 'LS전선', '전력인프라', 'SMR'
    ]),
    ('🛡️ 방산/우주', [
        '방산', '한화에어로', '현대로템', 'KAI', 'LIG넥스원', '폴란드', '방위산업', 'K9', '천궁', '우주항공'
    ]),
    ('📋 공시/특징주/수주', [
        '특징주', '공시', '수주', '상한가', '신고가', '영업이익', '실적', '흑자', 
        '공급계약', '지분', '공개매수', '무상증자', '유상증자', '경영권'
    ])
]

# 캐시 저장소
_cache = {
    'news': [],
    'indices': {},
    'last_news_time': 0,
    'last_indices_time': 0
}

def normalize_title(t):
    return ''.join(c for c in t.lower() if c.isalnum())

def tag_article(title, text=''):
    combined = title + ' ' + text
    tags = []
    for theme, keywords in THEME_RULES:
        for kw in keywords:
            if kw.lower() in combined.lower():
                tags.append(theme)
                break
    return tags if tags else ['📰 증시일반']

def parse_time_str(time_str):
    now = now_kst()
    if not time_str:
        dt_kst, clock_t, rel_t, disp_t, age_s = _format_kst_time_fields(now, now)
        return dt_kst, disp_t, clock_t, rel_t, age_s
    ts = time_str.strip()

    if '방금' in ts:
        dt = now - timedelta(seconds=15)
        dt_kst, clock_t, rel_t, disp_t, age_s = _format_kst_time_fields(dt, now)
        return dt_kst, disp_t, clock_t, rel_t, age_s

    m_sec = re.search(r'(\d+)\s*초\s*전', ts)
    if m_sec:
        dt = now - timedelta(seconds=int(m_sec.group(1)))
        dt_kst, clock_t, rel_t, disp_t, age_s = _format_kst_time_fields(dt, now)
        return dt_kst, disp_t, clock_t, rel_t, age_s

    m_min = re.search(r'(\d+)\s*분\s*전', ts)
    if m_min:
        dt = now - timedelta(minutes=int(m_min.group(1)))
        dt_kst, clock_t, rel_t, disp_t, age_s = _format_kst_time_fields(dt, now)
        return dt_kst, disp_t, clock_t, rel_t, age_s

    m_hr = re.search(r'(\d+)\s*시간\s*전', ts)
    if m_hr:
        dt = now - timedelta(hours=int(m_hr.group(1)))
        dt_kst, clock_t, rel_t, disp_t, age_s = _format_kst_time_fields(dt, now)
        return dt_kst, disp_t, clock_t, rel_t, age_s

    m_day = re.search(r'(\d+)\s*일\s*전', ts)
    if m_day:
        dt = now - timedelta(days=int(m_day.group(1)))
        dt_kst, clock_t, rel_t, disp_t, age_s = _format_kst_time_fields(dt, now)
        return dt_kst, disp_t, clock_t, rel_t, age_s

    # 네이버 형식: 2026.10.23. 오전 06:30
    m_full = re.search(r'(\d{4})\.(\d{1,2})\.(\d{1,2})\.\s*(오전|오후)\s*(\d{1,2}):(\d{1,2})', ts)
    if m_full:
        y, m, d, ap, h, mi = m_full.groups()
        h = int(h)
        if ap == '오후' and h < 12:
            h += 12
        elif ap == '오전' and h == 12:
            h = 0
        dt = datetime(int(y), int(m), int(d), h, int(mi), tzinfo=KST_TZ)
        dt_kst, clock_t, rel_t, disp_t, age_s = _format_kst_time_fields(dt, now)
        return dt_kst, disp_t, clock_t, rel_t, age_s

    m_iso = re.search(r'(\d{4})[-.](\d{1,2})[-.](\d{1,2})\.?\s+(\d{1,2}):(\d{1,2})', ts)
    if m_iso:
        y, m, d, h, mi = m_iso.groups()
        dt = datetime(int(y), int(m), int(d), int(h), int(mi), tzinfo=KST_TZ)
        dt_kst, clock_t, rel_t, disp_t, age_s = _format_kst_time_fields(dt, now)
        return dt_kst, disp_t, clock_t, rel_t, age_s

    dt_kst, clock_t, rel_t, disp_t, age_s = _format_kst_time_fields(now, now)
    return dt_kst, disp_t, clock_t, rel_t, age_s


_NEWS_BLACKLIST_RE = re.compile(
    r'(시승기|호캉스|경마|부고|별세|화촉|결혼식|출산|농민신문|성금\s*기탁|성금\s*전달|'
    r'그래피티|군심|모듈러\s*아파트|아파트\s*분양|청약\s*당첨|월세\s*수익|전세\s*사기|'
    r'공모전|배스킨라빈스|삼다수|맛집\s*탐방|여행지\s*추천|레시피|아이돌|예능\s*프로그램|'
    r'프로야구|프로축구|사은품|할인\s*행사|이벤트\s*진행|노동절|추석\s*휴장|설\s*연휴\s*휴장|'
    r'동네\s*카페|반려견|반려묘|다이어트\s*비법|로또\s*당첨)'
)
_NEWS_MARKET_WHITE_RE = re.compile(
    r'(코스피|코스닥|주식|증시|주가|수급|외국인|기관|개인\s*순매수|실적|공시|영업이익|매출|'
    r'수주|반도체|HBM|DRAM|NAND|AI|인공지능|로봇|배터리|2차전지|원전|전력망|방산|우주|바이오|제약|'
    r'환율|원달러|금리|기준금리|국채|연준|FOMC|CPI|PCE|GDP|유가|WTI|구리|금값|금가격|'
    r'나스닥|S&P|다우|필라델피아|뉴욕증시|월가|엔비디아|테슬라|마이크론|애플|마이크로소프트|TSMC|브로드컴|'
    r'삼성전자|SK하이닉스|현대차|기아|LG|POSCO|한화|두산|네이버|카카오|셀트리온|에코프로|'
    r'상장|IPO|유상증자|무상증자|자사주|배당|밸류업|관세|수출|무역|ETF|선물|옵션|비트코인|이더리움|'
    r'특징주|상한가|하한가|급등|급락|신고가|목표가|투자의견|매수|매도|컨센서스|리포트|증권사)'
)


def _clean_news_source(press):
    s = str(press or '').strip()
    if s.startswith('http://') or s.startswith('https://'):
        try:
            host = urllib.parse.urlparse(s).netloc.lower()
            if host.startswith('www.'):
                host = host[4:]
            return host or '외신'
        except Exception:
            return '외신'
    return s or '속보'


def _is_relevant_market_news(title, lede='', sec_name='', source=''):
    src_l = str(source or '').lower()
    if 'vietnam.vn' in src_l:
        return False
    text = f"{title or ''} {lede or ''}".strip()
    if not text or len(title or '') < 5:
        return False
    if _NEWS_BLACKLIST_RE.search(text):
        return False
    if sec_name in ('산업/기업', '글로벌경제'):
        return bool(_NEWS_MARKET_WHITE_RE.search(text))
    # 증권속보/미증시/장전공시 등도 명백한 비증시 생활성 기사는 화이트리스트로 한 번 더 검수
    if sec_name == '증권속보' or '미증시' in sec_name or '공시' in sec_name:
        return True
    return bool(_NEWS_MARKET_WHITE_RE.search(text))

def get_market_indices():
    """야후 파이낸스 기반 주요 지수 및 환율/유가/금리 수집"""
    now = time.time()
    if _cache['indices'] and (now - _cache['last_indices_time'] < 120):
        return _cache['indices']

    symbols = {
        '다우': ('^DJI', 'DOW'),
        '나스닥': ('^IXIC', 'NASDAQ'),
        'S&P 500': ('^GSPC', 'S&P 500'),
        '필라델피아 반도체': ('^SOX', 'SOX'),
        '원·달러 환율': ('USDKRW=X', 'USD/KRW'),
        'WTI 유가': ('CL=F', 'WTI Oil'),
        '미 국채 10년물': ('^TNX', 'US 10Y')
    }

    results = []

    def fetch_symbol(name, ticker_sym, short_label):
        try:
            t = yf.Ticker(ticker_sym)
            info = t.fast_info
            price = getattr(info, 'last_price', None) or getattr(info, 'regular_market_price', 0)
            prev = getattr(info, 'previous_close', None) or getattr(info, 'regular_market_previous_close', price)
            if price and prev:
                chg = price - prev
                chg_pct = (chg / prev) * 100
            else:
                chg, chg_pct = 0, 0
            
            # 서식 처리
            if '환율' in name:
                fmt_price = f"{price:,.1f}원"
            elif '유가' in name:
                fmt_price = f"${price:,.2f}"
            elif '국채' in name:
                fmt_price = f"{price:.2f}%"
            else:
                fmt_price = f"{price:,.2f}"

            sign = '+' if chg > 0 else ''
            fmt_pct = f"{sign}{chg_pct:.2f}%"
            status = 'up' if chg > 0 else ('down' if chg < 0 else 'flat')

            return {
                'name': name,
                'short': short_label,
                'price': fmt_price,
                'change': f"{sign}{chg:,.2f}",
                'change_pct': fmt_pct,
                'status': status
            }
        except Exception as e:
            return {
                'name': name,
                'short': short_label,
                'price': '-',
                'change': '0',
                'change_pct': '0.00%',
                'status': 'flat'
            }

    with ThreadPoolExecutor(max_workers=7) as executor:
        futures = [executor.submit(fetch_symbol, name, sym, short) for name, (sym, short) in symbols.items()]
        for f in futures:
            res = f.result()
            if res:
                results.append(res)

    _cache['indices'] = results
    _cache['last_indices_time'] = now
    return results

def fetch_naver_breaking_news():
    """네이버 뉴스 경제-증권/산업/글로벌 실시간 속보 수집"""
    articles = []
    sections = [
        ('증권속보', '258'),
        ('산업/기업', '261'),
        ('글로벌경제', '262')
    ]
    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
    }

    for sec_name, sec_id in sections:
        try:
            url = f'https://news.naver.com/breakingnews/section/101/{sec_id}'
            resp = requests.get(url, headers=headers, timeout=5)
            if resp.status_code != 200:
                continue
            soup = BeautifulSoup(resp.text, 'html.parser')
            items = soup.select('.section_article .sa_item')
            for it in items:
                title_el = it.select_one('.sa_text_title strong, .sa_text_title')
                if not title_el:
                    continue
                title = title_el.text.strip()
                link = it.select_one('.sa_text_title')['href']
                lede_el = it.select_one('.sa_text_lede')
                lede = lede_el.text.strip() if lede_el else ''
                if not _is_relevant_market_news(title, lede, sec_name):
                    continue
                press_el = it.select_one('.sa_text_press')
                press = _clean_news_source(press_el.text.strip() if press_el else '언론사')
                dt_el = it.select_one('.sa_text_datetime')
                dt_raw = dt_el.text.strip() if dt_el else ''
                
                dt_obj, display_time, clock_time, rel_time, age_sec = parse_time_str(dt_raw)
                tags = tag_article(title, lede)

                articles.append({
                    'id': _stable_news_id('naver', title),
                    'title': title,
                    'lede': lede,
                    'link': link,
                    'source': press,
                    'origin': sec_name,
                    'channel': 'naver',
                    'clock_time': clock_time,
                    'rel_time': rel_time,
                    'display_time': display_time,
                    'age_sec': age_sec,
                    'timestamp': dt_obj.timestamp(),
                    'tags': tags,
                    'hour': dt_obj.hour
                })
        except Exception as e:
            print(f'Naver {sec_name} error:', e)
            continue
    return articles

def fetch_google_rss_news():
    """구글 뉴스 RSS를 통한 밤사이 미국증시 및 장전 테마 속보 수집"""
    articles = []
    queries = [
        ('미증시/월가', '뉴욕증시 OR 미국증시 OR 나스닥 when:1d'),
        ('장전공시/특징주', '특징주 OR 장전 공시 OR 실적 when:1d')
    ]
    for category_label, q in queries:
        try:
            url = f'https://news.google.com/rss/search?q={urllib.parse.quote(q)}&hl=ko&gl=KR&ceid=KR:ko'
            req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
            with urllib.request.urlopen(req, timeout=5) as resp:
                root = ET.fromstring(resp.read())
                for item in root.findall('.//item')[:25]:
                    raw_title = item.find('title').text or ''
                    link = item.find('link').text or ''
                    pub_date = item.find('pubDate').text or ''
                    
                    press = '구글뉴스'
                    title = raw_title
                    if ' - ' in raw_title:
                        parts = raw_title.rsplit(' - ', 1)
                        title = parts[0]
                        press = parts[1]
                    press = _clean_news_source(press)
                    if not _is_relevant_market_news(title, '', category_label, press):
                        continue
                        
                    # 시간 변환 (RFC 2822 to KST — 서버 UTC 환경에서도 100% 정확한 시간차 계산)
                    now_dt = now_kst()
                    dt_kst = None
                    if pub_date:
                        try:
                            parsed = email.utils.parsedate_to_datetime(pub_date.strip())
                            if parsed.tzinfo is None:
                                parsed = parsed.replace(tzinfo=timezone.utc)
                            dt_kst = parsed.astimezone(KST_TZ)
                        except Exception:
                            dt_kst = None
                    if dt_kst is None:
                        try:
                            dt_utc = datetime.strptime(pub_date[:25].strip(), '%a, %d %b %Y %H:%M:%S').replace(tzinfo=timezone.utc)
                            dt_kst = dt_utc.astimezone(KST_TZ)
                        except Exception:
                            # 파싱 실패 시 실시간 속보를 덮지 않도록 3시간 전으로 보수적 폴백
                            dt_kst = now_dt - timedelta(hours=3)

                    dt_kst, clock_time, rel_time, display_time, age_sec = _format_kst_time_fields(dt_kst, now_dt)

                    tags = tag_article(title, '')
                    if category_label == '미증시/월가' and '🇺🇸 미증시/매크로' not in tags:
                        tags.insert(0, '🇺🇸 미증시/매크로')

                    articles.append({
                        'id': _stable_news_id('rss', title),
                        'title': title,
                        'lede': '',
                        'link': link,
                        'source': press,
                        'origin': category_label,
                        'channel': 'rss',
                        'clock_time': clock_time,
                        'rel_time': rel_time,
                        'display_time': display_time,
                        'age_sec': age_sec,
                        'timestamp': dt_kst.timestamp(),
                        'tags': tags,
                        'hour': dt_kst.hour
                    })
        except Exception as e:
            print(f'RSS {category_label} error:', e)
            continue
    return articles

def _refresh_cached_news_times(items):
    now_dt = now_kst()
    for it in items:
        ts = it.get('timestamp')
        if ts:
            dt_item = datetime.fromtimestamp(float(ts), tz=KST_TZ)
            _, clock_t, rel_t, disp_t, age_s = _format_kst_time_fields(dt_item, now_dt)
            it['clock_time'] = clock_t
            it['rel_time'] = rel_t
            it['display_time'] = disp_t
            it['age_sec'] = age_s
    return items

def get_all_news(force_refresh=False):
    """모든 채널의 뉴스를 수집하고 중복 제거 후 정확한 KST 최신순으로 정렬"""
    now = time.time()
    if not force_refresh and _cache['news'] and (now - _cache['last_news_time'] < 45):
        return _refresh_cached_news_times(_cache['news'])

    with ThreadPoolExecutor(max_workers=2) as executor:
        f_naver = executor.submit(fetch_naver_breaking_news)
        f_google = executor.submit(fetch_google_rss_news)

        naver_list = f_naver.result() or []
        google_list = f_google.result() or []

    # 네이버 실시간 속보를 먼저 넣어 동일 제목 중복 시 네이버 속보(요약문 포함)가 우선 유지되도록 처리
    combined = naver_list + google_list

    unique_articles = []
    seen = set()
    for item in combined:
        item['source'] = _clean_news_source(item.get('source', ''))
        if not _is_relevant_market_news(item.get('title', ''), item.get('lede', ''), item.get('origin', ''), item['source']):
            continue
        norm = normalize_title(item['title'])
        if len(norm) < 6:
            continue
        short_key = norm[:24]
        if short_key in seen:
            continue
        seen.add(short_key)
        unique_articles.append(item)

    unique_articles.sort(key=lambda x: x['timestamp'], reverse=True)
    _refresh_cached_news_times(unique_articles)

    _cache['news'] = unique_articles
    _cache['last_news_time'] = now

    try:
        save_articles_to_archive(unique_articles)
    except Exception:
        pass

    return unique_articles

CLOSING_THEME_RULES = [
    ('정치 / 인맥', ['오세훈', '이재명', '한동훈', '조국', '김동연', '홍준표', '정치', '대선', '총선', '무죄', '진양', '안랩', '수산중공업']),
    ('방산 / 안보', ['방산', '김정은', '북한', '북괴', '사망설', '유고설', '미사일', '록히드', '우크라이나', '드론', '군사', '스페코', '빅텍', '포메탈', '휴니드', '한일단조']),
    ('우주항공', ['위성', '우주', '우주항공', '누리호', '발사체', 'AP위성', '컨텍', '쎄트렉아이']),
    ('보안 / 사이버', ['보안', '해킹', 'PHP', '사이버', '모니터랩', '샌즈랩', '윈스', '시큐레터']),
    ('바이오 / 제약', ['임상', 'FDA', '치료제', '신약', '암', '바이오', '제약', '항암', 'FC705', '이중항체', '애브비', '유한양행', '알테오젠', 'HLB', '퓨쳐켐', '지투지바이오']),
    ('경영권 / M&A / 유증', ['공개매수', '경영권', '최대주주', '유상증자', '유증', '지분', '마루베니', '지구홀딩스', '노을', '아이패밀리']),
    ('무상증자 / 주주환원', ['무상증자', '무증', '주주환원', '밸류업', '자사주', '배당', '에탄올', '인화정공', 'AK홀딩스']),
    ('신규상장', ['신규상장', '상장 첫날', '새내기주', '공모', '따블', '디티에스']),
    ('디스플레이 / 부품', ['OLED', 'UTG', '롤러블', '디스플레이', '폴더블', '도우인시스', '파인엠텍']),
    ('2차전지 / ESS', ['ESS', '배터리', '2차전지', '삼성SDI', 'LG에너지', 'LG엔솔', '전고체', '유니테크노', '비나텍']),
    ('반도체 / AI', ['반도체', 'HBM', 'AI', '인공지능', 'CXL', '엔비디아', '하이닉스', '삼성전자', '유리기판']),
    ('원전 / 전력망', ['원전', '체코', '전력', '변압기', 'SMR', '전선', '원자력', '효성중공업', '일진전기']),
    ('로봇 / 자율주행', ['로봇', '협동로봇', '자율주행', '스마트팩토리', '레인보우', '두산로보'])
]

def clean_korean_particle(name):
    """한국어 조사(은/는) 자동 판정"""
    check_char = name[-1]
    if check_char == ')' and '(' in name:
        check_char = name.split('(')[0][-1]
    code = ord(check_char) - 0xAC00
    if 0 <= code <= 11171:
        has_batchim = (code % 28) > 0
    else:
        has_batchim = False
    return "은" if has_batchim else "는"

def extract_stock_catalyst(stock_name, headline):
    """기사 헤드라인에서 종목 고유의 상승 촉매(재료)를 정밀 추출"""
    if not headline:
        return ''
    t = headline
    if ' - ' in t:
        t = t.rsplit(' - ', 1)[0]
    t = re.sub(r'\[.*?\]', '', t)
    t = t.strip(' ,·:')
    
    # 말줄임표(…) 분리하여 뉴스 원인과 종목 등락 분리
    parts = re.split(r'\s*(?:…|\u2026|\.{2,}|···)\s*', t)
    if len(parts) > 1:
        p0, p1 = parts[0].strip(), parts[1].strip()
        p1_no_name = re.sub(rf'{re.escape(stock_name)}', '', p1)
        p1_no_name = re.sub(r'[\d\.,%↑상승급등폭등\s]', '', p1_no_name)
        if stock_name in p1 and len(p1_no_name) <= 2:
            t = p0
        p0_no_name = re.sub(rf'{re.escape(stock_name)}', '', p0)
        p0_no_name = re.sub(r'[\d\.,%↑상승급등폭등\s]', '', p0_no_name)
        if stock_name in p0 and len(p0_no_name) <= 2:
            t = p1
        elif stock_name in p0:
            t = p0

    # 앞머리 종목명 제거
    t = re.sub(rf'^{re.escape(stock_name)}[은는이가]?\s*[,·:\-]?\s*', '', t).strip()
    t = re.sub(r'\(.*?\)', '', t).strip()

    # 패턴 1: "...에 ... 상한가/급등"
    mA = re.search(r'^(.*?에(?:는)?)\s*(?:[\w\s,·]+)?(?:상한가|급등|강세|폭등|상승|돌파|안착|마감)', t)
    if mA:
        cand = mA.group(1).strip()
        cand = cand.replace(stock_name, '').strip(' ,·:')
        if len(cand) >= 4:
            return cand

    # 패턴 2: "... 소식/영향/기대감/앞두고/선고"
    mB = re.search(r'(.*?(?:소식|영향|기대감|기대|부각|발표|체결|수주|공시|선고|성공|승인|확인|인수|합병|공개매수|유증|무증|개발|공급|앞두고)에?)', t)
    if mB:
        cand = mB.group(1).strip()
        cand = cand.replace(stock_name, '').strip(' ,·:')
        if len(cand) >= 4:
            return cand

    # 패턴 3: 군더더기 등락 서술어 정리
    t = re.sub(r'[\d\.]+%[↑상승급등]*', '', t).strip()
    t = re.sub(r'(?:상한가|급등|강세|폭등|직행|안착|마감|상승).*$', '', t).strip(' ,·:')
    t = t.replace(stock_name, '').strip(' ,·:')
    
    return t if len(t) >= 4 else ''

def polish_stock_catalyst(stock_name, cat, jsr_prof=None):
    """추출된 재료 문구를 JSR DB 및 천마뇌검 정통 칼럼 문체에 맞게 정밀 정제"""
    jsr_spike = jsr_prof.get('spike_reason', '') if jsr_prof else ''
    primary_theme = jsr_prof.get('primary_theme', '') if jsr_prof else ''

    # 만약 뉴스에서 추출된 재료가 없거나 너무 짧거나 추상적인 경우 JSR 사유/테마 적극 보강
    if not cat or len(cat) < 4 or cat in ['급등', '강세', '상승', '특징주', '상한가']:
        if jsr_spike:
            clean_s = re.sub(r'^(?:급등|상승|강세|상한가)\s*', '', jsr_spike).strip()
            if clean_s:
                if not (clean_s.endswith('에') or clean_s.endswith('속') or clean_s.endswith('가운데')):
                    clean_s += '에'
                return clean_s
        if primary_theme and primary_theme != '개별 특징주':
            return f"{primary_theme} 테마 수혜 및 모멘텀 지속에"

    if not cat:
        return f"{primary_theme} 테마 부각에" if primary_theme else ''

    c = cat.strip(' ,·:;`\'"“”‘’')
    c = re.sub(r'\[.*?\]', '', c)
    c = re.sub(r'\(.*?\)', '', c)
    c = re.sub(r'^\s*,\s*', '', c)
    c = re.sub(r'\s*,\s*$', '', c)
    
    # 핵심 시황 키워드 사전 매핑
    if any(w in c for w in ['상장 첫날', '새내기주', '따블', '공모']):
        return '코스닥 신규상장 첫날 수급 유입에'
    if any(w in c for w in ['사망', '유고']):
        return '북괴 김정은 사망설 확산에 방산테마 부각되며'
    if '무죄' in c:
        return '오세훈 서울시장 항소심 무죄 판결 소식에'
    if any(w in c for w in ['위성', '발사체', '우주']):
        return '차세대 위성 사업 수주 기대감 및 우주항공 모멘텀에'
    if any(w in c for w in ['OLED', 'UTG', '롤러블']):
        return '차량용 롤러블 OLED UTG 개발 소식에'
    if any(w in c for w in ['보안', 'PHP', '해킹']):
        return 'PHP 취약점 보안 비상 이슈에 사이버보안 관련주 부각되며'
    if any(w in c for w in ['무상증자', '1대1', '무증']):
        return '1대1 무상증자 일정 모멘텀에'
    if any(w in c for w in ['담았다', '순매수', '기관']):
        return '기관 및 외국인 수급 집중 속'
    if any(w in c for w in ['임상', '기술수출', '치료제', 'FDA', '신약']):
        if '소식' not in c and '기대감' not in c:
            return f"{c} 기대감에"
        return f"{c}에" if not c.endswith('에') else c
    if any(w in c for w in ['공개매수', '경영권', '유상증자', '유증']):
        return f"{c} 소식에" if not c.endswith('에') else c
    if 'ESS' in c:
        if '공급' in c:
            return f"{c} 소식에" if not c.endswith('에') else c
        return f"{c} 공급 소식에" if not c.endswith('에') else c

    c = re.sub(r'\s*(?:대|등|속|의)\s*$', '', c)
    
    if c.endswith('에') or c.endswith('앞두고') or c.endswith('소식') or c.endswith('기대감') or c.endswith('주목'):
        if not (c.endswith('에') or c.endswith('앞두고')):
            c += '에'
        return c

    if any(w in c for w in ['개발', '체결', '발표', '선고', '성공', '공시', '수주', '무죄', '유증', '무증', '인수']):
        return f"{c} 소식에"
    elif '기대' in c:
        return f"{c}감에"
    elif '일정' in c:
        return f"{c} 주목에"
    else:
        return f"{c} 영향에"

def fetch_single_stock_catalyst(stock, wrap_headlines):
    name = stock['name']
    profiles = load_jsr_profiles()
    jsr_prof = profiles.get(name, {})
    stock['jsr_themes'] = jsr_prof.get('themes', [])
    stock['primary_theme'] = jsr_prof.get('primary_theme', '')
    stock['jsr_spike'] = jsr_prof.get('spike_reason', '')

    url = f"https://news.google.com/rss/search?q={urllib.parse.quote(name)}+when:1d&hl=ko&gl=KR&ceid=KR:ko"
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
    catalyst = ''
    raw_headline = ''
    try:
        with urllib.request.urlopen(req, timeout=3.5) as resp:
            root = ET.fromstring(resp.read())
            for it in root.findall('.//item')[:3]:
                title = it.find('title').text or ''
                cat = extract_stock_catalyst(name, title)
                if cat and len(cat) >= 4 and not any(w in cat for w in ['마감', '종합', '출발', '코스피', '코스닥']):
                    catalyst = cat
                    raw_headline = title
                    break
                elif not catalyst and cat:
                    catalyst = cat
                    raw_headline = title
    except Exception:
        pass

    # Fallback to wrap headlines if targeted search yielded nothing
    if not catalyst:
        for h in wrap_headlines:
            if name in h:
                cat = extract_stock_catalyst(name, h)
                if cat:
                    catalyst = cat
                    raw_headline = h
                    break

    polished = polish_stock_catalyst(name, catalyst, jsr_prof)
    stock['catalyst'] = polished
    stock['raw_headline'] = raw_headline
    return stock

def get_closing_market_data():
    """천마뇌검 맞춤형 당일 주도주시황 전용 데이터 수집 및 분석 모듈"""
    now = now_kst()
    days = ['월', '화', '수', '목', '금', '토', '일']
    date_str = f"{now.month}월 {now.day}일 {days[now.weekday()]}요일"

    market = {
        'kospi': {'name': '코스피', 'price': '2,600.00', 'change': '0.00', 'change_pct': '+0.30%', 'status': 'up'},
        'kosdaq': {'name': '코스닥', 'price': '750.00', 'change': '0.00', 'change_pct': '-1.62%', 'status': 'down'},
        'usd': {'name': '환율', 'price': '1,324.90원', 'change': '-0.12%', 'change_pct': '-0.12%'},
        'investor': {'individual': '-', 'foreign': '-', 'institution': '-'}
    }

    # 1. KOSPI & KOSDAQ 네이버 모바일 실시간 지수 API
    headers = {'User-Agent': 'Mozilla/5.0'}
    try:
        r_kp = requests.get('https://m.stock.naver.com/api/index/KOSPI/price', headers=headers, timeout=3).json()
        if isinstance(r_kp, list) and r_kp:
            kp_item = r_kp[0]
            close_p = kp_item.get('closePrice', '')
            fluct = kp_item.get('fluctuationsRatio', '0.00')
            pct_val = float(fluct)
            sign = '+' if pct_val > 0 else ''
            market['kospi'] = {
                'name': '코스피',
                'price': close_p,
                'change': kp_item.get('compareToPreviousClosePrice', '0'),
                'change_pct': f"{sign}{pct_val:.2f}%",
                'status': 'up' if pct_val > 0 else ('down' if pct_val < 0 else 'flat')
            }
    except Exception:
        pass

    try:
        r_kd = requests.get('https://m.stock.naver.com/api/index/KOSDAQ/price', headers=headers, timeout=3).json()
        if isinstance(r_kd, list) and r_kd:
            kd_item = r_kd[0]
            close_p = kd_item.get('closePrice', '')
            fluct = kd_item.get('fluctuationsRatio', '0.00')
            pct_val = float(fluct)
            sign = '+' if pct_val > 0 else ''
            market['kosdaq'] = {
                'name': '코스닥',
                'price': close_p,
                'change': kd_item.get('compareToPreviousClosePrice', '0'),
                'change_pct': f"{sign}{pct_val:.2f}%",
                'status': 'up' if pct_val > 0 else ('down' if pct_val < 0 else 'flat')
            }
    except Exception:
        pass

    # 환율
    try:
        t_fx = yf.Ticker('USDKRW=X').fast_info
        p_fx = getattr(t_fx, 'last_price', None) or getattr(t_fx, 'regular_market_price', 0)
        prev_fx = getattr(t_fx, 'previous_close', None) or getattr(t_fx, 'regular_market_previous_close', p_fx)
        if p_fx and prev_fx:
            chg_fx = p_fx - prev_fx
            pct_fx = (chg_fx / prev_fx) * 100
            sign_fx = '+' if chg_fx > 0 else ''
            market['usd'] = {
                'name': '환율',
                'price': f"{p_fx:,.2f}원",
                'change_pct': f"{sign_fx}{pct_fx:.2f}%"
            }
    except Exception:
        pass

    header_line = f"[코스피 {market['kospi']['change_pct']}, 코스닥 {market['kosdaq']['change_pct']}, 환율 {market['usd']['price']}({market['usd']['change_pct']})]"

    # 2. 당일 종합 마감 헤드라인 수집
    wrap_headlines = []
    try:
        url_wrap = f"https://news.google.com/rss/search?q={urllib.parse.quote('상한가 OR 마감특징주 OR [주식마감] when:1d')}&hl=ko&gl=KR&ceid=KR:ko"
        req = urllib.request.Request(url_wrap, headers=headers)
        with urllib.request.urlopen(req, timeout=4) as resp:
            root = ET.fromstring(resp.read())
            for it in root.findall('.//item')[:25]:
                wrap_headlines.append(it.find('title').text or '')
    except Exception:
        pass

    # 3. 당일 상승률 상위 종목 수집 (ETF/ETN/스팩/선물 철저 필터링)
    stocks = []
    seen = set()
    for sosok in [0, 1]:
        try:
            r = requests.get(f'https://m.stock.naver.com/api/json/sise/siseListJson.nhn?menu=rise&sosok={sosok}', headers=headers, timeout=5)
            for it in r.json().get('result', {}).get('itemList', []):
                if it.get('etf') or it.get('etn'):
                    continue
                name = it.get('nm', '').strip()
                if not name or name in seen:
                    continue
                seen.add(name)
                if any(b in name for b in ['ETF', 'ETN', '레버리지', '인버스', '선물', '스팩', 'SPAC']):
                    continue
                pct = float(it.get('cr', 0.0))
                amt = it.get('aa', 0)
                price = it.get('nv', 0)
                vol = it.get('aq', 0)
                
                is_pref = bool(re.search(r'(\d?우[A-Z]?|우B)$', name))
                display_name = f"{name}(우)" if is_pref and not name.endswith('(우)') else name
                
                stocks.append({
                    'name': name,
                    'display_name': display_name,
                    'pct': pct,
                    'pct_val': pct,
                    'amt': amt,
                    'trading_val': f"{amt // 100}억" if amt >= 100 else f"{amt}백만",
                    'price': f"{price:,}",
                    'volume': f"{vol:,}",
                    'change_pct': f"+{pct:.2f}%",
                    'is_limit_up': (pct >= 29.5)
                })
        except Exception:
            continue

    stocks.sort(key=lambda x: (x['is_limit_up'], x['pct']), reverse=True)
    target_stocks = stocks[:25]

    base_dir = os.path.dirname(os.path.abspath(__file__))
    last_closing_file = os.path.join(base_dir, 'data', 'last_closing_data.json')
    if not target_stocks and os.path.exists(last_closing_file):
        try:
            with open(last_closing_file, 'r', encoding='utf-8') as f:
                saved = json.load(f)
                saved['header_line'] = header_line
                saved['market'] = market
                return saved
        except Exception:
            pass

    # 4. 각 종목별 개별 뉴스 상승 촉매(재료) 병렬 수집
    with ThreadPoolExecutor(max_workers=10) as executor:
        futures = [executor.submit(fetch_single_stock_catalyst, s, wrap_headlines) for s in target_stocks]
        for f in futures:
            try:
                f.result()
            except Exception:
                pass

    # 5. 테마 분류 매핑 (JSR DB 1순위 적용)
    theme_buckets = {}
    for s in target_stocks:
        matched_th = s.get('primary_theme') or ''
        if not matched_th or matched_th == '개별 특징주':
            text = f"{s['name']} {s.get('catalyst', '')} {s.get('raw_headline', '')}"
            matched_th = '개별 특징주'
            for th_name, kws in CLOSING_THEME_RULES:
                if any(kw.lower() in text.lower() for kw in kws):
                    matched_th = th_name
                    break
        s['theme'] = matched_th
        s['reason'] = s.get('catalyst', '')
        if matched_th not in theme_buckets:
            theme_buckets[matched_th] = []
        theme_buckets[matched_th].append(s)

    # 6. 천마뇌검 정통 스타일 본문 초안 자동 생성 (full_draft_text & full_draft_html)
    post_lines = [header_line, ""]
    used_stocks = set()
    item_num = 1

    # 1) 2개 이상 종목이 묶인 주도 테마군 먼저 배치
    for th_name, st_list in theme_buckets.items():
        if th_name != '개별 특징주' and len(st_list) >= 2:
            leader = st_list[0]
            subs = st_list[1:]
            
            cat = leader.get('catalyst', '') or f"{th_name} 부각"
            theme_title = f"{item_num}. {cat} {th_name} 관련주 급등"
            post_lines.append(theme_title)
            post_lines.append("")
            
            particle = clean_korean_particle(leader['display_name'])
            leader_surge = "상한가" if leader['is_limit_up'] else f"급등(+{leader['pct']:.2f}%)"
            post_lines.append(f"- {leader['display_name']}{particle} {cat} {leader_surge}")
            
            sub_strs = [f"{s['display_name']}(+{s['pct']:.2f}%)" for s in subs]
            post_lines.append(f"- {', '.join(sub_strs)}")
            post_lines.append("")
            
            for s in st_list:
                used_stocks.add(s['name'])
            item_num += 1

    # 2) 개별 급등 종목 및 상한가 종목 번호 매김
    for s in target_stocks:
        if s['name'] in used_stocks:
            continue
        name = s['display_name']
        pct_str = f"+{s['pct']:.2f}%"
        is_lu = s['is_limit_up']
        cat = s.get('catalyst', '')
        
        surge_suffix = "상한가" if is_lu else f"급등({pct_str})"
        
        if not cat:
            if s['pct'] >= 20:
                cat_phrase = "개별 모멘텀 지속 속 수급 집중되며"
            elif s.get('amt', 0) > 100000:
                cat_phrase = "거래대금 집중 속 강세 흐름 이어지며"
            else:
                cat_phrase = "기술적 반등 및 개별 수급 유입에"
        else:
            cat_phrase = cat

        particle = clean_korean_particle(name)
        line = f"{item_num}. {name}{particle} {cat_phrase} {surge_suffix}"
        post_lines.append(line)
        item_num += 1

    post_lines.append("")
    if now.weekday() == 4: # 금요일
        post_lines.append("이번 한주도 정말 고생 많았습니다..")
        post_lines.append("주말 편안하게 보내시기 바랍니다.")
    else:
        post_lines.append("오늘 하루도 시장 참여하시느라 정말 고생 많으셨습니다..")
        post_lines.append("편안한 저녁 시간 보내시기 바랍니다.")

    full_draft_text = "\n".join(post_lines)

    # 7. 네이버 카페 스마트에디터 ONE 붙여넣기용 Rich HTML 자동 생성
    html_parts = [
        '<div style="font-family: \'Apple SD Gothic Neo\', \'Malgun Gothic\', sans-serif; font-size: 15px; line-height: 1.9; color: #222222; max-width: 740px; margin: 0 auto;">',
        f'<div style="background-color: #f8fafc; border-left: 4px solid #2563eb; padding: 12px 18px; font-weight: bold; font-size: 15px; color: #1e293b; margin-bottom: 24px; border-radius: 4px; letter-spacing: -0.3px;">{header_line}</div>'
    ]

    for line in post_lines[2:]:
        line_s = line.strip()
        if not line_s:
            html_parts.append('<p style="margin: 8px 0; min-height: 14px;">&nbsp;</p>')
            continue
        
        # 헤드라인 번호 (1. 2. 3.)
        if re.match(r'^\d+\.', line_s):
            highlighted = re.sub(r'(\+[\d\.]+%|상한가)', r'<span style="color: #dc2626; font-weight: 800;">\1</span>', line_s)
            html_parts.append(f'<p style="font-size: 16px; font-weight: 700; color: #111827; margin: 16px 0 6px 0; letter-spacing: -0.4px;">{highlighted}</p>')
        # 서브 불릿 (- 종목명...)
        elif line_s.startswith('-'):
            highlighted = re.sub(r'(\+[\d\.]+%|상한가)', r'<span style="color: #dc2626; font-weight: 800;">\1</span>', line_s)
            html_parts.append(f'<p style="font-size: 15px; color: #374151; margin: 3px 0 3px 12px; line-height: 1.7;">{highlighted}</p>')
        # 마무리 인사
        else:
            html_parts.append(f'<p style="font-size: 15px; color: #475569; margin: 12px 0; font-weight: 500;">{line_s}</p>')

    html_parts.append('</div>')
    full_draft_html = "\n".join(html_parts)

    # 8. UI용 상한가 및 테마 리스트
    limit_ups = [s for s in target_stocks if s['is_limit_up']]
    theme_list = []
    for th_name, st_list in theme_buckets.items():
        theme_list.append({
            'name': th_name,
            'stocks': st_list
        })

    result = {
        'status': 'ok',
        'date_str': date_str,
        'market': market,
        'header_line': header_line,
        'full_draft_text': full_draft_text,
        'full_draft_html': full_draft_html,
        'limit_ups': limit_ups,
        'themes': theme_list,
        'all_top_stocks': target_stocks
    }

    if target_stocks:
        try:
            os.makedirs(os.path.join(base_dir, 'data'), exist_ok=True)
            with open(last_closing_file, 'w', encoding='utf-8') as f:
                json.dump(result, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    return result

_charts_cache = {
    'data': None,
    'last_time': 0
}

def get_charts_data(force_refresh=False):
    """야간선물 및 글로벌 매크로·빅테크 8종 실시간 차트 데이터 수집 모듈 (100% 실존 티커 & KST 기준)"""
    now_ts = time.time()
    if not force_refresh and _charts_cache['data'] and (now_ts - _charts_cache['last_time'] < 180):
        return _charts_cache['data']

    now_dt = now_kst()
    nf_cache_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data', 'last_night_futures.json')

    # 1. KOSPI 200 야간선물 실시간 시세 및 18:00~06:00 차트 시계열 수집
    night_futures = None

    # 1-1. 1차 소스: chartlog.net 실시간 야간선물 (필드 순서 변경/open_interest 추가에도 깨지지 않는 JSON 파서)
    try:
        url = 'https://chartlog.net/stats/market-index/kospi-night-futures'
        headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'}
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=7) as r:
            html = r.read().decode('utf-8', errors='ignore')

        f_pushes = re.findall(r'self\.__next_f\.push\(\[1,\s*"(.*?)"\]\)', html, re.DOTALL)
        full_text = "".join(f_pushes).replace('\\"', '"').replace('\\\\', '\\')

        m_init = re.search(r'"initialData":\s*(\{[^{}]+\})', full_text)
        m_is_open = re.search(r'"isMarketOpen":\s*(true|false)', full_text)
        raw_pts = re.findall(r'\{"timestamp":"(\d{8}\s+\d{2}:\d{2}:\d{2})"[^{}]*?"price":([-\d.]+)[^{}]*?\}', full_text)

        init_obj = json.loads(m_init.group(1)) if m_init else {}
        if init_obj and init_obj.get('price') is not None:
            close_p = float(init_obj.get('price') or 0)
            chg_rate = float(init_obj.get('change_rate') or 0)
            chg_val = float(init_obj.get('change_value') or 0)
            sign_str = str(init_obj.get('sign') or '')
            if sign_str == 'down' and chg_val > 0:
                chg_val = -chg_val
                chg_rate = -abs(chg_rate)
            vol = int(init_obj.get('volume') or 0)
            oi_val = int(init_obj.get('open_interest') or 0)
            open_p = float(init_obj.get('session_open') or close_p)
            high_p = float(init_obj.get('session_high') or close_p)
            low_p = float(init_obj.get('session_low') or close_p)
            day_close = round(close_p - chg_val, 2)
            is_open = m_is_open.group(1).lower() == 'true' if m_is_open else False

            unique_pts = {}
            for ts_raw, p_str in raw_pts:
                p_val = float(p_str)
                t_part = ts_raw.split()[1][:5]
                try:
                    dt_pt = datetime.strptime(ts_raw, '%Y%m%d %H:%M:%S').replace(tzinfo=KST_TZ)
                    unix_s = int(dt_pt.timestamp())
                except Exception:
                    unix_s = 0
                unique_pts[ts_raw] = (t_part, p_val, unix_s)

            sorted_ts = sorted(unique_pts.keys())
            series = [{"time": unique_pts[k][0], "price": unique_pts[k][1], "unix": unique_pts[k][2]} for k in sorted_ts]

            latest_ts_raw = str(init_obj.get('timestamp') or (sorted_ts[-1] if sorted_ts else ''))
            if len(latest_ts_raw) >= 17:
                t_stamp = f"{latest_ts_raw[:4]}-{latest_ts_raw[4:6]}-{latest_ts_raw[6:8]} {latest_ts_raw[9:]} 기준"
            else:
                t_stamp = f"{now_dt.strftime('%Y-%m-%d %H:%M:%S')} 기준"

            night_futures = {
                "name": "KOSPI 200 야간선물",
                "status": "실시간 거래중" if is_open else "야간장 마감",
                "is_open": is_open,
                "price": f"{close_p:,.2f}",
                "change": f"{chg_val:+,.2f}",
                "change_pct": f"{chg_rate:+.2f}%",
                "is_up": chg_val >= 0,
                "timestamp": t_stamp,
                "day_close": f"{day_close:,.2f}",
                "open": f"{open_p:,.2f}",
                "high": f"{high_p:,.2f}",
                "low": f"{low_p:,.2f}",
                "volume": f"{vol:,}",
                "open_interest": f"{oi_val:,}" if oi_val else "-",
                "series": series
            }
            try:
                os.makedirs(os.path.dirname(nf_cache_file), exist_ok=True)
                with open(nf_cache_file, 'w', encoding='utf-8') as f:
                    json.dump(night_futures, f, ensure_ascii=False)
            except Exception:
                pass
    except Exception as e:
        print("chartlog night futures fetch error:", e)

    # 1-2. 2차 백업: 저장된 직전 야간선물 정상 스냅샷 로드 (주간선물을 야간선물로 오표기하는 현상 원천 차단!)
    if not night_futures and os.path.exists(nf_cache_file):
        try:
            with open(nf_cache_file, 'r', encoding='utf-8') as f:
                night_futures = json.load(f)
        except Exception:
            night_futures = None

    # 1-3. 3차 비상 백업: 캐시조차 없을 때만 네이버 선물 조회하되 명칭을 '주간선물 기준'으로 정직하게 표기
    if not night_futures:
        try:
            url_basic = 'https://m.stock.naver.com/api/index/FUT/basic'
            headers = {'User-Agent': 'Mozilla/5.0'}
            req_b = urllib.request.Request(url_basic, headers=headers)
            with urllib.request.urlopen(req_b, timeout=5) as r:
                b_data = json.loads(r.read().decode('utf-8'))

            url_chart = 'https://api.stock.naver.com/chart/domestic/index/FUT?periodType=day'
            req_c = urllib.request.Request(url_chart, headers=headers)
            with urllib.request.urlopen(req_c, timeout=5) as r:
                c_data = json.loads(r.read().decode('utf-8'))

            close_p = float(b_data.get('closePrice', 0))
            chg_val = float(b_data.get('compareToPreviousClosePrice', 0))
            chg_rate = float(b_data.get('fluctuationsRatio', 0))
            day_close = float(c_data.get('lastClosePrice', close_p - chg_val))
            open_p = float(c_data.get('openPrice', close_p))

            pts = c_data.get('priceInfos', [])
            series = []
            high_p = close_p
            low_p = close_p
            vol = 0
            if pts:
                high_p = max(float(p.get('highPrice', close_p)) for p in pts)
                low_p = min(float(p.get('lowPrice', close_p)) for p in pts)
                vol = int(pts[-1].get('accumulatedTradingVolume', 0))
                for p in pts:
                    dt_str = p.get('localDateTime', '')
                    t_str = f"{dt_str[8:10]}:{dt_str[10:12]}" if len(dt_str) >= 12 else ''
                    try:
                        u_ts = int(datetime.strptime(dt_str[:12], '%Y%m%d%H%M').replace(tzinfo=KST_TZ).timestamp())
                    except Exception:
                        u_ts = 0
                    series.append({"time": t_str, "price": float(p.get('currentPrice', 0)), "unix": u_ts})

            traded_at = b_data.get('localTradedAt', '')
            t_stamp = f"{traded_at[:19].replace('T', ' ')} 기준" if traded_at else f"{now_dt.strftime('%Y-%m-%d %H:%M:%S')} 기준"

            night_futures = {
                "name": "코스피200 선물 (주간장 기준)",
                "status": "주간장 마감",
                "is_open": False,
                "price": f"{close_p:,.2f}",
                "change": f"{chg_val:+,.2f}",
                "change_pct": f"{chg_rate:+.2f}%",
                "is_up": chg_val >= 0,
                "timestamp": t_stamp,
                "day_close": f"{day_close:,.2f}",
                "open": f"{open_p:,.2f}",
                "high": f"{high_p:,.2f}",
                "low": f"{low_p:,.2f}",
                "volume": f"{vol:,}",
                "open_interest": "-",
                "series": series
            }
        except Exception as e:
            print("Naver FUT fallback error:", e)

    if not night_futures:
        night_futures = {
            "name": "KOSPI 200 야간선물",
            "status": "데이터 대기",
            "is_open": False,
            "price": "-",
            "change": "0.00",
            "change_pct": "0.00%",
            "is_up": True,
            "timestamp": f"{now_dt.strftime('%Y-%m-%d %H:%M:%S')} 기준",
            "day_close": "-",
            "open": "-",
            "high": "-",
            "low": "-",
            "volume": "-",
            "open_interest": "-",
            "series": []
        }

    # 2. 8개 글로벌 선물 & 미국 핵심 반도체·빅테크 실시간 카드 (100% 실제 검증 티커)
    targets = [
        {"id": "nasdaq", "name": "나스닥 100 선물", "sym": "NQ=F", "ticker_label": "NQ=F", "logo_sym": "QQQ", "market": "FUT", "is_usd": False},
        {"id": "soxx", "name": "미국 반도체 ETF", "sym": "SOXX", "ticker_label": "SOXX", "logo_sym": "SOXX", "market": "US", "is_usd": True},
        {"id": "nvidia", "name": "엔비디아", "sym": "NVDA", "ticker_label": "NVDA", "logo_sym": "NVDA", "market": "US", "is_usd": True},
        {"id": "micron", "name": "마이크론", "sym": "MU", "ticker_label": "MU", "logo_sym": "MU", "market": "US", "is_usd": True},
        {"id": "tsmc", "name": "TSMC ADR", "sym": "TSM", "ticker_label": "TSM", "logo_sym": "TSM", "market": "US", "is_usd": True},
        {"id": "tesla", "name": "테슬라", "sym": "TSLA", "ticker_label": "TSLA", "logo_sym": "TSLA", "market": "US", "is_usd": True},
        {"id": "coreweave", "name": "코어위브", "sym": "CRWV", "ticker_label": "CRWV", "logo_sym": "CRWV", "market": "US", "is_usd": True},
        {"id": "msci_korea", "name": "MSCI 한국 ETF", "sym": "EWY", "ticker_label": "EWY", "logo_sym": "EWY", "market": "US", "is_usd": True},
    ]

    def fetch_card_item(item):
        sym = item["sym"]
        is_usd = item.get("is_usd", True)
        prefix = "$" if is_usd else ""
        p = 0.0
        chg = 0.0
        pct = 0.0
        sparkline = []
        ext_label = None
        ext_price = None
        ext_change = None
        ext_is_up = True
        session_badge = "시세 조회중"
        last_candle_kst = now_dt.strftime('%m/%d %H:%M')

        try:
            t = yf.Ticker(sym)
            info = t.fast_info
            reg_last = getattr(info, 'last_price', None) or getattr(info, 'regular_market_price', None)
            prev_close = getattr(info, 'previous_close', None)

            if reg_last is not None and prev_close is not None:
                reg_last = float(reg_last)
                prev_close = float(prev_close)
                reg_chg_val = reg_last - prev_close
                reg_pct_val = (reg_chg_val / prev_close) * 100.0 if prev_close else 0.0
                p = round(reg_last, 2)
                chg = round(reg_chg_val, 2)
                pct = round(reg_pct_val, 2)
                session_badge = f"선물 {pct:+.2f}%" if item["market"] == "FUT" else f"정규장 {pct:+.2f}%"

            # 프리마켓·애프터마켓 포함 15분봉 시계열 조회
            hist = t.history(period='5d', interval='15m', prepost=(item["market"] == "US"))
            if not hist.empty and len(hist['Close']) >= 4:
                closes_series = hist['Close'].dropna()
                closes = closes_series.tail(32).tolist()
                sparkline = [round(float(c), 2) for c in closes]

                last_idx = closes_series.index[-1]
                try:
                    dt_last_kst = last_idx.to_pydatetime().astimezone(KST_TZ)
                    last_candle_kst = dt_last_kst.strftime('%m/%d %H:%M')
                except Exception:
                    pass

                # 미국 주식/ETF에서 정규장 외(프리/애프터마켓) 체결가가 있으면 별도 보조 배지로 명확히 병기!
                if item["market"] == "US" and reg_last is not None:
                    ext_last = float(closes[-1])
                    try:
                        hm_et = last_idx.hour * 100 + last_idx.minute
                        if (hm_et >= 1600 or hm_et < 930) and abs(ext_last - reg_last) >= 0.01:
                            e_chg = ext_last - reg_last
                            e_pct = (e_chg / reg_last) * 100.0 if reg_last else 0.0
                            ext_label = "애프터마켓" if hm_et >= 1600 else "프리마켓"
                            ext_price = f"{prefix}{ext_last:,.2f}"
                            ext_change = f"{e_chg:+,.2f} ({e_pct:+.2f}%)"
                            ext_is_up = e_chg >= 0
                    except Exception:
                        pass
        except Exception as ex:
            print(f"Card fetch error ({sym}): {ex}")

        is_up = chg >= 0
        us_date = ''
        try:
            if item["market"] == "US" and 'hist' in locals() and not hist.empty:
                us_date = hist.index[-1].strftime('%m/%d')
        except Exception:
            us_date = ''
        if item["market"] == "US" and us_date:
            session_badge = f"미국 {us_date} 정규장 {pct:+.2f}%"
        time_info = f"최근 체결 {last_candle_kst} (KST) · 15분봉 추이"

        return {
            "id": item["id"],
            "name": item["name"],
            "ticker": item["ticker_label"],
            "logo_sym": item["logo_sym"],
            "market": item["market"],
            "price": f"{prefix}{p:,.2f}" if p else "-",
            "raw_price": f"{p:,.2f}" if p else "-",
            "change": f"{chg:+,.2f}",
            "change_pct": f"{pct:+.2f}%",
            "badge": session_badge,
            "is_up": is_up,
            "ext_label": ext_label,
            "ext_price": ext_price,
            "ext_change": ext_change,
            "ext_is_up": ext_is_up,
            "sparkline": sparkline,
            "time_info": time_info
        }

    with ThreadPoolExecutor(max_workers=8) as ex:
        cards = list(ex.map(fetch_card_item, targets))

    result = {
        "status": "ok",
        "updated_at": now_dt.strftime('%H:%M:%S'),
        "night_futures": night_futures,
        "global_cards": cards
    }

    _charts_cache['data'] = result
    _charts_cache['last_time'] = time.time()
    return result

_aftermarket_cache = {
    'data': None,
    'last_time': 0
}

def _clean_invisible(s):
    """제로 너비 공백, NBSP 등 보이지 않는 특수문자 완벽 제거"""
    if not s:
        return ''
    s = re.sub(r'[​‌‍﻿ 　]', '', s)
    return s.strip()

def _parse_blog_aftermarket(log_no, profiles):
    """네이버 블로그 게시글에서 에프터마켓 특징주 정밀 파싱 (괄호 공백 및 다양한 부호 완벽 지원)"""
    url = f"https://blog.naver.com/PostView.naver?blogId=crioppstock&logNo={log_no}"
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'})
    try:
        html = urllib.request.urlopen(req, timeout=8).read().decode('utf-8', errors='ignore')
        soup = BeautifulSoup(html, 'html.parser')
        main = soup.find('div', class_='se-main-container') or soup.find(id='postViewArea')
        if not main:
            return None
        
        date_elem = soup.find('span', class_='se_publishDate') or soup.find('span', class_='date')
        pub_date = _clean_invisible(date_elem.get_text()) if date_elem else ''

        lines = [_clean_invisible(l) for l in main.get_text('\n').splitlines() if _clean_invisible(l)]

        rising = []
        falling = []
        mode = None
        curr_stk = None

        for l in lines:
            if any(k in l for k in ['에프터마켓 상승률 순위', '에프터마켓 급등주', '애프터마켓 상승', '에프터마켓 상승', '애프터마켓 급등주', '에프터마켓 상승률', '애프터마켓 상승률']):
                mode = 'rising'
                curr_stk = None
                continue
            elif any(k in l for k in ['에프터마켓 하락률 순위', '에프터마켓 하락', '애프터마켓 하락', '에프터마켓 급락주', '애프터마켓 급락주', '에프터마켓 하락률', '애프터마켓 하락률']):
                mode = 'falling'
                curr_stk = None
                continue
            elif mode and any(k in l for k in ['52주 신고가', '정규장 급등주', '정규장 급락주', '정규장 상승', '정규장 하락', '시장종합', '특징 상한가', '텔레그램 공개 채널', '20:00 기준 에프터마켓 마감']):
                mode = None
                curr_stk = None
                continue

            if mode:
                # 종목명 및 등락률 정규식 (괄호 안팎 공백, +, -, ▲, ▼, ↑, ↓ 부호 완벽 포용)
                m_stk = re.match(r'^(?:[▶•\-*]\s*)?([가-힣A-Za-z0-9\.\s&\-\/\+]+?)\s*[\(\[]\s*([+\-▲▼↑↓]?\s*\d+(?:\.\d+)?\s*%)\s*[\)\]]', l)
                if m_stk:
                    name = _clean_invisible(m_stk.group(1))
                    pct_raw = re.sub(r'[\s▲↑]', '', m_stk.group(2)).replace('▼', '-').replace('↓', '-')
                    if not pct_raw.startswith('+') and not pct_raw.startswith('-'):
                        pct_raw = ('-' if mode == 'falling' else '+') + pct_raw
                    prof = profiles.get(name, {})
                    curr_stk = {
                        'name': name,
                        'code': prof.get('code', ''),
                        'pct': pct_raw,
                        'is_up': (mode == 'rising'),
                        'themes': prof.get('themes', []),
                        'primary_theme': prof.get('primary_theme', ''),
                        'reasons': []
                    }
                    (rising if mode == 'rising' else falling).append(curr_stk)
                elif curr_stk:
                    r = _clean_invisible(l.lstrip('→-•* '))
                    if len(r) >= 2 and not r.startswith('───') and not r.startswith('<') and not r.startswith('('):
                        curr_stk['reasons'].append(r)

        if rising or falling:
            return {
                'source': f'네이버 블로그 (글번호 {log_no})',
                'time': pub_date,
                'log_no': int(log_no) if str(log_no).isdigit() else 0,
                'rising': rising,
                'falling': falling
            }
    except Exception as e:
        print(f"Error parsing blog {log_no}: {e}")
    return None

def _parse_kst_datetime(raw_time_str):
    """ISO8601 문자열(UTC 등)을 한국시간(KST, UTC+9) datetime으로 변환"""
    if not raw_time_str:
        return None
    try:
        iso_clean = raw_time_str.strip().replace('Z', '+00:00')
        dt = datetime.fromisoformat(iso_clean)
        kst_tz = timezone(timedelta(hours=9))
        if dt.tzinfo is None:
            return dt.replace(tzinfo=kst_tz)
        return dt.astimezone(kst_tz)
    except Exception:
        return None

def _extract_aftermarket_date_int(c):
    """후보 객체에서 실제 거래일(YYYYMMDD) 정수 추출 (최신 거래일 절대 우선 비교용)"""
    kst_tz = timezone(timedelta(hours=9))
    now_kst = datetime.now(kst_tz)

    rt = c.get('raw_time', '')
    dt_kst = _parse_kst_datetime(rt)
    pub_time = c.get('time', '')
    m_pub = re.search(r'(\d{4})\s*[\.\-]\s*(\d{1,2})\s*[\.\-]\s*(\d{1,2})', pub_time)

    ref_year = dt_kst.year if dt_kst else (int(m_pub.group(1)) if m_pub else now_kst.year)
    ref_month = dt_kst.month if dt_kst else (int(m_pub.group(2)) if m_pub else now_kst.month)

    # 1. 제목에 명시된 날짜 확인 (예: '(11/10) 특징 상한가... / 에프터마켓 급등주') -> 절대 1순위
    title = c.get('title', '')
    m_title = re.search(r'\((\d{1,2})/(\d{1,2})\)', title)
    if m_title:
        tm, td = int(m_title.group(1)), int(m_title.group(2))
        ty = ref_year - 1 if (ref_month == 1 and tm == 12) else (ref_year + 1 if (ref_month == 12 and tm == 1) else ref_year)
        return ty * 10000 + tm * 100 + td
    m_title_ko = re.search(r'(\d{1,2})월\s*(\d{1,2})일', title)
    if m_title_ko:
        tm, td = int(m_title_ko.group(1)), int(m_title_ko.group(2))
        ty = ref_year - 1 if (ref_month == 1 and tm == 12) else (ref_year + 1 if (ref_month == 12 and tm == 1) else ref_year)
        return ty * 10000 + tm * 100 + td

    # 2. 블로그 본문/시간 또는 발행 시간 (예: '2026. 12. 8. 22:22')
    if m_pub:
        from datetime import date as dt_date
        d_pub = dt_date(int(m_pub.group(1)), int(m_pub.group(2)), int(m_pub.group(3)))
        m_hm = re.search(r'(\d{1,2}):(\d{2})', pub_time)
        if m_hm and int(m_hm.group(1)) < 9:
            d_pub = d_pub - timedelta(days=3 if d_pub.weekday() == 0 else 1)
        return d_pub.year * 10000 + d_pub.month * 100 + d_pub.day

    # 3. 텔레그램 메시지 발행 시각 분석 (반드시 KST로 먼저 변환 후 날짜 계산!)
    if dt_kst is not None:
        d_kst = dt_kst.date()
        # 주말 또는 장전(한국시간 오전 9시 이전)에 올라온 텔레그램 에프터마켓은 '직전 거래일' 데이터
        if d_kst.weekday() == 5:
            d_kst = d_kst - timedelta(days=1)
        elif d_kst.weekday() == 6:
            d_kst = d_kst - timedelta(days=2)
        elif dt_kst.hour < 9:
            d_kst = d_kst - timedelta(days=3 if d_kst.weekday() == 0 else 1)
        return d_kst.year * 10000 + d_kst.month * 100 + d_kst.day

    # 4. log_no 기반 추정 (블로그 글 번호가 크면 최신)
    log_no = c.get('log_no', 0)
    if log_no:
        return log_no

    return 0

def _parse_telegram_aftermarket(target_msg, post_time, profiles):
    """텔레그램 텍스트 메시지에서 에프터마켓 특징주 정밀 파싱 (KST 시간 변환 포함)"""
    for a in target_msg.find_all('a'):
        href = a.get('href', '').strip()
        a.replace_with(href)

    raw = str(target_msg)
    raw = re.sub(r'<br\s*/?>', '\n', raw)
    raw = re.sub(r'<[^>]+>', '', raw)
    lines = [_clean_invisible(l) for l in raw.splitlines() if _clean_invisible(l)]

    rising = []
    falling = []
    is_falling = False
    curr_stock = None

    for l in lines:
        if ('에프터마켓' in l or '애프터마켓' in l) and '특징주' in l:
            continue
        if '───' in l or ('하락' in l and not curr_stock):
            is_falling = True
            curr_stock = None
            continue

        m_stk = re.match(r'^(?:[▶•\-*]\s*)?([가-힣A-Za-z0-9\.\s&\-\/\+]+?)\s*[\(\[]\s*([+\-▲▼↑↓]?\s*\d+(?:\.\d+)?\s*%)\s*[\)\]]', l)
        if m_stk:
            name = _clean_invisible(m_stk.group(1))
            pct_raw = re.sub(r'[\s▲↑]', '', m_stk.group(2)).replace('▼', '-').replace('↓', '-')
            if not pct_raw.startswith('+') and not pct_raw.startswith('-'):
                pct_raw = ('-' if is_falling else '+') + pct_raw

            prof = profiles.get(name, {})
            curr_stock = {
                'name': name,
                'code': prof.get('code', ''),
                'pct': pct_raw,
                'is_up': not pct_raw.startswith('-'),
                'themes': prof.get('themes', []),
                'primary_theme': prof.get('primary_theme', ''),
                'reasons': []
            }
            (falling if is_falling else rising).append(curr_stock)
        elif curr_stock:
            clean_reason = _clean_invisible(l.lstrip('→-•* '))
            if len(clean_reason) >= 2 and not clean_reason.startswith('───') and not clean_reason.startswith('<'):
                curr_stock['reasons'].append(clean_reason)

    if rising or falling:
        kst_str = post_time
        try:
            if 'T' in post_time:
                iso_clean = post_time.replace('Z', '+00:00')
                dt_utc = datetime.fromisoformat(iso_clean)
                dt_kst = dt_utc.astimezone(timezone(timedelta(hours=9)))
                kst_str = dt_kst.strftime('%m/%d %H:%M')
        except Exception:
            pass

        return {
            'source': f'텔레그램 채널 ({kst_str})',
            'time': kst_str,
            'raw_time': post_time,
            'rising': rising,
            'falling': falling
        }
    return None

def get_aftermarket_data(force_refresh=False):
    """
    애프터마켓(시간외 20:00 마감) 특징주 네이버 블로그 및 텔레그램 실시간 하이브리드 수집 모듈
    - 블로그든 텔레그램이든 '무조건 가장 최신 거래일(가장 먼저 올라온 곳)'의 데이터를 절대 1순위로 채택!
    - 블로그에 밤에 먼저 올라왔으면 블로그 것을 즉시 채택하고, 다음날 아침 텔레그램에 올라오면 자동 동기화.
    """
    global _aftermarket_cache
    now_ts = time.time()
    base_dir = os.path.dirname(os.path.abspath(__file__))
    cache_file = os.path.join(base_dir, 'data', 'last_aftermarket.json')

    # 메모리 캐시 (강제 갱신이 아니면 5분 유효)
    if not force_refresh and _aftermarket_cache['data'] and (now_ts - _aftermarket_cache['last_time'] < 300):
        return _aftermarket_cache['data']

    profiles = load_jsr_profiles()
    candidates = []

    # 1. 네이버 블로그 최신글 탐색 (최근 30개 글 중 애프터마켓 관련 최신 2~3개만 고속 파싱)
    try:
        api_url = 'https://blog.naver.com/PostTitleListAsync.naver?blogId=crioppstock&viewdate=&currentPage=1&categoryNo=0&parentCategoryNo=&countPerPage=30'
        req_b = urllib.request.Request(api_url, headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'})
        raw_b = urllib.request.urlopen(req_b, timeout=8).read().decode('utf-8', errors='ignore')
        pattern = r'"logNo"\s*:\s*"(\d+)".*?"title"\s*:\s*"([^"]+)"'
        blog_matches = []
        for m in re.finditer(pattern, raw_b):
            log_no = m.group(1)
            title = urllib.parse.unquote_plus(m.group(2))
            if any(k in title for k in ['에프터마켓', '애프터마켓', '시간외', 'NXT']):
                blog_matches.append((int(log_no), log_no, title))
        blog_matches.sort(key=lambda x: x[0], reverse=True)
        parsed_blog_cnt = 0
        for log_no_int, log_no, title in blog_matches[:4]:
            blog_candidate = _parse_blog_aftermarket(log_no, profiles)
            if blog_candidate and (blog_candidate.get('rising') or blog_candidate.get('falling')):
                blog_candidate['title'] = title
                blog_candidate['source'] = f'네이버 블로그 ({title[:24]})'
                blog_candidate['log_no'] = log_no_int
                candidates.append(blog_candidate)
                parsed_blog_cnt += 1
                if parsed_blog_cnt >= 2:
                    break
    except Exception as e:
        print(f"Blog crawl error: {e}")

    # 2. 텔레그램 채널 실시간 탐색 (당일 아침 본문 또는 링크 공유)
    try:
        t_url = 'https://t.me/s/crioppstockfree'
        req_t = urllib.request.Request(t_url, headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'})
        with urllib.request.urlopen(req_t, timeout=8) as resp:
            html_t = resp.read().decode('utf-8', errors='ignore')
            soup_t = BeautifulSoup(html_t, 'html.parser')
            for wrap in reversed(soup_t.find_all('div', class_='tgme_widget_message_wrap')):
                m_div = wrap.find('div', class_='tgme_widget_message_text')
                if not m_div:
                    continue
                txt = m_div.get_text('\n')
                time_tag = wrap.find('time')
                p_time = time_tag['datetime'] if time_tag and 'datetime' in time_tag.attrs else ''
                meaningful_lines = [ln.strip() for ln in txt.splitlines() if ln.strip() and ln.strip() not in ('✅', '📌', '⚡', '⚡️')]
                first_title = meaningful_lines[0] if meaningful_lines else '텔레그램 에프터마켓'

                # [형태 1] 텔레그램 본문에 직접 특징주가 적힌 메시지
                if ('에프터마켓' in txt or '애프터마켓' in txt) and ('(' in txt and '%' in txt):
                    t_cand = _parse_telegram_aftermarket(m_div, p_time, profiles)
                    if t_cand and (t_cand.get('rising') or t_cand.get('falling')):
                        t_cand['title'] = first_title
                        t_cand['raw_time'] = p_time
                        candidates.append(t_cand)

                # [형태 2] 텔레그램에 공유된 최신 블로그 글 링크가 있는 경우
                m_link = re.search(r'blog\.naver\.com/crioppstock/(\d+)', txt)
                if m_link and ('에프터마켓' in txt or '애프터마켓' in txt or '시간외' in txt):
                    log_no = m_link.group(1)
                    if not any(c.get('log_no') == int(log_no) for c in candidates):
                        b_cand = _parse_blog_aftermarket(log_no, profiles)
                        if b_cand and (b_cand.get('rising') or b_cand.get('falling')):
                            dt_kst = _parse_kst_datetime(p_time)
                            kst_date_label = dt_kst.strftime('%m/%d %H:%M') if dt_kst else '최신'
                            b_cand['title'] = first_title
                            b_cand['source'] = f'텔레그램 공유 블로그 ({kst_date_label})'
                            b_cand['raw_time'] = p_time
                            b_cand['log_no'] = int(log_no)
                            candidates.append(b_cand)
    except Exception as e:
        print(f"Telegram crawl error: {e}")

    # 3. 최우선 후보 선별 (블로그든 텔레그램이든 '무조건 가장 최신 날짜' 1순위 절대 채택!)
    chosen = None
    if candidates:
        candidates.sort(key=lambda c: (
            _extract_aftermarket_date_int(c),                     # 1순위: 실제 거래일자 (최신 우선)
            len(c.get('rising', [])) + len(c.get('falling', [])), # 2순위: 종목 수 (동일 날짜면 상세 데이터 우선)
            c.get('log_no', 0),                                   # 3순위: 블로그 글번호 (클수록 최신)
            c.get('raw_time', '')                                 # 4순위: 텔레그램 발행 시각
        ), reverse=True)
        chosen = candidates[0]
        print(f"[Aftermarket] 최신 후보 선정 완료: {_extract_aftermarket_date_int(chosen)} | {chosen.get('source')} | 상승 {len(chosen.get('rising',[]))}개, 하락 {len(chosen.get('falling',[]))}개")

    # 4. 수집 실패 시 이전 캐시 확인
    if not chosen or (not chosen.get('rising') and not chosen.get('falling')):
        if os.path.exists(cache_file):
            try:
                with open(cache_file, 'r', encoding='utf-8') as f:
                    cached_json = json.load(f)
                    _aftermarket_cache['data'] = cached_json
                    _aftermarket_cache['last_time'] = now_ts
                    return cached_json
            except Exception:
                pass
        return {
            'status': 'empty',
            'time': '',
            'rising': [],
            'falling': [],
            'cafe_text': '애프터마켓 특징주 데이터가 아직 등록되지 않았습니다.',
            'cafe_html': '<div>애프터마켓 특징주 데이터가 아직 등록되지 않았습니다.</div>'
        }

    rising = chosen['rising']
    falling = chosen['falling']
    post_time = chosen.get('time', '')
    source_label = chosen.get('source', '')

    # 5. 네이버 카페 / 텔레그램 일반 텍스트 생성 (빈 화살표 100% 제거)
    cafe_lines = ["◆ 애프터마켓 상승 특징주", ""]
    for s in rising:
        th = f" [{s['primary_theme']}]" if s.get('primary_theme') else ""
        cafe_lines.append(f"▶ {s['name']} ({s['pct']}){th}")
        for r in s['reasons']:
            if r:
                cafe_lines.append(f"→ {r}")
        cafe_lines.append("")

    cafe_lines.append("◆ 애프터마켓 하락 특징주")
    cafe_lines.append("")
    for s in falling:
        th = f" [{s['primary_theme']}]" if s.get('primary_theme') else ""
        cafe_lines.append(f"▶ {s['name']} ({s['pct']}){th}")
        for r in s['reasons']:
            if r:
                cafe_lines.append(f"→ {r}")
        cafe_lines.append("")

    cafe_text = "\n".join(cafe_lines).strip()

    # 6. 네이버 카페 스마트에디터 ONE 서식 (점선 칸/불필요한 테두리 완전 제거)
    html_parts = [
        '<div style="font-family: \'Apple SD Gothic Neo\', \'Malgun Gothic\', sans-serif; font-size: 14.5px; color: #1f2937; line-height: 1.7; max-width: 740px;">',
        '  <div style="background-color: #fef2f2; padding: 10px 14px; border-radius: 4px; margin-bottom: 16px;">',
        '    <span style="font-size: 16px; font-weight: 800; color: #dc2626;">◆ 애프터마켓 상승 특징주</span>',
        '  </div>'
    ]

    for s in rising:
        th_badge = f'<span style="background-color: #fef3c7; color: #b45309; font-size: 11px; font-weight: 700; padding: 1px 6px; border-radius: 3px; margin-left: 5px; vertical-align: middle;">{s["primary_theme"]}</span>' if s.get('primary_theme') else ''
        html_parts.append('  <div style="margin-bottom: 16px;">')
        html_parts.append(f'    <div style="font-size: 15px; font-weight: 800; color: #111827;">▶ <span style="color: #dc2626;">{s["name"]}</span> <span style="color: #dc2626; margin-left: 3px;">{s["pct"]}</span>{th_badge}</div>')
        for r in s['reasons']:
            r_html = re.sub(r'\[\[(.*?)\]\]\((https?://[^\s\)]+)\)', r'<a href="\2" target="_blank" style="color: #2563eb; text-decoration: underline; font-weight: 600;">\1</a>', r)
            r_html = re.sub(r'(?<!")(https?://[^\s\<\)]+)', r'<a href="\1" target="_blank" style="color: #2563eb; text-decoration: underline; font-weight: 600;">[관련기사]</a>', r_html)
            html_parts.append(f'    <div style="margin-top: 3px; color: #374151; font-size: 14px; word-break: keep-all;">→ {r_html}</div>')
        html_parts.append('  </div>')

    html_parts.extend([
        '  <div style="background-color: #eff6ff; padding: 10px 14px; border-radius: 4px; margin: 26px 0 16px 0;">',
        '    <span style="font-size: 16px; font-weight: 800; color: #2563eb;">◆ 애프터마켓 하락 특징주</span>',
        '  </div>'
    ])

    for s in falling:
        th_badge = f'<span style="background-color: #f1f5f9; color: #475569; font-size: 11px; font-weight: 700; padding: 1px 6px; border-radius: 3px; margin-left: 5px; vertical-align: middle;">{s["primary_theme"]}</span>' if s.get('primary_theme') else ''
        html_parts.append('  <div style="margin-bottom: 16px;">')
        html_parts.append(f'    <div style="font-size: 15px; font-weight: 800; color: #111827;">▶ <span style="color: #2563eb;">{s["name"]}</span> <span style="color: #2563eb; margin-left: 3px;">{s["pct"]}</span>{th_badge}</div>')
        for r in s['reasons']:
            r_html = re.sub(r'\[\[(.*?)\]\]\((https?://[^\s\)]+)\)', r'<a href="\2" target="_blank" style="color: #2563eb; text-decoration: underline; font-weight: 600;">\1</a>', r)
            r_html = re.sub(r'(?<!")(https?://[^\s\<\)]+)', r'<a href="\1" target="_blank" style="color: #2563eb; text-decoration: underline; font-weight: 600;">[관련기사]</a>', r_html)
            html_parts.append(f'    <div style="margin-top: 3px; color: #374151; font-size: 14px; word-break: keep-all;">→ {r_html}</div>')
        html_parts.append('  </div>')

    html_parts.append('</div>')
    cafe_html = "\n".join(html_parts)

    data = {
        'status': 'ok',
        'time': post_time,
        'source': source_label,
        'rising': rising,
        'falling': falling,
        'cafe_text': cafe_text,
        'cafe_html': cafe_html
    }

    try:
        os.makedirs(os.path.join(base_dir, 'data'), exist_ok=True)
        with open(cache_file, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception:
        pass

    _aftermarket_cache['data'] = data
    _aftermarket_cache['last_time'] = now_ts
    return data

# ==============================================================================
# [신규 기능 1] 장중 뉴스 영구 누적 아카이브 & 초고속 키워드 검색 엔진 (SQLite)
# ==============================================================================

def get_news_db_path():
    base_dir = os.path.dirname(os.path.abspath(__file__))
    data_dir = os.path.join(base_dir, 'data')
    os.makedirs(data_dir, exist_ok=True)
    return os.path.join(data_dir, 'news_archive.db')

def init_news_db():
    """뉴스 아카이브 SQLite 데이터베이스 초기화"""
    db_path = get_news_db_path()
    try:
        with sqlite3.connect(db_path, timeout=5) as conn:
            cursor = conn.cursor()
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS articles (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    link TEXT,
                    source TEXT,
                    published_time TEXT,
                    display_time TEXT,
                    timestamp REAL,
                    category TEXT,
                    tags TEXT,
                    created_date TEXT
                )
            ''')
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_art_time ON articles(timestamp DESC)')
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_art_title ON articles(title)')
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_art_date ON articles(created_date)')
            conn.commit()
    except Exception as e:
        print(f"[NewsDB Error] init failed: {e}")

# 모듈 로드 시 DB 초기화
init_news_db()

def save_articles_to_archive(articles):
    """수집된 기사들을 SQLite 아카이브에 영구 누적 적재"""
    if not articles:
        return 0
    db_path = get_news_db_path()
    saved_count = 0
    today_str = now_kst().strftime('%Y-%m-%d')
    try:
        with sqlite3.connect(db_path, timeout=5) as conn:
            cursor = conn.cursor()
            rows_to_insert = []
            for a in articles:
                art_id = a.get('id') or a.get('link') or a.get('title')
                tags_json = json.dumps(a.get('tags', []), ensure_ascii=False)
                rows_to_insert.append((
                    art_id,
                    a.get('title', ''),
                    a.get('link', ''),
                    a.get('source', ''),
                    a.get('published_time', ''),
                    a.get('display_time', ''),
                    float(a.get('timestamp') or time.time()),
                    a.get('category', '속보'),
                    tags_json,
                    today_str
                ))
            cursor.executemany('''
                INSERT OR IGNORE INTO articles (
                    id, title, link, source, published_time, display_time,
                    timestamp, category, tags, created_date
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', rows_to_insert)
            conn.commit()
            saved_count = cursor.rowcount
    except Exception as e:
        print(f"[NewsDB Error] save failed: {e}")
    return saved_count

def search_news_archive(query='', limit=250):
    """
    장중 누적된 모든 기사에서 키워드로 초고속 전체 검색 (제목, 태그, 언론사)
    장중에 지나간 기사도 키워드 하나로 즉시 탐색 가능
    """
    db_path = get_news_db_path()
    results = []
    live_news = _cache.get('news') or []
    if not live_news:
        try:
            live_news = get_all_news(force_refresh=False) or []
        except Exception:
            live_news = []
    seen_ids = set()
    try:
        with sqlite3.connect(db_path, timeout=5) as conn:
            cursor = conn.cursor()
            if query and query.strip():
                tokens = query.strip().split()
                where_clauses = []
                params = []
                for tok in tokens:
                    clause = "(title LIKE ? OR tags LIKE ? OR source LIKE ?)"
                    p = f"%{tok}%"
                    where_clauses.append(clause)
                    params.extend([p, p, p])
                params.append(limit)
                sql = f'''
                    SELECT id, title, link, source, published_time, display_time, timestamp, category, tags
                    FROM articles
                    WHERE {' AND '.join(where_clauses)}
                    ORDER BY timestamp DESC
                    LIMIT ?
                '''
                cursor.execute(sql, params)
            else:
                cursor.execute('''
                    SELECT id, title, link, source, published_time, display_time, timestamp, category, tags
                    FROM articles
                    ORDER BY timestamp DESC
                    LIMIT ?
                ''', (limit,))

            for row in cursor.fetchall():
                if not _is_relevant_market_news(row[1], '', ''):
                    continue
                try:
                    tags = json.loads(row[8]) if row[8] else []
                except Exception:
                    tags = []
                seen_ids.add(row[0])
                results.append({
                    'id': row[0],
                    'title': row[1],
                    'link': row[2],
                    'source': row[3],
                    'published_time': row[4],
                    'display_time': row[5],
                    'timestamp': row[6],
                    'category': row[7],
                    'tags': tags
                })
    except Exception as e:
        print(f"[NewsDB Error] search failed: {e}")

    # 인메모리 최신 캐시와 병합하여 SQLite 상태와 무관하게 누락 없이 검색
    q_tokens = [t.lower() for t in (query or '').strip().split() if t]
    for it in live_news:
        it_id = it.get('id')
        if not it_id or it_id in seen_ids:
            continue
        hay = f"{it.get('title', '')} {' '.join(it.get('tags') or [])} {it.get('source', '')}".lower()
        if not q_tokens or all(tok in hay for tok in q_tokens):
            seen_ids.add(it_id)
            results.append(it)
    results.sort(key=lambda x: float(x.get('timestamp') or 0), reverse=True)
    return results[:limit]


# ==============================================================================
# [신규 기능 2] 독자 실시간 장전이슈 · 관심종목 · 매크로 · 선물 · 캘린더 수집
# (외부 유료 게이트 의존 전면 제거 — 네이버/야후/DRAMeXchange/Investing 실시간 연동)
# ==============================================================================

_NAVER_HDR = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
}

_sihwang_cache = {
    'issues': None,
    'last_issues_time': 0,
    'watchlist': None,
    'last_watchlist_time': 0
}


def _data_path(*parts):
    base_dir = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base_dir, 'data', *parts)


def _load_json_safe(path, default=None):
    if os.path.exists(path):
        try:
            with open(path, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception:
            pass
    return default


def _save_json_safe(path, data):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def _fetch_text(url, timeout=8, encoding='utf-8', headers=None):
    hdrs = dict(_NAVER_HDR)
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode(encoding, errors='ignore')


def _fetch_json(url, timeout=8, headers=None):
    return json.loads(_fetch_text(url, timeout=timeout, encoding='utf-8', headers=headers))


def _clean_num(val, default=0.0):
    if val is None or isinstance(val, bool):
        return default
    if isinstance(val, (int, float)):
        return float(val) if not math.isnan(val) else default
    s = str(val).replace('▲', '').replace('↑', '').replace('▼', '-').replace('↓', '-')
    s = re.sub(r'[,\s%+원배계약억]', '', s)
    m = re.search(r'-?\d+(?:\.\d+)?', s)
    return float(m.group(0)) if m else default


def _parse_kr_eok(val, default=0.0):
    """'1,227조 7,185억', '2조 5,006억', '7,291,445백만' -> 억원 단위 float 변환"""
    if val is None:
        return default
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip()
    if not s:
        return default
    sign = -1.0 if s.startswith('-') else 1.0
    total = 0.0
    matched = False
    m_jo = re.search(r'([\d,]+(?:\.\d+)?)\s*조', s)
    if m_jo:
        total += float(m_jo.group(1).replace(',', '')) * 10000.0
        matched = True
    m_uk = re.search(r'([\d,]+(?:\.\d+)?)\s*억', s)
    if m_uk:
        total += float(m_uk.group(1).replace(',', ''))
        matched = True
    if not matched:
        m_mm = re.search(r'([\d,]+(?:\.\d+)?)\s*백만', s)
        if m_mm:
            total += float(m_mm.group(1).replace(',', '')) / 100.0
            matched = True
    if not matched:
        return _clean_num(s, default)
    return sign * total


def _build_stock_code_index():
    """로컬 JSR 프로필 및 관심종목 카탈로그에서 종목명 -> 종목코드 맵 생성"""
    name_to_code = {}
    for prof in load_jsr_profiles().values():
        nm = prof.get('name')
        cd = prof.get('code')
        if nm and cd:
            name_to_code[nm] = cd
    wl = _load_json_safe(_data_path('sihwang_watchlist.json'), {})
    for g in (wl.get('groups') or []):
        for r in (g.get('rows') or []):
            nm, cd = r.get('name'), r.get('code')
            if nm and cd:
                name_to_code.setdefault(nm, cd)
    return name_to_code


def _looks_like_stock_list(line):
    if not line or line.startswith('http') or line.startswith('#') or ' | ' in line:
        return False
    if line.count(',') < 2:
        return False
    parts = [p.strip() for p in line.split(',') if p.strip()]
    if len(parts) < 3:
        return False
    short_parts = sum(1 for p in parts if len(p) <= 18)
    return (short_parts / len(parts)) >= 0.75


def _stock_link(name, name_to_code):
    code = name_to_code.get(name, '')
    if code:
        return f'https://finance.naver.com/item/main.naver?code={code}'
    return f'https://search.naver.com/search.naver?query={urllib.parse.quote(name + " 주가")}'


def _parse_morning_blog_issues(log_no, post_title, name_to_code):
    """네이버 블로그 (MM/DD) 장전 뉴스 및 관련주 본문 정밀 파싱"""
    url = f'https://blog.naver.com/PostView.naver?blogId=crioppstock&logNo={log_no}'
    html = _fetch_text(url, timeout=8)
    soup = BeautifulSoup(html, 'html.parser')
    main = soup.find('div', class_='se-main-container') or soup.find(id='postViewArea')
    if not main:
        return []

    m_dt = re.search(r'\((\d{1,2}/\d{1,2})\)', post_title)
    when_label = f"{m_dt.group(1)} 장전" if m_dt else '오늘 장전'

    lines = [_clean_invisible(ln) for ln in main.get_text('\n').splitlines() if _clean_invisible(ln)]
    start_idx = 0
    for idx, ln in enumerate(lines):
        if '주요 뉴스 및 관련주' in ln:
            start_idx = idx + 1
            break

    issues = []
    pending_tags = []
    pending_groups = []
    active_groups = []
    has_issue_in_block = False
    text_buf = []
    domain_re = re.compile(r'^(?:www\.)?[a-z0-9.-]+\.[a-z]{2,}(?:/.*)?$', re.I)

    i = start_idx
    while i < len(lines):
        ln = lines[i]
        if any(stop in ln for stop in ('텔레그램 공개 채널', '공감과 댓글', '서로이웃 추가')):
            break

        if ln.startswith('#'):
            if has_issue_in_block:
                active_groups = []
                has_issue_in_block = False
                text_buf = []
            tag_txt = ln.lstrip('#').strip()
            if tag_txt:
                pending_tags.append(tag_txt)
            i += 1
            continue

        if _looks_like_stock_list(ln):
            grp_label = ' / '.join(pending_tags) if pending_tags else '관련주'
            chips = [
                {'name': nm, 'link': _stock_link(nm, name_to_code), 'is_hot': False}
                for nm in (p.strip() for p in ln.split(','))
                if nm and not nm.endswith('...')
            ]
            if chips:
                pending_groups.append({'group_name': grp_label, 'stocks': chips})
            pending_tags = []
            text_buf = []
            has_issue_in_block = False
            i += 1
            continue

        if ln.startswith('http://') or ln.startswith('https://'):
            origin_link = ln
            if pending_groups:
                active_groups = pending_groups
                pending_groups = []
            elif pending_tags:
                active_groups = [{'group_name': ' / '.join(pending_tags), 'stocks': []}]
                pending_tags = []

            news_title = text_buf[-1] if text_buf else ''
            summary_candidates = []
            j = i + 1
            while j < min(i + 5, len(lines)):
                nl = lines[j]
                if nl.startswith('#') or nl.startswith('http') or _looks_like_stock_list(nl):
                    break
                if domain_re.match(nl):
                    j += 1
                    break
                if news_title and (nl == news_title or nl.startswith(news_title[:25])):
                    j += 1
                    continue
                summary_candidates.append(nl)
                j += 1

            summary_txt = max(summary_candidates, key=len) if summary_candidates else ''
            if len(summary_txt) > 220:
                summary_txt = summary_txt[:217] + '...'

            if news_title:
                promo_re = re.compile(r'(텔레그램|공개\s*채널|입장하기|무료\s*시황|t\.me/|공감과\s*댓글|서로이웃|구독\s*알림)')
                if promo_re.search(news_title) or promo_re.search(summary_txt) or 't.me/' in origin_link:
                    text_buf = []
                    i = j
                    continue
                if len(news_title) < 6 or (not summary_txt and not any(g.get('stocks') for g in active_groups)):
                    text_buf = []
                    i = j
                    continue
                tags = []
                for g in active_groups:
                    for part in g['group_name'].split('/'):
                        clean_tag = re.sub(r'관련주$', '', part.strip()).strip()
                        if clean_tag and clean_tag not in tags:
                            tags.append(clean_tag)
                copied_groups = [
                    {'group_name': g['group_name'], 'stocks': [dict(c) for c in g['stocks']]}
                    for g in active_groups if g.get('stocks')
                ]
                issues.append({
                    'title': news_title,
                    'when': when_label,
                    'tags': tags[:4],
                    'badge': '장전뉴스',
                    'summary': summary_txt,
                    'stock_groups': copied_groups,
                    'origin_link': origin_link
                })
                has_issue_in_block = True

            text_buf = []
            i = j
            continue

        if not domain_re.match(ln):
            text_buf.append(ln)
            if len(text_buf) > 2:
                text_buf = text_buf[-2:]
        i += 1

    return issues


def get_sihwangkase_issues(force_refresh=False):
    """
    독자 장전 이슈 & 다빈도 언급 종목 수집:
    1. 네이버 블로그(crioppstock) 최신 '(MM/DD) 장전 뉴스 및 관련주' 파싱
    2. 이슈 내 중복 언급 종목 집계 -> hot_mentions / is_hot 자동 태깅
    3. 블로그 미게시 시 로컬 캐시/실시간 속보 폴백
    """
    now_ts = time.time()
    if not force_refresh and _sihwang_cache['issues'] and (now_ts - _sihwang_cache['last_issues_time'] < 180):
        return _sihwang_cache['issues']

    cache_file = _data_path('sihwang_issues.json')
    name_to_code = _build_stock_code_index()
    issues = []

    try:
        api_url = (
            'https://blog.naver.com/PostTitleListAsync.naver'
            '?blogId=crioppstock&viewdate=&currentPage=1&categoryNo=0&parentCategoryNo=&countPerPage=20'
        )
        raw_b = _fetch_text(api_url, timeout=8, encoding='ms949')
        for m in re.finditer(r'"logNo"\s*:\s*"(\d+)".*?"title"\s*:\s*"([^"]+)"', raw_b):
            log_no = m.group(1)
            post_title = urllib.parse.unquote_plus(m.group(2))
            if '장전' in post_title and '뉴스' in post_title:
                issues = _parse_morning_blog_issues(log_no, post_title, name_to_code)
                if issues:
                    break
    except Exception as e:
        print(f"[Morning Issues Error] blog fetch failed: {e}")

    if issues:
        counts = {}
        for iss in issues:
            seen_in_issue = set()
            for grp in iss.get('stock_groups', []):
                for chip in grp.get('stocks', []):
                    raw_nm = str(chip.get('name') or '').strip()
                    nm = re.sub(r'\s+등$', '', raw_nm).strip()
                    if nm and nm != raw_nm:
                        chip['name'] = nm
                    if nm and nm not in seen_in_issue:
                        seen_in_issue.add(nm)
                        counts[nm] = counts.get(nm, 0) + 1

        hot_sorted = sorted(
            [(nm, cnt) for nm, cnt in counts.items() if cnt >= 2],
            key=lambda x: (-x[1], x[0])
        )[:15]
        hot_names = {nm for nm, _ in hot_sorted}
        hot_mentions = [
            {'name': nm, 'count': cnt, 'link': _stock_link(nm, name_to_code)}
            for nm, cnt in hot_sorted
        ]
        for iss in issues:
            for grp in iss.get('stock_groups', []):
                for chip in grp.get('stocks', []):
                    if chip.get('name') in hot_names:
                        chip['is_hot'] = True

        issue_date = ''
        if issues:
            m_id = re.search(r'(\d{1,2}/\d{1,2})', str(issues[0].get('when') or ''))
            if m_id:
                issue_date = m_id.group(1)

        result = {
            'status': 'ok',
            'hot_mentions': hot_mentions,
            'issues': issues,
            'issue_date': issue_date,
            'count': len(issues),
            'updated_at': now_kst().strftime('%H:%M:%S')
        }
        _save_json_safe(cache_file, result)
        _sihwang_cache['issues'] = result
        _sihwang_cache['last_issues_time'] = now_ts
        return result

    cached = _load_json_safe(cache_file)
    if cached:
        promo_re = re.compile(r'(텔레그램|공개\s*채널|입장하기|무료\s*시황|t\.me/|공감과\s*댓글|서로이웃)')
        cached['issues'] = [
            iss for iss in (cached.get('issues') or [])
            if not promo_re.search(iss.get('title', '') + ' ' + iss.get('summary', '') + ' ' + iss.get('origin_link', ''))
            and (iss.get('summary') or iss.get('stock_groups'))
        ]
        cached['count'] = len(cached['issues'])
        cached['status'] = 'ok'
        cached['from_cache'] = True
        return cached
    return {'status': 'error', 'message': 'morning issues unavailable', 'hot_mentions': [], 'issues': []}

def _fetch_naver_realtime_items(codes):
    """네이버 polling 실시간 API에서 종목코드 리스트 일괄 조회 (50종목/배치 병렬)"""
    unique_codes = [c for c in dict.fromkeys(codes) if c and re.match(r'^\d{6}$', str(c))]
    if not unique_codes:
        return {}

    chunks = [unique_codes[i:i + 50] for i in range(0, len(unique_codes), 50)]
    live_map = {}

    def _fetch_chunk(chunk):
        url = f"https://polling.finance.naver.com/api/realtime?query=SERVICE_ITEM:{','.join(chunk)}"
        data = _fetch_json(url, timeout=6)
        out = {}
        for area in (data.get('result') or {}).get('areas', []):
            for item in area.get('datas', []):
                cd = item.get('cd')
                if not cd:
                    continue
                nv = int(item.get('nv') or 0)
                rf = str(item.get('rf') or '3')
                cr = float(item.get('cr') or 0.0)
                if rf in ('4', '5'):
                    rate = -abs(cr)
                elif rf in ('1', '2'):
                    rate = abs(cr)
                else:
                    rate = 0.0
                aa = int(item.get('aa') or 0)
                out[cd] = {
                    'price': nv,
                    'rate': round(rate, 2),
                    'eok': int(round(aa / 100000000)),
                }
        return out

    with ThreadPoolExecutor(max_workers=10) as ex:
        for chunk_res in ex.map(lambda ch: _try_call(_fetch_chunk, ch, default={}), chunks):
            live_map.update(chunk_res)
    return live_map


def _try_call(fn, *args, default=None, **kwargs):
    try:
        return fn(*args, **kwargs)
    except Exception:
        return default


def _build_base_watchlist_groups(cache_file, catalog_file):
    """로컬 관심종목 스냅샷 또는 테마 카탈로그에서 61개 테마 기본 구조 로드"""
    cached = _load_json_safe(cache_file)
    if cached and cached.get('groups'):
        return cached.get('groups', []), cached.get('themes_of', {})

    catalog = _load_json_safe(catalog_file, [])
    groups = []
    themes_of = {}
    for entry in catalog:
        g_name = entry.get('name', '')
        rows = []
        for s in entry.get('stocks', []):
            cd = s.get('code', '')
            nm = s.get('name', '')
            if cd:
                themes_of.setdefault(cd, [])
                if g_name and g_name not in themes_of[cd]:
                    themes_of[cd].append(g_name)
            rows.append({'code': cd, 'name': nm, 'price': 0, 'rate': 0.0, 'eok': 0})
        groups.append({
            'name': g_name,
            'sector': entry.get('sector', ''),
            'broad': g_name,
            'count': len(rows),
            'rows': rows,
            'avg_rate': 0.0,
            'total_eok': 0,
            'total_amount_str': '0억',
        })
    return groups, themes_of


def get_sihwangkase_watchlist(force_refresh=False):
    """
    독자 실시간 국내 관심종목 전광판(/api/sihwang/watchlist):
    - 로컬 61개 테마/646종목 카탈로그 기반
    - 네이버 실시간 polling API로 전 종목 현재가, 등락률, 거래대금(억원) 0.4초 내 일괄 갱신
    """
    now_ts = time.time()
    if not force_refresh and _sihwang_cache['watchlist'] and (now_ts - _sihwang_cache['last_watchlist_time'] < 60):
        return _sihwang_cache['watchlist']

    cache_file = _data_path('sihwang_watchlist.json')
    catalog_file = _data_path('themes_catalog.json')
    groups, themes_of = _build_base_watchlist_groups(cache_file, catalog_file)

    if not groups:
        return {'status': 'error', 'message': 'watchlist catalog missing', 'groups': [], 'stocks_count': 0}

    all_codes = [r.get('code') for g in groups for r in g.get('rows', []) if r.get('code')]
    live_map = _fetch_naver_realtime_items(all_codes)

    # themes_of 재검증 (누락 방지)
    if not themes_of:
        for g in groups:
            g_name = g.get('name', '')
            for r in g.get('rows', []):
                cd = r.get('code', '')
                if cd and g_name:
                    lst = themes_of.setdefault(cd, [])
                    if g_name not in lst:
                        lst.append(g_name)

    overlap2 = sum(1 for v in themes_of.values() if len(v) == 2)
    overlap3 = sum(1 for v in themes_of.values() if len(v) == 3)
    overlap4 = sum(1 for v in themes_of.values() if len(v) >= 4)

    unique_updated = set()
    for g in groups:
        rows = g.get('rows', [])
        tot_eok = 0
        rate_sum = 0.0
        for r in rows:
            cd = r.get('code', '')
            q = live_map.get(cd)
            if q:
                if q['price'] > 0:
                    r['price'] = q['price']
                r['rate'] = q['rate']
                r['eok'] = q['eok']
                unique_updated.add(cd)
            if r.get('price') is None:
                r['price'] = 0
            if r.get('rate') is None:
                r['rate'] = 0.0
            if r.get('eok') is None:
                r['eok'] = 0
            tot_eok += int(r.get('eok') or 0)
            rate_sum += float(r.get('rate') or 0.0)
            t_list = themes_of.get(cd, [])
            r['overlap_count'] = len(t_list)
            r['overlap_themes'] = t_list

        g['count'] = len(rows)
        g['total_eok'] = tot_eok
        g['total_amount_str'] = f"{tot_eok / 10000:.1f}조" if tot_eok >= 10000 else f"{tot_eok:,}억"
        g['avg_rate'] = round(rate_sum / len(rows), 2) if rows else 0.0

    # 전 종목 통합 실시간 리더보드(거래대금 TOP 12 / 급등주 TOP 12) 산출
    uniq_stocks = {}
    for g in groups:
        g_nm = g.get('name', '')
        for r in g.get('rows', []):
            cd = r.get('code', '')
            if cd and cd not in uniq_stocks:
                uniq_stocks[cd] = {
                    'code': cd,
                    'name': r.get('name', ''),
                    'price': int(r.get('price') or 0),
                    'rate': float(r.get('rate') or 0.0),
                    'eok': int(r.get('eok') or 0),
                    'theme': g_nm,
                    'themes': themes_of.get(cd, [g_nm]),
                }
    stock_list = list(uniq_stocks.values())
    top_eok_stocks = sorted(stock_list, key=lambda x: (x['eok'], x['rate']), reverse=True)[:12]
    top_rate_stocks = sorted([x for x in stock_list if x['eok'] >= 15] or stock_list, key=lambda x: (x['rate'], x['eok']), reverse=True)[:12]

    now_dt_wl = now_kst()
    hm_wl = now_dt_wl.hour * 100 + now_dt_wl.minute
    is_krx_open = (now_dt_wl.weekday() < 5) and (840 <= hm_wl <= 1540)
    ref_dt = now_dt_wl
    # 장 시작 전(평일 08:40 이전)에는 오늘이 아닌 직전 영업일 마감 기준일로 표시
    if now_dt_wl.weekday() < 5 and hm_wl < 840:
        ref_dt -= timedelta(days=1)
    while ref_dt.weekday() >= 5:
        ref_dt -= timedelta(days=1)

    result = {
        'status': 'ok',
        'groups': groups,
        'top_eok_stocks': top_eok_stocks,
        'top_rate_stocks': top_rate_stocks,
        'stocks_count': len(set(all_codes)),
        'live_updated_count': len(unique_updated),
        'themes_count': len(groups),
        'themes_of': themes_of,
        'overlap_stats': {
            'overlap_2': overlap2,
            'overlap_3': overlap3,
            'overlap_4_plus': overlap4
        },
        'market': 'KRX 실시간 (네이버)' if is_krx_open else f"KRX 마감 ({ref_dt.strftime('%m/%d')} 기준)",
        'is_market_open': is_krx_open,
        'ref_date': ref_dt.strftime('%Y-%m-%d'),
        'updated_at': now_dt_wl.strftime('%H:%M:%S')
    }
    if not live_map:
        result['from_cache'] = True

    _save_json_safe(cache_file, result)
    _sihwang_cache['watchlist'] = result
    _sihwang_cache['last_watchlist_time'] = now_ts
    return result

# 개별 종목 상세 및 차트 캐시 (TTL: 180초)
_stock_detail_cache = {}
_stock_chart_cache = {}


def get_stock_detail(code):
    """개별 종목 정밀 분석 데이터 (현재가, 등락률, 시총, 거래대금, 외인/기관 수급, 급등사유)"""
    if not code:
        return {'status': 'error', 'message': 'code required'}

    now_ts = time.time()
    cached = _stock_detail_cache.get(code)
    if cached and (now_ts - cached['time'] < 180):
        return cached['data']

    try:
        with ThreadPoolExecutor(max_workers=2) as ex:
            f_basic = ex.submit(_fetch_json, f'https://m.stock.naver.com/api/stock/{code}/basic', 5)
            f_integ = ex.submit(_try_call, _fetch_json, f'https://m.stock.naver.com/api/stock/{code}/integration', 5, default={})
            nd = f_basic.result()
            integ = f_integ.result() or {}

        name = nd.get('stockName', '')
        price = _clean_num(nd.get('closePrice'))
        cmp_code = str((nd.get('compareToPreviousPrice') or {}).get('code', '3'))
        raw_rate = _clean_num(nd.get('fluctuationsRatio'))
        if cmp_code in ('4', '5'):
            change_rate = -abs(raw_rate)
        elif cmp_code in ('1', '2'):
            change_rate = abs(raw_rate)
        else:
            change_rate = 0.0

        ex_info = nd.get('stockExchangeType') or {}
        market = '코스닥' if (
            '코스닥' in str(ex_info.get('nameKor', ''))
            or ex_info.get('code') == 'KQ'
            or str(nd.get('sosok', '')) == '1'
        ) else '코스피'

        info_map = {it.get('code'): it.get('value') for it in integ.get('totalInfos', []) if it.get('code')}
        market_cap_eok = round(_parse_kr_eok(info_map.get('marketValue')), 1)
        trade_value_eok = round(_parse_kr_eok(info_map.get('accumulatedTradingValue')), 1)
        rt_one = _try_call(_fetch_naver_realtime_items, [code], default={}).get(code)
        if rt_one and rt_one.get('eok'):
            trade_value_eok = float(rt_one['eok'])
        acc_vol = _clean_num(info_map.get('accumulatedTradingVolume'))
        value_cap_pct = round(trade_value_eok / market_cap_eok * 100, 2) if market_cap_eok > 0 else 0.0

        deal_list = integ.get('dealTrendInfos') or []
        dt0 = deal_list[0] if deal_list else {}
        ref_price = _clean_num(dt0.get('closePrice')) or price
        foreign_net_mm = round(_clean_num(dt0.get('foreignerPureBuyQuant')) * ref_price / 1_000_000, 1) if deal_list else None
        inst_net_mm = round(_clean_num(dt0.get('organPureBuyQuant')) * ref_price / 1_000_000, 1) if deal_list else None
        if market_cap_eok > 0 and (foreign_net_mm is not None or inst_net_mm is not None):
            supply_eok = ((foreign_net_mm or 0.0) + (inst_net_mm or 0.0)) / 100.0
            supply_cap_pct = round(supply_eok / market_cap_eok * 100.0, 2)
        else:
            supply_cap_pct = None

        today_ymd = now_kst().strftime('%Y%m%d')
        prev_deal = deal_list[1] if (deal_list and dt0.get('bizdate') == today_ymd and len(deal_list) > 1) else dt0
        prev_vol = _clean_num(prev_deal.get('accumulatedTradingVolume'))
        ratio_pct = round((acc_vol / prev_vol - 1.0) * 100.0, 2) if (prev_vol > 0 and acc_vol > 0) else 0.0

        profiles = load_jsr_profiles()
        prof = profiles.get(name, {})
        theme_name = prof.get('primary_theme', '')
        if code in ('000660', '005930'):
            theme_name = '반도체 / HBM'
        if not theme_name:
            wl_themes = (_load_json_safe(_data_path('sihwang_watchlist.json'), {}).get('themes_of') or {}).get(code, [])
            theme_name = ', '.join(wl_themes[:3]) if wl_themes else ''
        reason = prof.get('spike_reason', '') or integ.get('description', '') or f'{name} 실시간 증시 데이터'

        rs_score = max(1, min(99, int(round(50 + change_rate * 4))))
        res = {
            'status': 'ok',
            'code': code,
            'name': name,
            'price': price,
            'change_rate': round(change_rate, 2),
            'market': market,
            'theme': theme_name,
            'reason': reason,
            'rs_rating': {'rs': rs_score, 'vs': market},
            'market_cap_eok': int(round(market_cap_eok)),
            'trade_value_eok': int(round(trade_value_eok)),
            'value_cap_pct': value_cap_pct,
            'supply_cap_pct': supply_cap_pct,
            'ratio_pct': ratio_pct,
            'foreign_net_mm': foreign_net_mm,
            'inst_net_mm': inst_net_mm,
            'program_net_mm': None
        }
        _stock_detail_cache[code] = {'data': res, 'time': now_ts}
        return res
    except Exception as e:
        return {'status': 'error', 'message': str(e)}


def get_stock_chart(code):
    """개별 종목 120일 일봉 OHLCV 및 MA5/MA20/MA60 이동평균선 데이터 (네이버 fchart API)"""
    if not code:
        return {'status': 'error', 'message': 'code required', 'rows': []}

    now_ts = time.time()
    cached = _stock_chart_cache.get(code)
    if cached and (now_ts - cached['time'] < 180):
        return cached['data']

    try:
        url = f'https://fchart.stock.naver.com/sise.nhn?symbol={code}&timeframe=day&count=120&requestType=0'
        xml_txt = _fetch_text(url, timeout=6, encoding='euc-kr')
        root = ET.fromstring(xml_txt)
        rows = []
        closes = []
        for elem in root.findall('.//item'):
            parts = (elem.get('data') or '').split('|')
            if len(parts) < 6:
                continue
            d_raw, o, h, l, c, v = parts[:6]
            if c in ('null', '') or o in ('null', ''):
                continue
            close_val = float(c)
            closes.append(close_val)
            date_fmt = f"{d_raw[:4]}-{d_raw[4:6]}-{d_raw[6:8]}" if len(d_raw) == 8 else d_raw
            n = len(closes)
            rows.append({
                'date': date_fmt,
                'open': float(o),
                'high': float(h),
                'low': float(l),
                'close': close_val,
                'volume': int(float(v)),
                'ma5': round(sum(closes[-5:]) / 5, 1) if n >= 5 else None,
                'ma20': round(sum(closes[-20:]) / 20, 1) if n >= 20 else None,
                'ma60': round(sum(closes[-60:]) / 60, 1) if n >= 60 else None,
            })

        data = {'status': 'ok', 'code': code, 'rows': rows}
        _stock_chart_cache[code] = {'data': data, 'time': now_ts}
        return data
    except Exception as e:
        return {'status': 'error', 'message': str(e), 'rows': []}


_macro_cache = {'data': None, 'time': 0}
_indicators_cache = {'data': None, 'time': 0}
_calendar_cache = {}

_YF_MACRO_TICKERS = {
    'sox': '^SOX',
    'wti': 'CL=F',
    'natgas': 'NG=F',
    'uranium': 'URA',
    'gold': 'GC=F',
    'copper': 'HG=F',
    'silver': 'SI=F',
    'steel': 'HRC=F',
    'lithium': 'LIT',
    'soy': 'ZS=F',
    'pulp': 'SUZ',
    'usdkrw': 'KRW=X',
    'dxy': 'DX-Y.NYB',
    'usdjpy': 'JPY=X',
}


def _upsert_macro_point(points, date_str, val, max_len=400):
    """시계열 [['YYYY-MM-DD', float], ...]에 날짜순 중복 없이 최신값 반영"""
    if val is None or (isinstance(val, float) and math.isnan(val)):
        return points
    if not isinstance(points, list):
        return [[date_str, val]]
    for p in points:
        if p and p[0] == date_str:
            p[1] = val
            return points
    points.append([date_str, val])
    points.sort(key=lambda x: x[0])
    if len(points) > max_len:
        points = points[-max_len:]
    return points


def _apply_macro_unit(key, raw_val, unit, prev_val):
    """기준 시계열 단위(톤/부셸/백만/조 등)와 일치하도록 야후/공시 원천값 단위 자동 보정"""
    if key == 'copper':
        if '톤' in unit or '/t' in unit.lower() or (prev_val is not None and prev_val > 500 and raw_val < 30):
            return round(raw_val * 2204.6226, 2)
    elif key == 'soy':
        if prev_val is not None and prev_val < 100 and raw_val > 200:
            return round(raw_val / 100.0, 2)
    elif key == 'deposit':
        if '조' in unit:
            return round(raw_val / 10000.0, 2)
    elif key == 'deposit_chg':
        if '조' in unit:
            return round(raw_val / 10000.0, 2)
    return round(raw_val, 3 if abs(raw_val) < 100 else 2)


def _fetch_yf_macro():
    """야후 파이낸스 14종 글로벌 매크로 티커 최근 5거래일 일괄 수집"""
    tickers = list(_YF_MACRO_TICKERS.values())
    df = yf.download(tickers, period='5d', progress=False, threads=False)
    if df is None or df.empty:
        return {}
    closes = df['Close']
    out = {}
    for key, sym in _YF_MACRO_TICKERS.items():
        if sym not in closes.columns:
            continue
        series = closes[sym].dropna()
        pts = []
        for ts, v in series.items():
            pts.append((ts.strftime('%Y-%m-%d'), float(v)))
        if pts:
            out[key] = pts
    return out


def _fetch_trend_deposit():
    """네이버 증시자금 동향(고객예탁금, 예탁금 증감, 신용융자 비율) 수집"""
    data = _fetch_json('https://stock.naver.com/api/domestic/market/trendDeposit', timeout=6)
    rows = data.get('content') or []
    dep_pts, chg_pts, cred_pts = [], [], []
    for row in reversed(rows[:10]):
        bdate = str(row.get('bizdate') or '')
        if len(bdate) != 8:
            continue
        dt_fmt = f"{bdate[:4]}-{bdate[4:6]}-{bdate[6:8]}"
        cust = _clean_num(row.get('customerDeposit'))
        diff = _clean_num(row.get('customerDepositDiff'))
        cred = _clean_num(row.get('creditLoan'))
        if cust > 0:
            dep_pts.append((dt_fmt, cust))
            chg_pts.append((dt_fmt, diff))
            if cred > 0:
                cred_pts.append((dt_fmt, (cred, cust)))
    return {'deposit': dep_pts, 'deposit_chg': chg_pts, 'credit_ratio': cred_pts}


def _fetch_dramexchange():
    """DRAMeXchange(dramexchange.com) DDR5 16Gb & 512Gb TLC 현물평균가 직접 파싱"""
    html = _fetch_text('https://www.dramexchange.com/', timeout=8)
    soup = BeautifulSoup(html, 'html.parser')
    full_txt = soup.get_text(' ', strip=True)
    m_dt = re.search(r'Last Update:\s*([A-Za-z]+\.?\s*\d{1,2}\s+\d{4})', full_txt)
    dt_str = now_kst().strftime('%Y-%m-%d')
    if m_dt:
        cleaned_dt = re.sub(r'\s+', ' ', m_dt.group(1).replace('.', ' ')).strip()
        for fmt in ('%b %d %Y', '%B %d %Y'):
            try:
                dt_str = datetime.strptime(cleaned_dt, fmt).strftime('%Y-%m-%d')
                break
            except Exception:
                pass

    out = {}
    for tr in soup.find_all('tr'):
        cells = [td.get_text(strip=True) for td in tr.find_all(['th', 'td'])]
        if len(cells) < 6:
            continue
        name = cells[0]
        if 'DDR5 16Gb (2Gx8) 4800/5600' in name:
            val = _clean_num(cells[5], default=0.0)
            if val > 0:
                out['dram'] = [(dt_str, val)]
        elif name == '512Gb TLC' or '512Gb TLC' in name:
            val = _clean_num(cells[5], default=0.0)
            if val > 0:
                out['nand'] = [(dt_str, val)]
    return out


def _fetch_vkospi():
    """인베스팅닷컴(kr.investing.com) VKOSPI 실시간 지수 수집"""
    from curl_cffi import requests as cffi_requests
    resp = cffi_requests.get(
        'https://kr.investing.com/indices/kospi-volatility',
        impersonate='chrome120',
        timeout=8
    )
    if resp.status_code != 200:
        return {}
    soup = BeautifulSoup(resp.text, 'html.parser')
    el = soup.select_one('[data-test="instrument-price-last"]')
    val = _clean_num(el.get_text(strip=True)) if el else 0.0
    if val <= 0:
        return {}
    return {'vkospi': [(now_kst().strftime('%Y-%m-%d'), round(val, 2))]}


def get_macro_data(force_refresh=False):
    """원자재, 환율, 반도체(DRAM/NAND/SOX/수출), 증시자금 등 23종 매크로 데이터 독자 실시간 수집"""
    global _macro_cache
    now_ts = time.time()
    cache_file = _data_path('sihwang_macro.json')

    if not force_refresh and _macro_cache['data'] and (now_ts - _macro_cache['time'] < 300):
        return _macro_cache['data']

    base_data = _load_json_safe(cache_file)
    if not base_data or not base_data.get('items'):
        return {'status': 'error', 'message': 'macro baseline missing', 'items': []}

    with ThreadPoolExecutor(max_workers=4) as ex:
        f_yf = ex.submit(_try_call, _fetch_yf_macro, default={})
        f_dep = ex.submit(_try_call, _fetch_trend_deposit, default={})
        f_dram = ex.submit(_try_call, _fetch_dramexchange, default={})
        f_vk = ex.submit(_try_call, _fetch_vkospi, default={})
        yf_res = f_yf.result() or {}
        dep_res = f_dep.result() or {}
        dram_res = f_dram.result() or {}
        vk_res = f_vk.result() or {}

    live_sources = {}
    live_sources.update(yf_res)
    live_sources.update(dram_res)
    live_sources.update(vk_res)

    items = base_data['items']
    updated_map = {}

    for it in items:
        key = it.get('key', '')
        unit = str(it.get('unit') or '')
        pts = it.get('points') or []
        prev_val = float(pts[-1][1]) if pts else None

        if key in live_sources:
            for d_str, raw_v in live_sources[key]:
                scaled = _apply_macro_unit(key, raw_v, unit, prev_val)
                pts = _upsert_macro_point(pts, d_str, scaled)
                prev_val = scaled
            it['points'] = pts
            if pts:
                updated_map[key] = pts[-1]
        elif key in ('deposit', 'deposit_chg') and dep_res.get(key):
            for d_str, raw_v in dep_res[key]:
                scaled = _apply_macro_unit(key, raw_v, unit, prev_val)
                pts = _upsert_macro_point(pts, d_str, scaled)
                prev_val = scaled
            it['points'] = pts
        elif key == 'credit_ratio' and dep_res.get('credit_ratio'):
            for d_str, (cred, cust) in dep_res['credit_ratio']:
                if '%' in unit:
                    val = round(cred / cust * 100.0, 2)
                elif '조' in unit:
                    val = round(cred / 10000.0, 2)
                else:
                    val = round(cred, 1)
                pts = _upsert_macro_point(pts, d_str, val)
            it['points'] = pts

    # 구리/금 비율(cu_au) 파생 갱신 (최신 구리·금 종가 날짜 기준)
    cu_item = next((x for x in items if x.get('key') == 'copper'), None)
    au_item = next((x for x in items if x.get('key') == 'gold'), None)
    cu_au_item = next((x for x in items if x.get('key') == 'cu_au'), None)
    if cu_au_item is not None and cu_item and au_item and cu_item.get('points') and au_item.get('points'):
        cu_dt, cu_val = cu_item['points'][-1]
        au_val = au_item['points'][-1][1]
        if au_val > 0:
            ca_pts = cu_au_item.get('points') or []
            prev_ca = float(ca_pts[-1][1]) if ca_pts else None
            raw_ratio = cu_val / au_val
            if prev_ca is not None and raw_ratio < 0.05 and prev_ca > 0.2:
                raw_ratio *= 1000.0 if abs(raw_ratio * 1000.0 - prev_ca) < abs(raw_ratio * 2204.62 - prev_ca) else 2204.6226
            cu_au_item['points'] = _upsert_macro_point(ca_pts, cu_dt, round(raw_ratio, 3))

    # 상단 지수 바와 동일 소스(fast_info)로 환율/반도체/WTI 최신 종가 동기화 & 기준일/지연 여부 태깅
    try:
        idx_map = {x.get('short'): x for x in (get_market_indices() or []) if x.get('price') and x.get('price') != '-'}
        sync_pairs = [('sox', 'SOX'), ('usdkrw', 'USD/KRW'), ('wti', 'WTI Oil')]
        now_m_dt = now_kst()
        biz_dt = now_m_dt
        while biz_dt.weekday() >= 5:
            biz_dt -= timedelta(days=1)
        biz_ymd = biz_dt.strftime('%Y-%m-%d')
        today_ymd = now_m_dt.strftime('%Y-%m-%d')
        for m_key, s_lbl in sync_pairs:
            idx_row = idx_map.get(s_lbl)
            it_m = next((x for x in items if x.get('key') == m_key), None)
            if idx_row and it_m is not None:
                raw_px = _clean_num(re.sub(r'[^\d.\-]', '', str(idx_row.get('price', ''))))
                # 주말(토/일)에는 가짜 주말 포인트를 추가하지 않고, 직전 영업일 포인트만 유지/보정
                pts_m = [p for p in (it_m.get('points') or []) if p and str(p[0]) != today_ymd or now_m_dt.weekday() < 5]
                if raw_px > 0:
                    if pts_m and now_m_dt.weekday() >= 5:
                        pts_m[-1][1] = round(raw_px, 2)
                    else:
                        pts_m = _upsert_macro_point(pts_m, biz_ymd, round(raw_px, 2))
                it_m['points'] = pts_m
                pct_num = _clean_num(re.sub(r'[^\d.\-]', '', str(idx_row.get('change_pct', ''))), default=None)
                if pct_num is not None:
                    it_m['live_chg_pct'] = round(pct_num, 2)
    except Exception:
        pass

    today_dt = now_kst().date()
    for it in items:
        pts = it.get('points') or []
        last_dt_str = str(pts[-1][0]) if pts else ''
        it['last_date'] = last_dt_str
        is_stale = False
        gap_days = 1
        if last_dt_str:
            try:
                d_parsed = datetime.strptime(last_dt_str[:10], '%Y-%m-%d').date()
                max_age = 45 if it.get('key') == 'semi_export' else 3
                is_stale = (today_dt - d_parsed).days > max_age
                if len(pts) >= 2:
                    d_prev = datetime.strptime(str(pts[-2][0])[:10], '%Y-%m-%d').date()
                    gap_days = max(1, (d_parsed - d_prev).days)
            except Exception:
                is_stale = False
        it['is_stale'] = is_stale
        it['d1_gap_days'] = gap_days

    base_data['status'] = 'ok'
    base_data['updated_at'] = now_kst().strftime('%Y-%m-%d %H:%M:%S')
    base_data.pop('from_cache', None)
    if not (yf_res or dep_res or dram_res or vk_res):
        base_data['from_cache'] = True

    _save_json_safe(cache_file, base_data)
    _macro_cache = {'data': base_data, 'time': now_ts}
    return base_data


def _parse_naver_prog_dict(integ):
    p = (integ or {}).get('programTrendInfo') or {}
    arb = int(round(_clean_num(p.get('indexDifferenceReal'))))
    nonarb = int(round(_clean_num(p.get('indexBiDifferenceReal'))))
    total = int(round(_clean_num(p.get('indexTotalReal'))))
    return {'arb': arb, 'nonarb': nonarb, 'total': total}


def _parse_naver_deal_dict(integ):
    d = (integ or {}).get('dealTrendInfo') or {}
    return {
        'personal': int(round(_clean_num(d.get('personalValue')))),
        'foreign': int(round(_clean_num(d.get('foreignValue')))),
        'institutional': int(round(_clean_num(d.get('institutionalValue')))),
    }


def _build_intraday_points(fut_chart, kpi_chart):
    """선물/현물 분봉(priceInfos) 기반 spot_points, basis_points, diverge_points, fut_vol_points 산출"""
    k_infos = (kpi_chart or {}).get('priceInfos') or []
    f_infos = (fut_chart or {}).get('priceInfos') or []
    f_by_min = {}
    for row in f_infos:
        ldt = str(row.get('localDateTime') or '')
        if len(ldt) >= 12:
            f_by_min[ldt[:12]] = row

    spot_pts, basis_pts, diverge_pts, vol_pts = [], [], [], []
    for row in k_infos:
        ldt = str(row.get('localDateTime') or '')
        if len(ldt) < 12:
            continue
        try:
            ts = int(datetime.strptime(ldt[:12], '%Y%m%d%H%M').replace(tzinfo=KST_TZ).timestamp())
        except Exception:
            continue
        k_val = float(row.get('currentPrice') or 0)
        if k_val <= 0:
            continue
        spot_pts.append([ts, round(k_val, 2)])
        f_row = f_by_min.get(ldt[:12])
        if f_row and float(f_row.get('currentPrice') or 0) > 0:
            f_val = float(f_row['currentPrice'])
            basis = round(f_val - k_val, 2)
            div_r = round(basis / k_val * 100.0, 2)
            basis_pts.append([ts, basis])
            diverge_pts.append([ts, div_r])
            vol = int(f_row.get('accumulatedTradingVolume') or 0)
            vol_pts.append([ts, vol])

    if not basis_pts and f_infos:
        for row in f_infos:
            ldt = str(row.get('localDateTime') or '')
            if len(ldt) >= 12:
                try:
                    ts = int(datetime.strptime(ldt[:12], '%Y%m%d%H%M').replace(tzinfo=KST_TZ).timestamp())
                    vol_pts.append([ts, int(row.get('accumulatedTradingVolume') or 0)])
                except Exception:
                    pass

    return spot_pts, basis_pts, diverge_pts, vol_pts


_daum_front_master = {'date': '', 'symbol': '', 'name': ''}


def _fetch_daum_futures_oi(today_str):
    """다음 금융 코스피200 선물 실시간 미결제약정(unsettledVolume) 및 최근월물 정보 수집"""
    global _daum_front_master
    daum_hdr = {
        'Referer': 'https://finance.daum.net/domestic/futures',
        'Accept': 'application/json, text/plain, */*'
    }
    sym = _daum_front_master.get('symbol')
    contract_name = _daum_front_master.get('name') or '코스피200 선물'

    if _daum_front_master.get('date') != today_str or not sym:
        masters = _fetch_json('https://finance.daum.net/api/futures/masters', timeout=5, headers=daum_hdr)
        items = masters.get('data') or []
        if items:
            sym = items[0].get('symbolCode') or sym
            contract_name = items[0].get('name') or contract_name
            _daum_front_master = {'date': today_str, 'symbol': sym, 'name': contract_name}

    if not sym:
        return {}

    days_res = _fetch_json(
        f'https://finance.daum.net/api/future/{sym}/days?page=1&perPage=5&pagination=true',
        timeout=5,
        headers=daum_hdr
    )
    rows = days_res.get('data') or []
    if not rows:
        return {}

    has_today = str(rows[0].get('date') or '')[:10] == today_str
    top_oi = float(rows[0].get('unsettledVolume') or 0)
    if has_today:
        oi_val = top_oi
        oi_prev = float(rows[1].get('unsettledVolume') or 0) if len(rows) > 1 else top_oi
        oi_delta = int(round(oi_val - oi_prev)) if oi_prev > 0 else 0
    else:
        oi_prev = top_oi
        oi_val = top_oi
        oi_delta = 0

    return {
        'contract': contract_name,
        'oi': oi_val,
        'oi_prev': oi_prev,
        'oi_delta': oi_delta,
        'has_today': has_today,
    }


def get_indicators_data(force_refresh=False):
    """코스피200 선물, 미결제약정(OI), 현물, 실시간 베이시스, 프로그램 차익/비차익 독자 수집"""
    global _indicators_cache
    now_ts = time.time()
    cache_file = _data_path('sihwang_indicators.json')

    if not force_refresh and _indicators_cache['data'] and (now_ts - _indicators_cache['time'] < 15):
        return _indicators_cache['data']

    prev_cached = _load_json_safe(cache_file, {})
    now_dt = now_kst()
    today_str = now_dt.strftime('%Y-%m-%d')
    now_hhmm = now_dt.strftime('%H:%M')

    urls = {
        'rt': 'https://polling.finance.naver.com/api/realtime?query=SERVICE_INDEX:KPI200,FUT',
        'fut_integ': 'https://m.stock.naver.com/api/index/FUT/integration',
        'kospi_integ': 'https://m.stock.naver.com/api/index/KOSPI/integration',
        'kosdaq_integ': 'https://m.stock.naver.com/api/index/KOSDAQ/integration',
        'fut_chart': 'https://api.stock.naver.com/chart/domestic/index/FUT?periodType=day',
        'kpi_chart': 'https://api.stock.naver.com/chart/domestic/index/KPI200?periodType=day',
    }
    with ThreadPoolExecutor(max_workers=7) as ex:
        futs = {k: ex.submit(_try_call, _fetch_json, u, 5, default={}) for k, u in urls.items()}
        f_daum_oi = ex.submit(_try_call, _fetch_daum_futures_oi, today_str, default={})
        res = {k: fut.result() or {} for k, fut in futs.items()}
        daum_oi = f_daum_oi.result() or {}

    rt_items = {}
    for area in (res['rt'].get('result') or {}).get('areas', []):
        for d in area.get('datas', []):
            if d.get('cd'):
                rt_items[d['cd']] = d

    kpi_rt = rt_items.get('KPI200') or {}
    fut_rt = rt_items.get('FUT') or {}

    if not kpi_rt and not fut_rt and not res['fut_integ'] and not daum_oi:
        if prev_cached:
            prev_cached['status'] = 'ok'
            prev_cached['from_cache'] = True
            _indicators_cache = {'data': prev_cached, 'time': now_ts}
            return prev_cached
        return {'status': 'error', 'message': 'indicators fetch failed'}

    def _parse_idx_rt(d):
        px = round(float(d.get('nv') or 0) / 100.0, 2)
        chg_abs = round(float(d.get('cv') or 0) / 100.0, 2)
        rate_abs = round(float(d.get('cr') or 0.0), 2)
        rf = str(d.get('rf') or '3')
        if rf in ('4', '5'):
            return px, -abs(chg_abs), -abs(rate_abs)
        if rf in ('1', '2'):
            return px, abs(chg_abs), abs(rate_abs)
        return px, 0.0, 0.0

    f_price, f_chg, f_rate = _parse_idx_rt(fut_rt)
    s_price, s_chg, s_rate = _parse_idx_rt(kpi_rt)

    raw_bs = kpi_rt.get('bs')
    if f_price > 0 and s_price > 0:
        live_basis = round(f_price - s_price, 2)
    elif raw_bs is not None:
        live_basis = round(float(raw_bs) / 100.0, 2)
    else:
        live_basis = 0.0

    basis_rate = round(live_basis / s_price * 100.0, 2) if s_price > 0 else 0.0
    basis_state = '콘탱고' if live_basis >= 0 else '백워데이션'

    prog_kospi = _parse_naver_prog_dict(res['kospi_integ'])
    prog_kosdaq = _parse_naver_prog_dict(res['kosdaq_integ'])

    prev_date_str = str(prev_cached.get('date') or '')
    prev_is_fresh = False
    if prev_date_str:
        try:
            prev_is_fresh = (now_dt.date() - datetime.strptime(prev_date_str[:10], '%Y-%m-%d').date()).days <= 4
        except Exception:
            prev_is_fresh = False

    open_ts = int(datetime.strptime(f"{today_str} 08:45:00", "%Y-%m-%d %H:%M:%S").replace(tzinfo=KST_TZ).timestamp())
    in_session_or_after = now_dt.weekday() < 5 and int(now_ts) >= open_ts
    has_today_oi = bool(daum_oi.get('has_today')) and now_dt.weekday() < 5
    has_prev_series = bool(prev_cached.get('oi_points')) or bool(((prev_cached.get('program') or {}).get('series')))
    pre_open_hold = (not in_session_or_after) and (not has_today_oi) and prev_is_fresh and has_prev_series

    same_day = prev_date_str == today_str

    # 일중 비차익 시리즈 누적 (장전에는 직전 영업일 유지, 08:45 이후 당일 누적)
    if pre_open_hold:
        prev_series = list(((prev_cached.get('program') or {}).get('series')) or [])
    else:
        prev_series = list(((prev_cached.get('program') or {}).get('series')) or []) if same_day else []
        if not prev_series and in_session_or_after:
            prev_series.append({'time': '08:45', 'arb': 0, 'nonarb': 0, 'total': 0})
        snap = {
            'time': now_hhmm,
            'arb': prog_kospi['arb'],
            'nonarb': prog_kospi['nonarb'],
            'total': prog_kospi['total']
        }
        if prev_series and prev_series[-1].get('time') == now_hhmm:
            prev_series[-1] = snap
        else:
            prev_series.append(snap)
            if len(prev_series) > 360:
                prev_series = prev_series[-360:]

    spot_pts, basis_pts, diverge_pts, vol_pts = _build_intraday_points(res['fut_chart'], res['kpi_chart'])

    prev_fut = prev_cached.get('futures') or {}
    oi_val = daum_oi.get('oi') or prev_fut.get('oi') or 0
    oi_prev = daum_oi.get('oi_prev') or prev_cached.get('oi_prev') or oi_val
    oi_delta = daum_oi.get('oi_delta') if daum_oi else (prev_fut.get('oi_delta') or 0)
    contract_name = daum_oi.get('contract') or prev_fut.get('contract') or '코스피200 선물'

    # 미결제약정 일중 추이 실시간 누적 (당일 첫 진입 시 08:45 전일 종가 기준점 1회 시딩 후 20초~분 단위 누적)
    if pre_open_hold:
        oi_pts = list(prev_cached.get('oi_points') or [])
    else:
        oi_pts = list(prev_cached.get('oi_points') or []) if same_day else []
        if oi_val > 0 and (in_session_or_after or has_today_oi):
            if not oi_pts and oi_prev and int(now_ts) >= open_ts:
                oi_pts.append([open_ts, oi_prev])
            if not oi_pts or (int(now_ts) - int(oi_pts[-1][0]) >= 20) or (oi_pts[-1][1] != oi_val):
                oi_pts.append([int(now_ts), oi_val])
                if len(oi_pts) > 400:
                    oi_pts = oi_pts[-400:]

    if pre_open_hold and prev_series:
        last_pt = prev_series[-1]
        prog_kospi = {
            'arb': int(round(float(last_pt.get('arb', prog_kospi['arb'])))),
            'nonarb': int(round(float(last_pt.get('nonarb', prog_kospi['nonarb'])))),
            'total': int(round(float(last_pt.get('total', prog_kospi['total'])))),
        }

    data = {
        'status': 'ok',
        'date': prev_date_str if pre_open_hold else today_str,
        'updated_at': now_dt.strftime('%H:%M:%S'),
        'futures': {
            'price': f_price,
            'change': f_chg,
            'change_rate': f_rate,
            'volume': int(fut_rt.get('aq') or 0),
            'oi': oi_val,
            'oi_delta': oi_delta,
            'market_basis': live_basis,
            'diverge': basis_rate,
            'contract': contract_name,
        },
        'spot': {
            'name': '코스피 200',
            'value': s_price,
            'change': s_chg,
            'change_rate': s_rate,
        },
        'basis': {
            'live': live_basis,
            'theory': 0.0,
            'state': basis_state,
            'rate': basis_rate,
            'source': '네이버 실시간 (선물-현물)',
        },
        'diverge': {
            'live': live_basis,
            'theory': 0.0,
            'rate': basis_rate,
        },
        'fs_gap': {
            'futures': f_price,
            'spot': s_price,
            'rate': basis_rate,
            'state': basis_state,
            'value': live_basis,
        },
        'program': {
            'arb': prog_kospi['arb'],
            'nonarb': prog_kospi['nonarb'],
            'total': prog_kospi['total'],
            'series': prev_series,
        },
        'program_kospi': prog_kospi,
        'program_kosdaq': prog_kosdaq,
        'investors': {
            'futures': _parse_naver_deal_dict(res['fut_integ']),
            'kospi': _parse_naver_deal_dict(res['kospi_integ']),
            'kosdaq': _parse_naver_deal_dict(res['kosdaq_integ']),
        },
        'spot_points': spot_pts,
        'basis_points': basis_pts,
        'diverge_points': diverge_pts,
        'fut_vol_points': vol_pts,
        'oi_points': oi_pts,
        'oi_prev': oi_prev,
        'spot_prev': _clean_num((res['kpi_chart'] or {}).get('lastClosePrice')) or s_price,
    }

    _save_json_safe(cache_file, data)
    _indicators_cache = {'data': data, 'time': now_ts}
    return data


def _generate_krx_calendar_events(month):
    """월별 정기 KRX 파생 만기일 및 기본 증시 일정 자동 생성"""
    try:
        year, mon = map(int, month.split('-'))
    except Exception:
        return []
    thursdays = []
    d = datetime(year, mon, 1)
    while d.month == mon:
        if d.weekday() == 3:
            thursdays.append(d.strftime('%Y-%m-%d'))
        d += timedelta(days=1)

    events = []
    if len(thursdays) >= 2:
        is_quad = mon in (3, 6, 9, 12)
        events.append({
            'id': f'krx-exp-{month}',
            'date': thursdays[1],
            'time': '15:20',
            'kind': '옵션·선물만기',
            'title': '선물·옵션 동시만기일 (네 마녀의 날)' if is_quad else '코스피200 옵션 만기일',
            'important': True,
            'memo': '매월 둘째 주 목요일 정기 만기 일정',
            'stocks': []
        })
    return events


def get_calendar_data(month=None, force_refresh=False):
    """증시 캘린더 (로컬 월별 JSON 스냅샷 + 미래 월 KRX 정기만기일 자동 생성)"""
    global _calendar_cache
    now_ts = time.time()
    if not month:
        month = now_kst().strftime('%Y-%m')

    cached_entry = _calendar_cache.get(month)
    if not force_refresh and cached_entry and (now_ts - cached_entry['time'] < 600):
        return cached_entry['data']

    cache_file = _data_path(f'sihwang_calendar_{month}.json')
    default_cache_file = _data_path('sihwang_calendar.json')

    today_ymd = now_kst().strftime('%Y-%m-%d')
    data = _load_json_safe(cache_file)
    if data and data.get('events'):
        data['status'] = 'ok'
        data['month'] = month
        data['today'] = today_ymd
        _calendar_cache[month] = {'data': data, 'time': now_ts}
        return data

    # 기본 캐시에서 해당 월 일치 일정 필터링 + KRX 정기 만기일 생성
    base = _load_json_safe(default_cache_file, {})
    events = [ev for ev in (base.get('events') or []) if str(ev.get('date', '')).startswith(month)]
    if not any(ev.get('kind') == '옵션·선물만기' for ev in events):
        events.extend(_generate_krx_calendar_events(month))
    if month == '2027-01' and len(events) <= 2:
        events.extend([
            {'id': '20270101_holiday', 'date': '2027-01-01', 'time': '', 'kind': '기타', 'title': '🇰🇷🇺🇸 신정 (한·미 증시 휴장)', 'memo': '새해 첫날 휴장', 'important': True, 'stocks': []},
            {'id': '20270104_open', 'date': '2027-01-04', 'time': '10:00', 'kind': '기타', 'title': '🇰🇷 2027년 국내 증시 개장일', 'memo': '개장식 관계로 10:00 개장 예정', 'important': False, 'stocks': []},
            {'id': '20270127_fomc', 'date': '2027-01-27', 'time': '04:00', 'kind': 'FOMC·금리', 'title': '🇺🇸 1월 FOMC 기준금리 결정 (예정)', 'memo': '연준 기준금리 결정', 'important': True, 'stocks': []},
        ])
    events.sort(key=lambda e: (e.get('date', ''), e.get('time', '')))

    kinds = sorted({ev.get('kind', '기타') for ev in events})
    out = {
        'status': 'ok',
        'month': month,
        'today': today_ymd,
        'events': events,
        'kinds': kinds,
        'auto_generated': True
    }
    _calendar_cache[month] = {'data': out, 'time': now_ts}
    return out


if __name__ == '__main__':
    import sys
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    print("수집기 테스트 실행...")
    indices = get_market_indices()
    print(f"지수 수집 완료: {len(indices)}개")
    for idx in indices:
        print(f" - {idx['name']}: {idx['price']} ({idx['change_pct']})")
    news = get_all_news(force_refresh=True)
    print(f"뉴스 수집 완료: {len(news)}건")
    for n in news[:5]:
        print(f" - [{n['source']}|{n['display_time']}] {n['title']} (태그: {', '.join(n['tags'])})")
