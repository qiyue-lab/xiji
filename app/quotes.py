from __future__ import annotations

import math
import os
import re
import threading
import time as monotonic_time
from datetime import datetime, time, timedelta, timezone
from urllib.request import Request, urlopen

from .db import connect, database_path, transaction

SHANGHAI = timezone(timedelta(hours=8), name="Asia/Shanghai")
QUOTE_SOURCE = "腾讯行情"
QUOTE_URL = "https://qt.gtimg.cn/q="

_cache_lock = threading.Lock()
_cache_key: tuple[str, tuple[str, ...]] | None = None
_cache_result: dict | None = None
_cache_until = 0.0
_scheduler_lock = threading.Lock()
_scheduler_stop: threading.Event | None = None
_scheduler_thread: threading.Thread | None = None


class QuoteError(RuntimeError):
    pass


def shanghai_now() -> datetime:
    return datetime.now(SHANGHAI)


def is_intraday(now: datetime | None = None) -> bool:
    now = now or shanghai_now()
    if now.weekday() >= 5:
        return False
    current = now.time()
    return time(9, 30) <= current <= time(11, 30) or time(13, 0) <= current <= time(15, 5)


def auto_refresh_due(now: datetime | None = None) -> bool:
    now = now or shanghai_now()
    if is_intraday(now):
        return True
    if now.weekday() >= 5:
        return False
    # Retry after close without introducing a scheduler dependency. A stale or
    # failed response is cached/retried by the normal one-minute loop.
    return time(15, 5) < now.time() <= time(18, 0) and now.minute in {5, 35}


def quote_symbol(security) -> str | None:
    if security["market"] not in {"A", "FUND"}:
        return None
    symbol = str(security["symbol"]).strip().upper()
    if not re.fullmatch(r"\d{6}", symbol):
        return None
    if symbol.startswith(("4", "8", "920")):
        return "bj" + symbol
    if symbol.startswith(("5", "6", "9")):
        return "sh" + symbol
    if symbol.startswith(("0", "1", "2", "3")):
        return "sz" + symbol
    return None


def parse_tencent_quotes(content: str) -> dict[str, dict]:
    quotes: dict[str, dict] = {}
    for match in re.finditer(r'v_([a-z]{2}\d{6})="([^"]*)";', content):
        query_code, raw = match.groups()
        fields = raw.split("~")
        if len(fields) <= 30 or not fields[2] or not fields[3] or not fields[30]:
            continue
        try:
            price = float(fields[3])
            previous_close = float(fields[4] or 0)
            quoted_at = datetime.strptime(fields[30], "%Y%m%d%H%M%S").replace(tzinfo=SHANGHAI)
        except (ValueError, TypeError):
            continue
        if not math.isfinite(price) or price <= 0:
            continue
        quotes[query_code] = {
            "code": fields[2],
            "name": fields[1],
            "price": price,
            "previous_close": previous_close,
            "quoted_at": quoted_at,
        }
    return quotes


def fetch_tencent_quotes(codes: list[str]) -> dict[str, dict]:
    if not codes:
        return {}
    request = Request(
        QUOTE_URL + ",".join(codes),
        headers={"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"},
    )
    try:
        with urlopen(request, timeout=8) as response:
            content = response.read().decode("gbk", errors="replace")
    except Exception as exc:
        raise QuoteError(f"无法连接行情源：{exc}") from exc
    quotes = parse_tencent_quotes(content)
    if not quotes:
        raise QuoteError("行情源未返回有效报价")
    return quotes


def reset_quote_cache() -> None:
    global _cache_key, _cache_result, _cache_until
    with _cache_lock:
        _cache_key = None
        _cache_result = None
        _cache_until = 0.0


def refresh_quotes(
    force: bool = False,
    now: datetime | None = None,
    fetcher=None,
) -> dict:
    global _cache_key, _cache_result, _cache_until
    now = now or shanghai_now()
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM securities WHERE is_active=1 AND market IN ('A','FUND') ORDER BY id"
        ).fetchall()
    targets = [(row, quote_symbol(row)) for row in rows]
    targets = [(row, code) for row, code in targets if code]
    if not targets:
        return {"updated": 0, "closed": 0, "skipped": 0, "supported": 0, "quote_time": ""}

    key = (str(database_path()), tuple(code for _, code in targets))
    with _cache_lock:
        if not force and _cache_key == key and _cache_result is not None and monotonic_time.monotonic() < _cache_until:
            return dict(_cache_result)
        codes = [code for _, code in targets]
        quotes = (fetcher or fetch_tencent_quotes)(codes)
        updated = 0
        closed = 0
        skipped = 0
        quote_times = []
        latest_dates = []
        with transaction() as conn:
            for security, code in targets:
                quote = quotes.get(code)
                if not quote:
                    skipped += 1
                    continue
                price = float(quote["price"])
                quoted_at = quote["quoted_at"]
                if not math.isfinite(price) or price <= 0:
                    skipped += 1
                    continue
                quote_date = quoted_at.date()
                latest_dates.append(quote_date)
                stale = quote_date < now.date() and now.weekday() < 5 and (
                    is_intraday(now) or now.time() >= time(15, 5)
                )
                if stale and not force:
                    skipped += 1
                    continue
                is_close = quoted_at.time() >= time(14, 57) and (
                    quote_date < now.date() or now.time() >= time(15, 5)
                )
                status = "close" if is_close else ("intraday" if quote_date == now.date() else "previous")
                quote_time = quoted_at.strftime("%Y-%m-%d %H:%M:%S")
                if is_close:
                    conn.execute(
                        "UPDATE securities SET current_price=?, quote_time=?, quote_source=?, "
                        "quote_status=?, close_price=?, close_date=? WHERE id=?",
                        (price, quote_time, QUOTE_SOURCE, status, price, quote_date.isoformat(), security["id"]),
                    )
                    closed += 1
                else:
                    conn.execute(
                        "UPDATE securities SET current_price=?, quote_time=?, quote_source=?, "
                        "quote_status=? WHERE id=?",
                        (price, quote_time, QUOTE_SOURCE, status, security["id"]),
                    )
                updated += 1
                quote_times.append(quote_time)
        result = {
            "updated": updated,
            "closed": closed,
            "skipped": skipped,
            "supported": len(targets),
            "quote_time": max(quote_times) if quote_times else "",
        }
        _cache_key = key
        _cache_result = dict(result)
        fresh_today = any(item == now.date() for item in latest_dates)
        _cache_until = monotonic_time.monotonic() + (55 if fresh_today else 3600)
        return result


def quote_scheduler_loop(stop: threading.Event) -> None:
    first_run = True
    while not stop.is_set():
        try:
            now = shanghai_now()
            if first_run or auto_refresh_due(now):
                refresh_quotes(now=now)
        except Exception as exc:
            print(f"Quote auto refresh failed: {exc}", flush=True)
        first_run = False
        stop.wait(60)


def start_quote_scheduler() -> None:
    global _scheduler_stop, _scheduler_thread
    if os.getenv("APP_QUOTE_AUTOSYNC", "1") != "1":
        return
    with _scheduler_lock:
        if _scheduler_thread and _scheduler_thread.is_alive():
            return
        _scheduler_stop = threading.Event()
        _scheduler_thread = threading.Thread(
            target=quote_scheduler_loop,
            args=(_scheduler_stop,),
            name="xiji-quotes",
            daemon=True,
        )
        _scheduler_thread.start()


def stop_quote_scheduler() -> None:
    global _scheduler_stop, _scheduler_thread
    with _scheduler_lock:
        if _scheduler_stop:
            _scheduler_stop.set()
        thread = _scheduler_thread
        _scheduler_stop = None
        _scheduler_thread = None
    if thread and thread.is_alive():
        thread.join(timeout=2)
