"""A SELECT-only connection to the retained PG ledger. No fallback credentials."""
from functools import lru_cache
import os
import socket
from pathlib import Path
import stat

from sqlalchemy import create_engine, event

from app.operation_mode import is_console

_SOCKET = Path("/run/aether-pg")
_PASS = Path("/run/secrets/pgpass")
_ROLE = "aether_console_ro"
_DATABASE = "aetherswap"

# Check effective permissions, not just the role name. Never allow a connection
# with schema ownership, inherited privileges, write grants, or a different DB.
_CHECK = """
SELECT current_database() = %s AND current_user = %s AND session_user = current_user
 AND current_setting('transaction_read_only') = 'on'
 AND current_setting('default_transaction_read_only') = 'on'
 AND current_setting('server_version_num')::int BETWEEN 180000 AND 189999
 AND r.rolcanlogin AND NOT (r.rolsuper OR r.rolcreatedb OR r.rolcreaterole OR
                             r.rolinherit OR r.rolreplication OR r.rolbypassrls)
 AND NOT EXISTS (SELECT FROM pg_auth_members WHERE member = r.oid)
 AND NOT EXISTS (SELECT FROM pg_shdepend WHERE refclassid = 'pg_authid'::regclass
                 AND refobjid = r.oid AND deptype = 'o')
 AND NOT has_database_privilege(current_database(),'CREATE')
 AND NOT EXISTS (SELECT FROM pg_namespace n WHERE has_schema_privilege(n.oid,'CREATE')
                 AND n.nspname !~ '^pg_(toast_)?temp_')
 AND NOT EXISTS (SELECT FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
    WHERE n.nspname='public' AND c.relkind IN ('r','p','v','f','m')
    AND (has_table_privilege(c.oid,'INSERT,UPDATE,DELETE,TRUNCATE,TRIGGER,REFERENCES,MAINTAIN')
         OR has_any_column_privilege(c.oid,'INSERT,UPDATE,REFERENCES')))
 AND NOT EXISTS (SELECT FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
    WHERE n.nspname='public' AND CASE WHEN c.relkind='S' THEN has_sequence_privilege(c.oid,'USAGE,UPDATE') ELSE false END)
 AND has_table_privilege('public.purchase','SELECT')
 AND has_table_privilege('public.buyrun','SELECT')
 AND has_table_privilege('public.tradesettlement','SELECT')
FROM pg_roles r WHERE r.rolname = current_user
"""


def _check_role(connection, *_):
    try:
        with connection.cursor() as cursor:
            cursor.execute(_CHECK, (_DATABASE, _ROLE))
            if cursor.fetchone() != (True,):
                raise RuntimeError("Console role or database verification failed")
    finally:
        connection.rollback()


def _isolated():
    return {name for _, name in socket.if_nameindex()} == {"lo"}


def _validate_mounts():
    if not is_console() or not _isolated():
        raise RuntimeError("Console requires an isolated network namespace")
    for path in (_SOCKET, _PASS, Path(__file__).resolve().parents[1] / "config"):
        if path.resolve(strict=True) != path or not os.statvfs(path).f_flag & os.ST_RDONLY:
            raise RuntimeError("Console mounts must be immutable")
    st = _PASS.stat()
    if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_nlink != 1
            or stat.S_IMODE(st.st_mode) not in (0o400, 0o600) or not st.st_size
            or not (_SOCKET / ".s.PGSQL.5432").is_socket()):
        raise RuntimeError("Console socket or passfile is invalid")


@lru_cache(maxsize=1)
def console_engine():
    try:
        _validate_mounts()
    except OSError:
        raise RuntimeError("Console mounts not ready") from None
    engine = create_engine(
        "postgresql+psycopg://", pool_size=4, max_overflow=4, pool_timeout=5,
        pool_pre_ping=True, pool_recycle=240, hide_parameters=True,
        connect_args=dict(host=str(_SOCKET), port=5432, user=_ROLE, dbname=_DATABASE,
                          passfile=str(_PASS), require_auth="scram-sha-256", connect_timeout=4,
                          options="-c search_path=pg_catalog,public -c row_security=off "
                                  "-c lock_timeout=1000 -c statement_timeout=10000 "
                                  "-c idle_in_transaction_session_timeout=15000"),
    )
    event.listen(engine, "checkout", _check_role)
    return engine


def check_connection():
    with console_engine().connect() as conn:
        conn.exec_driver_sql("SELECT run_id, platform, app_id, fulfillment FROM public.purchase LIMIT 0")
