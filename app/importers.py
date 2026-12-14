from __future__ import annotations

import csv
import io
import sqlite3


def _float(row: dict, key: str, default: float = 0.0) -> float:
    value = row.get(key, "")
    return float(value) if str(value).strip() else default


def _optional_float(row: dict, key: str) -> float | None:
    value = row.get(key, "")
    return float(value) if str(value).strip() else None


def _security_id(conn: sqlite3.Connection, row: dict) -> int:
    result = conn.execute(
        "SELECT id FROM securities WHERE symbol = ? AND market = ?",
        (row["symbol"].strip().upper(), row["market"].strip().upper()),
    ).fetchone()
    if not result:
        raise ValueError(f"找不到证券 {row.get('market', '')}:{row.get('symbol', '')}")
    return result["id"]


def import_csv(conn: sqlite3.Connection, kind: str, content: bytes) -> int:
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("CSV 必须使用 UTF-8 编码") from exc
    rows = list(csv.DictReader(io.StringIO(text)))
    if not rows:
        raise ValueError("CSV 没有可导入的数据行")
    count = 0
    for row in rows:
        row = {str(k).strip(): (v or "").strip() for k, v in row.items() if k}
        if kind == "securities":
            conn.execute(
                "INSERT INTO securities(symbol, name, market, currency, current_price, broker_cost, "
                "broker_valuation_date, industry, roe, notes) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(market, symbol) DO UPDATE SET name=excluded.name, "
                "currency=excluded.currency, current_price=excluded.current_price, "
                "broker_cost=COALESCE(excluded.broker_cost,securities.broker_cost), "
                "broker_valuation_date=CASE WHEN excluded.broker_cost IS NOT NULL "
                "THEN excluded.broker_valuation_date ELSE securities.broker_valuation_date END, "
                "industry=excluded.industry, roe=excluded.roe, notes=excluded.notes",
                (row["symbol"].upper(), row["name"], row["market"].upper(),
                 row.get("currency", "CNY").upper(), _float(row, "current_price"),
                 _optional_float(row, "broker_cost"), row.get("broker_valuation_date", ""),
                 row.get("industry", ""), _float(row, "roe"), row.get("notes", "")),
            )
        elif kind == "transactions":
            security_id = _security_id(conn, row)
            values = (security_id, row["traded_on"], row["side"].upper(),
                      _float(row, "shares"), _float(row, "price"), _float(row, "fee"), row.get("note", ""))
            exists = conn.execute(
                "SELECT 1 FROM transactions WHERE security_id=? AND traded_on=? AND side=? "
                "AND shares=? AND price=? AND fee=? AND note=?", values
            ).fetchone()
            if exists:
                continue
            conn.execute(
                "INSERT INTO transactions(security_id, traded_on, side, shares, price, fee, note) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)", values
            )
        elif kind == "plans":
            security_id = _security_id(conn, row)
            conn.execute(
                "INSERT INTO dividend_plans(security_id, title, ex_date, record_date, pay_date, "
                "cash_per_share, tax_rate, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(security_id, ex_date, cash_per_share) DO UPDATE SET "
                "title=excluded.title, record_date=excluded.record_date, pay_date=excluded.pay_date, "
                "tax_rate=excluded.tax_rate, note=excluded.note",
                (security_id, row.get("title", ""), row["ex_date"], row.get("record_date", ""),
                 row["pay_date"], _float(row, "cash_per_share"), _float(row, "tax_rate"), row.get("note", "")),
            )
        elif kind == "receipts":
            security_id = _security_id(conn, row)
            gross = _float(row, "gross_amount")
            tax = _float(row, "tax_amount")
            net = _float(row, "net_amount", gross - tax)
            values = (security_id, row["received_on"], _float(row, "shares"), gross, tax, net, row.get("note", ""))
            exists = conn.execute(
                "SELECT 1 FROM receipts WHERE security_id=? AND received_on=? AND shares=? "
                "AND gross_amount=? AND tax_amount=? AND net_amount=? AND note=?", values
            ).fetchone()
            if exists:
                continue
            conn.execute(
                "INSERT INTO receipts(security_id, received_on, shares, gross_amount, tax_amount, net_amount, note) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)", values
            )
        elif kind == "expenses":
            exists = conn.execute(
                "SELECT 1 FROM expenses WHERE name=? AND category=? AND monthly_amount=?",
                (row["name"], row.get("category", "生活"), _float(row, "monthly_amount")),
            ).fetchone()
            if exists:
                continue
            conn.execute(
                "INSERT INTO expenses(name, category, monthly_amount) VALUES (?, ?, ?)",
                (row["name"], row.get("category", "生活"), _float(row, "monthly_amount")),
            )
        else:
            raise ValueError("不支持的导入类型")
        count += 1
    return count


CSV_HEADERS = {
    "securities": ["symbol", "name", "market", "currency", "current_price", "broker_cost", "broker_valuation_date", "industry", "roe", "notes"],
    "transactions": ["symbol", "market", "traded_on", "side", "shares", "price", "fee", "note"],
    "plans": ["symbol", "market", "title", "ex_date", "record_date", "pay_date", "cash_per_share", "tax_rate", "note"],
    "receipts": ["symbol", "market", "received_on", "shares", "gross_amount", "tax_amount", "net_amount", "note"],
    "expenses": ["name", "category", "monthly_amount"],
}


def export_csv(conn: sqlite3.Connection, kind: str) -> bytes:
    headers = CSV_HEADERS.get(kind)
    if not headers:
        raise ValueError("不支持的导出类型")
    queries = {
        "securities": "SELECT symbol,name,market,currency,current_price,broker_cost,broker_valuation_date,industry,roe,notes FROM securities ORDER BY market,symbol",
        "transactions": "SELECT s.symbol,s.market,t.traded_on,t.side,t.shares,t.price,t.fee,t.note FROM transactions t JOIN securities s ON s.id=t.security_id ORDER BY t.traded_on,t.id",
        "plans": "SELECT s.symbol,s.market,p.title,p.ex_date,p.record_date,p.pay_date,p.cash_per_share,p.tax_rate,p.note FROM dividend_plans p JOIN securities s ON s.id=p.security_id ORDER BY p.pay_date,p.id",
        "receipts": "SELECT s.symbol,s.market,r.received_on,r.shares,r.gross_amount,r.tax_amount,r.net_amount,r.note FROM receipts r JOIN securities s ON s.id=r.security_id ORDER BY r.received_on,r.id",
        "expenses": "SELECT name,category,monthly_amount FROM expenses ORDER BY id",
    }
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(headers)
    for row in conn.execute(queries[kind]):
        writer.writerow([row[key] for key in headers])
    return output.getvalue().encode("utf-8-sig")
