from pydantic import BaseModel, Field
from typing import Optional, List
from datetime import datetime
from app.modules.advisory.models import PackageType, PackageStatus, TimelineFromType, PracticeL0, RelationType, ConditionalAnswer


# ── Package ────────────────────────────────────────────────────────────────────

class PackageCreate(BaseModel):
    crop_cosh_id: str
    name: str
    package_type: PackageType
    # Annual: required, 1-365. Perennial: input is ignored (forced to 365).
    duration_days: Optional[int] = None
    # Mandatory per spec §4.1 — fixed Cosh list (Sowing/Planting/Pruning Date).
    # Editable post-create via PackageUpdate.
    start_date_label_cosh_id: str
    description: Optional[str] = None
    # Decision W (2026-10-17) — Soil Range Template this Package is
    # classified against. Optional at create time (SE may add later).
    soil_range_template_id: Optional[str] = None


class PackageUpdate(BaseModel):
    name: Optional[str] = None
    duration_days: Optional[int] = None
    start_date_label_cosh_id: Optional[str] = None
    description: Optional[str] = None
    # Batch 28: SE-driven status toggle. ACTIVE ↔ INACTIVE freely;
    # DRAFT → INACTIVE allowed (per user 2026-05-14: SE may want to
    # discard a draft); DRAFT → ACTIVE blocked here — must go through
    # the publish endpoint so lineage migration runs correctly.
    status: Optional[str] = None
    # Decision W — change or clear the Soil Range Template binding.
    # Omit the key to leave unchanged; send null to clear (set NULL).
    soil_range_template_id: Optional[str] = None


class PackageLocationIn(BaseModel):
    state_cosh_id: str
    district_cosh_id: str


class PackageAuthorIn(BaseModel):
    """Input row for PUT /packages/{id}/authors — one per Subject
    Expert credited on the Package. `user_id` must reference an
    ACTIVE ClientUser of the same client with role SUBJECT_EXPERT
    (validated server-side; spec §4.1).

    Batch D+E (2026-05-18): designation + professional_profile
    moved to the User row (managed via Users page). Per-package
    overrides removed."""
    user_id: str
    display_order: int = 0


class PackageAuthorOut(BaseModel):
    """Read shape for the Authors panel + farmer PWA.

    Batch D+E (2026-05-18): designation + professional_profile are
    JOINED from User.designation / User.professional_profile, not
    stored per-row. Same SE → same bio on every package they author.
    """
    id: str
    user_id: str
    user_name: Optional[str] = None  # joined from User.name
    designation: Optional[str] = None  # joined from User.designation
    professional_profile: Optional[str] = None  # joined from User.professional_profile
    display_order: int

    class Config:
        from_attributes = True


class PackageOut(BaseModel):
    id: str
    client_id: Optional[str] = None
    parent_global_id: Optional[str] = None
    crop_cosh_id: str
    name: str
    package_type: PackageType
    duration_days: int
    start_date_label_cosh_id: Optional[str] = None
    description: Optional[str] = None
    status: PackageStatus
    version: int
    published_at: Optional[datetime] = None
    created_at: datetime
    # Batch FF (2026-05-19) — footprint/crop cascade audit fields.
    # `cascade_inactivated_reason` is set ONLY when status went
    # INACTIVE because of a cascade; cleared on republish.
    # `last_cascade_at` fires on every cascade event (including a
    # SHRINK that didn't flip status), so the package detail can
    # render a "footprint changed; review" banner regardless of
    # whether status changed.
    cascade_inactivated_reason: Optional[str] = None
    last_cascade_at: Optional[datetime] = None
    # Decision W — the Soil Range Template this Package classifies
    # soil values against. NULL means no template picked yet (the Mock
    # / engine won't do bounds-based classification for this Package
    # until one is assigned).
    soil_range_template_id: Optional[str] = None

    class Config:
        from_attributes = True


# ── Parameters and Variables ───────────────────────────────────────────────────

class VariableNameIn(BaseModel):
    """Inline variable input for the atomic Parameter create endpoint
    (Batch 28). The Parameter and its first ≥ 2 variables are
    created in a single round-trip so a half-created Parameter (one
    with zero or one variable) never exists in the DB."""
    name: str


class ParameterCreate(BaseModel):
    crop_cosh_id: str
    name: str
    display_order: int = 0
    # Batch 28: a CUSTOM Parameter must ship with at least 2 variables
    # at creation. Per user 2026-05-14 — a one-variable parameter is
    # never semantically useful (PoP signature picker needs choices).
    variables: list[VariableNameIn] = Field(..., min_length=2)


class ParameterUpdate(BaseModel):
    """Rename a CUSTOM Parameter (Batch 28). Only the display name is
    editable; crop_cosh_id and source are immutable."""
    name: Optional[str] = None
    display_order: Optional[int] = None


class VariableCreate(BaseModel):
    parameter_id: str
    name: str


class VariableUpdate(BaseModel):
    """Rename a Variable under a CUSTOM Parameter (Batch 28)."""
    name: Optional[str] = None


class VariableOut(BaseModel):
    """Serialized Variable — Batch 35 (2026-05-14) introduces this to
    surface `cosh_id` to the SA portal so it can gate per-variable
    edit/delete (NULL = SE-added, editable; non-NULL = Cosh-mirrored,
    read-only) independently of the parent Parameter's source."""
    id: str
    parameter_id: str
    cosh_id: Optional[str] = None
    name: str
    status: str

    class Config:
        from_attributes = True


class PackageVariableSet(BaseModel):
    """Set the parameter→variable fingerprint for a package."""
    assignments: List[dict]  # [{"parameter_id": ..., "variable_id": ...}]


# ── Push from Global → Local (Batch 39N-a, 2026-05-16) ────────────────
# Push is now authoring: Ram picks the client-specific framing at push
# time. The Global Package contributes only its content (timelines,
# practices, elements, relations, CQs); Name, Description, Locations,
# Authors, PVs, and Start Date Label are entered fresh per push.

class PVAssignmentIn(BaseModel):
    parameter_id: str
    variable_id: str


class PackagePushRequest(BaseModel):
    name: str
    description: Optional[str] = None
    start_date_label_cosh_id: str
    # All three lists carry the publish-gate's minimum at push time so
    # the SE inherits a Local DRAFT that's already publish-ready.
    locations: List[PackageLocationIn] = Field(..., min_length=1)
    pv_assignments: List[PVAssignmentIn] = Field(..., min_length=1)
    author_ids: List[str] = Field(..., min_length=1)


# ── Timeline ───────────────────────────────────────────────────────────────────

class TimelineCreate(BaseModel):
    name: str
    from_type: TimelineFromType
    from_value: int
    to_value: int
    display_order: int = 0


class TimelineUpdate(BaseModel):
    name: Optional[str] = None
    from_value: Optional[int] = None
    to_value: Optional[int] = None
    # Batch 28: SE toggles ACTIVE / INACTIVE. from_type stays immutable
    # — type-vs-package consistency is fixed at create time.
    status: Optional[str] = None
    # 2026-12-11 — individual order edits via PATCH kept as a fallback
    # path; the primary reorder UX is drag-and-drop via
    # `/timelines/reorder` (which persists all siblings atomically).
    display_order: Optional[int] = None


class TimelineReorderIn(BaseModel):
    """Batch reorder — accepts the full ordered list of timeline ids
    for a parent. Server persists display_order = (index + 1) per
    row. 1-based so the SE sees "1, 2, 3" if they ever look at the
    DB directly, matches the historical Create-modal convention.

    Not partial — the client sends every timeline id on the parent
    (including INACTIVE ones, which share the ordering with ACTIVE).
    Silently ignores unknown ids + ids that don't belong to this
    parent, to make stale-client payloads safe.
    """
    timeline_ids: list[str]


class PracticeReorderIn(BaseModel):
    """Batch reorder for practices within a timeline. Client sends the
    full ordered list of practice ids for the timeline; server persists
    display_order = index + 1. Mirrors TimelineReorderIn.

    AND / OR groupings are untouched — `relation_id` + `relation_role`
    stay as-is, and the PWA's `groupTimelinePractices` collapses group
    members at min(display_order) of its members. So free reorder in the
    portal still produces a sensible bundled render on the farmer side.
    """
    practice_ids: list[str]


class PracticeOrderOut(BaseModel):
    """Thin reorder response — the full Practice payload (with elements
    + resolved labels) is heavy, and the frontend already holds it.
    Callers patch `display_order` back onto their local records by id
    and re-sort."""
    id: str
    display_order: int

    class Config:
        from_attributes = True


class TimelineOut(BaseModel):
    id: str
    package_id: str
    name: str
    from_type: TimelineFromType
    from_value: int
    to_value: int
    display_order: int
    status: str = "ACTIVE"
    created_at: datetime

    class Config:
        from_attributes = True


# ── Practice and Elements ──────────────────────────────────────────────────────

class ElementIn(BaseModel):
    element_type: str
    cosh_ref: Optional[str] = None
    value: Optional[str] = None
    unit_cosh_id: Optional[str] = None
    display_order: int = 0


class PracticeCreate(BaseModel):
    l0_type: PracticeL0
    l1_type: Optional[str] = None
    l2_type: Optional[str] = None
    display_order: int = 0
    is_special_input: bool = False
    # Batch 39I-a (2026-05-16) — SE opts in per Practice. Server
    # validates the flag is only True when a BRAND_NAME element is
    # supplied; otherwise the request is rejected with
    # `brand_lock_requires_brand_name`.
    is_brand_locked: bool = False
    frequency_days: Optional[int] = None
    elements: List[ElementIn] = []


class PracticeOut(BaseModel):
    id: str
    timeline_id: str
    l0_type: PracticeL0
    l1_type: Optional[str] = None
    l2_type: Optional[str] = None
    display_order: int
    is_special_input: bool
    is_brand_locked: bool = False
    # 2026-11-26 — S3 public URL for the single brand-locked product
    # image (uploaded via PUT .../practices/{pid}/brand-image).
    # Only populated when is_brand_locked=true; auto-cleared when
    # the lock flips off.
    brand_image_url: Optional[str] = None
    relation_id: Optional[str] = None
    created_at: datetime

    class Config:
        from_attributes = True


class ElementWithLabelOut(BaseModel):
    """Element row enriched for read-back display (Batch 32).

    `label` is the human-readable field name from the rule book
    (e.g. "Common Name" for COMMON_NAME). `display_value` is the
    server-resolved English name for `cosh_ref` references, or the
    raw `value` for free-text / numeric fields. Frontend renders
    `{label}: {display_value}` without any further lookups."""
    # Phase T-3 (2026-07-05): optional Element.id so the CA-portal
    # TranslationReview widget can bind per-element translations.
    # Backward-compatible — legacy callers see None and ignore it.
    id: Optional[str] = None
    element_type: str
    label: str
    cosh_ref: Optional[str] = None
    value: Optional[str] = None
    unit_cosh_id: Optional[str] = None
    display_value: Optional[str] = None
    display_order: int = 0


class PracticeWithElementsOut(BaseModel):
    """List shape for the Practice index (Batch 32) — bundles each
    Practice with its resolved-label Element rows so the SA portal
    can expand a Practice inline without a follow-on per-element
    fetch."""
    id: str
    timeline_id: str
    l0_type: PracticeL0
    l1_type: Optional[str] = None
    l2_type: Optional[str] = None
    display_order: int
    is_special_input: bool
    is_brand_locked: bool = False
    # 2026-11-27 — Was missing from the LIST shape (only PracticeOut
    # had it), so the CP package-editor's practice list fetch stripped
    # brand_image_url on serialisation → the un-lock-brand confirm in
    # PracticeFormModal always saw it as undefined → never fired. Also
    # needed so BrandImagePanel's thumbnail actually renders on first
    # load (not only after upload refetch).
    brand_image_url: Optional[str] = None
    relation_id: Optional[str] = None
    created_at: datetime
    elements: list[ElementWithLabelOut] = []

    class Config:
        from_attributes = True


# ── Relations ──────────────────────────────────────────────────────────────────

class RelationCreate(BaseModel):
    """Save-time payload for `POST /timelines/{id}/relations`.

    `parts` is a 3-D list mirroring the spec's mental model:
        parts[i][j][k] = practice_id at Part i+1, Option j+1, Position k+1

    Pure AND of N practices: `[[[p1, p2, ..., pN]]]` (single Part,
    single Option, N positions).
    Pure OR of N practices: `[[[p1], [p2], ..., [pN]]]` (single
    Part, N Options of 1 position each).
    Mixed AND-OR per spec §10.1 example "(A+B) or (C) or (D) +
    (P or Q) + (M) or (N)":
        [[[A, B], [C], [D]],
         [[P], [Q]],
         [[M], [N]]]

    `expression` is a human-readable display string the CA portal
    builds for confirmation; the backend stores it for read-back
    but doesn't parse or validate it.
    """
    relation_type: RelationType
    expression: Optional[str] = None
    parts: List[List[List[str]]]


# ── Conditional Questions ──────────────────────────────────────────────────────

class ConditionalQuestionCreate(BaseModel):
    question_text: str
    display_order: int = 0


class CQAttachmentIn(BaseModel):
    """Batch 39G (2026-05-15) — one side (YES or NO) of a Conditional
    Question's binding. `kind` distinguishes Path B (practice) from
    Path A (relation). Used inside `CQReplace`."""
    kind: str  # "practice" | "relation"
    id: str


class CQReplace(BaseModel):
    """Atomic replace payload for `PUT /conditional-questions/{id}`.

    The handler updates the question text and replaces both side
    attachments in one transaction — wipe existing PracticeConditional
    / RelationConditional rows for the CQ, then insert whatever YES /
    NO carries (each may be None to leave that side unbound). Mirrors
    the create-time spec so the SE's mental model is "one CQ row + at
    most one Practice/Relation per answer side"."""
    question_text: str
    yes: Optional[CQAttachmentIn] = None
    no: Optional[CQAttachmentIn] = None


class PracticeConditionalCreate(BaseModel):
    practice_id: str
    question_id: str
    answer: ConditionalAnswer


# ── PG Recommendations ────────────────────────────────────────────────────────

class PGRecommendationCreate(BaseModel):
    problem_group_cosh_id: str
    # CHA-hub: each (client, PG, area_or_plant) is its own bundle.
    # Required for client-local creates; tolerated as None on legacy
    # global rows (will be filled by Cosh-side authoring later).
    area_or_plant: Optional[str] = None


class PGRecommendationUpdate(BaseModel):
    # Batch 39R (2026-05-17) — Global PG status toggle. DRAFT → ACTIVE
    # must still go through /publish (lineage migration); this endpoint
    # only handles ACTIVE ↔ INACTIVE.
    status: Optional[str] = None


class PGTimelineCreate(BaseModel):
    name: str
    from_type: str = "DAYS_AFTER_DETECTION"
    from_value: int = 0
    to_value: int


class PGTimelineUpdate(BaseModel):
    # Batch 39R (2026-05-17) — Global PG Timeline status toggle.
    # from_type stays immutable (mirrors CCA TimelineUpdate).
    name: Optional[str] = None
    from_value: Optional[int] = None
    to_value: Optional[int] = None
    status: Optional[str] = None


class PGPracticeCreate(BaseModel):
    l0_type: str
    l1_type: Optional[str] = None
    l2_type: Optional[str] = None
    display_order: int = 0
    is_special_input: bool = False
    # Batch 39P-e (2026-05-16) — UCAT means Practice shape is identical
    # across pipes; Brand Lock applies to PG just as it applies to CCA.
    is_brand_locked: bool = False
    frequency_days: Optional[int] = None
    elements: List["ElementIn"] = []


class PGPracticeOut(BaseModel):
    id: str
    timeline_id: str
    l0_type: str
    l1_type: Optional[str] = None
    l2_type: Optional[str] = None
    display_order: int
    is_special_input: bool
    created_at: datetime

    class Config:
        from_attributes = True


class PGTimelineOut(BaseModel):
    id: str
    # Both parents are nullable since pg_timelines is polymorphic
    # post-2026-05-09 (UCAT pipe-3 / commit 4b8e2c1a93f5). Exactly
    # one of these is populated per row, enforced by the DB CHECK
    # `pg_timelines_one_parent_chk`.
    pg_recommendation_id: Optional[str] = None
    standard_response_id: Optional[str] = None
    parent_kind: Optional[str] = None  # 'PG' | 'QA' — derived
    name: str
    from_type: str
    from_value: int
    to_value: int
    practices: List[PGPracticeOut] = []

    class Config:
        from_attributes = True


class QATimelineCreate(BaseModel):
    """Q&A timeline creation. Same shape as PGTimelineCreate but the
    anchor unit defaults to DAYS_AFTER_RESPONSE — the unit that
    matches the spec §14.9 framing ("days after the Pundit's
    response is delivered to the farmer")."""
    name: str
    from_type: str = "DAYS_AFTER_RESPONSE"
    from_value: int = 0
    to_value: int


class QAPracticeCreate(BaseModel):
    """Q&A practice creation. Identical to PGPracticeCreate by design —
    UCAT means Practice and Element shapes are pipe-agnostic."""
    l0_type: str
    l1_type: Optional[str] = None
    l2_type: Optional[str] = None
    display_order: int = 0
    is_special_input: bool = False
    frequency_days: Optional[int] = None
    elements: List["ElementIn"] = []


class PGRecommendationOut(BaseModel):
    id: str
    problem_group_cosh_id: str
    client_id: Optional[str] = None
    parent_id: Optional[str] = None
    area_or_plant: Optional[str] = None
    status: str
    version: int
    created_at: datetime

    class Config:
        from_attributes = True


# ── SP Recommendations ────────────────────────────────────────────────────────

class SPRecommendationCreate(BaseModel):
    specific_problem_cosh_id: str
    # CHA-SP hub: crop is picked before the specific problem; snapshot
    # it on the row for fast filtering + audit clarity.
    crop_cosh_id: str


class SPTimelineCreate(BaseModel):
    name: str
    from_type: str = "DAYS_AFTER_DETECTION"
    from_value: int = 0
    to_value: int


class SPPracticeCreate(BaseModel):
    l0_type: str
    l1_type: Optional[str] = None
    l2_type: Optional[str] = None
    display_order: int = 0
    is_special_input: bool = False
    frequency_days: Optional[int] = None
    elements: List["ElementIn"] = []


class SPPracticeOut(BaseModel):
    id: str
    timeline_id: str
    l0_type: str
    l1_type: Optional[str] = None
    l2_type: Optional[str] = None
    display_order: int
    is_special_input: bool
    created_at: datetime

    class Config:
        from_attributes = True


class SPTimelineOut(BaseModel):
    id: str
    sp_recommendation_id: str
    name: str
    from_type: str
    from_value: int
    to_value: int
    practices: List[SPPracticeOut] = []

    class Config:
        from_attributes = True


class SPRecommendationOut(BaseModel):
    id: str
    specific_problem_cosh_id: str
    client_id: str
    crop_cosh_id: Optional[str] = None
    # Resolved on read from Cosh's `crop_area_plant_wise` Connect via
    # app.services.crop_measure.get_measure(). None when Cosh hasn't
    # classified the crop yet. The CA-SP Import-from-PG flow filters
    # the picker to CA-PGs whose area_or_plant matches this value.
    crop_measure: Optional[str] = None
    status: str
    version: int
    created_at: datetime

    class Config:
        from_attributes = True
