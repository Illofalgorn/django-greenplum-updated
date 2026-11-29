"""
Offline unit tests for the partition-introspection helpers used by the custom
``inspectdb`` command.

These reproduce the reason ``inspectdb`` "sometimes" didn't work: the helpers
used to probe *both* Greenplum-6 and Greenplum-7 partition catalogs and swallow
the inevitable "relation does not exist" error.  Inside a transaction that error
aborts the whole transaction, poisoning every subsequent introspection query
(including the ones the standard ``inspectdb`` runs right afterwards).

The fixed helpers must run **only** the query that matches the running backend,
so no doomed query is ever executed.  These tests need no live database — they
drive the helpers with a fake cursor that records the SQL it is asked to run.
"""
from io import StringIO
from types import SimpleNamespace

import pytest
from django.core.management import call_command

from django_greenplum.introspection import DatabaseIntrospection
from tests.conftest import requires_gp


class _RecordingCursor:
    """Minimal cursor stand-in that records executed SQL and returns no rows."""

    description = []

    def __init__(self):
        self.executed = []

    def execute(self, sql, params=None):
        self.executed.append(sql)

    def fetchone(self):
        return None

    def fetchall(self):
        return []


def _introspection(*, supports_table_partitions):
    connection = SimpleNamespace(
        features=SimpleNamespace(
            supports_table_partitions=supports_table_partitions,
        ),
        ops=SimpleNamespace(
            quote_name=lambda name: '"%s"' % name,
        ),
    )
    return DatabaseIntrospection(connection)


def test_is_partitioned_gp7_never_queries_pg_partitions():
    """On GP7 the GP6-only ``pg_partitions`` view must not be touched."""
    cursor = _RecordingCursor()
    introspection = _introspection(supports_table_partitions=True)

    result = introspection.is_partitioned(cursor, 'testapp_orders')

    assert result is False
    joined = '\n'.join(cursor.executed)
    assert 'pg_partitioned_table' in joined
    assert 'pg_partitions' not in joined  # would error / poison the txn on GP7


def test_is_partitioned_gp6_never_queries_pg_partitioned_table():
    """On GP6 the GP7-only ``pg_partitioned_table`` catalog must not be touched."""
    cursor = _RecordingCursor()
    introspection = _introspection(supports_table_partitions=False)

    result = introspection.is_partitioned(cursor, 'testapp_orders')

    assert result is False
    joined = '\n'.join(cursor.executed)
    assert 'pg_partitions' in joined
    assert 'pg_partitioned_table' not in joined  # would error on GP6


def test_get_partition_info_gp7_never_queries_pg_partitions():
    """On GP7 ``get_partition_info`` uses ``pg_partitioned_table``, not ``pg_partitions``."""
    cursor = _RecordingCursor()
    introspection = _introspection(supports_table_partitions=True)

    assert introspection.get_partition_info(cursor, 'testapp_orders') is None
    joined = '\n'.join(cursor.executed)
    assert 'pg_partitioned_table' in joined
    assert 'pg_partitions' not in joined


def test_get_partition_info_gp6_joins_pg_partition_columns():
    """On GP6 ``get_partition_info`` joins ``pg_partition_columns`` instead of missing ``partitioncolumn``."""
    cursor = _RecordingCursor()
    introspection = _introspection(supports_table_partitions=False)

    assert introspection.get_partition_info(cursor, 'testapp_orders') is None
    joined = '\n'.join(cursor.executed)
    assert 'pg_partition_columns' in joined
    assert 'partitioncolumn' not in joined
    assert 'pg_partitioned_table' not in joined


def test_get_table_list_and_description_version_gating():
    """Verify PG10+ columns (``relispartition``, ``attidentity``) are never queried on GP6."""
    cursor = _RecordingCursor()
    gp6 = _introspection(supports_table_partitions=False)
    gp6.get_table_list(cursor)
    gp6.get_table_description(cursor, 'testapp_events')
    joined_gp6 = '\n'.join(cursor.executed)
    assert 'relispartition' not in joined_gp6
    assert 'attidentity' not in joined_gp6
    assert 'pg_partition_rule' in joined_gp6


def test_partition_value_helpers():
    """Verify GP6/GP7 cast stripping, identifier parsing, and interval inference."""
    assert DatabaseIntrospection._clean_partition_value("'north'::character varying(20)") == 'north'
    assert DatabaseIntrospection._clean_every_value("'1 mon'::interval") == '1 month'
    assert DatabaseIntrospection._parse_list_values(
        "'north'::character varying(20), 'northeast'::character varying(20)"
    ) == ['north', 'northeast']

    parse_id = DatabaseIntrospection._parse_table_identifier
    assert parse_id('orders') == (None, 'orders')
    assert parse_id('"orders"') == (None, 'orders')
    assert parse_id('dwh.orders') == ('dwh', 'orders')
    assert parse_id('"dwh"."orders"') == ('dwh', 'orders')
    assert parse_id('dwh"."orders') == ('dwh', 'orders')
    assert parse_id('"my.dotted.table"') == (None, 'my.dotted.table')

    infer = DatabaseIntrospection._infer_every_step
    assert infer([
        ('1', '2024-01-01 00:00:00+00', '2024-01-01 01:00:00+00'),
        ('2', '2024-01-01 01:00:00+00', '2024-01-01 02:00:00+00'),
    ]) == '1 hour'
    assert infer([
        ('1', '2024-01-01 00:00:00+00', '2024-01-02 00:00:00+00'),
        ('2', '2024-01-02 00:00:00+00', '2024-01-03 00:00:00+00'),
    ]) == '1 day'


@requires_gp
class TestLiveIntrospection:
    """End-to-end introspection tests against a live Greenplum instance."""

    @pytest.fixture(autouse=True)
    def _migrated_testapp(self, gp_connection):
        call_command('migrate', 'testapp', database='gp', verbosity=0, interactive=False)
        yield

    def test_django_table_names_existing(self, gp_connection):
        names = gp_connection.introspection.django_table_names(True)
        assert set(names) == {'testapp_events', 'testapp_orders', 'testapp_sales'}

    def test_get_table_description_events(self, gp_connection):
        with gp_connection.cursor() as cursor:
            desc = gp_connection.introspection.get_table_description(cursor, 'testapp_events')
        assert [col.name for col in desc] == ['id', 'event_date', 'description']
        assert all(not col.null_ok for col in desc)
        assert 'nextval' in (desc[0].default or '')

    def test_table_list_marks_child_partitions_as_p(self, gp_connection):
        with gp_connection.cursor() as cursor:
            by_name = {ti.name: ti.type for ti in gp_connection.introspection.get_table_list(cursor)}
        assert by_name['testapp_events'] == 't'
        assert by_name['testapp_events_1_prt_p2023'] == 'p'
        assert 'testapp_events_1_prt_p2023' not in gp_connection.introspection.table_names()

    def test_get_partition_info_reconstructs_all_models(self, gp_connection):
        intr = gp_connection.introspection
        with gp_connection.cursor() as cursor:
            events_info = intr.get_partition_info(cursor, 'testapp_events')
            orders_info = intr.get_partition_info(cursor, 'testapp_orders')
            sales_info = intr.get_partition_info(cursor, 'testapp_sales')

        assert events_info == {
            'type': 'range',
            'column': 'event_date',
            'partitions': [
                ('p2023', '2023-01-01', '2024-01-01'),
                ('p2024', '2024-01-01', '2025-01-01'),
                ('p2025', '2025-01-01', '2026-01-01'),
            ],
            'start_inclusive': True,
            'end_exclusive': True,
        }
        assert orders_info == {
            'type': 'range',
            'column': 'order_date',
            'start': '2020-01-01',
            'end': '2026-01-01',
            'every': '1 month',
            'start_inclusive': True,
            'end_exclusive': True,
            'default_partition': 'fall_back',
        }
        assert sales_info == {
            'type': 'list',
            'column': 'region',
            'partitions': [
                ('north', ['north', 'northeast']),
                ('south', ['south', 'southeast']),
                ('other', ['west', 'east']),
            ],
        }

    def test_get_partition_info_custom_schema_outside_search_path(self, gp_connection):
        """Tables in custom schemas (e.g. ``dwh``/``ods``) work across all introspection methods."""
        intr = gp_connection.introspection
        with gp_connection.cursor() as cursor:
            cursor.execute('DROP SCHEMA IF EXISTS _gp_custom_dwh CASCADE')
            cursor.execute('CREATE SCHEMA _gp_custom_dwh')
            try:
                cursor.execute(
                    """
                    CREATE TABLE _gp_custom_dwh.fact_visits (
                        id serial,
                        visit_date date NOT NULL,
                        PRIMARY KEY (id, visit_date)
                    )
                    DISTRIBUTED BY (id)
                    PARTITION BY RANGE (visit_date) (
                        START ('2024-01-01'::date) INCLUSIVE
                        END ('2024-04-01'::date) EXCLUSIVE
                        EVERY (INTERVAL '1 month')
                    )
                    """
                )
                expected = {
                    'type': 'range',
                    'column': 'visit_date',
                    'start': '2024-01-01',
                    'end': '2024-04-01',
                    'every': '1 month',
                    'start_inclusive': True,
                    'end_exclusive': True,
                }
                for ident in (
                    'fact_visits',
                    '_gp_custom_dwh.fact_visits',
                    '"_gp_custom_dwh"."fact_visits"',
                    '_gp_custom_dwh"."fact_visits',
                ):
                    assert intr.is_partitioned(cursor, ident) is True
                    assert intr.get_partition_info(cursor, ident) == expected
                    desc = intr.get_table_description(cursor, ident)
                    assert [c.name for c in desc] == ['id', 'visit_date']
                    assert desc[1].null_ok is False
                    seqs = intr.get_sequences(cursor, ident)
                    assert len(seqs) == 1 and seqs[0]['column'] == 'id'
                    constraints = intr.get_constraints(cursor, ident)
                    assert any(c['primary_key'] for c in constraints.values())

                out = StringIO()
                call_command(
                    'inspectdb',
                    '_gp_custom_dwh.fact_visits',
                    database='gp',
                    stdout=out,
                )
                code = out.getvalue()
                assert 'class GpCustomDwhFactVisits(models.Model):' in code
                assert 'greenplum_partition = RangePartition(' in code
            finally:
                cursor.execute('DROP SCHEMA IF EXISTS _gp_custom_dwh CASCADE')

    def test_get_partition_info_gp7_native_variants(self, gp_connection):
        """Verify GP7 native partition edge cases: empty, DEFAULT-only, HASH, multi-col, timestamptz."""
        if not gp_connection.features.supports_table_partitions:
            pytest.skip('GP7+ native partitioning only')

        intr = gp_connection.introspection
        with gp_connection.cursor() as cursor:
            cursor.execute('DROP SCHEMA IF EXISTS _gp7_edge CASCADE')
            cursor.execute('CREATE SCHEMA _gp7_edge')
            try:
                cursor.execute(
                    'CREATE TABLE _gp7_edge.t_empty (id int, dt date) '
                    'DISTRIBUTED BY (id) PARTITION BY RANGE (dt)'
                )
                cursor.execute(
                    'CREATE TABLE _gp7_edge.t_defonly (id int, dt date) '
                    'DISTRIBUTED BY (id) PARTITION BY RANGE (dt) '
                    '(DEFAULT PARTITION only_def)'
                )
                cursor.execute(
                    'CREATE TABLE _gp7_edge.t_hash (k int) '
                    'DISTRIBUTED BY (k) PARTITION BY HASH (k)'
                )
                cursor.execute(
                    'CREATE TABLE _gp7_edge.t_hash_p0 PARTITION OF _gp7_edge.t_hash '
                    'FOR VALUES WITH (modulus 2, remainder 0)'
                )
                cursor.execute(
                    'CREATE TABLE _gp7_edge.t_hash_p1 PARTITION OF _gp7_edge.t_hash '
                    'FOR VALUES WITH (modulus 2, remainder 1)'
                )
                cursor.execute(
                    'CREATE TABLE _gp7_edge.t_multi (id int, y int, m int) '
                    'DISTRIBUTED BY (id) PARTITION BY RANGE (y, m)'
                )
                cursor.execute(
                    'CREATE TABLE _gp7_edge.t_multi_p1 PARTITION OF _gp7_edge.t_multi '
                    'FOR VALUES FROM (2024, 1) TO (2024, 2)'
                )
                cursor.execute(
                    """
                    CREATE TABLE _gp7_edge.t_ts (id int, ts timestamptz)
                    DISTRIBUTED BY (id)
                    PARTITION BY RANGE (ts) (
                        START ('2024-01-01 00:00:00+00'::timestamptz) INCLUSIVE
                        END ('2024-01-01 03:00:00+00'::timestamptz) EXCLUSIVE
                        EVERY (INTERVAL '1 hour')
                    )
                    """
                )
                cursor.execute(
                    'CREATE TABLE _gp7_edge.t_expr (id int, ts timestamp) '
                    "DISTRIBUTED BY (id) PARTITION BY RANGE (date_trunc('month', ts))"
                )
                cursor.execute(
                    'CREATE TABLE _gp7_edge.t_expr_202401 PARTITION OF _gp7_edge.t_expr '
                    "FOR VALUES FROM ('2024-01-01 00:00:00') TO ('2024-02-01 00:00:00')"
                )

                assert intr.get_partition_info(cursor, '_gp7_edge.t_empty') == {
                    'type': 'range',
                    'column': 'dt',
                    'partitions': [],
                    'start_inclusive': True,
                    'end_exclusive': True,
                }
                assert intr.get_partition_info(cursor, '_gp7_edge.t_defonly') == {
                    'type': 'range',
                    'column': 'dt',
                    'partitions': [],
                    'start_inclusive': True,
                    'end_exclusive': True,
                    'default_partition': 'only_def',
                }
                assert intr.get_partition_info(cursor, '_gp7_edge.t_hash') == {
                    'type': 'hash',
                    'column': 'k',
                    'partitions': [
                        ('t_hash_p0', {'modulus': 2, 'remainder': 0}),
                        ('t_hash_p1', {'modulus': 2, 'remainder': 1}),
                    ],
                }
                assert intr.get_partition_info(cursor, '_gp7_edge.t_multi') == {
                    'type': 'range',
                    'column': 'y, m',
                    'partitions': [('t_multi_p1', (2024, 1), (2024, 2))],
                    'start_inclusive': True,
                    'end_exclusive': True,
                }
                ts_info = intr.get_partition_info(cursor, '_gp7_edge.t_ts')
                assert ts_info['type'] == 'range'
                assert ts_info['column'] == 'ts'
                assert ts_info['every'] == '1 hour'

                expr_info = intr.get_partition_info(cursor, '_gp7_edge.t_expr')
                assert expr_info['type'] == 'range'
                assert 'date_trunc' in expr_info['column']
                assert expr_info['partitions'] == [
                    ('t_expr_202401', '2024-01-01 00:00:00', '2024-02-01 00:00:00'),
                ]
            finally:
                cursor.execute('DROP SCHEMA IF EXISTS _gp7_edge CASCADE')

    def test_inspectdb_emits_partition_attributes(self, gp_connection):
        out = StringIO()
        call_command('inspectdb', database='gp', stdout=out)
        code = out.getvalue()
        assert 'from django_greenplum.partition import RangePartition, ListPartition' in code
        assert 'class TestappEvents(models.Model):' in code
        assert 'class TestappEvents1PrtP2023' not in code
        assert "default_partition='fall_back'" in code
