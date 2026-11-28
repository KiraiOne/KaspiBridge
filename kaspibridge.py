from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote
from xml.etree import ElementTree as ET

import websockets

UTC = timezone.utc
HOST = "127.0.0.1"
PORT = 21214
POLL_SECONDS = 2.0
LIMIT = 500

LOCALAPPDATA = Path(os.environ.get("LOCALAPPDATA", ""))
DB_PATH = LOCALAPPDATA / "Microsoft" / "Windows" / "Notifications" / "wpndatabase.db"
KASPI_PRIMARY_ID_PATTERN = "Microsoft.YourPhone_%!YourPhoneNotifications_kz.kaspi.mobile"
PHONE_LINK_DB_ROOT = LOCALAPPDATA / "Packages" / "Microsoft.YourPhone_8wekyb3d8bbwe" / "LocalCache" / "Indexed"


@dataclass
class KaspiNotification:
    row_order: int
    notification_id: int
    arrival_time: str
    source_app: str
    account: str
    operation: str
    amount: str
    sender: str
    comment: str
    available_balance: str
    primary_id: str
    launch: str
    lines: list[str]
    raw_text: str


AMOUNT_RE = re.compile(r"([+-]?\d[\d\s .,]*)\s*(₸|KZT|тг)", re.IGNORECASE)
SENDER_LABEL_RE = re.compile(
    r"^(Отправитель|От кого|От|Плательщик|Магазин|Получатель|Клиент|Источник)\s*:\s*(.+)$", re.IGNORECASE)
COMMENT_LABEL_RE = re.compile(
    r"^(Комментарий|Коммент|Сообщение|Назначение|Описание)\s*:\s*(.+)$", re.IGNORECASE)
BALANCE_PREFIXES = ("доступно:", "остаток:", "баланс:")
OPERATION_KEYWORDS = ("пополнение", "перевод", "поступление", "зачисление",
                      "оплата", "покупка", "возврат", "снятие")
SENT_BY_RE = re.compile(r"^(.+?)\s+(отправил|отправила|перевел|перевела)\b", re.IGNORECASE)
NAME_COMMENT_RE = re.compile(r"^([^:]+):\s*(.+)$")


def normalize_spaces(text):
    return " ".join(text.replace("\u00a0", " ").split())


def clean_text(text):
    return text.replace("\r", "\n").replace("&nbsp;", " ").strip()


def normalize_amount(text):
    m = AMOUNT_RE.search(text)
    if not m:
        return ""
    return f"{normalize_spaces(m.group(1))} {m.group(2)}"


def split_message_lines(lines):
    out = []
    for line in lines:
        for part in clean_text(line).splitlines():
            part = part.strip()
            if part:
                out.append(part)
    return out


def is_balance_line(line):
    return any(line.lower().startswith(p) for p in BALANCE_PREFIXES)


def is_probable_person_line(line):
    s = normalize_spaces(line)
    if not s or any(ch.isdigit() for ch in s) or ":" in s:
        return False
    low = s.lower()
    if any(k in low for k in OPERATION_KEYWORDS) or is_balance_line(s):
        return False
    return len(s) <= 80


def split_sender_comment_line(line):
    m = NAME_COMMENT_RE.match(normalize_spaces(line))
    if not m:
        return "", ""
    left, right = m.group(1).strip(), m.group(2).strip()
    if not right:
        return "", ""
    if COMMENT_LABEL_RE.match(line) or SENDER_LABEL_RE.match(line) or is_balance_line(line):
        return "", ""
    if any(k in left.lower() for k in OPERATION_KEYWORDS):
        return "", ""
    if is_probable_person_line(left):
        return left, right
    return "", ""


def parse_kaspi_fields(lines):
    source_app = lines[0] if lines else "Kaspi.kz"
    account = lines[1] if len(lines) > 1 else ""
    message_lines = split_message_lines(lines[2:])
    amount = sender = comment = available_balance = operation = ""

    for line in message_lines:
        if not amount:
            amount = normalize_amount(line)

        s_in, c_in = split_sender_comment_line(line)
        if s_in:
            if not sender:
                sender = s_in
            if c_in:
                comment = f"{comment} | {c_in}".strip(" |") if comment else c_in
            continue

        sm = SENDER_LABEL_RE.match(line)
        if sm and not sender:
            sender = sm.group(2).strip()
            continue

        cm = COMMENT_LABEL_RE.match(line)
        if cm:
            piece = cm.group(2).strip()
            comment = f"{comment} | {piece}".strip(" |") if comment else piece
            continue

        sb = SENT_BY_RE.match(line)
        if sb and not sender:
            sender = sb.group(1).strip()

        if is_balance_line(line):
            available_balance = line.split(":", 1)[1].strip() if ":" in line else line
            continue

        if not operation:
            if ":" in line:
                left = line.split(":", 1)[0].strip()
                if left and any(k in left.lower() for k in OPERATION_KEYWORDS):
                    operation = left
            if not operation:
                low = line.lower()
                for k in OPERATION_KEYWORDS:
                    if k in low:
                        operation = k.capitalize()
                        break

        if not sender and is_probable_person_line(line):
            sender = line
            continue

        if not comment and line and line != sender and amount not in line and not is_balance_line(line):
            if not any(k in line.lower() for k in OPERATION_KEYWORDS):
                comment = line

    return {"source_app": source_app, "account": account, "operation": operation,
            "amount": amount, "sender": sender, "comment": comment,
            "available_balance": available_balance}


def time_to_text(value):
    try:
        if value > 10**15:
            dt = datetime(1601, 1, 1, tzinfo=UTC) + timedelta(microseconds=value / 10)
        elif value > 10**11:
            dt = datetime.fromtimestamp(value / 1000, tz=UTC)
        else:
            dt = datetime.fromtimestamp(value, tz=UTC)
        return dt.astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except (OverflowError, OSError, ValueError):
        return ""


def parse_payload_lines(payload_xml):
    if not payload_xml:
        return [], ""
    root = ET.fromstring(payload_xml)
    launch = root.attrib.get("launch", "")
    lines = [t for t in (clean_text(n.text or "") for n in root.findall(".//text")) if t]
    return lines, launch


def row_to_notification(row):
    row_order, notification_id, arrival_time, primary_id, payload = row
    xml = payload.decode("utf-8", errors="replace") if isinstance(payload, bytes) else str(payload or "")
    lines, launch = parse_payload_lines(xml)
    p = parse_kaspi_fields(lines)
    return KaspiNotification(
        row_order=int(row_order), notification_id=int(notification_id),
        arrival_time=time_to_text(int(arrival_time)), source_app=p["source_app"],
        account=p["account"], operation=p["operation"], amount=p["amount"],
        sender=p["sender"], comment=p["comment"], available_balance=p["available_balance"],
        primary_id=str(primary_id or ""), launch=launch, lines=lines,
        raw_text="\n".join(split_message_lines(lines)) if lines else "",
    )


def phone_link_notification_db_paths():
    if not PHONE_LINK_DB_ROOT.exists():
        return []
    return sorted(PHONE_LINK_DB_ROOT.glob("*/System/Database/notifications.db"))


def phone_link_row_to_notification(row):
    row_id, notification_id, json_text, post_time = row
    try:
        payload = json.loads(str(json_text or "{}"))
    except json.JSONDecodeError:
        return None

    app_name = str(payload.get("appName") or "Kaspi.kz")
    title = str(payload.get("bigTitle") or payload.get("title") or "")
    message = str(payload.get("bigText") or payload.get("text") or "")
    lines = [app_name]
    if title:
        lines.append(title)
    lines.extend(split_message_lines([message]))
    p = parse_kaspi_fields(lines)

    try:
        numeric_id = int(payload.get("id"))
    except (TypeError, ValueError):
        numeric_id = int(row_id or 0)

    return KaspiNotification(
        row_order=int(post_time or row_id or 0), notification_id=numeric_id,
        arrival_time=time_to_text(int(post_time)) if post_time else "",
        source_app=p["source_app"], account=p["account"], operation=p["operation"],
        amount=p["amount"], sender=p["sender"], comment=p["comment"],
        available_balance=p["available_balance"],
        primary_id=f"PhoneLinkInternal:{notification_id}",
        launch=str(payload.get("key") or notification_id or ""),
        lines=lines, raw_text="\n".join(split_message_lines(lines)),
    )


def phone_link_remote_key(n):
    for source in (n.launch, n.primary_id):
        m = re.search(r"(?:notificationId=|PhoneLinkInternal:)([^&]+)", source or "")
        if m:
            return unquote(m.group(1))
    return ""


def notification_dedupe_key(n):
    remote = phone_link_remote_key(n)
    if remote:
        return ("remote", remote, "", "", "")
    return ("text", normalize_spaces(n.arrival_time), normalize_spaces(n.amount),
            normalize_spaces(n.sender), normalize_spaces(n.comment))


def is_target_kaspi_notification(n):
    if n.account.strip().casefold() != "kaspi gold":
        return False
    combined = "\n".join(n.lines).casefold()
    if "пополнение" not in combined:
        return False
    return bool(n.amount or "пополнение" in combined)


def dedupe(items):
    best = {}
    for n in items:
        if not is_target_kaspi_notification(n):
            continue
        k = notification_dedupe_key(n)
        cur = best.get(k)
        if cur is None or n.row_order > cur.row_order:
            best[k] = n
    return sorted(best.values(), key=lambda i: i.row_order)


def get_latest_notification_order():
    latest = 0
    if DB_PATH.exists():
        try:
            with sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True) as conn:
                row = conn.execute(
                    "SELECT COALESCE(MAX([Order]), 0) FROM Notification WHERE Type = 'toast'").fetchone()
            latest = max(latest, int(row[0] or 0))
        except sqlite3.Error:
            pass
    for path in phone_link_notification_db_paths():
        try:
            with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as conn:
                row = conn.execute("SELECT COALESCE(MAX(post_time), 0) FROM notifications").fetchone()
        except sqlite3.Error:
            continue
        latest = max(latest, int(row[0] or 0))
    return latest


def fetch_kaspi_notifications_since(since_order, limit=LIMIT):
    items = []

    if DB_PATH.exists() and since_order < 10_000_000_000:
        query = """
        SELECT n.[Order], n.Id, n.ArrivalTime, h.PrimaryId, n.Payload
        FROM Notification AS n
        JOIN NotificationHandler AS h ON h.RecordId = n.HandlerId
        WHERE n.Type = 'toast'
          AND n.[Order] > ?
          AND (h.PrimaryId LIKE 'Microsoft.YourPhone_%'
               OR h.PrimaryId LIKE ?
               OR CAST(n.Payload AS TEXT) LIKE '%kz.kaspi.mobile%'
               OR CAST(n.Payload AS TEXT) LIKE '%Kaspi%')
        ORDER BY n.[Order] ASC
        LIMIT ?
        """
        try:
            with sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True) as conn:
                rows = conn.execute(query, (since_order, KASPI_PRIMARY_ID_PATTERN, limit)).fetchall()
            items.extend(row_to_notification(r) for r in rows)
        except sqlite3.Error:
            pass

    query_b = """
    SELECT id, notification_id, json, post_time
    FROM notifications
    WHERE package_name = 'kz.kaspi.mobile' AND post_time > ?
    ORDER BY post_time ASC
    LIMIT ?
    """
    for path in phone_link_notification_db_paths():
        try:
            with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as conn:
                rows = conn.execute(query_b, (since_order, limit)).fetchall()
        except sqlite3.Error:
            continue
        for r in rows:
            n = phone_link_row_to_notification(r)
            if n:
                items.append(n)

    return dedupe(items)


def parse_sum(amount_text):
    s = re.sub(r"[^\d,.]", "", (amount_text or "").replace("\u00a0", " "))
    s = s.replace(",", ".")
    if s.count(".") > 1:
        head, _, tail = s.rpartition(".")
        s = head.replace(".", "") + "." + tail
    try:
        v = float(s)
    except ValueError:
        return 0
    return int(v) if v == int(v) else v


def to_payload(n):
    return {
        "name": n.sender,
        "sum": parse_sum(n.amount),
        "comment": n.comment,
        "amount": n.amount,
        "account": n.account,
        "operation": n.operation,
        "balance": n.available_balance,
        "arrivalTime": n.arrival_time,
        "timestamp": int(time.time() * 1000),
    }


def source_found():
    return DB_PATH.exists() or bool(phone_link_notification_db_paths())


clients = set()


async def handler(ws, path=None):
    clients.add(ws)
    print(f"Клиент қосылды. Барлығы: {len(clients)}")
    try:
        async for _ in ws:
            pass
    except Exception:
        pass
    finally:
        clients.discard(ws)
        print(f"Клиент ажыратылды. Барлығы: {len(clients)}")


async def broadcast(data):
    msg = json.dumps({"event": "kaspi", "data": data}, ensure_ascii=False, default=str)
    for ws in list(clients):
        try:
            await ws.send(msg)
        except Exception:
            clients.discard(ws)


async def watch():
    watermark = await asyncio.to_thread(get_latest_notification_order)
    while True:
        try:
            items = await asyncio.to_thread(fetch_kaspi_notifications_since, watermark)
            for n in items:
                watermark = max(watermark, n.row_order)
                data = to_payload(n)
                print(f"Жаңа төлем: {data['name'] or '—'} | {data['sum']} ₸ | {data['comment']}")
                await broadcast(data)
        except Exception as e:
            print(f"Хабарландыруларды оқу қатесі: {e}")
        await asyncio.sleep(POLL_SECONDS)


async def main():
    try:
        server = await websockets.serve(handler, HOST, PORT)
    except OSError as e:
        print(f"{PORT} портын ашу мүмкін болмады: {e}")
        return
    print(f"WebSocket іске қосылды: ws://{HOST}:{PORT}")
    if not source_found():
        print("Хабарландыру базалары табылмады. Windows пен «Телефонмен байланыс» (Phone Link) қосулы екенін тексеріңіз.")
    else:
        print("Kaspi хабарландыруларын тыңдап тұр...")
    try:
        await watch()
    finally:
        server.close()
        await server.wait_closed()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("Тоқтатылды.")
