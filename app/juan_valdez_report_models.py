"""Persistent sources and team notes for the December Juan Valdez report."""
from datetime import datetime
from typing import Optional

from sqlalchemy import Column, DateTime, Integer, JSON, MetaData, String, Table
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base
from app.models import utcnow


class ReportSource(Base):
    __tablename__ = "juan_valdez_report_sources"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    dataset: Mapped[str] = mapped_column(String(64), index=True)
    args: Mapped[dict] = mapped_column(JSON, nullable=False)
    rows: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    updated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    failed: Mapped[bool] = mapped_column(default=False)


class ReportEntry(Base):
    __tablename__ = "juan_valdez_report_entries"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(16), index=True)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    created_by: Mapped[Optional[str]] = mapped_column(String(128))


class ReportWeeklyAnalysis(Base):
    __tablename__ = "juan_valdez_report_weekly_analysis"

    week_start: Mapped[str] = mapped_column(String(10), primary_key=True)
    fingerprint: Mapped[Optional[str]] = mapped_column(String(64))
    readings: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    data_through: Mapped[Optional[str]] = mapped_column(String(10))
    model: Mapped[Optional[str]] = mapped_column(String(80))
    generated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    failed: Mapped[bool] = mapped_column(default=False)


# Core metadata lets this report reuse existing links even in deployments whose
# legacy ORM does not yet declare JuanValdezShare.
share_metadata = MetaData()
report_shares = Table(
    "juan_valdez_share", share_metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("share_token", String(128), unique=True, nullable=False),
    Column("shared_at", DateTime(timezone=True), nullable=False),
    Column("revoked_at", DateTime(timezone=True)),
    Column("created_by_oid", String(128)),
    Column("created_by_email", String(320)),
)
