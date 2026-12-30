"""Keeps the history in a Postgres database, so a free host that wipes its disk doesn't forget it.

The server always works from its local SQLite files. With DATABASE_URL set, it fills them from Postgres
when it starts, and copies new rows back every few minutes and when it is told to stop.
If the database can't be reached, the site keeps running on what it has.

    python remember.py    copies this computer's saved history to the database (asks for the link)
"""
import os
import re
import signal
import sys
import threading
import time
from contextlib import closing
from datetime import datetime
from urllib.parse import unquote, urlsplit

import forecast
import metrics
import transit

SAVE_EVERY = 300           # seconds
KEEP_DAYS = 60
NEWEST = 20_000            # rows loaded per table: enough to train on, small enough for a free host

TABLES = """
CREATE TABLE IF NOT EXISTS delays(trip TEXT, day TEXT, route TEXT, stop_id TEXT, stop TEXT, hour INT,
    delay DOUBLE PRECISION, seen DOUBLE PRECISION, n BIGSERIAL, PRIMARY KEY(trip, day, stop_id));
CREATE TABLE IF NOT EXISTS forecasts(trip TEXT, day TEXT, stop_id TEXT, made DOUBLE PRECISION,
    due DOUBLE PRECISION, average DOUBLE PRECISION, same DOUBLE PRECISION, model DOUBLE PRECISION,
    mta DOUBLE PRECISION, PRIMARY KEY(trip, day, stop_id));
CREATE TABLE IF NOT EXISTS refreshes(at DOUBLE PRECISION PRIMARY KEY, ok INT, gap DOUBLE PRECISION,
    fetch_ms DOUBLE PRECISION, process_ms DOUBLE PRECISION, bytes INT, trains INT, stop_times INT, matched INT);
CREATE TABLE IF NOT EXISTS tool_calls(at DOUBLE PRECISION PRIMARY KEY, ok INT, tool TEXT, ms DOUBLE PRECISION);
CREATE TABLE IF NOT EXISTS alerts(at DOUBLE PRECISION PRIMARY KEY, ok INT, ms DOUBLE PRECISION);
CREATE INDEX IF NOT EXISTS delays_seen ON delays(seen);
"""
# table: how to open its SQLite file, its columns, which one says how old a row is, and what to do with repeats
COPIED = {
    "delays": (transit.db, "trip, day, route, stop_id, stop, hour, delay", "seen",
               "(trip, day, stop_id) DO UPDATE SET hour = EXCLUDED.hour, delay = EXCLUDED.delay, "
               "seen = EXCLUDED.seen, n = EXCLUDED.n"),
    "forecasts": (forecast.connect, "trip, day, stop_id, made, due, average, same, model, mta", "made",
                  "(trip, day, stop_id) DO NOTHING"),
    "refreshes": (metrics.connect, "at, ok, gap, fetch_ms, process_ms, bytes, trains, stop_times, matched", "at",
                  "(at) DO NOTHING"),
    "tool_calls": (metrics.connect, "at, ok, tool, ms", "at", "(at) DO NOTHING"),
    "alerts": (metrics.connect, "at, ok, ms", "at", "(at) DO NOTHING"),
}
_saved = dict.fromkeys(COPIED, 0)  # the newest local row already in Postgres, by table
_saving = threading.Lock()


def clean(text):
    """Keep only the link: Neon can copy it inside a command, and a hidden paste is easy to do twice."""
    start = r"postgres(?:ql)?://"
    return max(re.findall(rf"{start}(?:(?!{start})[^\s'\"\x00-\x1f])+", text), key=len, default="")


def connect(link):
    import psycopg
    # No prepared statements: Neon's pooled links may hand each query to a different connection.
    return psycopg.connect(link, connect_timeout=15, prepare_threshold=None)


def seen_at(trip, day, hour):
    """When a train was seen, to the hour. Trips are dated by the day they began, so some end a day later."""
    start = int(trip[:6]) / 6000 if trip[:6].isdigit() else 0
    midnight = datetime.strptime(day, "%Y%m%d").replace(tzinfo=transit.NY).timestamp()
    return midnight + (hour + (24 if hour < start - 1 else 0)) * 3600


def load(link):
    """Fill the local files from Postgres."""
    with closing(connect(link)) as remote, remote:
        remote.execute(TABLES)
        for table, (_, _, age, _) in COPIED.items():
            remote.execute(f"DELETE FROM {table} WHERE {age} < %s", (time.time() - KEEP_DAYS * 86400,))
        for table, (local, columns, age, _) in COPIED.items():
            order = "seen DESC, n DESC" if table == "delays" else f"{age} DESC"
            rows = remote.execute(f"SELECT {columns} FROM {table} ORDER BY {order} LIMIT {NEWEST}").fetchall()
            with closing(local()) as con, con:
                con.executemany(f"INSERT OR IGNORE INTO {table}({columns}) "
                                f"VALUES({','.join('?' * len(columns.split(',')))})", rows[::-1])
                _saved[table] = con.execute(f"SELECT COALESCE(MAX(rowid), 0) FROM {table}").fetchone()[0]
            if table == "delays":
                transit.log(f"Loaded {len(rows):,} saved delays from the database")


def save(link, tables=tuple(COPIED)):
    """Copy local rows that Postgres doesn't have yet. Returns how many were sent, by table."""
    with _saving:
        new = {}
        for table in tables:
            local, columns, _, _ = COPIED[table]
            with closing(local()) as con:
                rows = con.execute(f"SELECT rowid, {columns} FROM {table} WHERE rowid > ? ORDER BY rowid",
                                   (_saved[table],)).fetchall()
            if rows:
                new[table] = rows
        if not new:
            return {}
        with closing(connect(link)) as remote, remote, remote.cursor() as cursor:
            cursor.execute(TABLES)
            for table, rows in new.items():
                _, columns, _, repeats = COPIED[table]
                values = [r[1:] for r in rows]
                if table == "delays":
                    columns += ", seen"
                    values = [(*v, seen_at(v[0], v[1], v[5])) for v in values]
                cursor.executemany(f"INSERT INTO {table}({columns}) VALUES({','.join(['%s'] * len(values[0]))}) "
                                   f"ON CONFLICT {repeats}", values)
        for table, rows in new.items():  # only once Postgres has confirmed all of it
            _saved[table] = rows[-1][0]
        return {table: len(rows) for table, rows in new.items()}


def try_to(job, link, what):
    """The database is extra: a problem there must never stop the site. The link holds a password, so
    only the kind of error is logged."""
    try:
        job(link)
        return True
    except Exception as error:
        transit.log(f"History not {what}:", type(error).__name__)
        return False


def start():
    """Called before the first live update. Does nothing without DATABASE_URL."""
    given = os.environ.get("DATABASE_URL", "").strip()
    if not given:
        return
    link = clean(given)
    if not link:
        transit.log("History is not kept: DATABASE_URL is not a postgresql:// link")
        return
    for _ in range(3):  # a sleeping database can need a moment to wake up
        if try_to(load, link, "loaded"):
            break
        time.sleep(2)

    def keep_saving():
        while True:
            time.sleep(SAVE_EVERY)
            try_to(save, link, "saved")

    def stop(*_):
        try_to(save, link, "saved")
        sys.exit(0)

    threading.Thread(target=keep_saving, daemon=True).start()
    signal.signal(signal.SIGTERM, stop)  # uvicorn closes the site first, then passes the signal on


def copied_text():
    """What is on the clipboard now, or nothing."""
    try:
        import tkinter
        window = tkinter.Tk()
        window.withdraw()
        try:
            return window.clipboard_get()
        finally:
            window.destroy()
    except Exception:  # no clipboard here, or it holds a picture
        return ""


def reason(error, link):
    """The error in one line, unless it would show the link or its password."""
    text = (str(error).splitlines() or [""])[0]
    secret = unquote(urlsplit(link).password or "")
    return type(error).__name__ if not text or "://" in text or (secret and secret in text) else text


def upload():
    from getpass import getpass
    print("This copies your saved train delays and predictions to your database.\n")
    while True:
        input("1. In Neon, press Connect and copy the link.\n2. Come back here and press Enter. ")
        link = clean(copied_text()) or clean(getpass(
            "\nNo link found on the clipboard. Right-click here to paste it, then press Enter (it stays hidden): "))
        parts = urlsplit(link)
        if not link or not parts.hostname:
            print("\nThat is not a connection link. It should start with postgresql://\n")
            continue
        if not parts.password or set(parts.password) == {"*"}:
            print("\nThe link has no password in it. In Neon, choose Show password, then copy it again.\n")
            continue
        print(f"\nFound the link for {parts.hostname}. Copying...")
        try:
            sent = save(link, ("delays", "forecasts"))
            break
        except Exception as error:
            print(f"It didn't work: {reason(error, link)}\n")
    print(f"Done: {sent.get('delays', 0):,} delays and {sent.get('forecasts', 0):,} predictions copied.")


if __name__ == "__main__":
    upload()
