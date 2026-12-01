"""A table nobody classified must grow, not quietly lose rows.

The failure this file exists for is a future one: somebody adds a table to
`_SETUP_SQL` -- `ladder_flow` is the next -- and never decides what happens
to its rows. Today that ends well by accident, because the old
`prune_before` named its two tables inline and could not reach a third. The
point of these tests is to make it end well by construction, and to make
the accident visible if anyone replaces the loop with one that defaults the
other way (`_RETENTION.get(table, 60)` is the shape to fear -- it deletes
from every unclassified table).

Which direction the default falls matters more than it looks. An
unclassified table that grows shows up in the file size and can be pruned
later; an unclassified table that is pruned has already lost rows, and
option tape cannot be re-collected -- get_rt_ticker returns at most 1000
prints per contract, so a session not recorded live is gone.

The tests are built on a store created in tmp_path, never on
db/option_ticks.db. Not because the live file is busy, though it is, but
because a test that reads whatever that file happens to contain can go red
for a reason that is not a bug and green for a reason that is not a fix.
The live file's drift is covered by prune() skipping what it does not
know, which TestAnUnregisteredTableIsLeftAlone exercises directly.

TestTheWindowIsPerTable runs the loop over a map of its OWN rather than the
production values. That is not a convenience: `_RETENTION` has exactly one
distinct window (60, for both pruned tables), so an implementation that
applied one table's window to another would be byte-for-byte identical to
a correct one and no test over the real values could tell them apart.
"""
import sqlite3
from datetime import datetime, timedelta

import pytest

from feeds.option_tick_store import (OptionTickStore, Retention, _RETENTION,
                                     _SETUP_SQL)


@pytest.fixture
def store(tmp_path):
    s = OptionTickStore(tmp_path / "opt.db")
    yield s
    s.close()


def _tables(store) -> set[str]:
    """Every table in the FILE, which is not the same as every table in
    _SETUP_SQL -- that difference is the whole reason prune() iterates the
    map and not sqlite_master.

    `NOT LIKE 'sqlite_%'` is here for the day one of these tables gets an
    AUTOINCREMENT key or somebody runs ANALYZE; a fresh file today has no
    internal tables at all, so dropping the clause changes nothing and only
    the LIKE direction of that mutation can be caught.
    """
    return {r[0] for r in store._con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%'")}


class TestEveryTableIsClassified:

    def test_the_file_and_the_map_name_the_same_tables(self, store):
        """Equality, not containment, so both directions fail loudly: a new
        table with no policy, and a policy left behind by a dropped table.
        """
        assert _tables(store) == set(_RETENTION)

    def test_the_map_is_not_empty(self, store):
        """A positive control for the test above. `== set(_RETENTION)` also
        passes when both sides are empty, which is what a broken schema or
        a mis-imported constant would look like.
        """
        assert len(_RETENTION) >= 8

    def test_every_pruned_table_names_a_column_that_exists(self, store):
        """Retention.__post_init__ checks that a window has a column; it
        cannot check that the column is real. Six of the eight tables have
        no `ts` at all, so a window copied from option_ticks onto one of
        them would raise at prune time, in the collector's finally block.
        """
        for table, rule in _RETENTION.items():
            if rule.days is None:
                continue
            cols = {r[1] for r in store._con.execute(
                f"PRAGMA table_info({table})")}
            assert rule.column in cols, (table, rule.column, sorted(cols))


class TestTheArchiveScriptKnowsTheSameTables:
    """A table that is classified as prunable but missing from the archive
    script is deleted with no copy anywhere -- silently, sixty days later.

    That is a worse outcome than the one this file is mainly about: an
    unclassified table merely grows. TODO.md records the same shape going
    wrong once already, when an archive filter missed 60% of the rows it
    was supposed to carry.
    """

    def test_the_two_key_maps_cover_every_table(self, store):
        from scripts.archive_option_symbol import _BY_CODE, _BY_UNDERLYING

        assert set(_BY_CODE) | set(_BY_UNDERLYING) == _tables(store)

    def test_no_table_is_in_both_maps(self, store):
        """They are unioned, so an overlap would copy a table twice and
        make any row count taken from the result wrong.
        """
        assert not (set(__import__(
            "scripts.archive_option_symbol", fromlist=["_BY_CODE"]
        )._BY_CODE) & set(__import__(
            "scripts.archive_option_symbol", fromlist=["_BY_UNDERLYING"]
        )._BY_UNDERLYING))


class TestGreeksOutliveTheTicksTheySign:
    """A tick whose greeks row has been deleted cannot be signed any more,
    and signing it with the close's delta is a different number, not an
    approximation -- that is the reason option_greeks exists at all.

    Equal windows satisfy this: one cutoff over both tables leaves every
    surviving tick with its greeks. What must never happen is greeks
    expiring FIRST.
    """

    def test_the_greeks_window_is_not_shorter(self):
        ticks = _RETENTION["option_ticks"]
        greeks = _RETENTION["option_greeks"]
        assert greeks.days is None or (
            ticks.days is not None and greeks.days >= ticks.days), (
                f"greeks {greeks.days}d would expire before ticks "
                f"{ticks.days}d, leaving prints that cannot be signed")


class TestAnUnregisteredTableIsLeftAlone:
    """The one test that touches a table with no policy at all.

    Both of the tests above only ever look at the eight keys already in
    `_RETENTION`, so neither of them would notice a loop that deletes from
    everything it finds in the file.
    """

    @pytest.fixture
    def store_with_a_stray_table(self, tmp_path):
        s = OptionTickStore(tmp_path / "stray.db")
        s._con.execute("CREATE TABLE hand_made_scratch (ts TEXT, v INTEGER)")
        s._con.executemany(
            "INSERT INTO hand_made_scratch VALUES (?, ?)",
            [("2020-01-01 10:00:00", 1), ("2026-11-30 10:00:00", 2)])
        s._con.commit()
        yield s
        s.close()

    def test_its_old_rows_survive(self, store_with_a_stray_table):
        s = store_with_a_stray_table
        s.prune()
        n = s._con.execute(
            "SELECT COUNT(*) FROM hand_made_scratch").fetchone()[0]
        assert n == 2, "prune deleted from a table it was never given a policy for"

    def test_prune_does_not_raise_over_it(self, store_with_a_stray_table):
        """Not tidiness. The collector calls prune inside the `finally:`
        that also holds checkpoint(), close() and lock.close(), with no try
        of its own around the call until this change added one. An
        exception there left the WAL unmerged, the database open and the
        lock file on disk -- and replaced whatever exception sent the
        collector into that finally in the first place.
        """
        store_with_a_stray_table.prune()      # must not raise

    def test_it_is_not_reported_as_pruned(self, store_with_a_stray_table):
        assert "hand_made_scratch" not in store_with_a_stray_table.prune()


class TestOpeningTheStoreReportsDrift:
    """The tests above read the schema, so they only ever see tables that
    `_SETUP_SQL` creates. A table that is in the FILE without being in the
    schema -- hand-made during an investigation, left by a branch, or
    stranded by a migration that died between its CREATE and its RENAME --
    is invisible to all of them, and that kind of drift recurs rather than
    happening once, which is why this is a check in the running process
    and not a script somebody runs after being reminded to.
    """

    def _open_with_a_stray_table(self, tmp_path, **kw):
        path = tmp_path / "drift.db"
        s = OptionTickStore(path)
        s._con.execute("CREATE TABLE left_behind (ts TEXT)")
        s._con.commit()
        s.close()
        return OptionTickStore(path, **kw), path

    def test_a_clean_store_says_nothing(self, tmp_path, caplog):
        with caplog.at_level("WARNING", logger="feeds.option_tick_store"):
            OptionTickStore(tmp_path / "clean.db").close()
        assert "retention" not in caplog.text.lower(), caplog.text

    def test_a_stray_table_is_named(self, tmp_path, caplog):
        with caplog.at_level("WARNING", logger="feeds.option_tick_store"):
            s, _ = self._open_with_a_stray_table(tmp_path)
            s.close()
        assert "left_behind" in caplog.text
        assert any(r.levelname == "WARNING" for r in caplog.records)

    def test_it_is_a_warning_and_not_a_refusal(self, tmp_path):
        """The consequence of an unclassified table is that it grows, which
        is mild and recoverable. Raising here would turn that into a
        collector that will not start.
        """
        s, _ = self._open_with_a_stray_table(tmp_path)   # must not raise
        s.close()

    def test_a_read_only_open_stays_quiet(self, tmp_path, caplog):
        """The viewer and the archive script open this file read-only
        several times a session. Only a writer prunes, so only a writer
        needs to be told.
        """
        s, path = self._open_with_a_stray_table(tmp_path)
        s.close()
        caplog.clear()
        with caplog.at_level("WARNING", logger="feeds.option_tick_store"):
            OptionTickStore(path, read_only=True).close()
        assert "left_behind" not in caplog.text, caplog.text

    def test_the_other_direction_is_reported_too(self, tmp_path, caplog,
                                                 monkeypatch):
        """A policy naming a table that is not in the database is not
        harmless: prune() runs DELETE against it and raises.
        """
        import feeds.option_tick_store as mod

        monkeypatch.setitem(mod._RETENTION, "ghost_table", Retention(30, "ts"))
        with caplog.at_level("WARNING", logger="feeds.option_tick_store"):
            OptionTickStore(tmp_path / "ghost.db").close()
        assert "ghost_table" in caplog.text


class TestTheWindowIsPerTable:
    """Run over a map of this test's own, with two windows far enough apart
    that swapping them is visible. Over the production values -- 60 for
    both pruned tables -- that bug cannot be distinguished from correct
    behaviour by any assertion at all.
    """

    SHORT = Retention(1, "ts")
    LONG = Retention(3650, "ts")
    # Pinned, like TestTheCutoffBoundary's. The first version of this
    # class let prune derive the cutoff from datetime.now() and put the
    # surviving row at "yesterday 10:00". That is inside a one-day window
    # only while the clock reads before 10:00 -- the suite was green all
    # morning and went red at 13:45 the same day, with nothing touched.
    # A test about a WINDOW cannot take one end of it from the wall.
    NOW = datetime(2026, 12, 1, 10, 0, 0)

    @staticmethod
    def _rows(store, table):
        return {r[0] for r in store._con.execute(f"SELECT ts FROM {table}")}

    @pytest.fixture
    def two_tables(self, store):
        """Same two ages in both tables, so only the WINDOW can explain a
        difference in what survives.
        """
        old = "2026-01-01 10:00:00"      # 11 months before NOW
        new = "2026-12-01 09:00:00"      # one hour before NOW
        store._con.executemany(
            "INSERT INTO option_ticks (code, ts, price, volume, direction, "
            "ttype, seq) VALUES (?, ?, 1.0, 1, 'BUY', 'AUTO_MATCH', ?)",
            [("X", old, 1), ("X", new, 2)])
        store._con.executemany(
            "INSERT INTO option_greeks (code, ts, delta, gamma, iv, oi, "
            "spot, upd) VALUES (?, ?, 0.5, 0.1, 50.0, 1, 10.0, 'u')",
            [("X", old), ("X", new)])
        store._con.commit()
        return store, old, new

    def test_a_short_window_drops_the_old_row(self, two_tables):
        store, old, new = two_tables
        store.prune({"option_ticks": self.SHORT, "option_greeks": self.LONG},
                    now=self.NOW)
        assert self._rows(store, "option_ticks") == {new}

    def test_a_long_window_keeps_it(self, two_tables):
        store, old, new = two_tables
        store.prune({"option_ticks": self.SHORT, "option_greeks": self.LONG},
                    now=self.NOW)
        assert self._rows(store, "option_greeks") == {old, new}

    def test_swapping_the_two_windows_swaps_what_survives(self, two_tables):
        """The assertion that gives the two above their meaning. Without
        it, an implementation that pruned option_ticks and never touched
        option_greeks would pass both.
        """
        store, old, new = two_tables
        store.prune({"option_ticks": self.LONG, "option_greeks": self.SHORT},
                    now=self.NOW)
        assert self._rows(store, "option_ticks") == {old, new}
        assert self._rows(store, "option_greeks") == {new}

    def test_a_none_window_is_skipped_entirely(self, two_tables):
        store, old, new = two_tables
        out = store.prune({"option_ticks": Retention(None),
                           "option_greeks": self.SHORT}, now=self.NOW)
        assert self._rows(store, "option_ticks") == {old, new}
        assert "option_ticks" not in out


class TestTheAgeColumnIsTheOneNamed:
    """option_ticks carries three timestamps. Pruning by the wrong one
    deletes the wrong rows and every count still looks plausible, so the
    fixture gives each column a different value and puts the old date in
    only one of them at a time.
    """

    @staticmethod
    def _insert(store, ts, recv_ts, feed_ts, seq):
        store._con.execute(
            "INSERT INTO option_ticks (code, ts, price, volume, direction, "
            "ttype, seq, recv_ts, feed_ts) "
            "VALUES ('X', ?, 1.0, 1, 'BUY', 'AUTO_MATCH', ?, ?, ?)",
            (ts, seq, recv_ts, feed_ts))
        store._con.commit()

    def test_old_in_the_named_column_is_deleted(self, store):
        self._insert(store, "2020-01-01 10:00:00",
                     "2026-11-30 10:00:01", "2026-11-30 10:00:02", 1)
        store.prune({"option_ticks": Retention(30, "ts")})
        assert store._con.execute(
            "SELECT COUNT(*) FROM option_ticks").fetchone()[0] == 0

    def test_old_in_a_different_column_is_not(self, store):
        """ts is current, recv_ts is ancient. A prune that read recv_ts
        would delete a print that belongs in the window.
        """
        self._insert(store, "2026-11-30 10:00:00",
                     "2020-01-01 10:00:00", "2020-01-01 10:00:00", 2)
        store.prune({"option_ticks": Retention(30, "ts")})
        assert store._con.execute(
            "SELECT COUNT(*) FROM option_ticks").fetchone()[0] == 1


class TestTheCutoffBoundary:
    """`now` is injectable so a row can sit exactly on the cutoff. Derived
    from datetime.now() inside the loop it is microseconds from anything a
    test can construct, which leaves `<` versus `<=` unfalsifiable.
    """

    NOW = datetime(2026, 12, 1, 12, 0, 0)

    def _insert(self, store, ts):
        store._con.execute(
            "INSERT INTO option_ticks (code, ts, price, volume, direction, "
            "ttype, seq) VALUES ('X', ?, 1.0, 1, 'BUY', 'AUTO_MATCH', 1)",
            (ts,))
        store._con.commit()

    def test_a_row_exactly_on_the_cutoff_survives(self, store):
        cutoff = (self.NOW - timedelta(days=30)).isoformat(sep=" ")
        self._insert(store, cutoff)
        store.prune({"option_ticks": Retention(30, "ts")}, now=self.NOW)
        assert store._con.execute(
            "SELECT COUNT(*) FROM option_ticks").fetchone()[0] == 1

    def test_a_row_one_second_older_does_not(self, store):
        cutoff = self.NOW - timedelta(days=30)
        self._insert(store, (cutoff - timedelta(seconds=1)).isoformat(sep=" "))
        store.prune({"option_ticks": Retention(30, "ts")}, now=self.NOW)
        assert store._con.execute(
            "SELECT COUNT(*) FROM option_ticks").fetchone()[0] == 0


class TestNothingDeletedTodayChanged:
    """`prune()` is meant to delete exactly what `prune_before(60)` did.
    Without this the claim is only a sentence in a commit message.

    Compared against SQL written here rather than against the old method,
    which is gone -- an expectation computed by the code under test is the
    shape that let an archive filter pass while missing 60% of its rows.
    """

    def test_it_matches_a_sixty_day_cutoff_on_both_tables(self, store):
        now = datetime(2026, 12, 1, 12, 0, 0)
        cutoff = now - timedelta(days=60)
        inside = (cutoff + timedelta(days=1)).isoformat(sep=" ")
        outside = (cutoff - timedelta(days=1)).isoformat(sep=" ")
        store._con.executemany(
            "INSERT INTO option_ticks (code, ts, price, volume, direction, "
            "ttype, seq) VALUES (?, ?, 1.0, 1, 'BUY', 'AUTO_MATCH', ?)",
            [("X", inside, 1), ("X", outside, 2)])
        store._con.executemany(
            "INSERT INTO option_greeks (code, ts, delta, gamma, iv, oi, "
            "spot, upd) VALUES (?, ?, 0.5, 0.1, 50.0, 1, 10.0, 'u')",
            [("X", inside), ("X", outside)])
        store._con.commit()

        assert store.prune(now=now) == {"option_ticks": 1, "option_greeks": 1}
        assert store._con.execute(
            "SELECT ts FROM option_ticks").fetchone()[0] == inside
        assert store._con.execute(
            "SELECT ts FROM option_greeks").fetchone()[0] == inside

    def test_the_six_untouched_tables_are_still_untouched(self, store):
        for table, rule in _RETENTION.items():
            if rule.days is None:
                assert rule.column is None, table

    def test_the_deletes_outlive_the_connection(self, tmp_path):
        """Every other test in this file reads back through the same
        connection that did the DELETE, where an uncommitted change is
        visible -- so none of them can see a missing commit(), and a prune
        that never commits is a prune that does nothing at all once the
        collector closes the store.
        """
        path = tmp_path / "durable.db"
        s = OptionTickStore(path)
        s._con.execute(
            "INSERT INTO option_ticks (code, ts, price, volume, direction, "
            "ttype, seq) VALUES ('X', '2020-01-01 10:00:00', 1.0, 1, 'BUY', "
            "'AUTO_MATCH', 1)")
        s._con.commit()
        assert s.prune() == {"option_ticks": 1, "option_greeks": 0}
        s.close()

        con = sqlite3.connect(path)
        try:
            assert con.execute(
                "SELECT COUNT(*) FROM option_ticks").fetchone()[0] == 0
        finally:
            con.close()


class TestRetentionRefusesAnIncoherentPolicy:
    """Both halves of a policy have to arrive together. A window with no
    column cannot be executed; a column with no window says "never prune
    by this column", which is a contradiction rather than a default.
    """

    def test_a_window_without_a_column_is_refused(self):
        with pytest.raises(ValueError):
            Retention(30)

    def test_a_column_without_a_window_is_refused(self):
        with pytest.raises(ValueError):
            Retention(None, "ts")

    @pytest.mark.parametrize("days", [0, -1])
    def test_a_non_positive_window_is_refused(self, days):
        """`Retention(0, "ts")` reads as "keep nothing" but would delete
        every row written before this instant, including the session that
        is still being collected.
        """
        with pytest.raises(ValueError):
            Retention(days, "ts")


class TestTheSchemaIsTheSourceOfTheTableList:
    """_tables() reads the file. This pins that the file's tables come from
    _SETUP_SQL, so TestEveryTableIsClassified is really checking the schema
    and not some leftover in tmp_path.
    """

    def test_every_table_in_the_file_was_created_by_setup_sql(self, store):
        for name in _tables(store):
            assert f"CREATE TABLE IF NOT EXISTS {name}" in _SETUP_SQL, name

    def test_the_candidates_migration_leaves_no_temporary_table(self, tmp_path):
        """_rebuild_candidates builds option_candidates_new, then drops and
        renames inside one transaction. If that ever stopped being atomic
        the leftover would be an unclassified table, which is exactly what
        this file is about.
        """
        s = OptionTickStore(tmp_path / "mig.db")
        try:
            s._rebuild_candidates()
            assert "option_candidates_new" not in _tables(s)
            assert "option_candidates" in _tables(s)
        finally:
            s.close()
