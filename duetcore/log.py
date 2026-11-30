"""duet_log table in armor.db: one row per duet job."""
import json, os, sqlite3, time

SCHEMA = '''CREATE TABLE IF NOT EXISTS duet_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, bot TEXT, chat TEXT, mode TEXT, task TEXT,
  peer_ok INTEGER, peer_why TEXT, peer_secs REAL, host_secs REAL, rounds INTEGER, agreed INTEGER,
  host_first TEXT, host_final TEXT, peer_first TEXT, peer_final TEXT, final_from TEXT, note TEXT)'''


def db_path(cfg):
    return cfg.get('armor_db') or os.path.join(os.path.expanduser(cfg.get('state_dir') or '~/.lamellar'), 'armor.db')


def write(cfg, **row):
    row = {k: (json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v) for k, v in row.items()}
    row.setdefault('ts', time.strftime('%Y-%m-%d %H:%M:%S')); row.setdefault('bot', cfg.get('armor_bot') or ''); row.setdefault('chat', cfg.get('armor_chat') or '')
    p = db_path(cfg); os.makedirs(os.path.dirname(p) or '.', exist_ok=True)
    con = sqlite3.connect(p, timeout=10)
    try:
        con.execute(SCHEMA)
        cols = [c[1] for c in con.execute('PRAGMA table_info(duet_log)')]
        row = {k: v for k, v in row.items() if k in cols}
        con.execute(f'INSERT INTO duet_log ({",".join(row)}) VALUES ({",".join("?" * len(row))})', list(row.values())); con.commit()
    finally: con.close()


def rows(cfg, limit=50):
    p = db_path(cfg)
    if not os.path.isfile(p): return []
    con = sqlite3.connect(p); con.row_factory = sqlite3.Row
    try:
        con.execute(SCHEMA); return [dict(r) for r in con.execute('SELECT * FROM duet_log ORDER BY id DESC LIMIT ?', (limit,))]
    finally: con.close()
