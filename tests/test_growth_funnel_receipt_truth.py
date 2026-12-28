from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from handlers import admin
from services import funnel_analytics as funnel, growth_click_tracking as tracking
from services.admin_ad_links import create_ad_link
from services.admin_permissions import set_perm
from services.db import db
from services.events import log_runtime_event
from services.messenger.entrypoints import register_user_entry
from test_admin_creative_planning import ACTOR, _message, _native_ingress, creative_owner  # noqa: F401
from test_admin_shared_growth_budget import _native
from test_growth_direct_diagnosis import _direct_receipt


def _receipt(platform, external, *, start=True):
    link = create_ad_link("organic", campaign=f"funnel-{external}", creative="exact")
    token = tracking.issue_measurement_ticket(link["payload"], platform=platform)
    assert token
    receipt = "growth-measurement:" + tracking._ticket_hash(token)
    uid = None
    if start:
        uid = register_user_entry(external, platform=platform, external_user_id=str(external)).user_id
        assert tracking.redeem_measurement_ticket(uid, platform=platform, token=token)
        assert tracking.redeem_measurement_ticket(uid, platform=platform, token=token)
    return link, receipt, uid


def _rows(receipt):
    with db() as conn:
        return [dict(row) for row in conn.execute(
            "SELECT id,name,source,user_id,meta,created_at FROM events WHERE correlation_id=? ORDER BY id", (receipt,)
        ).fetchall()]


def _change_time(receipt, name, when):
    with db() as conn:
        conn.execute("UPDATE events SET created_at=? WHERE correlation_id=? AND name=?", (when,receipt,name))


async def _report(platform, command="/adfunding funnel month"):
    if platform=="telegram":
        msg=_message(command)
        await admin.ad_funding_cmd(msg)
        return "\n".join(c.args[0] for c in msg.answer.await_args_list)
    return _native_ingress(platform,ACTOR+(101 if platform=="vk" else 102),command,"funnel-truth-"+uuid4().hex)


@pytest.mark.asyncio
async def test_registered_chooser_exact_all_native_late_entry_and_withdrawal(creative_owner, monkeypatch):  # noqa: F811
    set_perm(ACTOR,"admin:conversion",True)
    now=datetime.now(timezone.utc).replace(microsecond=0)
    # Choice is the cohort anchor, so a valid entry after its report period
    # still belongs to that choice; no payment outbox is needed for entry proof.
    for index, platform in enumerate(("telegram","vk","max")):
        _,receipt,uid=_receipt(platform,810400+index)
        _change_time(receipt,"messenger_choice",(now-timedelta(days=2)).isoformat())
        _change_time(receipt,"funnel_start_command",(now-timedelta(days=2)+timedelta(minutes=5)).isoformat())
        if platform=="vk":
            tracking.withdraw_local_measurement(uid,platform="max")  # account-level across channels
    _,current_choice,_=_receipt("telegram",810405,start=False)
    _change_time(current_choice,"messenger_choice",now.isoformat())
    direct_link=create_ad_link("organic",campaign="direct-separate",creative="one")
    _direct_receipt(direct_link,"max",810408,now-timedelta(hours=48))
    def no_bridge(*args,**kwargs):
        pytest.fail("chooser entry-only read must not query payment projection")
    with monkeypatch.context() as m:
        m.setattr("services.growth_conversion_event_bridge.measured_entry_progress",no_bridge)
        exact=funnel.measured_entry_snapshot((now-timedelta(days=3)).isoformat(),(now-timedelta(days=2)+timedelta(minutes=2)).isoformat())
    assert exact=={"complete":True,"platforms":{
        "telegram":{"choices":1,"starts":1,"withdrawn":0},
        "vk":{"choices":1,"starts":1,"withdrawn":1},
        "max":{"choices":1,"starts":1,"withdrawn":0},
    }}
    assert funnel.measured_entry_breakdown()["telegram"]=={"choices":2,"starts":1}
    # The canonical event owner writes second-resolution UTC timestamps. A
    # committed event in the same second as a read must not be hidden by
    # truncating the report's exclusive upper bound. Pin ONLY the owner
    # report clock; leave actual storage and receipt registration intact.
    current_direct=create_ad_link("organic",campaign="direct-current-second",creative="one")
    _direct_receipt(current_direct,"telegram",810406,now)
    future_direct=create_ad_link("organic",campaign="direct-future-second",creative="one")
    _direct_receipt(future_direct,"vk",810407,now+timedelta(seconds=1))
    _,future_choice,_=_receipt("vk",810411,start=False)
    _change_time(future_choice,"messenger_choice",(now+timedelta(seconds=1)).isoformat())

    # The direct cohort is confirmed only after its local bridge projection.
    # Do not let the positive report scenario rely on partial numbers.
    from services.growth_conversion_event_bridge import run_event_conversion_bridge_once
    run_event_conversion_bridge_once(batch_size=500)

    cutoff=now+timedelta(milliseconds=500)
    class OwnerClock(datetime):
        @classmethod
        def now(cls, tz=None):
            assert tz is timezone.utc
            return cutoff

    monkeypatch.setattr(funnel,"datetime",OwnerClock)
    monkeypatch.setattr("requests.post",lambda *a,**k:pytest.fail("provider call"))
    monkeypatch.setattr("requests.get",lambda *a,**k:pytest.fail("provider call"))
    for platform in ("telegram","vk","max"):
        text=await _report(platform)
        assert "TELEGRAM: выбор 2 / вход 1" in text
        assert "VK: выбор 1 / вход 1; отказ после входа 1" in text
        assert "MAX: выбор 1 / вход 1" in text
        assert "Прямой вход в боты" in text and "MAX: входы 1" in text
        assert "TELEGRAM: входы 1" in text and "VK: входы 0" in text
        assert "Пассивные просмотры лендинга не измеряются" in text
        assert "не основание для оптимизации" in text
        assert "810400" not in text
    # The current-second entry/choice is visible in default windows;
    # explicitly selecting the exact second as an exclusive end retains
    # the caller's original half-open boundary and excludes both.
    today=await _report("telegram","/adfunding funnel today")
    assert "TELEGRAM: выбор 1 / вход 0" in today and "TELEGRAM: входы 1" in today
    assert "VK: выбор 0 / вход 0" in today and "VK: входы 0" in today
    week=await _report("telegram","/adfunding funnel week")
    assert "TELEGRAM: выбор 2 / вход 1" in week and "TELEGRAM: входы 1" in week
    explicit=funnel.conversion_report((now-timedelta(days=30)).isoformat(),now.isoformat(),as_of=cutoff)
    assert explicit["measured_entry"]["complete"]
    assert explicit["measured_entry"]["platforms"]["telegram"]=={"choices":1,"starts":1,"withdrawn":0}
    assert explicit["direct_entry"]["platforms"]["telegram"]["starts"]==0
    assert explicit["direct_entry"]["platforms"]["vk"]["starts"]==0
    assert explicit["direct_entry"]["platforms"]["max"]["starts"]==1
    set_perm(ACTOR,"admin:conversion",False)
    for platform in ("telegram","vk","max"):
        assert "Нет права" in await _report(platform)
    assert _native("vk",ACTOR+101,"/adfunding funnel",group=True) is None
    assert _native("max",ACTOR+102,"/adfunding funnel",group=True) is None
    # Recheck the same conversion permission when an otherwise valid read
    # has completed; a role revoked during evidence I/O cannot disclose it.
    set_perm(ACTOR,"admin:conversion",True)
    original=funnel.conversion_report
    def revoked_during_read(*args,**kwargs):
        report=original(*args,**kwargs)
        set_perm(ACTOR,"admin:conversion",False)
        return report
    with monkeypatch.context() as m:
        m.setattr(funnel,"conversion_report",revoked_during_read)
        denied=await _report("max")
        assert "Нет права" in denied and "TELEGRAM: выбор" not in denied


@pytest.mark.parametrize("case",["unregistered","changed_dimensions","duplicate_abandoned_outside_window","cross_lane_abandoned",
                                 "duplicate_start","reversed_time","naive_time","future_start"])
def test_conflicting_chooser_receipt_never_reported_as_confirmed(case, creative_owner):  # noqa: F811
    now=datetime.now(timezone.utc).replace(microsecond=0)
    _,receipt,uid=_receipt("telegram",810409,start=case not in ("duplicate_abandoned_outside_window","cross_lane_abandoned"))
    row=next(row for row in _rows(receipt) if row["name"]=="messenger_choice")
    start=(now-timedelta(days=2)).isoformat()
    end=(now+timedelta(days=1)).isoformat()
    if case in ("unregistered","changed_dimensions"):
        meta=json.loads(row["meta"])
        if case=="unregistered":
            meta["payload"]="ad_99999999"
        else:
            meta["creative"]="different-studio-label"
        with db() as conn:
            conn.execute("UPDATE events SET meta=? WHERE id=?",(json.dumps(meta),row["id"]))
    elif case=="duplicate_abandoned_outside_window":
        log_runtime_event(0,event_type="messenger_choice",source="growth_redirect",
                          payload=json.loads(row["meta"]),correlation_id=receipt,strict=True)
        with db() as conn:
            conn.execute("UPDATE events SET created_at=? WHERE correlation_id=? AND name='messenger_choice' AND id<>?",
                         ((now-timedelta(days=3)).isoformat(),receipt,row["id"]))
    elif case=="cross_lane_abandoned":
        log_runtime_event(810433,event_type="growth_direct_consent",source="telegram",
                          payload=json.loads(row["meta"]),correlation_id=receipt,strict=True)
    elif case=="duplicate_start":
        original=next(r for r in _rows(receipt) if r["name"]=="funnel_start_command")
        log_runtime_event(810434,event_type="funnel_start_command",source="telegram",
                          payload=json.loads(original["meta"]),correlation_id=receipt,strict=True)
    elif case=="reversed_time":
        _change_time(receipt,"funnel_start_command",(now-timedelta(days=1)).isoformat())
    elif case=="naive_time":
        _change_time(receipt,"funnel_start_command",now.replace(tzinfo=None).isoformat())
    else:
        _change_time(receipt,"funnel_start_command",(now+timedelta(days=1)).isoformat())
    evidence=funnel.measured_entry_snapshot(start,end)
    assert not evidence["complete"]
    with pytest.raises(ValueError,match="неполон"):
        funnel.measured_entry_breakdown(start,end)
    text=funnel.format_conversion_report({"measured_entry":evidence})
    assert "Числа не подтверждены; это не ноль переходов" in text
    assert "TELEGRAM: выбор" not in text


def test_entry_bound_is_incomplete_not_zero(creative_owner):  # noqa: F811
    _,receipt,_=_receipt("telegram",810410,start=False)
    original=next(row for row in _rows(receipt) if row["name"]=="messenger_choice")
    with db() as conn:
        # Distinct synthetic receipts only, never actual user/customer data.
        for n in range(2000):
            conn.execute("INSERT INTO events(user_id,name,event,created_at,meta,source,correlation_id) VALUES(0,'messenger_choice','messenger_choice',?,?,?,?)",
                         (original["created_at"],original["meta"],"growth_redirect",f"growth-measurement:{n:064x}"))
    evidence=funnel.measured_entry_snapshot()
    assert not evidence["complete"]
    assert "это не ноль" in funnel.format_conversion_report({"measured_entry":evidence})

@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["conflict", "pending", "bounded", "registration_mismatch"])
async def test_direct_owner_report_never_presents_unconfirmed_numbers(case, creative_owner, monkeypatch):  # noqa: F811
    from services.growth_conversion_event_bridge import run_event_conversion_bridge_once

    set_perm(ACTOR, "admin:conversion", True)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    good_link = create_ad_link("organic", campaign="owner-good", creative="one")
    _direct_receipt(good_link, "max", 810450, now-timedelta(hours=192))
    run_event_conversion_bridge_once(batch_size=500)
    bad_link = create_ad_link("organic", campaign="owner-review", creative="one")
    uid = _direct_receipt(bad_link, "telegram", 810451, now-timedelta(hours=192))

    if case != "pending":
        run_event_conversion_bridge_once(batch_size=500)
    with db() as conn:
        receipt = conn.execute("SELECT correlation_id,meta FROM events WHERE user_id=? AND name='growth_direct_consent'", (uid,)).fetchone()
        if case == "bounded":
            source = conn.execute("SELECT user_id,name,event,created_at,meta,source,correlation_id FROM events WHERE user_id=? AND name='funnel_start_command' AND correlation_id=?", (uid, receipt[0])).fetchone()
            for _ in range(2000):
                conn.execute("INSERT INTO events(user_id,name,event,created_at,meta,source,correlation_id) VALUES(?,?,?,?,?,?,?)", tuple(source[key] for key in ("user_id", "name", "event", "created_at", "meta", "source", "correlation_id")))
        elif case == "registration_mismatch":
            conn.execute("UPDATE admin_ad_links SET campaign='different' WHERE id=?", (bad_link["id"],))
    if case == "conflict":
        log_runtime_event(0, event_type="messenger_choice", source="growth_redirect",
                          correlation_id=receipt[0], payload=json.loads(receipt[1]), strict=True)

    direct = funnel.direct_entry_breakdown(now=now)
    monkeypatch.setattr("requests.post", lambda *a, **k: pytest.fail("provider call"))
    monkeypatch.setattr("requests.get", lambda *a, **k: pytest.fail("provider call"))
    if case == "registration_mismatch":
        assert direct["complete"] is True
        assert direct["platforms"]["max"]["starts"] == 1
        assert not direct["maturity"]["complete"] and not direct["maturity_168h"]["complete"]
    else:
        assert direct["complete"] is False
        if case != "bounded":
            assert direct["platforms"]["max"]["starts"] == 1
        if case == "conflict":
            assert direct["evidence_conflicts"] > 0
        elif case == "pending":
            assert direct["bridge_pending"] > 0
        else:
            assert direct["reason"] == "bounded_evidence_limit"
    for channel in ("telegram", "vk", "max"):
        text = await _report(channel)
        section = text.split("Прямой вход в боты", 1)[1]
        if case == "registration_mismatch":
            assert "MAX: входы 1" in section and "TELEGRAM: входы 1" in section
            assert "первые 24 ч: окно неполно" in section
            assert "первые 168 ч: окно неполно" in section
            assert "зрелых" not in section and "ещё созревают" not in section
        else:
            assert "числа прямых входов не подтверждены" in section
            assert "Это не ноль переходов" in section
            assert "MAX: входы" not in section and "TELEGRAM: входы" not in section and "VK: входы" not in section
            assert "зрелых" not in section and "ещё созревают" not in section
            if case == "bounded":
                assert "Превышен безопасный предел" in section
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM growth_conversion_outbox WHERE dispatch_allowed<>0").fetchone()[0] == 0
