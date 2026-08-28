"""
Tests for CREATE TABLE behaviour with Greenplum partition support.

Structure
---------
* TestAppRegistryLookup  — no DB required; verifies the app registry has the
                           partition descriptors that the schema-editor fix relies on.
* TestTableSqlGeneration — requires GP; verifies that table_sql() produces
                           correct DISTRIBUTED BY + PARTITION BY SQL for each model.
* TestHistoricalModelFix — requires GP; regression tests for the bug where
                           Django's historical models (used during migrations)
                           lack the greenplum_partition attribute.
* TestActualTableCreation — requires GP; verifies that tables can actually be
                            created and show up in the database.
* TestMigrationApplies   — requires GP; verifies that running the migration via
                           call_command creates the testapp tables in GP.
"""
import pytest

from django_greenplum.partition import ListPartition, RangePartition
from tests.conftest import requires_gp


# ===========================================================================
# Helpers
# ===========================================================================

def _table_names(conn):
    """Return the set of table names currently visible in the GP connection."""
    with conn.cursor() as cur:
        return set(conn.introspection.table_names(cur))


# ===========================================================================
# 1. App registry lookup — no GP required
# ===========================================================================

@pytest.mark.django_db
class TestAppRegistryLookup:
    """
    The schema-editor fix (schema.py) falls back to apps.get_model() when a
    historical model doesn't carry greenplum_partition.  These tests verify
    that the live models in the registry DO have the attribute.
    """

    def test_orders_has_range_partition(self):
        from django.apps import apps
        model = apps.get_model('testapp', 'orders')
        assert hasattr(model, 'greenplum_partition')
        assert isinstance(model.greenplum_partition, RangePartition)

    def test_sales_has_list_partition(self):
        from django.apps import apps
        model = apps.get_model('testapp', 'sales')
        assert hasattr(model, 'greenplum_partition')
        assert isinstance(model.greenplum_partition, ListPartition)

    def test_events_has_range_partition(self):
        from django.apps import apps
        model = apps.get_model('testapp', 'events')
        assert hasattr(model, 'greenplum_partition')
        assert isinstance(model.greenplum_partition, RangePartition)

    def test_partition_column_matches_model_field(self):
        from django.apps import apps
        orders = apps.get_model('testapp', 'orders')
        assert orders.greenplum_partition.column == 'order_date'

        sales = apps.get_model('testapp', 'sales')
        assert sales.greenplum_partition.column == 'region'

        events = apps.get_model('testapp', 'events')
        assert events.greenplum_partition.column == 'event_date'


# ===========================================================================
# 2. table_sql() SQL generation — requires GP connection
# ===========================================================================

@requires_gp
class TestTableSqlGeneration:
    """Verify that DatabaseSchemaEditor.table_sql() produces correct DDL."""

    def _get_sql(self, gp_connection, model_name):
        from django.apps import apps
        model = apps.get_model('testapp', model_name)
        with gp_connection.schema_editor() as editor:
            sql, _ = editor.table_sql(model)
        return sql

    def test_orders_sql_contains_distributed_by(self, gp_connection):
        sql = self._get_sql(gp_connection, 'orders')
        assert 'DISTRIBUTED BY' in sql

    def test_orders_sql_contains_range_partition(self, gp_connection):
        sql = self._get_sql(gp_connection, 'orders')
        assert 'PARTITION BY RANGE' in sql

    def test_orders_sql_contains_every_interval(self, gp_connection):
        sql = self._get_sql(gp_connection, 'orders')
        assert "EVERY (INTERVAL '1 month')" in sql

    def test_orders_sql_start_end_bounds(self, gp_connection):
        sql = self._get_sql(gp_connection, 'orders')
        assert "'2020-01-01'" in sql
        assert "'2026-01-01'" in sql

    def test_sales_sql_contains_list_partition(self, gp_connection):
        sql = self._get_sql(gp_connection, 'sales')
        assert 'PARTITION BY LIST' in sql
        assert '"region"' in sql

    def test_sales_sql_contains_all_partition_names(self, gp_connection):
        sql = self._get_sql(gp_connection, 'sales')
        assert '"north"' in sql
        assert '"south"' in sql
        assert '"other"' in sql

    def test_events_sql_contains_named_range_partitions(self, gp_connection):
        sql = self._get_sql(gp_connection, 'events')
        assert 'PARTITION BY RANGE' in sql
        assert '"p2023"' in sql
        assert '"p2024"' in sql
        assert '"p2025"' in sql

    def test_events_sql_no_every_clause(self, gp_connection):
        sql = self._get_sql(gp_connection, 'events')
        assert 'EVERY' not in sql


# ===========================================================================
# 3. Historical-model fix — requires GP connection
# ===========================================================================

@requires_gp
class TestHistoricalModelFix:
    """
    Regression tests for the bug: during migrations Django passes historical
    (reconstructed) model classes that lack class-level attributes such as
    greenplum_partition.  The fix in schema.py falls back to apps.get_model().
    """

    def test_table_sql_with_missing_partition_attr(self, gp_connection):
        """
        If greenplum_partition is absent on the model instance, table_sql must
        still append the partition clause by fetching it from the app registry.

        Historical (reconstructed) models are *different* classes that share the
        real model's app_label/model_name but lack class-level attributes such
        as greenplum_partition.  We simulate one with a lightweight stand-in
        that reuses the real ``_meta`` yet defines no partition attribute, so
        the schema editor must recover it from the live app registry.
        """
        from testapp.models import Orders

        class HistoricalOrders:
            _meta = Orders._meta
            __module__ = Orders.__module__
            # Deliberately no ``greenplum_partition`` attribute.

        with gp_connection.schema_editor() as editor:
            sql, _ = editor.table_sql(HistoricalOrders)
            # table_sql() is pure SQL generation here; discard any deferred
            # statements so the context manager doesn't execute them on exit.
            editor.deferred_sql = []

        assert 'PARTITION BY RANGE' in sql, (
            "Expected partition clause even when model attr is missing; got:\n" + sql
        )

    def test_model_without_partition_attr_produces_no_partition_sql(self, gp_connection):
        """
        A model that genuinely has no greenplum_partition in the app registry
        should NOT get a partition clause (i.e. the fallback is safe).
        """
        from django.contrib.auth.models import Permission
        with gp_connection.schema_editor() as editor:
            sql, _ = editor.table_sql(Permission)
            # table_sql() is pure SQL generation here; discard any deferred
            # statements so the context manager doesn't execute them on exit.
            editor.deferred_sql = []
        assert 'PARTITION BY' not in sql


# ===========================================================================
# 4. Actual table creation — requires GP connection
# ===========================================================================

@requires_gp
class TestActualTableCreation:
    """
    End-to-end: call schema_editor.create_model() and verify the table
    appears in GP's information schema.
    """

    def test_create_orders_table(self, gp_connection, clean_gp_tables):
        from testapp.models import Orders
        with gp_connection.schema_editor() as editor:
            editor.create_model(Orders)
        assert 'testapp_orders' in _table_names(gp_connection)

    def test_create_sales_table(self, gp_connection, clean_gp_tables):
        from testapp.models import Sales
        with gp_connection.schema_editor() as editor:
            editor.create_model(Sales)
        assert 'testapp_sales' in _table_names(gp_connection)

    def test_create_events_table(self, gp_connection, clean_gp_tables):
        from testapp.models import Events
        with gp_connection.schema_editor() as editor:
            editor.create_model(Events)
        assert 'testapp_events' in _table_names(gp_connection)

    def test_orders_is_partitioned_in_gp(self, gp_connection, clean_gp_tables):
        """Verify GP metadata confirms the table is partitioned."""
        from testapp.models import Orders
        with gp_connection.schema_editor() as editor:
            editor.create_model(Orders)

        with gp_connection.cursor() as cur:
            partitioned = gp_connection.introspection.is_partitioned(
                cur, 'testapp_orders',
            )

        assert partitioned, "testapp_orders is not reported as partitioned by GP"

    def test_sales_is_partitioned_in_gp(self, gp_connection, clean_gp_tables):
        from testapp.models import Sales
        with gp_connection.schema_editor() as editor:
            editor.create_model(Sales)

        with gp_connection.cursor() as cur:
            partitioned = gp_connection.introspection.is_partitioned(
                cur, 'testapp_sales',
            )

        assert partitioned, "testapp_sales is not reported as partitioned by GP"


# ===========================================================================
# 5. Full migration — requires GP connection
# ===========================================================================

@requires_gp
class TestMigrationApplies:
    """
    Run manage.py migrate --database=gp and verify all testapp tables exist.
    Rolls back by running migrate testapp zero --database=gp afterwards.
    """

    @pytest.fixture(autouse=True)
    def _rollback(self, gp_connection):
        """Unapply testapp migrations before AND after each test."""
        from django.core.management import call_command
        call_command('migrate', 'testapp', 'zero', database='gp',
                     verbosity=0, interactive=False)
        yield
        call_command('migrate', 'testapp', 'zero', database='gp',
                     verbosity=0, interactive=False)

    def test_migrate_creates_orders(self, gp_connection):
        from django.core.management import call_command
        call_command('migrate', 'testapp', database='gp',
                     verbosity=0, interactive=False)
        assert 'testapp_orders' in _table_names(gp_connection)

    def test_migrate_creates_sales(self, gp_connection):
        from django.core.management import call_command
        call_command('migrate', 'testapp', database='gp',
                     verbosity=0, interactive=False)
        assert 'testapp_sales' in _table_names(gp_connection)

    def test_migrate_creates_events(self, gp_connection):
        from django.core.management import call_command
        call_command('migrate', 'testapp', database='gp',
                     verbosity=0, interactive=False)
        assert 'testapp_events' in _table_names(gp_connection)


# ===========================================================================
# 6. Stale migration state recovery — requires GP connection
# ===========================================================================

@requires_gp
class TestStaleStateRecovery:
    """
    Regression test for the report "migration stopped creating tables".

    Greenplum warehouses are often rebuilt out-of-band (the data tables are
    dropped directly) while Django's ``django_migrations`` bookkeeping lives on
    in the same database.  The migration is therefore still recorded as
    applied, so a plain ``migrate`` does nothing, and unapplying it used to
    abort on ``DROP TABLE`` for a table that no longer exists — leaving the user
    unable to recreate the tables.

    With the idempotent ``DROP TABLE IF EXISTS`` in the schema editor, the
    ``migrate <app> zero`` → ``migrate <app>`` recovery cycle succeeds and the
    tables are recreated.
    """

    @pytest.fixture(autouse=True)
    def _rollback(self, gp_connection):
        from django.core.management import call_command
        call_command('migrate', 'testapp', 'zero', database='gp',
                     verbosity=0, interactive=False)
        yield
        call_command('migrate', 'testapp', 'zero', database='gp',
                     verbosity=0, interactive=False)

    def test_migrate_recovers_after_tables_dropped_out_of_band(self, gp_connection):
        from django.core.management import call_command

        # 1. Apply the migration → tables exist, 0001 recorded as applied.
        call_command('migrate', 'testapp', database='gp',
                     verbosity=0, interactive=False)
        assert 'testapp_sales' in _table_names(gp_connection)

        # 2. Simulate a warehouse rebuild: drop the data tables directly while
        #    django_migrations still records 0001 as applied.
        with gp_connection.cursor() as cur:
            for t in ('testapp_orders', 'testapp_sales', 'testapp_events'):
                cur.execute('DROP TABLE IF EXISTS "%s" CASCADE' % t)
        assert 'testapp_sales' not in _table_names(gp_connection)

        # 3. Unapplying must NOT crash on the missing tables (idempotent DROP).
        call_command('migrate', 'testapp', 'zero', database='gp',
                     verbosity=0, interactive=False)

        # 4. Re-applying recreates every table.
        call_command('migrate', 'testapp', database='gp',
                     verbosity=0, interactive=False)
        names = _table_names(gp_connection)
        assert 'testapp_orders' in names
        assert 'testapp_sales' in names
        assert 'testapp_events' in names
