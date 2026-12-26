"""Crop Story generator — fetch inputs, prompt Claude, render .docx, upload.

The orchestrator (`generate_crop_story`) is called from the Celery
task. All DB access goes through an `AsyncSession` passed in by the
caller; S3 + Anthropic calls are synchronous (invoked inside
`asyncio.to_thread` by the orchestrator).

Hard rails baked into the system prompt (also enforced in review, not
at the model level — see README-level feature spec 2026-12-21):
- No brand, no manufacturer anywhere in output.
- Chemical pesticides ONLY from CIBRC Label Claim input list.
- Every practice tagged `source`: "library" or "ai_suggested".
- Pure JSON output — no prose, no markdown fences.
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.modules.crop_story.models import (
    CcaCriticalProblem, CropStoryStatus, CropStoryVersion,
)
from app.modules.package_library.models import (
    PackageCategory, PackageCropPractice, PackagePracticeStatus,
)
from app.modules.platform.models import User
from app.modules.upload_docs.models import CibrcLabelClaimPractice


logger = logging.getLogger(__name__)


PROMPT_VERSION = "v1"


# ── Prompt construction ───────────────────────────────────────────────

_SYSTEM_PROMPT = """You are an agronomy expert assisting a content team create a Package of Practices (CCA) document for Indian farmers. You generate strictly JSON output conforming to the schema given in the user message.

Hard rules you MUST follow without exception:
1. NEVER mention any brand name, manufacturer, or trade name anywhere. Use only generic molecule/common names (e.g. "Imidacloprid 17.8% SL", "Neem cake", "Trichoderma viride") — never "Confidor", "Bayer", "Multiplex", etc.
2. Chemical pesticides (insecticides, fungicides, herbicides, nematicides): recommend ONLY molecules that appear in the CIBRC_LABEL_CLAIM input list below. Do not invent or recall molecules from your general knowledge for chemical-pesticide suggestions. If the library + Label Claim list together don't cover a chemical-pesticide need, note the gap in ai_notes[] rather than inventing a molecule.
3. For non-chemical categories (fertilizers, bio-inputs like neem/trichoderma/panchagavya, cultural practices, water/irrigation, soil management, mulching, pruning, staking, intercropping, companion planting, harvest timing, post-harvest handling), your general agronomy knowledge for Indian farming conditions is acceptable.
4. Tag every practice with `source`:
   - "library" — the practice is sourced verbatim (or near-verbatim) from the SA_PACKAGE_LIBRARY input. Preserve the library's dosage and wording.
   - "ai_suggested" — you added it to fill a gap.
5. Address each entry in CCA_CRITICAL_PROBLEMS preventively — weave appropriate practices around each problem at its hinted stage.
6. Output ONLY the JSON object. No prose, no explanation, no markdown fences, no code blocks.
"""


def _system_prompt() -> str:
    return _SYSTEM_PROMPT


def _user_prompt(
    crop_name: str,
    library_json: str,
    label_claim_json: str,
    critical_problems_json: str,
) -> str:
    return f"""Generate a CCA (Package of Practices) Crop Story for:
  Crop: {crop_name}

INPUT 1 — SA_PACKAGE_LIBRARY (practices the team has already curated; prefer these; use verbatim where applicable; tag source="library"):
{library_json}

INPUT 2 — CIBRC_LABEL_CLAIM (CIBRC-approved molecules for this crop; the ONLY source for chemical-pesticide AI suggestions):
{label_claim_json}

INPUT 3 — CCA_CRITICAL_PROBLEMS (team-flagged certain + significant problems; address each preventively; weave practices around each at its hinted stage):
{critical_problems_json}

Task:
- Organize into crop-stage sections (Nursery/Sowing → Vegetative → Flowering → Fruiting → Harvest/Post-harvest, or crop-appropriate stages — use judgment for the specific crop).
- Within each stage, list practices in logical application order.
- Flag material gaps in ai_notes[] (e.g. "No library practice for X; suggesting Y").

Output JSON conforming to this exact schema (output JSON only, no prose):
{{
  "crop_name": "<string>",
  "stages": [
    {{
      "stage_name": "<string, e.g. 'Nursery (0-30 DAS)'>",
      "stage_order": <int, 1-based>,
      "duration_hint": "<string, e.g. 'Day 0 – Day 30' or 'Pre-sowing to transplanting'>",
      "practices": [
        {{
          "source": "library",
          "category": "<string, e.g. 'Pest Management' / 'Nutrition' / 'Cultural' / 'Water Management'>",
          "title": "<string, concise practice title>",
          "timing": "<string, when to apply within the stage>",
          "dosage": "<string, e.g. '100 g/acre'; empty string if N/A>",
          "method": "<string, e.g. 'Foliar spray' / 'Soil application' / 'Drenching'; empty if N/A>",
          "rationale": "<string, 1-2 sentences on why/when/expected benefit>",
          "notes": "<optional string, additional caveats>"
        }}
      ]
    }}
  ],
  "ai_notes": [
    "<string, each entry describes a gap or AI-added recommendation at a high level>"
  ]
}}
"""


# ── Input fetchers ────────────────────────────────────────────────────

async def _resolve_crop_name(db: AsyncSession, crop_cosh_id: str) -> str:
    from app.services.i18n_cosh import resolve_names_by_cosh_id
    name_map = await resolve_names_by_cosh_id(db, [crop_cosh_id], "en")
    return name_map.get(crop_cosh_id) or crop_cosh_id


async def _fetch_library_practices(
    db: AsyncSession, crop_cosh_id: str,
) -> list[dict]:
    """ACTIVE library practices for the crop, joined with category name
    for context. DRAFT rows are intentionally excluded — the CP picker
    excludes them too, so the Crop Story reflects published state."""
    rows = (await db.execute(
        select(PackageCropPractice, PackageCategory)
        .join(PackageCategory, PackageCategory.id == PackageCropPractice.category_id)
        .where(
            PackageCropPractice.crop_cosh_id == crop_cosh_id,
            PackageCropPractice.status == PackagePracticeStatus.ACTIVE,
        )
        .order_by(PackageCategory.display_order, PackageCropPractice.display_order)
    )).all()
    out: list[dict] = []
    for p, cat in rows:
        out.append({
            "category": cat.name,
            "l0": p.l0,
            "l1": p.l1,
            "l2": p.l2,
            "common_name": p.common_name_of_input,
            "ai_concentration": p.ai_concentration,
            "formulation_type": p.formulation_type,
            "dosage_qty": p.dosage_qty,
            "dosage_unit": p.dosage_unit,
            "application_method": p.application_method,
            "general_information": p.general_information,
            "instructions": p.instructions,
            "is_special_input": p.is_special_input,
            "frequency_days": p.frequency_days,
            "curator_note": p.curator_note,
        })
    return out


async def _fetch_label_claim(
    db: AsyncSession, crop_cosh_id: str,
) -> list[dict]:
    """CIBRC Label Claim rows for this crop. Hard constraint source
    for AI-suggested chemical pesticides."""
    rows = (await db.execute(
        select(CibrcLabelClaimPractice)
        .where(CibrcLabelClaimPractice.crop_cosh_id == crop_cosh_id)
        .order_by(
            CibrcLabelClaimPractice.chemistry_class,
            CibrcLabelClaimPractice.common_name_of_input,
        )
    )).scalars().all()
    out: list[dict] = []
    for r in rows:
        out.append({
            "chemistry_class": r.chemistry_class,
            "pest_name": r.pest_name_raw,
            "common_name": r.common_name_of_input,
            "ai_concentration": r.ai_concentration,
            "formulation_type": r.formulation_type,
            "ai_dosage": float(r.ai_dosage) if r.ai_dosage is not None else None,
            "ai_dosage_unit": r.ai_dosage_unit,
            "formulation_dosage": (
                float(r.formulation_dosage)
                if r.formulation_dosage is not None else None
            ),
            "formulation_dosage_unit": r.formulation_dosage_unit,
            "application_method": r.application_method,
            "waiting_period_days": r.waiting_period_days,
            "dosage_note": r.dosage_note,
        })
    return out


async def _fetch_critical_problems(
    db: AsyncSession, crop_cosh_id: str,
) -> list[dict]:
    rows = (await db.execute(
        select(CcaCriticalProblem)
        .where(CcaCriticalProblem.crop_cosh_id == crop_cosh_id)
        .order_by(CcaCriticalProblem.display_order)
    )).scalars().all()
    return [
        {
            "problem_name": r.problem_name,
            "stage_hint": r.stage_hint,
            "severity_note": r.severity_note,
        }
        for r in rows
    ]


# ── Hashing for library-staleness chip ────────────────────────────────

def _compute_input_hash(
    library: list[dict], label_claim: list[dict], critical: list[dict],
) -> str:
    """sha256 over a stable JSON serialisation. Used by the UI to
    tell curators "library changed since vN" vs "library unchanged"."""
    payload = json.dumps(
        {"library": library, "label_claim": label_claim, "critical": critical},
        sort_keys=True, ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# ── Claude call ───────────────────────────────────────────────────────

def _call_claude(
    model: str,
    system_prompt: str,
    user_prompt: str,
) -> tuple[dict, int, int]:
    """Blocking Anthropic call. Returns (parsed_json, input_tokens, output_tokens).

    Raises on API error, truncated response, or JSON parse failure.
    2026-12-21: bumped max_tokens 8192 → 16384 after first prod run hit
    the cap mid-string (6 critical problems + full Tomato library).
    If a run still hits max_tokens the curator has to reduce inputs
    (fewer critical problems) — surfaced as a clear error, not a
    cryptic JSON parse failure."""
    import anthropic
    client = anthropic.Anthropic(api_key=settings.anthropic_api_key)
    response = client.messages.create(
        model=model,
        max_tokens=16384,
        system=system_prompt,
        messages=[{"role": "user", "content": user_prompt}],
    )
    stop_reason = getattr(response, "stop_reason", None)
    if stop_reason == "max_tokens":
        raise ValueError(
            "claude_output_truncated: Response hit the max_tokens cap "
            "(16384). Reduce the Critical Problems list or split the "
            "generation; the model couldn't finish the JSON."
        )

    # Collect concatenated text parts.
    text_parts = [
        getattr(block, "text", "") for block in response.content
        if getattr(block, "type", None) == "text"
    ]
    raw = "".join(text_parts).strip()
    # Model occasionally wraps output in ```json fences despite the
    # explicit rule against it; strip them defensively.
    if raw.startswith("```"):
        raw = raw.strip("`")
        if raw.startswith("json"):
            raw = raw[4:].lstrip()
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as e:
        logger.error(
            "crop_story: claude returned invalid JSON (stop_reason=%s, "
            "first 500 chars): %s",
            stop_reason, raw[:500],
        )
        raise ValueError(
            f"claude_invalid_json: {e} (stop_reason={stop_reason})"
        ) from e
    usage = getattr(response, "usage", None)
    input_tokens = getattr(usage, "input_tokens", 0) if usage else 0
    output_tokens = getattr(usage, "output_tokens", 0) if usage else 0
    return parsed, input_tokens, output_tokens


# ── .docx render ──────────────────────────────────────────────────────

def _render_docx(
    claude_json: dict,
    crop_name: str,
    version: int,
    generated_at: datetime,
    generated_by: str,
    model_version: str,
) -> bytes:
    """Build the .docx bytes. AI-suggested rows are visually tagged
    with a grey shaded source cell + "⚠ Suggested" so the CM can
    distinguish them from library-sourced rows at copy-paste time
    (the whole liability story depends on this being visible)."""
    from docx import Document
    from docx.shared import Pt, RGBColor
    from docx.oxml.ns import qn
    from docx.oxml import OxmlElement

    doc = Document()

    # Title block.
    title = doc.add_heading(f"Package of Practices — {crop_name}", level=0)
    for run in title.runs:
        run.font.color.rgb = RGBColor(0x14, 0x5A, 0x32)
    subtitle = doc.add_paragraph()
    subtitle.add_run(
        f"Version {version}  ·  Generated {generated_at.strftime('%Y-%m-%d %H:%M UTC')}"
        f"  ·  By {generated_by}  ·  Model {model_version}"
    ).italic = True

    # Disclaimer note so downstream readers understand AI tagging.
    note = doc.add_paragraph()
    r = note.add_run(
        "Rows marked “⚠ Suggested” were added by AI to fill gaps — "
        "verify against your Package Library + CIBRC Label Claim before "
        "adoption. Library-sourced rows are from the SA Package Library "
        "as of this generation."
    )
    r.italic = True
    r.font.size = Pt(9)
    r.font.color.rgb = RGBColor(0x66, 0x66, 0x66)

    stages = claude_json.get("stages") or []
    for stage in stages:
        doc.add_heading(
            f"{stage.get('stage_name', '(Unnamed stage)')} "
            f"— {stage.get('duration_hint', '')}",
            level=1,
        )
        practices = stage.get("practices") or []
        if not practices:
            p = doc.add_paragraph("(No practices listed for this stage.)")
            p.runs[0].italic = True
            continue

        table = doc.add_table(rows=1, cols=7)
        table.style = "Light Grid Accent 1"
        hdr = table.rows[0].cells
        for i, label in enumerate([
            "Source", "Category", "Title", "Timing",
            "Dosage", "Method", "Rationale",
        ]):
            hdr[i].text = label
            for p in hdr[i].paragraphs:
                for run in p.runs:
                    run.bold = True

        for pr in practices:
            cells = table.add_row().cells
            source = pr.get("source") or "library"
            is_suggested = source == "ai_suggested"
            cells[0].text = "⚠ Suggested" if is_suggested else "Library"
            cells[1].text = pr.get("category") or ""
            cells[2].text = pr.get("title") or ""
            cells[3].text = pr.get("timing") or ""
            cells[4].text = pr.get("dosage") or ""
            cells[5].text = pr.get("method") or ""
            rationale = pr.get("rationale") or ""
            if pr.get("notes"):
                rationale = f"{rationale}\n\nNote: {pr['notes']}"
            cells[6].text = rationale

            if is_suggested:
                # Shade the whole row light grey + bold the Source
                # cell so the "Suggested" tag is unmissable at glance.
                _shade_row(cells, "F2F2F2")
                for p in cells[0].paragraphs:
                    for run in p.runs:
                        run.bold = True
                        run.font.color.rgb = RGBColor(0xB0, 0x5A, 0x00)

    # AI notes section.
    ai_notes = claude_json.get("ai_notes") or []
    if ai_notes:
        doc.add_heading("AI-Suggested Additions (Not in Library)", level=1)
        for n in ai_notes:
            p = doc.add_paragraph(str(n), style="List Bullet")

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _shade_row(cells, hex_color: str) -> None:
    """Apply a background fill to each cell in the row (python-docx has
    no first-class API for this; we edit the underlying OOXML)."""
    from docx.oxml.ns import qn
    from docx.oxml import OxmlElement
    for cell in cells:
        tc_pr = cell._tc.get_or_add_tcPr()
        shd = OxmlElement("w:shd")
        shd.set(qn("w:val"), "clear")
        shd.set(qn("w:color"), "auto")
        shd.set(qn("w:fill"), hex_color)
        tc_pr.append(shd)


# ── S3 upload ─────────────────────────────────────────────────────────

def _upload_docx_to_s3(
    docx_bytes: bytes, crop_cosh_id: str, version: int,
) -> tuple[str, str]:
    """Returns (url, key). Public-read ACL mirrors the brand-image
    pattern — these docs are internal but public URL is acceptable
    because keys embed UUIDs (unguessable)."""
    if not settings.aws_access_key_id or not settings.aws_s3_bucket_name:
        placeholder_key = (
            f"rootstalk/crop-stories/{crop_cosh_id}/v{version}-"
            f"{uuid.uuid4()}.docx"
        )
        return (
            f"https://placeholder.rootstalk.in/{placeholder_key}",
            placeholder_key,
        )
    import boto3
    s3 = boto3.client(
        "s3",
        aws_access_key_id=settings.aws_access_key_id,
        aws_secret_access_key=settings.aws_secret_access_key,
        region_name=settings.aws_s3_region,
    )
    key = (
        f"rootstalk/crop-stories/{crop_cosh_id}/v{version}-"
        f"{uuid.uuid4()}.docx"
    )
    # 2026-12-26 — ACL argument removed; bucket-level policy on
    # `rootstalk-prod-media` grants public GET on `rootstalk/*`.
    # See media/router.py for the full context.
    s3.put_object(
        Bucket=settings.aws_s3_bucket_name,
        Key=key,
        Body=docx_bytes,
        ContentType=(
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        ),
    )
    url = (
        f"https://{settings.aws_s3_bucket_name}.s3."
        f"{settings.aws_s3_region}.amazonaws.com/{key}"
    )
    return url, key


# ── Orchestrator ──────────────────────────────────────────────────────

async def generate_crop_story(
    db: AsyncSession, version_id: str,
) -> None:
    """Called from the Celery task body. Loads the PENDING row,
    walks through fetch → prompt → Claude → .docx → S3, stamps the
    row READY (or FAILED on any exception). Never raises past the
    boundary — exceptions are persisted on the row."""
    import asyncio

    row = (await db.execute(
        select(CropStoryVersion).where(CropStoryVersion.id == version_id)
    )).scalar_one_or_none()
    if row is None:
        logger.error("crop_story: version %s not found", version_id)
        return
    if row.status != CropStoryStatus.PENDING.value:
        logger.warning(
            "crop_story: version %s is status=%s, skipping",
            version_id, row.status,
        )
        return

    row.status = CropStoryStatus.GENERATING.value
    row.started_at = datetime.now(timezone.utc)
    await db.commit()

    try:
        crop_name = await _resolve_crop_name(db, row.crop_cosh_id)
        library = await _fetch_library_practices(db, row.crop_cosh_id)
        label_claim = await _fetch_label_claim(db, row.crop_cosh_id)
        critical = await _fetch_critical_problems(db, row.crop_cosh_id)
        input_hash = _compute_input_hash(library, label_claim, critical)

        user_prompt = _user_prompt(
            crop_name=crop_name,
            library_json=json.dumps(library, ensure_ascii=False, indent=2),
            label_claim_json=json.dumps(label_claim, ensure_ascii=False, indent=2),
            critical_problems_json=json.dumps(critical, ensure_ascii=False, indent=2),
        )

        # Anthropic client is blocking; run off the event loop.
        parsed, in_toks, out_toks = await asyncio.to_thread(
            _call_claude, row.model_version, _system_prompt(), user_prompt,
        )

        gen_by = ""
        if row.generated_by_user_id:
            u = (await db.execute(
                select(User).where(User.id == row.generated_by_user_id)
            )).scalar_one_or_none()
            if u:
                gen_by = u.name or u.email or ""

        docx_bytes = await asyncio.to_thread(
            _render_docx,
            parsed, crop_name, row.version, row.started_at, gen_by,
            row.model_version,
        )
        s3_url, s3_key = await asyncio.to_thread(
            _upload_docx_to_s3, docx_bytes, row.crop_cosh_id, row.version,
        )

        row.status = CropStoryStatus.READY.value
        row.s3_url = s3_url
        row.s3_key = s3_key
        row.library_snapshot_hash = input_hash
        row.input_token_count = in_toks
        row.output_token_count = out_toks
        row.completed_at = datetime.now(timezone.utc)
        await db.commit()
        logger.info(
            "crop_story: version %s READY (crop=%s, v=%d, in=%d, out=%d)",
            version_id, row.crop_cosh_id, row.version, in_toks, out_toks,
        )

    except Exception as e:
        logger.exception("crop_story: version %s FAILED", version_id)
        row.status = CropStoryStatus.FAILED.value
        row.error_message = f"{type(e).__name__}: {str(e)[:500]}"
        row.completed_at = datetime.now(timezone.utc)
        await db.commit()


# ── Convenience: compute hash without full generation (for UI chip) ───

async def compute_current_input_hash(
    db: AsyncSession, crop_cosh_id: str,
) -> str:
    """Server computes the current input hash so the UI can compare
    against each version's `library_snapshot_hash` and show the
    "library unchanged / library has changed" chip. One lightweight
    call per Crop page load — no model invocation."""
    library = await _fetch_library_practices(db, crop_cosh_id)
    label_claim = await _fetch_label_claim(db, crop_cosh_id)
    critical = await _fetch_critical_problems(db, crop_cosh_id)
    return _compute_input_hash(library, label_claim, critical)
