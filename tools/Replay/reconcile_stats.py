"""Print nearest-rank end-to-end latency, throughput and SQL CPU for each arm."""

import itertools
import json
import math
import statistics as st
import sys
from pathlib import Path


def summary(rows):
    arms = {}
    for row in rows:
        if row["label"] == "warm":
            continue
        arms.setdefault(row["rev"], {})[row["label"]] = row
    for sha, trials in arms.items():
        all_ms = sorted(r["cli_ms"] for r in trials.values())
        print(
            sha,
            [
                round(all_ms[math.ceil(len(all_ms) * p / 1000) - 1], 3)
                for p in [500, 950, 990, 999]
            ],
        )
        print(
            "wall SD ms", st.stdev(all_ms), "reconciliations/s", 1000 / st.mean(all_ms)
        )
        for key in (
            "client_cpu_ms",
            "reconcile_ms",
            "reads",
            "hash_calls",
            "hash_cpu_us",
            "sql_us",
        ):
            print(key, st.median(r[key] for r in trials.values()))
        print(
            "hash share of SQL CPU",
            sum(r["hash_cpu_us"] for r in trials.values())
            / sum(r["sql_us"] for r in trials.values()),
        )
    for (before, a), (after, b) in itertools.combinations(arms.items(), 2):
        print(before[:7], after[:7])
        if a.keys() != b.keys():
            raise RuntimeError("incomplete pairs")
        for key in ["cli_ms", "hash_cpu_us"]:
            d = [100 * (1 - b[i][key] / a[i][key]) for i in a]
            wins = sum(v > 0 for v in d)
            n = sum(v != 0 for v in d)
            p = min(
                1,
                2 * sum(math.comb(n, i) for i in range(min(wins, n - wins) + 1)) / 2**n,
            )
            print(
                key,
                "reduction %, median",
                st.median(d),
                "SD",
                st.stdev(d),
                "wins",
                wins,
                "/",
                len(d),
                "two-sided sign p",
                p,
            )


if __name__ == "__main__":
    summary(map(json.loads, Path(sys.argv[1]).read_text().splitlines()))
