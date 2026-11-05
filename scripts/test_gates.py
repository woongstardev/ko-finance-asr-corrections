#!/usr/bin/env python3
"""Regression tests for the release gates: every rule, one synthetic violation each.

    python3 scripts/test_gates.py

Standard library only, and no corpus or database — each test builds a small
snapshot in a temp directory, breaks exactly one thing, and asserts the gate
says so. The rules these cover were each added after something went wrong; the
tests exist so the fixes cannot quietly regress:

  * all-zero frequencies and a zero video count (2026-08-27: the corpus was
    unreachable, the recount wrote zeroes, and every gate passed the result)
  * a cumulative corpus that shrinks (counting a different tree reads as a small
    drop, which a "more than half" threshold sails past)
  * schema contract: types, enums, primary key, csv agreement, sort order
  * withdrawn history: a pair cannot be both withdrawn and shipped
  * the derived biasing list drifting from the pairs it is derived from
  * entity_type: the exporter's derivation order and the verdict-file checks
"""

from __future__ import annotations

import copy
import csv
import json
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
VALIDATE = REPO / "scripts" / "validate_snapshot.py"

PAIR = {
    "wrong": "변합기", "right": "변압기", "corpus_count": 469, "right_count": 120,
    "observed_count": 3, "tier": "B", "evidence": "auditor-consensus",
    "category": "term", "ticker": None, "market": None,
    "auditor_models": ["a/b", "c/d"], "approved_at": "2026-08-12T03:44:01+00:00",
    "word_boundary": True, "apply_scope": "unique",
}
SECOND = {**PAIR, "wrong": "업항", "right": "업황", "corpus_count": 413, "right_count": 91}


def snapshot(pairs: list[dict]) -> dict:
    return {
        "dataset": "ko-finance-asr-corrections",
        "exported_at": "2026-08-27T00:00:00Z",
        "pair_count": len(pairs),
        "corpus": {"scanned_videos": 1490, "counted_at": "2026-08-27T00:00:00Z",
                   "channels": 43, "hours": 672.3, "mean_video_minutes": 27.1},
        "pairs": pairs,
    }


def write(directory: Path, payload: dict, *, withdrawn: dict | None = None,
          biasing: list[str] | None = None, review: str = "",
          entity_review: str = "") -> None:
    (directory / "pairs.json").write_text(json.dumps(payload, ensure_ascii=False),
                                          encoding="utf-8")
    rows = [{**p, "auditor_models": ";".join(p["auditor_models"])} for p in payload["pairs"]]
    with (directory / "pairs.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    if withdrawn is not None:
        (directory / "withdrawn.json").write_text(json.dumps(withdrawn, ensure_ascii=False),
                                                  encoding="utf-8")
    if biasing is not None:
        (directory / "biasing-list.txt").write_text(
            "# header\n" + "\n".join(f"{t}\t1" for t in biasing) + "\n", encoding="utf-8")
    (directory / "category-review.tsv").write_text(
        "# fixture verdicts\n" + review, encoding="utf-8")
    (directory / "entity-type-review.tsv").write_text(
        "# fixture verdicts\n" + entity_review, encoding="utf-8")


def validate(directory: Path) -> subprocess.CompletedProcess:
    # The verdict file is pointed at the temp directory too: left at its default
    # it would be the repository's own 42 verdicts, every one of them naming a
    # pair this two-pair fixture does not contain.
    return subprocess.run(
        [sys.executable, str(VALIDATE), "--dir", str(directory), "--skip-prose",
         "--category-review", str(directory / "category-review.tsv"),
         "--entity-type-review", str(directory / "entity-type-review.tsv")],
        capture_output=True, text=True, cwd=REPO,
    )


class GateTests(unittest.TestCase):
    def check(self, mutate, expect: str | None, **files) -> None:
        """Apply one mutation to a valid snapshot and assert what the gate says."""
        payload = snapshot([copy.deepcopy(PAIR), copy.deepcopy(SECOND)])
        mutate(payload)
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            write(directory, payload, **files)
            result = validate(directory)
        if expect is None:
            self.assertEqual(result.returncode, 0, result.stderr)
            return
        self.assertNotEqual(result.returncode, 0, "gate accepted a broken snapshot")
        self.assertIn(expect, result.stderr)

    def check_warns(self, mutate, expect: str, **files) -> None:
        """A rule that reports rather than blocks: the snapshot still validates."""
        payload = snapshot([copy.deepcopy(PAIR), copy.deepcopy(SECOND)])
        mutate(payload)
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            write(directory, payload, **files)
            result = validate(directory)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(expect, result.stderr)

    def test_valid_snapshot_passes(self):
        self.check(lambda p: None, None)

    def test_all_frequencies_zero(self):
        def zero(payload):
            for pair in payload["pairs"]:
                pair["corpus_count"] = 0
        self.check(zero, "every corpus_count is 0")

    def test_zero_videos_with_counts(self):
        self.check(lambda p: p["corpus"].update(scanned_videos=0),
                   "frequency scan reached no transcripts")

    def test_unknown_enum_value(self):
        self.check(lambda p: p["pairs"][0].update(evidence="unknown"),
                   "not a category")

    def test_duplicate_primary_key(self):
        self.check(lambda p: p["pairs"].append(copy.deepcopy(p["pairs"][0])),
                   "duplicate primary key")

    def test_wrong_equals_right(self):
        self.check(lambda p: p["pairs"][0].update(right=p["pairs"][0]["wrong"]),
                   "corrects nothing")

    def test_wrong_inside_own_right(self):
        def embed(payload):
            payload["pairs"][0]["right"] = payload["pairs"][0]["wrong"] + "E"
        self.check_warns(embed, "sits inside its own correction")

    def test_pair_count_mismatch(self):
        self.check(lambda p: p.update(pair_count=99), "pair_count 99")

    def test_sort_order(self):
        self.check(lambda p: p["pairs"].reverse(), "not in the exporter's sort order")

    def test_bad_field_type(self):
        self.check(lambda p: p["pairs"][0].update(corpus_count="469"), "expected")

    def test_withdrawn_pair_also_shipped(self):
        entry = {
            "wrong": PAIR["wrong"], "right": PAIR["right"], "withdrawn_at": "2026-08-27",
            "reason": "over-correction", "evidence_kind": "corpus-counterexample",
            "corpus_count": 10, "justified_matches": 2, "replaced_by": [],
            "shipped_in": [], "why": "x",
        }
        self.check(lambda p: None, "cannot be both",
                   withdrawn={"withdrawn": [entry]})

    def test_withdrawn_justified_exceeds_total(self):
        entry = {
            "wrong": "없는", "right": "없음", "withdrawn_at": "2026-08-27",
            "reason": "artifact", "evidence_kind": "audit", "corpus_count": 5,
            "justified_matches": 50, "replaced_by": [], "shipped_in": [], "why": "x",
        }
        self.check(lambda p: None, "exceeds corpus_count",
                   withdrawn={"withdrawn": [entry]})

    def test_biasing_list_drift(self):
        self.check(lambda p: None, "out of date with pairs.json",
                   biasing=[PAIR["right"]])

    def test_biasing_list_in_sync(self):
        self.check(lambda p: None, None, biasing=[PAIR["right"], SECOND["right"]])

    # SCHEMA.md → category. The registry classifies what it can; the rest is a
    # recorded human verdict, and a verdict file has two silent failure modes -
    # it rots when a pair leaves, and it is absent when a pair arrives.
    def test_category_verdict_line_malformed(self):
        self.check(lambda p: None, "expected wrong<TAB>right",
                   review="변합기\t변압기\n")

    def test_category_verdict_unknown_category(self):
        self.check(lambda p: None, "not in ['general'",
                   review="변합기\t변압기\tvocabulary\twhy\n")

    def test_category_verdict_duplicated(self):
        self.check(lambda p: None, "duplicate verdict",
                   review="변합기\t변압기\tterm\twhy\n변합기\t변압기\tterm\twhy\n")

    def test_category_verdict_names_absent_pair(self):
        self.check_warns(lambda p: None, "not in this snapshot",
                         review="없는말\t없는말들\tterm\twithdrawn upstream\n")

    def test_unclassified_pair_ships(self):
        self.check_warns(lambda p: p["pairs"][0].update(category="other"),
                         "without a verdict")

    # SCHEMA.md → entity_type. Same verdict-file rules as category, plus the
    # transition: the committed snapshot predates the field and must still pass.
    @staticmethod
    def typed(payload):
        for pair in payload["pairs"]:
            pair["entity_type"] = "industry"

    def test_entity_type_absent_everywhere_still_passes(self):
        self.check_warns(lambda p: None, "predates the field")

    def test_entity_type_present_passes(self):
        self.check(self.typed, None)

    def test_entity_type_unknown_value(self):
        def bad(payload):
            self.typed(payload)
            payload["pairs"][0]["entity_type"] = "company"
        self.check(bad, "entity_type='company' not in")

    def test_entity_type_wrong_type(self):
        def bad(payload):
            self.typed(payload)
            payload["pairs"][0]["entity_type"] = 3
        self.check(bad, "'entity_type' is int")

    def test_entity_type_missing_on_one_pair(self):
        def partial(payload):
            self.typed(payload)
            del payload["pairs"][1]["entity_type"]
        self.check_warns(partial, "classify it before release")

    def test_entity_type_null(self):
        def null(payload):
            self.typed(payload)
            payload["pairs"][0]["entity_type"] = None
        self.check_warns(null, "classify it before release")

    def test_entity_type_csv_drift(self):
        """The csv must carry the column whenever the json does."""
        payload = snapshot([copy.deepcopy(PAIR), copy.deepcopy(SECOND)])
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            write(directory, payload)  # csv written without the field
            self.typed(payload)
            (directory / "pairs.json").write_text(
                json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            result = validate(directory)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("field 'entity_type'", result.stderr)

    def test_entity_type_verdict_line_malformed(self):
        self.check(self.typed, "expected wrong<TAB>right<TAB>entity_type",
                   entity_review="변합기\t변압기\n")

    def test_entity_type_verdict_unknown_value(self):
        self.check(self.typed, "entity_type='sector' not in",
                   entity_review="변합기\t변압기\tsector\twhy\n")

    def test_entity_type_verdict_duplicated(self):
        self.check(self.typed, "duplicate verdict",
                   entity_review="변합기\t변압기\tindustry\twhy\n"
                                 "변합기\t변압기\tindustry\twhy\n")

    def test_entity_type_verdict_names_absent_pair(self):
        self.check_warns(self.typed, "not in this snapshot",
                         entity_review="없는말\t없는말들\tindustry\twithdrawn upstream\n")


def load_exporter():
    """scripts/export_pairs.py without the upstream pipeline it imports at load.

    The derivation under test is pure; the stubs only satisfy the module-level
    imports, which need a database and a registry this test does not have.
    """
    import importlib.util
    stubs = {name: types.ModuleType(name) for name in (
        "pipeline", "pipeline.correction_cycle", "pipeline.correction_store",
        "pipeline.registry")}
    stubs["pipeline.correction_cycle"].verified_kind = None
    stubs["pipeline.correction_store"].load_dictionary_rows = None
    stubs["pipeline.registry"].get_registry = None
    with mock.patch.dict(sys.modules, stubs):
        spec = importlib.util.spec_from_file_location(
            "export_pairs", REPO / "scripts" / "export_pairs.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


class EntityTypeDerivationTests(unittest.TestCase):
    """SCHEMA.md → entity_type: verdict file, then category, then registry."""

    def setUp(self):
        self.of = load_exporter().entity_type_of

    def pair(self, **fields) -> dict:
        return {"wrong": "오라늄", "right": "우라늄", "category": "stock",
                "ticker": None, "market": None, **fields}

    def test_verdict_beats_the_registry(self):
        """The registry maps 우라늄 to a miner's ticker; the verdict says commodity."""
        pair = self.pair(ticker="CCJ", market="NYSE")
        self.assertEqual(self.of(pair, {}), "listed_company")
        self.assertEqual(self.of(pair, {("오라늄", "우라늄"): "industry"}), "industry")

    def test_verdict_beats_category(self):
        self.assertEqual(self.of(self.pair(category="general"),
                                 {("오라늄", "우라늄"): "metric"}), "metric")

    def test_caret_ticker_is_an_index(self):
        self.assertEqual(self.of(self.pair(ticker="^KS11", market="KOSPI"), {}), "index")

    def test_unknown_market_is_a_private_company(self):
        self.assertEqual(self.of(self.pair(ticker="OPENAI", market="UNKNOWN"), {}),
                         "private_company")

    def test_listed_markets(self):
        for market in ("KOSPI", "KOSDAQ", "NASDAQ", "NYSE", "AMEX"):
            self.assertEqual(self.of(self.pair(ticker="X", market=market), {}),
                             "listed_company", market)

    def test_number_and_general_carry_over(self):
        self.assertEqual(self.of(self.pair(category="number"), {}), "number")
        self.assertEqual(self.of(self.pair(category="general"), {}), "general")

    def test_everything_else_is_unclassified(self):
        self.assertIsNone(self.of(self.pair(category="term"), {}))
        self.assertIsNone(self.of(self.pair(category="other"), {}))
        self.assertIsNone(self.of(self.pair(), {}))  # stock, registry miss
        self.assertIsNone(self.of(self.pair(ticker="X", market="MARS"), {}))


class CorpusCoverageTests(unittest.TestCase):
    """The gate in refresh_snapshot, which needs the published snapshot to compare."""

    def setUp(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "refresh_snapshot", REPO / "scripts" / "refresh_snapshot.py")
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        published = json.loads((REPO / "data" / "pairs.json").read_text(encoding="utf-8"))
        self.published = (published.get("corpus") or {}).get("scanned_videos") or 0

    def candidate(self, videos: int, tmp: str) -> Path:
        directory = Path(tmp)
        (directory / "pairs.json").write_text(
            json.dumps({"corpus": {"scanned_videos": videos}}), encoding="utf-8")
        return directory

    def test_growth_is_fine(self):
        with tempfile.TemporaryDirectory() as tmp:
            summary = self.module.check_corpus_coverage(
                self.candidate(self.published + 10, tmp), write=True)
        self.assertIn("ok", summary)

    def test_zero_videos_stops_the_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(SystemExit):
                self.module.check_corpus_coverage(self.candidate(0, tmp), write=True)

    def test_any_shrink_stops_the_write(self):
        """A cumulative corpus cannot shrink; a small drop means a different tree."""
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(SystemExit):
                self.module.check_corpus_coverage(
                    self.candidate(self.published - 1, tmp), write=True)

    def test_dry_run_reports_instead_of_exiting(self):
        with tempfile.TemporaryDirectory() as tmp:
            summary = self.module.check_corpus_coverage(self.candidate(0, tmp), write=False)
        self.assertIn("FAILED", summary)


class WeeklyDiffTests(unittest.TestCase):
    """What makes the weekly run say "changed" — and so send a Telegram alert."""

    def setUp(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "refresh_snapshot", REPO / "scripts" / "refresh_snapshot.py")
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        published = json.loads((REPO / "data" / "pairs.json").read_text(encoding="utf-8"))
        self.pair = published["pairs"][0]
        self.key = (self.pair["wrong"], self.pair["right"])

    def test_every_count_field_is_frequency(self):
        """A count added to the schema but not here alerts every week (2026-09)."""
        counts = {f for f in self.pair if f.endswith("_count")}
        self.assertLessEqual(counts, self.module.FREQUENCY_FIELDS)

    def test_count_growth_is_drift_not_change(self):
        grown = {f: (v or 0) + 1 for f, v in self.pair.items() if f.endswith("_count")}
        diff = self.module.diff_pairs({self.key: self.pair}, {self.key: {**self.pair, **grown}})
        self.assertEqual(diff["meta_changed"], [])
        self.assertEqual(diff["freq_changed"], [self.key])

    def test_category_change_is_change(self):
        moved = {**self.pair, "category": self.pair["category"] + "-moved"}
        diff = self.module.diff_pairs({self.key: self.pair}, {self.key: moved})
        self.assertEqual(diff["meta_changed"], [(self.key, ["category"])])

    def test_entity_type_arrival_is_change(self):
        """The first export with the field reports it on every pair, like category."""
        typed = {**self.pair, "entity_type": "industry"}
        diff = self.module.diff_pairs({self.key: self.pair}, {self.key: typed})
        self.assertEqual(diff["meta_changed"], [(self.key, ["entity_type"])])


class CounterexampleSignalTests(unittest.TestCase):
    """The weekly sweep's two shapes, on a corpus small enough to read."""

    def counts(self, lines: list[str], pairs: list[tuple[str, str]]) -> dict:
        sys.path.insert(0, str(REPO / "scripts"))
        from counterexample_scan import risk_counts
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "v1"
            video.mkdir()
            (video / "transcript_labeled.json").write_text(
                json.dumps([{"text": t} for t in lines], ensure_ascii=False),
                encoding="utf-8")
            return risk_counts(Path(tmp), pairs)

    def test_spanning_match_is_flagged(self):
        row = self.counts(["보험 업정 강세", "산업 정책 발표"], [("업정", "업종")])["업정"]
        self.assertEqual((row["matches"], row["spanning"], row["already"]), (2, 1, 0))
        self.assertTrue(row["flag"])

    def test_already_correct_text_is_flagged(self):
        row = self.counts(["근원 PC 둔화", "근원 PCE 상승"],
                          [("근원 PC", "근원 PCE")])["근원 PC"]
        self.assertEqual((row["matches"], row["spanning"], row["already"]), (2, 0, 1))
        self.assertTrue(row["flag"])

    def test_key_own_space_is_not_spanning(self):
        row = self.counts(["삼성자 SK 하이닉스 동반 상승"] * 20,
                          [("삼성자 SK 하이닉스", "삼성전자 SK하이닉스")])["삼성자 SK 하이닉스"]
        self.assertEqual((row["matches"], row["spanning"]), (20, 0))
        self.assertFalse(row["flag"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
