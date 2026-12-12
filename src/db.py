import psycopg

APP_NAME = "pg-universal-replicator"


def connect(uri: str, *, autocommit: bool = True):
    """Open a connection.

    autocommit=True is required: CREATE/DROP SUBSCRIPTION, REINDEX DATABASE and
    pg_create_logical_replication_slot cannot run inside a transaction block, and psycopg 3
    refuses to flip `autocommit` once a connection has already run a query (which the
    original code tried to do).
    """
    return psycopg.connect(uri, autocommit=autocommit, application_name=APP_NAME, connect_timeout=30)
