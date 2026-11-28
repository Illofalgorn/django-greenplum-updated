"""
Pytest configuration and shared fixtures for django-greenplum-updated tests.
"""
import os

import pytest

#: Greenplum port used by the tests.  Defaults to 5439 (the Greenplum 7
#: docker-compose service) but can be overridden via the GP_PORT env var
#: (e.g. GP_PORT=5433 to run the suite against the Greenplum 6 service).
GP_PORT = int(os.environ.get('GP_PORT', '5439'))


def _gp_available() -> bool:
    """Return True if Greenplum is reachable (used by docker-compose service)."""
    try:
        try:
            import psycopg
            conn = psycopg.connect(
                host='127.0.0.1',
                port=GP_PORT,
                user='gpadmin',
                password='pivotal',
                dbname='default',
                connect_timeout=3,
            )
        except ImportError:
            import psycopg2
            conn = psycopg2.connect(
                host='127.0.0.1',
                port=GP_PORT,
                user='gpadmin',
                password='pivotal',
                dbname='default',
                connect_timeout=3,
            )
        conn.close()
        return True
    except Exception:
        return False


#: Module-level flag; evaluated once at collection time.
GP_AVAILABLE = _gp_available()

#: Convenience decorator — skip a test when GP is not reachable.
requires_gp = pytest.mark.skipif(
    not GP_AVAILABLE,
    reason="Greenplum not reachable at 127.0.0.1:%d — start the docker-compose service" % GP_PORT,
)


@pytest.fixture(scope='session')
def gp_connection(django_db_blocker):
    """
    Return the Django database connection for the 'gp' alias.
    Skips the test if Greenplum is not available.

    These are *integration* tests that talk to a real, externally managed
    Greenplum instance (not Django's throwaway test database), so we lift
    pytest-django's database-access guard for their whole session.
    """
    if not GP_AVAILABLE:
        pytest.skip("Greenplum not reachable")
    from django.db import connections
    with django_db_blocker.unblock():
        yield connections['gp']


@pytest.fixture
def clean_gp_tables(gp_connection):
    """
    Drop the testapp partition tables before and after a test so that
    CREATE TABLE commands don't fail on duplicate names.
    """
    _drop_tables(gp_connection)
    yield
    _drop_tables(gp_connection)


def _drop_tables(conn):
    tables = ['testapp_orders', 'testapp_sales', 'testapp_events']
    with conn.cursor() as cur:
        for t in tables:
            cur.execute('DROP TABLE IF EXISTS "%s" CASCADE' % t)
