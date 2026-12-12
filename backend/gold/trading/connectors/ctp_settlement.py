"""Validate an opaque CTP settlement statement without exposing its contents."""

import hashlib


def settlement_fragment(row) -> dict:
    content = row.Content
    if isinstance(content, str):
        if '\ufffd' in content:
            raise ValueError("结算单分包含无法解码的字符")
        content = content.encode("utf-8")
        encoding = "utf-8"
    elif isinstance(content, bytes):
        encoding = "raw"
    else:
        raise ValueError("柜台结算单分包格式无效")
    return {
        "trading_day": row.TradingDay, "broker_id": row.BrokerID, "investor_id": row.InvestorID,
        "settlement_id": row.SettlementID, "account_id": row.AccountID, "currency": row.CurrencyID,
        "sequence": row.SequenceNo,
        "encoding": encoding, "content": content.rstrip(b"\0"),
    }


def settlement_receipt(fragments: list[dict], trading_day: str, broker_id: str, investor_id: str) -> dict | None:
    if not fragments:
        return None
    ordered = {}
    statement_fields = ("settlement_id", "account_id", "currency", "encoding")
    statement = tuple(fragments[0][field] for field in statement_fields)
    if type(fragments[0]["settlement_id"]) is not int or fragments[0]["settlement_id"] < 0:
        raise ValueError("柜台结算单编号无效")
    for fragment in fragments:
        if (fragment["trading_day"], fragment["broker_id"], fragment["investor_id"]) != (
            trading_day, broker_id, investor_id,
        ):
            raise ValueError("结算单响应与请求的交易日或账户不一致")
        if tuple(fragment[field] for field in statement_fields) != statement:
            raise ValueError("结算单响应混有不同结算单或正文格式")
        sequence, content = fragment["sequence"], fragment["content"]
        if type(sequence) is not int or sequence < 0 or not content:
            raise ValueError("结算单包含无效序号或空分包")
        if sequence in ordered and ordered[sequence] != content:
            raise ValueError("结算单相同分包序号的内容不一致")
        ordered[sequence] = content
    sequence_numbers = sorted(ordered)
    start = sequence_numbers[0]
    if start not in (0, 1) or any(sequence != start + index for index, sequence in enumerate(sequence_numbers)):
        raise ValueError("结算单分包序号不连续")
    # Hash the delivered body without decoding byte fragments individually.
    content = b"".join(ordered[sequence] for sequence in sequence_numbers)
    if not content.strip():
        raise ValueError("结算单正文为空")
    return {
        "content_sha256": hashlib.sha256(content).hexdigest(),
        "fragment_count": len(sequence_numbers),
        "content_bytes": len(content),
    }
