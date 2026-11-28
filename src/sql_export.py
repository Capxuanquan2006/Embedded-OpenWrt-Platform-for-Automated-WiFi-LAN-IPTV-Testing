"""
sql_export.py
Xuat DU LIEU THO cua cac bai test ra SQL cho ky thuat vien (Excel la ban trinh bay cho nguoi dung).

Moi ngay co 1 "kho" SQLite (ket_qua_<ngay>.sqlite - cap nhat tang dan, tu them cot khi bai test co cot moi) va
1 file ket_qua_<ngay>.sql duoc SINH LAI tu kho sau moi lan dong bo:
  - bang `runs`: 1 dong / lan chay (run_id, test_id, ten bai test, nhan lan chay, gio bat dau, bang tan, trang thai)
  - moi bai test / moi file ket qua 1 bang (vd t8_iperf_wifi_vs_lan, t8_rssi, t1_wifi_ping): cot run_id, row_no
    (thu tu dong trong lan chay), roi cac cot cua bai test. Du lieu GIU DANG GOC (vd ping: moi dong 1 dich).
  - ten cot doi sang chu thuong khong dau, khong khoang trang (khong can dau nhay khi truy van); ten cot goc
    ghi trong chu thich cua lenh CREATE TABLE.
  - kieu cot suy ra tu du lieu that: INTEGER / DOUBLE PRECISION / VARCHAR(255) / TEXT.
File .sql dung cu phap chung cua SQLite / MySQL / PostgreSQL (CREATE TABLE IF NOT EXISTS, INSERT nhieu dong),
import lai nhieu lan van an toan: truoc khi nap, moi lan chay trong file bi xoa theo run_id roi nap lai.
"""
import os
import re
import sqlite3
import datetime
import unicodedata

RESERVED = {
    "all", "and", "any", "as", "by", "case", "check", "column", "default", "desc", "else", "end", "from", "group",
    "in", "index", "is", "join", "key", "left", "limit", "not", "null", "on", "or", "order", "primary", "references",
    "right", "row", "rows", "rank", "select", "table", "then", "to", "user", "values", "when", "where", "window",
    "groups", "read", "write", "current_timestamp", "current_date", "current_time",
}
FIXED_COLS = ("run_id", "row_no")
RUNS_COLS = ("run_id", "test_id", "test_label", "run_label", "started_at", "band", "status", "updated_at")
CHUNK = 200


def _slug(s):
    s = unicodedata.normalize("NFKD", str(s)).encode("ascii", "ignore").decode()
    return re.sub(r"[^0-9a-zA-Z]+", "_", s).strip("_").lower()


def table_name(sheet):
    n = _slug(sheet) or "t"
    return ("t_" + n if n[0].isdigit() else n)[:60]


def column_name(header):
    n = _slug(header) or "col"
    if n[0].isdigit():
        n = "c_" + n
    if n in RESERVED or n in FIXED_COLS:
        n += "_val"
    return n[:60]


def _py(v):
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, (datetime.datetime, datetime.date)):
        return v.strftime("%Y-%m-%d %H:%M:%S") if isinstance(v, datetime.datetime) else v.isoformat()
    if isinstance(v, float) and (v != v or v in (float("inf"), float("-inf"))):
        return None
    if isinstance(v, str):
        return v.replace("\x00", "")
    return v


def _ensure_table(con, table, headers):
    """Tao bang (neu chua co) va them cot con thieu; tra ve danh sach ten cot SQL ung voi 'headers'."""
    con.execute("CREATE TABLE IF NOT EXISTS column_map (table_name TEXT, column_name TEXT, source_header TEXT, "
                "PRIMARY KEY (table_name, column_name))")
    existing = [r[1] for r in con.execute(f'PRAGMA table_info("{table}")')]
    if not existing:
        con.execute(f'CREATE TABLE "{table}" (run_id TEXT, row_no INTEGER)')
        existing = list(FIXED_COLS)
    mapped = {r[0]: r[1] for r in con.execute(
        "SELECT source_header, column_name FROM column_map WHERE table_name = ?", (table,))}
    used = set(existing)
    cols = []
    for h in headers:
        if h in mapped and mapped[h] in used:
            cols.append(mapped[h])
            continue
        base = column_name(h)
        name, k = base, 2
        while name in used:
            name = f"{base[:56]}_{k}"
            k += 1
        con.execute(f'ALTER TABLE "{table}" ADD COLUMN "{name}"')
        con.execute("INSERT INTO column_map VALUES (?, ?, ?)", (table, name, h))
        used.add(name)
        mapped[h] = name
        cols.append(name)
    return cols


def upsert_run(db_path, run, tables):
    """Cap nhat 1 lan chay vao kho: xoa cac dong cu cua run_id roi nap du lieu moi nhat.
    run: dict(run_id, test_id, test_label, run_label, started_at, band, status)
    tables: list (ten_bang, headers, rows) - du lieu GOC cua lan chay."""
    con = sqlite3.connect(db_path, timeout=30, isolation_level=None)
    try:
        con.execute("BEGIN")
        con.execute("CREATE TABLE IF NOT EXISTS runs (run_id TEXT PRIMARY KEY, test_id TEXT, test_label TEXT, "
                    "run_label TEXT, started_at TEXT, band TEXT, status TEXT, updated_at TEXT)")
        for table, headers, rows in tables:
            table = table_name(table)
            cols = _ensure_table(con, table, headers)
            con.execute(f'DELETE FROM "{table}" WHERE run_id = ?', (run["run_id"],))
            marks = ",".join("?" * (2 + len(cols)))
            con.executemany(
                f'INSERT INTO "{table}" (run_id, row_no, {",".join(chr(34) + c + chr(34) for c in cols)}) VALUES ({marks})',
                [(run["run_id"], i + 1, *[_py(v) for v in r]) for i, r in enumerate(rows)])
        con.execute("INSERT OR REPLACE INTO runs VALUES (?,?,?,?,?,?,?,?)",
                    (run["run_id"], run.get("test_id"), run.get("test_label"), run.get("run_label"),
                     run.get("started_at"), run.get("band"), run.get("status"),
                     datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
        con.execute("COMMIT")
    except Exception:
        try:
            con.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        con.close()


def _lit(v):
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return repr(v)
    return "'" + str(v).replace("'", "''") + "'"


def _sql_type(values):
    vals = [v for v in values if v is not None]
    if not vals:
        return "VARCHAR(255)"
    if all(isinstance(v, int) and not isinstance(v, bool) for v in vals):
        return "INTEGER"
    if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in vals):
        return "DOUBLE PRECISION"
    return "TEXT" if max(len(str(v)) for v in vals) > 255 else "VARCHAR(255)"


def dump_sql(db_path, sql_path, day=None):
    """Sinh lai file .sql tu kho (ghi nguyen tu: file tam roi doi ten)."""
    con = sqlite3.connect(db_path, timeout=30)
    try:
        runs = con.execute("SELECT run_id, test_id, test_label, run_label, started_at, band, status, updated_at "
                           "FROM runs ORDER BY started_at, run_id").fetchall()
        tables = [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT IN ('runs','column_map') "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        out = [
            f"-- Ket qua cac bai test ngay {day or ''} - tao tu dong boi dashboard, cap nhat luc "
            f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S}.",
            "-- Cu phap chung cho SQLite / MySQL / PostgreSQL. Import lai nhieu lan van an toan: moi lan chay (run_id)",
            "-- duoc xoa roi nap lai. Bang 'runs' = 1 dong / lan chay; cac bang con lai noi voi 'runs' qua cot run_id.",
            "-- Neu CSDL cua ban da co bang cu thieu cot moi: them cot bang ALTER TABLE <bang> ADD COLUMN <cot> <kieu>;",
            "",
            "BEGIN;",
            "",
            "CREATE TABLE IF NOT EXISTS runs (",
            "  run_id VARCHAR(64) PRIMARY KEY,",
            "  test_id VARCHAR(64),",
            "  test_label VARCHAR(255),",
            "  run_label VARCHAR(255),",
            "  started_at VARCHAR(32),",
            "  band VARCHAR(32),",
            "  status VARCHAR(16),",
            "  updated_at VARCHAR(32)",
            ");",
            "",
        ]
        data = {}
        for t in tables:
            info = [r[1] for r in con.execute(f'PRAGMA table_info("{t}")')]
            cols = [c for c in info if c not in FIXED_COLS]
            rows = con.execute(f'SELECT run_id, row_no, {",".join(chr(34) + c + chr(34) for c in cols)} FROM "{t}" '
                               f'ORDER BY run_id, row_no').fetchall()
            hdr = {r[0]: r[1] for r in con.execute("SELECT column_name, source_header FROM column_map "
                                                   "WHERE table_name = ?", (t,))}
            data[t] = (cols, rows)
            out.append(f"CREATE TABLE IF NOT EXISTS {t} (")
            out.append("  run_id VARCHAR(64) NOT NULL,")
            out.append("  row_no INTEGER NOT NULL,")
            for i, c in enumerate(cols):
                typ = _sql_type([r[2 + i] for r in rows])
                note = f'  -- "{hdr[c]}"'.replace("\n", " ") if hdr.get(c) and hdr[c] != c else ""
                out.append(f"  {c} {typ},{note}")
            out.append("  PRIMARY KEY (run_id, row_no)")
            out.append(");")
            out.append("")
        if runs:
            ids = ", ".join(_lit(r[0]) for r in runs)
            out.append(f"DELETE FROM runs WHERE run_id IN ({ids});")
            for i in range(0, len(runs), CHUNK):
                out.append("INSERT INTO runs (run_id, test_id, test_label, run_label, started_at, band, status, "
                           "updated_at) VALUES")
                out.append(",\n".join("  (" + ", ".join(_lit(v) for v in r) + ")" for r in runs[i:i + CHUNK]) + ";")
            out.append("")
        for t in tables:
            cols, rows = data[t]
            if not rows:
                continue
            ids = sorted({r[0] for r in rows})
            out.append(f"DELETE FROM {t} WHERE run_id IN ({', '.join(_lit(i) for i in ids)});")
            head = f"INSERT INTO {t} (run_id, row_no, {', '.join(cols)}) VALUES"
            for i in range(0, len(rows), CHUNK):
                out.append(head)
                out.append(",\n".join("  (" + ", ".join(_lit(v) for v in r) + ")" for r in rows[i:i + CHUNK]) + ";")
            out.append("")
        out.append("COMMIT;")
    finally:
        con.close()
    tmp = sql_path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(out) + "\n")
    os.replace(tmp, sql_path)
