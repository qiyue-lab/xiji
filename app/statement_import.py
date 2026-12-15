from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
import uuid
from datetime import datetime, timedelta
from typing import Any

from .services import calculate_position, security_transactions

SUPPORTED_CATEGORIES = {"证券买入", "证券卖出", "红利入账", "股息红利差异扣税"}
_PENDING: dict[str, dict[str, Any]] = {}
PENDING_TTL_SECONDS = 30 * 60


def _text(value: Any) -> str:
    return re.sub(r"\s+", "", str(value or ""))


def _number(value: Any) -> float:
    normalized = _text(value).replace(",", "").replace("，", "")
    if not normalized:
        return 0.0
    try:
        return float(normalized)
    except ValueError as exc:
        raise ValueError(f"无法识别数值：{value}") from exc


def _date(value: Any) -> str:
    normalized = _text(value)
    for fmt in ("%Y%m%d", "%Y-%m-%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(normalized, fmt).date().isoformat()
        except ValueError:
            continue
    raise ValueError(f"无法识别日期：{value}")


def _fingerprint(kind: str, **values: Any) -> str:
    canonical = json.dumps(values, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(f"eastmoney|{kind}|{canonical}".encode("utf-8")).hexdigest()
    return digest[:32]


def _market(market_text: str) -> tuple[str, str]:
    if "港" in market_text:
        return "HK", "HKD"
    if "美" in market_text:
        return "US", "USD"
    return "A", "CNY"


def _closing_cost(opening_shares: float, opening_price: float, trades: list[dict]) -> float:
    shares = opening_shares
    cost = opening_shares * opening_price
    for trade in trades:
        quantity = trade["shares"]
        if trade["side"] == "BUY":
            shares += quantity
            cost += quantity * trade["price"] + trade["fee"]
        else:
            if quantity > shares + 1e-6:
                raise ValueError(f"{trade['symbol']} 在 {trade['traded_on']} 的卖出数量超过可反推持仓")
            average = cost / shares if shares else 0.0
            shares -= quantity
            cost -= average * quantity
            if shares < 1e-6:
                shares, cost = 0.0, 0.0
    return cost


def parse_statement(content: bytes) -> dict[str, Any]:
    """Parse an Eastmoney text PDF without retaining the PDF or identity fields."""
    if not content.startswith(b"%PDF-"):
        raise ValueError("请选择有效的 PDF 文件")
    try:
        import pymupdf
    except ImportError as exc:
        raise ValueError("PDF 解析组件未安装，请按 requirements.txt 安装依赖") from exc

    try:
        document = pymupdf.open(stream=content, filetype="pdf")
    except Exception as exc:
        raise ValueError("无法打开 PDF，文件可能已损坏") from exc

    summaries: list[dict[str, Any]] = []
    flows: list[dict[str, Any]] = []
    try:
        if document.needs_pass:
            raise ValueError("暂不支持加密 PDF，请先导出无密码的对账单")
        if len(document) > 100:
            raise ValueError("单次对账单不能超过 100 页")
        full_text = "\n".join(page.get_text() for page in document)
        if "东方财富证券" not in full_text or "股票明细对账单" not in full_text:
            raise ValueError("目前仅支持东方财富证券的股票明细对账单")
        interval = re.search(
            r"查询区间[：:]\s*(\d{4}/\d{2}/\d{2})\s*-\s*(\d{4}/\d{2}/\d{2})",
            full_text,
        )
        if not interval:
            raise ValueError("未找到对账单查询区间")
        range_start = _date(interval.group(1))
        range_end = _date(interval.group(2))
        if range_start > range_end:
            raise ValueError("对账单查询区间不正确")

        source_order = 0
        for page in document:
            for table in page.find_tables().tables:
                rows = table.extract()
                if not rows:
                    continue
                headers = [_text(cell) for cell in rows[0]]
                if {"证券代码", "证券名称", "持仓数量", "成本价"}.issubset(headers):
                    index = {name: headers.index(name) for name in headers}
                    for row in rows[1:]:
                        if len(row) < len(headers) or not _text(row[index["证券代码"]]):
                            continue
                        market, currency = _market(_text(row[index["交易市场"]]))
                        shares = _number(row[index["持仓数量"]])
                        current_price = _number(row[index["市价"]])
                        cost_price = _number(row[index["成本价"]])
                        value_header = next(
                            (name for name in ("市值", "期末市值", "持仓市值") if name in index), None
                        )
                        pnl_header = next(
                            (name for name in ("盈亏", "持仓盈亏", "浮动盈亏") if name in index), None
                        )
                        market_value = (
                            _number(row[index[value_header]]) if value_header else shares * current_price
                        )
                        unrealized = _number(row[index[pnl_header]]) if pnl_header else None
                        broker_cost = round(
                            market_value - unrealized if unrealized is not None else shares * cost_price,
                            6,
                        )
                        summaries.append({
                            "symbol": _text(row[index["证券代码"]]).upper(),
                            "name": _text(row[index["证券名称"]]),
                            "market": market,
                            "currency": currency,
                            "shares": shares,
                            "current_price": current_price,
                            "cost_price": cost_price,
                            "market_value": round(market_value, 6),
                            "unrealized": unrealized,
                            "broker_cost": broker_cost,
                        })
                elif {"发生日期", "买卖类别", "证券代码", "总发生金额"}.issubset(headers):
                    index = {name: headers.index(name) for name in headers}
                    for row in rows[1:]:
                        if len(row) < len(headers) or not _text(row[index["发生日期"]]).startswith("20"):
                            continue
                        source_order += 1
                        flows.append({
                            "date": _date(row[index["发生日期"]]),
                            "category": _text(row[index["买卖类别"]]),
                            "symbol": _text(row[index["证券代码"]]).upper(),
                            "name": _text(row[index["证券名称"]]),
                            "shares": _number(row[index["成交数量"]]),
                            "price": _number(row[index["成交价格"]]),
                            "amount": _number(row[index["总发生金额"]]),
                            "commission": _number(row[index["手续费"]]),
                            "stamp_tax": _number(row[index["印花税"]]),
                            "transfer_fee": _number(row[index["过户费"]]),
                            "balance": _number(row[index["资金余额"]]),
                            "source_order": source_order,
                        })
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"PDF 表格读取失败：{exc}") from exc
    finally:
        document.close()

    if not summaries and not flows:
        raise ValueError("未识别到持仓汇总或资金流水；扫描件和图片型 PDF 暂不支持")

    securities: dict[str, dict[str, Any]] = {}
    for item in summaries:
        securities[item["symbol"]] = {
            "symbol": item["symbol"], "name": item["name"], "market": item["market"],
            "currency": item["currency"], "current_price": item["current_price"],
            "broker_cost": item["broker_cost"], "broker_valuation_date": range_end,
        }
    for flow in flows:
        if flow["category"] not in SUPPORTED_CATEGORIES:
            continue
        securities.setdefault(flow["symbol"], {
            "symbol": flow["symbol"], "name": flow["name"], "market": "A",
            "currency": "CNY", "current_price": 0.0,
            "broker_cost": None, "broker_valuation_date": "",
        })

    groups: list[dict[str, Any]] = []
    ignored: list[dict[str, Any]] = []
    warnings: list[str] = []
    for flow in flows:
        if flow["category"] not in SUPPORTED_CATEGORIES:
            ignored.append(flow)

    trades_by_symbol: dict[str, list[dict[str, Any]]] = {}
    for flow in flows:
        if flow["category"] not in ("证券买入", "证券卖出"):
            continue
        side = "BUY" if flow["category"] == "证券买入" else "SELL"
        fingerprint = _fingerprint(
            "transaction", date=flow["date"], side=side, symbol=flow["symbol"],
            shares=flow["shares"], price=flow["price"], amount=flow["amount"],
            commission=flow["commission"], stamp_tax=flow["stamp_tax"],
            transfer_fee=flow["transfer_fee"], balance=flow["balance"],
        )
        trade = {
            "id": fingerprint, "fingerprint": fingerprint, "components": [fingerprint],
            "kind": "transaction", "symbol": flow["symbol"], "name": flow["name"],
            "traded_on": flow["date"], "side": side, "shares": flow["shares"],
            "price": flow["price"],
            "fee": round(flow["commission"] + flow["stamp_tax"] + flow["transfer_fee"], 6),
            "amount": flow["amount"], "source_order": flow["source_order"],
            "note": f"东方财富对账单 {range_start} 至 {range_end}",
        }
        groups.append(trade)
        trades_by_symbol.setdefault(flow["symbol"], []).append(trade)

    opening_date = (datetime.strptime(range_start, "%Y-%m-%d").date() - timedelta(days=1)).isoformat()
    skipped_opening_symbols: set[str] = set()
    for summary in summaries:
        symbol = summary["symbol"]
        trades = sorted(
            trades_by_symbol.get(symbol, []),
            key=lambda item: (item["traded_on"], -item["source_order"]),
        )
        net_shares = sum(
            item["shares"] if item["side"] == "BUY" else -item["shares"] for item in trades
        )
        opening_shares = round(summary["shares"] - net_shares, 6)
        if opening_shares < -1e-6:
            skipped_opening_symbols.add(symbol)
            warnings.append(
                f"{symbol} {summary['name']}：持仓汇总与查询区间不对应，未生成期初持仓；"
                "可能与打印日持仓或相邻对账单有关，请结合首尾相接的文件核对导入"
            )
            continue
        if opening_shares <= 1e-6:
            continue
        opening_price = summary["cost_price"]
        if trades:
            cost_at_zero = _closing_cost(opening_shares, 0.0, trades)
            cost_at_one = _closing_cost(opening_shares, 1.0, trades)
            coefficient = cost_at_one - cost_at_zero
            target_cost = summary["shares"] * summary["cost_price"]
            if abs(coefficient) > 1e-8:
                opening_price = (target_cost - cost_at_zero) / coefficient
            if opening_price < -1e-6:
                skipped_opening_symbols.add(symbol)
                warnings.append(
                    f"{symbol} {summary['name']}：券商成本可能已摊入历史卖出盈亏，"
                    "无法可靠反推非负期初成本，已跳过期初持仓；请先导入更早的对账单"
                )
                continue
            opening_price = max(0.0, opening_price)
        opening_price = round(opening_price, 6)
        fingerprint = _fingerprint(
            "opening", date=opening_date, symbol=symbol,
            shares=opening_shares, price=opening_price,
        )
        groups.append({
            "id": fingerprint, "fingerprint": fingerprint, "components": [fingerprint],
            "kind": "opening", "symbol": symbol, "name": summary["name"],
            "traded_on": opening_date, "side": "BUY", "shares": opening_shares,
            "price": opening_price, "fee": 0.0, "source_order": -1,
            "note": f"东方财富对账单期初持仓；按 {range_end} 期末成本反推",
        })

    for summary in summaries:
        if summary["symbol"] in skipped_opening_symbols:
            continue
        opening = next((
            item for item in groups
            if item["kind"] == "opening" and item["symbol"] == summary["symbol"]
        ), None)
        trades = sorted(
            trades_by_symbol.get(summary["symbol"], []),
            key=lambda item: (item["traded_on"], -item["source_order"]),
        )
        opening_shares = opening["shares"] if opening else 0.0
        opening_price = opening["price"] if opening else 0.0
        final_cost = _closing_cost(opening_shares, opening_price, trades)
        if summary["shares"] > 0:
            calculated_price = final_cost / summary["shares"]
            if abs(calculated_price - summary["cost_price"]) > 0.005:
                warnings.append(
                    f"{summary['symbol']} {summary['name']}：券商成本价 {summary['cost_price']:.3f}，"
                    f"按应用移动加权口径为 {calculated_price:.3f}；将保留流水计算结果，"
                    "差异可能来自已实现盈亏或券商成本算法"
                )

    receipts: list[dict[str, Any]] = []
    chronological = sorted(flows, key=lambda item: (item["date"], -item["source_order"]))
    for flow in chronological:
        if flow["category"] == "红利入账":
            gross = round(flow["amount"], 6)
            if gross <= 0 or flow["shares"] < 0:
                warnings.append(f"{flow['date']} {flow['symbol']} 的红利入账金额或股数异常，未导入")
                continue
            fingerprint = _fingerprint(
                "receipt", date=flow["date"], symbol=flow["symbol"], shares=flow["shares"],
                price=flow["price"], amount=flow["amount"], balance=flow["balance"],
            )
            receipt = {
                "id": fingerprint, "fingerprint": fingerprint, "components": [fingerprint],
                "kind": "receipt", "symbol": flow["symbol"], "name": flow["name"],
                "received_on": flow["date"], "shares": flow["shares"],
                "cash_per_share": flow["price"], "gross_amount": gross,
                "tax_amount": 0.0, "net_amount": gross, "tax_entries": [],
                "source_order": flow["source_order"],
                "note": "东方财富对账单红利入账" + (
                    "；流水未提供参与股数" if flow["shares"] <= 0 else ""
                ),
            }
            receipts.append(receipt)
            groups.append(receipt)
        elif flow["category"] == "股息红利差异扣税":
            candidates = [
                item for item in receipts
                if item["symbol"] == flow["symbol"] and item["received_on"] <= flow["date"]
            ]
            if not candidates:
                warnings.append(f"{flow['date']} {flow['symbol']} 的差异扣税找不到对应红利，未自动归集")
                continue
            receipt = max(candidates, key=lambda item: (item["received_on"], item["source_order"]))
            tax = round(abs(flow["amount"]), 6)
            fingerprint = _fingerprint(
                "dividend_tax", date=flow["date"], symbol=flow["symbol"],
                amount=flow["amount"], balance=flow["balance"],
            )
            receipt["tax_entries"].append({
                "fingerprint": fingerprint, "date": flow["date"], "amount": tax,
            })
            receipt["components"].append(fingerprint)
            receipt["tax_amount"] = round(receipt["tax_amount"] + tax, 6)
            receipt["net_amount"] = round(receipt["gross_amount"] - receipt["tax_amount"], 6)
            if receipt["net_amount"] < -1e-6:
                raise ValueError(f"{flow['symbol']} 的差异扣税超过红利总额，请人工核对")
            receipt["note"] = (
                f"东方财富对账单红利入账；已合并 {len(receipt['tax_entries'])} 笔差异扣税"
                + ("；流水未提供参与股数" if receipt["shares"] <= 0 else "")
            )

    kind_order = {"opening": 0, "transaction": 1, "receipt": 2}
    groups.sort(key=lambda item: (
        item.get("traded_on") or item.get("received_on"), kind_order[item["kind"]],
        -item.get("source_order", 0),
    ))
    return {
        "broker": "东方财富证券", "range_start": range_start, "range_end": range_end,
        "securities": sorted(securities.values(), key=lambda item: item["symbol"]),
        "summaries": summaries, "groups": groups, "warnings": warnings,
        "ignored_count": len(ignored),
        "counts": {
            "securities": len(securities),
            "opening": sum(item["kind"] == "opening" for item in groups),
            "transactions": sum(item["kind"] == "transaction" for item in groups),
            "receipts": sum(item["kind"] == "receipt" for item in groups),
            "taxes": sum(len(item.get("tax_entries", [])) for item in groups),
            "ignored": len(ignored),
        },
    }


def remember_statement(payload: dict[str, Any]) -> str:
    now = time.time()
    for token in [key for key, value in _PENDING.items() if now - value["created"] > PENDING_TTL_SECONDS]:
        _PENDING.pop(token, None)
    while len(_PENDING) >= 5:
        _PENDING.pop(next(iter(_PENDING)))
    token = uuid.uuid4().hex
    _PENDING[token] = {"created": now, "payload": payload}
    return token


def pending_statement(token: str) -> dict[str, Any] | None:
    pending = _PENDING.get(token)
    if not pending:
        return None
    if time.time() - pending["created"] > PENDING_TTL_SECONDS:
        _PENDING.pop(token, None)
        return None
    return pending["payload"]


def discard_statement(token: str) -> None:
    _PENDING.pop(token, None)


def annotate_preview(conn: sqlite3.Connection, payload: dict[str, Any]) -> None:
    for group in payload["groups"]:
        placeholders = ",".join("?" for _ in group["components"])
        existing = conn.execute(
            f"SELECT fingerprint FROM statement_entries WHERE fingerprint IN ({placeholders})",
            group["components"],
        ).fetchall()
        existing_keys = {row["fingerprint"] for row in existing}
        primary_exists = group["fingerprint"] in existing_keys
        new_components = [key for key in group["components"] if key not in existing_keys]
        if primary_exists and not new_components:
            group["status"] = "已导入"
            group["actionable"] = False
        elif primary_exists:
            group["status"] = "更新扣税"
            group["actionable"] = True
        else:
            group["status"] = "待导入"
            group["actionable"] = True
    payload["actionable_count"] = sum(item["actionable"] for item in payload["groups"])


def import_statement(
    conn: sqlite3.Connection, payload: dict[str, Any], selected_ids: list[str],
) -> dict[str, int]:
    selected = set(selected_ids)
    groups = [item for item in payload["groups"] if item["id"] in selected]
    if not groups:
        raise ValueError("请至少选择一条待导入记录")
    group_ids = {item["id"] for item in payload["groups"]}
    if not selected.issubset(group_ids):
        raise ValueError("导入选择已失效，请重新上传对账单")

    symbols = {item["symbol"] for item in groups}
    securities = [item for item in payload["securities"] if item["symbol"] in symbols]
    for item in securities:
        conn.execute(
            "INSERT INTO securities(symbol,name,market,currency,current_price,broker_cost,"
            "broker_valuation_date,quote_source,quote_status,notes) VALUES (?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(market,symbol) DO UPDATE SET name=excluded.name, "
            "current_price=CASE WHEN excluded.current_price>0 THEN excluded.current_price ELSE securities.current_price END, "
            "broker_cost=COALESCE(excluded.broker_cost,securities.broker_cost), "
            "broker_valuation_date=CASE WHEN excluded.broker_cost IS NOT NULL "
            "THEN excluded.broker_valuation_date ELSE securities.broker_valuation_date END, "
            "quote_source=CASE WHEN excluded.current_price>0 THEN '券商对账单' ELSE securities.quote_source END, "
            "quote_status=CASE WHEN excluded.current_price>0 THEN 'statement' ELSE securities.quote_status END",
            (item["symbol"], item["name"], item["market"], item["currency"],
             item["current_price"], item.get("broker_cost"), item.get("broker_valuation_date", ""),
             "券商对账单", "statement", "由东方财富 PDF 对账单导入"),
        )
    security_ids = {
        row["symbol"]: row["id"] for row in conn.execute(
            f"SELECT id,symbol FROM securities WHERE symbol IN ({','.join('?' for _ in symbols)})",
            sorted(symbols),
        )
    }

    batch_id = uuid.uuid4().hex
    conn.execute(
        "INSERT INTO statement_batches(id,broker,range_start,range_end) VALUES (?,?,?,?)",
        (batch_id, payload["broker"], payload["range_start"], payload["range_end"]),
    )
    result = {
        "added": 0, "updated": 0, "skipped": 0, "opening": 0,
        "transactions": 0, "receipts": 0, "taxes": 0,
    }

    def entry_exists(fingerprint: str) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM statement_entries WHERE fingerprint=?", (fingerprint,),
        ).fetchone()

    def add_entry(fingerprint: str, kind: str, table: str, business_id: int) -> None:
        conn.execute(
            "INSERT INTO statement_entries(fingerprint,batch_id,kind,business_table,business_id) "
            "VALUES (?,?,?,?,?)", (fingerprint, batch_id, kind, table, business_id),
        )

    touched_securities: set[int] = set()
    for group in groups:
        security_id = security_ids[group["symbol"]]
        primary = entry_exists(group["fingerprint"])
        if group["kind"] in ("opening", "transaction"):
            if primary:
                result["skipped"] += 1
                continue
            cursor = conn.execute(
                "INSERT INTO transactions(security_id,traded_on,side,shares,price,fee,note) "
                "VALUES (?,?,?,?,?,?,?)",
                (security_id, group["traded_on"], group["side"], group["shares"],
                 group["price"], group["fee"], group["note"]),
            )
            add_entry(group["fingerprint"], group["kind"], "transactions", cursor.lastrowid)
            touched_securities.add(security_id)
            result["added"] += 1
            result["opening" if group["kind"] == "opening" else "transactions"] += 1
            continue

        new_taxes = [
            item for item in group.get("tax_entries", []) if not entry_exists(item["fingerprint"])
        ]
        if primary:
            if not new_taxes:
                result["skipped"] += 1
                continue
            receipt_id = primary["business_id"]
            additional_tax = round(sum(item["amount"] for item in new_taxes), 6)
            conn.execute(
                "UPDATE receipts SET tax_amount=round(tax_amount+?,6), "
                "net_amount=round(gross_amount-tax_amount-?,6), note=? WHERE id=?",
                (additional_tax, additional_tax, group["note"], receipt_id),
            )
            for tax in new_taxes:
                add_entry(tax["fingerprint"], "dividend_tax", "receipts", receipt_id)
            result["updated"] += 1
            result["taxes"] += len(new_taxes)
            continue

        cursor = conn.execute(
            "INSERT INTO receipts(security_id,received_on,shares,gross_amount,tax_amount,net_amount,note) "
            "VALUES (?,?,?,?,?,?,?)",
            (security_id, group["received_on"], group["shares"], group["gross_amount"],
             group["tax_amount"], group["net_amount"], group["note"]),
        )
        receipt_id = cursor.lastrowid
        for component in group["components"]:
            kind = "dividend_tax" if component != group["fingerprint"] else "receipt"
            add_entry(component, kind, "receipts", receipt_id)
        result["added"] += 1
        result["receipts"] += 1
        result["taxes"] += len(group.get("tax_entries", []))

    for security_id in touched_securities:
        calculate_position(security_transactions(conn, security_id))

    conn.execute(
        "UPDATE statement_batches SET added_count=?, skipped_count=? WHERE id=?",
        (result["added"] + result["updated"], result["skipped"], batch_id),
    )
    return result
