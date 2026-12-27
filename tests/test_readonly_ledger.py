"""G5 unit contract. No libpq, credentials, filesystem mounts or database required."""
import os
import stat
import sys
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from app import operation_mode, readonly_ledger

ENV = {
    "AETHERSWAP_READONLY_SOCKET": "/drill-sock",
    "AETHERSWAP_READONLY_DB": "migration_123",
    "AETHERSWAP_READONLY_USER": "drill_read",
    "PGPASSFILE": "/pgpass",
}
ROW = (2, 250, 1, 2, 1, 120, 0, 0)


@pytest.fixture
def reader(monkeypatch):
    monkeypatch.setattr(operation_mode, "is_readonly", lambda: True, raising=False)
    connect = Mock()
    monkeypatch.setitem(sys.modules, "psycopg", SimpleNamespace(connect=connect))
    connect.return_value.execute.return_value.fetchone.side_effect = [(True,), ROW]
    info = SimpleNamespace(st_mode=stat.S_IFREG | 0o400, st_uid=os.geteuid(), st_size=64, st_nlink=1)
    monkeypatch.setattr(readonly_ledger, "lstat", Mock(return_value=info))
    monkeypatch.setattr(readonly_ledger, "realpath", lambda path, **kw: path)
    monkeypatch.setattr(readonly_ledger, "access", lambda path, mode: mode == os.R_OK)
    monkeypatch.setattr(readonly_ledger, "statvfs", lambda path: SimpleNamespace(f_flag=os.ST_RDONLY), raising=False)
    with patch.dict(os.environ, ENV, clear=True):
        yield connect


def test_mode_checked_before_files_or_connection(reader, monkeypatch):
    monkeypatch.setattr(operation_mode, "is_readonly", lambda: False)
    with pytest.raises(RuntimeError):
        readonly_ledger.read_summary()
    readonly_ledger.lstat.assert_not_called()
    reader.assert_not_called()


@pytest.mark.parametrize("key", ENV)
def test_no_implicit_connection_defaults(reader, key):
    del os.environ[key]
    with pytest.raises(RuntimeError):
        readonly_ledger.read_summary()
    reader.assert_not_called()


@pytest.mark.parametrize("key", [
    "PGHOST", "PGHOSTADDR", "PGOPTIONS", "PGSERVICE", "PGSERVICEFILE", "PGPASSWORD",
    "PGPORT", "PGUSER", "PGDATABASE", "PGFUTURE", "AETHERSWAP_DATABASE_URL",
    "DATABASE_URL", "POSTGRES_PASSWORD", "AETHERSWAP_READONLY_URL",
])
def test_refuse_ambient_configuration_even_when_empty(reader, key):
    os.environ[key] = ""
    with pytest.raises(RuntimeError):
        readonly_ledger.read_summary()
    reader.assert_not_called()


@pytest.mark.parametrize("key,value", [
    ("AETHERSWAP_READONLY_SOCKET", "localhost"),
    ("AETHERSWAP_READONLY_SOCKET", "/drill-sock,127.0.0.1"),
    ("AETHERSWAP_READONLY_SOCKET", "/drill-sock/../other"),
    ("PGPASSFILE", "/tmp/pgpass"),
    ("PGPASSFILE", "/run/secrets/../pgpass"),
    ("AETHERSWAP_READONLY_DB", "host=example.invalid"),
    ("AETHERSWAP_READONLY_DB", "postgresql://other"),
    ("AETHERSWAP_READONLY_DB", "foo\n"),
    ("AETHERSWAP_READONLY_USER", "_reader"),
    ("AETHERSWAP_READONLY_USER", "ReAd"),
    ("AETHERSWAP_READONLY_USER", "u" * 64),
    ("AETHERSWAP_READONLY_USER", "a１"),
])
def test_reject_non_literal_connection_values(reader, key, value):
    os.environ[key] = value
    with pytest.raises(RuntimeError):
        readonly_ledger.read_summary()
    reader.assert_not_called()


@pytest.mark.parametrize("change", [
    {"st_mode": stat.S_IFLNK | 0o400}, {"st_mode": stat.S_IFIFO | 0o400},
    {"st_mode": stat.S_IFREG | 0o440}, {"st_mode": stat.S_IFREG | 0o644},
    {"st_mode": stat.S_IFREG | 0o500}, {"st_uid": os.geteuid() + 1},
    {"st_size": 0}, {"st_nlink": 2},
])
def test_passfile_must_be_private_regular_and_owned(reader, change):
    vars(readonly_ledger.lstat.return_value).update(change)
    with pytest.raises(RuntimeError):
        readonly_ledger.read_summary()
    reader.assert_not_called()


@pytest.mark.parametrize("allowed", [True, False])
def test_writable_or_unreadable_passfile_rejected(reader, monkeypatch, allowed):
    monkeypatch.setattr(readonly_ledger, "access", lambda path, mode: allowed)
    with pytest.raises(RuntimeError):
        readonly_ledger.read_summary()
    reader.assert_not_called()


def test_no_path_redirection(reader, monkeypatch):
    monkeypatch.setattr(readonly_ledger, "realpath", lambda path, **kw: "/other")
    with pytest.raises(RuntimeError):
        readonly_ledger.read_summary()
    reader.assert_not_called()


@pytest.mark.parametrize("socket,passfile,permissions", [
    ("/drill-sock", "/pgpass", 0o600),  # read-only bind mount
    ("/run/aetherswap-pg", "/run/secrets/pgpass", 0o400),
])
def test_single_guarded_snapshot_and_only_integer_projection(reader, socket, passfile, permissions):
    os.environ.update(AETHERSWAP_READONLY_SOCKET=socket, PGPASSFILE=passfile)
    readonly_ledger.lstat.return_value.st_mode = stat.S_IFREG | permissions
    assert readonly_ledger.read_summary() == {
        "purchases": 2, "cost_minor": 250, "archived": 1, "pending_receipt": 2,
        "settlements": 1, "proceeds_minor": 120, "run_count": 0, "gift_intents": 0,
    }
    reader.assert_called_once()
    assert not reader.call_args.args
    kw = reader.call_args.kwargs
    assert (kw["host"], kw["port"], kw["passfile"]) == (socket, 5432, passfile)
    assert (kw["dbname"], kw["user"]) == ("migration_123", "drill_read")
    assert "password" not in kw and kw["require_auth"] == "scram-sha-256"
    assert kw["autocommit"] and 0 < kw["connect_timeout"] <= 5
    for option in ("search_path=pg_catalog", "statement_timeout=", "lock_timeout=", "row_security=off"):
        assert option in kw["options"]
    assert "default_transaction_read_only" not in kw["options"]

    conn = reader.return_value
    begin, guard, summary, rollback = conn.execute.call_args_list
    assert begin.args == ("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY",)
    assert rollback.args == ("ROLLBACK",)
    sql, params = guard.args
    assert params == ("migration_123", "drill_read")
    assert sql.strip().startswith("SELECT")
    for item in (
        "current_database()", "current_user", "session_user", "inet_server_addr()",
        "default_transaction_read_only", "'transaction_read_only'", "search_path",
        "rolsuper", "rolinherit", "rolcreatedb", "rolcreaterole", "rolreplication", "rolbypassrls",
        "pg_auth_members", "pg_shdepend", "has_database_privilege", "TEMPORARY",
        "has_schema_privilege", "has_table_privilege", "has_any_column_privilege",
        "has_sequence_privilege", "MAINTAIN", "pg_parameter_acl", "pg_largeobject_metadata",
        "relkind", "relrowsecurity", "fulfillment", "lo_create", "lo_creat", "lo_from_bytea",
        "server_version_num", "has_column_privilege",
    ):
        assert item in sql
    query, = summary.args
    assert query.strip().startswith("SELECT")
    for table in ("purchase", "tradesettlement", "buyrun", "giftintent"):
        assert "ONLY public." + table in query
    assert "price::text::numeric" in query and "proceeds_minor" in query
    assert "currency = 'CNY'" in query
    assert "account_id" not in query and "order_id" not in query
    conn.close.assert_called_once()


@pytest.mark.parametrize("result", [None, (False,), (None,), (1,), (True, False)])
def test_unsafe_or_inconclusive_session_never_reads_ledger(reader, result):
    conn = reader.return_value
    conn.execute.return_value.fetchone.side_effect = [result, ROW]
    with pytest.raises(RuntimeError):
        readonly_ledger.read_summary()
    assert conn.execute.call_count == 2
    conn.close.assert_called_once()


@pytest.mark.parametrize("result", [
    None, ROW[:-1], ROW + ("extra",), (True,) * 8, ("1",) * 8, (-1,) * 8, (2**63,) * 8,
])
def test_no_partial_or_coerced_response(reader, result):
    reader.return_value.execute.return_value.fetchone.side_effect = [(True,), result]
    with pytest.raises(RuntimeError):
        readonly_ledger.read_summary()
    reader.return_value.close.assert_called_once()


@pytest.mark.parametrize("failure", ["file", "connect", "query"])
def test_failure_redacted_and_no_retry(reader, failure, capsys, caplog):
    error = OSError("sensitive-connection-detail")
    if failure == "file":
        readonly_ledger.lstat.side_effect = error
    elif failure == "connect":
        reader.side_effect = error
    else:
        reader.return_value.execute.return_value.fetchone.side_effect = [(True,), error]
    with pytest.raises(RuntimeError) as caught:
        readonly_ledger.read_summary()
    assert "sensitive-connection-detail" not in str(caught.value) + str(capsys.readouterr()) + caplog.text
    assert reader.call_count == int(failure != "file")
    if failure == "query":
        reader.return_value.close.assert_called_once()

@pytest.mark.parametrize("writable", ["/drill-sock", "/pgpass"])
def test_0400_on_a_writable_mount_is_not_a_readonly_secret(reader, monkeypatch, writable):
    monkeypatch.setattr(readonly_ledger, "statvfs",
                        lambda p: SimpleNamespace(f_flag=0 if p == writable else os.ST_RDONLY), raising=False)
    with pytest.raises(RuntimeError):
        readonly_ledger.read_summary()
    reader.assert_not_called()
