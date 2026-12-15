from __future__ import annotations

import csv
import io
import json
import os
import secrets
import sqlite3
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from urllib.parse import urlencode

from fastapi import FastAPI, File, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from . import __version__
from .auth import hash_password, verify_password
from .db import (
    BASE_DIR,
    DATA_DIR,
    clear_business_data,
    connect,
    database_path,
    get_setting,
    init_db,
    set_setting,
    transaction,
)
from .demo import seed_demo
from .importers import CSV_HEADERS, export_csv, import_csv
from .quotes import (
    QuoteError,
    is_intraday,
    refresh_quotes,
    shanghai_now,
    start_quote_scheduler,
    stop_quote_scheduler,
)
from .statement_import import (
    annotate_preview,
    discard_statement,
    import_statement,
    parse_statement,
    pending_statement,
    remember_statement,
)
from .services import (
    allocation,
    compound_simulation,
    dividend_summary,
    expected_for_plan,
    expense_coverage,
    get_positions,
    parse_date,
    position_at,
    today,
)


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    start_quote_scheduler()
    try:
        yield
    finally:
        stop_quote_scheduler()


app = FastAPI(title="息迹 · 股息追踪", version=__version__, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=BASE_DIR / "app" / "static"), name="static")
templates = Jinja2Templates(directory=BASE_DIR / "app" / "templates")


def session_secret() -> str:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    path = DATA_DIR / ".session-key"
    if not path.exists():
        path.write_text(secrets.token_hex(32), encoding="ascii")
    return path.read_text(encoding="ascii").strip()


MARKETS = {"A": "A 股", "HK": "港股", "US": "美股", "FUND": "基金 / ETF"}
CURRENCIES = {"CNY": "人民币", "HKD": "港币", "USD": "美元"}
MONTHS = ["1月", "2月", "3月", "4月", "5月", "6月", "7月", "8月", "9月", "10月", "11月", "12月"]


def money(value: float | int | None, digits: int = 2) -> str:
    return f"{float(value or 0):,.{digits}f}"


def percent(value: float | int | None) -> str:
    return f"{float(value or 0):.2f}%"


def short_date(value: str | None) -> str:
    return value[5:] if value and len(value) >= 10 else (value or "—")


templates.env.filters.update(money=money, percent=percent, short_date=short_date)
templates.env.globals.update(MARKETS=MARKETS, CURRENCIES=CURRENCIES)


def go(path: str, ok: str = "", error: str = "") -> RedirectResponse:
    params = {}
    if ok:
        params["ok"] = ok
    if error:
        params["error"] = error
    separator = "&" if "?" in path else "?"
    target = f"{path}{separator}{urlencode(params)}" if params else path
    return RedirectResponse(target, status_code=303)


def as_float(form, key: str, default: float = 0.0) -> float:
    value = str(form.get(key, "")).strip()
    return float(value) if value else default


def as_date(form, key: str) -> str:
    value = str(form.get(key, "")).strip()
    parse_date(value)
    return value


def render(request: Request, name: str, **context):
    with connect() as conn:
        demo = get_setting(conn, "demo_mode") == "1"
        secured = bool(get_setting(conn, "admin_password"))
    context.update({
        "request": request,
        "path": request.url.path,
        "today": today().isoformat(),
        "current_year": today().year,
        "current_month": today().month,
        "demo_mode": demo,
        "secured": secured,
        "ok": request.query_params.get("ok", ""),
        "error": request.query_params.get("error", ""),
        "app_version": __version__,
    })
    return templates.TemplateResponse(request=request, name=name, context=context)


@app.middleware("http")
async def local_security(request: Request, call_next):
    path = request.url.path
    public = path.startswith("/static/") or path in {"/login", "/health", "/manifest.webmanifest", "/sw.js"}
    if not public:
        with connect() as conn:
            password_hash = get_setting(conn, "admin_password")
        if password_hash and not request.session.get("user"):
            if path.startswith("/api/"):
                return JSONResponse({"detail": "请先登录"}, status_code=401)
            return RedirectResponse(f"/login?next={path}", status_code=303)
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "same-origin"
    return response


# SessionMiddleware must wrap the authentication middleware so request.session exists.
app.add_middleware(
    SessionMiddleware,
    secret_key=session_secret(),
    session_cookie="dividend_session",
    max_age=60 * 60 * 24 * 30,
    same_site="lax",
    https_only=False,
)


@app.get("/health")
def health():
    return {"status": "ok", "version": __version__}


@app.get("/manifest.webmanifest")
def manifest():
    return FileResponse(BASE_DIR / "app" / "static" / "manifest.webmanifest")


@app.get("/sw.js")
def service_worker():
    return FileResponse(BASE_DIR / "app" / "static" / "sw.js", media_type="application/javascript")


@app.get("/login")
def login_page(request: Request):
    with connect() as conn:
        if not get_setting(conn, "admin_password"):
            return go("/", "当前为本地模式，可在设置中启用登录保护")
        username = get_setting(conn, "admin_username") or "admin"
    next_path = request.query_params.get("next", "/")
    if not next_path.startswith("/") or next_path.startswith("//"):
        next_path = "/"
    return render(request, "login.html", username=username, next_path=next_path)


@app.post("/login")
async def login(request: Request):
    form = await request.form()
    username = str(form.get("username", "")).strip()
    with connect() as conn:
        expected_username = get_setting(conn, "admin_username") or "admin"
        encoded = get_setting(conn, "admin_password")
    username_ok = secrets.compare_digest(
        username.encode("utf-8"), expected_username.encode("utf-8")
    )
    password_ok = bool(encoded) and verify_password(str(form.get("password", "")), encoded)
    if not username_ok or not password_ok:
        return go("/login", error="账号或密码不正确")
    request.session["user"] = expected_username
    next_path = str(form.get("next", "/"))
    if not next_path.startswith("/") or next_path.startswith("//"):
        next_path = "/"
    return go(next_path, "欢迎回来")


@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return go("/login", "已退出登录")


@app.get("/")
def dashboard(request: Request):
    with connect() as conn:
        summary = dividend_summary(conn)
        coverage = expense_coverage(conn, summary["forecast"])
        positions = get_positions(conn)
        recent = conn.execute(
            "SELECT r.*, s.name, s.currency FROM receipts r JOIN securities s ON s.id=r.security_id "
            "ORDER BY r.received_on DESC, r.id DESC LIMIT 6"
        ).fetchall()
    peak = max(summary["monthly_received"] + summary["monthly_expected"] + [1])
    monthly = [{
        "label": MONTHS[index],
        "received": summary["monthly_received"][index],
        "expected": summary["monthly_expected"][index],
        "total": summary["monthly_received"][index] + summary["monthly_expected"][index],
        "height": (summary["monthly_received"][index] + summary["monthly_expected"][index]) / peak * 100,
        "received_height": summary["monthly_received"][index] / peak * 100,
        "expected_height": summary["monthly_expected"][index] / peak * 100,
    } for index in range(12)]
    return render(
        request, "dashboard.html", summary=summary, coverage=coverage,
        positions=positions, allocation=allocation(positions), monthly=monthly, recent=recent,
    )


@app.get("/holdings")
def holdings(request: Request):
    with connect() as conn:
        positions = get_positions(conn)
        securities = conn.execute("SELECT * FROM securities WHERE is_active=1 ORDER BY market,symbol").fetchall()
    return render(
        request, "holdings.html", positions=positions, securities=securities,
        quote_auto_page=is_intraday(), quote_now=shanghai_now(),
    )


@app.post("/quotes/refresh")
def refresh_quote_prices():
    try:
        result = refresh_quotes(force=True)
    except QuoteError as exc:
        return go("/holdings", error=f"行情刷新失败，已保留上次价格：{exc}")
    if not result["supported"]:
        return go("/holdings", error="没有可自动更新的 A 股或场内基金代码")
    if not result["updated"]:
        return go("/holdings", error="行情源暂未返回有效报价，已保留上次价格")
    message = f"行情已更新 {result['updated']} 只证券"
    if result["closed"]:
        message += f"，其中 {result['closed']} 只已记入收盘价"
    return go("/holdings", message)


@app.get("/securities")
def securities(request: Request, market: str = "", min_yield: float = 0):
    with connect() as conn:
        items = get_positions(conn, include_zero=True)
        year = today().year
        for item in items:
            row = conn.execute(
                "SELECT COALESCE(SUM(cash_per_share * (1-tax_rate)), 0) AS dps "
                "FROM dividend_plans WHERE security_id=? AND status='announced' "
                "AND pay_date BETWEEN ? AND ?",
                (item["id"], f"{year}-01-01", f"{year}-12-31"),
            ).fetchone()
            item["net_dps"] = float(row["dps"])
            item["dividend_yield"] = item["net_dps"] / item["current_price"] * 100 if item["current_price"] else 0
        if market:
            items = [item for item in items if item["market"] == market]
        items = [item for item in items if item["dividend_yield"] >= min_yield]
        items.sort(key=lambda item: item["dividend_yield"], reverse=True)
    return render(request, "securities.html", items=items, selected_market=market, min_yield=min_yield)


@app.get("/transactions")
def transactions_page(request: Request):
    with connect() as conn:
        rows = conn.execute(
            "SELECT t.*, s.name, s.symbol, s.market, s.currency FROM transactions t "
            "JOIN securities s ON s.id=t.security_id ORDER BY t.traded_on DESC, t.id DESC"
        ).fetchall()
        securities = conn.execute("SELECT * FROM securities WHERE is_active=1 ORDER BY market,symbol").fetchall()
    return render(request, "transactions.html", rows=rows, securities=securities)


@app.get("/dividends")
def dividends_page(request: Request, view: str = "plans"):
    with connect() as conn:
        plans = conn.execute(
            "SELECT p.*, s.name, s.symbol, s.market, s.currency, r.id AS receipt_id, r.received_on "
            "FROM dividend_plans p JOIN securities s ON s.id=p.security_id "
            "LEFT JOIN receipts r ON r.plan_id=p.id ORDER BY p.pay_date DESC, p.id DESC"
        ).fetchall()
        plan_items = []
        for plan in plans:
            estimate = expected_for_plan(conn, plan)
            plan_items.append({**dict(plan), **estimate})
        receipts = conn.execute(
            "SELECT r.*, s.name, s.symbol, s.market, s.currency FROM receipts r "
            "JOIN securities s ON s.id=r.security_id ORDER BY r.received_on DESC, r.id DESC"
        ).fetchall()
        securities = conn.execute("SELECT * FROM securities WHERE is_active=1 ORDER BY market,symbol").fetchall()
    return render(
        request, "dividends.html", plans=plan_items, receipts=receipts,
        securities=securities, view=view,
    )


@app.get("/calendar")
def calendar_page(request: Request, year: int | None = None):
    year = year or today().year
    with connect() as conn:
        plans = conn.execute(
            "SELECT p.*, s.name, s.currency, r.id AS receipt_id FROM dividend_plans p "
            "JOIN securities s ON s.id=p.security_id LEFT JOIN receipts r ON r.plan_id=p.id "
            "WHERE substr(p.pay_date,1,4)=? ORDER BY p.pay_date", (str(year),)
        ).fetchall()
        receipts = conn.execute(
            "SELECT r.*, s.name, s.currency FROM receipts r JOIN securities s ON s.id=r.security_id "
            "WHERE substr(r.received_on,1,4)=? ORDER BY r.received_on", (str(year),)
        ).fetchall()
        summary = dividend_summary(conn, year)
    months = []
    for month in range(1, 13):
        prefix = f"{year}-{month:02d}"
        events = [{"type": "plan", **dict(row)} for row in plans if row["pay_date"].startswith(prefix)]
        events += [{"type": "receipt", **dict(row)} for row in receipts if row["received_on"].startswith(prefix)]
        months.append({"label": MONTHS[month - 1], "events": events,
                       "received": summary["monthly_received"][month - 1],
                       "expected": summary["monthly_expected"][month - 1]})
    return render(request, "calendar.html", months=months, year=year, summary=summary)


@app.get("/analysis")
def analysis(request: Request):
    with connect() as conn:
        summary = dividend_summary(conn)
        coverage = expense_coverage(conn, summary["forecast"])
        receipt_rows = conn.execute(
            "SELECT r.received_on, r.net_amount, s.currency FROM receipts r "
            "JOIN securities s ON s.id=r.security_id"
        ).fetchall()
        yearly_map = {}
        for row in receipt_rows:
            year = int(row["received_on"][:4])
            rate = 1.0
            try:
                rate = float(get_setting(conn, f"fx_{row['currency']}", "1"))
            except ValueError:
                pass
            yearly_map[year] = yearly_map.get(year, 0) + float(row["net_amount"]) * rate
        yearly = [{"year": year, "amount": amount} for year, amount in sorted(yearly_map.items())]
        positions = get_positions(conn)
    initial = sum(item["market_value_cny"] for item in positions)
    params = {
        "initial": float(request.query_params.get("initial", round(initial, 2))),
        "monthly": float(request.query_params.get("monthly", 2000)),
        "yield": float(request.query_params.get("yield", round(summary["current_yield"] or 4, 2))),
        "growth": float(request.query_params.get("growth", 3)),
        "years": int(request.query_params.get("years", 10)),
    }
    simulation = compound_simulation(
        params["initial"], params["monthly"], params["yield"], params["growth"], params["years"]
    )
    return render(request, "analysis.html", summary=summary, coverage=coverage,
                  yearly=yearly, simulation=simulation, params=params)


@app.get("/settings")
def settings_page(request: Request):
    with connect() as conn:
        expenses = conn.execute("SELECT * FROM expenses ORDER BY id").fetchall()
        settings = {key: get_setting(conn, key) for key in ("fx_CNY", "fx_HKD", "fx_USD", "admin_username", "admin_password")}
        counts = {
            table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("securities", "transactions", "dividend_plans", "receipts", "expenses")
        }
    return render(request, "settings.html", expenses=expenses, settings=settings,
                  counts=counts, db_path=str(database_path()))


@app.get("/import/statement")
def statement_import_page(request: Request, token: str = ""):
    payload = None
    if token:
        payload = pending_statement(token)
        if not payload:
            return go("/import/statement", error="导入预览已过期，请重新上传 PDF")
    with connect() as conn:
        if payload:
            annotate_preview(conn, payload)
        batches = conn.execute(
            "SELECT * FROM statement_batches ORDER BY created_at DESC, id DESC LIMIT 10"
        ).fetchall()
    return render(
        request, "statement_import.html", payload=payload,
        preview_token=token if payload else "", batches=batches,
    )


@app.post("/import/statement/preview")
async def preview_statement(request: Request, file: UploadFile = File(...)):
    try:
        content = await file.read()
        if len(content) > 20 * 1024 * 1024:
            raise ValueError("单个 PDF 文件不能超过 20MB")
        if not content:
            raise ValueError("请选择要导入的 PDF 对账单")
        payload = parse_statement(content)
        token = remember_statement(payload)
        return go(f"/import/statement?token={token}", "解析完成，请逐项核对后再确认入库")
    except (ValueError, RuntimeError) as exc:
        return go("/import/statement", error=f"PDF 解析失败：{exc}")


@app.post("/import/statement/confirm")
async def confirm_statement(request: Request):
    form = await request.form()
    token = str(form.get("token", ""))
    payload = pending_statement(token)
    if not payload:
        return go("/import/statement", error="导入预览已过期，请重新上传 PDF")
    if form.get("confirmation") != "确认":
        return go(f"/import/statement?token={token}", error="请勾选“已核对”后再确认导入")
    try:
        selected = [str(value) for value in form.getlist("selected")]
        with transaction() as conn:
            result = import_statement(conn, payload, selected)
        discard_statement(token)
        message = (
            f"对账单导入完成：新增 {result['added']} 条，更新 {result['updated']} 条，"
            f"跳过 {result['skipped']} 条；合并差异扣税 {result['taxes']} 笔"
        )
        return go("/import/statement", message)
    except (ValueError, sqlite3.IntegrityError) as exc:
        return go(f"/import/statement?token={token}", error=f"导入失败，未写入任何记录：{exc}")


@app.get("/api/summary")
def api_summary():
    with connect() as conn:
        summary = dividend_summary(conn)
        coverage = expense_coverage(conn, summary["forecast"])
    return {"summary": summary, "coverage": coverage, "base_currency": "CNY"}


@app.post("/securities/add")
async def add_security(request: Request):
    form = await request.form()
    try:
        values = (
            str(form.get("symbol", "")).strip().upper(), str(form.get("name", "")).strip(),
            str(form.get("market", "A")), str(form.get("currency", "CNY")).upper(),
            as_float(form, "current_price"), str(form.get("industry", "")).strip(),
            as_float(form, "roe"), str(form.get("notes", "")).strip(),
        )
        if not values[0] or not values[1] or values[2] not in MARKETS:
            raise ValueError("请填写证券代码、名称和有效市场")
        with transaction() as conn:
            conn.execute(
                "INSERT INTO securities(symbol,name,market,currency,current_price,industry,roe,notes) "
                "VALUES (?,?,?,?,?,?,?,?)", values
            )
        return go("/securities", "证券已添加")
    except (ValueError, sqlite3.IntegrityError) as exc:
        return go("/securities", error=f"添加失败：{exc}")


@app.post("/securities/{item_id}/update")
async def update_security(item_id: int, request: Request):
    form = await request.form()
    try:
        current_price = as_float(form, "current_price")
        if current_price < 0:
            raise ValueError("现价不能为负数")
        broker_unrealized = str(form.get("broker_unrealized", "")).strip()
        valuation_date = str(form.get("broker_valuation_date", "")).strip()
        if valuation_date:
            as_date(form, "broker_valuation_date")
        with transaction() as conn:
            existing = conn.execute("SELECT * FROM securities WHERE id=?", (item_id,)).fetchone()
            if not existing:
                raise ValueError("证券不存在")
            broker_cost = existing["broker_cost"]
            manual_price = abs(float(existing["current_price"]) - current_price) > 1e-9
            quote_source = "手工" if manual_price else existing["quote_source"]
            quote_time = "" if manual_price else existing["quote_time"]
            quote_status = "manual" if manual_price else existing["quote_status"]
            if form.get("clear_broker_cost"):
                broker_cost = None
                valuation_date = ""
            elif broker_unrealized:
                positions = get_positions(conn, include_zero=True)
                position = next((item for item in positions if item["id"] == item_id), None)
                if not position or position["shares"] <= 0:
                    raise ValueError("当前没有持仓，不能按浮动盈亏反推券商成本")
                broker_cost = round(position["shares"] * current_price - float(broker_unrealized), 6)
                if broker_cost < 0:
                    raise ValueError("浮动盈亏超过持仓市值，无法得到有效的券商成本")
                valuation_date = valuation_date or today().isoformat()
            conn.execute(
                "UPDATE securities SET current_price=?, broker_cost=?, broker_valuation_date=?, "
                "quote_source=?, quote_time=?, quote_status=?, industry=?, roe=?, notes=? WHERE id=?",
                (current_price, broker_cost, valuation_date, quote_source, quote_time, quote_status,
                 str(form.get("industry", "")), as_float(form, "roe"), str(form.get("notes", "")), item_id),
            )
        return go("/securities", "证券资料与估值口径已更新")
    except (ValueError, sqlite3.IntegrityError) as exc:
        return go("/securities", error=str(exc))


@app.post("/transactions/add")
async def add_transaction(request: Request):
    form = await request.form()
    try:
        security_id = int(form.get("security_id", ""))
        values = (
            security_id, as_date(form, "traded_on"), str(form.get("side", "BUY")),
            as_float(form, "shares"), as_float(form, "price"), as_float(form, "fee"),
            str(form.get("note", "")).strip(),
        )
        if values[2] not in ("BUY", "SELL") or values[3] <= 0 or values[4] < 0:
            raise ValueError("请检查买卖方向、数量和价格")
        with transaction() as conn:
            if values[2] == "SELL":
                position = position_at(conn, security_id, values[1])
                if values[3] > position["shares"] + 1e-8:
                    raise ValueError("卖出数量超过该日期之前的可用持仓")
            conn.execute(
                "INSERT INTO transactions(security_id,traded_on,side,shares,price,fee,note) VALUES (?,?,?,?,?,?,?)",
                values,
            )
        return go("/transactions", "交易记录已保存")
    except (ValueError, sqlite3.IntegrityError) as exc:
        return go("/transactions", error=f"保存失败：{exc}")


@app.post("/plans/add")
async def add_plan(request: Request):
    form = await request.form()
    try:
        values = (
            int(form.get("security_id", "")), str(form.get("title", "")).strip(),
            as_date(form, "ex_date"), str(form.get("record_date", "")),
            as_date(form, "pay_date"), as_float(form, "cash_per_share"),
            as_float(form, "tax_rate") / 100, str(form.get("note", "")).strip(),
        )
        if values[5] <= 0 or not 0 <= values[6] <= 1:
            raise ValueError("每股分红需大于 0，税率应在 0 到 100 之间")
        with transaction() as conn:
            conn.execute(
                "INSERT INTO dividend_plans(security_id,title,ex_date,record_date,pay_date,cash_per_share,tax_rate,note) "
                "VALUES (?,?,?,?,?,?,?,?)", values
            )
        return go("/dividends", "分红方案已保存")
    except (ValueError, sqlite3.IntegrityError) as exc:
        return go("/dividends", error=f"保存失败：{exc}")


@app.post("/plans/{item_id}/receive")
async def receive_plan(item_id: int, request: Request):
    form = await request.form()
    try:
        received_on = as_date(form, "received_on")
        with transaction() as conn:
            plan = conn.execute("SELECT * FROM dividend_plans WHERE id=?", (item_id,)).fetchone()
            if not plan or plan["status"] != "announced":
                raise ValueError("分红方案不存在或已取消")
            estimate = expected_for_plan(conn, plan)
            if estimate["shares"] <= 0:
                raise ValueError("除权日没有可参与分红的持仓")
            conn.execute(
                "INSERT INTO receipts(plan_id,security_id,received_on,shares,gross_amount,tax_amount,net_amount,note) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (item_id, plan["security_id"], received_on, estimate["shares"], estimate["gross"],
                 estimate["tax"], estimate["net"], "按分红方案自动入账"),
            )
        return go("/dividends?view=receipts", "分红已到账登记")
    except (ValueError, sqlite3.IntegrityError) as exc:
        return go("/dividends", error=f"入账失败：{exc}")


@app.post("/receipts/add")
async def add_receipt(request: Request):
    form = await request.form()
    try:
        gross = as_float(form, "gross_amount")
        tax = as_float(form, "tax_amount")
        net = as_float(form, "net_amount", gross - tax)
        values = (
            int(form.get("security_id", "")), as_date(form, "received_on"),
            as_float(form, "shares"), gross, tax, net, str(form.get("note", "")).strip(),
        )
        if gross < 0 or tax < 0 or net < 0:
            raise ValueError("金额不能为负数")
        with transaction() as conn:
            conn.execute(
                "INSERT INTO receipts(security_id,received_on,shares,gross_amount,tax_amount,net_amount,note) "
                "VALUES (?,?,?,?,?,?,?)", values
            )
        return go("/dividends?view=receipts", "到账记录已保存")
    except (ValueError, sqlite3.IntegrityError) as exc:
        return go("/dividends?view=receipts", error=f"保存失败：{exc}")


@app.post("/delete/{kind}/{item_id}")
def delete_item(kind: str, item_id: int):
    targets = {
        "transaction": ("transactions", "/transactions", "交易记录"),
        "plan": ("dividend_plans", "/dividends", "分红方案"),
        "receipt": ("receipts", "/dividends?view=receipts", "到账记录"),
        "expense": ("expenses", "/settings", "生活支出"),
    }
    if kind not in targets:
        return go("/", error="不支持删除该类型")
    table, path, label = targets[kind]
    with transaction() as conn:
        conn.execute(
            "DELETE FROM statement_entries WHERE business_table=? AND business_id=?",
            (table, item_id),
        )
        conn.execute(f"DELETE FROM {table} WHERE id=?", (item_id,))
    return go(path, f"{label}已删除")


@app.post("/expenses/add")
async def add_expense(request: Request):
    form = await request.form()
    try:
        with transaction() as conn:
            conn.execute(
                "INSERT INTO expenses(name,category,monthly_amount) VALUES (?,?,?)",
                (str(form.get("name", "")).strip(), str(form.get("category", "生活")).strip(),
                 as_float(form, "monthly_amount")),
            )
        return go("/settings", "生活支出已添加")
    except (ValueError, sqlite3.IntegrityError) as exc:
        return go("/settings", error=str(exc))


@app.post("/settings/rates")
async def update_rates(request: Request):
    form = await request.form()
    try:
        with transaction() as conn:
            for currency in ("HKD", "USD"):
                rate = as_float(form, f"fx_{currency}", 1)
                if rate <= 0:
                    raise ValueError("汇率必须大于 0")
                set_setting(conn, f"fx_{currency}", str(rate))
        return go("/settings", "手工汇率已更新")
    except ValueError as exc:
        return go("/settings", error=str(exc))


@app.post("/settings/password")
async def update_password(request: Request):
    form = await request.form()
    try:
        username = str(form.get("username", "")).strip()
        password = str(form.get("password", ""))
        confirmation = str(form.get("confirmation", ""))
        if not username:
            raise ValueError("登录账号不能为空")
        if len(username) > 64:
            raise ValueError("登录账号不能超过 64 个字符")
        if password != confirmation:
            raise ValueError("两次输入的密码不一致")
        encoded = hash_password(password)
        with transaction() as conn:
            set_setting(conn, "admin_username", username)
            set_setting(conn, "admin_password", encoded)
        request.session["user"] = username
        return go("/settings", "登录账号和密码已更新")
    except ValueError as exc:
        return go("/settings", error=str(exc))


@app.post("/settings/password/clear")
def clear_password(request: Request):
    with transaction() as conn:
        set_setting(conn, "admin_password", "")
    request.session.clear()
    return go("/settings", "登录保护已关闭，仅建议本机使用")


@app.post("/settings/demo")
def load_demo():
    with transaction() as conn:
        clear_business_data(conn)
        seed_demo(conn)
    return go("/", "演示数据已重新载入")


@app.post("/settings/clear")
async def clear_data(request: Request):
    form = await request.form()
    if form.get("confirmation") != "清空":
        return go("/settings", error="请输入“清空”确认操作")
    with transaction() as conn:
        clear_business_data(conn)
    return go("/settings", "全部业务数据已清空")


@app.get("/settings/backup")
def backup_database():
    with connect() as conn:
        conn.execute("PRAGMA wal_checkpoint(FULL)")
        content = conn.serialize()
    return Response(
        content=content,
        media_type="application/octet-stream",
        headers={"Content-Disposition": f"attachment; filename=dividend-backup-{today().isoformat()}.db"},
    )


@app.post("/import/{kind}")
async def import_data(kind: str, request: Request, file: UploadFile = File(...)):
    try:
        content = await file.read()
        if len(content) > 5 * 1024 * 1024:
            raise ValueError("单个 CSV 文件不能超过 5MB")
        with transaction() as conn:
            count = import_csv(conn, kind, content)
        return go("/settings", f"成功导入 {count} 条记录")
    except (ValueError, KeyError, sqlite3.IntegrityError) as exc:
        return go("/settings", error=f"导入失败：{exc}")


@app.get("/export/{kind}")
def export_data(kind: str):
    try:
        with connect() as conn:
            content = export_csv(conn, kind)
        return Response(
            content=content, media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f"attachment; filename={kind}-{today().isoformat()}.csv"},
        )
    except ValueError as exc:
        return go("/settings", error=str(exc))


@app.get("/csv-template/{kind}")
def csv_template(kind: str):
    headers = CSV_HEADERS.get(kind)
    if not headers:
        return go("/settings", error="不支持的模板类型")
    output = io.StringIO()
    csv.writer(output).writerow(headers)
    return Response(
        content=output.getvalue().encode("utf-8-sig"), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename={kind}-template.csv"},
    )
