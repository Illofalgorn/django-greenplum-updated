"""
Unit tests for django_greenplum.partition — no database connection required.
"""
import pytest

from django_greenplum.partition import ListPartition, RangePartition


# ---------------------------------------------------------------------------
# Minimal mock — only quote_name / quote_value are needed by as_sql()
# ---------------------------------------------------------------------------

class _MockEditor:
    def quote_name(self, name):
        return '"%s"' % name

    def quote_value(self, value):
        return "'%s'" % str(value)


EDITOR = _MockEditor()


# ---------------------------------------------------------------------------
# RangePartition — automatic (EVERY) variant
# ---------------------------------------------------------------------------

class TestRangePartitionAutomatic:
    def test_contains_partition_by_range(self):
        p = RangePartition(column='order_date', start='2020-01-01', end='2026-01-01', every='1 month')
        sql = p.as_sql(EDITOR, None)
        assert 'PARTITION BY RANGE' in sql

    def test_column_is_quoted(self):
        p = RangePartition(column='order_date', start='2020-01-01', end='2026-01-01', every='1 month')
        sql = p.as_sql(EDITOR, None)
        assert '"order_date"' in sql

    def test_start_inclusive(self):
        p = RangePartition(column='d', start='2020-01-01', end='2021-01-01', every='1 month')
        sql = p.as_sql(EDITOR, None)
        assert "START ('2020-01-01') INCLUSIVE" in sql

    def test_end_exclusive(self):
        p = RangePartition(column='d', start='2020-01-01', end='2021-01-01', every='1 month')
        sql = p.as_sql(EDITOR, None)
        assert "END ('2021-01-01') EXCLUSIVE" in sql

    def test_every_string_becomes_interval(self):
        p = RangePartition(column='d', start='2020-01-01', end='2021-01-01', every='1 month')
        sql = p.as_sql(EDITOR, None)
        assert "EVERY (INTERVAL '1 month')" in sql

    def test_every_integer_is_verbatim(self):
        p = RangePartition(column='id', start=0, end=1000, every=100)
        sql = p.as_sql(EDITOR, None)
        assert 'EVERY (100)' in sql

    def test_every_float_is_verbatim(self):
        p = RangePartition(column='score', start=0, end=1, every=0.1)
        sql = p.as_sql(EDITOR, None)
        assert 'EVERY (0.1)' in sql

    def test_custom_bounds(self):
        p = RangePartition(
            column='d',
            start='2020-01-01',
            end='2021-01-01',
            every='1 month',
            start_inclusive=False,
            end_exclusive=False,
        )
        sql = p.as_sql(EDITOR, None)
        assert 'EXCLUSIVE' in sql.split('START')[1].split('END')[0]
        assert 'INCLUSIVE' in sql.split('END')[1]


# ---------------------------------------------------------------------------
# RangePartition — manual (named) variant
# ---------------------------------------------------------------------------

class TestRangePartitionManual:
    def _make(self):
        return RangePartition(
            column='event_date',
            partitions=[
                ('p2023', '2023-01-01', '2024-01-01'),
                ('p2024', '2024-01-01', '2025-01-01'),
                ('p2025', '2025-01-01', '2026-01-01'),
            ],
        )

    def test_contains_partition_by_range(self):
        assert 'PARTITION BY RANGE' in self._make().as_sql(EDITOR, None)

    def test_all_partition_names_quoted(self):
        sql = self._make().as_sql(EDITOR, None)
        assert '"p2023"' in sql
        assert '"p2024"' in sql
        assert '"p2025"' in sql

    def test_start_end_values(self):
        sql = self._make().as_sql(EDITOR, None)
        assert "'2023-01-01'" in sql
        assert "'2026-01-01'" in sql

    def test_no_every_clause(self):
        sql = self._make().as_sql(EDITOR, None)
        assert 'EVERY' not in sql


# ---------------------------------------------------------------------------
# ListPartition
# ---------------------------------------------------------------------------

class TestListPartition:
    def _make(self):
        return ListPartition(
            column='region',
            partitions=[
                ('north', ['north', 'northeast']),
                ('south', ['south', 'southeast']),
                ('other', ['west', 'east']),
            ],
        )

    def test_contains_partition_by_list(self):
        assert 'PARTITION BY LIST' in self._make().as_sql(EDITOR, None)

    def test_column_quoted(self):
        assert '"region"' in self._make().as_sql(EDITOR, None)

    def test_partition_names_quoted(self):
        sql = self._make().as_sql(EDITOR, None)
        assert '"north"' in sql
        assert '"south"' in sql
        assert '"other"' in sql

    def test_values_quoted(self):
        sql = self._make().as_sql(EDITOR, None)
        assert "'north'" in sql
        assert "'northeast'" in sql
        assert "'southeast'" in sql
        assert "'west'" in sql
        assert "'east'" in sql

    def test_values_keyword(self):
        sql = self._make().as_sql(EDITOR, None)
        assert 'VALUES' in sql


# ---------------------------------------------------------------------------
# Validation errors
# ---------------------------------------------------------------------------

class TestRangePartitionValidation:
    def test_every_and_partitions_mutually_exclusive(self):
        with pytest.raises(ValueError, match="not both"):
            RangePartition(
                column='d',
                start='2020-01-01',
                end='2021-01-01',
                every='1 month',
                partitions=[('p', '2020-01-01', '2021-01-01')],
            )

    def test_every_requires_start(self):
        with pytest.raises(ValueError, match="'start' and 'end'"):
            RangePartition(column='d', end='2021-01-01', every='1 month')

    def test_every_requires_end(self):
        with pytest.raises(ValueError, match="'start' and 'end'"):
            RangePartition(column='d', start='2020-01-01', every='1 month')

    def test_neither_every_nor_partitions(self):
        with pytest.raises(ValueError):
            RangePartition(column='d', start='2020-01-01', end='2021-01-01')


class TestListPartitionValidation:
    def test_empty_partitions(self):
        with pytest.raises(ValueError, match="non-empty"):
            ListPartition(column='region', partitions=[])
