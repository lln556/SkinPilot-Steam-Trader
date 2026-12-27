"""One local G5 ledger snapshot. Never follow the application's database URL."""
from contextlib import closing
import os
from os import access, lstat, statvfs
from os.path import realpath
import re
import stat

from app import operation_mode


_FIELDS = ("purchases", "cost_minor", "archived", "pending_receipt",
           "settlements", "proceeds_minor", "run_count", "gift_intents")
_CONFIG = {"AETHERSWAP_READONLY_SOCKET", "AETHERSWAP_READONLY_DB", "AETHERSWAP_READONLY_USER",
           "PGPASSFILE"}
_CONFLICTS = ("PG", "POSTGRES_", "POSTGRESQL_", "DATABASE_", "DB_", "SQLALCHEMY_",
              "AETHERSWAP_DATABASE_", "AETHERSWAP_DB_", "AETHERSWAP_READONLY_")


def _connection_args():
    if operation_mode.is_readonly() is not True:
        raise ValueError
    if any(k.startswith(_CONFLICTS) and k not in _CONFIG for k in os.environ):
        raise ValueError
    host = os.environ["AETHERSWAP_READONLY_SOCKET"]
    db = os.environ["AETHERSWAP_READONLY_DB"]
    user = os.environ["AETHERSWAP_READONLY_USER"]
    path = os.environ["PGPASSFILE"]
    if (host not in ("/drill-sock", "/run/aetherswap-pg")
            or path not in ("/pgpass", "/run/secrets/pgpass")
            or not all(re.fullmatch("[a-z][a-z0-9_]{0,62}", s) for s in (db, user))):
        raise ValueError
    if realpath(host, strict=True) != host or realpath(path, strict=True) != path:
        raise ValueError
    # 0400 is not enough when the file owner can chmod it again.
    if any(not statvfs(p).f_flag & os.ST_RDONLY for p in (host, path)):
        raise ValueError
    # Let libpq read the credential. Never open it here.
    f = lstat(path)
    if (not stat.S_ISREG(f.st_mode) or stat.S_IMODE(f.st_mode) not in (0o400, 0o600)
            or f.st_uid != os.geteuid() or f.st_nlink != 1 or not f.st_size
            or not access(path, os.R_OK) or access(path, os.W_OK)):
        raise ValueError
    return dict(host=host, port=5432, dbname=db, user=user, passfile=path,
                require_auth="scram-sha-256", connect_timeout=3, autocommit=True,
                options="-c search_path=pg_catalog -c row_security=off -c lock_timeout=500 "
                        "-c statement_timeout=2500 -c transaction_timeout=5000")


# Do not set default_transaction_read_only on the client: check the login default
# independently of BEGIN READ ONLY. Effective privileges include PUBLIC grants.
_GUARD = """
SELECT current_database() = %s AND current_user = %s AND session_user = current_user
   AND current_setting('server_version_num')::int BETWEEN 180000 AND 189999
   AND inet_server_addr() IS NULL AND inet_client_addr() IS NULL
   AND current_setting('default_transaction_read_only') = 'on'
   AND current_setting('transaction_read_only') = 'on'
   AND current_setting('transaction_isolation') = 'repeatable read'
   AND current_setting('search_path') = 'pg_catalog' AND pg_my_temp_schema() = 0
   AND r.rolcanlogin AND NOT (r.rolsuper OR r.rolcreatedb OR r.rolcreaterole
                              OR r.rolinherit OR r.rolreplication OR r.rolbypassrls)
   AND NOT EXISTS (SELECT FROM pg_auth_members WHERE member = r.oid)
   AND NOT EXISTS (SELECT FROM pg_shdepend WHERE refclassid = 'pg_authid'::regclass
                   AND refobjid = r.oid AND deptype = 'o')
   AND NOT has_database_privilege(current_database(), 'CREATE,TEMPORARY,CONNECT WITH GRANT OPTION')
   AND has_schema_privilege('public', 'USAGE')
   AND NOT EXISTS (SELECT FROM pg_namespace WHERE has_schema_privilege(oid, 'CREATE,USAGE WITH GRANT OPTION'))
   AND NOT EXISTS (SELECT FROM pg_tablespace WHERE has_tablespace_privilege(oid, 'CREATE'))
   AND NOT EXISTS (SELECT FROM pg_proc WHERE
                   (prosecdef OR proname IN ('lo_create', 'lo_creat', 'lo_from_bytea'))
                   AND has_function_privilege(oid, 'EXECUTE'))
   AND NOT EXISTS (SELECT FROM pg_parameter_acl p, aclexplode(p.paracl) a
                   WHERE a.grantee IN (0, r.oid))
   AND NOT EXISTS (SELECT FROM pg_largeobject_metadata m, aclexplode(m.lomacl) a
                   WHERE a.grantee IN (0, r.oid) AND (a.privilege_type = 'UPDATE' OR a.is_grantable))
   AND NOT EXISTS (
       SELECT FROM pg_class c
       -- PostgreSQL grants PUBLIC update on its session-settings view.
       WHERE c.oid <> 'pg_catalog.pg_settings'::regclass AND CASE
         WHEN c.relkind = 'S' THEN has_sequence_privilege(c.oid, 'USAGE,UPDATE,SELECT WITH GRANT OPTION')
         WHEN c.relkind IN ('r','v','m','p','f') THEN
             has_table_privilege(c.oid, 'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER,MAINTAIN,SELECT WITH GRANT OPTION')
             OR has_any_column_privilege(c.oid, 'INSERT,UPDATE,REFERENCES,SELECT WITH GRANT OPTION')
         ELSE false END)
   AND 4 = (SELECT count(*) FROM pg_class
            WHERE relnamespace = 'public'::regnamespace AND relkind = 'r' AND relpersistence = 'p'
              AND relname IN ('purchase','tradesettlement','buyrun','giftintent')
              AND NOT (relrowsecurity OR relispartition OR relhassubclass OR relhasrules)
              AND has_schema_privilege(relnamespace, 'USAGE'))
   -- The observer has exactly seven column grants, not a general reader.
   AND NOT EXISTS (
       SELECT FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname NOT IN ('pg_catalog','information_schema')
          AND CASE WHEN c.relkind = 'S' THEN has_sequence_privilege(c.oid,'SELECT')
                   WHEN c.relkind IN ('r','v','m','p','f') THEN has_table_privilege(c.oid,'SELECT')
                   ELSE false END)
   AND ARRAY['public.buyrun.id','public.giftintent.id','public.purchase.archived_at',
             'public.purchase.pending_receipt','public.purchase.price','public.tradesettlement.currency',
             'public.tradesettlement.proceeds_minor'] = ARRAY(
       SELECT n.nspname || '.' || c.relname || '.' || a.attname AS field
         FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
         JOIN pg_attribute a ON a.attrelid = c.oid
        WHERE n.nspname NOT IN ('pg_catalog','information_schema')
          AND c.relkind IN ('r','v','m','p','f') AND a.attnum > 0 AND NOT a.attisdropped
          AND has_column_privilege(c.oid, a.attnum, 'SELECT')
        ORDER BY (n.nspname || '.' || c.relname || '.' || a.attname) COLLATE "C")
   AND 4 = (SELECT count(*) FROM pg_attribute
            WHERE attrelid = 'public.purchase'::regclass AND NOT attisdropped
              AND attname IN ('run_id','app_id','platform','fulfillment'))
FROM pg_roles r WHERE r.rolname = current_user
"""

_SUMMARY = """
SELECT count(*),
       CASE WHEN count(*) FILTER (WHERE price IS NULL OR price <= 0
                 OR price::text::numeric <> round(price::text::numeric, 2)) = 0
            THEN coalesce(sum(price::text::numeric * 100), 0)::bigint END,
       count(*) FILTER (WHERE archived_at IS NOT NULL),
       count(*) FILTER (WHERE pending_receipt IS TRUE),
       (SELECT count(*) FROM ONLY public.tradesettlement),
       (SELECT coalesce(sum(proceeds_minor), 0)::bigint FROM ONLY public.tradesettlement
         WHERE currency = 'CNY'),
       (SELECT count(id) FROM ONLY public.buyrun),
       (SELECT count(id) FROM ONLY public.giftintent)
FROM ONLY public.purchase
"""


def read_summary() -> dict[str, int]:
    """Return only aggregate integers, or a fixed error without driver diagnostics."""
    try:
        args = _connection_args()
        import psycopg

        with closing(psycopg.connect(**args)) as conn:
            conn.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
            guard = conn.execute(_GUARD, (args["dbname"], args["user"])).fetchone()
            if len(guard) != 1 or guard[0] is not True:
                raise ValueError
            row = conn.execute(_SUMMARY).fetchone()
            conn.execute("ROLLBACK")
        if any(type(n) is not int or not 0 <= n < 2**63 for n in row):
            raise ValueError
        return dict(zip(_FIELDS, row, strict=True))
    except Exception:
        raise RuntimeError("Read-only ledger unavailable") from None
