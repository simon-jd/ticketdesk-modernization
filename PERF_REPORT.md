# Measuring migration reconciliation

The acceptance check compares the migrated database with its source in primary-key order. The timing covers process startup, connections, schema discovery, every row signature, table digests and the JSON file. Each trial used the same 19 tables and 186,981 rows per database. This measures the migration tool. It excludes import time, interactive ticket searches and WAN latency.

## What changed

* The previous CLI is at `a323c0c4e42a371354b89298e45833820f7b68ef`. The measured reference `e71558b96207c4a6d7215942041897ed38c20f3d` adds the replay harness and the same audited .NET package pins as every candidate. Reconciliation logic is unchanged in that revision.
* SQL Server query statistics attributed 99.78% of observed query CPU to the 38 row-signature statements in the first paired series. Both sides did 7,534 combined logical reads per trial. CPU time sums concurrently active workers. It can exceed the elapsed time of the command.
* The original expression promoted every value to `nvarchar(max)` before length-prefixing it. Revision `226f268d90049ae69392a80492b188027988c023` uses proven finite sizes for scalar and short Unicode conversions. The row stays unbounded. In 20 alternating pairs, complete command P50 dropped from 2,457.98 to 1,773.76 ms, P95 from 2,838.49 to 2,099.62 ms, and the median paired SQL CPU reduction was 24.32%. Every pair improved on both measures. [First series](docs/evidence/reconcile/column-bounds.jsonl)
* The next experiment `879de1667e159d3e8368513a14ee21adb02f5d5b` also bounds the outer concatenation when the sum of the maximum field widths and length prefixes fits in 4,000 UTF-16 code units. Wide and unknown payloads still require large-value handling. Schema differences disable the optimization so a narrower source cannot hide target data.

## Three-way replay

Twenty rounds ran in A/B/C then C/B/A order after one excluded warm run per binary. The values below come from this second series alone. [Per-run evidence](docs/evidence/reconcile/inline.jsonl)

| Revision | P50 ms | P95 ms | P99 ms | P99.9 ms | Checks/s | SQL signature CPU ms | Client CPU ms | Wall SD ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| e71558b | 2,720.62 | 3,693.60 | 3,975.49 | 3,975.49 | 0.3557 | 5,886.04 | 1,632.83 | 526.30 |
| 226f268 | 2,333.43 | 2,838.50 | 3,151.09 | 3,151.09 | 0.4346 | 4,215.37 | 1,665.85 | 389.11 |
| 879de16 | 1,872.22 | 2,268.95 | 2,282.52 | 2,282.52 | 0.5284 | 3,689.49 | 1,565.90 | 258.37 |

The final revision reduced P50 by 31.2%, P95 by 38.6% and median SQL signature CPU by 37.3%. Throughput increased 48.6%. All 20 matched commands finished sooner than the reference, with a median paired reduction of 32.53% and sample SD 13.27 percentage points. Relative to column bounds alone, the final change improved wall time in 15/20 and SQL CPU in 17/20 rounds (two-sided exact sign p = 0.041 and 0.0026). CPU columns are medians. Checks/s uses total completed reconciliations divided by total timed seconds. Nearest-rank P99 and P99.9 both select the maximum of only 20 trials.

The database ran serially with our other database benchmarks while unrelated jobs were active. Host one-minute load average was 33.07 at the start. Thermal throttling was reported on this host. Comparing the first ten rounds with the last ten, median wall time rose from 2,594 to 2,865 ms for the reference and from 1,798 to 1,994 ms for the final arm. Every observation, including outliers, is retained. SQL CPU comes from deltas in the query plan statistics of a fresh test container. The harness checks for all 38 signature executions per run.

## Coverage and limits

The seeder used scale S, seed 42 and 250 users. It produced 10,000 tickets, 45,649 events and 95,999 notification rows. A checksummed SQL backup and restore created the second database, including generated role identifiers. Fresh runs may generate different identifiers. Within each series, every arm saw the identical restored snapshot. No table exclusions were supplied. Existing rowversion exclusions stayed in the report.

The harness fails on differences in table coverage, column lists, counts, digests or errors between arms. A deliberately modified ticket after measurement had to fail on exactly `dbo.Tickets`. The database suite passed 106 tests with no skips. Tests cover matching prefixes beyond 4,000 characters, NULL versus empty, offsets, wide strings, Unicode and numeric extremes. SQL Server 2022 CU25 raised error 8115 on a negative style-3 float converted to `nvarchar(max)`. Its independent expected value now verifies the sign and all digits on the bounded path. Long text and binary content still travel through the unbounded SQL expression. Each row still sends a 32-byte digest to the client.

## Reproduce

Use Linux, Docker, Python 3, the .NET 10 SDK and a full clone. SQL Server Developer runs on disposable loopback ports. The script accepts the SQL Server license in the test containers. The full database suite uses a separate image with Full-Text Search. Build that image once with `ops/dev/td-sql.sh build-image`.

```bash
export DOTNET_PROCESSOR_COUNT=2
taskset -c 14,15 python3 tools/Replay/reconcile.py ../reconciliation e71558b 226f268 879de16 --pairs 20 --tests
python3 tools/Replay/reconcile_stats.py ../reconciliation/observations.jsonl
```

Use only `e71558b 226f268` for the first series. Each output directory must be new. SQL Server used CPUs 8–13. The client used 14–15 and four table workers, each comparing source and target concurrently. All binaries used Release builds with SDK 10.0.403 and runtime 10.0.14. The SQL Server image is pinned by digest in the harness, version 16.0.4262.2. The shared host ran Ubuntu 26.04.1, kernel 7.0.0-48-generic, on an Intel Core i9-13900K with 123 GiB visible RAM. Concurrent unrelated workloads affect the tails.
