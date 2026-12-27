import sqlite3
import time


class Database:
    def __init__(self, path="whale_ai.db"):
        self.path = path

    def connect(self):
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        return conn

    def init(self):
        with self.connect() as c:
            c.executescript("""
            CREATE TABLE IF NOT EXISTS wallets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                address TEXT UNIQUE NOT NULL,
                label TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1,
                added_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS positions (
                address TEXT NOT NULL,
                coin TEXT NOT NULL,
                szi REAL NOT NULL,
                notional REAL NOT NULL,
                entry REAL,
                pnl REAL,
                updated_at INTEGER NOT NULL,
                PRIMARY KEY(address, coin)
            );
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                address TEXT NOT NULL,
                label TEXT NOT NULL,
                coin TEXT NOT NULL,
                event TEXT NOT NULL,
                side TEXT,
                size REAL,
                usd REAL,
                created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS consensus_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                coin TEXT NOT NULL,
                side TEXT NOT NULL,
                usd REAL NOT NULL,
                label TEXT NOT NULL,
                address TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS consensus_sent (
                signature TEXT PRIMARY KEY,
                created_at INTEGER NOT NULL
            );
            """)
            c.commit()

    def wallet_exists(self, address):
        with self.connect() as c:
            return c.execute("SELECT 1 FROM wallets WHERE address=?", (address,)).fetchone() is not None

    def add_wallet(self, address, label):
        with self.connect() as c:
            c.execute("INSERT INTO wallets(address,label,active,added_at) VALUES(?,?,1,?)",
                      (address, label, int(time.time())))
            c.commit()

    def remove_wallet(self, wallet_id):
        with self.connect() as c:
            row = c.execute("SELECT address FROM wallets WHERE id=?", (wallet_id,)).fetchone()
            if not row:
                return False
            address = row["address"]
            c.execute("DELETE FROM wallets WHERE id=?", (wallet_id,))
            c.execute("DELETE FROM positions WHERE address=?", (address,))
            c.commit()
            return True

    def get_wallets(self, active_only=False):
        with self.connect() as c:
            sql = "SELECT id,address,label,active,added_at FROM wallets"
            if active_only:
                sql += " WHERE active=1"
            sql += " ORDER BY id"
            return [tuple(r) for r in c.execute(sql).fetchall()]

    def replace_positions(self, address, positions):
        now = int(time.time())
        with self.connect() as c:
            c.execute("DELETE FROM positions WHERE address=?", (address,))
            for p in positions:
                c.execute("""INSERT INTO positions(address,coin,szi,notional,entry,pnl,updated_at)
                             VALUES(?,?,?,?,?,?,?)""",
                          (address, p["coin"], p["szi"], p["notional"], p["entry"], p["pnl"], now))
            c.commit()

    def get_positions_for_wallet(self, address):
        with self.connect() as c:
            rows = c.execute("SELECT coin,szi,notional,entry,pnl FROM positions WHERE address=?", (address,)).fetchall()
            return [dict(r) for r in rows]

    def get_all_positions(self):
        with self.connect() as c:
            rows = c.execute("""SELECT w.label,p.address,p.coin,p.szi,p.notional,p.entry,p.pnl
                                FROM positions p JOIN wallets w ON w.address=p.address
                                ORDER BY p.notional DESC""").fetchall()
            return [tuple(r) for r in rows]

    def log_event(self, address, label, coin, event, side, size, usd):
        with self.connect() as c:
            c.execute("""INSERT INTO events(address,label,coin,event,side,size,usd,created_at)
                         VALUES(?,?,?,?,?,?,?,?)""",
                      (address, label, coin, event, side, float(size), float(usd), int(time.time())))
            c.commit()

    def get_history(self, limit=20):
        with self.connect() as c:
            rows = c.execute("""SELECT created_at,label,coin,event,side,size,usd
                                FROM events ORDER BY id DESC LIMIT ?""", (limit,)).fetchall()
            result = []
            for r in rows:
                created = time.strftime("%d.%m %H:%M:%S", time.localtime(r["created_at"]))
                result.append((created, r["label"], r["coin"], r["event"], r["side"], r["size"], r["usd"]))
            return result

    def set_setting(self, key, value):
        with self.connect() as c:
            c.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      (key, str(value)))
            c.commit()

    def get_setting(self, key, default):
        with self.connect() as c:
            row = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            if not row:
                return default
            try:
                return float(row["value"]) if "." in row["value"] else int(row["value"])
            except Exception:
                return row["value"]

    def add_consensus_event(self, coin, side, usd, label, address):
        with self.connect() as c:
            c.execute("""INSERT INTO consensus_events(coin,side,usd,label,address,created_at)
                         VALUES(?,?,?,?,?,?)""",
                      (coin, side, float(usd), label, address, int(time.time())))
            c.commit()

    def get_consensus_candidates(self, window_minutes):
        cutoff = int(time.time()) - window_minutes * 60
        with self.connect() as c:
            rows = c.execute("""SELECT coin,side,usd,label,address,created_at
                                FROM consensus_events WHERE created_at>=? ORDER BY created_at""", (cutoff,)).fetchall()
            return [tuple(r) for r in rows]

    def mark_consensus_sent(self, signature):
        with self.connect() as c:
            try:
                c.execute("INSERT INTO consensus_sent(signature,created_at) VALUES(?,?)",
                          (signature, int(time.time())))
                c.commit()
                return True
            except sqlite3.IntegrityError:
                return False

    def get_recent_consensus(self):
        # Consensus notifications are represented by unique signatures.
        with self.connect() as c:
            rows = c.execute("""SELECT coin,side,COUNT(DISTINCT address) as n,SUM(usd),MAX(created_at)
                                FROM consensus_events GROUP BY coin,side
                                ORDER BY MAX(created_at) DESC LIMIT 10""").fetchall()
            return [(r[0], r[1], r[2], r[3], time.strftime("%d.%m %H:%M", time.localtime(r[4]))) for r in rows]

    def get_stats(self):
        with self.connect() as c:
            wallets = c.execute("SELECT COUNT(*) FROM wallets WHERE active=1").fetchone()[0]
            positions = c.execute("SELECT COUNT(*) FROM positions").fetchone()[0]
            longs = c.execute("SELECT COUNT(*) FROM positions WHERE szi>0").fetchone()[0]
            shorts = c.execute("SELECT COUNT(*) FROM positions WHERE szi<0").fetchone()[0]
            notional = c.execute("SELECT COALESCE(SUM(notional),0) FROM positions").fetchone()[0]
            cutoff = int(time.time()) - 86400
            events = c.execute("SELECT COUNT(*) FROM events WHERE created_at>=?", (cutoff,)).fetchone()[0]
            opens = c.execute("SELECT COUNT(*) FROM events WHERE created_at>=? AND event='OPEN'", (cutoff,)).fetchone()[0]
            closes = c.execute("SELECT COUNT(*) FROM events WHERE created_at>=? AND event='CLOSE'", (cutoff,)).fetchone()[0]
            consensus = c.execute("SELECT COUNT(*) FROM consensus_sent").fetchone()[0]
            return dict(wallets=wallets, positions=positions, longs=longs, shorts=shorts,
                        notional=notional, events_24h=events, opens_24h=opens,
                        closes_24h=closes, consensus=consensus)
