"""prune() keeps the same rows it always did, and lets go of the lock.

WHY THIS EXISTS. prune() used to delete with

    DELETE ... WHERE code = ? AND rowid NOT IN (
        SELECT rowid ... WHERE code = ? ORDER BY ts DESC, rowid DESC LIMIT ?)

which makes SQLite walk every index entry for that code and probe each
one against a materialised keep-list of 1,372,680 rowids -- measured at
2.75 s for the two live codes, every 60 s, with the lock held. It now
finds the cutoff row once and deletes everything at or below it, in
chunks, taking the lock per chunk.

THE REWRITE IS ONLY SAFE IF THE KEEP-SET IS IDENTICAL, and the obvious
spelling of it is not. `LIMIT 1 OFFSET keep` lands on the FIRST row that
must go, not the last one kept, so a strict `<` spares that row and keeps
keep+1. The review that caught it brute-forced 1068 cases: `<` disagreed
on 378, `<=` on none. TestKeepSetIsUnchanged below is that check, run
against a reference copy of the old statement rather than against an
assertion about it -- the old SQL is the specification here, and the only
honest way to test "unchanged" is to run both.

WHAT IS NOT CLAIMED. This does not make prune fast. Deleting a row means
touching that row's own page; those pages are ~6.7 days old and scattered
over a 7 GB file on a spinning disk, measured at 3.3 ms/row. That floor
-- about 2.6 s of a 5 s cycle -- is paid by any spelling of the delete.
What the chunking changes is who waits for it: the push thread's worst
single wait, not the total.

TWO MUTATIONS SURVIVE THIS FILE, and they survive because they are not
observable, not because nothing is watching. Both are ORDER BY clauses
that the (code, ts) index already provides:

  * dropping `rowid DESC` from the cutoff's ORDER BY. The index's own
    implicit tiebreak IS rowid, so scanning it backwards already yields
    ts DESC, rowid DESC. Checked on a table with ties whose rowids are
    deliberately out of ts order: the two spellings pick the same cutoff
    row for every keep from 0 to past the end, 0 differences in 8.
  * dropping `ORDER BY ts` from the chunk subselect. The scan is
    ascending for the same reason, so chunks already come oldest-first.

Both clauses stay. They cost nothing, they say what the code means
without the reader having to know how SQLite picks a plan, and they are
what keeps the semantics if the index is ever changed. But a reader
should not believe a test is guarding them: none is, and none can be
while the index supplies the same order for free.
"""

import sqlite3
import threading
import time
from datetime import datetime, timedelta

import pytest

from feeds.order_book_store import OrderBookStore

T0 = datetime(2026, 12, 1, 9, 30, 0)
BIDS = [(100.0, 500), (99.5, 300)]
ASKS = [(100.5, 400)]


# ── the old statement, kept as the specification ──────────────────────────────

def _prune_the_old_way(con, code: str, keep: int) -> None:
    """Exactly what prune() ran before the cutoff rewrite.

    A copy, deliberately. Comparing the new code against a description of
    the old behaviour would be comparing it against someone's memory of
    the old behaviour -- and the off-by-one this file exists for lived
    for an afternoon inside exactly such a description.
    """
    con.execute(
        "DELETE FROM ob_snapshots WHERE code = ? AND rowid NOT IN ("
        "  SELECT rowid FROM ob_snapshots WHERE code = ?"
        "  ORDER BY ts DESC, rowid DESC LIMIT ?"
        ")",
        [code, code, keep],
    )
    con.commit()


# ── table shapes ──────────────────────────────────────────────────────────────

def _ts(i: int, *, frac: bool = True) -> str:
    t = T0 + timedelta(seconds=i)
    return t.isoformat(sep=" ") if frac else t.strftime("%Y-%m-%d %H:%M:%S")


SHAPES = {
    # The ordinary case: one row per second, ts and rowid agree.
    "distinct ts": [("US.QQQ", _ts(i)) for i in range(10)],

    # Every row on one timestamp. This is what makes rowid part of the
    # sort key: a ts-only cutoff would take all ten or none.
    "every row shares one ts": [("US.QQQ", _ts(0)) for _ in range(10)],

    # The real shape. The feed bursts several books per ~300 ms tick and
    # datetime.now() on Windows moves in ~15.6 ms steps, so ties come in
    # small runs -- see the DDL note in order_book_store.
    "ties in pairs": [("US.QQQ", _ts(i // 2)) for i in range(10)],

    # Two codes interleaved, so a tied pair is NOT adjacent by rowid.
    "two codes interleaved": [(c, _ts(i))
                              for i in range(5) for c in ("US.QQQ", "US.SOXL")],

    # The host clock free-runs and Windows steps it back every day or two
    # (-39 ms/h, measured). ts then disagrees with insertion order, which
    # is the one case where "newest by ts" and "newest by rowid" differ.
    "clock stepped backwards": ([("US.QQQ", _ts(5)), ("US.QQQ", _ts(3)),
                                 ("US.QQQ", _ts(4))]
                                + [("US.QQQ", _ts(i)) for i in range(6, 13)]),

    # isoformat() drops the fraction when microsecond is 0, so a handful
    # of stored timestamps are 19 characters and the rest are 26. They
    # compare as text; '...:05' sorts before '...:05.000001'.
    "mixed ts precision": [("US.QQQ", _ts(i, frac=(i % 3 != 0)))
                           for i in range(10)],

    # The pruned code is not the first one in the index.
    "target code sorts last": ([("US.AAA", _ts(i)) for i in range(5)]
                               + [("US.QQQ", _ts(i)) for i in range(10)]),
}


def _fresh(tmp_path, name, rows):
    store = OrderBookStore(tmp_path / name)
    for code, ts in rows:
        store._con.execute(
            "INSERT INTO ob_snapshots (code, ts, bids, asks) VALUES (?,?,?,?)",
            [code, ts, "[]", "[]"])
    store._con.commit()
    return store


def _rowids(store, code):
    return sorted(r[0] for r in store._con.execute(
        "SELECT rowid FROM ob_snapshots WHERE code = ?", [code]))


class TestKeepSetIsUnchanged:
    """The new cutoff keeps exactly the rows the old NOT IN kept."""

    @pytest.mark.parametrize("shape", sorted(SHAPES))
    def test_every_keep_from_zero_to_past_the_end(self, tmp_path, shape):
        rows = SHAPES[shape]
        code = "US.QQQ"
        n = sum(1 for c, _ in rows if c == code)
        for keep in range(0, n + 3):
            old = _fresh(tmp_path, f"old_{shape}_{keep}.db", rows)
            new = _fresh(tmp_path, f"new_{shape}_{keep}.db", rows)
            try:
                _prune_the_old_way(old._con, code, keep)
                new.prune(keep=keep, codes=[code], chunk=3)
                assert _rowids(new, code) == _rowids(old, code), (
                    f"{shape!r}, keep={keep}: cutoff kept "
                    f"{len(_rowids(new, code))} rows, the old statement kept "
                    f"{len(_rowids(old, code))}")
            finally:
                old.close()
                new.close()

    def test_a_strict_less_than_would_keep_one_row_too_many(self, tmp_path):
        """The control, and the bug this file was written for.

        Without it, the test above passes for a cutoff implementation and
        for nothing else -- it never shows that the comparison operator
        is where the difficulty is. `<` keeps keep+1.
        """
        rows = SHAPES["distinct ts"]
        store = _fresh(tmp_path, "strict.db", rows)
        try:
            cut = store._con.execute(
                "SELECT ts, rowid FROM ob_snapshots WHERE code = ? "
                "ORDER BY ts DESC, rowid DESC LIMIT 1 OFFSET ?",
                ["US.QQQ", 4]).fetchone()
            store._con.execute(
                "DELETE FROM ob_snapshots WHERE code = ? AND (ts, rowid) < (?, ?)",
                ["US.QQQ", cut[0], cut[1]])
            store._con.commit()
            assert len(_rowids(store, "US.QQQ")) == 5, (
                "if this is 4, `<` is no longer wrong and the operator in "
                "prune() is not load bearing after all")
        finally:
            store.close()


class TestBoundaries:
    """keep values the old form and the new one read differently."""

    def test_keep_zero_empties_the_code(self, tmp_path):
        """LIMIT 0 makes the old subquery empty, so NOT IN () is true for
        every row. OFFSET 0 lands on the newest row and `<=` takes it."""
        store = _fresh(tmp_path, "k0.db", SHAPES["distinct ts"])
        try:
            assert store.prune(keep=0, codes=["US.QQQ"]) == 10
            assert _rowids(store, "US.QQQ") == []
        finally:
            store.close()

    def test_a_negative_keep_deletes_nothing(self, tmp_path):
        """The two spellings disagree, so prune refuses it.

        SQLite reads LIMIT -1 as "no limit", so the old form deleted
        nothing. It reads OFFSET -1 as OFFSET 0, so the cutoff form would
        land on the newest row and `<=` would take THE WHOLE TABLE. The
        guard exists because of that disagreement; nothing calls it with
        a negative keep today.
        """
        store = _fresh(tmp_path, "kneg.db", SHAPES["distinct ts"])
        try:
            assert store.prune(keep=-1, codes=["US.QQQ"]) == 0
            assert len(_rowids(store, "US.QQQ")) == 10
        finally:
            store.close()

    def test_keep_past_the_end_deletes_nothing(self, tmp_path):
        store = _fresh(tmp_path, "kbig.db", SHAPES["distinct ts"])
        try:
            assert store.prune(keep=10_000, codes=["US.QQQ"]) == 0
            assert len(_rowids(store, "US.QQQ")) == 10
        finally:
            store.close()

    def test_ties_on_the_cutoff_are_split_by_rowid(self, tmp_path):
        """The whole reason rowid is in the sort key.

        Ten rows on five timestamps, two each. keep=5 must leave exactly
        five rows, which means cutting THROUGH a tied pair rather than
        keeping or dropping both. No test covered this before: the
        existing fixtures step ts by a whole second per row, so a tie
        never occurs and an off-by-one toward the ties would have passed
        the entire suite.
        """
        store = _fresh(tmp_path, "ties.db", SHAPES["ties in pairs"])
        try:
            assert store.prune(keep=5, codes=["US.QQQ"]) == 5
            kept = store._con.execute(
                "SELECT ts, rowid FROM ob_snapshots WHERE code = ? "
                "ORDER BY ts, rowid", ["US.QQQ"]).fetchall()
            assert len(kept) == 5
            # The split pair: one of ts(2) survives, one does not.
            at_cut = [r for r in kept if r[0] == _ts(2)]
            assert len(at_cut) == 1, f"the tied pair was not split: {kept}"
        finally:
            store.close()


class TestChunking:
    """Chunking must not change the answer, and must release the lock."""

    @pytest.mark.parametrize("chunk", [1, 2, 3, 7, 50, 10_000])
    def test_the_chunk_size_does_not_change_what_is_kept(self, tmp_path,
                                                         chunk):
        rows = SHAPES["ties in pairs"]
        store = _fresh(tmp_path, f"chunk{chunk}.db", rows)
        try:
            assert store.prune(keep=4, codes=["US.QQQ"], chunk=chunk) == 6
            assert len(_rowids(store, "US.QQQ")) == 4
        finally:
            store.close()

    @pytest.mark.parametrize("chunk", [0, -1, -1000])
    def test_a_nonsense_chunk_size_still_terminates(self, tmp_path, chunk):
        """chunk is floored at 1, and without the floor this hangs.

        The loop ends when a delete returns fewer rows than it asked for.
        At chunk=0 the DELETE matches nothing, so n=0, and `0 < 0` is
        false -- it spins forever, deleting nothing, holding and dropping
        the lock as fast as it can. The mutation removing `max(1, chunk)`
        survived the first run because no test had ever passed a chunk
        size that was not a sensible positive number.
        """
        store = _fresh(tmp_path, f"chunk_bad_{chunk}.db",
                       SHAPES["distinct ts"])
        try:
            done = []

            def run():
                done.append(store.prune(keep=4, codes=["US.QQQ"],
                                        chunk=chunk))

            t = threading.Thread(target=run, daemon=True)
            t.start()
            t.join(20)
            assert not t.is_alive(), (
                f"prune(chunk={chunk}) did not return in 20 s -- the chunk "
                f"size is not being floored")
            assert done == [6]
            assert len(_rowids(store, "US.QQQ")) == 4
        finally:
            store.close()

    def test_it_takes_the_lock_once_per_chunk_not_once_per_prune(
            self, tmp_path):
        """What this really pins is that chunking EXISTS, not that the
        lock is released.

        The first docstring here claimed the latter and was wrong: an
        outer `with self._lock:` wrapping the loop ADDS an __enter__, so
        holds goes from 8 to 9 and `>= 8` still passes. The mutation
        doing exactly that passed all 87 tests. What this does catch is
        chunking being removed outright (holds falls to 2).

        It also only separates anything at chunk=1. At the production
        chunk=50 the two implementations are 3 holds against 1.

        The release is pinned by test_an_insert_never_waits_for_the_whole
        _prune and its control, which measure what the other thread felt
        rather than counting anything here.
        """
        store = _fresh(tmp_path, "locks.db",
                       [("US.QQQ", _ts(i)) for i in range(25)])
        real = store._lock
        holds = []

        class _Counting:
            def acquire(self, *a, **k):
                holds.append("acquire")
                return real.acquire(*a, **k)

            def release(self):
                return real.release()

            def __enter__(self):
                holds.append("enter")
                return real.__enter__()

            def __exit__(self, *a):
                return real.__exit__(*a)

            def __getattr__(self, n):
                return getattr(real, n)

        store._lock = _Counting()          # type: ignore[assignment]
        try:
            assert store.prune(keep=5, codes=["US.QQQ"], chunk=3) == 20
        finally:
            store._lock = real
        # 1 cutoff lookup + 7 chunked deletes (20 rows / 3, rounded up).
        assert len(holds) >= 8, (
            f"the lock was taken {len(holds)} times for 7 chunks -- it is "
            f"being held across the loop, so the chunking buys nothing")

    @staticmethod
    def _race(store, hold_throughout):
        """Run a prune beside an inserter and report what the inserter felt.

        Returns (prune_seconds, max_insert_seconds, inserts_completed).

        THE METRIC IS THE INSERTER'S WORST SINGLE WAIT, not how many of
        its inserts fall inside [prune_start, prune_end]. The count was
        tried first and does not work: the prune thread releases the lock
        at `return` and then has to reacquire the GIL before it can read
        its own end time, and in that tail -- up to one switchinterval --
        the inserter lands dozens of rows. Measured over three runs with
        the lock deliberately held throughout, the count inside the
        window came out 16, 1 and 4 against a threshold of >= 5. One run
        in three passed. The worst-wait metric separated the same runs
        cleanly: 10-19 ms against 38-40 ms.

        That is also the only reason this file can claim anything about
        the change at all -- a mutation holding the lock across the whole
        loop passed all 87 tests when the count was the measure.
        """
        stop = threading.Event()
        waits = []
        errors = []

        def inserter():
            i = 0
            while not stop.is_set():
                t0 = time.perf_counter()
                try:
                    store.insert_snapshot("US.SOXL", T0 + timedelta(seconds=i),
                                          BIDS, ASKS)
                except Exception as exc:          # noqa: BLE001
                    errors.append(exc)
                    return
                waits.append(time.perf_counter() - t0)
                i += 1

        t = threading.Thread(target=inserter, daemon=True)
        t.start()
        time.sleep(0.05)                  # let it get into its loop
        try:
            if hold_throughout:
                # What the old shape did, and what the mutation that
                # survived does: one hold spanning every chunk. Taking it
                # from outside is a fair stand-in HERE, where the metric
                # is what the inserter felt -- it is shut out for the
                # whole prune either way. It was NOT a fair stand-in for
                # the window-count metric, because holding from outside
                # also removes the release-then-reacquire tail that
                # metric was accidentally measuring.
                with store._lock:
                    t0 = time.perf_counter()
                    store.prune(keep=100, codes=["US.QQQ"], chunk=1)
                    elapsed = time.perf_counter() - t0
            else:
                t0 = time.perf_counter()
                store.prune(keep=100, codes=["US.QQQ"], chunk=1)
                elapsed = time.perf_counter() - t0
        finally:
            stop.set()
            t.join(10)

        assert not errors, f"the inserter raised: {errors[0]!r}"
        assert waits, "the inserter never completed a single insert"
        return elapsed, max(waits), len(waits)

    def test_the_cutoff_is_looked_up_once_per_code(self, tmp_path):
        """The lookup is the one hold that cannot be divided, so moving
        it inside the chunk loop is a silent production regression.

        It walks `keep` index entries -- ~0.14 s warm at the live keep
        of 1,372,680, worse cold. Once per code it is one unavoidable
        pause; once per chunk it is 16 of them for a steady-state
        800-row cycle, about 1.8 s of extra blocked push thread.

        Nothing else here catches it. That variant keeps the same rows,
        still releases the lock between chunks, and still comes in under
        the 0.6 ratio of the test below -- it was built and run, and it
        passed every other test in this file. The prune docstring claims
        "worst wait = one lookup plus one chunk"; this is the only thing
        holding that claim up.
        """
        store = _fresh(tmp_path, "lookups.db",
                       [(c, _ts(i)) for i in range(40)
                        for c in ("US.QQQ", "US.SOXL")])
        real = store._con
        lookups = []

        class _CountLookups:
            def __getattr__(self, n):
                return getattr(real, n)

            def execute(self, sql, *a, **k):
                if "OFFSET" in sql.upper():
                    lookups.append(sql)
                return real.execute(sql, *a, **k)

        store._con = _CountLookups()       # type: ignore[assignment]
        try:
            store.prune(keep=5, codes=["US.QQQ", "US.SOXL"], chunk=3)
        finally:
            store._con = real
        assert len(lookups) == 2, (
            f"the cutoff lookup ran {len(lookups)} times for 2 codes -- "
            f"it belongs once per code, not once per chunk")

    def test_an_insert_never_waits_for_the_whole_prune(self, tmp_path):
        """The consequence, and the only reason any of this changed.

        The old shape held the lock from the first statement to the last,
        so insert_snapshot waited out the entire prune -- in production,
        5 s of blocked SDK push callback every 60 s, and timestamps
        compressed by up to 11.5 s when the buffered pushes drained.

        0.6 is not tuned, but the band is narrower than it first looked.
        Over 15 runs each: released-per-chunk gave ratios 0.13 - 0.44,
        and held-throughout gave 1.00 every time -- the control has a
        floor, not a tendency, because an inserter in a tight loop is
        shut out for the whole hold by construction. So the separating
        band is about 0.5 to 0.95, NOT 0.3 to 0.9 as an earlier version
        of this docstring said: 0.3 would fail a correct implementation.
        0.6 leaves 36% of headroom over the worst clean ratio measured.

        WHAT THIS DOES NOT PIN: that the lock is finely divided. It
        bounds the worst single hold at 60% of the total and nothing
        more. An implementation adding one extra hold worth 38% of the
        run passes this -- see test_the_cutoff_is_looked_up_once_per_code
        for the case where that matters.

        BEST OF THREE, and that is not a way of lowering the bar. The
        claim is existential -- the lock IS released between chunks --
        so one clean separation establishes it, while one bad sample
        establishes nothing: this machine runs two collectors against a
        7200 rpm disk, and a scheduler tick landing mid-race adds tens of
        milliseconds to a single insert. Taking a single sample made this
        test fire on a mutation about the ORDER BY of the cutoff query,
        which it has no business having an opinion about.
        """
        attempts = []
        for i in range(3):
            store = _fresh(tmp_path, f"interleave{i}.db",
                           [("US.QQQ", _ts(j)) for j in range(600)])
            try:
                attempts.append(self._race(store, hold_throughout=False))
            finally:
                store.close()
            if attempts[-1][1] < 0.6 * attempts[-1][0]:
                break
        elapsed, worst, n = min(attempts, key=lambda a: a[1] / max(a[0], 1e-9))
        assert worst < 0.6 * elapsed, (
            f"best of {len(attempts)}: worst insert waited "
            f"{worst * 1000:.1f} ms of a {elapsed * 1000:.1f} ms prune "
            f"({n} inserts) -- the lock is not being released between "
            f"chunks")

    def test_holding_the_lock_throughout_fails_that_check(self, tmp_path):
        """The control, and it is load bearing.

        Without it the test above passes for any implementation, because
        nothing shows the measurement can come out the other way. The
        previous control was weaker than it looked: it held the lock from
        outside and compared against a metric that outside-holding also
        suppressed, so it could not fail for the reason it claimed.
        """
        store = _fresh(tmp_path, "control.db",
                       [("US.QQQ", _ts(i)) for i in range(600)])
        try:
            elapsed, worst, n = self._race(store, hold_throughout=True)
        finally:
            store.close()
        assert worst >= 0.6 * elapsed, (
            f"an insert got in after only {worst * 1000:.1f} ms of a "
            f"{elapsed * 1000:.1f} ms prune that never released the lock "
            f"({n} inserts) -- the check above cannot tell the two apart")


class TestTheCutoffStillUsesTheIndex:

    def test_the_delete_drives_the_code_ts_index(self, tmp_path):
        """A cutoff that degrades to a table scan would be slower than the
        NOT IN it replaced, and nothing else here would notice."""
        store = _fresh(tmp_path, "plan.db", SHAPES["distinct ts"])
        try:
            plan = "\n".join(r[-1] for r in store._con.execute(
                "EXPLAIN QUERY PLAN "
                "DELETE FROM ob_snapshots WHERE rowid IN ("
                "  SELECT rowid FROM ob_snapshots "
                "  WHERE code = ? AND (ts, rowid) <= (?, ?) "
                "  ORDER BY ts LIMIT ?)",
                ["US.QQQ", _ts(4), 5, 50]))
            assert "idx_obsnap_code_ts" in plan, plan
            assert "SCAN ob_snapshots" not in plan, plan
        finally:
            store.close()

    def test_delete_limit_is_not_available_in_this_build(self, tmp_path):
        """Why the subselect is there at all.

        `DELETE ... LIMIT` needs SQLITE_ENABLE_UPDATE_DELETE_LIMIT, which
        this interpreter's SQLite is not built with. If a future runtime
        has it, this test fails and the subselect can be simplified --
        which is the point of asserting it rather than leaving a comment.
        """
        store = _fresh(tmp_path, "limit.db", SHAPES["distinct ts"])
        try:
            with pytest.raises(sqlite3.OperationalError):
                store._con.execute(
                    "DELETE FROM ob_snapshots WHERE code = ? LIMIT 1",
                    ["US.QQQ"])
        finally:
            store.close()
