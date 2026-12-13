#!/usr/bin/env python3
"""只抓行情，不含任何持仓数量或金额。

读 watchlist.json（要抓的代码），写 market.json（结构与看板 data.json 的行情部分一致，
看板“台账 → 同步与备份 → 导入，只更新行情”可以直接吃这个文件）。

每一项按顺序试多个数据源，全部失败就保留 market.json 里的旧值。
运行结束打印数据源诊断表；在 GitHub Actions 里用 --summary "$GITHUB_STEP_SUMMARY" 写进运行摘要。

数据源顺序（境外服务器上东方财富偶尔被拦，所以都有备用）：
  场内 ETF 价格      腾讯行情 → 雅虎 → 东方财富(akshare)
  QDII 溢价          东方财富实时 IOPV(akshare) → 价格 ÷ 天天基金估值/最新净值 − 1（估算）
  沪深300/黄金阶梯    腾讯日K → 雅虎 → 东方财富(akshare)
  理想汽车港股价      腾讯港股 → 雅虎 → 东方财富(akshare)
  港币兑人民币        雅虎 → open.er-api.com → akshare
  沪深300 估值        乐咕乐股/中证(akshare)
  日经225 估值        日经指数官网
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import threading
import time
from typing import Any, Callable, Optional

try:
    import requests
except ImportError:  # pragma: no cover
    requests = None
try:
    import akshare as ak  # type: ignore
except Exception:  # noqa: BLE001
    ak = None

TZ = dt.timezone(dt.timedelta(hours=8))
HERE = os.path.dirname(os.path.abspath(__file__))
NET_TIMEOUT = int(os.environ.get("MKT_NET_TIMEOUT", "20"))
TOTAL_BUDGET = int(os.environ.get("MKT_TOTAL_BUDGET", "480"))
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"}
_START = time.monotonic()
DIAG: list[dict] = []


def now_iso() -> str:
    return dt.datetime.now(TZ).replace(microsecond=0).isoformat()


def today() -> str:
    return dt.datetime.now(TZ).strftime("%Y-%m-%d")


def to_float(v: Any) -> Optional[float]:
    try:
        f = float(v)
        return None if f != f else f
    except (TypeError, ValueError):
        return None


def diag(item: str, source: str, ok: bool, note: str = "") -> None:
    DIAG.append({"item": item, "source": source, "ok": ok, "note": note[:120]})
    print(("  OK   " if ok else "  FAIL ") + f"{item} ← {source} {note[:120]}", flush=True)


def guarded(fn: Callable[[], Any], timeout: int = NET_TIMEOUT) -> tuple[Any, str]:
    """后台守护线程执行；返回 (值, 错误说明)。超时/异常/超预算都返回 None。"""
    left = TOTAL_BUDGET - (time.monotonic() - _START)
    if left <= 0:
        return None, "超出总时长预算"
    box: dict[str, Any] = {}

    def _t():
        try:
            box["v"] = fn()
        except Exception as e:  # noqa: BLE001
            box["e"] = f"{type(e).__name__}: {e}"

    t = threading.Thread(target=_t, daemon=True)
    t.start()
    t.join(min(timeout, left))
    if t.is_alive():
        return None, f"超时 {int(min(timeout, left))}s"
    if "e" in box:
        return None, box["e"]
    return box.get("v"), ""


def first_ok(item: str, attempts: list[tuple[str, Callable[[], Any]]], timeout: int = NET_TIMEOUT) -> Optional[Any]:
    for name, fn in attempts:
        v, err = guarded(fn, timeout)
        if v is not None:
            diag(item, name, True)
            return v
        diag(item, name, False, err or "无数据")
    return None


def get(url: str, **kw) -> "requests.Response":
    if requests is None:
        raise RuntimeError("未安装 requests")
    headers = dict(UA)
    headers.update(kw.pop("headers", {}) or {})
    r = requests.get(url, headers=headers, timeout=kw.pop("timeout", NET_TIMEOUT), **kw)
    r.raise_for_status()
    return r


# ---------------- 代码换算 ----------------
def cn_prefix(code: str, kind: str = "etf") -> str:
    if kind == "index":
        return "sz" + code if code.startswith("399") else "sh" + code
    return "sh" + code if code[0] in "56" else "sz" + code


def yahoo_symbol(code: str, kind: str = "etf") -> str:
    return code + (".SS" if cn_prefix(code, kind).startswith("sh") else ".SZ")


# ---------------- 腾讯 ----------------
def tencent_quotes(symbols: list[str]) -> dict:
    r = get("https://qt.gtimg.cn/q=" + ",".join(symbols), headers={"Referer": "https://gu.qq.com/"})
    text = r.content.decode("gbk", errors="ignore")
    out = {}
    for m in re.finditer(r'v_([a-z]{2}\w+)="([^"]*)"', text):
        f = m.group(2).split("~")
        if len(f) > 30 and to_float(f[3]):
            t = f[30]
            date = f"{t[0:4]}-{t[4:6]}-{t[6:8]}" if re.match(r"\d{8}", t) else (t[:10].replace("/", "-") if t else today())
            q = {"price": to_float(f[3]), "prev_close": to_float(f[4]), "date": date}
            if len(f) > 81 and "ETF" in f:  # 场内基金：77=溢价%，78=IOPV，81=最新净值
                q.update(premium=to_float(f[77]), iopv=to_float(f[78]), nav=to_float(f[81]))
            out[m.group(1)] = q
    if not out:
        raise ValueError("腾讯行情返回为空")
    return out


def tencent_kline(sym: str, n: int = 320) -> list[tuple[str, float, float]]:
    r = get(f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={sym},day,,,{n},qfq", headers={"Referer": "https://gu.qq.com/"})
    j = r.json()
    node = (j.get("data") or {}).get(sym) or {}
    rows = node.get("qfqday") or node.get("day") or []
    out = [(row[0], float(row[2]), float(row[3])) for row in rows if len(row) >= 4]
    if len(out) < 30:
        raise ValueError(f"日K 只有 {len(out)} 条")
    return out


# ---------------- 雅虎 ----------------
def yahoo_chart(ysym: str, rng: str = "1y") -> list[tuple[str, float, float]]:
    r = get(f"https://query1.finance.yahoo.com/v8/finance/chart/{ysym}?range={rng}&interval=1d")
    res = r.json()["chart"]["result"][0]
    ts = res.get("timestamp") or []
    q = res["indicators"]["quote"][0]
    out = []
    for i, t in enumerate(ts):
        c, h = q["close"][i], q["high"][i]
        if c is None:
            continue
        out.append((dt.datetime.fromtimestamp(t, TZ).strftime("%Y-%m-%d"), float(c), float(h if h is not None else c)))
    if not out:
        raise ValueError("雅虎返回为空")
    return out


# ---------------- 东方财富（akshare） ----------------
_SPOT: dict = {}


def em_spot() -> dict:
    """场内基金实时行情表：代码 → 最新价、IOPV、溢价率。"""
    if _SPOT:
        return _SPOT
    if ak is None:
        raise RuntimeError("未安装 akshare")
    df = ak.fund_etf_spot_em()
    for _, row in df.iterrows():
        code = str(row.get("代码", "")).strip()
        price = to_float(row.get("最新价"))
        iopv = to_float(row.get("IOPV实时估值"))
        prem = None
        if price and iopv:
            prem = round((price / iopv - 1) * 100, 3)
        elif to_float(row.get("基金折价率")) is not None:
            prem = round(-to_float(row.get("基金折价率")), 3)
        dstr = str(row.get("数据日期") or row.get("更新时间") or today())[:10]
        _SPOT[code] = {"price": price, "premium": prem, "date": dstr}
    if not _SPOT:
        raise ValueError("东方财富行情表为空")
    return _SPOT


def em_hist(code: str, index: bool = False) -> list[tuple[str, float, float]]:
    if ak is None:
        raise RuntimeError("未安装 akshare")
    end = dt.datetime.now(TZ).date()
    start = end - dt.timedelta(days=400)
    if index:
        fn = getattr(ak, "index_zh_a_hist", None)
        df = fn(symbol=code, period="daily", start_date=start.strftime("%Y%m%d"), end_date=end.strftime("%Y%m%d")) if fn else \
            ak.index_zh_hist_em(symbol=code, start_date=start.strftime("%Y%m%d"), end_date=end.strftime("%Y%m%d"))
    else:
        df = ak.fund_etf_hist_em(symbol=code, period="daily", start_date=start.strftime("%Y%m%d"), end_date=end.strftime("%Y%m%d"), adjust="")
    return [(str(r["日期"])[:10], float(r["收盘"]), float(r["最高"])) for _, r in df.iterrows()]


def fundgz(code: str) -> dict:
    """天天基金：盘中估值 gsz / 最新净值 dwjz。"""
    r = get(f"https://fundgz.1234567.com.cn/js/{code}.js?rt={int(time.time())}", headers={"Referer": "https://fund.eastmoney.com/"})
    m = re.search(r"jsonpgz\((\{.*\})\)", r.text)
    if not m:
        raise ValueError("天天基金无数据")
    return json.loads(m.group(1))


# ---------------- 各项 ----------------
def last_price_from_hist(h: list[tuple[str, float, float]]) -> dict:
    d, c, _ = h[-1]
    return {"price": c, "date": d}


def summarize(h: list[tuple[str, float, float]]) -> dict:
    window = h[-250:]
    hi_i = max(range(len(window)), key=lambda i: window[i][2])
    last = window[-1]
    month_ago = window[-22][1] if len(window) >= 22 else window[0][1]
    return {
        "current": round(last[1], 4),
        "high_52w": round(window[hi_i][2], 4),
        "high_52w_date": window[hi_i][0],
        "month_change_pct": round((last[1] / month_ago - 1) * 100, 2),
        "as_of": last[0],
    }


def fetch_etf_prices(codes: list[str]) -> dict:
    out: dict = {}
    syms = [cn_prefix(c) for c in codes]
    tq, err = guarded(lambda: tencent_quotes(syms))
    for c, s in zip(codes, syms):
        if tq and s in tq:
            out[c] = dict(tq[s], source="腾讯行情")
            diag(f"{c} 价格", "腾讯行情", True)
            continue
        if tq is None:
            diag(f"{c} 价格", "腾讯行情", False, err)
        v = first_ok(f"{c} 价格", [
            ("雅虎", lambda c=c: last_price_from_hist(yahoo_chart(yahoo_symbol(c), "5d"))),
            ("东方财富", lambda c=c: (lambda s: {"price": s[c]["price"], "date": s[c]["date"]} if c in s and s[c]["price"] else None)(em_spot())),
        ])
        if v:
            out[c] = dict(v, source="雅虎/东方财富")
    return out


def sina_nav(code: str) -> tuple[float, str]:
    r = get(f"https://hq.sinajs.cn/list=f_{code}", headers={"Referer": "https://finance.sina.com.cn/"})
    m = re.search(r'="([^"]*)"', r.content.decode("gbk", errors="ignore"))
    f = m.group(1).split(",") if m else []
    if len(f) < 5 or not to_float(f[1]):
        raise ValueError("新浪无净值")
    return to_float(f[1]), f[4]


def em_lsjz(code: str) -> tuple[float, str]:
    r = get(f"https://api.fund.eastmoney.com/f10/lsjz?fundCode={code}&pageIndex=1&pageSize=1",
            headers={"Referer": "https://fundf10.eastmoney.com/"})
    row = r.json()["Data"]["LSJZList"][0]
    return float(row["DWJZ"]), row["FSRQ"]


def em_iopv(codes: list[str]) -> dict:
    secids = ",".join(("1." if c[0] in "56" else "0.") + c for c in codes)
    r = get(f"https://push2.eastmoney.com/api/qt/ulist.np/get?fltt=2&secids={secids}&fields=f12,f2,f441",
            headers={"Referer": "https://quote.eastmoney.com/"})
    out = {}
    for d in (r.json().get("data") or {}).get("diff") or []:
        p, iopv = to_float(d.get("f2")), to_float(d.get("f441"))
        if p and iopv:
            out[str(d["f12"])] = (p, iopv)
    if not out:
        raise ValueError("东方财富无IOPV")
    return out


def fetch_premiums(codes: list[str], prices: dict) -> dict:
    out: dict = {}
    syms = {c: cn_prefix(c) for c in codes}
    tq, _ = guarded(lambda: tencent_quotes(list(syms.values())))
    emq: dict = {}

    for c in codes:
        def via_tencent(c=c):
            q = (tq or {}).get(syms[c]) or {}
            if q.get("price") and q.get("iopv"):
                return {"premium_pct": round((q["price"] / q["iopv"] - 1) * 100, 2), "basis": f"腾讯 IOPV {q['date']}"}
            return None

        def via_em(c=c):
            if not emq:
                emq.update(em_iopv(codes))
            if c in emq:
                p, iopv = emq[c]
                return {"premium_pct": round((p / iopv - 1) * 100, 2), "basis": "东方财富 IOPV"}
            return None

        def via_nav(fn, label, c=c):
            p = (prices.get(c) or {}).get("price") or ((tq or {}).get(syms[c]) or {}).get("price")
            if not p:
                return None
            nav, d = fn(c)
            return {"premium_pct": round((p / nav - 1) * 100, 2), "basis": f"按 {d} 净值估算（{label}）"}

        def via_fundgz(c=c):
            p = (prices.get(c) or {}).get("price")
            g = fundgz(c)
            ref = to_float(g.get("gsz")) or to_float(g.get("dwjz"))
            if not (p and ref):
                return None
            return {"premium_pct": round((p / ref - 1) * 100, 2), "basis": "按天天基金估值"}

        v = first_ok(f"{c} 溢价", [
            ("腾讯行情IOPV", via_tencent),
            ("东方财富IOPV", via_em),
            ("新浪净值", lambda c=c: via_nav(sina_nav, "新浪", c)),
            ("东方财富净值", lambda c=c: via_nav(em_lsjz, "东方财富", c)),
            ("天天基金", via_fundgz),
        ])
        if v:
            out[c] = v
    return out


def fetch_ladder(item: dict) -> Optional[dict]:
    code, kind = item["symbol"], item.get("kind", "etf")
    sym = cn_prefix(code, kind)
    return first_ok(f"{item['id']} 阶梯行情", [
        ("腾讯日K", lambda: summarize(tencent_kline(sym))),
        ("雅虎", lambda: summarize(yahoo_chart(yahoo_symbol(code, kind), "1y"))),
        ("东方财富", lambda: summarize(em_hist(code, index=(kind == "index")))),
    ], timeout=30)


def fetch_hk(item: dict) -> Optional[dict]:
    code = item["code"]

    def via_tencent():
        q = tencent_quotes(["hk" + code])
        v = q.get("hk" + code)
        return {"price": v["price"], "date": v["date"]} if v else None

    def via_em():
        if ak is None:
            raise RuntimeError("未安装 akshare")
        end = dt.datetime.now(TZ).date()
        df = ak.stock_hk_hist_em(symbol=code, period="daily", start_date=(end - dt.timedelta(days=15)).strftime("%Y%m%d"), end_date=end.strftime("%Y%m%d"), adjust="")
        return {"price": float(df["收盘"].iloc[-1]), "date": str(df["日期"].iloc[-1])[:10]}

    return first_ok(f"{code}.HK 股价", [
        ("腾讯港股", via_tencent),
        ("雅虎", lambda: last_price_from_hist(yahoo_chart(item.get("yahoo") or f"{int(code)}.HK", "5d"))),
        ("东方财富", via_em),
    ])


def fetch_hkdcny() -> Optional[float]:
    def via_er():
        j = get("https://open.er-api.com/v6/latest/HKD").json()
        return to_float((j.get("rates") or {}).get("CNY"))

    def via_ak():
        if ak is None:
            raise RuntimeError("未安装 akshare")
        df = ak.fx_spot_quote()
        row = df[df.iloc[:, 0].astype(str).str.contains("HKD/CNY")]
        return round((to_float(row.iloc[0, 1]) + to_float(row.iloc[0, 2])) / 2, 5) if len(row) else None

    v = first_ok("港币兑人民币", [
        ("雅虎", lambda: round(yahoo_chart("HKDCNY=X", "5d")[-1][1], 5)),
        ("open.er-api.com", via_er),
        ("akshare 外汇", via_ak),
    ])
    return round(v, 5) if v else None


def percentile_of_last(series, years: int = 10) -> Optional[float]:
    vals = [to_float(v) for v in series]
    vals = [v for v in vals if v is not None and v > 0]
    if len(vals) < 50:
        return None
    window = vals[-(years * 245):]
    last = window[-1]
    return round(sum(1 for v in window if v <= last) / len(window) * 100, 1)


def fetch_csi300_val() -> Optional[dict]:
    def via_lg():
        if ak is None:
            raise RuntimeError("未安装 akshare")
        pe = ak.stock_index_pe_lg(symbol="沪深300")
        pb = ak.stock_index_pb_lg(symbol="沪深300")
        out = {
            "pe": round(float(pe["滚动市盈率"].iloc[-1]), 2),
            "pe_percentile": percentile_of_last(pe["滚动市盈率"]),
            "pb": round(float(pb["市净率"].iloc[-1]), 2),
            "pb_percentile": percentile_of_last(pb["市净率"]),
            "data_date": str(pe["日期"].iloc[-1])[:10],
            "source": "乐咕乐股（akshare），近10年分位为脚本计算",
        }
        if out["pe_percentile"] is not None and out["pb_percentile"] is not None:
            out["is_placeholder"] = False
        try:
            fn = getattr(ak, "stock_zh_index_value_csindex", None) or getattr(ak, "index_value_csindex")
            dv = fn(symbol="000300")
            col = "股息率2" if "股息率2" in dv.columns else "股息率1"
            out["dividend_yield_pct"] = round(float(dv[col].iloc[0]), 2)
        except Exception:  # noqa: BLE001
            pass
        return out

    return first_ok("沪深300 估值", [("乐咕乐股/中证", via_lg)], timeout=60)


def fetch_nikkei_val() -> Optional[dict]:
    def via_site():
        html = get("https://indexes.nikkei.co.jp/en/nkave/archives/summary").text
        cats = {}
        for blk in re.split(r'class="measures-category"', html)[1:]:
            t = re.search(r'list=(\w+)"', blk)
            items = re.findall(r'class="label">([^<]+)</span>\s*<span class="value">([^<]+)</span>', blk)
            if t and items:
                cats[t.group(1).lower()] = [(a.strip(), b.strip()) for a, b in items]

        def pick(key: str) -> Optional[float]:
            items = cats.get(key) or []
            pref = [v for a, v in items if "index" in a.lower()] + [v for a, v in items]
            for v in pref:
                f = to_float(v.replace("%", "").replace(",", ""))
                if f is not None:
                    return f
            return None

        per, pbr, dy = pick("per"), pick("pbr"), pick("dividend")
        if per is None or pbr is None:
            raise ValueError(f"未解析到 PER/PBR（找到 {list(cats)}）")
        text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))
        d = re.search(r"([A-Z][a-z]{2})\.? (\d{1,2}), (\d{4})", text)
        try:
            date = dt.datetime.strptime(f"{d.group(1)} {d.group(2)} {d.group(3)}", "%b %d %Y").strftime("%Y-%m-%d")
        except Exception:
            date = today()
        labels = "；".join(f"{k}:{a}" for k in ("per", "pbr") for a, _ in (cats.get(k) or [])[:1])
        return {"pe": per, "pb": pbr, "dividend_yield_pct": dy, "data_date": date,
                "source": f"日经指数官网（{labels}）"}

    return first_ok("日经225 估值", [("日经官网", via_site)])


# ---------------- 主流程 ----------------
def load_json(path: str, default: Any) -> Any:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def empty_market() -> dict:
    return {"kind": "market", "schema_version": 1, "last_updated": None, "assets": [], "off_plan": [],
            "dip_ladders": [], "premium_monitor": {"as_of": None, "items": []}, "valuations": {"items": []}, "diagnostics": []}


def upsert(lst: list, key: str, val: Any, fields: dict) -> dict:
    for x in lst:
        if x.get(key) == val:
            x.update({k: v for k, v in fields.items() if v is not None})
            return x
    x = {key: val}
    x.update({k: v for k, v in fields.items() if v is not None})
    lst.append(x)
    return x


def run(watch: dict, market: dict) -> dict:
    m = market
    for k, v in empty_market().items():
        m.setdefault(k, v)
    changed = 0

    pos_codes = [p["code"] for p in watch.get("etf_positions", [])]
    prem_codes = list(watch.get("premium", []))
    print("· 场内 ETF 价格", flush=True)
    prices = fetch_etf_prices(list(dict.fromkeys(pos_codes + prem_codes)))
    for p in watch.get("etf_positions", []):
        pr = prices.get(p["code"])
        if not pr:
            continue
        asset = upsert(m["assets"], "id", p["asset_id"], {})
        asset.setdefault("positions", [])
        upsert(asset["positions"], "code", p["code"], {"price": pr["price"], "price_date": pr["date"], "source": pr.get("source")})
        changed += 1

    print("· QDII 溢价", flush=True)
    prem = fetch_premiums(prem_codes, prices)
    if prem:
        m["premium_monitor"]["as_of"] = dt.datetime.now(TZ).strftime("%Y-%m-%d %H:%M")
    for c, v in prem.items():
        upsert(m["premium_monitor"]["items"], "code", c, v)
        changed += 1

    print("· 逢跌阶梯", flush=True)
    for it in watch.get("ladders", []):
        v = fetch_ladder(it)
        if v:
            upsert(m["dip_ladders"], "id", it["id"], v)
            changed += 1

    print("· 港股与汇率", flush=True)
    fx = fetch_hkdcny()
    for it in watch.get("hk", []):
        v = fetch_hk(it)
        fields = {"hkdcny": fx}
        if v:
            fields.update({"price_hkd": v["price"], "price_date": v["date"]})
        if v or fx:
            upsert(m["off_plan"], "id", it["id"], fields)
            changed += 1

    print("· 估值", flush=True)
    vals = watch.get("valuations", [])
    if "csi300" in vals:
        v = fetch_csi300_val()
        if v:
            upsert(m["valuations"]["items"], "id", "csi300", v); changed += 1
    if "nikkei225" in vals:
        v = fetch_nikkei_val()
        if v:
            upsert(m["valuations"]["items"], "id", "nikkei225", v); changed += 1

    if changed:
        m["last_updated"] = now_iso()
    m["diagnostics"] = DIAG
    m["run_at"] = now_iso()
    return m


def write_summary(path: str) -> None:
    ok = sum(1 for d in DIAG if d["ok"])
    lines = ["## 行情更新", "", f"运行时间 {now_iso()}，成功 {ok} 次 / 尝试 {len(DIAG)} 次（失败的源会自动换下一个）", "",
             "| 项目 | 数据源 | 结果 | 说明 |", "|---|---|---|---|"]
    for d in DIAG:
        lines.append(f"| {d['item']} | {d['source']} | {'✅' if d['ok'] else '❌'} | {d['note'].replace('|', '/')} |")
    with open(path, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def main() -> int:
    ap = argparse.ArgumentParser(description="只抓行情，写 market.json")
    ap.add_argument("--watch", default=os.path.join(HERE, "watchlist.json"))
    ap.add_argument("--out", default=os.path.join(HERE, "market.json"))
    ap.add_argument("--summary", default=os.environ.get("GITHUB_STEP_SUMMARY", ""))
    a = ap.parse_args()

    watch = load_json(a.watch, None)
    if not watch:
        print("读不到 watchlist.json", file=sys.stderr)
        return 2
    market = load_json(a.out, empty_market())
    m = run(watch, market)
    tmp = a.out + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(m, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, a.out)
    ok_items = {d["item"] for d in DIAG if d["ok"]}
    all_items = {d["item"] for d in DIAG}
    print(f"完成：{len(ok_items)}/{len(all_items)} 项拿到数据，写入 {a.out}", flush=True)
    if a.summary:
        try:
            write_summary(a.summary)
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    rc = main()
    sys.stdout.flush()
    os._exit(rc)  # 有网络库留下的非守护线程时也能立即退出
