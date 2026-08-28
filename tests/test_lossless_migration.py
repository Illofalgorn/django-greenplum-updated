"""
Integration tests for the lossless-migration fallback.

Greenplum refuses several in-place ALTERs that PostgreSQL accepts — most
notably ``ALTER COLUMN ... TYPE`` on a column that participates in a
PRIMARY KEY / UNIQUE constraint (Greenplum folds the distribution key into
every UNIQUE constraint, producing a *composite* unique that its own ALTER
path cannot drop).  The schema editor detects the refusal and transparently
rebuilds the table: create ``new__<table>``, copy every row, drop the old
table and rename the new one into place, re-syncing identity sequences.

These tests verify that the rebuild is genuinely lossless.
"""
import pytest
from django.db import models

from tests.conftest import requires_gp


def _make_item_model(class_name, code_max_length):
    """Build a throwaway model mapped to a fixed GP table.

    Both the "before" and "after" models share ``db_table`` so the schema
    editor operates on the same physical table, but use distinct class names
    to avoid clashing in Django's model registry.
    """
    return type(
        class_name,
        (models.Model,),
        {
            '__module__': 'testapp.models',
            'code': models.CharField(max_length=code_max_length, unique=True),
            'name': models.CharField(max_length=50),
            'Meta': type('Meta', (), {
                'app_label': 'testapp',
                'db_table': 'testapp_lossless_item',
            }),
        },
    )


@requires_gp
class TestLosslessAlter:
    """The rebuild fallback must preserve all rows and keep identity working."""

    def _drop(self, conn):
        with conn.cursor() as cur:
            cur.execute('DROP TABLE IF EXISTS "testapp_lossless_item" CASCADE')

    def test_alter_unique_column_type_preserves_data(self, gp_connection):
        conn = gp_connection
        self._drop(conn)

        old_model = _make_item_model('LosslessItemBefore', 10)
        table = old_model._meta.db_table

        with conn.schema_editor() as editor:
            editor.create_model(old_model)

        try:
            # Seed data through the normal (autocommitting) connection.
            with conn.cursor() as cur:
                cur.execute(
                    'INSERT INTO "%s" ("code", "name") '
                    'VALUES (%%s, %%s), (%%s, %%s)' % table,
                    ['a', 'Alice', 'b', 'Bob'],
                )

            # Widen the *unique* column — Greenplum rejects the in-place ALTER,
            # so the schema editor must fall back to a full table rebuild.
            new_model = _make_item_model('LosslessItemAfter', 100)
            old_field = old_model._meta.get_field('code')
            new_field = new_model._meta.get_field('code')

            with conn.schema_editor() as editor:
                editor.alter_field(old_model, old_field, new_field)

            # 1. Every row survived, unchanged.
            with conn.cursor() as cur:
                cur.execute('SELECT "code", "name" FROM "%s" ORDER BY "code"' % table)
                assert cur.fetchall() == [('a', 'Alice'), ('b', 'Bob')]

            # 2. The widened type actually took effect (value longer than 10).
            long_code = 'x' * 40
            with conn.cursor() as cur:
                cur.execute(
                    'INSERT INTO "%s" ("code", "name") VALUES (%%s, %%s)' % table,
                    [long_code, 'Carol'],
                )
                cur.execute('SELECT count(*) FROM "%s"' % table)
                assert cur.fetchone()[0] == 3

            # 3. The identity sequence was re-synced: new ids don't collide.
            with conn.cursor() as cur:
                cur.execute('SELECT count(DISTINCT "id") FROM "%s"' % table)
                assert cur.fetchone()[0] == 3

            # 4. The unique constraint survived the rebuild.  Greenplum folds
            #    the distribution key into every UNIQUE constraint, so it is a
            #    *composite* UNIQUE(id, code) rather than UNIQUE(code); assert
            #    that a unique constraint covering "code" still exists.
            with conn.cursor() as cur:
                constraints = conn.introspection.get_constraints(cur, table)
            unique_on_code = [
                info for info in constraints.values()
                if info.get('unique') and 'code' in info.get('columns', [])
            ]
            assert unique_on_code, (
                "expected a UNIQUE constraint covering 'code' after the rebuild"
            )
        finally:
            self._drop(conn)
