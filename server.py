import json
import os
import sqlite3
from datetime import datetime
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

DB_PATH = "streetlights.db"
PORT = int(os.environ.get("PORT", 8000))


def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def add_log(conn, message):
    now = datetime.now().strftime("%H:%M:%S")
    conn.execute("INSERT INTO logs (time_str, message) VALUES (?, ?)", (now, message))
    conn.execute(
        "DELETE FROM logs WHERE id NOT IN (SELECT id FROM logs ORDER BY id DESC LIMIT 25)"
    )


def init_db():
    conn = get_conn()
    cur = conn.cursor()

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS poles (
            id INTEGER PRIMARY KEY,
            code TEXT NOT NULL,
            location TEXT NOT NULL,
            status TEXT NOT NULL,
            brightness INTEGER NOT NULL,
            mode TEXT NOT NULL,
            wattage INTEGER NOT NULL DEFAULT 100
        )
        """
    )

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS state (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            lux INTEGER NOT NULL,
            period TEXT NOT NULL,
            motion_active INTEGER NOT NULL
        )
        """
    )

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            time_str TEXT NOT NULL,
            message TEXT NOT NULL
        )
        """
    )

    if cur.execute("SELECT COUNT(*) FROM poles").fetchone()[0] == 0:
        initial_poles = [
            (1, "PL-01", "North Gate", "DIM", 35, "AUTO", 100),
            (2, "PL-02", "Oak Homes", "DIM", 35, "AUTO", 100),
            (3, "PL-03", "Market Corner", "DIM", 35, "AUTO", 100),
            (4, "PL-04", "Park Lane", "DIM", 35, "AUTO", 100),
            (5, "PL-05", "Sunset Villas", "DIM", 35, "AUTO", 100),
            (6, "PL-06", "South Crossing", "DIM", 35, "AUTO", 100),
        ]
        cur.executemany(
            "INSERT INTO poles (id, code, location, status, brightness, mode, wattage) VALUES (?, ?, ?, ?, ?, ?, ?)",
            initial_poles,
        )

    if not cur.execute("SELECT id FROM state WHERE id = 1").fetchone():
        cur.execute(
            "INSERT INTO state (id, lux, period, motion_active) VALUES (1, 22, 'Night', 0)"
        )

    if cur.execute("SELECT COUNT(*) FROM logs").fetchone()[0] == 0:
        add_log(conn, "Smart Street System started in Night mode with animated traffic.")

    conn.commit()
    conn.close()


def apply_simulation(lux, period, motion=False, focus_pole_id=None):
    lux = max(0, min(100, int(lux)))
    conn = get_conn()
    cur = conn.cursor()

    if lux > 65:
        base_brightness = 0
        base_status = "OFF"
        derived_period = "Day"
    elif lux > 30:
        base_brightness = 35
        base_status = "DIM"
        derived_period = "Dusk"
    else:
        base_brightness = 45
        base_status = "DIM"
        derived_period = "Night"

    final_period = period if period in ("Day", "Dusk", "Night") else derived_period

    poles = cur.execute("SELECT * FROM poles ORDER BY id").fetchall()
    for p in poles:
        if p["mode"] == "MANUAL" or p["status"] == "FAULT":
            continue
        brightness = base_brightness
        status = base_status
        if motion and base_brightness > 0:
            if focus_pole_id is None or abs(p["id"] - int(focus_pole_id)) <= 1:
                brightness = 100
                status = "ON"
        cur.execute(
            "UPDATE poles SET brightness = ?, status = ? WHERE id = ?",
            (brightness, status, p["id"]),
        )

    cur.execute(
        "UPDATE state SET lux = ?, period = ?, motion_active = ? WHERE id = 1",
        (lux, final_period, 1 if motion else 0),
    )
    add_log(
        conn,
        f"Mode: {final_period} | Lux: {lux} | {'Car/Motion Boost Active' if motion else 'Steady Flow'}",
    )
    conn.commit()
    conn.close()


def build_payload():
    conn = get_conn()
    poles = [dict(r) for r in conn.execute("SELECT * FROM poles ORDER BY id").fetchall()]
    state = dict(conn.execute("SELECT * FROM state WHERE id = 1").fetchone())
    logs = [dict(r) for r in conn.execute("SELECT * FROM logs ORDER BY id DESC LIMIT 8").fetchall()]
    conn.close()

    max_w = sum(p["wattage"] for p in poles)
    curr_w = round(
        sum(0 if p["status"] == "FAULT" else p["wattage"] * p["brightness"] / 100.0 for p in poles),
        1,
    )
    baseline_w = max_w if state["period"] in ("Night", "Dusk") else 0
    saved_w = max(0.0, round(baseline_w - curr_w, 1))
    saved_pct = round((saved_w / baseline_w) * 100, 1) if baseline_w > 0 else 0.0
    active_cnt = sum(1 for p in poles if p["brightness"] > 0 and p["status"] != "FAULT")

    return {
        "state": state,
        "poles": poles,
        "logs": logs,
        "metrics": {
            "active_poles": active_cnt,
            "total_poles": len(poles),
            "current_power_w": curr_w,
            "saved_w": saved_w,
            "energy_saved_pct": saved_pct,
        },
    }


class Handler(SimpleHTTPRequestHandler):
    def _json(self, data, code=200):
        raw = json.dumps(data).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _body(self):
        n = int(self.headers.get("Content-Length", 0))
        return json.loads(self.rfile.read(n).decode("utf-8")) if n else {}

    def do_GET(self):
        p = urlparse(self.path).path
        if p == "/api/status":
            self._json(build_payload())
            return
        if p == "/":
            self.path = "/index.html"
        return super().do_GET()

    def do_POST(self):
        p = urlparse(self.path).path
        data = self._body()
        if p == "/api/simulate":
            apply_simulation(
                data.get("lux", 22),
                data.get("period", "Night"),
                bool(data.get("motion", False)),
                data.get("focus_pole_id"),
            )
            self._json(build_payload())
            return
        if p == "/api/pole":
            pid = int(data.get("id", 1))
            action = data.get("action", "toggle_fault")
            conn = get_conn()
            pole = conn.execute("SELECT * FROM poles WHERE id = ?", (pid,)).fetchone()
            if pole:
                if action == "toggle_fault":
                    if pole["status"] == "FAULT":
                        conn.execute(
                            "UPDATE poles SET status = 'DIM', brightness = 35, mode = 'AUTO' WHERE id = ?",
                            (pid,),
                        )
                        add_log(conn, f"Pole #{pid:02d} fault cleared.")
                    else:
                        conn.execute(
                            "UPDATE poles SET status = 'FAULT', brightness = 0 WHERE id = ?",
                            (pid,),
                        )
                        add_log(conn, f"Fault detected on Pole #{pid:02d}!")
                elif action == "toggle_manual":
                    if pole["status"] != "FAULT":
                        if pole["mode"] == "AUTO":
                            conn.execute(
                                "UPDATE poles SET mode = 'MANUAL', status = 'ON', brightness = 100 WHERE id = ?",
                                (pid,),
                            )
                            add_log(conn, f"Pole #{pid:02d} set to MANUAL 100%.")
                        else:
                            conn.execute(
                                "UPDATE poles SET mode = 'AUTO', status = 'DIM', brightness = 35 WHERE id = ?",
                                (pid,),
                            )
                            add_log(conn, f"Pole #{pid:02d} returned to AUTO.")
            conn.commit()
            conn.close()
            self._json(build_payload())
            return
        self._json({"error": "Not found"}, 404)


if __name__ == "__main__":
    init_db()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"Running at http://localhost:{PORT}")
    server.serve_forever()