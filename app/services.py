from __future__ import annotations

import math
import sqlite3
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Iterable

from .db import get_setting


def today() -> date:
    return date.today()


def parse_date(value: str) -> date:
    return datetime.strptime(value, "%Y-%m-%d").date()


def fx_rate(conn: sqlite3.Connection, currency: str) -> float:
    try:
        return max(0.0, float(get_setting(conn, f"fx_{currency}", "1")))
    except ValueError:
        return 1.0


def calculate_position(transactions: Iterable[sqlite3.Row | dict], as_of: str | None = None) -> dict:
    shares = 0.0
    cost = 0.0
    realized = 0.0
    for item in transactions:
        if as_of and item["traded_on"] > as_of:
            continue
        quantity = float(item["shares"])
        price = float(item["price"])
        fee = float(item["fee"])
        if item["side"] == "BUY":
            shares += quantity
            cost += quantity * price + fee
        else:
            if quantity > shares + 1e-8:
                raise ValueError(f"{item['traded_on']} 卖出数量超过当时持仓")
            average = cost / shares if shares else 0.0
            shares -= quantity
            cost -= average * quantity
            realized += quantity * price - fee - average * quantity
            if shares < 1e-8:
                shares = 0.0
                cost = 0.0
    return {
        "shares": shares,
        "cost": cost,
        "average_cost": cost / shares if shares else 0.0,
        "realized": realized,
    }


def security_transactions(conn: sqlite3.Connection, security_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM transactions WHERE security_id = ? ORDER BY traded_on, id",
        (security_id,),
    ).fetchall()


def position_at(conn: sqlite3.Connection, security_id: int, as_of: str) -> dict:
    return calculate_position(security_transactions(conn, security_id), as_of)


def broker_valuation(conn: sqlite3.Connection, security: sqlite3.Row | dict) -> dict:
    """Roll a broker cost snapshot forward using subsequent net cash flows."""
    base_cost = float(security["broker_cost"])
    snapshot_date = security["broker_valuation_date"]
    if not snapshot_date:
        return {
            "cost": base_cost, "base_cost": base_cost,
            "trade_adjustment": 0.0, "dividend_adjustment": 0.0, "rolled": False,
        }
    trade_adjustment = float(conn.execute(
        "SELECT COALESCE(SUM(CASE WHEN side='BUY' THEN shares*price+fee "
        "ELSE fee-shares*price END),0) FROM transactions "
        "WHERE security_id=? AND traded_on>?",
        (security["id"], snapshot_date),
    ).fetchone()[0])
    dividend_adjustment = float(conn.execute(
        "SELECT COALESCE(SUM(net_amount),0) FROM receipts "
        "WHERE security_id=? AND received_on>?",
        (security["id"], snapshot_date),
    ).fetchone()[0])
    return {
        "cost": round(base_cost + trade_adjustment - dividend_adjustment, 6),
        "base_cost": base_cost,
        "trade_adjustment": trade_adjustment,
        "dividend_adjustment": dividend_adjustment,
        "rolled": abs(trade_adjustment) > 1e-8 or abs(dividend_adjustment) > 1e-8,
    }


def get_positions(conn: sqlite3.Connection, include_zero: bool = False) -> list[dict]:
    result = []
    securities = conn.execute(
        "SELECT * FROM securities WHERE is_active = 1 ORDER BY market, symbol"
    ).fetchall()
    for security in securities:
        position = calculate_position(security_transactions(conn, security["id"]))
        if not include_zero and position["shares"] <= 0:
            continue
        price = float(security["current_price"])
        rate = fx_rate(conn, security["currency"])
        market_value = position["shares"] * price
        book_cost = position["cost"]
        book_unrealized = market_value - book_cost
        has_broker_cost = security["broker_cost"] is not None and position["shares"] > 0
        broker = broker_valuation(conn, security) if has_broker_cost else None
        valuation_cost = broker["cost"] if broker else book_cost
        unrealized = market_value - valuation_cost
        result.append({
            **dict(security),
            **position,
            "market_value": market_value,
            "market_value_cny": market_value * rate,
            "cost_cny": book_cost * rate,
            "valuation_cost": valuation_cost,
            "valuation_cost_cny": valuation_cost * rate,
            "average_cost": valuation_cost / position["shares"] if position["shares"] else 0,
            "book_average_cost": position["average_cost"],
            "book_unrealized": book_unrealized,
            "has_broker_cost": has_broker_cost,
            "broker_base_cost": broker["base_cost"] if broker else None,
            "broker_trade_adjustment": broker["trade_adjustment"] if broker else 0.0,
            "broker_dividend_adjustment": broker["dividend_adjustment"] if broker else 0.0,
            "broker_cost_rolled": broker["rolled"] if broker else False,
            "unrealized": unrealized,
            "unrealized_pct": unrealized / valuation_cost * 100 if valuation_cost else 0,
            "fx_rate": rate,
        })
    return result


def expected_for_plan(conn: sqlite3.Connection, plan: sqlite3.Row | dict) -> dict:
    position = position_at(conn, plan["security_id"], plan["ex_date"])
    shares = position["shares"]
    gross = shares * float(plan["cash_per_share"])
    tax = gross * float(plan["tax_rate"])
    return {"shares": shares, "gross": gross, "tax": tax, "net": gross - tax}


def dividend_summary(conn: sqlite3.Connection, year: int | None = None) -> dict:
    year = year or today().year
    first, last = f"{year}-01-01", f"{year}-12-31"
    receipts = conn.execute(
        "SELECT r.*, s.name, s.symbol, s.market, s.currency "
        "FROM receipts r JOIN securities s ON s.id = r.security_id "
        "WHERE r.received_on BETWEEN ? AND ? ORDER BY r.received_on, r.id",
        (first, last),
    ).fetchall()
    plans = conn.execute(
        "SELECT p.*, s.name, s.symbol, s.market, s.currency, s.current_price, "
        "r.id AS receipt_id, r.received_on "
        "FROM dividend_plans p JOIN securities s ON s.id = p.security_id "
        "LEFT JOIN receipts r ON r.plan_id = p.id "
        "WHERE p.pay_date BETWEEN ? AND ? ORDER BY p.pay_date, p.id",
        (first, last),
    ).fetchall()

    received = 0.0
    expected = 0.0
    monthly_received = [0.0] * 12
    monthly_expected = [0.0] * 12
    pending = []
    for row in receipts:
        amount = float(row["net_amount"]) * fx_rate(conn, row["currency"])
        received += amount
        monthly_received[parse_date(row["received_on"]).month - 1] += amount
    for plan in plans:
        if plan["receipt_id"] or plan["status"] == "cancelled":
            continue
        estimate = expected_for_plan(conn, plan)
        if estimate["shares"] <= 0:
            continue
        amount = estimate["net"] * fx_rate(conn, plan["currency"])
        expected += amount
        monthly_expected[parse_date(plan["pay_date"]).month - 1] += amount
        pending.append({**dict(plan), **estimate, "net_cny": amount})

    positions = get_positions(conn)
    total_cost = sum(p["valuation_cost_cny"] for p in positions)
    total_value = sum(p["market_value_cny"] for p in positions)
    future = [p for p in pending if p["pay_date"] >= today().isoformat()]
    future.sort(key=lambda p: p["pay_date"])
    return {
        "year": year,
        "received": received,
        "expected": expected,
        "forecast": received + expected,
        "monthly_received": monthly_received,
        "monthly_expected": monthly_expected,
        "pending": sorted(pending, key=lambda p: p["pay_date"]),
        "next_payment": future[0] if future else None,
        "total_cost": total_cost,
        "total_value": total_value,
        "yield_on_cost": (received + expected) / total_cost * 100 if total_cost else 0.0,
        "current_yield": (received + expected) / total_value * 100 if total_value else 0.0,
    }


def expense_coverage(conn: sqlite3.Connection, annual_dividend: float) -> dict:
    expenses = conn.execute(
        "SELECT * FROM expenses WHERE is_active = 1 ORDER BY monthly_amount DESC, id"
    ).fetchall()
    items = []
    annual_total = 0.0
    for row in expenses:
        annual = float(row["monthly_amount"]) * 12
        annual_total += annual
        items.append({
            **dict(row),
            "annual_amount": annual,
            "coverage": annual_dividend / annual * 100 if annual else 0.0,
        })
    return {
        "items": items,
        "annual_total": annual_total,
        "coverage": annual_dividend / annual_total * 100 if annual_total else 0.0,
        "remaining": max(0.0, annual_total - annual_dividend),
    }


def compound_simulation(
    initial: float,
    monthly_investment: float,
    dividend_yield: float,
    annual_growth: float,
    years: int,
) -> list[dict]:
    initial = max(0.0, initial)
    monthly_investment = max(0.0, monthly_investment)
    dividend_yield = max(0.0, dividend_yield) / 100
    annual_growth = max(-0.99, annual_growth) / 100
    years = min(100, max(1, years))
    balance = initial
    rows = []
    for year in range(1, years + 1):
        contribution = monthly_investment * 12
        current_yield = dividend_yield * ((1 + annual_growth) ** (year - 1))
        dividends = (balance + contribution / 2) * current_yield
        balance += contribution + dividends
        rows.append({
            "year": year,
            "balance": balance,
            "annual_dividend": dividends,
            "monthly_dividend": dividends / 12,
            "contribution": contribution,
            "yield": current_yield * 100,
        })
    return rows


def annual_dividend_history(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT substr(received_on, 1, 4) AS year, SUM(net_amount) AS amount "
        "FROM receipts GROUP BY year ORDER BY year"
    ).fetchall()
    return [{"year": int(row["year"]), "amount": float(row["amount"])} for row in rows]


def allocation(positions: list[dict]) -> list[dict]:
    total = sum(p["market_value_cny"] for p in positions)
    if not total:
        return []
    return sorted([
        {"name": p["name"], "value": p["market_value_cny"], "percent": p["market_value_cny"] / total * 100}
        for p in positions
    ], key=lambda item: item["value"], reverse=True)
