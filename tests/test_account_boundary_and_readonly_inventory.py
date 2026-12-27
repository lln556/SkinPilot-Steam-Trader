"""Synthetic tests for Issue 06 (account boundary/cache isolation) and Issue 13 (read-only inventory GET)."""
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import accounts, sell_pipeline, state
from app.routes import auth, inventory
from app.services import receipt_reconciliation as receipt
from app.services import steam_auth, workers


@pytest.fixture
def isolated_accounts(monkeypatch, tmp_path):
    accounts_file = tmp_path / "accounts.json"
    monkeypatch.setattr(accounts, "_ACCOUNTS_FILE", accounts_file)
    monkeypatch.setattr(accounts, "_cache", None)
    accounts.replace_all({
        "accounts": [
            {
                "id": "a",
                "username": "user_a",
                "password": "pw_a",
                "steam_id": "111111",
                "display_name": "Account A",
                "avatar_url": "https://example.invalid/a.jpg",
            },
            {
                "id": "b",
                "username": "user_b",
                "password": "",
                "steam_id": "222222",
                "display_name": "Account B",
                "avatar_url": "",
            },
        ],
        "current_id": "a",
    })
    return accounts_file


@pytest.fixture
def isolated_state(monkeypatch):
    fresh = state.State()
    monkeypatch.setattr(state, "_instance", fresh)
    return fresh


def test_failed_verify_of_candidate_keeps_active_account_and_cache(
    monkeypatch, isolated_accounts, isolated_state
):
    saved_creds = {
        "cookies": "sessionid=sa; steamLoginSecure=111111%7C%7Ctok-a",
        "session_id": "sa",
        "steam_id": "111111",
    }
    monkeypatch.setattr(steam_auth, "get_steam_credentials", lambda: dict(saved_creds))
    monkeypatch.setattr(state, "_get_steam_credentials_safe", lambda: dict(saved_creds), raising=False)
    monkeypatch.setattr(steam_auth, "load_app_config_validated", lambda: {})
    monkeypatch.setattr(steam_auth, "log", lambda *_a, **_k: None)

    state.set_inventory([{"assetid": "a-1", "name": "A-only", "appid": 730}])

    result = steam_auth.verify_steam_auto_login("b")

    assert result["ok"] is False
    assert result["status"] == "no_creds"
    assert accounts.get_current_id() == "a"
    assert [item["name"] for item in state.get_inventory()] == ["A-only"]


def test_successful_verify_switches_atomically_and_invalidates_old_cache(
    monkeypatch, isolated_accounts, isolated_state
):
    accounts.update_account("b", password="pw_b")
    saved_creds = {
        "cookies": "sessionid=sa; steamLoginSecure=111111%7C%7Ctok-a",
        "session_id": "sa",
        "steam_id": "111111",
    }

    def save_creds(cookies, session_id, steam_id=None):
        saved_creds["cookies"] = cookies
        saved_creds["session_id"] = session_id
        saved_creds["steam_id"] = steam_id or ""

    monkeypatch.setattr(steam_auth, "get_steam_credentials", lambda: dict(saved_creds))
    monkeypatch.setattr(steam_auth, "update_steam_creds", save_creds)
    monkeypatch.setattr(state, "_get_steam_credentials_safe", lambda: dict(saved_creds), raising=False)
    monkeypatch.setattr(steam_auth, "load_app_config_validated", lambda: {})
    monkeypatch.setattr(steam_auth, "_verify_steam_cookies_valid", lambda *_a: False)
    monkeypatch.setattr(
        steam_auth,
        "_do_steampy_login",
        lambda *_a: (True, "", {"sessionid": "sb", "steamLoginSecure": "222222%7C%7Ctok-b"}),
    )
    monkeypatch.setattr(steam_auth, "fetch_steam_profile_via_api", lambda *_a: ("Account B", ""))
    monkeypatch.setattr(steam_auth, "log", lambda *_a, **_k: None)

    state.set_inventory([{"assetid": "a-1", "name": "A-only", "appid": 730}])

    result = steam_auth.verify_steam_auto_login("b")

    assert result["ok"] is True
    assert result["status"] == "auto_ok"
    assert accounts.get_current_id() == "b"
    assert saved_creds["steam_id"] == "222222"
    assert state.get_inventory() == []


def test_manual_steam_cookie_rejects_mismatched_steam_id_and_preserves_binding(
    monkeypatch, isolated_accounts, isolated_state
):
    writes = Mock()
    monkeypatch.setattr(auth, "update_steam_creds", writes)
    monkeypatch.setattr(auth, "fetch_steam_profile_via_api", lambda *_a: ("Account B", "avatar-b"))

    result = auth.api_auth_manual_cookie(
        "steam",
        auth.ManualCookieBody(cookies="sessionid=sb; steamLoginSecure=222222%7C%7Ctok-b"),
    )

    assert result["ok"] is False
    assert result["code"] == "account_mismatch"
    writes.assert_not_called()
    assert accounts.get_account("a")["steam_id"] == "111111"
    assert accounts.get_account("a")["display_name"] == "Account A"


def test_manual_steam_cookie_rejects_spoofed_body_steam_id_and_invalid_cookie_id(
    monkeypatch, isolated_accounts, isolated_state
):
    writes = Mock()
    monkeypatch.setattr(auth, "update_steam_creds", writes)
    monkeypatch.setattr(auth, "fetch_steam_profile_via_api", lambda *_a: ("", ""))

    spoofed = auth.api_auth_manual_cookie(
        "steam",
        auth.ManualCookieBody(
            cookies="sessionid=sb; steamLoginSecure=222222%7C%7Ctok-b",
            steam_id="111111",
        ),
    )
    assert spoofed["ok"] is False
    assert spoofed["code"] == "account_mismatch"

    invalid = auth.api_auth_manual_cookie(
        "steam",
        auth.ManualCookieBody(
            cookies="sessionid=sa; steamLoginSecure=not-numeric%7C%7Ctok",
            steam_id="111111",
        ),
    )
    assert invalid["ok"] is False
    assert invalid["code"] == "invalid_steam_id"
    writes.assert_not_called()
    assert accounts.get_account("a")["steam_id"] == "111111"


def test_manual_steam_cookie_accepts_matching_steam_id_and_invalidates_stale_cache(
    monkeypatch, isolated_accounts, isolated_state
):
    saved_creds = {
        "cookies": "sessionid=old; steamLoginSecure=111111%7C%7Cold",
        "session_id": "old",
        "steam_id": "111111",
    }

    def save_creds(cookies, session_id, steam_id=None):
        saved_creds["cookies"] = cookies
        saved_creds["session_id"] = session_id
        saved_creds["steam_id"] = steam_id or ""

    monkeypatch.setattr(auth, "update_steam_creds", save_creds)
    monkeypatch.setattr(auth, "fetch_steam_profile_via_api", lambda *_a: ("", ""))
    monkeypatch.setattr(state, "_get_steam_credentials_safe", lambda: dict(saved_creds), raising=False)

    state.set_inventory([{"assetid": "stale", "name": "Stale Item", "appid": 730}])

    result = auth.api_auth_manual_cookie(
        "steam",
        auth.ManualCookieBody(cookies="sessionid=new; steamLoginSecure=111111%7C%7Cnew-tok"),
    )

    assert result["ok"] is True
    assert result["steam_id"] == "111111"
    assert saved_creds["session_id"] == "new"
    assert accounts.get_account("a")["display_name"] == "Account A"
    assert state.get_inventory() == []


def test_inventory_cache_isolated_by_account_game_and_session_version(
    monkeypatch, isolated_accounts, isolated_state
):
    creds = {"cookies": "sessionid=s1; steamLoginSecure=111111%7C%7Cv1", "steam_id": "111111"}
    monkeypatch.setattr(state, "_get_steam_credentials_safe", lambda: dict(creds), raising=False)

    state.set_inventory([{"assetid": "cs2-a", "name": "CS2 Item", "appid": 730}])
    assert [i["assetid"] for i in state.get_inventory(app_id=730)] == ["cs2-a"]
    assert state.get_inventory(app_id=570) == []

    # Switching active account hides A's cache immediately.
    accounts.set_current("b")
    assert state.get_inventory(app_id=730) == []

    # Switching back to A with rotated session credentials does not serve v1 cache.
    accounts.set_current("a")
    creds["cookies"] = "sessionid=s2; steamLoginSecure=111111%7C%7Cv2"
    assert state.get_inventory(app_id=730) == []


def test_delayed_inventory_response_from_a_dropped_after_switch_to_b(
    monkeypatch, isolated_accounts, isolated_state
):
    creds = {"cookies": "sessionid=sa; steamLoginSecure=111111%7C%7Ctok-a", "steam_id": "111111"}
    monkeypatch.setattr(state, "_get_steam_credentials_safe", lambda: dict(creds), raising=False)
    monkeypatch.setattr(inventory, "is_steam_background_allowed", lambda: True)
    monkeypatch.setattr(inventory, "_enrich_inventory_with_steam_prices", lambda *_a: None)
    monkeypatch.setattr(inventory, "log", lambda *_a, **_k: None)

    def delayed_scan():
        accounts.set_current("b")
        return True, [{"assetid": "a-1", "name": "A-only", "appid": 730}], ""

    monkeypatch.setattr(inventory, "scan_cs2_inventory", delayed_scan)

    result = inventory.api_inventory(refresh=True)

    assert result["items"] == []
    assert result["source"] == "cache"
    assert result["auth_status"] == "account_changed"
    assert result["account_id"] == "b"
    assert state.get_inventory() == []


def test_uncached_inventory_get_never_schedules_sell_assessment(
    monkeypatch, isolated_accounts, isolated_state
):
    creds = {"cookies": "sessionid=sa; steamLoginSecure=111111%7C%7Ctok-a", "steam_id": "111111"}
    monkeypatch.setattr(state, "_get_steam_credentials_safe", lambda: dict(creds), raising=False)
    monkeypatch.setattr(inventory, "is_steam_background_allowed", lambda: True)
    monkeypatch.setattr(inventory, "_enrich_inventory_with_steam_prices", lambda *_a: None)
    monkeypatch.setattr(inventory, "log", lambda *_a, **_k: None)
    monkeypatch.setattr(
        inventory,
        "scan_cs2_inventory",
        lambda: (True, [{"assetid": "a-1", "name": "AK-47", "appid": 730, "can_sell": True}], ""),
    )

    sell_calls = []
    monkeypatch.setattr(sell_pipeline, "run_sell_phase_on_inventory_update", sell_calls.append)
    from app import pipeline
    monkeypatch.setattr(pipeline, "run_sell_phase_on_inventory_update", sell_calls.append)
    if hasattr(inventory, "run_sell_phase_on_inventory_update"):
        monkeypatch.setattr(inventory, "run_sell_phase_on_inventory_update", sell_calls.append)

    first = inventory.api_inventory(refresh=False)
    second = inventory.api_inventory(refresh=True)

    assert first["source"] == "live"
    assert first["account_id"] == "a"
    assert first["steam_id"] == "111111"
    assert isinstance(first["updated_at"], float)
    assert second["source"] == "live"
    assert sell_calls == []


def test_background_worker_deduplicates_inventory_events_and_matches_zero_or_multi_tabs(
    monkeypatch, isolated_accounts, isolated_state
):
    from app import receive_flow

    creds = {"cookies": "sessionid=sa; steamLoginSecure=111111%7C%7Ctok-a", "steam_id": "111111"}
    monkeypatch.setattr(state, "_get_steam_credentials_safe", lambda: dict(creds), raising=False)
    monkeypatch.setattr(workers, "is_steam_background_allowed", lambda: True)
    monkeypatch.setattr(workers, "_buff_background_request_is_safe", lambda: True)
    monkeypatch.setattr(workers, "is_shutting_down", lambda: False)
    monkeypatch.setattr(inventory, "is_steam_background_allowed", lambda: True)
    monkeypatch.setattr(inventory, "_enrich_inventory_with_steam_prices", lambda *_a: None)
    monkeypatch.setattr(
        receipt,
        "reconcile_receipts_once",
        lambda _: {"ok": True, "received": 0, "closed": 0, "inventory": None},
    )
    monkeypatch.setattr(receive_flow, "try_receive_once", lambda *_a, **_k: 0)
    monkeypatch.setattr(workers, "get_purchases", lambda: [{"assetid": "item-1"}])

    current_items = [{"assetid": "item-1", "name": "AK-47", "appid": 730, "can_sell": True}]
    monkeypatch.setattr(workers, "scan_cs2_inventory", lambda: (True, list(current_items), ""))
    monkeypatch.setattr(inventory, "scan_cs2_inventory", lambda: (True, list(current_items), ""))

    sell_calls = []
    monkeypatch.setattr(sell_pipeline, "run_sell_phase_on_inventory_update", sell_calls.append)

    # Zero tabs open: two identical background scans only trigger sell evaluation once.
    workers.run_receive_check_once(object(), refresh_inventory=True)
    workers.run_receive_check_once(object(), refresh_inventory=True)
    assert len(sell_calls) == 1

    # Opening 3 web tabs (each reading/refreshing /api/inventory) adds 0 sell evaluations.
    for _ in range(3):
        inventory.api_inventory(refresh=False)
        inventory.api_inventory(refresh=True)
    assert len(sell_calls) == 1

    # Actual inventory change triggers a new background sell evaluation once.
    current_items.append({"assetid": "item-2", "name": "M4A1-S", "appid": 730, "can_sell": True})
    workers.run_receive_check_once(object(), refresh_inventory=True)
    workers.run_receive_check_once(object(), refresh_inventory=True)
    assert len(sell_calls) == 2


def test_verify_blocks_switching_while_trading_task_is_running(
    monkeypatch, isolated_accounts, isolated_state
):
    accounts.update_account("b", password="pw_b")
    isolated_state.set_status("running", step="SCANNING")
    login = Mock()
    monkeypatch.setattr(steam_auth, "_do_steampy_login", login)
    monkeypatch.setattr(steam_auth, "get_steam_credentials", lambda: {})
    monkeypatch.setattr(steam_auth, "log", lambda *_a, **_k: None)

    result = steam_auth.verify_steam_auto_login("b")

    assert result["ok"] is False
    assert result["status"] == "busy"
    assert accounts.get_current_id() == "a"
    login.assert_not_called()


def test_unbound_account_cannot_claim_steam_id_bound_to_another_account(
    monkeypatch, isolated_accounts, isolated_state
):
    accounts.update_account("b", steam_id="", password="pw_b")
    accounts.set_current("b")
    writes = Mock()
    monkeypatch.setattr(auth, "update_steam_creds", writes)
    monkeypatch.setattr(auth, "fetch_steam_profile_via_api", lambda *_a: ("Account A", ""))

    manual = auth.api_auth_manual_cookie(
        "steam",
        auth.ManualCookieBody(cookies="sessionid=sa; steamLoginSecure=111111%7C%7Ctok-a"),
    )
    assert manual["ok"] is False
    assert manual["code"] == "account_mismatch"
    writes.assert_not_called()
    assert accounts.get_account("b")["steam_id"] == ""


def test_browser_relogin_commit_rejects_midflight_account_switch(
    monkeypatch, isolated_accounts, isolated_state
):
    writes = Mock()
    monkeypatch.setattr(auth, "update_steam_creds", writes)

    def switch_during_profile(*_a):
        accounts.set_current("b")
        return ("Account A", "")

    monkeypatch.setattr(auth, "fetch_steam_profile_via_api", switch_during_profile)

    result = auth._commit_steam_manual_session(
        "sessionid=sa; steamLoginSecure=111111%7C%7Ctok-a",
        "sa",
        expected_account_id="a",
    )

    assert result["ok"] is False
    assert result["code"] == "account_changed"
    writes.assert_not_called()


def test_inventory_get_blocks_scan_on_account_credential_mismatch(
    monkeypatch, isolated_accounts, isolated_state
):
    creds = {"cookies": "sessionid=sa; steamLoginSecure=111111%7C%7Ctok-a", "steam_id": "111111"}
    monkeypatch.setattr(state, "_get_steam_credentials_safe", lambda: dict(creds), raising=False)
    state.set_inventory([{"assetid": "a-1", "name": "A-only", "appid": 730}])

    accounts.set_current("b")
    scan = Mock()
    monkeypatch.setattr(inventory, "scan_cs2_inventory", scan)
    monkeypatch.setattr(inventory, "is_steam_background_allowed", lambda: True)

    result = inventory.api_inventory(refresh=True)

    assert result["items"] == []
    assert result["source"] == "cache"
    assert result["auth_status"] == "account_mismatch"
    assert result["auth_expired"] is True
    assert result["account_id"] == "b"
    scan.assert_not_called()


def test_delayed_worker_inventory_from_a_never_triggers_b_sell_phase(
    monkeypatch, isolated_accounts, isolated_state
):
    from app import receive_flow

    creds = {"cookies": "sessionid=sa; steamLoginSecure=111111%7C%7Ctok-a", "steam_id": "111111"}
    monkeypatch.setattr(state, "_get_steam_credentials_safe", lambda: dict(creds), raising=False)
    monkeypatch.setattr(workers, "is_steam_background_allowed", lambda: True)
    monkeypatch.setattr(workers, "_buff_background_request_is_safe", lambda: True)
    monkeypatch.setattr(workers, "is_shutting_down", lambda: False)
    monkeypatch.setattr(
        receipt,
        "reconcile_receipts_once",
        lambda _: {"ok": True, "received": 0, "closed": 0, "inventory": None},
    )
    monkeypatch.setattr(receive_flow, "try_receive_once", lambda *_a, **_k: 0)
    monkeypatch.setattr(workers, "get_purchases", lambda: [{"assetid": "a-1"}])

    def delayed_scan():
        accounts.set_current("b")
        return True, [{"assetid": "a-1", "name": "A-only", "appid": 730, "can_sell": True}], ""

    monkeypatch.setattr(workers, "scan_cs2_inventory", delayed_scan)
    sell_calls = []
    monkeypatch.setattr(sell_pipeline, "run_sell_phase_on_inventory_update", sell_calls.append)

    res = workers.run_receive_check_once(object(), refresh_inventory=True)

    assert res["inventory_refreshed"] is False
    assert state.get_inventory() == []
    assert sell_calls == []


def test_background_sell_respects_shutdown_and_pause_sell_strategy(
    monkeypatch, isolated_accounts, isolated_state
):
    creds = {"cookies": "sessionid=sa; steamLoginSecure=111111%7C%7Ctok-a", "steam_id": "111111"}
    monkeypatch.setattr(state, "_get_steam_credentials_safe", lambda: dict(creds), raising=False)
    ctx = state.get_inventory_context()
    items = [{"assetid": "item-1", "name": "AK-47", "appid": 730, "can_sell": True}]

    sell_calls = []
    monkeypatch.setattr(sell_pipeline, "run_sell_phase_on_inventory_update", sell_calls.append)
    monkeypatch.setattr(workers, "is_shutting_down", lambda: True)
    assert workers._consume_inventory_update_for_sell(items, ctx) is False
    assert sell_calls == []

    # Real sell pipeline skips listing when sell_strategy == 4 (paused).
    monkeypatch.setattr(workers, "is_shutting_down", lambda: False)
    resolve_session = Mock()
    monkeypatch.setattr(sell_pipeline, "_resolve_steam_session", resolve_session)
    sell_pipeline._run_sell_phase_impl({"pipeline": {"sell_strategy": 4}}, isolated_state, "inventory", items)
    resolve_session.assert_not_called()


def test_accounts_js_keeps_current_on_failed_verify_and_drops_stale_refresh():
    import json
    import shutil
    import subprocess

    node = shutil.which("node")
    assert node, "node is required to execute web/js/accounts.js checks"
    accounts_js = Path(__file__).resolve().parent.parent / "web" / "js" / "accounts.js"
    script = r"""
const fs = require('fs');
const vm = require('vm');

function makeNode(id = '', dataset = {}) {
  const listeners = new Map();
  return {
    id,
    dataset: { ...dataset },
    disabled: false,
    textContent: '',
    title: '',
    value: '',
    innerHTML: '',
    childrenCleared: 0,
    replaceChildren(...args) {
      this.childrenCleared += 1;
      this.innerHTML = args.length ? String(args.join('')) : '';
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    async click() {
      const fns = listeners.get('click') || [];
      for (const fn of fns) {
        await fn({ currentTarget: this, preventDefault() {} });
      }
    },
    querySelector(sel) {
      if (this._children && this._children[sel]) return this._children[sel];
      return null;
    },
    querySelectorAll() {
      return [];
    },
  };
}

const invTbody = makeNode('inv-tbody');
invTbody.innerHTML = '<tr><td>A-only-row</td></tr>';
const invStatus = makeNode('inv-data-status');
const invCount = makeNode('inv-count');
const invTotal = makeNode('inv-total-value');
const invTax = makeNode('inv-tax-value');
const accountsList = makeNode('accounts-list');
const accountDetail = makeNode('account-detail');

let verifyBtn = null;
let setCurrentBtn = null;
const origDescriptor = Object.getOwnPropertyDescriptor(accountDetail, 'innerHTML');
let detailHtml = '';
Object.defineProperty(accountDetail, 'innerHTML', {
  get() { return detailHtml; },
  set(v) {
    detailHtml = String(v);
    const verifyMatch = detailHtml.match(/id="btn-acc-verify"[^>]*data-id="([^"]+)"/);
    verifyBtn = verifyMatch ? makeNode('btn-acc-verify', { id: verifyMatch[1] }) : null;
    const setMatch = detailHtml.match(/id="btn-acc-set-current"[^>]*data-id="([^"]+)"/);
    setCurrentBtn = setMatch ? makeNode('btn-acc-set-current', { id: setMatch[1] }) : null;
    accountDetail._children = {
      '#btn-acc-verify': verifyBtn,
      '#btn-acc-set-current': setCurrentBtn,
      '#btn-acc-edit': makeNode('btn-acc-edit'),
      '#btn-acc-del': makeNode('btn-acc-del'),
    };
  },
});

const nodesById = {
  'accounts-list': accountsList,
  'account-detail': accountDetail,
  'inv-data-status': invStatus,
  'inv-count': invCount,
  'inv-total-value': invTotal,
  'inv-tax-value': invTax,
};

const toasts = [];
let reloginOpened = 0;
let serverCurrent = 'a';
const pendingAccountFetches = [];
const accountsFixture = [
  { id: 'a', username: 'user_a', steam_id: '111111', display_name: 'Account A' },
  { id: 'b', username: 'user_b', steam_id: '222222', display_name: 'Account B' },
];

const sandbox = {
  console,
  AbortController,
  Set,
  Map,
  Promise,
  API: '/api',
  _hasAnyAccount: true,
  document: {
    querySelector(sel) {
      if (sel === '#inv-table tbody') return invTbody;
      return null;
    },
  },
  el(id) {
    if (id === 'btn-acc-verify') return verifyBtn;
    if (id === 'btn-acc-set-current') return setCurrentBtn;
    return nodesById[id] || null;
  },
  escapeHtml: (s) => String(s ?? ''),
  buildAccountAvatar: () => '<div class="avatar"></div>',
  toast: (title, msg) => toasts.push({ title, msg }),
  showReloginModal: () => { reloginOpened += 1; },
  hideReloginModal: () => {},
  compactLoginError: (s) => String(s || ''),
  buildErrorExportName: (s) => s,
  openNativeDialog: () => {},
  closeNativeDialog: () => {},
  appConfirm: async () => true,
  appPrompt: async () => false,
  fetchJson: async (url, opts = {}) => {
    if (url.endsWith('/accounts')) {
      return new Promise((resolve, reject) => {
        const snapshot = {
          accounts: accountsFixture.map((x) => ({ ...x })),
          current_id: serverCurrent,
        };
        if (opts.signal) {
          opts.signal.addEventListener('abort', () => {
            const err = new Error('aborted');
            err.name = 'AbortError';
            reject(err);
          });
        }
        pendingAccountFetches.push({ resolve, reject, snapshot, aborted: () => Boolean(opts.signal && opts.signal.aborted) });
      });
    }
    if (url.endsWith('/accounts/b/verify')) {
      return { ok: false, status: 'need_2fa', message: '需要二次验证' };
    }
    if (url.endsWith('/accounts/b/set_current')) {
      serverCurrent = 'b';
      return { ok: true };
    }
    throw new Error('Unexpected URL: ' + url);
  },
};

vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), sandbox, { filename: process.argv[1] });

(async () => {
  vm.runInContext(`
    accountsCache = ${JSON.stringify(accountsFixture)};
    accountsCurrentId = 'a';
    selectedAccountId = 'b';
    renderAccountsUI(accountsCache, 'a');
  `, sandbox);

  // 1. Failed verify (need_2fa) on candidate B keeps A current and does not open A's relogin modal.
  const verifyPromise = verifyBtn.click();
  await new Promise((r) => setImmediate(r));
  if (pendingAccountFetches.length !== 1) {
    throw new Error('Expected silent refreshAccounts after failed verify');
  }
  pendingAccountFetches.shift().resolve({ accounts: accountsFixture, current_id: 'a' });
  await verifyPromise;

  const afterVerifyCurrent = vm.runInContext('accountsCurrentId', sandbox);
  if (afterVerifyCurrent !== 'a') throw new Error('Expected current account to remain a, got ' + afterVerifyCurrent);
  if (reloginOpened !== 0) throw new Error('Candidate B need_2fa must not open active account A relogin modal');

  // 2. Start a slow refreshAccounts() holding stale current_id='a', then switch to B.
  const staleRefresh = vm.runInContext('refreshAccounts()', sandbox);
  await new Promise((r) => setImmediate(r));
  const staleEntry = pendingAccountFetches.shift();

  const switchPromise = setCurrentBtn.click();
  await new Promise((r) => setImmediate(r));
  const freshEntry = pendingAccountFetches.shift();
  freshEntry.resolve(freshEntry.snapshot);
  await switchPromise;

  // Now resolve the delayed stale A refresh (even if a mock ignored AbortSignal).
  staleEntry.resolve(staleEntry.snapshot);
  await staleRefresh;

  const finalCurrent = vm.runInContext('accountsCurrentId', sandbox);
  if (finalCurrent !== 'b') throw new Error('Stale refresh reverted current account to ' + finalCurrent);
  if (invTbody.childrenCleared < 1 || invTbody.innerHTML !== '') {
    throw new Error('Expected stale inventory tbody to be cleared on account switch');
  }
  if (!staleEntry.aborted()) {
    throw new Error('Expected superseded refreshAccounts AbortSignal to abort');
  }
  console.log(JSON.stringify({ ok: true, finalCurrent, reloginOpened, childrenCleared: invTbody.childrenCleared }));
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    proc = subprocess.run(
        [node, "-e", script, str(accounts_js)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"node check failed: {proc.stderr}\n{proc.stdout}"
    payload = json.loads(proc.stdout.strip())
    assert payload["ok"] is True
    assert payload["finalCurrent"] == "b"
    assert payload["reloginOpened"] == 0
    assert payload["childrenCleared"] >= 1
