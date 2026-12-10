"""Read-through lookups for the seven input-options Connects shipped
by Cosh on 2026-05-14. These drive the cascading dropdowns on the
Add Practice modal (Common Name → Trade Name / Manufacturer →
Formulation / a.i.) and the per-L2 element forms (Units, Application
Methods).

Why read-through (not mirrored like `package_parameters`):
  - Nothing on the RootsTalk side FKs to these Cosh entities. We
    store the picked `cosh_id` on `Practice.element_values` directly;
    the dropdown lookups don't need local primary keys.
  - The vocabularies are large (trade names alone will run into the
    thousands once Cosh fills them in) and pure read traffic — a
    mirror would just duplicate Cosh's tables for no gain.

The Connects:
  commonnames_l2          common_names_of_inputs × l2_data
  application_methods_l2  application_methods × l2_data
  l2_units_unittypes      l2_data × units_data × unit_types  (3-endpoint)
  tradename_commonname    trade_names × common_names_of_inputs
  tradename_manufacturer  trade_names × input_manufacturers
  tradename_formulation   trade_names × formulations
  tradename_ai            trade_names × a_i

Trade Names are NOT applicable for the two NPK-dosage L2s
(CHEMICAL_FERTILIZERS_NPK_DOSAGES, FERTIGATION_NPK_DOSAGES). Callers
gate on `l2_uses_trade_names(l2_type)` before showing those columns.
"""
from __future__ import annotations

import re
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.sync.models import CoshConnectRow, CoshCoreItem
from app.services.cosh_constants import (
    COSH_AI_CORE,
    COSH_APPLICATION_METHODS_CORE,
    COSH_APPLICATION_METHODS_L2_CONNECT,
    COSH_COMMON_NAMES_CORE,
    COSH_COMMONNAMES_L2_CONNECT,
    COSH_FORMULATIONS_CORE,
    COSH_FORMULATIONS_L2_NPK_CONNECT,
    COSH_INPUT_MANUFACTURERS_CORE,
    COSH_L2_DATA_CORE,
    COSH_L2_UNITS_UNITTYPES_CONNECT,
    COSH_TRADE_NAMES_CORE,
    COSH_TRADENAME_AI_CONNECT,
    COSH_TRADENAME_COMMONNAME_CONNECT,
    COSH_TRADENAME_FORMULATION_CONNECT,
    COSH_TRADENAME_MANUFACTURER_CONNECT,
    COSH_UNIT_TYPES_CORE,
    COSH_UNITS_DATA_CORE,
    NPK_L2_TO_L2DATA_EN,
    PYTHON_L2_TO_COSH_UUID,
    UNIT_TYPE_SLUG_TO_COSH_UUIDS,
)

L2_TYPES_WITHOUT_TRADE_NAMES = {
    "CHEMICAL_FERTILIZERS_NPK_DOSAGES",
    "FERTIGATION_NPK_DOSAGES",
}


def l2_uses_trade_names(l2_type: str) -> bool:
    return l2_type not in L2_TYPES_WITHOUT_TRADE_NAMES


def _translation_en(core: Optional[CoshCoreItem], fallback: str) -> str:
    if core is None:
        return fallback
    t = core.translations or {}
    return t.get("en") or t.get("English") or fallback


async def _resolve_names(
    db: AsyncSession, *, core_type: str, cosh_ids: set[str],
) -> list[dict]:
    """Look up active CoshCoreItem rows of the given type for the
    given UUIDs and return `[{cosh_id, name}, ...]` sorted by name.
    Inactive Core items are filtered out (Cosh-side lifecycle)."""
    if not cosh_ids:
        return []
    cores = (await db.execute(
        select(CoshCoreItem).where(
            CoshCoreItem.core_type == core_type,
            CoshCoreItem.cosh_id.in_(cosh_ids),
            CoshCoreItem.status == "active",
        )
    )).scalars().all()
    items = [
        {"cosh_id": c.cosh_id, "name": _translation_en(c, c.cosh_id)}
        for c in cores
    ]
    return sorted(items, key=lambda x: x["name"].casefold())


async def _walk_connect(
    db: AsyncSession, *, connect_type: str,
) -> list[CoshConnectRow]:
    rows = (await db.execute(
        select(CoshConnectRow).where(
            CoshConnectRow.connect_type == connect_type,
            CoshConnectRow.status == "active",
        )
    )).scalars().all()
    return list(rows)


def _l2_uuid(l2_type: str) -> Optional[str]:
    return PYTHON_L2_TO_COSH_UUID.get(l2_type)


# ── Per-L2 data-completeness filter (Batch 39D, 2026-05-15) ────────────────
#
# Per user 2026-05-15: an SE shouldn't be able to pick a Common Name / Trade
# Name / Manufacturer / Formulation / a.i. on an L2 unless at least one
# Trade Name under that L2 has a full set of Cosh-side connections. The
# concrete rule is L2-specific: e.g. CHEMICAL_PESTICIDES requires MFR + F +
# a.i.; MICROBIAL_PESTICIDES only requires MFR.
#
# Common Name is the anchor — a CN surfaces in `list_common_names_for_l2`
# only if at least one of its Trade Names satisfies every required Cosh
# connect. The same filter cascades to the Trade Name, Manufacturer,
# Formulation, and a.i. dropdowns under that L2, so the SE never lands on
# half-populated rows.
#
# `tradename_commonname` is implicit in every entry — that's how we find
# Trade Names for a Common Name to begin with. The spec below lists the
# *additional* Cosh connects each TN must populate.
#
# CHEMICAL_FERTILIZERS_NPK_DOSAGES and FERTIGATION_NPK_DOSAGES don't use
# the Trade Name flow at all (handled via L2_TYPES_WITHOUT_TRADE_NAMES);
# they're absent from this dict on purpose.

L2_COMPLETENESS_REQUIREMENTS: dict[str, frozenset[str]] = {
    "CHEMICAL_PESTICIDES":                      frozenset({"manufacturer", "formulation", "ai"}),
    "CHEMICAL_HERBICIDES":                      frozenset({"manufacturer", "formulation", "ai"}),
    "MICROBIAL_PESTICIDES":                     frozenset({"manufacturer"}),
    "BOTANICAL_PESTICIDES":                     frozenset({"manufacturer"}),
    "INSECT_BIOCONTROL_AGENTS":                 frozenset({"manufacturer"}),
    "INSECT_TRAPS":                             frozenset({"manufacturer"}),
    "OTHER_PESTICIDES":                         frozenset({"manufacturer"}),
    "ADJUVANTS":                                frozenset({"manufacturer"}),
    "MANURES":                                  frozenset({"manufacturer"}),
    "CHEMICAL_FERTILIZER_PRODUCTS":             frozenset({"manufacturer", "formulation"}),
    "CHEMICAL_FERTILIZER_FERTIGATION_PRODUCTS": frozenset({"manufacturer", "formulation"}),
    "BIOFERTILIZERS":                           frozenset({"manufacturer"}),
    "PGR_TONICS":                               frozenset({"manufacturer"}),
    "SOIL_AMENDMENTS":                          frozenset({"manufacturer"}),
}

_REQUIREMENT_TO_CONNECT: dict[str, str] = {
    "manufacturer": COSH_TRADENAME_MANUFACTURER_CONNECT,
    "formulation":  COSH_TRADENAME_FORMULATION_CONNECT,
    "ai":           COSH_TRADENAME_AI_CONNECT,
}


async def _trade_names_in_connect(
    db: AsyncSession, connect_type: str,
) -> set[str]:
    """All Trade Name cosh_ids appearing in any active row of the given
    `tradename_X` Connect. Used by `_complete_trade_names_for_l2`."""
    rows = await _walk_connect(db, connect_type=connect_type)
    out: set[str] = set()
    for r in rows:
        for ep in (r.endpoints or []):
            if ep.get("role") == COSH_TRADE_NAMES_CORE:
                tn = ep.get("cosh_id")
                if tn:
                    out.add(tn)
    return out


async def list_incomplete_cosh_data_for_l2(
    db: AsyncSession, l2_type: str,
) -> dict:
    """Per-CN / per-TN completeness report — Batch 39D-report.

    Mirrors the completeness logic but emits the data instead of
    filtering. Per Common Name under the L2, lists every Trade Name
    and which of the L2's required Cosh connects are missing on it.
    The SA uses this to spot Cosh-side gaps and prioritise fixes.

    Response shape::

      {
        "l2_type": "...",
        "applicable": True | False,    # False = L2 has no spec
        "required":   ["manufacturer", "formulation", "ai"],
        "common_names": [
          {
            "cosh_id": "...",
            "name":    "Imidacloprid",
            "trade_names": [
              {"cosh_id": "...", "name": "Confidor", "missing": []},
              {"cosh_id": "...", "name": "Brand X",  "missing": ["formulation","ai"]}
            ],
            "has_complete_tn": True,    # ≥ 1 TN has every required connect
            "no_trade_names":  False    # CN has no TN at all (orphan CN)
          },
          ...
        ]
      }
    """
    req = L2_COMPLETENESS_REQUIREMENTS.get(l2_type)
    if not req:
        return {
            "l2_type": l2_type,
            "applicable": False,
            "required": [],
            "common_names": [],
        }
    l2_uuid = _l2_uuid(l2_type)
    if l2_uuid is None:
        return {
            "l2_type": l2_type,
            "applicable": True,
            "required": sorted(req),
            "common_names": [],
        }

    # CNs under this L2 (active only — names resolved below).
    cn_l2_rows = await _walk_connect(db, connect_type=COSH_COMMONNAMES_L2_CONNECT)
    cn_ids: set[str] = set()
    for r in cn_l2_rows:
        ep = {e.get("role"): e.get("cosh_id") for e in (r.endpoints or [])}
        if ep.get(COSH_L2_DATA_CORE) != l2_uuid:
            continue
        cn = ep.get(COSH_COMMON_NAMES_CORE)
        if cn:
            cn_ids.add(cn)

    # Resolve active CN names.
    cn_names: dict[str, str] = {}
    if cn_ids:
        cn_cores = (await db.execute(
            select(CoshCoreItem).where(
                CoshCoreItem.core_type == COSH_COMMON_NAMES_CORE,
                CoshCoreItem.cosh_id.in_(cn_ids),
                CoshCoreItem.status == "active",
            )
        )).scalars().all()
        for c in cn_cores:
            cn_names[c.cosh_id] = _translation_en(c, c.cosh_id)

    # Per-required TN sets (all TN cosh_ids that appear in each connect).
    tns_in_connect: dict[str, set[str]] = {}
    for r in req:
        tns_in_connect[r] = await _trade_names_in_connect(
            db, _REQUIREMENT_TO_CONNECT[r],
        )

    # CN → TN mapping via tradename_commonname.
    cn_to_tns: dict[str, set[str]] = {}
    all_tn_ids: set[str] = set()
    tncn_rows = await _walk_connect(
        db, connect_type=COSH_TRADENAME_COMMONNAME_CONNECT,
    )
    for r in tncn_rows:
        ep = {e.get("role"): e.get("cosh_id") for e in (r.endpoints or [])}
        tn = ep.get(COSH_TRADE_NAMES_CORE)
        cn = ep.get(COSH_COMMON_NAMES_CORE)
        if tn and cn:
            cn_to_tns.setdefault(cn, set()).add(tn)
            all_tn_ids.add(tn)

    # Resolve active TN names.
    tn_names: dict[str, str] = {}
    if all_tn_ids:
        tn_cores = (await db.execute(
            select(CoshCoreItem).where(
                CoshCoreItem.core_type == COSH_TRADE_NAMES_CORE,
                CoshCoreItem.cosh_id.in_(all_tn_ids),
                CoshCoreItem.status == "active",
            )
        )).scalars().all()
        for c in tn_cores:
            tn_names[c.cosh_id] = _translation_en(c, c.cosh_id)

    common_names: list[dict] = []
    for cn_id in cn_ids:
        if cn_id not in cn_names:
            continue
        tns = cn_to_tns.get(cn_id, set())
        tn_details: list[dict] = []
        has_complete = False
        for tn_id in tns:
            if tn_id not in tn_names:
                continue
            missing = [r for r in req if tn_id not in tns_in_connect[r]]
            tn_details.append({
                "cosh_id": tn_id,
                "name": tn_names[tn_id],
                "missing": sorted(missing),
            })
            if not missing:
                has_complete = True
        tn_details.sort(key=lambda x: x["name"].casefold())
        common_names.append({
            "cosh_id": cn_id,
            "name": cn_names[cn_id],
            "trade_names": tn_details,
            "has_complete_tn": has_complete,
            "no_trade_names": len(tn_details) == 0,
        })
    common_names.sort(key=lambda x: x["name"].casefold())
    return {
        "l2_type": l2_type,
        "applicable": True,
        "required": sorted(req),
        "common_names": common_names,
    }


async def _complete_trade_names_for_l2(
    db: AsyncSession, l2_type: Optional[str],
) -> Optional[set[str]]:
    """Return the set of Trade Name cosh_ids that satisfy every Cosh
    connect required by this L2's completeness spec.

    Return value semantics:
      - None  → no filter applies (L2 not in the spec, or l2_type
                wasn't supplied). Caller treats this as "every TN is
                allowed" — preserves pre-39D behaviour.
      - set() → spec applies but no TN passes (Cosh data is fully
                broken for this L2). Caller returns an empty dropdown.
      - {...} → the eligible TN set; downstream callers intersect
                against this.

    The intersection is computed once per request — if perf becomes a
    problem at scale (the four connects are walked sequentially), add
    a TTL cache here keyed on l2_type. Today the connects are small
    enough that a per-request walk is well under 100 ms.
    """
    if not l2_type:
        return None
    req = L2_COMPLETENESS_REQUIREMENTS.get(l2_type)
    if not req:
        return None
    result: Optional[set[str]] = None
    for r in req:
        connect = _REQUIREMENT_TO_CONNECT[r]
        tn_set = await _trade_names_in_connect(db, connect)
        result = tn_set if result is None else (result & tn_set)
    return result if result is not None else set()


# ── Per-L2 lookups ─────────────────────────────────────────────────────────

# 2026-11-21 — Fertilizer L2s that should carry nutrient concentration
# (N-P-K + secondaries + micros) alongside the Common Name option. All
# other L2s omit the `concentrations` field entirely. NPK Dosages L2s
# are excluded here — they have their own NPK flow (practitioner
# specifies dosages directly, no brand picker).
_L2_WITH_FERT_CONCENTRATIONS = frozenset({
    "CHEMICAL_FERTILIZER_PRODUCTS",
    "CHEMICAL_FERTILIZER_FERTIGATION_PRODUCTS",
})


# 2026-12-10 — Combination-product CN comparison helper.
# Cosh stores combination products with embedded concentrations + the
# formulation code — e.g. `Acephate 45% + Cypermethrin 5% DF`.
# CIBRC gives molecule names in CN + concentrations in ai_concentration
# + the code in formulation_type — e.g. CN=`Acephate + Cypermethrin`.
# For CN↔Cosh equality the embedded tokens have to be stripped from
# the Cosh side. User flagged 2026-12-10 after the L2-link check
# false-positived 70+ combination molecules.
_EMBEDDED_PCT_RE = re.compile(r"\s*\d+(?:\.\d+)?\s*%")
_STRIPPABLE_FORMULATION_CODES = frozenset({
    "SC", "SL", "EC", "OD", "ME", "CS", "SE", "EW", "EO", "DC",
    "FS", "ZC", "ZE", "ZW", "OF", "OL", "AL", "GL",
    "WP", "WG", "GR", "DP", "SG", "SP", "FG", "WS", "DS",
    "CG", "DF", "AF", "DT", "RTU", "RB", "WDG", "WDP",
    "ES", "ULV", "WSC", "WSG", "TC", "FF", "F",
})


def strip_combo_concentrations(name: str) -> str:
    """Remove embedded `<n>%` tokens and a trailing formulation code
    from a Cosh combination CN, leaving the bare molecule-name form
    that matches CIBRC's split-column convention.

    `Acephate 45% + Cypermethrin 5% DF` → `Acephate + Cypermethrin`
    `Imidacloprid 70% WG`               → `Imidacloprid`
    `Acephate`                          → `Acephate`
    `N:P:K(19:19:19)`                   → `N:P:K(19:19:19)` (no match)
    """
    if not name:
        return name
    out = _EMBEDDED_PCT_RE.sub("", name)
    parts = out.rsplit(None, 1)
    if len(parts) == 2 and parts[1].strip().upper() in _STRIPPABLE_FORMULATION_CODES:
        out = parts[0]
    return re.sub(r"\s+", " ", out).strip()


async def list_formulations_reachable_for_l2(
    db: AsyncSession, l2_type: str,
) -> list[dict]:
    """Formulations that any Trade Name under this L2 actually uses —
    i.e. the formulations the practice-edit modal's Formulation Type
    dropdown can display. Walks the three-hop cascade:

        L2 → `commonnames_l2` → CN(s)
           → `tradename_commonname` → TN(s)
           → `tradename_formulation` → Formulation(s)

    A formulation can exist in the Cosh `formulations` Core (i.e. pass
    `cosh_common_names`-style flat check) but have NO Trade Name
    reachable under this L2 — in which case the modal renders a blank
    dropdown for CIBRC-sourced practices using that formulation. User
    call 2026-12-10 after the a.i. g/L fix surfaced the anomaly (2
    CIBRC values orphan: `AF`, `Other`; 64 affected rows).

    Returns the usual `[{cosh_id, name}, ...]` shape sorted by name.
    """
    cn_rows = await list_common_names_linked_to_l2(db, l2_type)
    cn_ids = {r["cosh_id"] for r in cn_rows}
    if not cn_ids:
        return []
    # CN → TN
    tn_cn_rows = await _walk_connect(
        db, connect_type=COSH_TRADENAME_COMMONNAME_CONNECT,
    )
    tn_ids: set[str] = set()
    for r in tn_cn_rows:
        ep = {e.get("role"): e.get("cosh_id") for e in (r.endpoints or [])}
        if ep.get(COSH_COMMON_NAMES_CORE) in cn_ids:
            tn = ep.get(COSH_TRADE_NAMES_CORE)
            if tn:
                tn_ids.add(tn)
    if not tn_ids:
        return []
    # TN → Formulation
    tn_f_rows = await _walk_connect(
        db, connect_type=COSH_TRADENAME_FORMULATION_CONNECT,
    )
    form_ids: set[str] = set()
    for r in tn_f_rows:
        ep = {e.get("role"): e.get("cosh_id") for e in (r.endpoints or [])}
        if ep.get(COSH_TRADE_NAMES_CORE) in tn_ids:
            fid = ep.get(COSH_FORMULATIONS_CORE)
            if fid:
                form_ids.add(fid)
    return await _resolve_names(
        db, core_type=COSH_FORMULATIONS_CORE, cosh_ids=form_ids,
    )


async def list_common_names_linked_to_l2(
    db: AsyncSession, l2_type: str,
) -> list[dict]:
    """L2-linked CNs WITHOUT the Trade Name completeness filter
    that `list_common_names_for_l2` applies. Returns every CN that
    has a `commonnames_l2` Connect row for the given L2, regardless
    of whether the CN has a TN satisfying the L2's required connects.

    Used by the Crop Health uploader (2026-12-09) to validate that
    each Input CN in the file is linked to the row's L2 — independent
    of Cosh-side Trade Name data-quality. User framing:

      > We do take some care to see that every Input CN associated
      > with an L2 does have at least one Trade Name associated with
      > it. We can run a separate check for that and leave that part
      > out of this now.

    Mirrors the first half of `list_common_names_for_l2` (L2-link
    accumulation) + skips the completeness intersection.
    """
    l2_uuid = _l2_uuid(l2_type)
    if l2_uuid is None:
        return []
    rows = await _walk_connect(db, connect_type=COSH_COMMONNAMES_L2_CONNECT)
    common_name_ids: set[str] = set()
    for r in rows:
        ep = {e.get("role"): e.get("cosh_id") for e in (r.endpoints or [])}
        if ep.get(COSH_L2_DATA_CORE) != l2_uuid:
            continue
        cn = ep.get(COSH_COMMON_NAMES_CORE)
        if cn:
            common_name_ids.add(cn)
    return await _resolve_names(
        db, core_type=COSH_COMMON_NAMES_CORE, cosh_ids=common_name_ids,
    )


async def list_common_names_for_l2(
    db: AsyncSession, l2_type: str,
) -> list[dict]:
    l2_uuid = _l2_uuid(l2_type)
    if l2_uuid is None:
        return []
    rows = await _walk_connect(db, connect_type=COSH_COMMONNAMES_L2_CONNECT)
    common_name_ids: set[str] = set()
    for r in rows:
        ep = {e.get("role"): e.get("cosh_id") for e in (r.endpoints or [])}
        if ep.get(COSH_L2_DATA_CORE) != l2_uuid:
            continue
        cn = ep.get(COSH_COMMON_NAMES_CORE)
        if cn:
            common_name_ids.add(cn)
    # Batch 39D completeness filter — keep only CNs that link to at
    # least one TN satisfying every required Cosh connect for this L2.
    complete_tns = await _complete_trade_names_for_l2(db, l2_type)
    if complete_tns is not None:
        if not complete_tns:
            return []
        cn_with_complete_tn: set[str] = set()
        cn_tn_rows = await _walk_connect(
            db, connect_type=COSH_TRADENAME_COMMONNAME_CONNECT,
        )
        for r in cn_tn_rows:
            ep = {e.get("role"): e.get("cosh_id") for e in (r.endpoints or [])}
            tn = ep.get(COSH_TRADE_NAMES_CORE)
            cn = ep.get(COSH_COMMON_NAMES_CORE)
            if cn and tn and tn in complete_tns:
                cn_with_complete_tn.add(cn)
        common_name_ids &= cn_with_complete_tn
    base = await _resolve_names(
        db, core_type=COSH_COMMON_NAMES_CORE, cosh_ids=common_name_ids,
    )
    if l2_type in _L2_WITH_FERT_CONCENTRATIONS and base:
        concentrations = await _load_fert_concentrations(
            db, {b["cosh_id"] for b in base},
        )
        for b in base:
            c = concentrations.get(b["cosh_id"])
            if c:
                # Only attach when Cosh has data — frontends can then
                # distinguish "no data yet" from the composition itself.
                b["concentrations"] = c
    return base


async def _load_fert_concentrations(
    db: AsyncSession, common_name_ids: set[str],
) -> dict[str, dict[str, float]]:
    """Bulk-load nutrient concentrations for the given fertilizer
    common names from the `fert_nutrient_concentration` Connect.

    Returns `{common_name_cosh_id: {letter: pct}}` where letter is one
    of N / P / K / Ca / Mg / S / Zn / Fe / Mn / Cu / B. Missing letters
    for a given common name are simply absent (not zero) — the caller
    can distinguish "Cosh has no data" from "data says 0%".

    Delegates to the same loader the NPK ranker uses so there's one
    source of truth for parsing the Connect's 4-endpoint shape.
    """
    if not common_name_ids:
        return {}
    from app.services.npk_candidates import load_fertiliser_candidates
    candidates, _skipped = await load_fertiliser_candidates(
        db, fertigation=False,
    )
    out: dict[str, dict[str, float]] = {}
    # Concentration stores lowercase attrs (n/p/k/ca/...); the public
    # payload uses capitalised letters (N/P/K/Ca/...) because that's
    # how agronomists read them. Pair them explicitly.
    _LETTER_ATTR = [
        ("N", "n"), ("P", "p"), ("K", "k"),
        ("Ca", "ca"), ("Mg", "mg"), ("S", "s"),
        ("Zn", "zn"), ("Fe", "fe"), ("Mn", "mn"), ("Cu", "cu"), ("B", "b"),
    ]
    for c in candidates:
        if c.cosh_id not in common_name_ids:
            continue
        pretty: dict[str, float] = {}
        conc = c.concentration
        for display, attr in _LETTER_ATTR:
            val = getattr(conc, attr, 0.0) or 0.0
            if val:
                pretty[display] = float(val)
        if pretty:
            out[c.cosh_id] = pretty
    return out


async def list_application_methods_for_l2(
    db: AsyncSession, l2_type: str,
) -> list[dict]:
    l2_uuid = _l2_uuid(l2_type)
    if l2_uuid is None:
        return []
    rows = await _walk_connect(
        db, connect_type=COSH_APPLICATION_METHODS_L2_CONNECT,
    )
    method_ids: set[str] = set()
    for r in rows:
        ep = {e.get("role"): e.get("cosh_id") for e in (r.endpoints or [])}
        if ep.get(COSH_L2_DATA_CORE) != l2_uuid:
            continue
        m = ep.get(COSH_APPLICATION_METHODS_CORE)
        if m:
            method_ids.add(m)
    return await _resolve_names(
        db, core_type=COSH_APPLICATION_METHODS_CORE, cosh_ids=method_ids,
    )


async def list_units_for_l2(
    db: AsyncSession, l2_type: str, unit_type_slug: str,
) -> list[dict]:
    """Three-endpoint Connect: keep rows where the L2 matches AND the
    unit_type is in the allowed set for the requested slug."""
    l2_uuid = _l2_uuid(l2_type)
    allowed_unit_types = set(
        UNIT_TYPE_SLUG_TO_COSH_UUIDS.get(unit_type_slug, [])
    )
    if l2_uuid is None or not allowed_unit_types:
        return []
    rows = await _walk_connect(
        db, connect_type=COSH_L2_UNITS_UNITTYPES_CONNECT,
    )
    unit_ids: set[str] = set()
    for r in rows:
        ep = {e.get("role"): e.get("cosh_id") for e in (r.endpoints or [])}
        if ep.get(COSH_L2_DATA_CORE) != l2_uuid:
            continue
        if ep.get(COSH_UNIT_TYPES_CORE) not in allowed_unit_types:
            continue
        u = ep.get(COSH_UNITS_DATA_CORE)
        if u:
            unit_ids.add(u)
    return await _resolve_names(
        db, core_type=COSH_UNITS_DATA_CORE, cosh_ids=unit_ids,
    )


# ── Common Name → Trade / Manufacturer / Formulation / a.i. ───────────────

async def _trade_names_for_common_name(
    db: AsyncSession, common_name_cosh_id: str,
) -> set[str]:
    """Internal: set of trade_name cosh_ids that share the given
    common_name. Underpins the three downstream cascades."""
    rows = await _walk_connect(
        db, connect_type=COSH_TRADENAME_COMMONNAME_CONNECT,
    )
    tn_ids: set[str] = set()
    for r in rows:
        ep = {e.get("role"): e.get("cosh_id") for e in (r.endpoints or [])}
        if ep.get(COSH_COMMON_NAMES_CORE) != common_name_cosh_id:
            continue
        tn = ep.get(COSH_TRADE_NAMES_CORE)
        if tn:
            tn_ids.add(tn)
    return tn_ids


async def _trade_names_for_formulation(
    db: AsyncSession, formulation_cosh_id: str,
) -> set[str]:
    """Internal: set of trade_name cosh_ids that use the given
    formulation. Mirror of `_trade_names_for_common_name` for the
    tradename_formulation Connect. Underpins v1.11 cross-filter
    (AI narrows by Formulation)."""
    rows = await _walk_connect(
        db, connect_type=COSH_TRADENAME_FORMULATION_CONNECT,
    )
    tn_ids: set[str] = set()
    for r in rows:
        ep = {e.get("role"): e.get("cosh_id") for e in (r.endpoints or [])}
        if ep.get(COSH_FORMULATIONS_CORE) != formulation_cosh_id:
            continue
        tn = ep.get(COSH_TRADE_NAMES_CORE)
        if tn:
            tn_ids.add(tn)
    return tn_ids


async def _trade_names_for_ai(
    db: AsyncSession, ai_cosh_id: str,
) -> set[str]:
    """Internal: set of trade_name cosh_ids that have the given
    a.i. concentration. Mirror of the above for tradename_ai Connect.
    Underpins v1.11 cross-filter (Formulation narrows by AI)."""
    rows = await _walk_connect(
        db, connect_type=COSH_TRADENAME_AI_CONNECT,
    )
    tn_ids: set[str] = set()
    for r in rows:
        ep = {e.get("role"): e.get("cosh_id") for e in (r.endpoints or [])}
        if ep.get(COSH_AI_CORE) != ai_cosh_id:
            continue
        tn = ep.get(COSH_TRADE_NAMES_CORE)
        if tn:
            tn_ids.add(tn)
    return tn_ids


async def _trade_names_for_manufacturer(
    db: AsyncSession, manufacturer_cosh_id: str,
) -> set[str]:
    """Internal: set of trade_name cosh_ids made by the given
    manufacturer."""
    rows = await _walk_connect(
        db, connect_type=COSH_TRADENAME_MANUFACTURER_CONNECT,
    )
    tn_ids: set[str] = set()
    for r in rows:
        ep = {e.get("role"): e.get("cosh_id") for e in (r.endpoints or [])}
        if ep.get(COSH_INPUT_MANUFACTURERS_CORE) != manufacturer_cosh_id:
            continue
        tn = ep.get(COSH_TRADE_NAMES_CORE)
        if tn:
            tn_ids.add(tn)
    return tn_ids


async def list_trade_names_for_common_name(
    db: AsyncSession,
    common_name_cosh_id: str,
    manufacturer_cosh_id: Optional[str] = None,
    l2_type: Optional[str] = None,
) -> list[dict]:
    """Trade names available for the given common name. When
    `manufacturer_cosh_id` is supplied, narrows to trade names made
    by that manufacturer (intersection of CN's trade names and the
    manufacturer's brands). When omitted, returns the full set of
    CN's trade names — same as Batch 19 behaviour.

    Used by the bidirectional MFR ↔ TN filter on the Add Practice
    modal (Batch 24): expert can land on a trade name either by
    drilling down from a manufacturer they remember, or by picking
    the brand directly without ever touching the manufacturer.

    `l2_type` opts into the Batch 39D completeness filter — only TNs
    that satisfy every Cosh connect required for this L2 surface."""
    tn_ids = await _trade_names_for_common_name(db, common_name_cosh_id)
    complete_tns = await _complete_trade_names_for_l2(db, l2_type)
    if complete_tns is not None:
        tn_ids &= complete_tns
    if manufacturer_cosh_id:
        tn_ids &= await _trade_names_for_manufacturer(
            db, manufacturer_cosh_id,
        )
    return await _resolve_names(
        db, core_type=COSH_TRADE_NAMES_CORE, cosh_ids=tn_ids,
    )


async def list_manufacturers_for_common_name(
    db: AsyncSession,
    common_name_cosh_id: str,
    trade_name_cosh_id: Optional[str] = None,
    l2_type: Optional[str] = None,
) -> list[dict]:
    """Manufacturers in scope for the given common name. When
    `trade_name_cosh_id` is supplied, narrows to the single
    manufacturer that makes that trade name (and only if that brand
    is itself in the CN's set — defends against caller mismatches).
    When omitted, returns the full CN-scope set — same as Batch 19.

    Walk: common_name → trade names → manufacturers (dedup); then
    optionally intersect with the {manufacturer of trade_name}.

    `l2_type` opts into the Batch 39D completeness filter — only TNs
    that satisfy every Cosh connect required for this L2 contribute
    a manufacturer."""
    tn_ids = await _trade_names_for_common_name(db, common_name_cosh_id)
    complete_tns = await _complete_trade_names_for_l2(db, l2_type)
    if complete_tns is not None:
        tn_ids &= complete_tns
    if trade_name_cosh_id:
        # Defensive: only include the manufacturer if the trade_name
        # is actually one of CN's brands (caller might pass a stale
        # combo from a parallel form update).
        if trade_name_cosh_id not in tn_ids:
            return []
        tn_ids = {trade_name_cosh_id}
    if not tn_ids:
        return []
    rows = await _walk_connect(
        db, connect_type=COSH_TRADENAME_MANUFACTURER_CONNECT,
    )
    mfr_ids: set[str] = set()
    for r in rows:
        ep = {e.get("role"): e.get("cosh_id") for e in (r.endpoints or [])}
        if ep.get(COSH_TRADE_NAMES_CORE) not in tn_ids:
            continue
        m = ep.get(COSH_INPUT_MANUFACTURERS_CORE)
        if m:
            mfr_ids.add(m)
    return await _resolve_names(
        db, core_type=COSH_INPUT_MANUFACTURERS_CORE, cosh_ids=mfr_ids,
    )


async def _connect_other_end_for_trade_names(
    db: AsyncSession, *, connect_type: str, other_role: str,
    trade_name_filter: set[str],
) -> set[str]:
    """Generic: walk a `tradename_X` Connect, keep rows whose
    trade_name endpoint is in `trade_name_filter`, return the set of
    cosh_ids on `other_role`."""
    rows = await _walk_connect(db, connect_type=connect_type)
    out: set[str] = set()
    for r in rows:
        ep = {e.get("role"): e.get("cosh_id") for e in (r.endpoints or [])}
        if ep.get(COSH_TRADE_NAMES_CORE) not in trade_name_filter:
            continue
        v = ep.get(other_role)
        if v:
            out.add(v)
    return out


async def _resolve_trade_name_filter(
    db: AsyncSession,
    common_name_cosh_id: Optional[str],
    trade_name_cosh_id: Optional[str],
    l2_type: Optional[str] = None,
    formulation_cosh_id: Optional[str] = None,
    ai_concentration_cosh_id: Optional[str] = None,
) -> Optional[set[str]]:
    """Resolve the trade-name set to filter by, based on whether SE
    has picked Common Name only, or Common Name + Trade Name.

    Returns:
      None  → no filter could be built (no inputs given) → empty result
      set() → empty filter (e.g. common_name has no trade names) → empty result
      {...} → trade_name UUIDs to keep

    `l2_type` opts into the Batch 39D completeness filter. When set,
    the CN-only branch intersects with the L2's complete-TN set; the
    TN-specific branch trusts the caller (the TN was surfaced by an
    earlier dropdown that already applied the filter).

    v1.11 (2026-09-17) — `formulation_cosh_id` and
    `ai_concentration_cosh_id` are optional cross-filters. When either
    is set, the returned TN set intersects with TNs having that
    formulation (via tradename_formulation Connect) and/or AI (via
    tradename_ai Connect). Powers the AI ↔ Formulation cascade
    narrowing so an SE picking CN + Formulation gets only the AI
    values that exist for actual trade names of that CN + Formulation
    combo — and can't pick an invalid combo no brand carries."""
    if trade_name_cosh_id:
        return {trade_name_cosh_id}
    if common_name_cosh_id:
        tn_ids = await _trade_names_for_common_name(db, common_name_cosh_id)
        complete_tns = await _complete_trade_names_for_l2(db, l2_type)
        if complete_tns is not None:
            tn_ids &= complete_tns
        # v1.11 cross-filters. Strict intersection — empty set here
        # means "no TN of this CN has your other picks" and the caller
        # returns [] (dropdown collapses) which forces the SE to
        # revisit their combo.
        if formulation_cosh_id:
            tn_ids &= await _trade_names_for_formulation(db, formulation_cosh_id)
        if ai_concentration_cosh_id:
            tn_ids &= await _trade_names_for_ai(db, ai_concentration_cosh_id)
        return tn_ids
    return None


async def _list_formulations_for_npk_l2(
    db: AsyncSession, *, l2_type: str,
) -> list[dict]:
    """NPK Dosages don't carry Common Name / Trade Name on the
    Practice — the brand-cascade Connect doesn't apply. Cosh's
    `formulations_L2_npk` Connect pairs each NPK L2 (via the
    `l2_data` Core) with its valid Formulations. Walk:
        L2 enum -> l2_data Core (match by English translation)
                -> formulations_L2_npk Connect rows
                -> Formulations Core ids
        -> _resolve_names
    """
    en_name = NPK_L2_TO_L2DATA_EN.get(l2_type)
    if not en_name:
        return []
    # Resolve l2_data cosh_id by English translation. The `translations`
    # column is JSON (not JSONB), so `.astext` isn't available — we
    # filter in Python. The l2_data Core is small enough that this is
    # a cheap fetch.
    l2data_rows = (await db.execute(
        select(CoshCoreItem).where(
            CoshCoreItem.core_type == COSH_L2_DATA_CORE,
            CoshCoreItem.status == "active",
        )
    )).scalars().all()
    l2data_cosh_id: Optional[str] = None
    for r in l2data_rows:
        if (r.translations or {}).get("en") == en_name:
            l2data_cosh_id = r.cosh_id
            break
    if l2data_cosh_id is None:
        return []
    # Walk the Connect for rows whose l2_data endpoint matches.
    rows = await _walk_connect(
        db, connect_type=COSH_FORMULATIONS_L2_NPK_CONNECT,
    )
    form_ids: set[str] = set()
    for r in rows:
        eps = {e["role"]: e["cosh_id"] for e in (r.endpoints or [])}
        if eps.get("l2_data") != l2data_cosh_id:
            continue
        fid = eps.get("formulations")
        if fid:
            form_ids.add(fid)
    return await _resolve_names(
        db, core_type=COSH_FORMULATIONS_CORE, cosh_ids=form_ids,
    )


async def list_formulations(
    db: AsyncSession,
    common_name_cosh_id: Optional[str] = None,
    trade_name_cosh_id: Optional[str] = None,
    l2_type: Optional[str] = None,
    ai_concentration_cosh_id: Optional[str] = None,
) -> list[dict]:
    """Formulations filtered by SE's selection: when only Common Name
    is set, span all trade names sharing that common name; when Trade
    Name is set, narrow to just that one. `l2_type` opts into the
    Batch 39D completeness filter.

    v1.11 (2026-09-17) — optional `ai_concentration_cosh_id` narrows
    the returned formulations to those on TNs whose CN + AI matches.
    Prevents SE from picking a Formulation that no real brand offers
    for the chosen CN + AI combo.

    Special case (2026-05-22): NPK Dosages L2s carry no Common Name on
    the Practice; they route through the `formulations_L2_npk` Connect
    instead of the brand-cascade `tradename_formulation`."""
    if l2_type in NPK_L2_TO_L2DATA_EN:
        return await _list_formulations_for_npk_l2(db, l2_type=l2_type)
    tn_filter = await _resolve_trade_name_filter(
        db, common_name_cosh_id, trade_name_cosh_id, l2_type,
        ai_concentration_cosh_id=ai_concentration_cosh_id,
    )
    if tn_filter is None or not tn_filter:
        return []
    form_ids = await _connect_other_end_for_trade_names(
        db, connect_type=COSH_TRADENAME_FORMULATION_CONNECT,
        other_role=COSH_FORMULATIONS_CORE, trade_name_filter=tn_filter,
    )
    return await _resolve_names(
        db, core_type=COSH_FORMULATIONS_CORE, cosh_ids=form_ids,
    )


async def list_ai_concentrations(
    db: AsyncSession,
    common_name_cosh_id: Optional[str] = None,
    trade_name_cosh_id: Optional[str] = None,
    l2_type: Optional[str] = None,
    formulation_cosh_id: Optional[str] = None,
) -> list[dict]:
    """a.i. (%) options. Same filter logic as formulations. `l2_type`
    opts into the Batch 39D completeness filter.

    v1.11 (2026-09-17) — optional `formulation_cosh_id` narrows the
    returned AI values to those on TNs whose CN + Formulation matches.
    Prevents SE from picking an AI that no real brand offers for the
    chosen CN + Formulation combo (e.g. Imidacloprid + FS + 10 —
    Cosh has no such trade name)."""
    tn_filter = await _resolve_trade_name_filter(
        db, common_name_cosh_id, trade_name_cosh_id, l2_type,
        formulation_cosh_id=formulation_cosh_id,
    )
    if tn_filter is None or not tn_filter:
        return []
    ai_ids = await _connect_other_end_for_trade_names(
        db, connect_type=COSH_TRADENAME_AI_CONNECT,
        other_role=COSH_AI_CORE, trade_name_filter=tn_filter,
    )
    return await _resolve_names(
        db, core_type=COSH_AI_CORE, cosh_ids=ai_ids,
    )


# ── Non-input Cores (2026-05-16) ──────────────────────────────────────
# Three lookups for Non-input L0 element forms:
#
#   PLANTING_MATERIAL_QUANTITY.PLANTING_MATERIAL  → planting_material  (flat)
#   ITKS.ITK_NAME                                 → itk_data           (flat)
#   HARVESTING_MANUAL.MATURITY_INDEX              → maturity_index     (crop-filtered)
#
# Planting Material and ITKs are flat — every active row surfaces.
# Maturity Index narrows to the rows linked to the package's crop via
# the `maturity_index_crops` Connect (maturity_index × biological_names).

async def _list_all_of_core_type(
    db: AsyncSession, *, core_type: str,
) -> list[dict]:
    """All active CoshCoreItem rows of the given core_type, sorted by
    English translation. Used by the flat Non-input lookups."""
    cores = (await db.execute(
        select(CoshCoreItem).where(
            CoshCoreItem.core_type == core_type,
            CoshCoreItem.status == "active",
        )
    )).scalars().all()
    items = [
        {"cosh_id": c.cosh_id, "name": _translation_en(c, c.cosh_id)}
        for c in cores
    ]
    return sorted(items, key=lambda x: x["name"].casefold())


async def list_planting_materials(db: AsyncSession) -> list[dict]:
    return await _list_all_of_core_type(db, core_type="planting_material")


async def list_all_units(db: AsyncSession) -> list[dict]:
    """Full Units Core, no L2 / unit_type filter. Used by the SA-portal
    Volume Calculations modal to populate Brand Unit + Dosage Unit
    dropdowns from a single canonical list (2026-06-20)."""
    return await _list_all_of_core_type(db, core_type=COSH_UNITS_DATA_CORE)


async def list_all_application_methods(db: AsyncSession) -> list[dict]:
    """Full Application Methods Core, no L2 filter. Used by the SA-portal
    Volume Calculations page to flag legacy rows whose application_method
    string no longer matches any Cosh-known method (2026-06-20)."""
    from app.services.cosh_constants import COSH_APPLICATION_METHODS_CORE
    return await _list_all_of_core_type(db, core_type=COSH_APPLICATION_METHODS_CORE)


async def list_itks(db: AsyncSession) -> list[dict]:
    return await _list_all_of_core_type(db, core_type="itk_data")


async def list_organization_types(db: AsyncSession) -> list[dict]:
    """Live Cosh list for the client-onboarding org-type checklist
    (2026-05-22). Replaces the hardcoded `ORG_TYPES` constants the
    SA + CA portals shipped before this Core synced."""
    return await _list_all_of_core_type(db, core_type="organization_types")


async def list_startdate_names(db: AsyncSession) -> list[dict]:
    """Live Cosh list for the Package's "start-date label" dropdown
    (Sowing / Planting / Pruning / Start Date — Cosh-managed copy).
    Used by SA-CCA + CA-CCA Package create + edit modals. Replaces
    the hardcoded `START_DATE_LABELS` constants (2026-05-22)."""
    return await _list_all_of_core_type(db, core_type="startdate_names")


async def list_maturity_indices_for_crop(
    db: AsyncSession, *, crop_cosh_id: str,
) -> list[dict]:
    """Maturity indices linked to the given biological_names cosh_id via
    the `maturity_index_crops` Connect. Crops outside the Connect's
    coverage return an empty list — the SE then either picks a different
    crop or asks the data team to extend the Cosh-side mapping."""
    from app.services.cosh_constants import COSH_MATURITY_INDEX_CROPS_CONNECT
    rows = await _walk_connect(
        db, connect_type=COSH_MATURITY_INDEX_CROPS_CONNECT,
    )
    mi_ids: set[str] = set()
    for r in rows:
        ep = {e.get("role"): e.get("cosh_id") for e in (r.endpoints or [])}
        if ep.get("biological_names") != crop_cosh_id:
            continue
        mi = ep.get("maturity_index")
        if mi:
            mi_ids.add(mi)
    return await _resolve_names(
        db, core_type="maturity_index", cosh_ids=mi_ids,
    )
