"""Predicts how late a train will be five stops from now, and scores every method on real arrivals.

Four methods compete on the same trains:
  average  the usual delay at that stop, line and hour
  same     the train stays exactly as late as it is now
  model    gradient boosting, trained on this server's own history
  mta      the MTA's own live estimate for that stop
"""
import sqlite3
import threading
import time
from collections import defaultdict
from contextlib import closing
from datetime import datetime

import transit

try:
    import numpy as np
    from sklearn.ensemble import HistGradientBoostingRegressor
except ImportError:
    np = None

AHEAD = 5                    # stops between the prediction and the arrival it is about
FARTHEST = 12                # train on shorter and longer trips too
ENOUGH = 1500                # saved delays needed before training
NEWEST = 20_000              # train on at most this many, so a small free host has enough memory
RETRAIN_AFTER = 6 * 3600
LEARNED_FROM = {0: "Which line it is", 1: "Direction", 2: "Where the train is now", 3: "Which stop is predicted",
                5: "Hour of the day", 6: "Weekday or weekend", 7: "How late it is now",
                8: "How late nearby trains are", 9: "When the trip started"}
METHODS = ("average", "same", "model", "mta")

_model = {"at": 0.0, "fit": None, "means": {}, "stops": {}, "rows": 0, "test": None, "busy": False,
          "examples": 0, "train_s": None, "predict_ms": None}
_now = []                    # the newest prediction for each moving train
_lock = threading.Lock()


def connect():
    con = sqlite3.connect(transit.DATA / "forecasts.db", timeout=10)
    con.execute("""CREATE TABLE IF NOT EXISTS forecasts(trip TEXT, day TEXT, stop_id TEXT, made REAL, due REAL,
        average REAL, same REAL, model REAL, mta REAL, PRIMARY KEY(trip, day, stop_id))""")
    return con


# ---------- training ----------
def usual(history):
    """Average delay by line, stop and hour, and by line alone."""
    groups = defaultdict(list)
    for _, _, route, stop, hour, delay in history:
        groups[route, stop[:-1], hour].append(delay)
        groups[route].append(delay)
    return {k: sum(v) / len(v) for k, v in groups.items() if len(v) >= 5}


def average(means, route, stop, hour):
    return means.get((route, stop[:-1], hour), means.get(route, 0.0))


def features(stops, trip, day, route, start, stop, hour, ahead, delay, line):
    return (sorted(transit.ROUTES).index(route) if route in transit.ROUTES else -1, start[-1:] == "N",
            stops.get(start[:-1], -1), stops.get(stop[:-1], -1), ahead, hour,
            datetime.strptime(day, "%Y%m%d").weekday() >= 5, delay, line,
            int(trip[:6]) / 6000 if trip[:6].isdigit() else -1)


def pairs(history, stops):
    """Every earlier-later pair of stops on each train's trip, in the order they were seen."""
    recent, line, trips = defaultdict(list), [], defaultdict(list)
    for i, (trip, day, route, stop, _, delay) in enumerate(history):
        seen = recent[route, stop[-1:]]
        line.append(sum(seen[-20:]) / len(seen[-20:]) if seen else 0.0)
        seen.append(delay)
        trips[trip, day].append(i)
    x, y, at = [], [], []
    for (trip, day), order in trips.items():
        for a, i in enumerate(order):
            for ahead, j in enumerate(order[a + 1:a + 1 + FARTHEST], 1):
                now, then = history[i], history[j]
                x.append(features(stops, trip, day, now[2], now[3], then[3], now[4], ahead, now[5], line[i]))
                y.append(then[5])
                at.append((i, j, ahead, order[0]))
    return np.array(x, float), np.array(y), np.array(at)


def fit(x, y):
    """The model learns how the delay changes from what it is now (column 7)."""
    model = HistGradientBoostingRegressor(
        loss="absolute_error", max_iter=200, learning_rate=0.05, max_leaf_nodes=12,
        min_samples_leaf=60, l2_regularization=1.0, random_state=0)
    return model.fit(x, y - x[:, 7])


def quality(guess, actual):
    """How good the model's guesses were, in minutes and in percent."""
    miss = np.abs(guess - actual)
    return {"mae": float(miss.mean()), "rmse": float(np.sqrt((miss ** 2).mean())),
            "within1": float((miss <= 1).mean() * 100), "within2": float((miss <= 2).mean() * 100),
            "bias": float((guess - actual).mean())}


def reliance(model, x, y):
    """Shuffle one input at a time: the more the error grows, the more the model relies on it."""
    random, base = np.random.default_rng(0), np.abs(model.predict(x) + x[:, 7] - y).mean()
    found = []
    for column, label in LEARNED_FROM.items():
        worse = []
        for _ in range(5):
            mixed = x.copy()
            mixed[:, column] = random.permutation(mixed[:, column])
            worse.append(np.abs(model.predict(mixed) + mixed[:, 7] - y).mean() - base)
        found.append({"input": label, "minutes": max(0.0, float(np.mean(worse)))})
    return sorted(found, key=lambda f: -f["minutes"])


def backtest(history, stops, x, y, at):
    """Train on the older 75%, then score on newer trains the model has never seen."""
    cut = len(history) * 3 // 4
    old, new = at[:, 1] < cut, (at[:, 3] >= cut) & (at[:, 2] == AHEAD)
    if old.sum() < 500 or new.sum() < 50:
        return None
    means, model = usual(history[:cut]), fit(x[old], y[old])
    guess = model.predict(x[new]) + x[new][:, 7]
    normal = np.array([average(means, *(history[j][k] for k in (2, 3, 4))) for j in at[new][:, 1]])
    return {"count": int(new.sum()), "average": float(np.abs(normal - y[new]).mean()),
            "same": float(np.abs(x[new][:, 7] - y[new]).mean()),
            "model": float(np.abs(guess - y[new]).mean()), "mta": None,
            "quality": quality(guess, y[new]), "reliance": reliance(model, x[new], y[new])}


def train():
    try:
        history = transit.query("""SELECT trip, day, route, stop_id, hour, delay FROM delays
                                   ORDER BY rowid DESC LIMIT ?""", (NEWEST,))[::-1]
        update = {"means": usual(history), "rows": len(history)}
        if np is not None and len(history) >= ENOUGH:
            stops = {s: i for i, s in enumerate(sorted({h[3][:-1] for h in history}))}
            x, y, at = pairs(history, stops)
            if len(x) >= 500:
                start = time.perf_counter()
                model = fit(x, y)
                update.update(stops=stops, fit=model, examples=len(x), train_s=time.perf_counter() - start,
                              test=backtest(history, stops, x, y, at))
        _model.update(update)
    except Exception as error:
        transit.log("Model not trained:", type(error).__name__, error)
    finally:
        _model.update(busy=False, at=time.time())


def keep_trained():
    with _lock:
        if _model["busy"] or time.time() - _model["at"] < RETRAIN_AFTER:
            return
        _model["busy"] = True
    threading.Thread(target=train, daemon=True).start()


# ---------- live predictions ----------
def observe(rows):
    """Predict once for each moving train and the stop five ahead. The arrival is scored later."""
    keep_trained()
    if not _model["at"]:
        return
    now, trains, line = time.time(), defaultdict(list), defaultdict(list)
    for r in rows:
        trains[r["trip"], r["day"]].append(r)
    ready = []
    for key, stops in trains.items():
        stops.sort(key=lambda r: r["arrival"])
        first = stops[0]
        if first["delay_min"] is None or first["arrival"] > now + 180:
            continue
        line[first["route"], first["stop_id"][-1:]].append(first["delay_min"])
        if len(stops) > AHEAD and stops[AHEAD]["delay_min"] is not None:
            ready.append((key, first, stops[AHEAD]))
    if not ready:
        _now.clear()
        return
    model, inputs = _model["fit"], []
    for (trip, day), first, target in ready:
        near = line[first["route"], first["stop_id"][-1:]]
        hour = datetime.fromtimestamp(first["arrival"], transit.NY).hour
        inputs.append(features(_model["stops"], trip, day, first["route"], first["stop_id"],
                               target["stop_id"], hour, AHEAD, first["delay_min"], sum(near) / len(near)))
    start = time.perf_counter()
    change = model.predict(np.array(inputs, float)) if model is not None else [None] * len(ready)
    if model is not None:
        _model["predict_ms"] = (time.perf_counter() - start) * 1000
    values, latest = [], []
    for ((trip, day), first, target), c in zip(ready, change):
        hour = datetime.fromtimestamp(target["arrival"], transit.NY).hour
        values.append((trip, day, target["stop_id"], now, target["arrival"],
                       average(_model["means"], target["route"], target["stop_id"], hour), first["delay_min"],
                       None if c is None else first["delay_min"] + float(c), target["delay_min"]))
        latest.append({"route": first["route"], "at": first["stop"], "direction": first["direction"],
                       "now": first["delay_min"], "stop": target["stop"], "model": values[-1][7],
                       "mta": target["delay_min"],
                       "arrives": datetime.fromtimestamp(target["arrival"], transit.NY).strftime("%I:%M %p").lstrip("0")})
    # Biggest expected change first: that is where the model says something new.
    _now[:] = sorted(latest, key=lambda r: -abs((r["model"] if r["model"] is not None else r["now"]) - r["now"]))
    with closing(connect()) as con, con:
        con.executemany("INSERT OR IGNORE INTO forecasts VALUES(?,?,?,?,?,?,?,?,?)", values)
        con.execute("DELETE FROM forecasts WHERE made < ?", (now - 60 * 86400,))


def report():
    """Everything the Predictions page shows. Scores are live when there is enough, else on saved history."""
    now = time.time()
    with closing(connect()) as con:
        con.execute("ATTACH ? AS saved", (str(transit.DB_PATH),))
        made = con.execute("SELECT COUNT(*) FROM forecasts WHERE model IS NOT NULL").fetchone()[0]
        try:
            rows = con.execute("""SELECT average, same, model, mta, d.delay, made, due, d.route, d.stop
                FROM forecasts f JOIN saved.delays d USING(trip, day, stop_id)
                WHERE due < ? AND model IS NOT NULL ORDER BY due DESC LIMIT 20000""", (now - 120,)).fetchall()
        except sqlite3.OperationalError:  # nothing saved yet
            rows = []
    test = _model["test"]
    kind = "live" if len(rows) >= 50 and np is not None else "history" if test else None
    if kind == "live":
        table = np.array([r[:5] for r in rows], float)
        scores = {"count": len(rows), "quality": quality(table[:, 2], table[:, 4]),
                  **{m: float(np.abs(table[:, i] - table[:, 4]).mean()) for i, m in enumerate(METHODS)}}
    else:
        scores = test
    best = min((m for m in METHODS if scores[m] is not None), key=lambda m: scores[m]) if kind else None

    def clock(t):
        return datetime.fromtimestamp(t, transit.NY).strftime("%I:%M %p").lstrip("0")
    since = datetime.fromtimestamp(rows[-1][5], transit.NY).strftime("%b %d").replace(" 0", " ") if rows else None
    return {"kind": kind, "scores": scores, "best": best, "ahead": AHEAD, "live_count": len(rows),
            "since": since, "trained_on": _model["rows"], "needed": ENOUGH, "library": np is not None,
            "busy": _model["busy"], "ready": _model["fit"] is not None, "examples": _model["examples"],
            "train_s": _model["train_s"], "predict_ms": _model["predict_ms"], "made": made,
            "trained_at": clock(_model["at"]) if _model["fit"] is not None else None,
            "retrain_h": RETRAIN_AFTER // 3600, "reliance": test["reliance"] if test else [], "now": list(_now),
            "checked": [{"route": r[7], "stop": r[8], "time": clock(r[6]), "model": r[2], "actual": r[4]}
                        for r in rows[:10]]}
