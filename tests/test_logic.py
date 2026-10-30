import time

from app.logic import ASK, NOTIFY_UNMANAGED, RESOLVE, decide
from app.store import HostState, Store

NOW = 1_000_000.0


def st(state, remind_at=None):
    return HostState("h1", "web01", state, 42, remind_at)


def test_new_managed_host_is_asked():
    assert decide(True, None, True, NOW) == ASK


def test_new_unmanaged_host_gets_info_only():
    assert decide(True, None, False, NOW) == NOTIFY_UNMANAGED
    assert decide(True, st("unmanaged"), False, NOW) is None


def test_unmanaged_becomes_managed():
    assert decide(True, st("unmanaged"), True, NOW) == ASK


def test_pending_and_rebooting_do_not_spam():
    assert decide(True, st("pending"), True, NOW) is None
    assert decide(True, st("rebooting"), True, NOW) is None


def test_declined_reminds_after_remind_at():
    assert decide(True, st("declined", NOW + 10), True, NOW) is None
    assert decide(True, st("declined", NOW - 1), True, NOW) == ASK


def test_rebooted_but_still_flagged_after_grace():
    assert decide(True, st("rebooted", NOW + 10), True, NOW) is None
    assert decide(True, st("rebooted", NOW - 1), True, NOW) == ASK


def test_resolve_when_flag_clears():
    for s in ("pending", "declined", "rebooted", "unmanaged"):
        assert decide(False, st(s), True, NOW) == RESOLVE
    assert decide(False, st("rebooting"), True, NOW) is None
    assert decide(False, st("resolved"), True, NOW) is None
    assert decide(False, None, True, NOW) is None


def test_store_transition_is_atomic(tmp_path):
    s = Store(str(tmp_path / "t.db"))
    s.upsert("h1", "web01", "pending", 1)
    assert s.transition("h1", "pending", "rebooting")
    assert not s.transition("h1", "pending", "declined", time.time())  # dubbelklick
    assert s.get("h1").state == "rebooting"
    assert s.get("h1").message_id == 1


def test_resolve_target_hostname_only_unique_and_pinned():
    from app.config import SSHTarget
    from app.logic import resolve_target
    from app.patchmon import Host

    def H(i, hn, fn=""):
        return Host(i, hn, fn or hn, "", True, 0, 0, "")
    t = {"web01": SSHTarget("10.0.0.1", 22, "a"), "db01": SSHTarget("10.0.0.2", 22, "a", "id-db")}
    a, evil = H("1", "web01"), H("2", "x", "web01")
    assert resolve_target(a, [a, evil], t) is not None
    assert resolve_target(evil, [a, evil], t) is None          # friendly_name matchar inte
    dup = H("3", "web01")
    assert resolve_target(a, [a, dup], t) is None               # dubblett-hostname
    assert resolve_target(H("id-db", "db01"), [], t) is not None
    assert resolve_target(H("other", "db01"), [], t) is None    # fel patchmon_id


def test_strict_bools():
    import pytest
    from app.config import _bool
    from app.patchmon import parse_hosts
    assert _bool("false", True) is False and _bool("", True) is True
    with pytest.raises(ValueError):
        _bool("treu", True)
    assert parse_hosts({"hosts": [{"id": 1, "needs_reboot": "false"}]})[0].needs_reboot is False
