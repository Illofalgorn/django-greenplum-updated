import pytest
from django.db import connections
from django_greenplum.psycopg_any import is_psycopg3, mogrify, sql
from tests.conftest import requires_gp


def test_psycopg_compatibility():
    """Verify that psycopg layer loads and works properly."""
    assert is_psycopg3 is True


@requires_gp
def test_compose_sql_and_mogrify(gp_connection):
    """Verify sql parameter substitution through compose_sql/mogrify."""
    ops = gp_connection.ops
    res = ops.compose_sql("SELECT %s, %s", [1, "test"])
    assert res == "SELECT 1, 'test'"


def test_schema_quote_value():
    """Verify schema editor value quoting."""
    conn = connections["gp"]
    schema_editor = conn.schema_editor()
    assert schema_editor.quote_value("hello") == "'hello'"
    assert schema_editor.quote_value(123) == "123"
    assert sql.quote("test'string") == "'test''string'"
