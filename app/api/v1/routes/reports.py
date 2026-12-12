"""Phase 9: reports and exports. Read-only; every active member may use them."""

import uuid
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response

from app.api.deps import CurrentUser, DbSession, user_rate_limit
from app.schemas.expense import HARD_AMOUNT_LIMIT
from app.schemas.report import (
    BudgetResponse,
    CategoriesResponse,
    CsvReportValue,
    GranularityChoice,
    MemberReport,
    MembersResponse,
    PeriodValue,
    ReportOverview,
    ReportSortValue,
    SummaryResponse,
    TopExpensesResponse,
    TrendsResponse,
)
from app.services import report_csv, report_pdf
from app.services.report_service import ReportQuery, ReportService

router = APIRouter(
    prefix="/trips/{trip_id}/reports",
    tags=["Reports"],
    dependencies=[Depends(user_rate_limit("reports", limit=120))],
    responses={
        401: {"description": "Not authenticated"},
        404: {"description": "Trip not found, or you are not a member"},
        422: {"description": "Invalid filters"},
        429: {"description": "Too many requests"},
    },
)

AmountQ = Annotated[int | None, Query(ge=0, le=HARD_AMOUNT_LIMIT, description="Integer minor units")]


def _query(
    period: Annotated[PeriodValue | None, Query(description="`custom` uses `date_from` and `date_to`")] = None,
    date_from: date | None = None,
    date_to: Annotated[date | None, Query(description="Inclusive")] = None,
    timezone: Annotated[str, Query(max_length=64, description="IANA zone: decides what today is")] = "UTC",
    category: Annotated[list[str] | None, Query(max_length=12, description="Category id; repeat for several")] = None,
    paid_by: Annotated[uuid.UUID | None, Query(description="User id of a payer")] = None,
    participant: Annotated[uuid.UUID | None, Query(description="User id of a participant")] = None,
    min_amount_minor: AmountQ = None,
    max_amount_minor: AmountQ = None,
) -> ReportQuery:
    return ReportQuery(
        period=period, date_from=date_from, date_to=date_to, timezone=timezone, categories=tuple(dict.fromkeys(category or ())),
        paid_by=paid_by, participant=participant, min_amount_minor=min_amount_minor, max_amount_minor=max_amount_minor,
    )


Filters = Annotated[ReportQuery, Depends(_query)]
Granularity = Annotated[GranularityChoice, Query(description="Falls back to `auto` if it doesn't suit the dates")]
PageQ = Annotated[int, Query(ge=1, le=10_000)]
SizeQ = Annotated[int, Query(ge=1, le=100)]


@router.get("/overview", response_model=ReportOverview)
def overview(
    trip_id: uuid.UUID, filters: Filters, user: CurrentUser, db: DbSession, granularity: Granularity = "auto"
) -> ReportOverview:
    """Everything on the reports page, from one snapshot of the data."""
    return ReportService(db).overview(user, trip_id, filters, granularity)


@router.get("/summary", response_model=SummaryResponse)
def summary(trip_id: uuid.UUID, filters: Filters, user: CurrentUser, db: DbSession) -> SummaryResponse:
    return ReportService(db).summary(user, trip_id, filters)


@router.get("/categories", response_model=CategoriesResponse)
def categories(trip_id: uuid.UUID, filters: Filters, user: CurrentUser, db: DbSession) -> CategoriesResponse:
    """Categories without expenses are left out."""
    return ReportService(db).categories(user, trip_id, filters)


@router.get("/members", response_model=MembersResponse)
def members(trip_id: uuid.UUID, filters: Filters, user: CurrentUser, db: DbSession) -> MembersResponse:
    return ReportService(db).members(user, trip_id, filters)


@router.get("/members/{user_id}", response_model=MemberReport)
def member(
    trip_id: uuid.UUID, user_id: uuid.UUID, filters: Filters, user: CurrentUser, db: DbSession, page: PageQ = 1, page_size: SizeQ = 10
) -> MemberReport:
    """One person's report. `user_id` is their user id; 404 if they aren't part of this trip."""
    return ReportService(db).member(user, trip_id, user_id, filters, page=page, page_size=page_size)


@router.get("/trends", response_model=TrendsResponse)
def trends(
    trip_id: uuid.UUID, filters: Filters, user: CurrentUser, db: DbSession, granularity: Granularity = "auto"
) -> TrendsResponse:
    """By the date of the expense, not the date it was added."""
    return ReportService(db).trends(user, trip_id, filters, granularity)


@router.get("/budget", response_model=BudgetResponse)
def budget(trip_id: uuid.UUID, filters: Filters, user: CurrentUser, db: DbSession) -> BudgetResponse:
    """Always the whole trip against its budget; the filters only set `selected_minor`."""
    return ReportService(db).budget(user, trip_id, filters)


@router.get("/top-expenses", response_model=TopExpensesResponse)
def top_expenses(
    trip_id: uuid.UUID, filters: Filters, user: CurrentUser, db: DbSession, sort: ReportSortValue = "amount_desc",
    page: PageQ = 1, page_size: SizeQ = 10,
) -> TopExpensesResponse:
    return ReportService(db).top_expenses(user, trip_id, filters, sort=sort, page=page, page_size=page_size)


_export_limit = Depends(user_rate_limit("report-export", limit=20))


def _download(name: str, content: bytes, media_type: str) -> Response:
    # The name is plain ASCII letters, digits, "_", "-" and "." (see report_csv.file_name).
    return Response(content, media_type=media_type, headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.get("/export/csv", dependencies=[_export_limit], response_class=Response, responses={200: {"content": {"text/csv": {}}}})
def export_csv(
    trip_id: uuid.UUID, filters: Filters, user: CurrentUser, db: DbSession,
    report: Annotated[CsvReportValue, Query(description="Which table to export")] = "expenses",
) -> Response:
    name, content = report_csv.render_csv(ReportService(db).open(user, trip_id, filters), report)
    return _download(name, content, "text/csv; charset=utf-8")


@router.get("/export/pdf", dependencies=[_export_limit], response_class=Response, responses={200: {"content": {"application/pdf": {}}}})
def export_pdf(trip_id: uuid.UUID, filters: Filters, user: CurrentUser, db: DbSession) -> Response:
    service = ReportService(db)
    report = service.open(user, trip_id, filters)
    payments, payment_count = service.settlements(user, trip_id, None, report_pdf.MAX_SETTLEMENTS)
    name, content = report_pdf.render_pdf(report, payments, payment_count)
    return _download(name, content, "application/pdf")
