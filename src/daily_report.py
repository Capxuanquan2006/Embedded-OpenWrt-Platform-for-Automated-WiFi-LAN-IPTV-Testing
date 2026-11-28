"""
daily_report.py
Dong bo ket qua cua tung LAN CHAY (file xlsx rieng) vao 1 file Excel DUY NHAT CUA NGAY - goi lai nhieu lan
trong luc bai test dang chay thi file ngay duoc CAP NHAT LIEN TUC (dong cua chinh lan chay do duoc thay bang
du lieu moi nhat, khong bi trung):
  - moi bai test = 1 sheet (du lieu + bieu do nam chung sheet; bieu do ben phai bang du lieu)
  - moi lan chay them vao cuoi sheet, danh dau o cot A bang nhan "L<n> | HH:MM | <bang tan>"
    -> loc (AutoFilter) cot A de xem tung lan; bieu do (mac dinh chi ve dong dang hien) doi theo bo loc
  - file nhieu dong / 1 thoi diem (vi du ping nhieu dich): chuyen thanh dang NGANG (1 dong / chu ky,
    cot "<ten nhom> | <chi so>") de moi chi so ve duoc 1 bieu do nhieu duong
  - cac sheet bat dau bang "_" la sheet an chua so lan chay / cau hinh bieu do (khong sua)
Ham chinh: sync_runs_into_daily(...)
"""
import os
import re
import json
import time
import datetime
import threading
from collections import OrderedDict

import sql_export
from openpyxl import Workbook, load_workbook
from openpyxl.chart import LineChart, Reference, Series
from openpyxl.drawing.spreadsheet_drawing import AbsoluteAnchor
from openpyxl.drawing.xdr import XDRPoint2D, XDRPositiveSize2D
from openpyxl.utils.units import cm_to_EMU, pixels_to_EMU
from openpyxl.styles import Font, PatternFill, Alignment
from openpyxl.utils import get_column_letter

RUN_COL = "lan_chay"
SEP = " | "
RUNS_SHEET = "_runs"
CHARTS_SHEET = "_charts"
_LOCK = threading.Lock()

HEADER_FONT = Font(bold=True, name="Arial", color="FFFFFF")
HEADER_FILL = PatternFill("solid", fgColor="4472C4")


def _is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def safe_sheet_name(name):
    name = re.sub(r"[\[\]:*?/\\]", "_", str(name)).strip("'")
    return name[:31] or "Sheet"


# ---------------------------------------------------------------- doc file nguon (file cua 1 lan chay)
def _find_header_row(ws, limit=8):
    """Dong tieu de = dong dau tien (trong vai dong dau) co tu 2 o co gia tri tro len VA dong ngay duoi no
    cung co tu 2 o (dong du lieu). File do ReportWriter tao co dong 1 = tieu de bai test (1 o), dong 2 = chu
    thich (1 o), dong 3 = header; file do chuong trinh nhi phan tao co header ngay dong 1."""
    def filled(r):
        return sum(1 for c in range(1, ws.max_column + 1) if ws.cell(row=r, column=c).value not in (None, ""))
    for r in range(1, min(limit, ws.max_row) + 1):
        if filled(r) >= 2 and r + 1 <= ws.max_row and filled(r + 1) >= 2:
            return r
    for r in range(1, min(limit, ws.max_row) + 1):      # file chi co header, chua co dong du lieu
        if filled(r) >= 2:
            return r
    return 1


def read_source(path):
    """Doc file xlsx cua 1 lan chay -> (headers, rows). Bo cot khong co ten va dong trong."""
    wb = load_workbook(path, data_only=True)
    ws = wb["Data"] if "Data" in wb.sheetnames else wb.worksheets[0]
    hr = _find_header_row(ws)
    idxs, headers = [], []
    for c in range(1, ws.max_column + 1):
        v = ws.cell(row=hr, column=c).value
        if v not in (None, ""):
            idxs.append(c)
            headers.append(str(v).strip())
    rows = []
    for r in range(hr + 1, ws.max_row + 1):
        vals = [ws.cell(row=r, column=c).value for c in idxs]
        if any(v not in (None, "") for v in vals):
            rows.append(vals)
    wb.close()
    return headers, rows


def pivot_wide(headers, rows, group_col):
    """File nhieu dong / 1 thoi diem (moi dong 1 nhom, vd 1 dich ping) -> dang NGANG: 1 dong / chu ky,
    cot '<nhom> | <chi so>' cho cac cot so, cot khong phai so (vd 'Bang tan') giu nguyen 1 lan.
    Chu ky moi bat dau khi 1 nhom xuat hien lan thu 2 trong cung khoi dong lien tiep."""
    if group_col not in headers:
        return None
    gi = headers.index(group_col)
    ti = next((i for i, h in enumerate(headers) if h in ("Timestamp", "timestamp")), 0)
    others = [i for i in range(len(headers)) if i not in (gi, ti)]
    numeric = [i for i in others if any(_is_num(r[i]) for r in rows)]
    static = [i for i in others if i not in numeric]
    groups = []
    for r in rows:
        g = r[gi]
        if g is not None and g not in groups:
            groups.append(g)
    new_headers = [headers[ti]] + [headers[i] for i in static] + \
                  [f"{g}{SEP}{headers[i]}" for g in groups for i in numeric]
    out, block = [], OrderedDict()

    def flush():
        if not block:
            return
        first = next(iter(block.values()))
        row = [first[ti]] + [first[i] for i in static]
        for g in groups:
            src = block.get(g)
            row += [(src[i] if src else None) for i in numeric]
        out.append(row)

    for r in rows:
        g = r[gi]
        if g is None:
            continue
        if g in block:
            flush()
            block = OrderedDict()
        block[g] = r
    flush()
    return new_headers, out


# ---------------------------------------------------------------- file ngay
def _style_header(cell):
    cell.font = HEADER_FONT
    cell.fill = HEADER_FILL
    cell.alignment = Alignment(wrap_text=True, vertical="center")


def _load_or_create(path, log):
    if os.path.exists(path):
        try:
            return load_workbook(path)
        except Exception as e:
            bak = f"{path}.corrupt-{datetime.datetime.now():%Y%m%d_%H%M%S}"
            os.replace(path, bak)
            log(f"[!] File ngay bi loi ({e}) - da doi ten thanh {bak}, tao file moi.")
    wb = Workbook()
    wb.remove(wb.active)
    return wb


def _meta_sheet(wb, name, headers):
    if name in wb.sheetnames:
        return wb[name]
    ws = wb.create_sheet(name)
    ws.append(headers)
    ws.sheet_state = "hidden"
    return ws


def _next_run_no(runs_ws, test_id):
    n = 0
    for r in range(2, runs_ws.max_row + 1):
        if runs_ws.cell(row=r, column=1).value == test_id:
            try:
                n = max(n, int(runs_ws.cell(row=r, column=2).value))
            except (TypeError, ValueError):
                pass
    return n + 1


def _get_excludes(charts_ws):
    ex = {}
    for r in range(2, charts_ws.max_row + 1):
        name = charts_ws.cell(row=r, column=1).value
        if name:
            try:
                ex[name] = set(json.loads(charts_ws.cell(row=r, column=2).value or "[]"))
            except ValueError:
                ex[name] = set()
    return ex


def _set_excludes(charts_ws, sheet, exclude):
    for r in range(2, charts_ws.max_row + 1):
        if charts_ws.cell(row=r, column=1).value == sheet:
            cur = set(json.loads(charts_ws.cell(row=r, column=2).value or "[]"))
            charts_ws.cell(row=r, column=2, value=json.dumps(sorted(cur | set(exclude)), ensure_ascii=False))
            return
    charts_ws.append([sheet, json.dumps(sorted(set(exclude)), ensure_ascii=False)])


def _sheet_headers(ws):
    return [ws.cell(row=1, column=c).value for c in range(1, ws.max_column + 1) if ws.cell(row=1, column=c).value]


def _append_rows(ws, label, headers, rows):
    """Them cac dong cua 1 lan chay vao cuoi sheet; cot moi (header chua co) duoc them o ben phai."""
    if ws.max_row < 1 or ws.cell(row=1, column=1).value != RUN_COL:
        c = ws.cell(row=1, column=1, value=RUN_COL)
        _style_header(c)
        ws.column_dimensions["A"].width = 22
    sheet_headers = _sheet_headers(ws)
    col_of = {h: i + 1 for i, h in enumerate(sheet_headers)}
    for h in headers:
        if h not in col_of:
            col = len(col_of) + 1
            col_of[h] = col
            _style_header(ws.cell(row=1, column=col, value=h))
            ws.column_dimensions[get_column_letter(col)].width = 20 if col == 2 else 16
    ws.row_dimensions[1].height = 45
    start = 2
    while ws.cell(row=start, column=1).value is not None:   # dong trong dau tien duoi du lieu
        start += 1
    for i, vals in enumerate(rows):
        r = start + i
        ws.cell(row=r, column=1, value=label)
        for h, v in zip(headers, vals):
            ws.cell(row=r, column=col_of[h], value=v)
    last = start + len(rows) - 1
    ncols = len(col_of)
    ws.auto_filter.ref = f"A1:{get_column_letter(ncols)}{last}"
    ws.freeze_panes = "C2"
    return ncols, last


def _rebuild_charts(ws, exclude):
    """Ve lai bieu do cua sheet tu du lieu hien co: moi chi so 1 bieu do (cac cot '<nhom> | <chi so>' cung
    chi so -> 1 bieu do nhieu duong). Dat ben phai bang du lieu. Bieu do chi ve cac dong DANG HIEN nen
    loc cot A (lan chay) se doi bieu do theo."""
    ws._charts = []
    last = 1
    while ws.cell(row=last + 1, column=1).value is not None:
        last += 1
    headers = _sheet_headers(ws)
    ncols = len(headers)
    if last < 2:
        return
    groups = OrderedDict()
    for c in range(3, ncols + 1):
        h = str(ws.cell(row=1, column=c).value)
        metric = h.split(SEP, 1)[1] if SEP in h else h
        if metric in exclude or h in exclude:
            continue
        if not any(_is_num(ws.cell(row=r, column=c).value) for r in range(2, last + 1)):
            continue
        groups.setdefault(metric, []).append(c)
    cats = Reference(ws, min_col=2, min_row=2, max_row=last)
    # Neo bieu do theo VI TRI TUYET DOI (khong theo so dong): khi loc lam an dong thi bieu do khong dich chuyen
    # chong len nhau. Bat dau ben phai bang du lieu.
    def col_px(c):
        w = ws.column_dimensions[get_column_letter(c)].width or 8.43
        return int(w * 7 + 5)
    # Doi cong them ~160px vi moi phan mem (Excel / LibreOffice) quy doi do rong cot ra pixel hoi khac nhau,
    # sheet nhieu cot thi lech cong don ~1 cot -> bieu do de len cot cuoi.
    x0 = sum(col_px(c) for c in range(1, ncols + 1)) + 160
    CH_W, CH_H = 15, 8                                   # cm
    w_px, h_px = int(CH_W / 2.54 * 96), int(CH_H / 2.54 * 96)
    for k, (metric, cols) in enumerate(groups.items()):
        ch = LineChart()
        ch.title = metric
        ch.height, ch.width = CH_H, CH_W
        ch.x_axis.delete = False
        ch.y_axis.delete = False
        ch.x_axis.tickLblSkip = 10
        for c in cols:
            h = str(ws.cell(row=1, column=c).value)
            name = h.split(SEP, 1)[0] if SEP in h else metric   # chu thich chi giu ten nhom (vd ten dich ping)
            ch.series.append(Series(Reference(ws, min_col=c, min_row=2, max_row=last), title=name))
        ch.set_categories(cats)
        if len(cols) == 1:
            ch.legend = None
        else:
            ch.legend.position = "b"
        for sr in ch.series:
            sr.smooth = False
            sr.marker.symbol = "none"
        x = x0 + (k % 2) * (w_px + 16)
        y = 8 + (k // 2) * (h_px + 16)
        ch.anchor = AbsoluteAnchor(pos=XDRPoint2D(pixels_to_EMU(x), pixels_to_EMU(y)),
                                   ext=XDRPositiveSize2D(cm_to_EMU(CH_W), cm_to_EMU(CH_H)))
        ws.add_chart(ch)


def _sort_sheets(wb):
    def key(ws):
        hidden = ws.sheet_state != "visible"
        m = re.match(r"T(\d+)", ws.title)
        return (hidden, int(m.group(1)) if m else 999, ws.title)
    wb._sheets.sort(key=key)


def _save_atomic(wb, path):
    tmp = path + ".tmp"
    wb.save(tmp)
    os.replace(tmp, path)


def _find_run_rows(runs_ws, test_id, run_key):
    """Cac dong cua lan chay nay trong sheet an _runs: ({sheet: so_dong}, n, nhan_cu) - rong neu chua co."""
    rows, n, label = {}, None, None
    for r in range(2, runs_ws.max_row + 1):
        if runs_ws.cell(row=r, column=1).value == test_id and str(runs_ws.cell(row=r, column=9).value) == str(run_key):
            rows[runs_ws.cell(row=r, column=6).value] = r
            n = int(runs_ws.cell(row=r, column=2).value)
            label = runs_ws.cell(row=r, column=3).value
    return rows, n, label


def _delete_label_rows(ws, label):
    """Xoa moi dong cua sheet co cot A = label (thuong la khoi cuoi sheet), tu duoi len."""
    hits = [r for r in range(2, ws.max_row + 1) if ws.cell(row=r, column=1).value == label]
    i = len(hits) - 1
    while i >= 0:
        j = i
        while j > 0 and hits[j - 1] == hits[j] - 1:
            j -= 1
        ws.delete_rows(hits[j], i - j + 1)
        i = j - 1


def _prepare_sources(sources, log):
    prepared, skipped = [], []
    for s_ in sources:
        try:
            headers, rows = read_source(s_["path"])
        except Exception as e:             # file dang duoc ghi do (zip chua dong) -> bo qua, lan dong bo sau se doc lai
            skipped.append((s_["path"], f"khong doc duoc ({type(e).__name__})"))
            continue
        if not rows:
            skipped.append((s_["path"], "chua co dong du lieu nao"))
            continue
        raw_headers, raw_rows = headers, rows          # du lieu GOC (cho file SQL)
        if s_.get("group_col"):
            p = pivot_wide(headers, rows, s_["group_col"])
            if p is None:
                log(f"[!] Khong thay cot nhom '{s_['group_col']}' trong {os.path.basename(s_['path'])} - giu dang dong goc.")
            else:
                headers, rows = p
        prepared.append((safe_sheet_name(s_["sheet"]), headers, rows, list(s_.get("exclude") or []), s_["path"],
                         raw_headers, raw_rows))
    return prepared, skipped


def _export_sql(daily_path, work, results, log):
    """Ghi du lieu GOC cua cac lan chay vua dong bo vao kho SQLite cua ngay roi sinh lai file .sql. Loi o buoc
    nay khong lam hong file Excel: chi ghi vao ket qua (khoa 'sql_error') de dashboard bao."""
    base = os.path.splitext(daily_path)[0]
    db_path, sql_path = base + ".sqlite", base + ".sql"
    try:
        for run, prepared, _skipped in work:
            if not prepared or not results.get(run["run_key"], {}).get("label"):
                continue
            status = ("cancelled" if run.get("cancelled") else ("done" if run.get("final") else "running"))
            meta = {"run_id": f"{run['test_id']}_{run['start_dt']:%Y%m%d_%H%M%S}", "test_id": run["test_id"],
                    "test_label": run.get("test_label") or run["test_id"],
                    "run_label": results[run["run_key"]]["label"],
                    "started_at": f"{run['start_dt']:%Y-%m-%d %H:%M:%S}", "band": run.get("band_text"), "status": status}
            sql_export.upsert_run(db_path, meta, [(sheet, rh, rr) for sheet, _h, _r, _e, _p, rh, rr in prepared])
        day = os.path.basename(base).replace("ket_qua_", "")
        sql_export.dump_sql(db_path, sql_path, day)
        for r in results.values():
            r["sql"] = sql_path
    except Exception as e:
        for r in results.values():
            r["sql_error"] = f"{type(e).__name__}: {e}"
        log(f"[!] Khong xuat duoc file SQL ({e}) - file Excel van duoc cap nhat binh thuong.")


def _drop_columns(ws, names):
    """Xoa khoi sheet cac cot co tieu de trong 'names' (tru cot lan chay); cap nhat lai bo loc va do rong cot."""
    names = {n for n in names if n != RUN_COL}
    if not names:
        return
    cols = [c for c in range(1, ws.max_column + 1) if ws.cell(row=1, column=c).value in names]
    for c in sorted(cols, reverse=True):
        ws.delete_cols(c)
    if cols:
        ncols = len(_sheet_headers(ws))
        last = 1
        while ws.cell(row=last + 1, column=1).value is not None:
            last += 1
        for c in range(1, ncols + 2):
            ws.column_dimensions[get_column_letter(c)].width = 22 if c == 1 else (20 if c == 2 else 16)
        ws.auto_filter.ref = f"A1:{get_column_letter(ncols)}{last}"


def sync_runs_into_daily(daily_path, runs, log=print, sql_export_on=True, drop_columns=None):
    """Dong bo 1 hoac nhieu lan chay (dang chay hoac vua xong) vao file ngay - doc file nguon MOI NHAT, thay phan
    dong cua lan chay do trong file ngay, ve lai bieu do, luu. Goi lai bao nhieu lan cung duoc.
    runs: list dict(test_id, run_key, start_dt, band_text, cancelled, sources=[dict(path, sheet, group_col, exclude)],
                    log=callable tuy chon)
    Tra ve {run_key: dict(label, new (lan dau ghi), merged=[(sheet, so_dong)], skipped=[(path, ly_do)])}.
    Nguon nao doc loi tam thoi thi giu nguyen du lieu da ghi truoc do cua sheet do."""
    work = []
    for run in runs:
        rlog = run.get("log") or log
        prepared, skipped = _prepare_sources(run["sources"], rlog)
        work.append((run, prepared, skipped))
    results = {}
    if not any(w[1] for w in work):
        for run, _, skipped in work:
            results[run["run_key"]] = {"label": None, "new": False, "merged": [], "skipped": skipped}
        return results

    os.makedirs(os.path.dirname(daily_path) or ".", exist_ok=True)
    with _LOCK:
        last_err = None
        for attempt in range(3):
            try:
                wb = _load_or_create(daily_path, log)
                runs_ws = _meta_sheet(wb, RUNS_SHEET,
                                      ["test_id", "n", "label", "start", "band", "sheet", "rows", "source", "run_key"])
                charts_ws = _meta_sheet(wb, CHARTS_SHEET, ["sheet", "exclude_json"])
                results = {}
                for run, prepared, skipped in work:
                    if not prepared:
                        results[run["run_key"]] = {"label": None, "new": False, "merged": [], "skipped": skipped}
                        continue
                    existing, n, old_label = _find_run_rows(runs_ws, run["test_id"], run["run_key"])
                    is_new = n is None
                    if is_new:
                        n = _next_run_no(runs_ws, run["test_id"])
                    label = (f"L{n} | {run['start_dt']:%H:%M} | {run.get('band_text') or '?'}"
                             + (" (huy)" if run.get("cancelled") else ""))
                    merged = []
                    for sheet, headers, rows, exclude, src_path, _rh, _rr in prepared:
                        ws = wb[sheet] if sheet in wb.sheetnames else wb.create_sheet(sheet)
                        drop = set((drop_columns or {}).get(sheet) or [])
                        if drop:                                   # bo cot khong muon (vd 'direction') truoc khi ghi
                            keep = [i for i, h in enumerate(headers) if h not in drop]
                            headers, rows = [headers[i] for i in keep], [[r[i] for i in keep] for r in rows]
                        if old_label:
                            _delete_label_rows(ws, old_label)
                        _append_rows(ws, label, headers, rows)
                        _drop_columns(ws, drop)
                        _set_excludes(charts_ws, sheet, exclude)
                        row_vals = [run["test_id"], n, label, f"{run['start_dt']:%Y-%m-%d %H:%M:%S}",
                                    run.get("band_text"), sheet, len(rows), os.path.basename(src_path), str(run["run_key"])]
                        if sheet in existing:
                            for c, v in enumerate(row_vals, start=1):
                                runs_ws.cell(row=existing[sheet], column=c, value=v)
                        else:
                            runs_ws.append(row_vals)
                        merged.append((sheet, len(rows)))
                    if old_label and old_label != label:   # doi nhan (vd them '(huy)') cho cac sheet khong co trong dot dong bo nay
                        for sh, r_ in existing.items():
                            if sh not in {m[0] for m in merged} and sh in wb.sheetnames:
                                for rr in range(2, wb[sh].max_row + 1):
                                    if wb[sh].cell(row=rr, column=1).value == old_label:
                                        wb[sh].cell(row=rr, column=1, value=label)
                                runs_ws.cell(row=r_, column=3, value=label)
                    results[run["run_key"]] = {"label": label, "new": is_new, "merged": merged, "skipped": skipped}
                excl = _get_excludes(charts_ws)
                for ws in wb.worksheets:                       # ve lai bieu do cua TAT CA sheet du lieu
                    if not ws.title.startswith("_"):
                        _rebuild_charts(ws, excl.get(ws.title, set()))
                _sort_sheets(wb)
                wb.active = 0
                _save_atomic(wb, daily_path)
                if sql_export_on:
                    _export_sql(daily_path, work, results, log)
                return results
            except (PermissionError, OSError) as e:
                last_err = e
                time.sleep(3)
        raise last_err


def rebuild_charts_in_file(path):
    """Ve lai bieu do cua TAT CA sheet trong 1 file ngay co san (vi du de ap dung vi tri/kieu bieu do moi cho file cu)."""
    with _LOCK:
        wb = load_workbook(path)
        excl = _get_excludes(wb[CHARTS_SHEET]) if CHARTS_SHEET in wb.sheetnames else {}
        for ws in wb.worksheets:
            if not ws.title.startswith("_"):
                _rebuild_charts(ws, excl.get(ws.title, set()))
        _save_atomic(wb, path)
