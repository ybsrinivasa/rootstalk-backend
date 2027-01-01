"""CSP violation report ingest endpoint.

The production CSP Report-Only header (set at the nginx layer) tells browsers
to POST a JSON violation report here whenever a page on SA / CA / PWA does
something the strict CSP policy would block if it were enforced. We log the
report; no DB storage (logs are aggregated via Loki + structured grep is
enough for the one-week CSP tuning exercise we're running before flipping
Report-Only to enforced).

Browser request shape:
  - Content-Type is either `application/csp-report` (legacy, most browsers
    as of 2027) or `application/reports+json` (newer Reporting API).
  - Body is JSON with fields like `document-uri`, `violated-directive`,
    `blocked-uri`, `source-file`, `line-number`, `original-policy`, etc.
  - FastAPI doesn't auto-parse these content-types, so we read raw bytes.

We intentionally do NOT require auth — browsers can't send auth headers
on CSP reports. We rate-limit via nginx (already covered by the general
api_limit zone) and return 204 regardless of body shape (even malformed
reports get absorbed; alerting on that is not worth the noise).
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Request, Response

router = APIRouter(prefix="/security", tags=["Security"])
logger = logging.getLogger("app.security.csp")


@router.post("/csp-report", status_code=204)
async def csp_report(request: Request) -> Response:
    try:
        body = await request.body()
        if body:
            # Keep log line bounded; a typical report is ~500-1500 bytes but a
            # malicious or buggy client could send anything. Cap at 2KB.
            snippet = body.decode("utf-8", errors="replace")[:2000]
            logger.info(
                "csp_report: origin=%s ua=%s body=%s",
                request.headers.get("origin", "-"),
                request.headers.get("user-agent", "-")[:120],
                snippet,
            )
    except Exception as e:
        logger.warning("csp_report parse failed: %s", e)
    return Response(status_code=204)
