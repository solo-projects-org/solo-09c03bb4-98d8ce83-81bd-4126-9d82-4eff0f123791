"""关键流程自测。

运行：
    PYTHONPATH=/workspace/.pylibs python3 -m pytest tests/ -v
每个测试用独立临时库，互不干扰。
"""
from __future__ import annotations

import importlib
import os
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(monkeypatch):
    tmpdir = tempfile.mkdtemp()
    db_path = Path(tmpdir) / "test.db"
    monkeypatch.setenv("REMINDER_DB_PATH", str(db_path))

    import app.config
    import app.database
    import app.service
    import app.main
    importlib.reload(app.config)
    importlib.reload(app.database)
    importlib.reload(app.service)
    importlib.reload(app.main)

    app.database.init_db()
    with TestClient(app.main.app) as c:
        yield c


# 2024-10-01 00:00:00 UTC 起的基准秒
BASE = 1727740800
DAY = 86400


def post_batch(client, records):
    return client.post("/v1/records/batch", json=records)


def get_report(client, month, channel=None):
    params = {"month": month}
    if channel:
        params["channel"] = channel
    return client.get("/v1/reports/monthly", params=params)


def get_pairings(client, **params):
    return client.get("/v1/pairings", params=params)


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_basic_attribution_and_monthly_report(client):
    """正常路径：短信提醒 -> 7 天内签到，产生 1 个配对并计入 10 月月报。"""
    r = post_batch(client, [
        {"op": "insert", "record_type": "reminder", "record_id": "r1",
         "student_id": "stu1", "session_id": "ses1", "ts": BASE + DAY, "channel": "sms"},
        {"op": "insert", "record_type": "checkin", "record_id": "c1",
         "student_id": "stu1", "session_id": "ses1", "ts": BASE + 3 * DAY},
    ])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["accepted"] is True and body["applied"] == 2

    rep = get_report(client, "2024-10", "sms").json()
    item = rep["items"][0]
    assert item["reminders_sent"] == 1
    assert item["attributed_count"] == 1
    assert len(item["pairing_ids"]) == 1

    pairs = get_pairings(client, month="2024-10").json()
    assert len(pairs) == 1
    p = pairs[0]
    assert p["reminder_record"] == "r1" and p["checkin_record"] == "c1"
    assert item["pairing_ids"] == [p["pairing_id"]]


def test_last_reminder_within_window_wins(client):
    """签到前 7 天内取最后一条提醒；窗口外的更早提醒不参与。"""
    post_batch(client, [
        # 距签到 8 天，在窗口外
        {"op": "insert", "record_type": "reminder", "record_id": "r-old",
         "student_id": "s", "session_id": "x", "ts": BASE, "channel": "sms"},
        # 距签到 2 天
        {"op": "insert", "record_type": "reminder", "record_id": "r-a",
         "student_id": "s", "session_id": "x", "ts": BASE + 6 * DAY, "channel": "sms"},
        # 距签到 1 天，最后一条，应归因到它（站内信渠道）
        {"op": "insert", "record_type": "reminder", "record_id": "r-b",
         "student_id": "s", "session_id": "x", "ts": BASE + 7 * DAY, "channel": "in_app"},
        {"op": "insert", "record_type": "checkin", "record_id": "c",
         "student_id": "s", "session_id": "x", "ts": BASE + 8 * DAY},
    ])
    pairs = get_pairings(client).json()
    assert len(pairs) == 1
    assert pairs[0]["reminder_record"] == "r-b"
    assert pairs[0]["channel"] == "in_app"

    sms = get_report(client, "2024-10", "sms").json()["items"][0]
    in_app = get_report(client, "2024-10", "in_app").json()["items"][0]
    assert sms["reminders_sent"] == 2 and sms["attributed_count"] == 0
    assert in_app["reminders_sent"] == 1 and in_app["attributed_count"] == 1


def test_seven_day_boundary_inclusive(client):
    """恰好 7 天前（86400*7 秒）的提醒仍算窗口内。"""
    post_batch(client, [
        {"op": "insert", "record_type": "reminder", "record_id": "r1",
         "student_id": "s", "session_id": "x", "ts": BASE, "channel": "sms"},
        {"op": "insert", "record_type": "checkin", "record_id": "c1",
         "student_id": "s", "session_id": "x", "ts": BASE + 7 * DAY},
    ])
    pairs = get_pairings(client).json()
    assert len(pairs) == 1 and pairs[0]["reminder_record"] == "r1"


def test_first_checkin_only_and_tie_breaks(client):
    """只认首次签到；同秒按记录号升序；提醒同秒也按记录号升序取后者。"""
    post_batch(client, [
        # 两条提醒同秒，r2 记录号更大 -> "最后一条" 取 r2
        {"op": "insert", "record_type": "reminder", "record_id": "r1",
         "student_id": "s", "session_id": "x", "ts": BASE + DAY, "channel": "sms"},
        {"op": "insert", "record_type": "reminder", "record_id": "r2",
         "student_id": "s", "session_id": "x", "ts": BASE + DAY, "channel": "sms"},
        # 两条签到同秒，c1 记录号更小 -> 首次签到取 c1
        {"op": "insert", "record_type": "checkin", "record_id": "c1",
         "student_id": "s", "session_id": "x", "ts": BASE + 2 * DAY},
        {"op": "insert", "record_type": "checkin", "record_id": "c2",
         "student_id": "s", "session_id": "x", "ts": BASE + 2 * DAY},
    ])
    pairs = get_pairings(client).json()
    assert len(pairs) == 1
    assert pairs[0]["reminder_record"] == "r2"
    assert pairs[0]["checkin_record"] == "c1"

    # 更晚的第二次签到永远不会产生新配对
    post_batch(client, [
        {"op": "insert", "record_type": "checkin", "record_id": "c3",
         "student_id": "s", "session_id": "x", "ts": BASE + 5 * DAY},
    ])
    assert len(get_pairings(client).json()) == 1


def test_no_reminder_no_pairing(client):
    """签到无窗口内提醒 -> 不配对，月报 attributed 为 0，发送数照常统计。"""
    post_batch(client, [
        {"op": "insert", "record_type": "reminder", "record_id": "r1",
         "student_id": "s", "session_id": "x", "ts": BASE, "channel": "sms"},
        {"op": "insert", "record_type": "checkin", "record_id": "c1",
         "student_id": "s", "session_id": "x", "ts": BASE + 8 * DAY},  # 超出 7 天
    ])
    assert get_pairings(client).json() == []
    item = get_report(client, "2024-10", "sms").json()["items"][0]
    assert item["reminders_sent"] == 1 and item["attributed_count"] == 0
    assert item["pairing_ids"] == []


def test_duplicate_record_id_in_batch_rejects_whole_batch(client):
    """批内重号整批拒收，库保持原状。"""
    good = [
        {"op": "insert", "record_type": "reminder", "record_id": "dup",
         "student_id": "s", "session_id": "x", "ts": BASE, "channel": "sms"},
        {"op": "insert", "record_type": "checkin", "record_id": "dup",
         "student_id": "s", "session_id": "x", "ts": BASE + DAY},
    ]
    r = post_batch(client, good)
    assert r.status_code == 409 and "重复" in r.json()["detail"]

    # 库里一条都没进
    assert get_pairings(client).json() == []
    assert get_report(client, "2024-10", "sms").json()["items"] == []


def test_missing_and_conflict_reject_whole_batch(client):
    """update/delete 缺号、insert 撞号同样整批拒收，先成功的部分不生效。"""
    post_batch(client, [
        {"op": "insert", "record_type": "reminder", "record_id": "r1",
         "student_id": "s", "session_id": "x", "ts": BASE, "channel": "sms"},
    ])
    # 同批里：一个撞号 insert + 一个不存在的 update -> 整批回滚
    r = post_batch(client, [
        {"op": "insert", "record_type": "reminder", "record_id": "r1",
         "student_id": "s", "session_id": "x", "ts": BASE, "channel": "sms"},
        {"op": "update", "record_type": "checkin", "record_id": "nope",
         "student_id": "s", "session_id": "x", "ts": BASE + DAY},
    ])
    assert r.status_code == 409
    item = get_report(client, "2024-10", "sms").json()["items"][0]
    assert item["reminders_sent"] == 1  # 仍是初始状态


def test_correct_move_attribution_between_months_and_channels(client):
    """更正提醒时间与渠道：归因从 10 月短信扣回，移入 11 月站内信。"""
    post_batch(client, [
        {"op": "insert", "record_type": "reminder", "record_id": "r1",
         "student_id": "s", "session_id": "x", "ts": BASE + 20 * DAY, "channel": "sms"},
        {"op": "insert", "record_type": "checkin", "record_id": "c1",
         "student_id": "s", "session_id": "x", "ts": BASE + 22 * DAY},
    ])
    before_oct = get_report(client, "2024-10", "sms").json()["items"][0]
    assert before_oct["reminders_sent"] == 1 and before_oct["attributed_count"] == 1

    # 更正：提醒改到 11 月 1 日、改站内信（签到 BASE+22 天前 22 天？否——
    # 11 月 1 日 = BASE+31，在签到 BASE+22 之后）。
    # 因此同时把签到更正到 11 月 3 日，提醒在其前 2 天、7 天窗口内
    r = post_batch(client, [
        {"op": "update", "record_type": "reminder", "record_id": "r1",
         "student_id": "s", "session_id": "x", "ts": BASE + 31 * DAY, "channel": "in_app"},
        {"op": "update", "record_type": "checkin", "record_id": "c1",
         "student_id": "s", "session_id": "x", "ts": BASE + 33 * DAY},
    ])
    assert r.status_code == 200

    oct_sms = get_report(client, "2024-10", "sms").json()["items"][0]
    assert oct_sms["reminders_sent"] == 0 and oct_sms["attributed_count"] == 0
    assert oct_sms["pairing_ids"] == []

    nov_inapp = get_report(client, "2024-11", "in_app").json()["items"][0]
    assert nov_inapp["reminders_sent"] == 1 and nov_inapp["attributed_count"] == 1
    pair = get_pairings(client).json()[0]
    assert pair["report_month"] == "2024-11" and pair["channel"] == "in_app"
    assert nov_inapp["pairing_ids"] == [pair["pairing_id"]]


def test_delete_reminder_recomputes_and_deducts(client):
    """撤销提醒后配对消失，旧月报格发送数与归因数同时扣回。"""
    post_batch(client, [
        {"op": "insert", "record_type": "reminder", "record_id": "r1",
         "student_id": "s", "session_id": "x", "ts": BASE, "channel": "sms"},
        {"op": "insert", "record_type": "reminder", "record_id": "r2",
         "student_id": "s", "session_id": "x", "ts": BASE + DAY, "channel": "sms"},
        {"op": "insert", "record_type": "checkin", "record_id": "c1",
         "student_id": "s", "session_id": "x", "ts": BASE + 2 * DAY},
    ])
    assert get_report(client, "2024-10", "sms").json()["items"][0]["attributed_count"] == 1

    # 删掉被归因的 r2 后，r1 成为最后一条，配对仍在但换了提醒
    post_batch(client, [
        {"op": "delete", "record_type": "reminder", "record_id": "r2"},
    ])
    pair = get_pairings(client).json()[0]
    assert pair["reminder_record"] == "r1"

    # 再删 r1，签到失去窗口内提醒
    post_batch(client, [
        {"op": "delete", "record_type": "reminder", "record_id": "r1"},
    ])
    assert get_pairings(client).json() == []
    item = get_report(client, "2024-10", "sms").json()["items"][0]
    assert item["reminders_sent"] == 0 and item["attributed_count"] == 0


def test_validation_errors(client):
    """字段级校验：缺渠道、签到带渠道、坏月份。"""
    r = post_batch(client, [
        {"op": "insert", "record_type": "reminder", "record_id": "r1",
         "student_id": "s", "session_id": "x", "ts": BASE},  # 缺 channel
    ])
    assert r.status_code == 422

    r = post_batch(client, [
        {"op": "insert", "record_type": "checkin", "record_id": "c1",
         "student_id": "s", "session_id": "x", "ts": BASE, "channel": "sms"},
    ])
    assert r.status_code == 422

    assert get_report(client, "2024-13").status_code == 422
    assert get_report(client, "2024-10", channel="email").status_code == 422


def test_report_without_channel_returns_all(client):
    """不传 channel 时返回该月所有渠道格。"""
    post_batch(client, [
        {"op": "insert", "record_type": "reminder", "record_id": "r1",
         "student_id": "s", "session_id": "x", "ts": BASE, "channel": "sms"},
        {"op": "insert", "record_type": "reminder", "record_id": "r2",
         "student_id": "s", "session_id": "y", "ts": BASE, "channel": "in_app"},
        {"op": "insert", "record_type": "checkin", "record_id": "c1",
         "student_id": "s", "session_id": "x", "ts": BASE + DAY},
    ])
    rep = get_report(client, "2024-10").json()
    assert rep["channel"] is None
    by_channel = {it["channel"]: it for it in rep["items"]}
    assert set(by_channel) == {"sms", "in_app"}
    assert by_channel["sms"]["attributed_count"] == 1
    assert by_channel["in_app"]["attributed_count"] == 0


def test_distinct_student_sessions_counted_separately(client):
    """不同学员课次各自配对；同一课次多个学员互不影响。"""
    records = []
    for stu in ("a", "b"):
        records.append({"op": "insert", "record_type": "reminder",
                        "record_id": f"r-{stu}", "student_id": stu,
                        "session_id": "ses", "ts": BASE, "channel": "sms"})
        records.append({"op": "insert", "record_type": "checkin",
                        "record_id": f"c-{stu}", "student_id": stu,
                        "session_id": "ses", "ts": BASE + DAY})
    post_batch(client, records)
    item = get_report(client, "2024-10", "sms").json()["items"][0]
    assert item["reminders_sent"] == 2 and item["attributed_count"] == 2
    assert len(item["pairing_ids"]) == 2


def test_empty_batch_rejected(client):
    """空批次返回 422。"""
    r = post_batch(client, [])
    assert r.status_code == 422


def test_type_mismatch_rejects_and_delete_without_type_fields(client):
    """update 类型与库内不符整批拒收；delete 只需记录号与类型。"""
    post_batch(client, [
        {"op": "insert", "record_type": "reminder", "record_id": "r1",
         "student_id": "s", "session_id": "x", "ts": BASE, "channel": "sms"},
    ])
    # 库里 r1 是 reminder，按 checkin 撤销 -> 拒收
    r = post_batch(client, [
        {"op": "delete", "record_type": "checkin", "record_id": "r1"},
    ])
    assert r.status_code == 409

    # 按正确类型撤销，无需业务字段，发送数扣回
    r = post_batch(client, [
        {"op": "delete", "record_type": "reminder", "record_id": "r1"},
    ])
    assert r.status_code == 200
    item = get_report(client, "2024-10", "sms").json()["items"][0]
    assert item["reminders_sent"] == 0
