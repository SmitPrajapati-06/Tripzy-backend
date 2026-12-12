"""The PDF report: a real document (text, tables, vector charts), A4 portrait.

Fonts are embedded (``app/assets/fonts``, SIL Open Font License): the brand
font, plus Noto Sans for other alphabets, Devanagari and Gujarati, loaded only
when the report contains such text. Characters none of them has (emoji, other
scripts) can't be printed: symbols are dropped, letters become "?".
"""

import io
import logging
import unicodedata
from collections.abc import Sequence
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

from fontTools.ttLib import TTFont
from fpdf import FPDF
from fpdf.enums import MethodReturnValue

from app.core.money import format_minor
from app.schemas.report import MemberSettlement, ReportExpense, TrendPoint
from app.services.report_csv import BALANCE_STATUS, file_name
from app.services.report_service import Report

ASSETS = Path(__file__).resolve().parent.parent / "assets"
MAX_TRANSACTIONS = 1000
MAX_SETTLEMENTS = 100
LARGEST = 10
CHART_BARS = 40

INK = (28, 20, 51)
SOFT = (91, 84, 112)
BRAND = (124, 58, 237)
BRAND_DARK = (76, 29, 149)
TINT = (245, 243, 255)
LINE = (221, 214, 254)
RED = (190, 18, 60)
AMBER = (180, 83, 9)
GREEN = (4, 120, 87)
WHITE = (255, 255, 255)
MARGIN = 14
METHODS = {"cash": "Cash", "upi": "UPI", "bank_transfer": "Bank transfer", "other": "Other"}
PERIODS = {
    "all": "All time", "today": "Today", "last_7_days": "Last 7 days", "last_30_days": "Last 30 days", "this_month": "This month",
    "last_month": "Last month", "custom": "Custom dates",
}

# fpdf2 and fontTools describe every font subset at INFO and WARNING level.
for _name in ("fontTools", "fpdf"):
    logging.getLogger(_name).setLevel(logging.ERROR)

# --- Fonts and text -------------------------------------------------------------------------------

BASE_FONT = "PlusJakartaSans"
FALLBACK_FONTS = ("NotoSans", "NotoSansDevanagari", "NotoSansGujarati")
COMPLEX_FONTS = {"NotoSansDevanagari", "NotoSansGujarati"}  # letters change shape: need text shaping


def _font_file(family: str, weight: str = "400Regular") -> Path:
    return ASSETS / "fonts" / f"{family}_{weight}.ttf"


@lru_cache
def _glyphs(family: str) -> frozenset[int]:
    with TTFont(_font_file(family), lazy=True) as font:
        return frozenset(font.getBestCmap())


@lru_cache(maxsize=4096)
def _font_for(char: str) -> str | None:
    return next((f for f in (BASE_FONT, *FALLBACK_FONTS) if ord(char) in _glyphs(f)), None)


def printable(text: str) -> str:
    """``text`` without what the fonts can't print."""
    out = []
    for char in " ".join(text.split()):
        if _font_for(char):
            out.append(char)
        elif unicodedata.category(char)[0] in "LN":
            out.append("?")
    return " ".join("".join(out).split())


def short_date(day) -> str:
    return f"{day.day} {day:%b} {day.year}"


class Column(NamedTuple):
    title: str
    width: float  # mm; they add up to the page's content width (182)
    align: str = "L"


class ReportPDF(FPDF):
    def __init__(self, title: str, used_text: str) -> None:
        super().__init__("P", "mm", "A4")
        self.title_text = title
        self.set_margins(MARGIN, MARGIN, MARGIN)
        self.set_auto_page_break(True, margin=18)
        self.c_margin = 1.5
        families = {f for f in map(_font_for, set(used_text)) if f} - {BASE_FONT}
        for family in (BASE_FONT, *(f for f in FALLBACK_FONTS if f in families)):
            self.add_font(family, "", _font_file(family))
            self.add_font(family, "B", _font_file(family, "700Bold"))
        if families:
            self.set_fallback_fonts([f for f in FALLBACK_FONTS if f in families], exact_match=False)
        self.set_font(BASE_FONT, size=9)
        if families & COMPLEX_FONTS:
            self.set_text_shaping(True)
        self.set_title(title)
        self.set_author("Tripzy")
        self.set_creator("Tripzy")
        self.set_lang("en")

    # --- Every page ---

    def header(self) -> None:
        if self.page_no() == 1:
            return
        self.style(8, SOFT)
        self.cell(0, 5, self.fit(self.title_text, 182), align="L", new_x="LMARGIN", new_y="NEXT")
        self.set_draw_color(*LINE)
        self.line(MARGIN, self.get_y(), self.w - MARGIN, self.get_y())
        self.ln(4)

    def footer(self) -> None:
        self.set_y(-13)
        self.style(8, SOFT)
        self.cell(91, 5, "Made with Tripzy")
        self.cell(91, 5, f"Page {self.page_no()} of {{nb}}", align="R")

    # --- Building blocks ---

    def style(self, size: float, color=INK, bold: bool = False) -> None:
        self.set_font(BASE_FONT, "B" if bold else "", size)
        self.set_text_color(*color)

    def fit(self, text: str, width: float) -> str:
        """Shortened to one line of ``width`` mm."""
        if self.get_string_width(text) + 2 * self.c_margin <= width:
            return text
        while text and self.get_string_width(text + "…") + 2 * self.c_margin > width:
            text = text[:-1]
        return text.rstrip() + "…"

    def space(self, height: float) -> None:
        """Start a new page unless ``height`` mm still fit on this one."""
        if self.will_page_break(height):
            self.add_page()

    def section(self, title: str, note: str = "", keep: float = 30) -> None:
        self.ln(5)
        self.space(keep)
        self.start_section(title)
        self.style(13, BRAND_DARK, bold=True)
        self.cell(0, 7, title, new_x="LMARGIN", new_y="NEXT")
        if note:
            self.style(8.5, SOFT)
            self.multi_cell(0, 4.5, note, new_x="LMARGIN", new_y="NEXT", align="L")
        self.ln(1.5)

    def message(self, text: str, color=SOFT) -> None:
        self.style(9.5, color)
        self.multi_cell(0, 5.5, text, new_x="LMARGIN", new_y="NEXT", align="L")

    def table(self, columns: Sequence[Column], rows: Sequence[Sequence[str]], bold_last: bool = False) -> None:
        line = 4.6

        def head() -> None:
            self.set_fill_color(*BRAND)
            self.style(8, WHITE, bold=True)
            for c in columns:
                self.cell(c.width, 7, c.title, align=c.align, fill=True)
            self.ln(7)

        head()
        for i, row in enumerate(rows):
            last = bold_last and i == len(rows) - 1
            self.style(8.5, INK, bold=last)
            cells = [
                [text]
                if self.get_string_width(text) + 2 * self.c_margin <= c.width
                else self.multi_cell(c.width, line, text, dry_run=True, output=MethodReturnValue.LINES, align="L")
                for c, text in zip(columns, row, strict=True)
            ]
            height = line * max(map(len, cells)) + 2.4
            if self.will_page_break(height):  # a row never splits; the headings repeat
                self.add_page()
                head()
                self.style(8.5, INK, bold=last)
            top = self.get_y()
            if last or i % 2:
                self.set_fill_color(*TINT)
                self.rect(MARGIN, top, 182, height, style="F")
            x = MARGIN
            for c, lines in zip(columns, cells, strict=True):
                for n, text in enumerate(lines):
                    self.set_xy(x, top + 1.2 + n * line)
                    self.cell(c.width, line, text, align=c.align)
                x += c.width
            self.set_draw_color(*LINE)
            self.line(MARGIN, top + height, MARGIN + 182, top + height)
            self.set_xy(MARGIN, top + height)

    def bar(self, x: float, y: float, width: float, height: float, share: float, color=BRAND) -> None:
        self.set_fill_color(*LINE)
        self.rect(x, y, width, height, style="F")
        if share > 0:
            self.set_fill_color(*color)
            self.rect(x, y, width * min(share, 1), height, style="F")

    def tiles(self, items: Sequence[tuple[str, str]]) -> None:
        gap, per_row, height = 4, 3, 19
        width = (182 - gap * (per_row - 1)) / per_row
        for start in range(0, len(items), per_row):
            self.space(height)
            y = self.get_y()
            for i, (label, value) in enumerate(items[start : start + per_row]):
                x = MARGIN + i * (width + gap)
                self.set_fill_color(*TINT)
                self.rect(x, y, width, height, style="F", round_corners=True, corner_radius=2.5)
                self.set_xy(x + 2, y + 3)
                self.style(8, SOFT)
                self.cell(width - 4, 4.5, label)
                self.set_xy(x + 2, y + 8.5)
                self.style(13, INK, bold=True)
                self.cell(width - 4, 7, self.fit(value, width - 4))
            self.set_xy(MARGIN, y + height + gap)


# --- The document ---------------------------------------------------------------------------------


def _payers(e: ReportExpense, currency: str) -> str:
    if len(e.payers) == 1:
        return printable(e.payers[0].user.full_name)
    names = [f"{printable(p.user.full_name)} {format_minor(p.amount_minor, currency)}" for p in e.payers[:3]]
    more = len(e.payers) - 3
    return "; ".join(names) + (f"; +{more} more" if more > 0 else "")


def _point_label(p: TrendPoint, granularity: str, long: bool = False) -> str:
    if granularity == "month":
        return f"{p.start:%b} {p.start.year}"
    if granularity == "week" and long:
        return f"{short_date(p.start)} – {short_date(p.end)}"
    return short_date(p.start) if long else f"{p.start.day} {p.start:%b}"


def _trend_chart(pdf: ReportPDF, points: list[TrendPoint], granularity: str, currency: str) -> None:
    left, height, width = MARGIN, 38, 182
    pdf.space(height + 14)
    top = pdf.get_y() + 5
    highest = max(p.total_minor for p in points) or 1
    slot = width / len(points)
    thick = min(slot * 0.7, 9)
    pdf.set_fill_color(*BRAND)
    peak = max(range(len(points)), key=lambda i: points[i].total_minor)
    for i, p in enumerate(points):
        tall = height * p.total_minor / highest
        x = left + slot * i + (slot - thick) / 2
        if tall:
            pdf.rect(x, top + height - tall, thick, tall, style="F")
        if i == peak:
            text = format_minor(p.total_minor, currency)
            pdf.style(7.5, INK, bold=True)
            w = pdf.get_string_width(text) + 4
            pdf.set_xy(min(max(x + thick / 2 - w / 2, left), left + width - w), top - 5)
            pdf.cell(w, 4.5, text, align="C")
    pdf.set_draw_color(*SOFT)
    pdf.line(left, top + height, left + width, top + height)
    pdf.style(7, SOFT)
    step = -(-len(points) // 8)
    for i in range(0, len(points), step):
        label = _point_label(points[i], granularity)
        w = 22
        x = left + slot * i + slot / 2 - w / 2
        pdf.set_xy(min(max(x, left), left + width - w), top + height + 1)
        pdf.cell(w, 4, label, align="C")
    pdf.set_xy(MARGIN, top + height + 8)


def render_pdf(report: Report, settlements: list[MemberSettlement], settlement_count: int) -> tuple[str, bytes]:
    """(file name, content)"""
    r, trip, cur = report, report.trip, report.trip.currency
    s, b, trend = r.summary, r.budget, r.trend()
    listed = r.expenses("oldest", 0, MAX_TRANSACTIONS)
    largest = r.expenses("amount_desc", 0, LARGEST)

    def money(minor: int | None) -> str:
        return "–" if minor is None else format_minor(minor, cur)

    def signed(minor: int) -> str:
        return ("+" if minor > 0 else "") + money(minor)

    def percent(bp: int) -> str:
        return f"{bp // 100}.{bp % 100:02d}%"

    name = printable(trip.name) or "Trip"
    used = "".join(
        [name, printable(trip.destination), *(printable(m.user.full_name) for m in r.members)]
        + [printable(e.title) + "".join(printable(p.user.full_name) for p in e.payers) for e in (*listed, *largest)]
        + [printable(x.payer.full_name + x.receiver.full_name) for x in settlements]
    )
    pdf = ReportPDF(f"{name} – Expense report", used)
    pdf.add_page()

    # Header
    pdf.set_fill_color(*BRAND_DARK)
    pdf.rect(0, 0, pdf.w, 34, style="F")
    pdf.set_fill_color(*WHITE)
    pdf.rect(MARGIN, 8, 18, 18, style="F", round_corners=True, corner_radius=4)
    pdf.image(ASSETS / "tripzy-mark.png", x=MARGIN + 2, y=10, w=14, alt_text="Tripzy")
    pdf.set_xy(MARGIN + 22, 9)
    pdf.style(18, WHITE, bold=True)
    pdf.cell(60, 8, "Tripzy")
    pdf.set_xy(MARGIN + 22, 18)
    pdf.style(10, LINE)
    pdf.cell(60, 6, "Expense report")
    generated = r.generated_at.astimezone(r.query.zone)
    pdf.set_xy(110, 12)
    pdf.style(9, LINE)
    pdf.cell(86, 5, f"Generated {short_date(generated)}, {generated:%H:%M}", align="R")
    pdf.set_xy(110, 18)
    pdf.cell(86, 5, pdf.fit(r.query.timezone, 86), align="R")

    pdf.set_xy(MARGIN, 40)
    pdf.style(18, INK, bold=True)
    pdf.multi_cell(0, 8, name, new_x="LMARGIN", new_y="NEXT", align="L")
    pdf.style(10, SOFT)
    where = f"{printable(trip.destination)}  ·  {short_date(trip.start_date)} – {short_date(trip.end_date)}"
    pdf.multi_cell(0, 5.5, where, new_x="LMARGIN", new_y="NEXT", align="L")
    pdf.style(10, INK, bold=True)
    pdf.multi_cell(0, 6, f"Period: {_period_text(r)}", new_x="LMARGIN", new_y="NEXT", align="L")
    if filters := _filter_text(r):
        pdf.style(9, SOFT)
        pdf.multi_cell(0, 5, f"Filters: {printable(filters)}", new_x="LMARGIN", new_y="NEXT", align="L")
    pdf.ln(3)

    if not r.check.ok:
        pdf.message(
            "Some saved data doesn't add up, so these numbers may be wrong. Open the balance check on the trip's Settlements tab.", RED
        )
        pdf.ln(2)

    pdf.tiles(
        [
            ("Total expenses", money(s.total_expenses_minor)),
            ("Number of expenses", f"{s.expense_count:,}"),
            ("Average expense", money(s.average_expense_minor)),
            ("Trip budget", money(b.budget_minor) if b.budget_minor is not None else "Not set"),
            ("Actual spending (whole trip)", money(b.actual_minor)),
            ("Budget remaining", money(b.remaining_minor) if b.budget_minor is not None else "–"),
            ("Paid by members", money(s.total_paid_minor)),
            ("Allocated to members", money(s.total_allocated_minor)),
            ("Largest expense", money(s.largest_expense_minor)),
        ]
    )

    # Budget
    pdf.section("Budget", "The budget covers the whole trip, so this compares it with all of the trip's spending.")
    if b.status == "not_set":
        pdf.message("No budget has been set for this trip.")
    elif b.status == "zero":
        pdf.message(f"The trip's budget is zero. Spent so far: {money(b.actual_minor)}.", RED if b.actual_minor else SOFT)
    else:
        color = {"over": RED, "exact": AMBER}.get(b.status, GREEN)
        text = {
            "over": f"Over budget by {money(b.over_minor)}",
            "exact": "The budget is fully used",
            "under": f"{money(b.remaining_minor)} left",
        }[b.status]
        pdf.style(10, color, bold=True)
        pdf.cell(0, 6, f"{text}  ·  {percent(b.utilization_bp)} of {money(b.budget_minor)} used", new_x="LMARGIN", new_y="NEXT")
        pdf.bar(MARGIN, pdf.get_y() + 1, 182, 4, b.utilization_bp / 10_000, color)
        pdf.ln(7)

    if not s.expense_count:
        pdf.section("Expenses")
        pdf.message("There are no expenses in this period." if r.filtered else "No expenses have been added to this trip yet.")
    else:
        # Categories
        pdf.section("Spending by category")
        widths = [Column("Category", 58), Column("Total", 36, "R"), Column("Expenses", 22, "R"), Column("Share", 20, "R"), Column("", 46)]
        _category_table(pdf, r, widths, money, percent)

    # Members
    pdf.section(
        "Members",
        "Paid: money handed over. Share: the part of the expenses that is theirs. Net: paid minus share. "
        "Balance: what's still to settle on the whole trip, after confirmed payments.",
    )
    rows = [
        [
            printable(m.user.full_name) + ("" if m.is_active_member else " (left)"),
            money(m.paid_minor), money(m.share_minor), signed(m.net_minor), f"{m.paid_count} / {m.participated_count}",
            "Settled" if m.status == "settled" else f"{BALANCE_STATUS[m.status]} {money(abs(m.outstanding_minor))}",
        ]
        for m in r.members
    ]
    rows.append(["Total", money(s.total_paid_minor), money(s.total_allocated_minor), signed(sum(m.net_minor for m in r.members)), "", ""])
    pdf.table(
        [
            Column("Member", 44), Column("Paid", 31, "R"), Column("Share", 31, "R"), Column("Net", 31, "R"),
            Column("Paid/joined", 20, "R"), Column("Balance now", 25, "R"),
        ],
        rows, bold_last=True,
    )

    if s.expense_count:
        # Trend
        each = {"day": "day", "week": "week (Monday to Sunday)", "month": "month"}[trend.granularity]
        pdf.section("Spending over time", f"By date of the expense, per {each}.", keep=75)
        if len(trend.points) <= CHART_BARS:
            _trend_chart(pdf, trend.points, trend.granularity, cur)
        busiest = sorted((p for p in trend.points if p.total_minor), key=lambda p: (-p.total_minor, p.start))[:5]
        pdf.style(9, SOFT)
        pdf.cell(0, 5, f"Average per {trend.granularity}: {money(trend.average_per_period_minor)}", new_x="LMARGIN", new_y="NEXT")
        pdf.ln(1)
        pdf.table(
            [Column(f"Highest-spending {trend.granularity}s", 82), Column("Expenses", 25, "R"), Column("Total", 40, "R"), Column("Average", 35, "R")],
            [
                [_point_label(p, trend.granularity, long=True), str(p.expense_count), money(p.total_minor), money(p.average_expense_minor)]
                for p in busiest
            ],
        )

        pdf.section("Largest expenses")
        pdf.table(_EXPENSE_COLUMNS, [_expense_row(e, cur) for e in largest])

    if settlements:
        note = "Confirmed payments between members, whole trip."
        if settlement_count > len(settlements):
            note += f" The latest {len(settlements)} of {settlement_count}."
        pdf.section("Settlements", note)
        pdf.table(
            [Column("Confirmed", 28), Column("From", 48), Column("To", 48), Column("Method", 26), Column("Amount", 32, "R")],
            [
                [
                    short_date(x.confirmed_at.astimezone(r.query.zone)), printable(x.payer.full_name), printable(x.receiver.full_name),
                    METHODS[x.payment_method], money(x.amount_minor),
                ]
                for x in settlements
            ],
        )

    if listed:
        note = "Every expense in this report, oldest first."
        if s.expense_count > len(listed):
            note = f"The first {len(listed):,} of {s.expense_count:,} expenses. The CSV export has all of them."
        pdf.section("All expenses", note)
        pdf.table(_EXPENSE_COLUMNS, [_expense_row(e, cur) for e in listed])

    out = io.BytesIO()
    pdf.output(out)
    return file_name(report, "Trip_Report", "pdf"), out.getvalue()


_EXPENSE_COLUMNS = [
    Column("Date", 24), Column("Expense", 54), Column("Category", 30), Column("Paid by", 34), Column("People", 13, "R"),
    Column("Amount", 27, "R"),
]


def _expense_row(e: ReportExpense, currency: str) -> list[str]:
    return [
        short_date(e.expense_date), printable(e.title) or "–", e.category.name, _payers(e, currency), str(len(e.participants)),
        format_minor(e.amount_minor, currency),
    ]


def _category_table(pdf: ReportPDF, r: Report, columns: list[Column], money, percent) -> None:
    for c in r.categories:  # at most 12: one by one, to draw a bar beside each
        first = c is r.categories[0]
        if first or pdf.will_page_break(9):
            if not first:
                pdf.add_page()
            pdf.set_fill_color(*BRAND)
            pdf.style(8, WHITE, bold=True)
            for col in columns:
                pdf.cell(col.width, 7, col.title, align=col.align, fill=True)
            pdf.ln(7)
        y = pdf.get_y()
        pdf.style(8.5)
        values = [c.category.name, money(c.total_minor), str(c.expense_count), percent(c.percent_bp)]
        for col, text in zip(columns, values, strict=False):
            pdf.cell(col.width, 7.5, text, align=col.align)
        pdf.bar(MARGIN + 182 - 42, y + 2.25, 42, 3, c.total_minor / r.categories[0].total_minor)
        pdf.set_draw_color(*LINE)
        pdf.line(MARGIN, y + 7.5, MARGIN + 182, y + 7.5)
        pdf.set_xy(MARGIN, y + 7.5)


def _period_text(r: Report) -> str:
    p = r.period
    if p.date_from is None and p.date_to is None:
        return PERIODS[p.preset]
    if p.date_from and p.date_to:
        dates = short_date(p.date_from) if p.date_from == p.date_to else f"{short_date(p.date_from)} – {short_date(p.date_to)}"
    else:
        dates = f"from {short_date(p.date_from)}" if p.date_from else f"until {short_date(p.date_to)}"
    return dates if p.preset == "custom" else f"{PERIODS[p.preset]} ({dates})"


def _filter_text(r: Report) -> str:
    q, cur = r.query, r.trip.currency
    people = {m.user.id: m.user.full_name for m in r.members}
    parts = []
    if q.categories:
        parts.append("category " + ", ".join(r.category_index[c].name for c in q.categories if c in r.category_index))
    if q.paid_by:
        parts.append(f"paid by {people.get(q.paid_by, 'someone else')}")
    if q.participant:
        parts.append(f"shared by {people.get(q.participant, 'someone else')}")
    if q.min_amount_minor is not None:
        parts.append(f"at least {format_minor(q.min_amount_minor, cur)}")
    if q.max_amount_minor is not None:
        parts.append(f"at most {format_minor(q.max_amount_minor, cur)}")
    return "; ".join(parts)
