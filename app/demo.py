from __future__ import annotations

import sqlite3
from datetime import timedelta

from .db import set_setting
from .services import today


def seed_demo(conn: sqlite3.Connection) -> None:
    current = today()
    year = current.year
    securities = [
        ("DEMO-A", "示例银行", "A", "CNY", 12.50, "金融", 12.8, "仅用于功能演示，并非真实证券"),
        ("DEMO-E", "示例能源", "A", "CNY", 28.00, "能源", 15.2, "仅用于功能演示，并非真实证券"),
        ("DEMO-H", "示例电讯", "HK", "HKD", 68.00, "通信", 11.5, "仅用于功能演示，并非真实证券"),
        ("DEMO-U", "示例消费", "US", "USD", 55.00, "消费", 18.0, "仅用于功能演示，并非真实证券"),
    ]
    ids = {}
    for row in securities:
        cursor = conn.execute(
            "INSERT INTO securities(symbol, name, market, currency, current_price, industry, roe, notes) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", row
        )
        ids[row[0]] = cursor.lastrowid

    transactions = [
        ("DEMO-A", f"{year - 1}-03-15", 1200, 10.2, 5),
        ("DEMO-A", f"{year}-01-12", 300, 11.1, 5),
        ("DEMO-E", f"{year - 1}-06-20", 500, 23.5, 5),
        ("DEMO-H", f"{year}-02-08", 400, 61.0, 30),
        ("DEMO-U", f"{year}-03-18", 60, 48.0, 1),
    ]
    for symbol, traded_on, shares, price, fee in transactions:
        conn.execute(
            "INSERT INTO transactions(security_id, traded_on, side, shares, price, fee, note) "
            "VALUES (?, ?, 'BUY', ?, ?, ?, '演示买入')",
            (ids[symbol], traded_on, shares, price, fee),
        )

    plans = [
        ("DEMO-A", "年度现金分红", f"{year}-06-10", f"{year}-06-20", 0.65, 0),
        ("DEMO-E", "中期现金分红", f"{year}-09-12", f"{year}-09-26", 0.90, 0),
        ("DEMO-H", "年度现金分红", f"{year}-10-15", f"{year}-11-05", 2.40, 0.10),
        ("DEMO-A", "特别现金分红", f"{year}-12-20", (current + timedelta(days=20)).isoformat(), 0.20, 0),
        ("DEMO-U", "季度现金分红", f"{year}-11-10", f"{year}-12-10", 0.45, 0.10),
    ]
    plan_ids = {}
    for symbol, title, ex_date, pay_date, cash, tax in plans:
        cursor = conn.execute(
            "INSERT INTO dividend_plans(security_id, title, ex_date, pay_date, cash_per_share, tax_rate, note) "
            "VALUES (?, ?, ?, ?, ?, ?, '演示分红方案')",
            (ids[symbol], title, ex_date, pay_date, cash, tax),
        )
        plan_ids[(symbol, ex_date)] = cursor.lastrowid

    receipts = [
        ("DEMO-A", f"{year}-06-10", 1500, 975, 0),
        ("DEMO-E", f"{year}-09-12", 500, 450, 0),
        ("DEMO-H", f"{year}-10-15", 400, 960, 96),
        ("DEMO-U", f"{year}-11-10", 60, 27, 2.7),
    ]
    for symbol, ex_date, shares, gross, tax in receipts:
        plan_id = plan_ids[(symbol, ex_date)]
        pay_date = conn.execute("SELECT pay_date FROM dividend_plans WHERE id = ?", (plan_id,)).fetchone()[0]
        conn.execute(
            "INSERT INTO receipts(plan_id, security_id, received_on, shares, gross_amount, tax_amount, net_amount, note) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, '演示到账')",
            (plan_id, ids[symbol], pay_date, shares, gross, tax, gross - tax),
        )

    for name, category, amount in [
        ("住房与物业", "居住", 2500),
        ("日常餐饮", "生活", 1200),
        ("交通出行", "生活", 350),
        ("水电网络", "账单", 450),
    ]:
        conn.execute(
            "INSERT INTO expenses(name, category, monthly_amount) VALUES (?, ?, ?)",
            (name, category, amount),
        )
    set_setting(conn, "fx_HKD", "0.92")
    set_setting(conn, "fx_USD", "7.20")
    set_setting(conn, "demo_mode", "1")
