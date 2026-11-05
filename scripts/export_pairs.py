"""Export verified confusion pairs from the production dictionary into data/.

Must run with the upstream pipeline's venv (needs DB env + registry). The
upstream checkout is located via the ``GGULMUSE_ROOT`` environment variable:

    cd "$GGULMUSE_ROOT" && .venv/bin/python \
        /path/to/ko-finance-asr-corrections/scripts/export_pairs.py

Hard lines (AGENTS.md): ships only enabled tier A/B pairs; person-name pairs and
anything whose `wrong` or `right` resolves to a person in the registry are dropped.
Internal-only fields (`reason`, `approved_by`) never leave the pipeline; the
upstream `source` is not exported verbatim either - it is mapped to the public
`evidence` vocabulary so that renaming an internal value cannot silently change
the published schema.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

GGULMUSE = Path(
    os.environ.get("GGULMUSE_ROOT", str(Path.home() / "projects" / "ggulmuse"))
).expanduser()
REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(GGULMUSE))

from pipeline.correction_cycle import verified_kind  # noqa: E402
from pipeline.correction_store import load_dictionary_rows  # noqa: E402
from pipeline.registry import get_registry  # noqa: E402

# Overridable so a dry-run can recount to a scratch path without dirtying the
# upstream working tree (a shared checkout — see refresh_snapshot.py).
OSS_COUNTS_PATH = Path(
    os.environ.get(
        "OSS_COUNTS_PATH", str(GGULMUSE / "pipeline" / "data" / "oss-corpus-counts.json")
    )
).expanduser()

PUBLIC_FIELDS = [
    "wrong",
    "right",
    "corpus_count",
    "right_count",
    "observed_count",
    "tier",
    "evidence",
    "category",
    "entity_type",
    "ticker",
    "market",
    "auditor_models",
    "approved_at",
    "word_boundary",
    "apply_scope",
]

# Upstream `source` -> published `evidence`. `tier` says how much authority a pair
# carries; `evidence` says how it was verified. They are not the same axis: a pair
# can be human-approved on top of auditor consensus (see 업항 → 업황), and the
# the upstream goldset path promotes without auditor consensus at all.
EVIDENCE_BY_SOURCE = {
    "human": "human",
    "auditor": "auditor-consensus",
    "goldset": "goldset-alignment",
}


def _registry_identity(registry, right: str) -> dict:
    entry = registry.stock(right)
    if entry is None:
        return {"ticker": None, "market": None}
    return {"ticker": entry.ticker or None, "market": entry.market or None}


CATEGORY_REVIEW = REPO / "scripts" / "category-review.tsv"


def load_category_review() -> dict[tuple[str, str], str]:
    """Human verdicts for pairs the registry cannot classify (SCHEMA.md → category).

    The registry resolves `stock` and `term`; everything else used to fall
    through to `other`, which made the field a record of registry coverage
    rather than of vocabulary kind - 42 of 135 pairs on the last snapshot. The
    exporter printed those 42 as "review before release" on every run and the
    review had nowhere to land, so it never happened. This is where it lands.
    """
    verdicts: dict[tuple[str, str], str] = {}
    if not CATEGORY_REVIEW.exists():
        print(f"WARNING: no category review at {CATEGORY_REVIEW} — every "
              "registry miss will ship as 'other'", file=sys.stderr)
        return verdicts
    for line in CATEGORY_REVIEW.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 3:
            print(f"WARNING: malformed category review line: {line!r}", file=sys.stderr)
            continue
        verdicts[(parts[0], parts[1])] = parts[2]
    return verdicts


def categorize(wrong: str, right: str, kind: str | None,
               review: dict[tuple[str, str], str]) -> str:
    # Registry evidence outranks the file: a pair that starts resolving is
    # better classified by the registry than by a verdict written when it did not.
    if kind in ("stock", "term"):
        return kind
    reviewed = review.get((wrong, right))
    if reviewed:
        return reviewed
    if any(ch.isdigit() for ch in right):
        return "number"
    return "other"


ENTITY_TYPE_REVIEW = REPO / "scripts" / "entity-type-review.tsv"

# Listing venues that make a registry hit a listed company. A ticker on any
# other market string is left unclassified on purpose: the validator then warns,
# and a person decides, rather than this list guessing what a new venue means.
LISTED_MARKETS = {
    "KOSPI", "KOSDAQ", "KONEX",
    "NASDAQ", "NYSE", "AMEX", "NYSEARCA",
    "TSE", "HKEX", "SSE", "SZSE", "LSE", "XETRA", "EURONEXT",
}


def load_entity_type_review() -> dict[tuple[str, str], str]:
    """Recorded entity_type verdicts (SCHEMA.md → entity_type).

    Same shape as the category file, opposite precedence: see
    entity_type_of() for why a verdict here beats the registry.
    """
    verdicts: dict[tuple[str, str], str] = {}
    if not ENTITY_TYPE_REVIEW.exists():
        print(f"WARNING: no entity-type review at {ENTITY_TYPE_REVIEW} — only "
              "number/general and registry tickers will get an entity_type",
              file=sys.stderr)
        return verdicts
    for line in ENTITY_TYPE_REVIEW.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 3:
            print(f"WARNING: malformed entity-type review line: {line!r}",
                  file=sys.stderr)
            continue
        verdicts[(parts[0], parts[1])] = parts[2]
    return verdicts


def entity_type_of(pair: dict, review: dict[tuple[str, str], str]) -> str | None:
    """What kind of thing the corrected form names (SCHEMA.md → entity_type).

    `pair` needs wrong, right, category, ticker and market. Order matters:

    1. A recorded verdict wins over everything, unlike categorize(). The
       registry is sometimes wrong in a way category cannot see (우라늄 resolves
       to a uranium miner's ticker, 챗지피티 to its maker), and a ticker lookup
       cannot tell a product or a commodity from a company.
    2. category number/general carry over unchanged.
    3. A stock row with a ticker: `^` symbols are indices; a real exchange is a
       listed company; market UNKNOWN is the registry knowing the name but no
       listing, i.e. a private company.
    4. Anything else is None, which the validator reports as unclassified.
    """
    reviewed = review.get((pair["wrong"], pair["right"]))
    if reviewed:
        return reviewed
    category = pair.get("category")
    if category in ("number", "general"):
        return category
    ticker, market = pair.get("ticker"), pair.get("market")
    if category == "stock" and ticker:
        if ticker.startswith("^"):
            return "index"
        if market in LISTED_MARKETS:
            return "listed_company"
        if market == "UNKNOWN":
            return "private_company"
    return None


# The person-exclusion list is private data (it names real people via their
# misrecognized forms), so its home is the upstream private repo, not here.
# The legacy in-repo copy is still honored during the transition; when both
# exist their union applies — dropping a name can only happen deliberately,
# never by picking the wrong file.
EXCLUSION_SOURCES = [
    GGULMUSE / "pipeline" / "data" / "person-exclusions.txt",
    REPO / "scripts" / "person-exclusions.txt",  # legacy, pending upstream move
]


def load_exclusions() -> set[str]:
    names: set[str] = set()
    for path in EXCLUSION_SOURCES:
        if not path.exists():
            continue
        found = {
            line.strip()
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.startswith("#")
        }
        print(f"person exclusions: {len(found)} from {path}", file=sys.stderr)
        names |= found
    if not names:
        print(
            "WARNING: no person-exclusion list found — only the registry "
            "person check stands between person names and data/",
            file=sys.stderr,
        )
    return names


def load_corpus_profile() -> dict:
    """Optional aggregate shape of the corpus (scripts/corpus_profile.py).

    Kept separate from the counts artifact because it is produced by this
    repository rather than upstream, and because a snapshot is still valid
    without it — the profile describes the corpus, the counts describe the pairs.
    """
    path = os.environ.get("OSS_CORPUS_PROFILE_PATH")
    if not path:
        return {}
    profile = Path(path).expanduser()
    if not profile.exists():
        print(f"WARNING: corpus profile not found: {profile}", file=sys.stderr)
        return {}
    payload = json.loads(profile.read_text(encoding="utf-8"))
    return {k: payload[k] for k in ("channels", "hours", "mean_video_minutes")
            if k in payload}


def load_corpus_counts() -> tuple[dict[str, int], dict]:
    """상류 코퍼스 재계수 산출물. 없으면 corpus_count는 null로 배포된다."""
    if not OSS_COUNTS_PATH.exists():
        return {}, {}
    payload = json.loads(OSS_COUNTS_PATH.read_text(encoding="utf-8"))
    meta = {
        "scanned_videos": payload.get("scanned_videos"),
        "counted_at": payload.get("generated_at"),
    }
    return payload.get("counts", {}), meta


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--out",
        type=Path,
        default=REPO / "data",
        help="directory for pairs.json/pairs.csv (default: data/)",
    )
    ap.add_argument(
        "--report",
        type=Path,
        default=None,
        help="also write a machine-readable export report (JSON) here; "
        "contains dropped person names, so keep it out of the public repo",
    )
    args = ap.parse_args()

    registry = get_registry()
    rows = load_dictionary_rows()
    exclusions = load_exclusions()
    category_review = load_category_review()
    entity_type_review = load_entity_type_review()
    corpus_counts, corpus_meta = load_corpus_counts()
    corpus_meta = {**corpus_meta, **load_corpus_profile()} if corpus_meta else corpus_meta

    shipped: list[dict] = []
    dropped_person: list[str] = []
    review_other: list[str] = []
    entity_type_missing: list[str] = []
    unknown_source: list[str] = []

    for e in rows:
        if not e.enabled or e.tier not in ("A", "B"):
            continue
        kind = verified_kind(e.right, registry)
        # A person match on either side excludes the pair — real names never ship.
        if (
            kind == "person"
            or registry.person(e.wrong)
            or registry.person(e.right)
            or e.wrong in exclusions
        ):
            dropped_person.append(f"{e.wrong}→{e.right} ({e.tier})")
            continue
        category = categorize(e.wrong, e.right, kind, category_review)
        if category == "other" and (e.wrong, e.right) not in category_review:
            review_other.append(f"{e.wrong}→{e.right} ({e.tier})")
        identity = _registry_identity(registry, e.right)
        entity_type = entity_type_of(
            {"wrong": e.wrong, "right": e.right, "category": category, **identity},
            entity_type_review,
        )
        if entity_type is None:
            entity_type_missing.append(f"{e.wrong}→{e.right} ({category})")
        evidence = EVIDENCE_BY_SOURCE.get(e.source or "")
        if evidence is None:
            # Never guess. An unmapped source means upstream grew a verification
            # path we have not described publicly yet.
            evidence = "unknown"
            unknown_source.append(f"{e.wrong}→{e.right} (source={e.source!r})")
        shipped.append(
            {
                "wrong": e.wrong,
                "right": e.right,
                "corpus_count": corpus_counts.get(e.wrong),
                # Registry identity of the corrected term, so a row joins to price
                # or filing data without a name match. Only the verified form is
                # looked up - the misrecognized one is by definition not in any
                # registry - and non-stock rows stay null rather than guessing.
                **identity,
                # The same scan counts the verified form, which is what turns a
                # frequency list into an error rate: how often the term was said
                # correctly against how often it came out mangled. Absent from
                # the artifact until an upstream pipeline task added it, so a
                # missing key still exports as null rather than as a zero it
                # would be read as an observation.
                "right_count": corpus_counts.get(e.right),
                "observed_count": e.observed_count,
                "tier": e.tier,
                "evidence": evidence,
                "category": category,
                "entity_type": entity_type,
                "auditor_models": list(e.auditor_models or []),
                "approved_at": e.approved_at or None,
                "word_boundary": e.word_boundary,
                "apply_scope": e.apply_scope,
            }
        )

    shipped.sort(
        key=lambda r: (-(r["corpus_count"] or 0), -(r["observed_count"] or 0), r["wrong"])
    )

    data_dir = args.out
    data_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "dataset": "ko-finance-asr-corrections",
        "exported_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "pair_count": len(shipped),
        "corpus": corpus_meta or None,
        "pairs": shipped,
    }
    (data_dir / "pairs.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    with (data_dir / "pairs.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=PUBLIC_FIELDS)
        writer.writeheader()
        for r in shipped:
            row = dict(r)
            row["auditor_models"] = ";".join(row["auditor_models"])
            writer.writerow(row)

    print(f"shipped: {len(shipped)}")
    print(f"dropped (person): {len(dropped_person)}")
    for line in dropped_person:
        print(f"  - {line}")
    print(f"category verdicts applied: {len(category_review)} "
          f"(scripts/category-review.tsv)")
    print(f"category=other, unreviewed (review before release): {len(review_other)}")
    for line in review_other:
        print(f"  - {line}")
    print(f"entity_type verdicts applied: {len(entity_type_review)} "
          f"(scripts/entity-type-review.tsv)")
    print(f"entity_type missing (classify before release): {len(entity_type_missing)}")
    for line in entity_type_missing:
        print(f"  - {line}")
    if unknown_source:
        print(f"!! unmapped source -> evidence='unknown': {len(unknown_source)}")
        print("   add it to EVIDENCE_BY_SOURCE and document it in docs/SCHEMA.md")
        for line in unknown_source:
            print(f"  - {line}")

    if args.report is not None:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(
            json.dumps(
                {
                    "shipped": len(shipped),
                    "dropped_person": dropped_person,
                    "review_other": review_other,
                    "entity_type_missing": entity_type_missing,
                    "unknown_source": unknown_source,
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )


if __name__ == "__main__":
    main()
