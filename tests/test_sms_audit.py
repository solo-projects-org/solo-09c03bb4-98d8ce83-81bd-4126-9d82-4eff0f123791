"""短信频控核查与增量重算测试。"""
from __future__ import annotations

import importlib
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(monkeypatch):
    tmpdir = tempfile.mkdtemp()
    db_path = Path(tmpdir) / "test_sms_audit.db"
    monkeypatch.setenv("REMINDER_DB_PATH", str(db_path))

    import app.config
    import app.database
    import app.audit
    import app.service
    import app.main
    importlib.reload(app.config)
    importlib.reload(app.database)
    importlib.reload(app.audit)
    importlib.reload(app.service)
    importlib.reload(app.main)

    app.database.init_db()
    with TestClient(app.main.app) as c:
        yield c


BASE = 1727740800  # 2024-10-01T00:00:00Z
DAY = 86400


def sms(record_id, student="s1", session="ses", ts=BASE, **extra):
    rec = {
        "op": "insert",
        "record_type": "reminder",
        "record_id": record_id,
        "student_id": student,
        "session_id": session,
        "ts": ts,
        "channel": "sms",
    }
    rec.update(extra)
    return rec


def overlimit_ids(client, path="/v1/sms-audits", month="2024-10", **params):
    q = {"month": month, **params}
    r = client.get(path, params=q)
    assert r.status_code == 200, r.text
    body = r.json()
    assert isinstance(body, list)
    return [(x["record_id"], tuple(x["occupant_record_ids"])) for x in body]


def test_third_sms_in_24h_is_overlimit_and_overlimit_does_not_occupy(client):
    client.post("/v1/records/batch", json=[
        sms("a", ts=BASE),
        sms("b", ts=BASE + 10),
        sms("c", ts=BASE + 20),
        # 距 a 恰好 24h：a 出窗；b 仍在，因此 d 占第二个名额
        sms("d", ts=BASE + DAY),
        # c 超限不占名额；此刻窗内是 b,d，所以 e 超限
        sms("e", ts=BASE + DAY + 1),
    ])

    assert overlimit_ids(client) == [
        ("c", ("a", "b")),
        ("e", ("b", "d")),
    ]

    item = client.get("/v1/sms-audits", params={"month": "2024-10"}).json()[0]
    assert item["occupying_record_ids"] == ["a", "b"]
    assert item["quota_record_ids"] == ["a", "b"]
    assert item["blocked_by"] == ["a", "b"]
    assert item["occupant_records"] == [
        {"record_id": "a", "ts": BASE},
        {"record_id": "b", "ts": BASE + 10},
    ]


def test_same_second_record_id_order_counts_earlier_ids(client):
    client.post("/v1/records/batch", json=[
        sms("sms-3", ts=BASE),
        sms("sms-1", ts=BASE),
        sms("sms-2", ts=BASE),
    ])

    # 排序为 sms-1, sms-2, sms-3；第三条 sms-3 被前两个名额拦下。
    assert overlimit_ids(client) == [("sms-3", ("sms-1", "sms-2"))]


def test_exact_24_hour_boundary_is_excluded(client):
    client.post("/v1/records/batch", json=[
        sms("a", ts=BASE),
        sms("exact", ts=BASE + DAY),
        sms("after", ts=BASE + DAY + 1),
    ])

    # exact 与 a 恰好相隔 24h，a 不算；exact 占第一个名额。
    # after 时 a 更早已出窗，exact 占一个名额，所以 after 不超限。
    assert overlimit_ids(client) == []


def test_audit_is_per_student_across_sessions_and_ignores_in_app(client):
    client.post("/v1/records/batch", json=[
        sms("a", student="stu-a", session="session-1", ts=BASE),
        sms("b", student="stu-a", session="session-2", ts=BASE + 1),
        sms("c", student="stu-a", session="session-3", ts=BASE + 2),
        sms("other-student", student="stu-b", session="session-1", ts=BASE + 3),
        {
            "op": "insert",
            "record_type": "reminder",
            "record_id": "app1",
            "student_id": "stu-a",
            "session_id": "session-9",
            "ts": BASE + 4,
            "channel": "in_app",
        },
    ])

    assert overlimit_ids(client) == [("c", ("a", "b"))]
    assert overlimit_ids(client, student_id="stu-b") == []


def test_utc_month_filter(client):
    nov1 = 1730419200
    client.post("/v1/records/batch", json=[
        sms("oct", ts=BASE),                 # 10 月初，远离 11 月测试窗
        sms("nov-a", ts=nov1),
        sms("nov-b", ts=nov1 + 1),
        sms("nov-c", ts=nov1 + 2),
    ])

    assert [rid for rid, _ in overlimit_ids(client, month="2024-11")] == ["nov-c"]
    assert overlimit_ids(client, month="2024-10") == []


def test_object_envelope_alias(client):
    client.post("/v1/records/batch", json=[
        sms("a", ts=BASE),
        sms("b", ts=BASE + 1),
        sms("c", ts=BASE + 2),
    ])
    r = client.get("/v1/audits/sms-frequency", params={"month": "2024-10"})
    assert r.status_code == 200
    body = r.json()
    assert body["month"] == "2024-10"
    assert body["count"] == 1
    assert body["items"][0]["record_id"] == "c"
    assert body["items"][0]["occupant_record_ids"] == ["a", "b"]


def test_cross_month_correction_moves_audit_result(client):
    nov1 = 1730419200
    r = client.post("/v1/records/batch", json=[
        sms("blocker-1", ts=nov1 - 20),  # Oct 31 23:59:40
        sms("blocker-2", ts=nov1 - 10),  # Oct 31 23:59:50
        sms("blocked", ts=nov1),         # Nov 1 00:00:00, over limit
    ])
    assert r.status_code == 200, r.text
    assert [rid for rid, _ in overlimit_ids(client, month="2024-11")] == ["blocked"]
    assert overlimit_ids(client, month="2024-10") == []

    # 跨月更正被拦短信到 10 月 31 日 23:59:59；仍排在两个 blocker 后，仍超限。
    r = client.post("/v1/records/batch", json=[
        sms("blocked", ts=nov1 - 1, op="update"),
    ])
    assert r.status_code == 200, r.text

    assert overlimit_ids(client, month="2024-11") == []
    assert overlimit_ids(client, month="2024-10") == [
        ("blocked", ("blocker-1", "blocker-2"))
    ]


def test_delete_recomputes_audit(client):
    client.post("/v1/records/batch", json=[
        sms("a", ts=BASE),
        sms("b", ts=BASE + 1),
        sms("c", ts=BASE + 2),
    ])
    assert [rid for rid, _ in overlimit_ids(client)] == ["c"]

    r = client.post("/v1/records/batch", json=[
        {"op": "delete", "record_type": "reminder", "record_id": "b"}
    ])
    assert r.status_code == 200
    assert overlimit_ids(client) == []

    # 补回 b 后 c 再次超限。
    r = client.post("/v1/records/batch", json=[sms("b", ts=BASE + 1)])
    assert r.status_code == 200
    assert overlimit_ids(client) == [("c", ("a", "b"))]


def test_failed_batch_preserves_audit(client):
    client.post("/v1/records/batch", json=[
        sms("a", ts=BASE),
        sms("b", ts=BASE + 1),
        sms("c", ts=BASE + 2),
    ])

    before = client.get("/v1/sms-audits", params={"month": "2024-10"}).json()
    r = client.post("/v1/records/batch", json=[
        # update 缺少 student_id/session_id -> 请求体校验失败，不进事务
        {"op": "update", "record_type": "reminder", "record_id": "a", "ts": BASE + 4},
    ])
    assert r.status_code == 422

    r = client.post("/v1/records/batch", json=[
        sms("new", ts=BASE + 3),
        {"op": "delete", "record_type": "reminder", "record_id": "does-not-exist"},
    ])
    assert r.status_code == 409

    after = client.get("/v1/sms-audits", params={"month": "2024-10"}).json()
    assert after == before


def test_existing_database_without_audit_table_is_backfilled(monkeypatch):
    tmpdir = tempfile.mkdtemp()
    db_path = Path(tmpdir) / "old.db"
    monkeypatch.setenv("REMINDER_DB_PATH", str(db_path))

    import app.config
    import app.database
    import app.audit
    importlib.reload(app.config)
    importlib.reload(app.database)
    importlib.reload(app.audit)

    # 模拟旧版本库：只建来源表并写入三条短信。
    conn = app.database._connect(db_path)
    conn.execute(
        """
        CREATE TABLE source_records (
            record_id TEXT PRIMARY KEY,
            record_type TEXT NOT NULL,
            student_id TEXT NOT NULL,
            session_id TEXT NOT NULL,
            ts INTEGER NOT NULL,
            channel TEXT,
            created_at INTEGER NOT NULL
        )
        """
    )
    for idx, rid in enumerate(("old1", "old2", "old3")):
        conn.execute(
            "INSERT INTO source_records VALUES (?,?,?,?,?,?,?)",
            (rid, "reminder", "old-student", "ses", BASE + idx, "sms", 0),
        )
    conn.commit()
    conn.close()

    app.database.init_db()
    conn = app.database.get_connection()
    rows = conn.execute(
        "SELECT record_id, is_overlimit, occupant_ids FROM sms_audit_decisions "
        "ORDER BY ts, record_id"
    ).fetchall()
    conn.close()

    assert [(r["record_id"], r["is_overlimit"]) for r in rows] == [
        ("old1", 0),
        ("old2", 0),
        ("old3", 1),
    ]
    assert rows[2]["occupant_ids"] == "old1,old2"


def test_incremental_reuses_unchanged_tail_after_window_state_converges(client):
    import app.audit
    import app.database

    far = BASE + 2 * DAY
    client.post("/v1/records/batch", json=[
        sms("r1", student="reuse-student", ts=BASE),
        sms("r2", student="reuse-student", ts=BASE + 1),
        sms("r3", student="reuse-student", ts=BASE + 2),
        sms("r4", student="reuse-student", ts=far),
        sms("r5", student="reuse-student", ts=far + 1),
        sms("r6", student="reuse-student", ts=far + 2),
    ])

    # 直接在事务中模拟“来源已插入、核查尚未增量更新”的写入后状态。
    with app.database.write_transaction() as conn:
        conn.execute(
            "INSERT INTO source_records (record_id, record_type, student_id, session_id, "
            "ts, channel, created_at) VALUES (?, 'reminder', ?, ?, ?, 'sms', 0)",
            ("inserted-earlier", "reuse-student", "ses", BASE - 1),
        )
        stats = app.audit.reconcile_student_audits(conn, {"reuse-student"})

    student_stats = stats["reuse-student"]
    assert student_stats["mode"] == "reused_tail"
    assert student_stats["reused"] >= 3  # r4/r5/r6 尾部判定和占额依据照用

    conn = app.database.get_connection()
    try:
        rows = conn.execute(
            "SELECT record_id, is_overlimit FROM sms_audit_decisions "
            "WHERE student_id='reuse-student' ORDER BY ts, record_id"
        ).fetchall()
    finally:
        conn.close()
    outcomes = {r["record_id"]: r["is_overlimit"] for r in rows}
    assert outcomes["inserted-earlier"] == 0
    assert outcomes["r1"] == 0
    assert outcomes["r2"] == 1  # inserted-earlier + r1 occupy quota
    assert outcomes["r3"] == 1


def test_audit_failure_rolls_back_entire_batch(client, monkeypatch):
    import app.database
    import app.service
    from app.models import BatchRecord

    def boom(conn, student_ids):
        raise RuntimeError("simulated audit failure")

    monkeypatch.setattr(app.service.audit, "reconcile_student_audits", boom)

    record = BatchRecord.model_validate(sms("rollback-me", ts=BASE))
    with pytest.raises(RuntimeError, match="simulated audit failure"):
        app.service.apply_batch([record])

    conn = app.database.get_connection()
    try:
        source_count = conn.execute("SELECT COUNT(*) AS c FROM source_records").fetchone()["c"]
        audit_count = conn.execute(
            "SELECT COUNT(*) AS c FROM sms_audit_decisions"
        ).fetchone()["c"]
    finally:
        conn.close()
    assert source_count == 0
    assert audit_count == 0


def test_incremental_results_match_full_evaluation_after_random_mutations(client, monkeypatch):
    import random
    import app.database
    from app import audit

    rng = random.Random(20261127)
    ids = [f"m{i:03d}" for i in range(24)]

    def record_for(i):
        # 故意制造同秒、跨月边界和 24h 边界附近的修改。
        return sms(
            ids[i],
            student_id="random-student",
            session_id=f"ses-{i % 3}",
            ts=BASE + rng.choice([0, 1, 2, 10, 100, DAY - 1, DAY, DAY + 1, 2 * DAY]),
        )

    # 初始随机插入。
    assert client.post("/v1/records/batch", json=[record_for(i) for i in range(12)]).status_code == 200

    for step in range(18):
        op = rng.choice(["insert", "update", "delete"])
        if op == "insert":
            unused = [i for i in range(24) if i >= 12 or True]
            idx = rng.randrange(24)
            payload = record_for(idx)  # 可能撞号；409 也必须保持原状
        elif op == "update":
            idx = rng.randrange(12)
            payload = record_for(idx)
            payload["op"] = "update"
        else:
            idx = rng.randrange(12)
            payload = {"op": "delete", "record_type": "reminder", "record_id": ids[idx]}

        response = client.post("/v1/records/batch", json=[payload])
        assert response.status_code in {200, 409, 422}

        conn = app.database.get_connection()
        try:
            source_rows = audit._fetch_sms_rows(conn, "random-student")
            expected = audit.evaluate_all(source_rows)
            actual_rows = audit._fetch_old_decisions(conn, "random-student")
        finally:
            conn.close()

        actual = {r["record_id"]: r for r in actual_rows}
        assert set(actual) == {d["record_id"] for d in expected}
        for exp in expected:
            got = actual[exp["record_id"]]
            assert got["ts"] == exp["ts"]
            assert got["is_overlimit"] == exp["is_overlimit"], (step, exp["record_id"])
            assert got["occupant_ids"] == exp["occupant_ids"]
            assert got["before_ids"] == exp["before_ids"]
            assert got["active_ids"] == exp["active_ids"]
