"""Ephemeral visit state, local by default or shared by API workers via Redis."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import UTC, datetime
from hashlib import sha256
from time import monotonic
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from app.core.encryption import RecordIntegrityError
from app.core.security import Security
from app.providers.extraction import Extractor
from app.providers.history import Reader
from app.schemas import Feedback, Response, SessionCreated, Turn
from app.services.conversation import Intake, advance, needs_extraction, opening
from app.services.conversation.prompts import current
from app.services.interview.engine import respond, start_interview
from app.services.interview.questions import render
from app.services.languages import PACKS, canonical, detect, localize, warning_for
from app.services.queue import ReportQueue
from app.services.reception import lookup
from app.services.reports import Report, build_report


class SessionError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


class Visit(BaseModel):
    model_config = ConfigDict(
        arbitrary_types_allowed=True, ser_json_bytes="hex", val_json_bytes="hex"
    )

    expires: float = Field(default=0, exclude=True)
    version: int = 0
    language: str = "en"
    hosted_consent: bool = False
    id: UUID = Field(default_factory=uuid4)
    consent_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    intake: Intake = Field(default_factory=Intake)
    lock: asyncio.Lock = Field(default_factory=asyncio.Lock, exclude=True)
    last: Response | None = None
    replies: dict[UUID, tuple[bytes, Response]] = Field(default_factory=dict)
    write_lock: AbstractAsyncContextManager[object] = Field(
        default_factory=asyncio.Lock, exclude=True
    )


def _digest(value: str) -> bytes:
    return sha256(value.encode()).digest()


class Sessions:
    def __init__(
        self,
        extractor: Extractor,
        ttl: int,
        capacity: int,
        security: Security,
        reports: ReportQueue,
        *,
        hosted: bool = False,
        reader: Reader | None = None,
    ) -> None:
        self.extractor = extractor
        self.hosted = hosted
        self.reader = reader
        self.reports = reports
        self.security = security
        self.shared = security.shared
        self.ttl = ttl
        self.capacity = capacity
        self._visits: dict[bytes, Visit] = {}

    def cleanup(self) -> None:
        now = monotonic()
        for key in [k for k, visit in self._visits.items() if visit.expires <= now]:
            del self._visits[key]

    async def start(
        self,
        consent: bool,
        language: str = "en",
        hosted_consent: bool = False,
        interview: bool = True,
    ) -> SessionCreated:
        if not consent:
            raise SessionError(422, "Your consent is required to begin screening.")
        self.cleanup()
        if len(self._visits) >= self.capacity:
            raise SessionError(503, "No screening slots available. Please ask staff for help.")
        visit = Visit(
            language=language,
            hosted_consent=self.hosted and hosted_consent,
            expires=monotonic() + self.ttl,
        )
        if interview:
            visit.intake = start_interview()
            visit.last = render(visit.intake, language)
        token = await self.security.patient_token(visit.id)
        try:
            if self.shared:
                await self.shared.create(visit.id, visit.model_dump_json())
            else:
                self._visits[_digest(token)] = visit
            await self.reports.accept(
                visit.id, visit.consent_at, hosted=visit.hosted_consent, interview=interview
            )
        except BaseException:
            await self.forget(visit.id)
            await self.security.revoke(token)
            raise
        return SessionCreated(
            token=token,
            session_ttl_seconds=self.ttl,
            prompt=visit.last
            or Response(
                language=language, **localize(opening(), visit.intake, language).model_dump()
            ),
        )

    async def _snapshot(self, token: str) -> Visit:
        actor = await self.security.verify(token, "patient")
        if self.shared:
            try:
                snapshot = Visit.model_validate_json(await self.shared.load(actor.id))
            except ValidationError:
                raise RecordIntegrityError("Invalid visit data.") from None
            snapshot.write_lock = self.shared.lease(actor.id, "write")
            return snapshot
        visit = self._visits.get(_digest(token))
        if visit is None or visit.expires <= monotonic():
            self._visits.pop(_digest(token), None)
            raise SessionError(401, "Session ended. Please start again.")
        return visit

    async def _check_consent(self, visit: Visit, turn: Turn | None = None) -> None:
        # Withdrawal or a final report can commit just before an API worker
        # dies. Never continue that stale snapshot except to finish a retry.
        if self.shared:
            committed = await self.reports.visit_status(visit.id)
            if committed and not (visit.last and visit.last.complete):
                if turn and committed == self.shared.final_key(visit.id, turn.turn_id, turn.text):
                    return
                raise SessionError(409, "Screening has ended.")

    async def get(self, token: str) -> Visit:
        visit = await self._snapshot(token)
        await self._check_consent(visit)
        return visit

    async def forget(self, visit_id: UUID) -> None:
        if self.shared:
            await self.shared.forget(visit_id)
            return
        # An administrator can erase a submitted record while its kiosk is still open.
        for key, visit in list(self._visits.items()):
            if visit.id == visit_id:
                del self._visits[key]

    async def end(self, token: str, *, withdraw: bool = False) -> None:
        # Keep withdrawal available even if a previous confirmation lost its reply.
        visit = await self._snapshot(token)
        async with visit.write_lock:
            await self._snapshot(token)
            await self.reports.end(visit.id, withdraw=withdraw)
            await self.forget(visit.id)
            await self.security.revoke(token)

    async def feedback(self, token: str, feedback: Feedback) -> None:
        visit = await self.get(token)
        async with visit.write_lock:
            await self.get(token)
            await self.reports.feedback(visit.id, feedback)

    @asynccontextmanager
    async def _locked(self, token: str) -> AsyncIterator[tuple[Visit, str]]:
        # The session may have changed while this request waited for a lock.
        if self.shared:
            actor = await self.security.verify(token, "patient")
            async with self.shared.lease(actor.id, "turn") as owner:
                yield await self._snapshot(token), owner
        else:
            visit = await self.get(token)
            async with visit.lock:
                yield await self.get(token), ""

    async def _save(self, token: str, visit: Visit, owner: str) -> None:
        visit.version += 1
        if self.shared:
            await self.shared.check(
                token, visit.id, visit.version - 1, owner, visit.model_dump_json()
            )
        else:
            visit.expires = monotonic() + self.ttl

    async def language(self, token: str, language: str) -> Response:
        async with self._locked(token) as (visit, owner):
            await self._check_consent(visit)
            if visit.last and visit.last.complete:
                raise SessionError(409, "Screening has ended.")
            visit.language = language
            visit.last = self.prompt(visit.intake, language)
            await self._save(token, visit, owner)
            return visit.last

    @staticmethod
    def prompt(state: Intake, language: str) -> Response:
        if state.interview:
            return render(state, language)
        prompt = localize(current(state), state, language)
        return Response(language=language, **prompt.model_dump())

    async def turn(self, token: str, turn: Turn) -> Response:
        async with self._locked(token) as (visit, owner):
            previous = visit.replies.get(turn.turn_id)
            if previous:
                await self._check_consent(visit, turn)
                if previous[0] != _digest(turn.text):
                    raise SessionError(409, "A turn ID cannot be reused for different input.")
                return previous[1]
            if visit.last and visit.last.complete:
                raise SessionError(409, "Screening has ended.")
            intake = visit.intake.model_copy(deep=True)
            language = detect(turn.text, visit.language)
            warning = warning_for(turn.text, language, intake)
            # An urgent save checks consent in its own bounded transaction.
            if not warning:
                await self._check_consent(visit, turn)
            text = canonical(turn.text, language, intake)
            if warning:
                reply = Response(
                    language=language, text=warning, field="complete", complete=True, urgent=True
                )
            elif len(visit.replies) >= 100:
                reply = Response(
                    language=language,
                    text=PACKS[language].questions["help"]
                    if language in PACKS
                    else "Please ask a staff member to help finish this screening.",
                    field="complete",
                    complete=True,
                )
            elif answer := lookup(turn.text, text, language, intake):
                # Reception is a detour. Redisplay the same outstanding question and choices.
                reply = self.prompt(intake, language)
                reply.text = f"{answer}\n\n{reply.text}"
            elif intake.interview:
                reader = self.reader if not self.hosted or visit.hosted_consent else None
                reply = await respond(intake, turn.text, language, reader)
                if self.shared:
                    await self._check_consent(visit, turn)
                else:
                    await self.get(token)
            else:
                suggestions = []
                if (
                    (not self.hosted or visit.hosted_consent)
                    and language == "en"
                    and needs_extraction(intake, text)
                ):
                    suggestions = await self.extractor.suggest(turn.text)
                    await self.get(token)
                prompt = localize(advance(intake, text, suggestions), intake, language)
                reply = Response(language=language, **prompt.model_dump())
            # An interrupted or abandoned form must never look like a confirmed visit.
            try:
                if warning or intake.field == "complete":
                    report = build_report(intake, urgent_reason=turn.text if warning else None)
                    await self._record(token, visit, owner, turn, report)
                visit.language = language
                visit.intake = intake
                visit.last = reply
                visit.replies[turn.turn_id] = (_digest(turn.text), reply)
                await self._save(token, visit, owner)
            except RedisError:
                if not warning:
                    raise
                logging.getLogger(__name__).error("Urgent visit storage unavailable")
            return reply

    async def _record(
        self, token: str, visit: Visit, owner: str, turn: Turn, report: Report
    ) -> None:
        try:
            async with asyncio.timeout(2 if report.urgent else 10), visit.write_lock:
                if self.shared:
                    await self.shared.check(token, visit.id, visit.version, owner)
                    marker = self.shared.final_key(visit.id, turn.turn_id, turn.text)
                    await self.reports.add(visit.id, report, turn_key=marker)
                else:
                    await self.get(token)
                    await self.reports.add(visit.id, report)
        except (SQLAlchemyError, TimeoutError):
            if not report.urgent:
                raise SessionError(503, "Could not save. Please retry.") from None
            # Emergency guidance must still reach the patient during an outage.
            logging.getLogger(__name__).error("Urgent record storage unavailable")
