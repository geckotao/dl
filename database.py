import sqlite3
import os
import sys
import threading
from werkzeug.security import generate_password_hash, check_password_hash

if getattr(sys, 'frozen', False):
    DB_DIR = os.path.dirname(sys.executable)
else:
    DB_DIR = os.path.dirname(os.path.abspath(__file__))
DB_FILE = os.path.join(DB_DIR, 'bell_system.db')

_lock = threading.Lock()

def get_db():
    conn = sqlite3.connect(DB_FILE, check_same_thread=False, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    return conn

def init_db():
    with _lock:
        conn = get_db()
        c = conn.cursor()
        c.execute('''CREATE TABLE IF NOT EXISTS config (key TEXT PRIMARY KEY, value TEXT)''')
        c.execute('''CREATE TABLE IF NOT EXISTS ring_rules
            (id INTEGER PRIMARY KEY AUTOINCREMENT, time TEXT NOT NULL, sound_file TEXT NOT NULL,
            weekdays TEXT DEFAULT 'Everyday', description TEXT, volume INTEGER DEFAULT 100,
            offset_minutes INTEGER DEFAULT 0, is_active INTEGER DEFAULT 1)''')
        c.execute('''CREATE TABLE IF NOT EXISTS holidays
            (id INTEGER PRIMARY KEY AUTOINCREMENT, date TEXT NOT NULL UNIQUE,
            type TEXT NOT NULL, description TEXT)''')
        c.execute('''CREATE TABLE IF NOT EXISTS logs
            (id INTEGER PRIMARY KEY AUTOINCREMENT, trigger_time TEXT, rule_id INTEGER,
            sound_file TEXT, status TEXT, message TEXT, timestamp DATETIME DEFAULT CURRENT_TIMESTAMP)''')
        
        try:
            c.execute("ALTER TABLE ring_rules ADD COLUMN target_date TEXT DEFAULT ''")
            conn.commit()
        except sqlite3.OperationalError:
            pass  # 如果字段已存在，则忽略错误

        if not c.execute("SELECT value FROM config WHERE key='port'").fetchone():
            c.execute("INSERT INTO config (key, value) VALUES ('port', '5000')")
            c.execute("INSERT INTO config (key, value) VALUES ('paused', '0')")
            c.execute("INSERT INTO config (key, value) VALUES ('auto_start', '0')")
            c.execute("INSERT INTO config (key, value) VALUES ('admin_pwd', ?)", (generate_password_hash('admin'),))
        conn.commit()
        conn.close()

def get_config(key):
    with _lock:
        conn = get_db()
        res = conn.execute("SELECT value FROM config WHERE key=?", (key,)).fetchone()
        conn.close()
        return res['value'] if res else None

def set_config(key, value):
    with _lock:
        conn = get_db()
        conn.execute("INSERT OR REPLACE INTO config (key, value) VALUES (?, ?)", (key, str(value)))
        conn.commit()
        conn.close()

def get_rules():
    with _lock:
        conn = get_db()
        rows = conn.execute("SELECT * FROM ring_rules ORDER BY time").fetchall()
        conn.close()
        return [dict(r) for r in rows]

def add_rule(time, sound_file, weekdays, desc, volume, offset, target_date=''):
    with _lock:
        conn = get_db()
        conn.execute("INSERT INTO ring_rules (time, sound_file, weekdays, description, volume, offset_minutes, target_date) VALUES (?,?,?,?,?,?,?)",
                     (time, sound_file, weekdays, desc, volume, offset, target_date))
        conn.commit()
        conn.close()

def update_rule(id, time, sound_file, weekdays, desc, volume, offset, target_date=''):
    with _lock:
        conn = get_db()
        # 如果是单次任务（有target_date），编辑时自动将 is_active 恢复为 1
        is_active = 1 if target_date else 1 
        conn.execute("UPDATE ring_rules SET time=?, sound_file=?, weekdays=?, description=?, volume=?, offset_minutes=?, target_date=?, is_active=? WHERE id=?",
                     (time, sound_file, weekdays, desc, volume, offset, target_date, is_active, id))
        conn.commit()
        conn.close()

def delete_rule(id):
    with _lock:
        conn = get_db()
        conn.execute("DELETE FROM ring_rules WHERE id=?", (id,))
        conn.commit()
        conn.close()

def set_rule_active(id, is_active):
    with _lock:
        conn = get_db()
        conn.execute("UPDATE ring_rules SET is_active=? WHERE id=?", (is_active, id))
        conn.commit()
        conn.close()

def get_holidays():
    with _lock:
        conn = get_db()
        rows = conn.execute("SELECT * FROM holidays ORDER BY date DESC").fetchall()
        conn.close()
        return [dict(r) for r in rows]

def add_holiday(date, type, desc):
    with _lock:
        conn = get_db()
        try:
            conn.execute("INSERT INTO holidays (date, type, description) VALUES (?,?,?)", (date, type, desc))
            conn.commit()
        except sqlite3.IntegrityError: pass
        conn.close()

def delete_holiday(id):
    with _lock:
        conn = get_db()
        conn.execute("DELETE FROM holidays WHERE id=?", (id,))
        conn.commit()
        conn.close()

def get_holiday_by_date(date):
    with _lock:
        conn = get_db()
        res = conn.execute("SELECT * FROM holidays WHERE date=?", (date,)).fetchone()
        conn.close()
        return dict(res) if res else None

def add_log(trigger_time, rule_id, sound_file, status, message):
    with _lock:
        conn = get_db()
        conn.execute("INSERT INTO logs (trigger_time, rule_id, sound_file, status, message) VALUES (?,?,?,?,?)",
                     (trigger_time, rule_id, sound_file, status, message))
        conn.commit()
        conn.close()

def get_logs(limit=100):
    with _lock:
        conn = get_db()
        rows = conn.execute("SELECT * FROM logs ORDER BY timestamp DESC LIMIT ?", (limit,)).fetchall()
        conn.close()
        return [dict(r) for r in rows]

def verify_admin_password(password):
    pwd_hash = get_config('admin_pwd')
    return check_password_hash(pwd_hash, password)

def change_admin_password(new_password):
    set_config('admin_pwd', generate_password_hash(new_password))