"""경제공부 대시보드 종목 재롤링 (GitHub Actions에서 매일 실행)

코스피 시총 상위 보통주 약 100 + 나스닥100 종목의 추세·재무 지표를 야후 파이낸스로 계산해
data/ 폴더에 JSON으로 저장한다. 판정 규칙은 대시보드 런북의 roll.py(=페이지 kr_roll/us_roll)와 같다.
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
UA = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36'}
LOG = []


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


# ---------------------------------------------------------------- 종목 목록
def universe():
    u = json.load(open('universe.json', encoding='utf-8'))
    # 나스닥100: 위키피디아 구성종목 표로 갱신(실패하면 저장된 목록)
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
                    u['US'] = us
                    log('US universe from wikipedia', len(us))
                    break
    except Exception as e:
        log('US universe refresh failed, using saved list:', e)
    # 코스피: FinanceDataReader(KRX) 시가총액 상위 보통주 100으로 갱신(실패하면 저장된 목록)
    try:
        import FinanceDataReader as fdr
        df = fdr.StockListing('KOSPI')
        cc = 'Code' if 'Code' in df.columns else 'Symbol'
        mc = 'Marcap' if 'Marcap' in df.columns else None
        if mc:
            df = df.sort_values(mc, ascending=False)
            df = df[~df['Name'].str.contains(r'(우|우B|우C|\(전환\))$', regex=True)]
            df = df[df[cc].astype(str).str.endswith('0')]
            df = df[pd.to_numeric(df[mc], errors='coerce') > 0]
            kr = [[str(r[cc]).zfill(6), str(r['Name'])] for _, r in df.head(100).iterrows()]
            top10 = [c for c, _ in kr[:10]]
            if len(kr) >= 90 and '005930' in top10 and '000660' in top10:
                u['KR'] = kr
                log('KR universe from KRX', len(kr))
            else:
                log('KR universe from KRX failed sanity check, using saved list', top10)
    except Exception as e:
        log('KR universe refresh failed, using saved list:', e)
    return u


# ---------------------------------------------------------------- 가격
def download(tickers, period, interval):
    out = {}
    days = {'2y': 760, '6y': 2200, '4y': 1480}[period]
    end = (dt.datetime.utcnow() + dt.timedelta(days=2)).strftime('%Y-%m-%d')
    start = (dt.datetime.utcnow() - dt.timedelta(days=days)).strftime('%Y-%m-%d')
    for i in range(0, len(tickers), 40):
        chunk = tickers[i:i + 40]
        for attempt in range(3):
            try:
                df = yf.download(chunk, start=start, end=end, interval=interval, auto_adjust=True, group_by='ticker',
                                 progress=False, threads=True)
                break
            except Exception as e:
                log('download retry', attempt, e)
                time.sleep(10 * (attempt + 1))
        else:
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
    mh = m['High'].astype(float).values if m is not None and len(m) else np.array([])
    for key, n in (('fromHi3y', 36), ('fromHi5y', 60)):
        hh = max(np.nanmax(mh[-n:]) if len(mh) else hi52, hi52)
        r[key] = rnd((close / hh - 1) * 100)
    r['r3m'] = rnd((close / c[-64] - 1) * 100) if nd > 64 else None
    r['r6m'] = rnd((close / c[-127] - 1) * 100) if nd > 127 else None
    r['breakout'] = int(nd > 131 and close >= np.nanmax(c[-131:-10]))
    r['volx'] = rnd(np.nanmean(v[-10:]) / np.nanmean(v[-50:]), 2) if nd >= 50 and np.nanmean(v[-50:]) > 0 else None
    r['nd'] = nd
    r['asof'] = pd.Timestamp(d.index[-1]).strftime('%Y-%m-%d')
    return r, ma


# ---------------------------------------------------------------- 재무
def row_of(df, names):
    if df is None or not hasattr(df, 'index') or df.empty:
        return None
    for nme in names:
        if nme in df.index:
            return df.loc[nme]
    return None


def fund(t, kr, close):
    unit = 1e8 if kr else 1e6
    f = dict(opGrowth=None, roe=None, debt=None, fin=0, per=None, ttmOP_eok=None, fyOP_eok=None, avgOP_eok=None)
    if not kr:
        f.update(peg=None, fpe=None, opm=None)
    tk = yf.Ticker(t)
    for attempt in range(3):
        try:
            q = tk.quarterly_income_stmt
            a = tk.income_stmt
            info = tk.info or {}
            bs = tk.quarterly_balance_sheet if kr else None
            break
        except Exception as e:
            log('fund retry', t, attempt, e)
            time.sleep(8 * (attempt + 1))
    else:
        return f
    OPN = ['Operating Income', 'Total Operating Income As Reported', 'EBIT']
    qo = row_of(q, OPN)
    ao = row_of(a, OPN)
    ttm = None
    if qo is not None:
        qv = [x for x in qo.values[:4] if x is not None and not pd.isna(x)]
        if len(qv) == 4:
            ttm = float(sum(qv))
    av = [float(x) for x in (ao.values if ao is not None else []) if x is not None and not pd.isna(x)]
    fy = None
    if av:
        fy = av[0]
        if ttm is not None and abs(ttm - fy) < 1 and len(av) > 1:
            fy = av[1]
    f['ttmOP_eok'] = rnd(ttm / unit, 0) if ttm is not None else None
    f['fyOP_eok'] = rnd(fy / unit, 0) if fy is not None else None
    f['avgOP_eok'] = rnd(sum(av) / len(av) / unit, 0) if av else None
    if ttm is not None and fy:
        f['opGrowth'] = rnd((ttm - fy) / abs(fy) * 100)
    roe = info.get('returnOnEquity')
    f['roe'] = rnd(roe * 100) if roe is not None else None
    if kr:
        tl = row_of(bs, ['Total Liabilities Net Minority Interest', 'Total Liabilities'])
        eq = row_of(bs, ['Stockholders Equity', 'Common Stock Equity', 'Total Equity Gross Minority Interest'])
        try:
            if tl is not None and eq is not None and float(eq.values[0]) > 0:
                f['debt'] = rnd(float(tl.values[0]) / float(eq.values[0]) * 100)
        except Exception:
            pass
        f['fin'] = int(f['debt'] is not None and f['debt'] > 400)
        eps = info.get('trailingEps')
        if not eps:
            qe = row_of(q, ['Diluted EPS', 'Basic EPS'])
            if qe is not None:
                ev = [float(x) for x in qe.values[:4] if x is not None and not pd.isna(x)]
                if len(ev) == 4:
                    eps = sum(ev)
        if not eps:
            ni = row_of(q, ['Net Income Common Stockholders', 'Net Income'])
            sh = info.get('sharesOutstanding')
            if ni is not None and sh:
                nv = [float(x) for x in ni.values[:4] if x is not None and not pd.isna(x)]
                if len(nv) == 4:
                    eps = sum(nv) / sh
        if not eps and info.get('trailingPE'):
            f['per'] = rnd(info.get('trailingPE'))
        else:
            f['per'] = rnd(close / eps) if eps else None
    else:
        de = info.get('debtToEquity')
        f['debt'] = rnd(de) if de is not None else None
        f['per'] = rnd(info.get('trailingPE'))
        f['peg'] = rnd(info.get('trailingPegRatio') or info.get('pegRatio'))
        f['fpe'] = rnd(info.get('forwardPE'))
        om = info.get('operatingMargins')
        f['opm'] = rnd(om * 100) if om is not None else None
    return f


# ---------------------------------------------------------------- 판정 (런북 roll.py와 같음)
def classify(rows, mkt):
    r6 = [r['r6m'] for r in rows if r.get('r6m') is not None]
    med = statistics.median(r6) if r6 else 0
    out = []
    for r in rows:
        g = r.get
        T = {
            'p50': (g('g50') if g('g50') is not None else -1) > 0,
            'a50_150': r.get('ma50_150') == 1,
            'a150_200': r.get('ma150_200') == 1,
            'up200': (g('s200_1m') if g('s200_1m') is not None else -1) > 0,
            'lo30': (g('fromLo52') or 0) >= 30,
            'hi25': (g('fromHi52') if g('fromHi52') is not None else -99) >= -25,
            'rs': (g('r6m') if g('r6m') is not None else -999) > med,
        }
        tN = sum(T.values())
        h5, h52 = g('fromHi5y'), g('fromHi52')
        long_ok = not (h5 is not None and h5 < -30 and (h52 is None or h5 < h52 - 5))
        fin = r.get('fin') == 1
        per, peg, opg = g('per'), g('peg'), g('opGrowth')
        F = {
            'opG': opg is not None and opg > 0 and (g('fyOP_eok') or 0) > 0,
            'opAvg': g('ttmOP_eok') is not None and g('avgOP_eok') is not None and g('avgOP_eok') > 0 and g('ttmOP_eok') >= g('avgOP_eok') * 1.1,
            'roe': (g('roe') or 0) >= (12 if mkt == 'KR' else 15),
            'debt': (fin or (g('debt') is not None and g('debt') <= 200)) if mkt == 'KR' else (g('debt') is not None and g('debt') <= 150),
            'per': ((per is not None and 0 < per <= 25) or (per is not None and 0 < per <= 40 and (opg or 0) >= per)) if mkt == 'KR'
            else ((per is not None and 0 < per <= 30) or (peg is not None and 0 < peg <= 1.5)),
        }
        fN = sum(F.values())
        grade = 'A' if fN >= 4 else ('B' if fN == 3 else 'C')
        early = all(T.values()) and ((g('s200_3mago') is not None and g('s200_3mago') <= 1.0) or g('gc_recent') == 1)
        hot = (g('g50') or 0) > 15
        if (g('nd') or 999) < 250:
            stage, why = '제외', '상장 1년 미만'
        elif not long_ok:
            stage, why = '제외', '5년 고점 대비 %d%%' % round(h5)
        elif all(T.values()):
            stage = '초입' if early and not hot else '상승추세'
            why = ('50일선 대비 +%d%% 과열' % round(g('g50'))) if hot else ''
        elif tN >= 5 and (h52 if h52 is not None else -99) >= -30:
            stage, why = '관찰', '미충족: ' + ','.join(k for k, v in T.items() if not v)
        else:
            stage, why = '제외', '추세 %d/7' % tN
        out.append(dict(code=r['code'], name=r['name'], stage=stage, grade=grade, tN=tN, fN=fN, why=why))
    return out, med


# ---------------------------------------------------------------- 실행
def run_market(mkt, lst, extra_codes):
    kr = mkt == 'KR'
    yt = {(c + '.KS' if kr else c): (c, nm) for c, nm in lst}
    tick = list(yt)
    log(mkt, 'tickers', len(tick))
    D = download(tick, '2y', '1d')
    M = download(tick, '6y', '1mo')
    rows, mas = [], {}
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
            r.update(fund(t, kr, r['close']))
        except Exception as e:
            log('fund fail', t, e)
        r['code'], r['name'] = code, nm
        r['src'] = 'https://finance.yahoo.com/quote/%s/' % t
        rows.append(r)
        mas[code] = (D[t], ma, M.get(t))
        time.sleep(0.6)
        if i % 20 == 0:
            log(mkt, i, '/', len(tick))
    order = ['code', 'name', 'close', 'g50', 'g150', 'g200', 'ma50_150', 'ma150_200', 's200_1m', 's200_3mago', 'gc_recent',
             'fromLo52', 'fromHi52', 'fromHi3y', 'fromHi5y', 'r3m', 'r6m', 'breakout', 'volx', 'opGrowth', 'roe', 'debt',
             'fin', 'per', 'ttmOP_eok', 'fyOP_eok', 'avgOP_eok'] + ([] if kr else ['peg', 'fpe', 'opm']) + ['nd', 'asof', 'src']
    rows = [{k: r.get(k) for k in order} for r in rows]
    cls, med = classify(rows, mkt)
    series = []
    pick = {c['code'] for c in cls if c['stage'] != '제외'} | set(extra_codes)
    for code in pick:
        if code not in mas:
            continue
        d, ma, m = mas[code]
        idx = [pd.Timestamp(x).strftime('%Y-%m-%d') for x in d.index]
        n = len(idx)
        start = max(0, n - 126)
        step = 2 if kr else 3
        pts = []
        for j in range(start, n, step):
            def v(a):
                x = a[j]
                return None if np.isnan(x) else round(float(x), 2)
            pts.append([idx[j], round(float(d['Close'].values[j]), 2), v(ma[50]), v(ma[150]), v(ma[200])])
        if pts and pts[-1][0] != idx[-1]:
            j = n - 1
            pts.append([idx[j], round(float(d['Close'].values[j]), 2), round(float(ma[50][j]), 2),
                        None if np.isnan(ma[150][j]) else round(float(ma[150][j]), 2), None if np.isnan(ma[200][j]) else round(float(ma[200][j]), 2)])
        series.append({'code': code, 'kind': 'D', 'pts': json.dumps(pts)})
        if m is not None and len(m):
            mp = [[pd.Timestamp(x).strftime('%Y-%m'), round(float(c), 2)] for x, c in zip(m.index[-60:], m['Close'].values[-60:]) if not pd.isna(c)]
            series.append({'code': code, 'kind': 'M', 'pts': json.dumps(mp)})
    return rows, cls, med, series


def main():
    os.makedirs(OUT, exist_ok=True)
    u = universe()
    kr_rows, kr_cls, kr_med, kr_ser = run_market('KR', u['KR'], ['005930', '000660', '011200'])
    us_rows, us_cls, us_med, us_ser = run_market('US', u['US'], ['NVDA'])
    if len(kr_rows) < 60 or len(us_rows) < 60:
        log('too few rows, not writing', len(kr_rows), len(us_rows))
        json.dump({'ok': False, 'at': dt.datetime.utcnow().isoformat() + 'Z', 'log': LOG[-80:]},
                  open(os.path.join(OUT, 'meta.json'), 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
        sys.exit(1)
    json.dump(kr_rows, open(os.path.join(OUT, 'kospi_scan.json'), 'w', encoding='utf-8'), ensure_ascii=False)
    json.dump(us_rows, open(os.path.join(OUT, 'nasdaq_scan.json'), 'w', encoding='utf-8'), ensure_ascii=False)
    json.dump(kr_ser + us_ser, open(os.path.join(OUT, 'stock_series.json'), 'w', encoding='utf-8'), ensure_ascii=False)
    # 지수 월말 (정치사이클 타임라인용)
    try:
        ix = download(['^KS11', '^KQ11'], '4y', '1mo')
        idx = []
        for t, key in (('^KS11', 'kospi'), ('^KQ11', 'kosdaq')):
            for x, c in zip(ix[t].index, ix[t]['Close'].values):
                ym = pd.Timestamp(x).strftime('%Y-%m')
                if ym >= '2024-01':
                    idx.append({'date': ym, key: round(float(c))})
        merged = {}
        for r in idx:
            merged.setdefault(r['date'], {'type': 'idx', 'date': r['date']}).update(r)
        json.dump(sorted(merged.values(), key=lambda r: r['date']), open(os.path.join(OUT, 'index_monthly.json'), 'w', encoding='utf-8'))
    except Exception as e:
        log('index fail', e)
    from collections import Counter
    summ = {}
    for mkt, cls, med, rows in (('KR', kr_cls, kr_med, kr_rows), ('US', us_cls, us_med, us_rows)):
        cnt = Counter(c['stage'] for c in cls)
        top = [dict(c) for c in cls if c['stage'] in ('초입', '상승추세', '관찰')]
        top.sort(key=lambda c: (['초입', '상승추세', '관찰'].index(c['stage']), -c['fN'], -c['tN']))
        summ[mkt] = {'n': len(rows), 'median_r6m': round(med, 1), 'count': dict(cnt), 'list': top,
                     'asof': max(r['asof'] for r in rows)}
    meta = {'ok': True, 'at': dt.datetime.utcnow().isoformat() + 'Z', 'source': 'Yahoo Finance (yfinance %s)' % yf.__version__,
            'summary': summ, 'log': LOG[-60:]}
    json.dump(meta, open(os.path.join(OUT, 'meta.json'), 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    log('done', summ['KR']['count'], summ['US']['count'])


if __name__ == '__main__':
    main()
