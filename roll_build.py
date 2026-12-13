"""경제공부 대시보드 종목 재롤링 v2 (GitHub Actions에서 매일 실행)

유니버스 4개 — 코스피 시총 상위 보통주 100 / 코스닥 시총 상위 150(코스닥150 근사) /
나스닥100 / 넥스트제너레이션100 근사(나스닥 비금융 시총 101~200위) — 의 추세·재무 지표를
야후 파이낸스로 계산해 data/ 에 저장한다.

판정 규칙 (2026-12-13 사용자와 합의, 박종훈 '물린 주식 버틸까 갈아탈까' 3질문 반영)
- 추세 7체크(미너비니): 종가>50일선, 50>150일선, 150>200일선, 200일선 1개월 상승,
  52주 저점 +30%↑, 52주 고점 −25% 이내, 6개월 수익률 > 같은 시장 중앙값
- 3질문 (트랙별)
  · 대형: 고객=최근 분기 매출 전년비>0 이고 3년 연평균 매출 증가>0 /
          현금=(순현금 또는 순차입금/EBITDA≤2) 이고 FCF>0 /
          해자=EVA 스프레드(ROIC−WACC)가 최근 3개 회계연도 모두 +(최소 2년)
  · 성장(시총 한국 2조·미국 100억달러 미만 또는 상장 5년 이내):
          고객=매출 증가 20%↑(분기 전년비 또는 3년 연평균) /
          현금=순현금 또는 FCF>0 또는 현금으로 2년 이상 버팀 /
          해자 대용=매출총이익률 40%↑ 이고 2년 전보다 2%p 넘게 낮아지지 않음
  · 금융(야후 섹터 Financial Services): 고객=매출 증가>0 / 현금=해당 없음 / 해자=ROE−자기자본비용>0
  · 값이 없으면 '확인 불가'(None) — 등급은 확인된 항목만으로: 다 통과 A, 하나 미달 B, 그 외 C, 확인 2개 미만 '판단불가'
- 세일: EV/EBITDA가 같은 시장 비금융 중앙값 이하 '할인', 1.3배 이하 '적정', 그 위 '비쌈' (금융은 PER로)
- 단계: 거래대금 부족(20일 평균 한국 50억원·미국 2천만달러 미만) 제외 → 상장 1년 미만 제외 →
  7개 통과면 초입(200일선이 3개월 전 평평·하락이었거나 최근 골든크로스, 50일선 +15% 이내)/상승추세 →
  5~6개 + 52주 고점 −30% 이내면 관찰 → 등급 A 이고 50일선 위면 턴어라운드 → 나머지 제외.
  (5년 고점 대비 낙폭으로 자르는 필터는 없앰 — '얼마나 떨어졌나는 미래를 말해주지 않는다')
- WACC = 자기자본비용(무위험 한국 3.5%·미국 4.5% + 베타(0.5~2.0)×5.5%)과
  타인자본비용(무위험+1.5%, 세후)을 시가총액·총차입금으로 가중
- 주도주 교체: 지역(한국=코스피+코스닥, 미국=나스닥100+넥스트100)별 지수(코스피·나스닥종합) 2년 고점일과
  그 뒤 최저일을 기준으로, 옛 주도주=고점까지 1년 수익률 상위 10, 새 후보=바닥 이후 상승률 상위 20.
  상위 20 안 옛 주도주 3개 이하면 '교체 진행', 6개 이상 '기존 주도주 복귀', 그 사이 '판단 보류',
  지수가 고점 −5% 이내면 '조정 아님'.
- 업종 순위: 같은 지역 유니버스 종목을 야후 섹터·산업으로 묶어 바닥 이후 수익률 중앙값으로 순위,
  고점 때 순위(고점까지 6개월 수익률 중앙값)와 비교, 최근 20거래일 52주 신고가 종목 수, 50일선 위 비율, 매출 증가 중앙값.
"""
import io
import json
import math
import os
import statistics
import sys
import time
import datetime as dt

import numpy as np
import pandas as pd
import requests
import yfinance as yf

OUT = 'data'
UA = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36',
      'Accept': 'application/json, text/plain, */*'}
LOG = []

MKTS = ['KOSPI', 'KOSDAQ', 'NDX', 'NGX']
REGION = {'KOSPI': 'KR', 'KOSDAQ': 'KR', 'NDX': 'US', 'NGX': 'US'}
SUFFIX = {'KOSPI': '.KS', 'KOSDAQ': '.KQ', 'NDX': '', 'NGX': ''}
LABEL = {'KOSPI': '코스피100', 'KOSDAQ': '코스닥150', 'NDX': '나스닥100', 'NGX': '넥스트제너레이션100'}
INDEX = {'KR': '^KS11', 'US': '^IXIC'}
RF = {'KR': 0.035, 'US': 0.045}
ERP, KD_SPREAD = 0.055, 0.015
TAX = {'KR': 0.24, 'US': 0.21}
GROWTH_CAP = {'KR': 2e12, 'US': 1e10}
MIN_TURNOVER = {'KR': 5e9, 'US': 2e7}
EXTRA = {'KOSPI': ['005930', '000660', '011200'], 'NDX': ['NVDA']}
SECTOR_KO = {'Technology': '기술', 'Healthcare': '헬스케어', 'Financial Services': '금융', 'Consumer Cyclical': '경기소비재',
             'Consumer Defensive': '필수소비재', 'Industrials': '산업재', 'Energy': '에너지', 'Basic Materials': '소재',
             'Utilities': '유틸리티', 'Real Estate': '부동산', 'Communication Services': '커뮤니케이션'}


def log(*a):
    s = ' '.join(str(x) for x in a)
    print(s, flush=True)
    LOG.append(s)


def rnd(v, n=1):
    if v is None:
        return None
    try:
        f = float(v)
    except Exception:
        return None
    if math.isnan(f) or math.isinf(f):
        return None
    return round(f, n)


def num(v):
    try:
        f = float(v)
    except Exception:
        return None
    return None if (math.isnan(f) or math.isinf(f)) else f


def median(xs):
    xs = [x for x in xs if x is not None]
    return statistics.median(xs) if xs else None


# ---------------------------------------------------------------- 종목 목록
def universe():
    saved = {}
    for p in ('universe.json', os.path.join(OUT, 'universe_used.json')):
        try:
            saved.update(json.load(open(p, encoding='utf-8')))
        except Exception:
            pass
    u = {'KOSPI': saved.get('KOSPI') or saved.get('KR') or [], 'KOSDAQ': saved.get('KOSDAQ') or [],
         'NDX': saved.get('NDX') or saved.get('US') or [], 'NGX': saved.get('NGX') or []}
    # 나스닥100: 위키피디아 구성종목 표
    try:
        html = requests.get('https://en.wikipedia.org/wiki/Nasdaq-100', headers=UA, timeout=30).text
        for df in pd.read_html(io.StringIO(html)):
            cols = {str(c).lower(): c for c in df.columns}
            tk = cols.get('ticker') or cols.get('symbol')
            nm = cols.get('company') or cols.get('security')
            if tk is not None and len(df) >= 90:
                us = [[str(r[tk]).strip().replace('.', '-'), str(r[nm]).strip() if nm is not None else ''] for _, r in df.iterrows()]
                us = [x for x in us if x[0] and x[0] != 'GOOG']
                if len(us) >= 90:
                    u['NDX'] = us
                    log('NDX universe from wikipedia', len(us))
                    break
    except Exception as e:
        log('NDX refresh failed, saved list:', e)
    # 넥스트제너레이션100 근사: 나스닥 스크리너에서 나스닥100 제외·금융 제외 시총 상위 100
    try:
        r = requests.get('https://api.nasdaq.com/api/screener/stocks',
                         params={'tableonly': 'true', 'limit': '10000', 'exchange': 'nasdaq', 'download': 'true'},
                         headers=UA, timeout=60).json()
        rows = (r.get('data') or {}).get('rows') or []
        ndx = {c for c, _ in u['NDX']} | {'GOOG'}
        cand = []
        for x in rows:
            sym = str(x.get('symbol') or '').strip().replace('/', '-').replace('.', '-')
            if not sym or '^' in sym or sym in ndx:
                continue
            if str(x.get('sector') or '').strip().lower() in ('finance', ''):
                continue
            mc = num(str(x.get('marketCap') or '').replace(',', ''))
            if not mc:
                continue
            cand.append((mc, sym, str(x.get('name') or '').replace(' Common Stock', '').replace(' Class A Ordinary Shares', '')[:40]))
        cand.sort(reverse=True)
        ngx = [[s, n] for _, s, n in cand[:100]]
        if len(ngx) >= 90:
            u['NGX'] = ngx
            log('NGX universe from nasdaq screener', len(ngx))
        else:
            log('NGX screener too small, saved list', len(ngx))
    except Exception as e:
        log('NGX refresh failed, saved list:', e)
    # 코스피100·코스닥150: FinanceDataReader(KRX) 시가총액 상위 보통주
    try:
        import FinanceDataReader as fdr
        for mkt, n, must in (('KOSPI', 100, ['005930', '000660']), ('KOSDAQ', 150, [])):
            df = fdr.StockListing(mkt)
            cc = 'Code' if 'Code' in df.columns else 'Symbol'
            mc = 'Marcap' if 'Marcap' in df.columns else None
            if not mc:
                log(mkt, 'no Marcap column, saved list')
                continue
            df = df.sort_values(mc, ascending=False)
            df = df[~df['Name'].astype(str).str.contains(r'(우|우B|우C|\(전환\))$|스팩', regex=True)]
            df = df[df[cc].astype(str).str.endswith('0')]
            df = df[pd.to_numeric(df[mc], errors='coerce') > 0]
            lst = [[str(r[cc]).zfill(6), str(r['Name'])] for _, r in df.head(n).iterrows()]
            if len(lst) >= n * 0.9 and all(m in [c for c, _ in lst[:10]] for m in must):
                u[mkt] = lst
                log(mkt, 'universe from KRX', len(lst))
            else:
                log(mkt, 'KRX sanity check failed, saved list')
    except Exception as e:
        log('KRX refresh failed, saved lists:', e)
    return u


# ---------------------------------------------------------------- 가격
def download(tickers, period, interval):
    out = {}
    days = {'2y': 760, '6y': 2200, '4y': 1480}[period]
    end = (dt.datetime.utcnow() + dt.timedelta(days=2)).strftime('%Y-%m-%d')
    start = (dt.datetime.utcnow() - dt.timedelta(days=days)).strftime('%Y-%m-%d')
    for i in range(0, len(tickers), 40):
        chunk = tickers[i:i + 40]
        df = None
        for attempt in range(3):
            try:
                df = yf.download(chunk, start=start, end=end, interval=interval, auto_adjust=True, group_by='ticker',
                                 progress=False, threads=True)
                break
            except Exception as e:
                log('download retry', attempt, e)
                time.sleep(10 * (attempt + 1))
        if df is None:
            continue
        for t in chunk:
            try:
                d = df[t] if len(chunk) > 1 else df
                d = d.dropna(subset=['Close'])
                if len(d):
                    out[t] = d
            except Exception:
                pass
        time.sleep(2)
    return out


def drop_unfinished(d, kr):
    """장중에 돌리면 오늘 봉이 미완성 — 장 마감 전이면 오늘 봉을 뺀다"""
    if d is None or not len(d):
        return d
    now = dt.datetime.utcnow() + dt.timedelta(hours=9 if kr else -5)
    last = pd.Timestamp(d.index[-1]).date()
    close_h = 15.6 if kr else 16.3
    if last == now.date() and now.hour + now.minute / 60 < close_h:
        return d.iloc[:-1]
    return d


def tech(d, m):
    """d: 일봉 DataFrame(Close, High, Low, Volume), m: 월봉 DataFrame"""
    c = d['Close'].astype(float).values
    h = d['High'].astype(float).values
    lo = d['Low'].astype(float).values
    v = d['Volume'].astype(float).values
    nd = len(c)
    if nd < 60:
        return None
    s = pd.Series(c)
    ma = {k: s.rolling(k).mean().values for k in (50, 150, 200)}
    close = c[-1]

    def g(k):
        x = ma[k][-1]
        return None if np.isnan(x) else (close / x - 1) * 100

    def at(arr, back):
        return arr[-1 - back] if nd > back and not np.isnan(arr[-1 - back]) else np.nan

    m50, m150, m200 = ma[50][-1], ma[150][-1], ma[200][-1]
    r = dict(close=rnd(close, 2), g50=rnd(g(50)), g150=rnd(g(150)), g200=rnd(g(200)))
    r['ma50_150'] = int(not np.isnan(m150) and m50 > m150)
    r['ma150_200'] = int(not np.isnan(m200) and m150 > m200)
    a, b = at(ma[200], 0), at(ma[200], 21)
    r['s200_1m'] = rnd((a / b - 1) * 100) if not (np.isnan(a) or np.isnan(b)) else None
    a, b = at(ma[200], 63), at(ma[200], 84)
    r['s200_3mago'] = rnd((a / b - 1) * 100) if not (np.isnan(a) or np.isnan(b)) else None
    gc_now = not np.isnan(m200) and m50 > m200
    p50, p200 = at(ma[50], 63), at(ma[200], 63)
    gc_then = (not np.isnan(p200)) and p50 > p200
    r['gc_recent'] = int(gc_now and not gc_then)
    w = min(250, nd)
    hi52, lo52 = np.nanmax(h[-w:]), np.nanmin(lo[-w:])
    r['fromLo52'] = rnd((close / lo52 - 1) * 100)
    r['fromHi52'] = rnd((close / hi52 - 1) * 100)
    r['newhigh20'] = int(nd >= 20 and np.nanmax(h[-20:]) >= hi52 * 0.999)
    mh = m['High'].astype(float).values if m is not None and len(m) else np.array([])
    for key, n in (('fromHi3y', 36), ('fromHi5y', 60)):
        hh = max(np.nanmax(mh[-n:]) if len(mh) else hi52, hi52)
        r[key] = rnd((close / hh - 1) * 100)
    r['r3m'] = rnd((close / c[-64] - 1) * 100) if nd > 64 else None
    r['r6m'] = rnd((close / c[-127] - 1) * 100) if nd > 127 else None
    r['breakout'] = int(nd > 131 and close >= np.nanmax(c[-131:-10]))
    r['volx'] = rnd(np.nanmean(v[-10:]) / np.nanmean(v[-50:]), 2) if nd >= 50 and np.nanmean(v[-50:]) > 0 else None
    r['turnover20'] = rnd(float(np.nanmean(c[-20:] * v[-20:])), 0) if nd >= 20 else None
    r['nd'] = nd
    r['asof'] = pd.Timestamp(d.index[-1]).strftime('%Y-%m-%d')
    return r, ma


def close_at(d, date):
    """date 당일 또는 그 이전 마지막 종가"""
    try:
        s = d['Close'].astype(float)
        s = s[s.index <= pd.Timestamp(date)]
        return float(s.iloc[-1]) if len(s) else None
    except Exception:
        return None


def close_back(d, date, n):
    """date 기준 n거래일 전 종가"""
    try:
        s = d['Close'].astype(float)
        s = s[s.index <= pd.Timestamp(date)]
        return float(s.iloc[-1 - n]) if len(s) > n else None
    except Exception:
        return None


# ---------------------------------------------------------------- 재무 (3질문)
def row_of(df, names):
    if df is None or not hasattr(df, 'index') or df.empty:
        return None
    for nme in names:
        if nme in df.index:
            return df.loc[nme]
    return None


def vals(series):
    """yfinance 재무표 한 줄 → 최신부터 숫자 목록"""
    if series is None:
        return []
    return [num(x) for x in series.values]


def fund(t, region):
    f = dict(sector=None, industry=None, fin=0, mcap=None, qrg=None, revCAGR3=None, gm=None, gm2y=None, ebitda=None,
             netDebt=None, nde=None, fcf=None, runway=None, roic=[], wacc=None, coe=None, evaSpread=None, evaPos=None,
             evaN=0, roe=None, evE=None, per=None, ageY=None)
    tk = yf.Ticker(t)
    info, a, bsa, cfa, q = {}, None, None, None, None
    for attempt in range(3):
        try:
            info = tk.info or {}
            a = tk.income_stmt
            bsa = tk.balance_sheet
            cfa = tk.cashflow
            q = tk.quarterly_income_stmt
            break
        except Exception as e:
            log('fund retry', t, attempt, e)
            time.sleep(8 * (attempt + 1))
    f['sector'] = info.get('sector')
    f['industry'] = info.get('industry')
    f['fin'] = int(f['sector'] == 'Financial Services')
    mcap = num(info.get('marketCap'))
    f['mcap'] = mcap
    # 고객: 매출
    revs = [x for x in vals(row_of(a, ['Total Revenue', 'Operating Revenue'])) if x is not None]
    if len(revs) >= 4 and revs[3] and revs[3] > 0 and revs[0] > 0:
        f['revCAGR3'] = rnd(((revs[0] / revs[3]) ** (1 / 3) - 1) * 100)
    elif len(revs) >= 2 and revs[-1] and revs[-1] > 0 and revs[0] > 0:
        f['revCAGR3'] = rnd(((revs[0] / revs[-1]) ** (1 / (len(revs) - 1)) - 1) * 100)
    qg = num(info.get('revenueGrowth'))
    if qg is None:
        qr = vals(row_of(q, ['Total Revenue', 'Operating Revenue']))
        if len(qr) >= 5 and qr[0] is not None and qr[4]:
            qg = qr[0] / qr[4] - 1
    f['qrg'] = rnd(qg * 100) if qg is not None else None
    gp = vals(row_of(a, ['Gross Profit']))
    rv = vals(row_of(a, ['Total Revenue', 'Operating Revenue']))
    gms = [gp[i] / rv[i] * 100 if i < len(rv) and gp[i] is not None and rv[i] else None for i in range(len(gp))]
    f['gm'] = rnd(gms[0]) if gms and gms[0] is not None else rnd((num(info.get('grossMargins')) or float('nan')) * 100)
    f['gm2y'] = rnd(gms[2]) if len(gms) >= 3 else None
    # 현금
    ebitda = num(info.get('ebitda'))
    if ebitda is None:
        e = vals(row_of(a, ['EBITDA', 'Normalized EBITDA']))
        ebitda = e[0] if e else None
    cash, debt = num(info.get('totalCash')), num(info.get('totalDebt'))
    fcf = num(info.get('freeCashflow'))
    if fcf is None:
        fc = vals(row_of(cfa, ['Free Cash Flow']))
        fcf = fc[0] if fc else None
    unit = 1e8 if region == 'KR' else 1e6
    f['ebitda'] = rnd(ebitda / unit, 0) if ebitda is not None else None
    if cash is not None or debt is not None:
        nd_ = (debt or 0) - (cash or 0)
        f['netDebt'] = rnd(nd_ / unit, 0)
        if ebitda and ebitda > 0:
            f['nde'] = rnd(nd_ / ebitda, 2)
    f['fcf'] = rnd(fcf / unit, 0) if fcf is not None else None
    if fcf is not None and fcf < 0 and cash:
        f['runway'] = rnd(cash / -fcf, 1)
    # 해자: EVA = (ROIC − WACC)
    beta = num(info.get('beta'))
    beta = min(2.0, max(0.5, beta)) if beta is not None else 1.0
    rf, tx = RF[region], TAX[region]
    coe = rf + beta * ERP
    E, D = mcap or 0, debt or 0
    wacc = (E * coe + D * (rf + KD_SPREAD) * (1 - tx)) / (E + D) if (E + D) > 0 else coe
    f['wacc'], f['coe'] = rnd(wacc * 100), rnd(coe * 100)
    ebit = vals(row_of(a, ['EBIT', 'Operating Income']))
    pre = vals(row_of(a, ['Pretax Income']))
    taxp = vals(row_of(a, ['Tax Provision']))
    ic = vals(row_of(bsa, ['Invested Capital']))
    roic = []
    for i in range(min(3, len(ebit), len(ic))):
        if ebit[i] is None or not ic[i] or ic[i] <= 0:
            continue
        tr = tx
        if i < len(pre) and i < len(taxp) and pre[i] and pre[i] > 0 and taxp[i] is not None:
            tr = min(0.35, max(0.0, abs(taxp[i]) / pre[i]))
        roic.append(ebit[i] * (1 - tr) / ic[i] * 100)
    f['roic'] = [rnd(x) for x in roic]
    if roic:
        f['evaSpread'] = rnd(roic[0] - wacc * 100)
        f['evaPos'] = sum(1 for x in roic if x - wacc * 100 > 0)
        f['evaN'] = len(roic)
    roe = num(info.get('returnOnEquity'))
    f['roe'] = rnd(roe * 100) if roe is not None else None
    f['evE'] = rnd(num(info.get('enterpriseToEbitda')))
    f['per'] = rnd(num(info.get('trailingPE')))
    ft = num(info.get('firstTradeDateEpochUtc') or info.get('firstTradeDateMilliseconds'))
    if ft:
        if ft > 1e11:
            ft /= 1000
        f['ageY'] = rnd((time.time() - ft) / 31557600, 1)
    return f


def checks(r, region):
    """3질문 → (track, cust, cash, moat, grade)"""
    mcap, age = r.get('mcap'), r.get('ageY')
    track = '성장' if ((mcap is not None and mcap < GROWTH_CAP[region]) or (age is not None and age < 5)) else '대형'
    if r.get('fin'):
        track = '금융'
    qrg, cagr = r.get('qrg'), r.get('revCAGR3')
    nd_, nde, fcf, run = r.get('netDebt'), r.get('nde'), r.get('fcf'), r.get('runway')
    if track == '금융':
        cust = None if (qrg is None and cagr is None) else ((qrg if qrg is not None else cagr) > 0)
        cash = None
        moat = None if (r.get('roe') is None or r.get('coe') is None) else (r['roe'] - r['coe'] > 0)
    elif track == '대형':
        known = [x for x in (qrg, cagr) if x is not None]
        cust = None if not known else all(x > 0 for x in known)
        lev = None
        if nd_ is not None:
            lev = nd_ <= 0 or (nde is not None and 0 <= nde <= 2)
        parts = [x for x in (lev, (fcf > 0) if fcf is not None else None) if x is not None]
        cash = None if not parts else all(parts)
        moat = None if r.get('evaN', 0) < 2 else (r.get('evaPos') == r.get('evaN'))
    else:
        known = [x for x in (qrg, cagr) if x is not None]
        cust = None if not known else any(x >= 20 for x in known)
        if nd_ is None and fcf is None and run is None:
            cash = None
        else:
            cash = bool((nd_ is not None and nd_ <= 0) or (fcf is not None and fcf > 0) or (run is not None and run >= 2))
        gm, gm2 = r.get('gm'), r.get('gm2y')
        moat = None if gm is None else (gm >= 40 and (gm2 is None or gm >= gm2 - 2))
    known = [x for x in (cust, cash, moat) if x is not None]
    if len(known) < 2:
        grade = '판단불가'
    else:
        miss = len(known) - sum(1 for x in known if x)
        grade = 'A' if miss == 0 else ('B' if miss == 1 else 'C')
    return track, cust, cash, moat, grade


def b3(x):
    return None if x is None else int(bool(x))


# ---------------------------------------------------------------- 판정
def classify(rows, mkt):
    region = REGION[mkt]
    med = median([r.get('r6m') for r in rows]) or 0
    nonfin = [r['evE'] for r in rows if r.get('evE') and r['evE'] > 0 and not r.get('fin')]
    fin_pe = [r['per'] for r in rows if r.get('per') and r['per'] > 0 and r.get('fin')]
    med_ev, med_pe = median(nonfin), median(fin_pe)
    for r in rows:
        g = r.get
        T = {
            'p50': (g('g50') if g('g50') is not None else -1) > 0,
            'a50_150': g('ma50_150') == 1,
            'a150_200': g('ma150_200') == 1,
            'up200': (g('s200_1m') if g('s200_1m') is not None else -1) > 0,
            'lo30': (g('fromLo52') or 0) >= 30,
            'hi25': (g('fromHi52') if g('fromHi52') is not None else -99) >= -25,
            'rs': (g('r6m') if g('r6m') is not None else -999) > med,
        }
        tN = sum(T.values())
        track, cust, cash, moat, grade = checks(r, region)
        if r.get('fin'):
            base, v = med_pe, g('per')
        else:
            base, v = med_ev, g('evE')
        if v is None or v <= 0 or not base:
            sale = None
        else:
            sale = '할인' if v <= base else ('적정' if v <= base * 1.3 else '비쌈')
        early = all(T.values()) and ((g('s200_3mago') is not None and g('s200_3mago') <= 1.0) or g('gc_recent') == 1)
        hot = (g('g50') or 0) > 15
        h52 = g('fromHi52')
        if g('turnover20') is not None and g('turnover20') < MIN_TURNOVER[region]:
            stage, why = '제외', '거래대금 부족'
        elif (g('nd') or 999) < 250:
            stage, why = '제외', '상장 1년 미만'
        elif all(T.values()):
            stage = '초입' if early and not hot else '상승추세'
            why = ('50일선 대비 +%d%% 과열' % round(g('g50'))) if hot else ('200일선이 막 돌아선 구간' if early else '이미 진행 중인 추세')
        elif tN >= 5 and (h52 if h52 is not None else -99) >= -30:
            stage = '관찰'
            why = '미충족: ' + ','.join(k for k, ok in T.items() if not ok)
        elif grade == 'A' and (g('g50') or -1) > 0:
            stage, why = '턴어라운드', '3질문 통과 + 50일선 회복 (고점 대비 %s%%)' % (round(h52) if h52 is not None else '—')
        else:
            stage, why = '제외', '추세 %d/7' % tN
        r.update(mkt=mkt, stage=stage, why=why, tN=tN, t=[int(T[k]) for k in T], track=track, grade=grade,
                 cust=b3(cust), cash=b3(cash), moat=b3(moat), sale=sale, medR6=rnd(med), medEv=rnd(med_ev))
    return rows, med


# ---------------------------------------------------------------- 실행
def run_market(mkt, lst, D_cache):
    region = REGION[mkt]
    kr = region == 'KR'
    yt = {(c + SUFFIX[mkt]): (c, nm) for c, nm in lst}
    tick = list(yt)
    log(mkt, 'tickers', len(tick))
    D = download(tick, '2y', '1d')
    M = download(tick, '6y', '1mo')
    rows = []
    for i, t in enumerate(tick):
        code, nm = yt[t]
        if t not in D:
            log('no price', t)
            continue
        D[t] = drop_unfinished(D[t], kr)
        res = tech(D[t], M.get(t))
        if not res:
            log('too short', t)
            continue
        r, ma = res
        try:
            r.update(fund(t, region))
        except Exception as e:
            log('fund fail', t, e)
        r['code'], r['name'] = code, nm
        r['src'] = 'https://finance.yahoo.com/quote/%s/' % t
        rows.append(r)
        D_cache[code] = (D[t], ma, M.get(t), mkt)
        time.sleep(0.8)
        if i % 25 == 0:
            log(mkt, i, '/', len(tick))
    classify(rows, mkt)
    return rows


def series_of(code, D_cache):
    d, ma, m, mkt = D_cache[code]
    kr = REGION[mkt] == 'KR'
    idx = [pd.Timestamp(x).strftime('%Y-%m-%d') for x in d.index]
    n = len(idx)
    step = 2 if kr else 3
    pts = []
    js = list(range(max(0, n - 126), n, step))
    if js and js[-1] != n - 1:
        js.append(n - 1)
    for j in js:
        def v(a):
            x = a[j]
            return None if np.isnan(x) else round(float(x), 2)
        pts.append([idx[j], round(float(d['Close'].values[j]), 2), v(ma[50]), v(ma[150]), v(ma[200])])
    out = [{'code': code, 'kind': 'D', 'pts': json.dumps(pts)}]
    if m is not None and len(m):
        mp = [[pd.Timestamp(x).strftime('%Y-%m'), round(float(c), 2)] for x, c in zip(m.index[-60:], m['Close'].values[-60:]) if not pd.isna(c)]
        out.append({'code': code, 'kind': 'M', 'pts': json.dumps(mp)})
    return out


def leaders_and_sectors(region, rows, D_cache, IX):
    ix = IX.get(INDEX[region])
    if ix is None or not len(ix):
        log('no index', region)
        return [], []
    s = ix['Close'].astype(float)
    peak_d = s.idxmax()
    after = s[s.index >= peak_d]
    bot_d = after.idxmin()
    last = float(s.iloc[-1])
    idx_dd = (last / float(s.loc[peak_d]) - 1) * 100
    idx_up = (last / float(s.loc[bot_d]) - 1) * 100
    for r in rows:
        d = D_cache.get(r['code'], (None,))[0]
        if d is None:
            continue
        cp, c0, cb = close_at(d, peak_d), close_back(d, peak_d, 250), close_at(d, bot_d)
        c6 = close_back(d, peak_d, 126)
        now = r.get('close')
        r['retPre'] = rnd((cp / c0 - 1) * 100) if cp and c0 else None
        r['ret6Peak'] = rnd((cp / c6 - 1) * 100) if cp and c6 else None
        r['ddPeak'] = rnd((now / cp - 1) * 100) if cp and now else None
        r['retBot'] = rnd((now / cb - 1) * 100) if cb and now else None
    liquid = [r for r in rows if r['why'] != '거래대금 부족']
    old = sorted([r for r in liquid if r.get('retPre') is not None], key=lambda r: -r['retPre'])[:10]
    new = sorted([r for r in liquid if r.get('retBot') is not None], key=lambda r: -r['retBot'])[:20]
    oldc = {r['code'] for r in old}
    k = sum(1 for r in new if r['code'] in oldc)
    if idx_dd > -5:
        verdict = '조정 아님'
    elif k <= 3:
        verdict = '교체 진행'
    elif k >= 6:
        verdict = '기존 주도주 복귀'
    else:
        verdict = '판단 보류'
    nh = [r for r in liquid if r.get('newhigh20') == 1] if idx_dd <= -5 else []
    keep = ['code', 'name', 'mkt', 'sector', 'industry', 'stage', 'grade', 'track', 'retPre', 'ddPeak', 'retBot', 'fromHi52', 'g50', 'newhigh20']
    L = [{'region': region, 'type': 'meta', 'peak': pd.Timestamp(peak_d).strftime('%Y-%m-%d'), 'bottom': pd.Timestamp(bot_d).strftime('%Y-%m-%d'),
          'idxDd': rnd(idx_dd), 'idxUp': rnd(idx_up), 'verdict': verdict, 'k': k, 'nNewHigh': len(nh),
          'nhOutsideOld': sum(1 for r in nh if r['code'] not in oldc)}]
    for i, r in enumerate(old):
        L.append(dict({x: r.get(x) for x in keep}, region=region, type='old', rank=i + 1))
    for i, r in enumerate(new):
        L.append(dict({x: r.get(x) for x in keep}, region=region, type='new', rank=i + 1, wasOld=int(r['code'] in oldc)))
    # 업종
    S = []
    for level in ('sector', 'industry'):
        groups = {}
        for r in rows:
            key = r.get(level)
            if key:
                groups.setdefault(key, []).append(r)
        recs = []
        for key, rs in groups.items():
            if len(rs) < 3:
                continue
            recs.append({'region': region, 'level': level, 'name': key, 'ko': SECTOR_KO.get(key, key) if level == 'sector' else key,
                         'sector': rs[0].get('sector'), 'n': len(rs),
                         'retBot': rnd(median([r.get('retBot') for r in rs])), 'ret6Peak': rnd(median([r.get('ret6Peak') for r in rs])),
                         'r6m': rnd(median([r.get('r6m') for r in rs])), 'nh': sum(1 for r in rs if r.get('newhigh20') == 1),
                         'above50': rnd(sum(1 for r in rs if (r.get('g50') or -1) > 0) / len(rs) * 100, 0),
                         'qrg': rnd(median([r.get('qrg') for r in rs])), 'shareA': rnd(sum(1 for r in rs if r.get('grade') == 'A') / len(rs) * 100, 0),
                         'leaders': ', '.join(r['name'] for r in sorted(rs, key=lambda r: -(r.get('retBot') or -999))[:3])})
        for key, rk in (('retBot', 'rankNow'), ('ret6Peak', 'rankPeak')):
            for i, x in enumerate(sorted(recs, key=lambda x: -(x.get(key) if x.get(key) is not None else -999))):
                x[rk] = i + 1
        S.extend(sorted(recs, key=lambda x: x['rankNow']))
    return L, S


def main():
    os.makedirs(OUT, exist_ok=True)
    u = universe()
    D_cache, allrows, summ = {}, [], {}
    for mkt in MKTS:
        if not u.get(mkt):
            log(mkt, 'empty universe, skip')
            continue
        rows = run_market(mkt, u[mkt], D_cache)
        allrows.extend(rows)
    by = {m: [r for r in allrows if r['mkt'] == m] for m in MKTS}
    if len(by['KOSPI']) < 60 or len(by['NDX']) < 60:
        log('too few rows, not writing', {m: len(v) for m, v in by.items()})
        json.dump({'ok': False, 'at': dt.datetime.utcnow().isoformat() + 'Z', 'log': LOG[-80:]},
                  open(os.path.join(OUT, 'meta.json'), 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
        sys.exit(1)
    IX = download(['^KS11', '^KQ11', '^IXIC'], '2y', '1d')
    leaders, sectors = [], []
    for region, ms in (('KR', ['KOSPI', 'KOSDAQ']), ('US', ['NDX', 'NGX'])):
        rs = [r for r in allrows if r['mkt'] in ms]
        L, S = leaders_and_sectors(region, rs, D_cache, IX)
        leaders += L
        sectors += S
    # 차트 시리즈: 제외 아닌 종목 + 옛 주도주 + 참고 종목
    pick = {r['code'] for r in allrows if r['stage'] != '제외'} | {x['code'] for x in leaders if x.get('type') in ('old', 'new')}
    for m, ex in EXTRA.items():
        pick |= set(ex)
    series = []
    for code in pick:
        if code in D_cache:
            series += series_of(code, D_cache)
    code_text = open(__file__, encoding='utf-8').read()
    meta_code = [{'label': 'roll_build.py', 'value': code_text, 'type': 'code', 'lang': 'python'},
                 {'label': '기준', 'value': 'Yahoo Finance (yfinance %s), %s' % (yf.__version__, max(r['asof'] for r in allrows))}]
    order = ['mkt', 'code', 'name', 'stage', 'why', 'track', 'grade', 'cust', 'cash', 'moat', 'sale', 'tN', 't',
             'close', 'g50', 'g150', 'g200', 'ma50_150', 'ma150_200', 's200_1m', 's200_3mago', 'gc_recent', 'fromLo52', 'fromHi52',
             'fromHi3y', 'fromHi5y', 'newhigh20', 'r3m', 'r6m', 'breakout', 'volx', 'turnover20', 'nd',
             'sector', 'industry', 'fin', 'mcap', 'qrg', 'revCAGR3', 'gm', 'gm2y', 'ebitda', 'netDebt', 'nde', 'fcf', 'runway',
             'roic', 'wacc', 'coe', 'evaSpread', 'evaPos', 'evaN', 'roe', 'evE', 'per', 'ageY', 'retPre', 'ret6Peak', 'ddPeak', 'retBot',
             'medR6', 'medEv', 'asof', 'src']
    out_rows = []
    for r in allrows:
        o = {k: r.get(k) for k in order}
        o['t'] = json.dumps(o['t'])
        o['roic'] = json.dumps(o['roic'] or [])
        o['mcap'] = rnd((o['mcap'] or 0) / (1e8 if REGION[r['mkt']] == 'KR' else 1e6), 0) if o['mcap'] else None
        out_rows.append(o)
    json.dump({'rows': out_rows, 'meta': meta_code}, open(os.path.join(OUT, 'scan.json'), 'w', encoding='utf-8'), ensure_ascii=False)
    json.dump({'rows': sectors, 'meta': meta_code[1:]}, open(os.path.join(OUT, 'sectors.json'), 'w', encoding='utf-8'), ensure_ascii=False)
    json.dump({'rows': leaders, 'meta': meta_code[1:]}, open(os.path.join(OUT, 'leaders.json'), 'w', encoding='utf-8'), ensure_ascii=False)
    json.dump(series, open(os.path.join(OUT, 'stock_series.json'), 'w', encoding='utf-8'), ensure_ascii=False)
    json.dump(u, open(os.path.join(OUT, 'universe_used.json'), 'w', encoding='utf-8'), ensure_ascii=False)
    for old in ('kospi_scan.json', 'nasdaq_scan.json'):
        try:
            os.remove(os.path.join(OUT, old))
        except Exception:
            pass
    # 지수 월말 (정치사이클 타임라인용)
    try:
        ix = download(['^KS11', '^KQ11'], '4y', '1mo')
        merged = {}
        for t, key in (('^KS11', 'kospi'), ('^KQ11', 'kosdaq')):
            for x, c in zip(ix[t].index, ix[t]['Close'].values):
                ym = pd.Timestamp(x).strftime('%Y-%m')
                if ym >= '2024-01':
                    merged.setdefault(ym, {'type': 'idx', 'date': ym})[key] = round(float(c))
        json.dump(sorted(merged.values(), key=lambda r: r['date']), open(os.path.join(OUT, 'index_monthly.json'), 'w', encoding='utf-8'))
    except Exception as e:
        log('index fail', e)
    # 핵심 시세 일봉 (바뀐 것 탭의 1주·1달·분기 비교표용, 최근 2년)
    try:
        MK = [('kospi', '^KS11', '코스피', ''), ('kosdaq', '^KQ11', '코스닥', ''), ('spx', '^GSPC', 'S&P 500', ''),
              ('ndx', '^IXIC', '나스닥 종합', ''), ('dow', '^DJI', '다우존스', ''), ('sox', '^SOX', '필라델피아 반도체', ''),
              ('vix', '^VIX', 'VIX', ''), ('usdkrw', 'KRW=X', '원/달러', '원'), ('dxy', 'DX-Y.NYB', '달러인덱스', ''),
              ('us10y', '^TNX', '미 국채 10년', '%'), ('gold', 'GC=F', '금 선물', '달러'), ('wti', 'CL=F', 'WTI 선물', '달러'),
              ('brent', 'BZ=F', '브렌트 선물', '달러'), ('btc', 'BTC-USD', '비트코인', '달러')]
        H = download([t for _, t, _, _ in MK], '2y', '1d')
        mrows = []
        for key, t, label, unit in MK:
            d = H.get(t)
            if d is None or not len(d):
                continue
            pts = [[pd.Timestamp(x).strftime('%Y-%m-%d'), round(float(c), 2)] for x, c in zip(d.index, d['Close'].values)]
            mrows.append({'key': key, 'ticker': t, 'label': label, 'unit': unit, 'last': pts[-1][0], 'pts': json.dumps(pts)})
        json.dump({'rows': mrows}, open(os.path.join(OUT, 'markets.json'), 'w', encoding='utf-8'), ensure_ascii=False)
    except Exception as e:
        log('markets fail', e)
    from collections import Counter
    for m in MKTS:
        rs = by[m]
        if not rs:
            continue
        cnt = Counter(r['stage'] for r in rs)
        top = [{k: r[k] for k in ('code', 'name', 'stage', 'grade', 'track', 'tN')} for r in rs if r['stage'] in ('초입', '상승추세', '턴어라운드', '관찰')]
        top.sort(key=lambda c: (['초입', '상승추세', '턴어라운드', '관찰'].index(c['stage']), c['grade'], -c['tN']))
        summ[m] = {'label': LABEL[m], 'n': len(rs), 'median_r6m': rs[0].get('medR6'), 'count': dict(cnt), 'list': top,
                   'grades': dict(Counter(r['grade'] for r in rs)), 'asof': max(r['asof'] for r in rs)}
    meta = {'ok': True, 'version': 2, 'at': dt.datetime.utcnow().isoformat() + 'Z', 'source': 'Yahoo Finance (yfinance %s)' % yf.__version__,
            'summary': summ, 'leaders': [x for x in leaders if x['type'] == 'meta'], 'log': LOG[-60:]}
    json.dump(meta, open(os.path.join(OUT, 'meta.json'), 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    log('done', {m: summ.get(m, {}).get('count') for m in MKTS})


if __name__ == '__main__':
    main()
