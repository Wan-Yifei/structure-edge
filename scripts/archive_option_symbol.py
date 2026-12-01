"""Copy one underlying's option history out of db/option_ticks.db.

WHY THIS EXISTS
---------------
`OptionTickStore.prune` deletes by TIMESTAMP ONLY. It walks
`option_tick_store._RETENTION` and, for each table given a window, runs

    DELETE FROM <table> WHERE <age column> < ?

Today that is option_ticks and option_greeks, both at 60 days by `ts`;
the other six tables are classified Retention(None) and never pruned.

There is no underlying in any of those statements, and any running
collector calls prune() on shutdown. So dropping a symbol from
`option_window.codes` does NOT preserve what it already collected -- the
collectors that are still running delete it on the symbol's behalf, sixty
days later, with nothing said.

Read the windows out of `_RETENTION` rather than from this paragraph: it
is a map now, and a table added to it later will not announce itself here.

That matters because option tape cannot be re-collected. get_rt_ticker
returns at most 1000 prints per contract, so a session that was not
recorded live is gone. The same sentence that justified collecting it is
the reason archiving it is not optional.

This copies, and never deletes. The source database is opened read-only,
so a running collector cannot be disturbed and nothing here can lose data
if it goes wrong halfway.

USAGE
    uv run scripts/archive_option_symbol.py --code US.SOXL            # dry run
    uv run scripts/archive_option_symbol.py --code US.SOXL --write

WHAT TRAVELS
    option_ticks, option_greeks   the tape and the greeks. THESE are the
                                  two tables prune() is given a window for;
                                  everything else is copied for
                                  completeness, not rescue.
    option_contracts              so a bare contract code stays readable
    option_candidates             scores and ranks at pick time
    option_band_volume            what each candidate really traded
    option_coverage               our volume against the feed's
    option_subscription_check     asked vs listed, per session
    option_subscriptions          which contracts were held, per session

The scoring tables travel because an archive holding the tape but not the
selection that produced it cannot answer why a contract is missing -- and
"why is this contract absent" is the question an archive gets asked.
"""

from __future__ import annotations

import argparse
import pathlib
import sqlite3
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
DEFAULT_SRC = ROOT / "db" / "option_ticks.db"

#: Tables whose rows name a CONTRACT, reachable only by joining something
#: that knows the underlying. Note option_band_volume and option_coverage
#: are here and not below: both are keyed by contract code despite being
#: per-session summaries, which is easy to get wrong and fails loudly
#: ("no such column: underlying") rather than silently.
_BY_CODE = ("option_ticks", "option_greeks", "option_subscriptions",
            "option_band_volume", "option_coverage")
#: Tables that carry `underlying` directly.
_BY_UNDERLYING = ("option_contracts", "option_candidates",
                  "option_subscription_check")

# TWO KEYS, UNIONED, AND THE SECOND ONE IS NOT OPTIONAL.
#
# The first version of this filtered the by-code tables through
# option_contracts alone, which holds only contracts that WON A SLOT and
# were subscribed -- 477 rows in the whole database. option_band_volume
# writes a row for every SCORED CANDIDATE, about 2,300 a round, so 86% of
# its rows have no option_contracts row at all.
#
# Measured on the archive that filter produced: SOXL kept 520 of 1,296
# band_volume rows, and of the 1,163 candidates whose volume row went
# missing, 1,163 were NOT PICKED and 0 were picked. The archive kept
# exactly the contracts we chose and dropped the ones we did not -- which
# is the self-grading denominator the candidates/band_volume pair was
# built to get rid of. An archive like that answers "how did our picks
# do" and cannot answer "what did we miss", which is the question an
# archive gets asked.
_CODE_FILTER = ("""
    (code IN (SELECT code FROM {p}option_contracts  WHERE underlying = ?)
  OR code IN (SELECT code FROM {p}option_candidates WHERE underlying = ?))
""")


def _counts(con: sqlite3.Connection, code: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for t in _BY_CODE:
        out[t] = con.execute(
            f"SELECT COUNT(*) FROM {t} WHERE " + _CODE_FILTER.format(p=""),
            (code, code)).fetchone()[0]
    for t in _BY_UNDERLYING:
        out[t] = con.execute(
            f"SELECT COUNT(*) FROM {t} WHERE underlying = ?", (code,)
        ).fetchone()[0]
    return out


def _counts_by_other_ruler(con: sqlite3.Connection, code: str) -> dict[str, int]:
    """The same counts, derived WITHOUT the filter the copy will use.

    The first archive verified clean while missing 60% of one table,
    because the expected counts and the INSERT shared a filter: when the
    filter is wrong, that check cannot fail. This asks a different
    question -- parse the underlying out of the contract code itself --
    so a disagreement means the filter is wrong rather than the copy.

    moomoo codes are <MARKET>.<SYMBOL><YYMMDD><C|P><STRIKE*1000>, so the
    underlying is the prefix up to the first digit after the dot.
    """
    market, _, symbol = code.partition(".")
    like = f"{market}.{symbol}2%"      # the symbol followed by a 20xx date
    out: dict[str, int] = {}
    for t in _BY_CODE:
        out[t] = con.execute(
            f"SELECT COUNT(*) FROM {t} WHERE code LIKE ?", (like,)
        ).fetchone()[0]
    return out


def _schema_of(con: sqlite3.Connection, table: str) -> str:
    row = con.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
        (table,)).fetchone()
    if row is None or not row[0]:
        raise SystemExit(f"{table}: no CREATE statement in the source")
    return row[0]


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--code", required=True, help="underlying, e.g. US.SOXL")
    p.add_argument("--src", default=str(DEFAULT_SRC))
    p.add_argument("--out", default=None,
                   help="defaults to db/option_ticks_<symbol>_archive.db")
    p.add_argument("--write", action="store_true",
                   help="actually write; without it this only counts")
    args = p.parse_args()

    src = pathlib.Path(args.src)
    if not src.exists():
        raise SystemExit(f"no such database: {src}")
    out = pathlib.Path(args.out) if args.out else (
        src.parent / f"option_ticks_{args.code.split('.')[-1].lower()}_archive.db")

    # Read-only, so a live collector is never blocked and this can never be
    # the thing that damages the only copy.
    con = sqlite3.connect(f"file:{src}?mode=ro", uri=True)

    counts = _counts(con, args.code)
    other = _counts_by_other_ruler(con, args.code)
    total = sum(counts.values())
    print(f"source      {src}")
    print(f"underlying  {args.code}")
    disagree = []
    for t, n in counts.items():
        alt = other.get(t)
        mark = ""
        if alt is not None and alt != n:
            mark = f"   <-- second ruler says {alt:,}"
            disagree.append((t, n, alt))
        print(f"  {t:<28}{n:>10,}{mark}")
    print(f"  {'TOTAL':<28}{total:>10,}")
    if total == 0:
        raise SystemExit(f"\nnothing to archive for {args.code}")
    if disagree:
        # Not a warning. The first archive this script produced passed
        # every count it checked while missing 60% of one table, because
        # the expected counts came from the same filter as the copy.
        raise SystemExit(
            "\nThe two rulers disagree, so one of them is wrong and the "
            "copy cannot be trusted either way. Resolve it before writing:\n"
            + "\n".join(f"  {t}: filter={n:,}  code-prefix={a:,}"
                        for t, n, a in disagree))

    if not args.write:
        print(f"\ndry run. destination would be {out}")
        print("re-run with --write to copy.")
        return

    if out.exists():
        raise SystemExit(
            f"\n{out} already exists; move it aside first. Refusing to merge "
            "into an archive whose contents this run cannot account for. "
            "NOTE a failed run leaves a half-written file behind, and ATTACH "
            "creates one for a mistyped --out, so an unexpected file here is "
            "as likely to be debris as a real archive -- look before deleting.")

    # Create the tables, then CLOSE this connection before attaching the
    # same file below. Holding a second handle open across the INSERTs
    # worked only because nothing uncommitted was pending on it; one
    # un-committed statement added here later would deadlock the copy
    # against "database is locked".
    dst = sqlite3.connect(out)
    try:
        for t in (*_BY_UNDERLYING, *_BY_CODE):
            dst.execute(_schema_of(con, t))
        dst.commit()
    finally:
        dst.close()

    # ATTACH the destination to the READ-ONLY source connection so the copy
    # is one INSERT..SELECT per table rather than a Python loop over 400k
    # rows. `mode=ro` is a property of THAT FILE, not of the connection --
    # ATTACH resolves its own filename read-write -- so writes to main are
    # still refused ("attempt to write a readonly database") while arch
    # accepts them. Verified on sqlite 3.47.1 in both delete and WAL
    # journal modes.
    con.execute("ATTACH DATABASE ? AS arch", (str(out),))
    try:
        for t in _BY_UNDERLYING:
            con.execute(
                f"INSERT INTO arch.{t} SELECT * FROM main.{t} "
                f"WHERE underlying = ?", (args.code,))
        for t in _BY_CODE:
            con.execute(
                f"INSERT INTO arch.{t} SELECT * FROM main.{t} WHERE "
                + _CODE_FILTER.format(p="main."), (args.code, args.code))
        con.commit()
    finally:
        con.execute("DETACH DATABASE arch")

    # Verify against a FRESH connection to the archive, not against the
    # rowcounts the inserts reported -- a count taken from the writer is the
    # writer answering for itself.
    chk = sqlite3.connect(f"file:{out}?mode=ro", uri=True)
    print(f"\nwrote {out}  ({out.stat().st_size / 1e6:.1f} MB)")
    bad = 0
    for t, want in counts.items():
        got = chk.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        flag = "" if got == want else "   <-- MISMATCH"
        bad += got != want
        print(f"  {t:<28}{got:>10,} of {want:,}{flag}")
    # A COUNT CHECK IS NOT ENOUGH, which is why this one exists. Counts
    # compare the copy against the same filter that made it. This compares
    # a RELATIONSHIP that has to survive: every scored candidate carries a
    # volume row, and if the archive drops the unpicked ones that ratio
    # collapses while every count still agrees. It read 100.0% in the
    # source and 39.6% in the first archive produced here.
    def _hit_rate(c, where="", params=()):
        tot = c.execute(
            f"SELECT COUNT(*) FROM option_candidates {where}", params
        ).fetchone()[0]
        hit = c.execute(
            "SELECT COUNT(*) FROM option_candidates c JOIN option_band_volume b"
            " ON b.code = c.code AND b.session = c.session "
            + (where.replace("WHERE", "WHERE") if where else ""), params
        ).fetchone()[0]
        return hit, tot

    s_hit, s_tot = _hit_rate(con, "WHERE underlying = ?", (args.code,))
    a_hit, a_tot = _hit_rate(chk)
    chk.close()
    s_pct = 100 * s_hit / s_tot if s_tot else 0.0
    a_pct = 100 * a_hit / a_tot if a_tot else 0.0
    print(f"\n  candidates carrying a volume row:"
          f"  source {s_hit:,}/{s_tot:,} ({s_pct:.1f}%)"
          f"   archive {a_hit:,}/{a_tot:,} ({a_pct:.1f}%)")
    if abs(s_pct - a_pct) > 0.05:
        bad += 1
        print("  <-- the archive lost the unpicked candidates' volume rows; "
              "it can report how our picks did but not what we missed")

    if bad:
        sys.exit(f"\n{bad} check(s) failed -- the SOURCE WAS NOT MODIFIED, so "
                 f"delete {out} and re-run once the filter is fixed")
    print("\nall checks pass. The source was NOT modified: these rows are "
          "still in option_ticks.db and prune() will remove the ticks "
          "and greeks among them 60 days after they were written.")


if __name__ == "__main__":
    main()
