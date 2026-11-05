#!/usr/bin/env python3
"""Combine N scored runs of one system into a mean-and-spread summary.

    python3 benchmark/aggregate_runs.py --name llm-claude-opus-5-cli \
        benchmark/results/llm-claude-opus-5-cli-run*.json

Written because the reproducibility rules require reporting a spread, and a
rule that has no tool behind it becomes a rule people skip. Deterministic
systems (the dictionary baselines) do not need this - a single run is the
whole distribution. LLM rows do.

Pure stdlib. `spread` is the population standard deviation across runs, and
`min`/`max` are reported too: with N=3 the standard deviation is a weak
estimate, and the range is the honest thing to also show.

Per-entity_type slices (SCHEMA.md → entity_type) need per-item outcomes. They
come from `--pred` (the runs' prediction files, rescored here against `--eval`,
in the same order as the results) or from results scored with `score.py
--full`. Each slice's net score gets a 95% bootstrap CI: the resample unit is
the pair - its error and clean items move together, so resampling items one
by one would pretend they are independent and narrow the interval - and it is
paired, the same resample applied to every run before averaging them.

    python3 benchmark/aggregate_runs.py --name llm-claude-opus-5-cli \
        benchmark/results/llm-claude-opus-5-cli-run*.json \
        --pred benchmark/results/predictions/llm-claude-opus-5-cli-run*.json
"""

from __future__ import annotations

import argparse
import json
import random
import statistics
from pathlib import Path

import score as scorer

# Metrics worth summarising. Counts and rates both, because a rate hides how
# many items moved when the denominators are this small.
METRICS = ("recall", "over_correction_rate", "precision_proxy", "net_score")
COUNTS = ("fixed", "missed", "mangled", "missing_predictions")


def summarise(values: list[float]) -> dict:
    return {
        "mean": round(statistics.fmean(values), 4),
        "spread": round(statistics.pstdev(values), 4) if len(values) > 1 else 0.0,
        "min": round(min(values), 4),
        "max": round(max(values), 4),
        "runs": len(values),
    }


# Bootstrap settings, fixed so the same inputs always print the same interval.
# 1,000 resamples is the usual floor for a percentile interval (Efron &
# Tibshirani 1993; Koehn 2004 uses the same for MT significance) and keeps the
# run to seconds in pure Python.
BOOTSTRAP_RESAMPLES = 1000
BOOTSTRAP_SEED = 20261105
# Slices smaller than this many pairs print "n<20, no CI" instead of a number.
# The resample unit is the pair, and a percentile bootstrap over few clusters
# under-covers badly (Cameron, Gelbach & Miller 2008 find trouble well into
# the tens of clusters); below 20 pairs one pair also moves the slice by more
# than five points. A number that cannot carry an interval is not printed.
MIN_SLICE_PAIRS = 20


def item_slices(items: list[dict]) -> dict[str, dict[str, str]]:
    """id -> (slice, cluster). Traps are their own cluster; nothing shares them."""
    return {
        item["id"]: {
            "slice": scorer.entity_type_key(item),
            "cluster": (f"{item['wrong']}\t{item['right']}"
                        if item.get("wrong") is not None else item["id"]),
        }
        for item in items
    }


def item_contribution(row: dict) -> tuple[int, int]:
    """(net numerator, net denominator) for one per_item row, as score.py counts them."""
    if row["outcome"] in ("fixed", "missed", "mangled"):
        return (row["outcome"] == "fixed") - bool(row["context_damage"]), 1
    return -(row["outcome"] == "over_corrected"), 0


def slice_bootstrap(runs: list[list[dict]], slices: dict[str, dict[str, str]],
                    resamples: int = BOOTSTRAP_RESAMPLES,
                    seed: int = BOOTSTRAP_SEED) -> dict[str, dict]:
    """Net score per entity_type slice, mean over runs, with a paired 95% CI.

    `runs` is one per_item list per run. Every run is resampled with the same
    clusters, so the interval reflects which pairs the benchmark happens to
    hold rather than run-to-run noise, which `spread` already reports.
    """
    # slice -> cluster -> per-run [numerator, denominator]
    table: dict[str, dict[str, list[list[int]]]] = {}
    for r, rows in enumerate(runs):
        for row in rows:
            where = slices.get(row["id"])
            if where is None:
                continue  # an item the eval set no longer has
            cell = table.setdefault(where["slice"], {}).setdefault(
                where["cluster"], [[0, 0] for _ in runs])
            num, den = item_contribution(row)
            cell[r][0] += num
            cell[r][1] += den

    rng = random.Random(seed)
    out: dict[str, dict] = {}
    for name in sorted(table, key=lambda n: (
            scorer.ENTITY_TYPES.index(n) if n in scorer.ENTITY_TYPES else 99, n)):
        clusters = [table[name][c] for c in sorted(table[name])]
        errors = sum(cell[0][1] for cell in clusters)
        entry: dict = {"pairs": len(clusters), "error_items": errors,
                       "net_score": None, "ci95": None}
        out[name] = entry
        if not errors:
            entry["note"] = "no error items"
            continue
        if len(clusters) < MIN_SLICE_PAIRS:
            entry["note"] = f"n<{MIN_SLICE_PAIRS}, no CI"
            continue

        def mean_net(sample: list[list[list[int]]]) -> float | None:
            nets = []
            for r in range(len(runs)):
                den = sum(cell[r][1] for cell in sample)
                if not den:
                    return None
                nets.append(sum(cell[r][0] for cell in sample) / den)
            return statistics.fmean(nets)

        entry["net_score"] = round(mean_net(clusters), 4)
        stats = []
        for _ in range(resamples):
            value = mean_net([clusters[rng.randrange(len(clusters))]
                              for _ in clusters])
            if value is not None:
                stats.append(value)
        stats.sort()
        entry["ci95"] = [round(stats[int(0.025 * (len(stats) - 1))], 4),
                         round(stats[int(0.975 * (len(stats) - 1))], 4)]
    return out


def per_item_runs(loaded: list[dict], preds: list[Path] | None,
                  items: list[dict]) -> list[list[dict]] | None:
    if preds:
        return [scorer.score(items, scorer.load_predictions(p))["per_item"] for p in preds]
    if all(r.get("per_item") for r in loaded):
        return [r["per_item"] for r in loaded]
    return None


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("results", nargs="+", type=Path, help="scored result JSONs, one per run")
    ap.add_argument("--name", default=None, help="system label for the summary")
    ap.add_argument("--out", type=Path, default=None)
    ap.add_argument("--eval", type=Path, default=scorer.DEFAULT_EVAL, dest="eval_path",
                    help="eval set that labels items with entity_type")
    ap.add_argument("--pred", type=Path, nargs="+", default=None,
                    help="prediction files, one per result and in the same order, "
                         "for the per-entity_type slices")
    args = ap.parse_args()
    if args.pred and len(args.pred) != len(args.results):
        ap.error(f"{len(args.pred)} --pred file(s) for {len(args.results)} result(s)")

    loaded = [json.loads(p.read_text(encoding="utf-8")) for p in args.results]
    name = args.name or loaded[0].get("system") or "system"

    summary = {
        "system": name,
        "runs": len(loaded),
        "run_files": [str(p) for p in args.results],
        "metrics": {m: summarise([r[m] for r in loaded]) for m in METRICS},
        "counts": {c: summarise([float(r[c]) for c in [c] for r in loaded]) for c in COUNTS},
        "over_corrections": summarise([float(r["over_corrections"]["total"]) for r in loaded]),
    }

    items = json.loads(args.eval_path.read_text(encoding="utf-8"))["items"]
    runs = per_item_runs(loaded, args.pred, items)
    if runs is not None:
        summary["by_entity_type"] = slice_bootstrap(runs, item_slices(items))
        summary["bootstrap"] = {
            "resamples": BOOTSTRAP_RESAMPLES, "seed": BOOTSTRAP_SEED, "unit": "pair",
            "paired_across_runs": True, "interval": "percentile 95%",
            "min_slice_pairs": MIN_SLICE_PAIRS,
        }

    print(f"# {name} ({len(loaded)} runs)\n")
    for metric, s in summary["metrics"].items():
        print(f"  {metric:22} {s['mean']:.4f}  ±{s['spread']:.4f}  "
              f"[{s['min']:.4f}, {s['max']:.4f}]")
    print()
    for count, s in summary["counts"].items():
        print(f"  {count:22} {s['mean']:.1f}  ±{s['spread']:.1f}  [{s['min']:.0f}, {s['max']:.0f}]")
    oc = summary["over_corrections"]
    print(f"  {'over_corrections':22} {oc['mean']:.1f}  ±{oc['spread']:.1f} "
          f"[{oc['min']:.0f}, {oc['max']:.0f}]")

    if "by_entity_type" in summary:
        print(f"\n  net score by entity_type (paired bootstrap over pairs, "
              f"{BOOTSTRAP_RESAMPLES} resamples, seed {BOOTSTRAP_SEED})")
        for name, e in summary["by_entity_type"].items():
            if e["ci95"] is None:
                value = e.get("note", "")
            else:
                value = (f"{e['net_score'] * 100:6.1f}%  "
                         f"[{e['ci95'][0] * 100:.1f}, {e['ci95'][1] * 100:.1f}]")
            print(f"  {name:<16} {e['pairs']:4} pairs {e['error_items']:5} err  {value}")
    else:
        print("\n  (no per-entity_type slices: pass --pred, or score runs with --full)")

    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(summary, ensure_ascii=False, indent=1) + "\n",
                            encoding="utf-8")
        print(f"\n-> {args.out}")


if __name__ == "__main__":
    main()
