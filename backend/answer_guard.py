"""Numeric grounding check: money figures in an answer must come from the request or tool results."""
from decimal import Decimal, InvalidOperation
import json
import re

MONEY = re.compile(r"([¥￥])?\s*(-?\d+(?:,\d{3})*(?:\.\d+)?)\s*(万)?\s*(元|块)?(?!\s*[%％倍折])")
NUMBER = re.compile(r"-?\d+(?:,\d{3})*(?:\.\d+)?")
MONEY_KEYS = {"amount", "income", "expense", "balance"}


def _dec(text):
    try:
        return Decimal(text.replace(",", ""))
    except InvalidOperation:
        return None


def evidence_values(payloads, question="", texts=()):
    """Collect every number the answer may legitimately quote, in yuan."""
    values = set()

    def walk(node, key=""):
        if isinstance(node, dict):
            for k, v in node.items():
                walk(v, k)
        elif isinstance(node, list):
            for v in node:
                walk(v, key)
        elif isinstance(node, bool) or node is None:
            return
        elif isinstance(node, (int, float)):
            value = Decimal(str(node))
            values.add(abs(value / 100) if key.endswith("_cents") else abs(value))
        elif isinstance(node, str):
            if key in MONEY_KEYS or key.endswith("amount"):
                value = _dec(node)
                if value is not None:
                    values.add(abs(value))
    for payload in payloads:
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError:
                payload = {}
        walk(payload)
    for text in (question, *texts):
        for match in NUMBER.findall(text or ""):
            value = _dec(match)
            if value is not None:
                values.add(abs(value))
    return values


def unsupported_amounts(answer, evidence):
    """Return money-looking figures in the answer that no evidence value supports."""
    found = []
    for match in MONEY.finditer(answer or ""):
        symbol, number, wan, unit = match.groups()
        if not (symbol or unit or wan):
            if "." not in number:
                continue  # Bare integers are usually dates, counts or ranks.
            tail = (answer or "")[match.end():match.end() + 2].lstrip()
            if tail[:1] in "%％倍折":
                continue
        value = _dec(number)
        if value is None:
            continue
        value = abs(value)
        if wan:
            places = -value.as_tuple().exponent if value.as_tuple().exponent < 0 else 0
            tolerance = Decimal(5) * Decimal(10) ** (3 - places)
            ok = any(abs(v - value * 10000) <= tolerance for v in evidence)
        else:
            ok = any(abs(v - value) < Decimal("0.005") for v in evidence)
        if not ok:
            found.append(f"{number}{'万' if wan else ''}{unit or ('元' if symbol else '')}")
    return found
