#!/usr/bin/env python3
"""Replay exact reconciliation binaries against a seeded database and restored copy."""

import argparse
import contextlib
import json
import os
import platform
import resource
import secrets
import subprocess as sp
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
IMAGE = "mcr.microsoft.com/mssql/server@sha256:fc010e5c955453eabc4a24d2f304103e26176fe89796b564f039c45e77a8ebc1"
FTS_IMAGE = "ticketdesk/td-sql:2022-fts-16.0.4262.2"
SEED = Path("tools/Seed/TicketDesk.Seed.Cli")
DB = Path("src/modern/TicketDesk.Database")
TEST = Path("src/modern/tests/TicketDesk.Database.Tests")


def output(*args, **kw):
    return sp.check_output(args, text=True, **kw).strip()


def compile_tree(out, rev):
    sha = output("git", "rev-parse", "--verify", rev + "^{commit}")
    tree = out / sha
    tree.mkdir()
    with sp.Popen(["git", "archive", sha], stdout=sp.PIPE) as archive:
        sp.run(["tar", "-xC", tree], stdin=archive.stdout, check=True)
        if archive.wait():
            raise RuntimeError("git archive")
    for project in (SEED, DB):
        sp.run(["dotnet", "build", project, "-c", "Release"], cwd=tree, check=True)
    return tree


@contextlib.contextmanager
def database(cpus, image=IMAGE):
    password = "S!q2" + secrets.token_hex(24)
    cid = output(
        "docker",
        "run",
        "--rm",
        "-d",
        "--label",
        "suite=ticketdesk-reconcile",
        "-p",
        "127.0.0.1::1433",
        "--cpuset-cpus",
        cpus,
        "-e",
        "ACCEPT_EULA=Y",
        "-e",
        "MSSQL_PID=Developer",
        "-e",
        "MSSQL_SA_PASSWORD",
        image,
        env={**os.environ, "MSSQL_SA_PASSWORD": password},
    )
    try:

        def sql(stmt):
            cmd = (
                'export SQLCMDPASSWORD="$MSSQL_SA_PASSWORD"; '
                "/opt/mssql-tools18/bin/sqlcmd -C -S localhost -U sa -b -W -h-1 -s, -l 2"
            )
            return output(
                "docker",
                "exec",
                "-i",
                cid,
                "bash",
                "-c",
                cmd,
                input="SET NOCOUNT ON;\n" + stmt + "\nGO\n",
            )

        for i in range(60):
            try:
                if sql("SELECT 1") == "1":
                    break
            except sp.CalledProcessError:
                pass
            time.sleep(1)
        else:
            raise TimeoutError("SQL Server startup failed")
        port = output("docker", "port", cid, "1433/tcp").rsplit(":", 1)[1]
        prefix = f"Server=127.0.0.1,{port};User ID=sa;Password={password};TrustServerCertificate=True;Database="
        env = dict(
            os.environ,
            TD_SEED_USER_PASSWORD="U!f8" + secrets.token_hex(20),
            TD_SQL_CONN=prefix + "ReconSource",
            TD_DB_SOURCE=prefix + "ReconSource",
            TD_DB_TARGET=prefix + "ReconTarget",
            TD_SQL_TEST_CONN=prefix + "master",
        )
        yield sql, env, output("docker", "inspect", "--format", "{{.Image}}", cid)
    finally:
        sp.run(["docker", "rm", "-f", cid], check=True)


def prepare(tree, sql, env, scale):
    seed = tree / SEED / "bin/Release/net10.0/td-seed.dll"
    for args in (
        ["schema", "--create-database"],
        ["run", "--scale", scale, "--seed", "42"],
    ):
        sp.run(["dotnet", seed, *args], check=True, env=env, cwd=tree)
    sql(
        "BACKUP DATABASE ReconSource TO DISK='/var/opt/mssql/data/recon.bak' WITH CHECKSUM"
    )
    data, log = sql(
        "SELECT name FROM sys.master_files WHERE database_id=DB_ID('ReconSource') ORDER BY type"
    ).splitlines()
    sql(f"""RESTORE DATABASE ReconTarget FROM DISK='/var/opt/mssql/data/recon.bak' WITH CHECKSUM,
            MOVE '{data}' TO '/var/opt/mssql/data/recon2.mdf',
            MOVE '{log}' TO '/var/opt/mssql/data/recon2.ldf'""")


def stats(sql):
    # Cumulative SQL CPU for this disposable server. Compare consecutive snapshots.
    raw = sql("""SELECT SUM(total_worker_time),
         SUM(IIF(t.text LIKE 'SELECT HASHBYTES(%', total_worker_time,0)),
         SUM(IIF(t.text LIKE 'SELECT HASHBYTES(%', total_elapsed_time,0)),
         SUM(IIF(t.text LIKE 'SELECT HASHBYTES(%', total_logical_reads,0)),
         SUM(IIF(t.text LIKE 'SELECT HASHBYTES(%', execution_count,0))
         FROM sys.dm_exec_query_stats s CROSS APPLY sys.dm_exec_sql_text(s.sql_handle) t""")
    return [int(x) for x in raw.split(",")]


def run(out, label, tree, sql, env, expected):
    path = out / (label + "-" + tree.name + ".json")
    binary = tree / DB / "bin/Release/net10.0/td-db.dll"
    before = stats(sql)

    def cpu():
        u = resource.getrusage(resource.RUSAGE_CHILDREN)
        return u.ru_utime + u.ru_stime

    used = cpu()
    start = time.perf_counter()
    sp.run(
        ["dotnet", binary, "reconcile", "--json", path, "--parallel", "4"],
        env=env,
        cwd=tree,
        stdout=sp.DEVNULL,
        check=True,
    )
    elapsed = time.perf_counter() - start
    delta = cpu() - used
    profile = [a - b for a, b in zip(stats(sql), before)]
    report = json.loads(path.read_text())
    if not report["Match"]:
        raise ValueError(path)
    for row in report["Tables"]:
        for side in ("Source", "Target"):
            del row[side]["Seconds"]
    if expected and expected != report["Tables"]:
        raise ValueError("reconciled hashes, counts or coverage changed")
    metrics = dict(
        rev=tree.name,
        label=label,
        cli_ms=elapsed * 1000,
        client_cpu_ms=delta * 1000,
        reconcile_ms=report["Seconds"] * 1000,
        sql_us=profile[0],
        hash_cpu_us=profile[1],
        hash_elapsed_us=profile[2],
        reads=profile[3],
        hash_calls=profile[4],
    )
    if metrics["hash_calls"] != 2 * len(report["Tables"]) or min(profile) < 0:
        raise RuntimeError("incomplete SQL plan statistics")
    print(json.dumps(metrics), flush=True)
    with (out / "observations.jsonl").open("a") as f:
        print(json.dumps(metrics), file=f)
    return report["Tables"]


def main():
    os.chdir(ROOT)
    p = argparse.ArgumentParser()
    p.add_argument("out", type=Path)
    p.add_argument("revisions", nargs="+")
    p.add_argument("--pairs", type=int, default=20)
    p.add_argument("--cpus", default="8-13")
    p.add_argument("--scale", choices=["S", "M", "L"], default="S")
    p.add_argument("--tests", action="store_true")
    a = p.parse_args()
    out = a.out.resolve()
    out.mkdir(mode=0o700)
    arms = [compile_tree(out, r) for r in a.revisions]
    with database(a.cpus) as (sql, env, image):
        print(
            image,
            platform.release(),
            output("dotnet", "--version"),
            sql("SELECT SERVERPROPERTY('ProductVersion')"),
            flush=True,
        )
        prepare(arms[0], sql, env, a.scale)
        expected = None
        for i in range(-1, a.pairs):
            for tree in arms[:: -1 if i >= 0 and i % 2 else 1]:
                expected = run(
                    out, "warm" if i < 0 else str(i), tree, sql, env, expected
                )
        # Change a single character in the restored copy after the timed runs.
        sql("UPDATE TOP(1) ReconTarget.dbo.Tickets SET Title=STUFF(Title,1,1,N'#')")
        for tree in arms:
            report = out / ("fault-" + tree.name + ".json")
            r = sp.run(
                [
                    "dotnet",
                    tree / DB / "bin/Release/net10.0/td-db.dll",
                    "reconcile",
                    "--json",
                    report,
                    "--parallel",
                    "4",
                ],
                env=env,
                cwd=tree,
                stdout=sp.DEVNULL,
            )
            mismatches = [
                t["Table"]
                for t in json.loads(report.read_text())["Tables"]
                if not t["Match"]
            ]
            if not r.returncode or mismatches != ["dbo.Tickets"]:
                raise RuntimeError(("missed or misattributed corruption", mismatches))
    if a.tests:
        with database(a.cpus, FTS_IMAGE) as (_, env, _):
            sp.run(
                ["dotnet", "test", "--project", TEST, "-c", "Release"],
                env=env,
                cwd=arms[-1],
                check=True,
            )


if __name__ == "__main__":
    main()
