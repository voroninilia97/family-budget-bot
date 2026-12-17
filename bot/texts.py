"""Форматирование ответов бота и подсчёт статистики."""
from __future__ import annotations

from collections import defaultdict
from datetime import date

MONTHS = ["январь", "февраль", "март", "апрель", "май", "июнь", "июль",
          "август", "сентябрь", "октябрь", "ноябрь", "декабрь"]


def money(amount: float, currency: str) -> str:
    if abs(amount - round(amount)) < 0.005:
        s = f"{round(amount):,}".replace(",", " ")
    else:
        s = f"{amount:,.2f}".replace(",", " ").replace(".", ",")
    return f"{s} {currency}"


def short_date(iso: str) -> str:
    y, m, d = iso.split("-")
    return f"{d}.{m}"


def op_line(op: dict, today: date | None = None) -> str:
    sign = "🔻" if op["type"] == "expense" else "🟢"
    parts = [f"{sign} {money(op['amount'], op['currency'])}", op["category"]]
    if op.get("comment"):
        parts.append(op["comment"])
    line = " · ".join(parts)
    if today is None or op["date"] != today.isoformat():
        line += f" · {short_date(op['date'])}"
    return line


def batch_text(ops: list[dict], transcript: str, today: date, undone: bool = False) -> str:
    n = len(ops)
    if undone:
        head = "❌ Отменено, из таблицы удалил:"
    elif n == 1:
        head = "✅ Записал:"
    else:
        head = f"✅ Записал {n} операции:" if 2 <= n <= 4 else f"✅ Записал {n} операций:"
    lines = [head]
    for i, op in enumerate(ops, 1):
        prefix = f"{i}. " if n > 1 else ""
        line = prefix + op_line(op, today)
        lines.append(f"<s>{escape(line)}</s>" if undone else escape(line))
    if transcript:
        lines.append(f"\n🗣 <i>«{escape(transcript[:300])}»</i>")
    return "\n".join(lines)


def escape(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def month_bounds(ym: str) -> tuple[str, str]:
    y, m = map(int, ym.split("-"))
    start = date(y, m, 1)
    end = date(y + (m == 12), m % 12 + 1, 1)
    return start.isoformat(), end.isoformat()


def shift_month(ym: str, delta: int) -> str:
    y, m = map(int, ym.split("-"))
    idx = y * 12 + (m - 1) + delta
    return f"{idx // 12:04d}-{idx % 12 + 1:02d}"


def stats_text(rows: list[dict], ym: str) -> str:
    """rows — строки из таблицы за месяц: date, who, type, amount, currency, category."""
    y, m = map(int, ym.split("-"))
    title = f"📊 <b>{MONTHS[m - 1].capitalize()} {y}</b>"
    if not rows:
        return f"{title}\n\nЗаписей пока нет."

    exp = defaultdict(float)
    inc = defaultdict(float)
    by_cat = defaultdict(lambda: defaultdict(float))
    by_who = defaultdict(lambda: defaultdict(float))
    for r in rows:
        try:
            amount = float(r["amount"])
        except (TypeError, ValueError):
            continue
        cur = r.get("currency") or "?"
        if r.get("type") == "income":
            inc[cur] += amount
        else:
            exp[cur] += amount
            by_cat[cur][r.get("category") or "Без категории"] += amount
            by_who[cur][r.get("who") or "?"] += amount

    lines = [title]
    for cur in sorted(set(exp) | set(inc)):
        e, i = exp.get(cur, 0.0), inc.get(cur, 0.0)
        lines.append("")
        if len(set(exp) | set(inc)) > 1:
            lines.append(f"<b>{cur}</b>")
        lines.append(f"🔻 Расходы: <b>{money(e, cur)}</b>")
        lines.append(f"🟢 Доходы: <b>{money(i, cur)}</b>")
        bal = i - e
        lines.append(f"{'📈' if bal >= 0 else '📉'} Баланс: <b>{'+' if bal > 0 else ''}{money(bal, cur)}</b>")
        cats = sorted(by_cat[cur].items(), key=lambda kv: -kv[1])
        if cats:
            lines.append("\nПо категориям:")
            for name, amount in cats[:10]:
                pct = round(amount / e * 100) if e else 0
                lines.append(f"• {escape(name)} — {money(amount, cur)} ({pct}%)")
            if len(cats) > 10:
                rest = sum(a for _, a in cats[10:])
                lines.append(f"• Остальное — {money(rest, cur)}")
        whos = by_who[cur]
        if len(whos) > 1:
            lines.append("\nКто потратил:")
            for name, amount in sorted(whos.items(), key=lambda kv: -kv[1]):
                lines.append(f"• {escape(name)} — {money(amount, cur)}")
    return "\n".join(lines)
