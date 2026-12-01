"""Access layer — FastAPI app, auth, routes.

Single module. Routes: /health, /documents (upload + status),
/review (list + resolve), /admin/tenants. Auth: local JWT in dev;
Cognito adapter interface for prod (not implemented here — the book
places it in Phase 5).
"""
from __future__ import annotations

import json
import logging
import os
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import Depends, FastAPI, File, Header, HTTPException, UploadFile
from pydantic import BaseModel

from ..config import get_settings
from ..data.db import session_scope
from ..data.models import Correction, ReviewTask, Tenant
from ..data.repositories import (
    CorrectionRepo,
    DocumentRepo,
    ReviewTaskRepo,
    TenantRepo,
)
from ..data.tenancy import (
    reset_current_tenant,
    set_current_tenant,
)
from ..errors import AuthError, TenancyError

logger = logging.getLogger(__name__)


# SFN task tokens are long opaque base64 strings. The dev uuid fallback is
# a 32-char hex. Treat anything of length >= 64 as an SFN token. (The
# earlier ``arn:`` branch was dead — SFN task tokens never carry an ARN
# prefix; they are already covered by the length rule.)
def is_sfn_token(tok: str | None) -> bool:
    return bool(tok and len(tok) >= 64)


def _send_task_success(token: str, output: dict[str, Any]) -> None:
    """Idempotent in prod via SFN's own de-dup on task tokens.

    Lazy import of boto3 so dev + test don't need it on sys.path.
    """
    try:
        import boto3
    except ImportError:
        logger.warning("boto3 unavailable; skipping SFN callback for token=%s", token[:16])
        return
    sfn = boto3.client("stepfunctions")
    sfn.send_task_success(taskToken=token, output=json.dumps(output))


def _send_task_failure(token: str, *, error: str, cause: str) -> None:
    """X11 — reviewer-reject path.

    When the reviewer explicitly rejects a task, SFN's EnqueueReview state
    needs to see a failure (not a success with status=rejected) so the
    ASL's downstream Catch can route to a terminal failed state. Lazy
    boto3 import so dev + test don't need it.
    """
    try:
        import boto3
    except ImportError:
        logger.warning("boto3 unavailable; skipping SFN failure for token=%s", token[:16])
        return
    sfn = boto3.client("stepfunctions")
    sfn.send_task_failure(taskToken=token, error=error, cause=cause)


# ---------- Auth (local JWT stub) ---------------------------------------


class Principal(BaseModel):
    tenant_id: str
    user_id: str
    role: str  # "senior" | "junior" | "platform-admin" | "legal-reviewer"


def _decode_token(token: str) -> Principal:
    """Dev-only — HS256 JWT. Prod swaps in Cognito JWKS validation.

    The token payload is ``{tenant_id, user_id, role}``.
    """
    try:
        from jose import jwt  # python-jose
    except ImportError as exc:  # pragma: no cover
        raise AuthError("python-jose is required for the local-jwt stub") from exc

    settings = get_settings()
    try:
        payload = jwt.decode(
            token,
            settings.jwt_secret,
            algorithms=["HS256"],
            audience=settings.jwt_audience,
            issuer=settings.jwt_issuer,
            options={"require": ["exp", "iat"]},
        )
    except Exception as exc:
        raise AuthError(f"invalid token: {exc}") from exc
    try:
        return Principal(
            tenant_id=payload["tenant_id"],
            user_id=payload["user_id"],
            role=payload.get("role", "junior"),
        )
    except KeyError as exc:
        raise AuthError(f"missing claim: {exc}") from exc


def issue_token(
    tenant_id: str,
    user_id: str,
    role: str = "junior",
    *,
    ttl_minutes: int | None = None,
) -> str:
    """Helper for tests + local-dev clients — not exposed as an endpoint."""
    from jose import jwt

    settings = get_settings()
    now = datetime.now(UTC)
    ttl = ttl_minutes if ttl_minutes is not None else settings.jwt_default_ttl_minutes
    return jwt.encode(
        {
            "tenant_id": tenant_id,
            "user_id": user_id,
            "role": role,
            "aud": settings.jwt_audience,
            "iss": settings.jwt_issuer,
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(minutes=ttl)).timestamp()),
            "jti": uuid.uuid4().hex,
        },
        settings.jwt_secret,
        algorithm="HS256",
    )


def _resolve_principal(authorization: str | None) -> Principal:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "missing bearer token")
    token = authorization.split(" ", 1)[1]
    try:
        return _decode_token(token)
    except AuthError as exc:
        raise HTTPException(401, str(exc))


async def require_principal(
    authorization: Annotated[str | None, Header()] = None,
):
    """FastAPI dependency — async generator so FastAPI runs the ``finally``
    block after the response. X8 — the ContextVar token is reset here;
    ``_reset_tenant_middleware`` in ``create_app`` remains as belt-and-
    suspenders for paths that bypass this dep."""
    principal = _resolve_principal(authorization)
    token = set_current_tenant(principal.tenant_id)
    try:
        yield principal
    finally:
        reset_current_tenant(token)


# ---------- App + routes -------------------------------------------------


def create_app() -> FastAPI:
    # In prod, hide /docs, /redoc and /openapi.json. Even behind JWT, the
    # full route map is a free gift to an attacker who has a tenant user's
    # token. Dev + staging keep them for operator ergonomics.
    #
    # DeployH-16 (2026-11-30): read PRAJ_ENV directly instead of calling
    # get_settings(). create_app() runs at module import (bottom of this
    # file: `app = create_app()`), and get_settings() -- @lru_cache first
    # call -- triggers THREE Secrets Manager GetSecretValue calls +
    # one STS GetCallerIdentity against VPC endpoints; cold-start init
    # then blew past the Lambda 10s hard init budget and API Gateway
    # returned 503 to /health. PRAJ_ENV is a CFN-wired Lambda env var
    # available at import with zero API calls.
    _prod = os.environ.get("PRAJ_ENV", "").lower() == "prod"
    app = FastAPI(
        title="Praj Document Intelligence",
        version="0.1.0",
        docs_url=None if _prod else "/docs",
        redoc_url=None if _prod else "/redoc",
        openapi_url=None if _prod else "/openapi.json",
    )

    @app.middleware("http")
    async def _reset_tenant_middleware(request, call_next):
        """P1-1 — clear the tenant ContextVar after every request so a
        reused worker thread cannot leak the previous caller's tenant."""
        try:
            return await call_next(request)
        finally:
            set_current_tenant(None)

    @app.get("/health")
    def health() -> dict[str, str]:
        """Liveness probe. Must NOT touch Secrets Manager, KMS, the DB,
        or any other dependency -- Lambda INIT already paid for the
        heavy boot; /health only answers 'the process is alive'. Keep
        at O(microseconds) so API Gateway's 30s cold-start wait never
        trips."""
        return {"status": "ok"}

    @app.get("/ready")
    def ready():
        """Readiness probe (DeployH-16). Exercises the two external
        dependencies the runtime needs:

          1. get_settings() -- hydrates the Secrets Manager + STS
             cache that /health deliberately avoids.
          2. SELECT 1 round-trip to the configured database.

        Returns 200 only when both succeed; 503 with a per-check
        breakdown otherwise. A separate engine is used so the shared
        pool is not disturbed by a cold probe."""
        from fastapi.responses import JSONResponse
        checks: dict[str, str] = {}
        settings_obj: Any = None
        try:
            settings_obj = get_settings()
            checks["settings"] = "ok"
        except Exception as exc:  # noqa: BLE001 — probe must catch anything
            return JSONResponse(
                status_code=503,
                content={"status": "degraded",
                         "settings": f"err: {type(exc).__name__}"},
            )

        try:
            from sqlalchemy import create_engine
            from sqlalchemy import text as sa_text
            eng = create_engine(settings_obj.db_url, pool_pre_ping=True)
            try:
                with eng.connect() as conn:
                    conn.execute(sa_text("SELECT 1"))
                checks["db"] = "ok"
            finally:
                eng.dispose()
        except Exception as exc:  # noqa: BLE001 — probe must catch anything
            return JSONResponse(
                status_code=503,
                content={"status": "degraded", **checks,
                         "db": f"err: {type(exc).__name__}"},
            )

        return JSONResponse(status_code=200,
                            content={"status": "ok", **checks})

    @app.post("/documents")
    def upload_document(
        principal: Annotated[Principal, Depends(require_principal)],
        kind: str,
        file: UploadFile = File(...),  # noqa: B008 — FastAPI dependency idiom; File() must be in the default
    ) -> dict[str, Any]:
        """Stream the upload bytes, kick off the pipeline, return doc id.

        Minimum viable: reads the body in-memory (dev). Prod streams to S3
        before extraction; the ``source_uri`` field already supports s3://.
        """
        from ..engines.extraction import StubExtractor
        from ..engines.parsing import PdfPlumberProvider
        from ..workflow import run_pipeline

        set_current_tenant(principal.tenant_id)
        data = file.file.read()
        mime = file.content_type or "application/pdf"
        with session_scope() as s:
            try:
                out = run_pipeline(
                    s,
                    tenant_id=principal.tenant_id,
                    kind=kind,
                    raw_bytes=data,
                    mime_type=mime,
                    source_uri=f"upload://{file.filename}",
                    primary_parser=PdfPlumberProvider(),
                    extractor=StubExtractor(pointers={}),
                )
            except TenancyError as exc:
                raise HTTPException(403, str(exc))
            except Exception as exc:  # noqa: BLE001 — parser errors are user-input, surface as 400
                raise HTTPException(400, f"parse failed: {exc.__class__.__name__}: {exc}")
        return {"document_id": out.document_id, "status": out.status}

    @app.get("/documents/{doc_id}")
    def get_document(
        principal: Annotated[Principal, Depends(require_principal)],
        doc_id: str,
    ) -> dict[str, Any]:
        set_current_tenant(principal.tenant_id)
        with session_scope() as s:
            doc = DocumentRepo(s).get(doc_id)
        if doc is None:
            raise HTTPException(404, "not found")
        return {
            "id": doc.id,
            "status": doc.status,
            "kind": doc.kind,
            "schema_version": doc.schema_version,
        }

    @app.get("/review")
    def list_review_tasks(
        principal: Annotated[Principal, Depends(require_principal)],
    ) -> list[dict[str, Any]]:
        set_current_tenant(principal.tenant_id)
        with session_scope() as s:
            tasks = ReviewTaskRepo(s).pending()
        return [
            {
                "id": t.id,
                "document_id": t.document_id,
                "field_name": t.field_name,
                "tier": t.tier,
                "candidate_value": t.candidate_value,
                "evidence_crop_uri": t.evidence_crop_uri,
            }
            for t in tasks
        ]

    @app.post("/review/{task_id}/resolve")
    def resolve_review_task(
        principal: Annotated[Principal, Depends(require_principal)],
        task_id: str,
        body: dict[str, Any],
    ) -> dict[str, str]:
        """F1/F2 — reviewer confirms or corrects. Strict-tier edits require senior role.

        Accepts both shapes:
          - legacy: ``{action: "confirm"|"correct", value}``
          - new:    ``{accepted: bool, value, reviewer_id?, reviewer_notes?}``
        When the task's ``callback_token`` looks like an SFN token
        (``arn:...`` or long opaque base64), send_task_success is fired
        so the pipeline resumes from its ``waitForTaskToken`` state.
        """
        set_current_tenant(principal.tenant_id)

        action = body.get("action")
        if action is None:
            # New shape — translate accepted -> action.
            accepted = body.get("accepted")
            if not isinstance(accepted, bool):
                raise HTTPException(400, "body must carry 'action' or boolean 'accepted'")
            action = "confirm" if accepted else "correct"
        # X11 — an explicit "reject" action is now accepted; it fires
        # send_task_failure so the ASL's EnqueueReview Catch can route.
        if action not in ("confirm", "correct", "reject"):
            raise HTTPException(400, "action must be confirm|correct|reject")
        value = body.get("value")

        with session_scope() as s:
            task = s.get(ReviewTask, task_id)
            if task is None or task.tenant_id != principal.tenant_id:
                raise HTTPException(404, "not found")
            if task.status == "expired":
                raise HTTPException(410, "task expired")
            if task.callback_expires_at is not None:
                # SQLite round-trips naive UTC; coerce for safe compare.
                exp = task.callback_expires_at
                if exp.tzinfo is None:
                    exp = exp.replace(tzinfo=UTC)
                if exp < datetime.now(UTC):
                    task.status = "expired"
                    raise HTTPException(410, "task expired")
            if task.tier == "strict" and principal.role not in ("senior", "platform-admin"):
                raise HTTPException(403, "strict-tier requires senior role")
            if action == "confirm":
                task.status = "confirmed"
            elif action == "correct":
                task.status = "corrected"
            else:  # reject (X11)
                task.status = "escalated"
            task.assignee = principal.user_id
            resolved_token = task.callback_token
            resolved_tenant = task.tenant_id
            resolved_doc = task.document_id
            resolved_field = task.field_name
            final_value = str(value) if value is not None else task.candidate_value
            # F3 — tag by role; uncalibrated reviewers' corrections still saved,
            # excluded from promotion gate by CorrectionRepo.eligible_for_promotion.
            CorrectionRepo(s).add(
                Correction(
                    document_id=task.document_id,
                    tenant_id=task.tenant_id,
                    field_name=task.field_name,
                    before_value=task.candidate_value,
                    after_value=final_value,
                    reviewer_id=body.get("reviewer_id") or principal.user_id,
                    reviewer_role=principal.role,
                    layout_fingerprint="unknown",  # computed in Phase 4
                    uncalibrated=(principal.role == "junior" and task.tier == "strict"),
                )
            )
            final_status = task.status

        # SFN callback is outside the DB transaction — the correction is already
        # durable; a failed send_task_success is logged and operator-recoverable.
        if is_sfn_token(resolved_token):
            if action == "reject":
                # X11 — reviewer reject fires send_task_failure so the ASL
                # Catch on Praj.ReviewRejected routes to a terminal state.
                failure_sender = getattr(
                    app.state, "sfn_failure_sender", _send_task_failure
                )
                try:
                    failure_sender(
                        resolved_token,
                        error="Praj.ReviewRejected",
                        cause=body.get("reviewer_notes") or "rejected by reviewer",
                    )
                except Exception:
                    logger.exception("SFN send_task_failure failed")
            else:
                sfn_sender = getattr(app.state, "sfn_sender", _send_task_success)
                try:
                    sfn_sender(resolved_token, {
                        "review": {
                            "tenant_id": resolved_tenant,
                            "document_id": resolved_doc,
                            "field_name": resolved_field,
                            "status": final_status,
                            "value": final_value,
                            "reviewer_id": body.get("reviewer_id") or principal.user_id,
                            "reviewer_notes": body.get("reviewer_notes"),
                        }
                    })
                except Exception as exc:  # noqa: BLE001 — stamp retry row for sweeper; message type-only (info-leak guard)
                    # Phase 9 — stamp callback_retries + callback_last_error
                    # so the orphan sweeper picks this row up on its next tick.
                    # Security-H info-leak — the raw exception message can
                    # contain an SFN task token on some AWS error paths;
                    # store the stable type+code tag only.
                    code = (
                        getattr(exc, "response", {}).get("Error", {}).get("Code", "")
                        if isinstance(getattr(exc, "response", None), dict)
                        else ""
                    )
                    tag = f"{type(exc).__name__}:{code}" if code else type(exc).__name__
                    logger.error(
                        "SFN send_task_success failed",
                        extra={"error_type": type(exc).__name__, "error_code": code},
                    )
                    # ACCESS-STAMP-RLS-RACE — pin tenant for the stamp session
                    # so the session_scope RLS GUC resolves correctly even if
                    # the FastAPI request dep has already begun unwinding.
                    stamp_token = set_current_tenant(resolved_tenant)
                    try:
                        with session_scope() as s2:
                            t2 = s2.get(ReviewTask, task_id)
                            if t2 is not None:
                                t2.callback_retries = (t2.callback_retries or 0) + 1
                                t2.callback_last_error = tag[:512]
                    finally:
                        reset_current_tenant(stamp_token)

        return {"status": final_status}

    @app.post("/admin/tenants")
    def upsert_tenant(
        principal: Annotated[Principal, Depends(require_principal)],
        body: dict[str, Any],
    ) -> dict[str, str]:
        if principal.role != "platform-admin":
            raise HTTPException(403, "platform-admin only")
        # P1-3: platform-admin is admin-of-own-tenant only. Global admin is
        # a later concern; this is the trust boundary documented in Ch.8.
        if body.get("id") != principal.tenant_id:
            raise HTTPException(403, "platform-admin can only modify own tenant")
        set_current_tenant(principal.tenant_id)
        with session_scope() as s:
            TenantRepo(s).upsert(
                Tenant(
                    id=body["id"],
                    name=body["name"],
                    kms_key_arn=body.get("kms_key_arn"),
                    allowed_inference_profiles=body.get("allowed_inference_profiles", {}),
                )
            )
        return {"id": body["id"]}

    return app


app = create_app()
