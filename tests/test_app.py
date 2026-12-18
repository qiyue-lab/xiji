from __future__ import annotations

import sqlite3
from copy import deepcopy
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from app.db import connect, get_setting, init_db, transaction
from app.main import app
from app.quotes import SHANGHAI, QuoteError, auto_refresh_due, is_intraday, refresh_quotes, reset_quote_cache
from app.services import compound_simulation, get_positions
from app.statement_import import import_statement

@pytest.fixture(autouse=True)
def disable_quote_autosync(monkeypatch):
    monkeypatch.setenv("APP_QUOTE_AUTOSYNC", "0")
    reset_quote_cache()


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DIVIDEND_DB", str(tmp_path / "test.db"))
    monkeypatch.delenv("APP_DEMO", raising=False)
    init_db()
    with TestClient(app, follow_redirects=False) as test_client:
        yield test_client


def add_security(client: TestClient) -> int:
    response = client.post("/securities/add", data={
        "symbol": "TEST", "name": "测试证券", "market": "A", "currency": "CNY",
        "current_price": "12", "industry": "测试", "roe": "10", "notes": "",
    })
    assert response.status_code == 303
    with connect() as conn:
        return conn.execute("SELECT id FROM securities WHERE symbol='TEST'").fetchone()["id"]


def add_buy(client: TestClient, security_id: int, shares: float = 10):
    return client.post("/transactions/add", data={
        "security_id": security_id, "traded_on": "2026-01-02", "side": "BUY",
        "shares": shares, "price": "10", "fee": "1", "note": "测试买入",
    })


def test_all_empty_pages_render(client):
    for path in ("/", "/holdings", "/transactions", "/dividends", "/calendar", "/analysis", "/securities", "/import/statement", "/settings"):
        response = client.get(path)
        assert response.status_code == 200, path
        assert "息迹" in response.text


def test_position_plan_receipt_workflow(client):
    security_id = add_security(client)
    response = add_buy(client, security_id)
    assert response.status_code == 303
    with connect() as conn:
        position = conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
        assert position == 1
    response = client.post("/plans/add", data={
        "security_id": security_id, "title": "年度分红", "ex_date": "2026-02-01",
        "record_date": "2026-01-31", "pay_date": "2026-02-10", "cash_per_share": "0.5",
        "tax_rate": "10", "note": "",
    })
    assert response.status_code == 303
    with connect() as conn:
        plan_id = conn.execute("SELECT id FROM dividend_plans").fetchone()["id"]
    response = client.post(f"/plans/{plan_id}/receive", data={"received_on": "2026-02-10"})
    assert response.status_code == 303
    with connect() as conn:
        receipt = conn.execute("SELECT * FROM receipts").fetchone()
        assert receipt["gross_amount"] == pytest.approx(5)
        assert receipt["tax_amount"] == pytest.approx(0.5)
        assert receipt["net_amount"] == pytest.approx(4.5)
    client.post(f"/plans/{plan_id}/receive", data={"received_on": "2026-02-10"})
    with connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM receipts").fetchone()[0] == 1
    summary = client.get("/api/summary").json()["summary"]
    assert summary["received"] == pytest.approx(4.5)
    assert summary["total_cost"] == pytest.approx(101)


def test_oversell_is_rejected(client):
    security_id = add_security(client)
    add_buy(client, security_id)
    response = client.post("/transactions/add", data={
        "security_id": security_id, "traded_on": "2026-01-03", "side": "SELL",
        "shares": "20", "price": "11", "fee": "0", "note": "超卖",
    }, follow_redirects=True)
    assert "卖出数量超过" in response.text
    with connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 1


def test_csv_import_and_export(client):
    security_csv = "symbol,name,market,currency,current_price,industry,roe,notes\nCSV1,导入证券,A,CNY,8.5,银行,9.2,测试\n"
    response = client.post("/import/securities", files={"file": ("securities.csv", security_csv.encode("utf-8"), "text/csv")})
    assert response.status_code == 303
    response = client.post("/import/transactions", files={"file": ("transactions.csv", (
        "symbol,market,traded_on,side,shares,price,fee,note\nCSV1,A,2026-01-01,BUY,100,8,1,导入\n"
    ).encode("utf-8"), "text/csv")})
    assert response.status_code == 303
    exported = client.get("/export/transactions")
    assert exported.status_code == 200
    assert "CSV1" in exported.content.decode("utf-8-sig")


def test_compound_simulation_is_deterministic():
    rows = compound_simulation(10000, 1000, 5, 0, 2)
    assert rows[0]["annual_dividend"] == pytest.approx(800)
    assert rows[0]["balance"] == pytest.approx(22800)
    assert rows[1]["balance"] > rows[0]["balance"]


def test_seeded_demo_pages(tmp_path, monkeypatch):
    monkeypatch.setenv("DIVIDEND_DB", str(tmp_path / "demo.db"))
    monkeypatch.setenv("APP_DEMO", "1")
    init_db()
    with TestClient(app, follow_redirects=False) as demo_client:
        for path in ("/", "/holdings", "/transactions", "/dividends", "/calendar", "/analysis", "/securities", "/import/statement", "/settings"):
            response = demo_client.get(path)
            assert response.status_code == 200, path
        dashboard = demo_client.get("/").text
        assert "示例银行" in dashboard
        assert "今年预计净股息" in dashboard


def test_login_and_backup(client):
    response = client.post("/settings/password", data={
        "username": "admin", "password": "admin", "confirmation": "admin",
    })
    assert response.status_code == 303
    client.post("/logout")
    response = client.get("/", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/login")
    login_page = client.get("/login")
    assert 'name="username"' in login_page.text
    assert 'name="password"' in login_page.text
    assert "账号或密码不正确" in client.post(
        "/login", data={"username": "wrong", "password": "admin"}, follow_redirects=True
    ).text
    assert "账号或密码不正确" in client.post(
        "/login", data={"username": "admin", "password": "wrong"}, follow_redirects=True
    ).text
    response = client.post(
        "/login", data={"username": "admin", "password": "admin", "next": "/holdings"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"].startswith("/holdings")
    response = client.get("/settings/backup")
    assert response.status_code == 200
    assert response.content.startswith(b"SQLite format 3")


def test_broker_valuation_matches_exact_profit_and_loss(client):
    security_id = add_security(client)
    response = add_buy(client, security_id, shares=3700)
    assert response.status_code == 303
    response = client.post(f"/securities/{security_id}/update", data={
        "current_price": "8.49", "broker_unrealized": "-1775.14",
        "broker_valuation_date": "2026-12-14", "industry": "银行", "roe": "10", "notes": "",
    })
    assert response.status_code == 303
    with connect() as conn:
        position = get_positions(conn)[0]
        assert position["shares"] == pytest.approx(3700)
        assert position["market_value"] == pytest.approx(31413)
        assert position["valuation_cost"] == pytest.approx(33188.14)
        assert position["average_cost"] == pytest.approx(33188.14 / 3700)
        assert position["unrealized"] == pytest.approx(-1775.14)
        assert position["book_average_cost"] == pytest.approx(37001 / 3700)
        assert position["has_broker_cost"]
    holdings = client.get("/holdings").text
    assert "-1,775.14" in holdings
    assert "券商口径" in holdings
    assert "交易成本" in holdings

    response = client.post(f"/securities/{security_id}/update", data={
        "current_price": "9", "broker_unrealized": "", "broker_valuation_date": "2026-12-14",
        "industry": "银行", "roe": "10", "notes": "",
    })
    assert response.status_code == 303
    with connect() as conn:
        position = get_positions(conn)[0]
        assert position["valuation_cost"] == pytest.approx(33188.14)
        assert position["unrealized"] == pytest.approx(111.86)

    client.post(f"/securities/{security_id}/update", data={
        "current_price": "9", "broker_unrealized": "", "clear_broker_cost": "1",
        "industry": "银行", "roe": "10", "notes": "",
    })
    with connect() as conn:
        position = get_positions(conn)[0]
        assert not position["has_broker_cost"]
        assert position["unrealized"] == pytest.approx(33300 - 37001)

def test_broker_cost_rolls_forward_with_cashflows(client):
    security_id = add_security(client)
    assert add_buy(client, security_id, shares=3700).status_code == 303
    response = client.post(f"/securities/{security_id}/update", data={
        "current_price": "8.49", "broker_unrealized": "-1775.14",
        "broker_valuation_date": "2026-12-14", "industry": "银行", "roe": "10", "notes": "",
    })
    assert response.status_code == 303
    response = client.post("/transactions/add", data={
        "security_id": security_id, "traded_on": "2026-12-17", "side": "BUY",
        "shares": "600", "price": "8.39", "fee": "5.05", "note": "快照后买入",
    })
    assert response.status_code == 303
    client.post(f"/securities/{security_id}/update", data={
        "current_price": "8.39", "broker_unrealized": "",
        "broker_valuation_date": "2026-12-14", "industry": "银行", "roe": "10", "notes": "",
    })
    with connect() as conn:
        position = get_positions(conn)[0]
        assert position["shares"] == pytest.approx(4300)
        assert position["broker_base_cost"] == pytest.approx(33188.14)
        assert position["broker_trade_adjustment"] == pytest.approx(5039.05)
        assert position["valuation_cost"] == pytest.approx(38227.19)
        assert position["average_cost"] == pytest.approx(38227.19 / 4300)
        assert position["market_value"] == pytest.approx(36077)
        assert position["unrealized"] == pytest.approx(-2150.19)
        assert position["broker_cost_rolled"]
        assert conn.execute("SELECT broker_cost FROM securities").fetchone()[0] == pytest.approx(33188.14)
    assert "已结转" in client.get("/holdings").text

    response = client.post("/transactions/add", data={
        "security_id": security_id, "traded_on": "2026-12-18", "side": "SELL",
        "shares": "100", "price": "8.50", "fee": "1", "note": "快照后卖出",
    })
    assert response.status_code == 303
    with connect() as conn:
        assert get_positions(conn)[0]["valuation_cost"] == pytest.approx(37378.19)
        sell_id = conn.execute("SELECT id FROM transactions WHERE note='快照后卖出'").fetchone()["id"]

    response = client.post("/receipts/add", data={
        "security_id": security_id, "received_on": "2026-12-19", "shares": "4200",
        "gross_amount": "100", "tax_amount": "0", "net_amount": "100", "note": "快照后分红",
    })
    assert response.status_code == 303
    with connect() as conn:
        position = get_positions(conn)[0]
        assert position["valuation_cost"] == pytest.approx(37278.19)
        assert position["broker_dividend_adjustment"] == pytest.approx(100)
        receipt_id = conn.execute("SELECT id FROM receipts WHERE note='快照后分红'").fetchone()["id"]

    client.post(f"/delete/receipt/{receipt_id}")
    with connect() as conn:
        assert get_positions(conn)[0]["valuation_cost"] == pytest.approx(37378.19)
    client.post(f"/delete/transaction/{sell_id}")
    with connect() as conn:
        position = get_positions(conn)[0]
        assert position["shares"] == pytest.approx(4300)
        assert position["valuation_cost"] == pytest.approx(38227.19)
        assert position["broker_base_cost"] == pytest.approx(33188.14)


def test_existing_database_gains_broker_valuation_columns(tmp_path, monkeypatch):
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE securities ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT NOT NULL, name TEXT NOT NULL, "
            "market TEXT NOT NULL, currency TEXT NOT NULL DEFAULT 'CNY', "
            "current_price REAL NOT NULL DEFAULT 0, industry TEXT NOT NULL DEFAULT '', "
            "roe REAL NOT NULL DEFAULT 0, notes TEXT NOT NULL DEFAULT '', "
            "is_active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, "
            "UNIQUE(market,symbol))"
        )
    monkeypatch.setenv("DIVIDEND_DB", str(path))
    init_db()
    with connect() as conn:
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(securities)")}
        assert {"broker_cost", "broker_valuation_date", "quote_time", "quote_source", "quote_status", "close_price", "close_date"}.issubset(columns)


def sample_statement_payload():
    return {
        "broker": "东方财富证券", "range_start": "2026-07-01", "range_end": "2026-12-14",
        "securities": [{"symbol": "601229", "name": "测试银行", "market": "A", "currency": "CNY", "current_price": 10, "broker_cost": 720, "broker_valuation_date": "2026-12-14"}],
        "summaries": [{"symbol": "601229", "name": "测试银行", "market": "A", "shares": 80, "current_price": 10, "cost_price": 9, "market_value": 800, "unrealized": 80, "broker_cost": 720}],
        "warnings": [], "ignored_count": 0,
        "counts": {"securities": 1, "opening": 1, "transactions": 1, "receipts": 1, "taxes": 1, "ignored": 0},
        "groups": [
            {"id": "open-1", "fingerprint": "open-1", "components": ["open-1"], "kind": "opening",
             "symbol": "601229", "name": "测试银行", "traded_on": "2026-06-30", "side": "BUY",
             "shares": 100, "price": 9, "fee": 0, "note": "期初"},
            {"id": "trade-1", "fingerprint": "trade-1", "components": ["trade-1"], "kind": "transaction",
             "symbol": "601229", "name": "测试银行", "traded_on": "2026-08-01", "side": "SELL",
             "shares": 20, "price": 11, "fee": 1, "amount": 219, "note": "卖出"},
            {"id": "receipt-1", "fingerprint": "receipt-1", "components": ["receipt-1", "tax-1"],
             "kind": "receipt", "symbol": "601229", "name": "测试银行", "received_on": "2026-10-26",
             "shares": 100, "cash_per_share": 0.3, "gross_amount": 30, "tax_amount": 3,
             "net_amount": 27, "tax_entries": [{"fingerprint": "tax-1", "date": "2026-11-18", "amount": 3}],
             "note": "红利并合并扣税"},
        ],
    }


def test_statement_preview_confirm_and_duplicate_protection(client, monkeypatch):
    monkeypatch.setattr("app.main.parse_statement", lambda content: deepcopy(sample_statement_payload()))
    response = client.post(
        "/import/statement/preview",
        files={"file": ("statement.pdf", b"%PDF-test", "application/pdf")},
    )
    assert response.status_code == 303
    location = response.headers["location"]
    preview = client.get(location)
    assert preview.status_code == 200
    assert "测试银行" in preview.text
    assert "红利到账" in preview.text
    token = location.split("token=", 1)[1].split("&", 1)[0]
    data = {
        "token": token, "confirmation": "确认",
        "selected": [item["id"] for item in sample_statement_payload()["groups"]],
    }
    response = client.post("/import/statement/confirm", data=data)
    assert response.status_code == 303
    assert "error=" not in response.headers["location"], response.headers["location"]
    with connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 2
        receipt = conn.execute("SELECT * FROM receipts").fetchone()
        assert receipt["net_amount"] == pytest.approx(27)
        assert conn.execute("SELECT COUNT(*) FROM statement_entries").fetchone()[0] == 4
        positions = get_positions(conn)
        assert positions[0]["shares"] == pytest.approx(80)
        assert positions[0]["valuation_cost"] == pytest.approx(720)
        assert positions[0]["unrealized"] == pytest.approx(80)
    with transaction() as conn:
        duplicate = import_statement(conn, sample_statement_payload(), ["open-1", "trade-1", "receipt-1"])
    assert duplicate["added"] == 0
    assert duplicate["updated"] == 0
    assert duplicate["skipped"] == 3


def test_statement_later_tax_updates_existing_receipt(client):
    earlier = sample_statement_payload()
    receipt = earlier["groups"][2]
    receipt["components"] = ["receipt-1"]
    receipt["tax_entries"] = []
    receipt["tax_amount"] = 0
    receipt["net_amount"] = 30
    with transaction() as conn:
        import_statement(conn, earlier, ["open-1", "trade-1", "receipt-1"])
    with transaction() as conn:
        result = import_statement(conn, sample_statement_payload(), ["open-1", "trade-1", "receipt-1"])
    assert result["updated"] == 1
    assert result["taxes"] == 1
    with connect() as conn:
        rows = conn.execute("SELECT * FROM receipts").fetchall()
        assert len(rows) == 1
        assert rows[0]["gross_amount"] == pytest.approx(30)
        assert rows[0]["tax_amount"] == pytest.approx(3)
        assert rows[0]["net_amount"] == pytest.approx(27)
        assert conn.execute("SELECT COUNT(*) FROM statement_entries").fetchone()[0] == 4


def quote_fetcher(price: float, quoted_at: datetime):
    def fetch(codes):
        return {
            code: {
                "code": code[2:], "name": "测试银行", "price": price,
                "previous_close": 8.49, "quoted_at": quoted_at,
            }
            for code in codes
        }
    return fetch


def test_intraday_close_stale_and_failed_quotes(client):
    response = client.post("/securities/add", data={
        "symbol": "601229", "name": "测试银行", "market": "A", "currency": "CNY",
        "current_price": "8.49", "industry": "银行", "roe": "10", "notes": "",
    })
    assert response.status_code == 303
    with connect() as conn:
        security_id = conn.execute("SELECT id FROM securities WHERE symbol='601229'").fetchone()["id"]
    assert add_buy(client, security_id, shares=100).status_code == 303
    intraday_now = datetime(2026, 12, 15, 14, 22, tzinfo=SHANGHAI)
    result = refresh_quotes(
        force=True, now=intraday_now,
        fetcher=quote_fetcher(8.47, datetime(2026, 12, 15, 14, 21, 30, tzinfo=SHANGHAI)),
    )
    assert result["updated"] == 1 and result["closed"] == 0
    with connect() as conn:
        row = conn.execute("SELECT * FROM securities WHERE symbol='601229'").fetchone()
        assert row["current_price"] == pytest.approx(8.47)
        assert row["quote_status"] == "intraday"
        assert row["quote_source"] == "腾讯行情"
        assert row["close_date"] == ""
    holdings = client.get("/holdings").text
    assert "最新报价" in holdings and "14:21" in holdings and "刷新行情" in holdings

    close_now = datetime(2026, 12, 15, 15, 5, tzinfo=SHANGHAI)
    reset_quote_cache()
    result = refresh_quotes(
        force=True, now=close_now,
        fetcher=quote_fetcher(8.50, datetime(2026, 12, 15, 15, 0, tzinfo=SHANGHAI)),
    )
    assert result["updated"] == 1 and result["closed"] == 1
    with connect() as conn:
        row = conn.execute("SELECT * FROM securities WHERE symbol='601229'").fetchone()
        assert row["current_price"] == pytest.approx(8.50)
        assert row["close_price"] == pytest.approx(8.50)
        assert row["close_date"] == "2026-12-15"
        assert row["quote_status"] == "close"
    assert "收盘价" in client.get("/holdings").text

    reset_quote_cache()
    stale_result = refresh_quotes(
        now=datetime(2026, 12, 16, 14, 0, tzinfo=SHANGHAI),
        fetcher=quote_fetcher(8.10, datetime(2026, 12, 15, 15, 0, tzinfo=SHANGHAI)),
    )
    assert stale_result["updated"] == 0 and stale_result["skipped"] == 1

    def failed_fetch(codes):
        raise QuoteError("测试网络失败")

    reset_quote_cache()
    with pytest.raises(QuoteError):
        refresh_quotes(force=True, now=close_now, fetcher=failed_fetch)
    with connect() as conn:
        row = conn.execute("SELECT * FROM securities WHERE symbol='601229'").fetchone()
        assert row["current_price"] == pytest.approx(8.50)
        assert row["close_price"] == pytest.approx(8.50)


def test_quote_schedule_and_manual_refresh(client, monkeypatch):
    assert is_intraday(datetime(2026, 12, 15, 10, 0, tzinfo=SHANGHAI))
    assert not is_intraday(datetime(2026, 12, 15, 11, 45, tzinfo=SHANGHAI))
    assert auto_refresh_due(datetime(2026, 12, 15, 15, 35, tzinfo=SHANGHAI))
    assert not auto_refresh_due(datetime(2026, 12, 19, 10, 0, tzinfo=SHANGHAI))
    monkeypatch.setattr("app.main.refresh_quotes", lambda force: {
        "supported": 1, "updated": 1, "closed": 1, "skipped": 0, "quote_time": "2026-12-15 15:00:00",
    })
    response = client.post("/quotes/refresh", follow_redirects=True)
    assert response.status_code == 200
    assert "行情已更新 1 只证券" in response.text
    assert "1 只已记入收盘价" in response.text
