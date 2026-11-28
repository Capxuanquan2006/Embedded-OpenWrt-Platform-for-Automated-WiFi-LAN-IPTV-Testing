"""
sparkline_xlsx.py
Module dung chung cho tat ca cac bai test: ghi du lieu real-time (moi phut)
vao 1 file .xlsx, tu dong tao/cap nhat sheet "Charts" chua mini line-chart
(gia lap sparkline, vi openpyxl khong ho tro sparkline goc cua Excel) cho
tung cot chi so, bien thien theo thoi gian.

Cach dung:
    from sparkline_xlsx import ReportWriter
    rw = ReportWriter("ket_qua.xlsx", headers=["timestamp", "rtt_ms", "loss_pct"])
    rw.append_row(["2026-08-07 10:00:00", 12.3, 0.0])   # goi moi phut
    ...
    rw.finalize()   # goi khi ket thuc (khong bat buoc, file da duoc luu moi lan append)
"""
import os
import shutil
import datetime
from openpyxl import Workbook, load_workbook
from openpyxl.chart import LineChart, Reference
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter


DATA_SHEET = "Data"
CHART_SHEET = "Charts"


def _apply_axis_scaling(chart, values):
    """Ep truc Y sat voi pham vi du lieu that (co dem 10% moi ben), de
    bien thien nho van hien ro tren mini-chart du truc dang bi an."""
    nums = [v for v in values if isinstance(v, (int, float))]
    if not nums:
        return
    mn, mx = min(nums), max(nums)
    if mn == mx:
        pad = abs(mn) * 0.1 or 1
        mn, mx = mn - pad, mx + pad
    else:
        pad = (mx - mn) * 0.15
        mn, mx = mn - pad, mx + pad
    chart.y_axis.scaling.min = mn
    chart.y_axis.scaling.max = mx


class ReportWriter:
    def __init__(self, path, headers, title=None):
        """
        path: duong dan file .xlsx (se tao moi neu chua co, hoac mo lai neu da co
              va tiep tuc append - dung khi UI bi dong giua chung roi mo lai).
        headers: danh sach ten cot, cot dau tien LUON la timestamp (dang text).
        title: tieu de bai test, ghi o dong 1 sheet Data (tuy chon).

        Neu file da co san nhung header KHONG KHOP voi 'headers' truyen vao
        (vi du sau khi sua lai cau hinh test_config.json, them/bot cot), file
        cu se tu dong duoc doi ten sang '<ten>.bak-<timestamp>.xlsx' va tao
        file moi hoan toan sach - tranh tinh trang du lieu moi bi ghi lech
        cot vao header cu.
        """
        self.path = path
        self.headers = headers
        self.title = title or os.path.basename(path)

        if os.path.exists(path):
            existing_headers = self._peek_existing_headers(path)
            if existing_headers is not None and existing_headers != list(headers):
                backup_path = self._backup_stale_file(path)
                print(f"[ReportWriter] Header cu khong khop, da sao luu file cu sang: {backup_path}")

        if os.path.exists(path):
            self.wb = load_workbook(path)
            if DATA_SHEET not in self.wb.sheetnames:
                self._init_workbook()
        else:
            self.wb = Workbook()
            self.wb.remove(self.wb.active)
            self._init_workbook()

    @staticmethod
    def _peek_existing_headers(path):
        """Doc thu header (dong 3, sheet Data) cua file da co san, khong giu
        workbook mo lau (dong ngay) - tra ve None neu khong doc duoc/khong co."""
        try:
            wb = load_workbook(path, read_only=True)
            if DATA_SHEET not in wb.sheetnames:
                wb.close()
                return None
            ws = wb[DATA_SHEET]
            row = [ws.cell(row=3, column=c).value for c in range(1, ws.max_column + 1)]
            wb.close()
            while row and row[-1] is None:
                row.pop()
            return row
        except Exception:
            return None

    @staticmethod
    def _backup_stale_file(path):
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        base, ext = os.path.splitext(path)
        backup_path = f"{base}.bak-{ts}{ext}"
        shutil.move(path, backup_path)
        return backup_path

    def _init_workbook(self):
        ws = self.wb.create_sheet(DATA_SHEET, 0)
        ws["A1"] = self.title
        ws["A1"].font = Font(bold=True, size=12, name="Arial")
        header_row = 3
        for i, h in enumerate(self.headers, start=1):
            c = ws.cell(row=header_row, column=i, value=h)
            c.font = Font(bold=True, name="Arial", color="FFFFFF")
            c.fill = PatternFill("solid", fgColor="4472C4")
        self._header_row = header_row
        self.wb.create_sheet(CHART_SHEET, 1)
        self.wb.save(self.path)

    @property
    def _ws(self):
        return self.wb[DATA_SHEET]

    def _find_header_row(self):
        ws = self._ws
        for r in range(1, 6):
            if ws.cell(row=r, column=1).value == self.headers[0]:
                return r
        return 3

    def append_row(self, values):
        """Them 1 dong du lieu moi (list gia tri, dung thu tu voi headers),
        luu file, va ve lai sheet Charts voi du lieu moi nhat."""
        ws = self._ws
        header_row = self._find_header_row()
        next_row = ws.max_row + 1
        if ws.max_row < header_row:
            next_row = header_row + 1
        for i, v in enumerate(values, start=1):
            ws.cell(row=next_row, column=i, value=v)
        for i in range(1, len(self.headers) + 1):
            ws.column_dimensions[get_column_letter(i)].width = 16

        self._rebuild_charts(header_row)
        self.wb.save(self.path)

    def _rebuild_charts(self, header_row):
        """Xoa het chart cu, ve lai 1 mini line-chart (kieu sparkline) cho
        moi cot so (bo qua cot timestamp) dua tren toan bo du lieu hien co."""
        ws = self._ws
        last_row = ws.max_row
        if last_row <= header_row:
            return  # chua co du lieu

        if CHART_SHEET in self.wb.sheetnames:
            self.wb.remove(self.wb[CHART_SHEET])
        cs = self.wb.create_sheet(CHART_SHEET, 1)
        cs["A1"] = f"Bien thien theo thoi gian - cap nhat luc {values_now()}"
        cs["A1"].font = Font(bold=True, size=12, name="Arial")

        row_cursor = 3
        for col_idx in range(2, len(self.headers) + 1):  # bo cot 1 (timestamp)
            metric_name = self.headers[col_idx - 1]
            cs.cell(row=row_cursor, column=1, value=metric_name).font = Font(
                bold=True, name="Arial"
            )

            chart = LineChart()
            chart.height = 3.2   # cm - nho gon kieu sparkline
            chart.width = 10
            chart.style = 2
            chart.legend = None
            chart.x_axis.delete = True
            chart.y_axis.delete = True
            chart.title = None

            data_ref = Reference(
                ws, min_col=col_idx, min_row=header_row, max_row=last_row
            )
            chart.add_data(data_ref, titles_from_data=True)
            cats_ref = Reference(ws, min_col=1, min_row=header_row + 1, max_row=last_row)
            chart.set_categories(cats_ref)

            col_values = [ws.cell(row=r, column=col_idx).value for r in range(header_row + 1, last_row + 1)]
            _apply_axis_scaling(chart, col_values)

            anchor = f"B{row_cursor}"
            cs.add_chart(chart, anchor)
            row_cursor += 7  # cach dong cho chart tiep theo

        cs.column_dimensions["A"].width = 22

    def finalize(self):
        self.wb.save(self.path)


def values_now():
    import datetime
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def add_charts_sheet_to_existing(xlsx_path, data_sheet_name=None, timestamp_col=1, header_row=1):
    """
    Dung cho file xlsx da co san (vi du do chuong trinh lan_speedtest cua ban
    tu xuat ra) - doc sheet du lieu, tu dong ve them sheet 'Charts' voi
    mini line-chart cho tung cot so, KHONG dong lai chuong trinh goc.

    xlsx_path: duong dan file da co
    data_sheet_name: ten sheet chua bang du lieu (None = sheet dau tien)
    timestamp_col: cot lam truc thoi gian/danh muc (mac dinh cot 1)
    header_row: dong chua ten cot (mac dinh dong 1 - dung cho ca 4 chuong
                trinh wifi_ping_test/wifi_speedtest/lan_ping_test/lan_speedtest,
                vi cac chuong trinh nay ghi header ngay dong dau, khong co
                dong tieu de rieng phia truoc).
    """
    wb = load_workbook(xlsx_path)
    ws = wb[data_sheet_name] if data_sheet_name else wb.worksheets[0]

    last_row = ws.max_row
    if last_row <= header_row:
        print("Khong co du lieu de ve chart.")
        return

    if CHART_SHEET in wb.sheetnames:
        wb.remove(wb[CHART_SHEET])
    cs = wb.create_sheet(CHART_SHEET)
    cs["A1"] = f"Bien thien theo thoi gian - {os.path.basename(xlsx_path)}"
    cs["A1"].font = Font(bold=True, size=12, name="Arial")

    row_cursor = 3
    for col_idx in range(1, ws.max_column + 1):
        if col_idx == timestamp_col:
            continue
        header_val = ws.cell(row=header_row, column=col_idx).value
        if not header_val:
            continue
        sample = ws.cell(row=header_row + 1, column=col_idx).value
        if not isinstance(sample, (int, float)):
            continue  # bo qua cot khong phai so

        cs.cell(row=row_cursor, column=1, value=str(header_val)).font = Font(
            bold=True, name="Arial"
        )
        chart = LineChart()
        chart.height = 3.2
        chart.width = 10
        chart.legend = None
        chart.x_axis.delete = True
        chart.y_axis.delete = True
        data_ref = Reference(ws, min_col=col_idx, min_row=header_row, max_row=last_row)
        chart.add_data(data_ref, titles_from_data=True)
        cats_ref = Reference(ws, min_col=timestamp_col, min_row=header_row + 1, max_row=last_row)
        chart.set_categories(cats_ref)
        col_values = [ws.cell(row=r, column=col_idx).value for r in range(header_row + 1, last_row + 1)]
        _apply_axis_scaling(chart, col_values)
        cs.add_chart(chart, f"B{row_cursor}")
        row_cursor += 7

    cs.column_dimensions["A"].width = 22
    wb.save(xlsx_path)


def add_pivoted_charts_by_group(xlsx_path, group_col_name, data_sheet_name=None,
                                 timestamp_col_name=None, exclude_cols=None):
    """
    Dung cho file co NHIEU DONG cho 1 thoi diem, moi dong ung voi 1 nhom
    khac nhau (vi du: wifi_ping_test.c - moi chu ky scan ghi 4 dong, moi
    dong 1 target: Facebook/Google/YouTube/Gateway).

    Se tu dong tach du lieu theo cot group_col_name, ve 1 CHART RIENG cho
    tung cap (gia_tri_nhom, cot_so) - vi du "Google - RTT Avg (ms)",
    "YouTube - Jitter/mdev(ms)"... thay vi tron lan 4 host vao 1 duong.

    xlsx_path: duong dan file da co
    group_col_name: ten cot dung de tach nhom (vi du "Target")
    timestamp_col_name: ten cot thoi gian (None = tu tim cot "Timestamp")
    exclude_cols: danh sach ten cot BO QUA, khong ve chart (vi du ["Packets Sent"])
    """
    exclude_cols = set(exclude_cols or [])
    wb = load_workbook(xlsx_path)
    ws = wb[data_sheet_name] if data_sheet_name else wb.worksheets[0]

    headers = {}
    for c in range(1, ws.max_column + 1):
        v = ws.cell(row=1, column=c).value
        if v:
            headers[str(v).strip()] = c

    ts_col = None
    for name in ([timestamp_col_name] if timestamp_col_name else []) + ["Timestamp", "timestamp"]:
        if name and name in headers:
            ts_col = headers[name]
            break
    if ts_col is None:
        ts_col = 1

    group_col = headers.get(group_col_name)
    if group_col is None:
        raise ValueError(
            f"Khong tim thay cot '{group_col_name}' trong sheet. "
            f"Cac cot hien co: {list(headers.keys())}"
        )

    metric_cols = []
    for name, c in headers.items():
        if c in (ts_col, group_col) or name in exclude_cols:
            continue
        sample = ws.cell(row=2, column=c).value
        if isinstance(sample, (int, float)):
            metric_cols.append((name, c))

    last_row = ws.max_row
    if last_row < 2:
        print("Khong co du lieu de ve chart.")
        return

    # Doc toan bo du lieu vao bo nho, giu thu tu xuat hien cua tung nhom
    rows = []
    groups_order = []
    for r in range(2, last_row + 1):
        g = ws.cell(row=r, column=group_col).value
        if g is None:
            continue
        if g not in groups_order:
            groups_order.append(g)
        ts = ws.cell(row=r, column=ts_col).value
        vals = {name: ws.cell(row=r, column=c).value for name, c in metric_cols}
        rows.append((g, ts, vals))

    # Sheet du lieu tam (an) - noi gian tiep du lieu da tach nhom de chart doc
    if "_PivotData" in wb.sheetnames:
        wb.remove(wb["_PivotData"])
    pv = wb.create_sheet("_PivotData")
    pv.sheet_state = "hidden"

    if CHART_SHEET in wb.sheetnames:
        wb.remove(wb[CHART_SHEET])
    cs = wb.create_sheet(CHART_SHEET)
    cs["A1"] = f"Bien thien theo thoi gian (tach theo {group_col_name}) - {os.path.basename(xlsx_path)}"
    cs["A1"].font = Font(bold=True, size=12, name="Arial")

    row_cursor = 3
    pv_col = 1
    for g in groups_order:
        g_rows = [(ts, vals) for (gg, ts, vals) in rows if gg == g]
        if not g_rows:
            continue
        for metric_name, _ in metric_cols:
            pv.cell(row=1, column=pv_col, value="ts")
            pv.cell(row=1, column=pv_col + 1, value=metric_name)
            for i, (ts, vals) in enumerate(g_rows, start=2):
                pv.cell(row=i, column=pv_col, value=ts)
                pv.cell(row=i, column=pv_col + 1, value=vals.get(metric_name))
            n = len(g_rows)

            cs.cell(row=row_cursor, column=1, value=f"{g} - {metric_name}").font = Font(
                bold=True, name="Arial"
            )
            chart = LineChart()
            chart.height = 3.2
            chart.width = 10
            chart.legend = None
            chart.x_axis.delete = True
            chart.y_axis.delete = True
            data_ref = Reference(pv, min_col=pv_col + 1, min_row=1, max_row=n + 1)
            chart.add_data(data_ref, titles_from_data=True)
            cats_ref = Reference(pv, min_col=pv_col, min_row=2, max_row=n + 1)
            chart.set_categories(cats_ref)
            col_values = [vals.get(metric_name) for (ts, vals) in g_rows]
            _apply_axis_scaling(chart, col_values)
            cs.add_chart(chart, f"B{row_cursor}")
            row_cursor += 7
            pv_col += 3  # cach cot, tranh de len nhom tiep theo

    cs.column_dimensions["A"].width = 26
    wb.save(xlsx_path)
