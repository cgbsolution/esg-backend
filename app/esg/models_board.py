"""Board paper (WS5): reworded headlines and exported board packs. Created by migration 0103.

Nothing here feeds the calculation engine. A headline is kept with the facts it was written from
(and their hash), so a reworded text is shown only while those facts still hold; a board pack is
kept with the hash of its file and the runs its figures came from.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.models._base import IdMixin, TenantScoped

from .models import _ts

BASES = ("TURNOVER", "PRODUCTION")


class EsgBoardNarrative(TenantScoped, Base, IdMixin):
    """One request to reword the headline. ``shown`` says which text the board saw: the AI's, when
    every number in it is one of the facts', otherwise the template."""

    __tablename__ = "EsgBoardNarrative"
    __table_args__ = (Index("ix_esg_board_narrative_key", "partition", "fy", "compareFy", "basis", "createdAt"),)
    partition: Mapped[str] = mapped_column(String, nullable=False)
    fy: Mapped[str] = mapped_column(String, nullable=False)
    compareFy: Mapped[str] = mapped_column(String, nullable=False)
    basis: Mapped[str] = mapped_column(String, nullable=False)
    runId: Mapped[str | None] = mapped_column(String)
    runHash: Mapped[str | None] = mapped_column(String)
    facts: Mapped[dict] = mapped_column(JSON, nullable=False)
    factsHash: Mapped[str] = mapped_column(String, nullable=False)
    template: Mapped[str] = mapped_column(Text, nullable=False)
    polished: Mapped[str | None] = mapped_column(Text)  # what the AI returned, kept even when rejected
    shown: Mapped[str] = mapped_column(String, nullable=False)  # TEMPLATE | POLISHED
    rejected: Mapped[str | None] = mapped_column(Text)  # why the AI's text was not shown
    unknownNumbers: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    provider: Mapped[str | None] = mapped_column(String)
    aiCallId: Mapped[str | None] = mapped_column(String)
    createdById: Mapped[str | None] = mapped_column(String)
    createdAt: Mapped[datetime] = _ts()


class EsgBoardPack(TenantScoped, Base, IdMixin):
    """One exported board pack: which year, which runs, which scenarios, and the file's SHA-256."""

    __tablename__ = "EsgBoardPack"
    __table_args__ = (Index("ix_esg_board_pack_fy", "partition", "fy", "createdAt"),)
    partition: Mapped[str] = mapped_column(String, nullable=False)
    fy: Mapped[str] = mapped_column(String, nullable=False)
    compareFy: Mapped[str] = mapped_column(String, nullable=False)
    basis: Mapped[str] = mapped_column(String, nullable=False)
    runs: Mapped[list] = mapped_column(JSON, nullable=False, default=list)  # [{fy, runId, runHash, kind}]
    scenarioIds: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    narrativeId: Mapped[str | None] = mapped_column(String)
    narrativeShown: Mapped[str] = mapped_column(String, nullable=False)
    sha256: Mapped[str] = mapped_column(String, nullable=False)
    bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    pages: Mapped[int] = mapped_column(Integer, nullable=False)
    createdById: Mapped[str | None] = mapped_column(String)
    createdAt: Mapped[datetime] = _ts()
    note: Mapped[str | None] = mapped_column(Text)


BOARD_TABLES = [EsgBoardNarrative, EsgBoardPack]
