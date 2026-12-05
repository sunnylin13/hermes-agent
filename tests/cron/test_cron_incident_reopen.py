"""Acked incidents re-open on sustained repeats; a green run ages the ack.

Two gaps on one card (P355 甲·票二/鏈A):

1. ``FR-1`` — an operator ``closed`` ack was permanently silent: the same fingerprint
   repeating forever produced zero alerts (real case: job 515601885f5e incident
   515601_18c9419af54b acked, then a whole night of failures with no ping). Now every
   repeat while ``closed`` counts a hit (``post_ack_hits``) and stamps the day
   (``post_ack_days``); once the incident has repeated ``REOPEN_AFTER_ACK_HITS`` times
   or across ``REOPEN_AFTER_ACK_DAYS`` distinct days the SAME row revives as
   ``detected`` (``reopen_count`` += 1) and alerts again. No new fingerprint row is
   ever minted for a re-open.
2. ``FR-2`` — a successful run now also ages an operator ``closed`` ack to
   ``resolved`` (it used to skip ``closed`` rows): after the job healed, a repeat is a
   NEW event that alerts immediately — the old ack no longer applies.
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

# Import before the home-IO guard fixture is live: a default install keeps this
# checkout inside ``~/.hermes``, and a git worktree's admin dir (where run_agent's
# bootstrap stats the interrupted-update marker) sits OUTSIDE the checkout the guard
# exempts as test-owned. Importing at collection lets that read-only fast path run
# unguarded; the runtime import behind ``patch("run_agent.AIAgent")`` is a no-op.
import run_agent

from cron import incidents
import cron.jobs as cron_jobs
import cron.scheduler as sched


def _point_db(monkeypatch, tmp_path):
    """Point the incident store at a throwaway executions.db (never the real one)."""
    monkeypatch.setattr(incidents, "EXECUTIONS_FILE", tmp_path / "cron" / "executions.db")
    return incidents


def _job(**overrides):
    job = {
        "id": "reopen-gating-test",
        "name": "reopen gating test",
        "prompt": "hello",
        "enabled": True,
        "state": "scheduled",
        "schedule": {"kind": "interval", "minutes": 5, "display": "every 5m"},
        "deliver": "slack:alerts",
        "model": "test-model",
        "provider": None,
        "provider_snapshot": "openrouter",
        "base_url": None,
    }
    job.update(overrides)
    return job


def _tick_failing(job, tmp_path, deliveries, error="boom unrelated"):
    """One run_one_job tick whose agent raises ``error`` (the failure path that
    composes the per-run failure ping). ``deliveries`` counts the pings that left the
    process (the durable-queue enqueue is the send seam here)."""

    (tmp_path / "config.yaml").write_text(
        "platforms:\n  slack:\n    enabled: true\n    token: xoxb-test\n"
    )

    def fake_deliver(execution_id, jb, content, **kwargs):
        deliveries.append(content)
        return {"status": "pending"}

    with cron_jobs.use_cron_store(tmp_path), \
         patch("cron.scheduler._hermes_home", tmp_path), \
         patch("cron.scheduler_delivery._resolve_origin", return_value=None), \
         patch("hermes_cli.env_loader.load_hermes_dotenv"), \
         patch("hermes_cli.env_loader.reset_secret_source_cache"), \
         patch("tools.mcp.discovery.discover_mcp_tools", return_value=[]), \
         patch("hermes_cli.runtime_provider.resolve_runtime_provider",
               return_value={
                   "api_key": "test-key",
                   "base_url": "https://example.invalid/v1",
                   "provider": "openrouter",
                   "api_mode": "chat_completions",
               }), \
         patch("cron.delivery_queue.enqueue", side_effect=fake_deliver), \
         patch("run_agent.AIAgent") as mock_agent_cls:
        mock_agent = MagicMock()
        mock_agent.run_conversation.side_effect = RuntimeError(error)
        mock_agent_cls.return_value = mock_agent
        sched.run_one_job(dict(job))
        assert mock_agent.run_conversation.called
    return mock_agent_cls.called


# ── FR-1: post-ack re-open ─────────────────────────────────────────────────


def test_two_post_ack_repeats_reopen_the_same_row_and_alert_again(monkeypatch, tmp_path, cron_owner):
    """正測: ack → 2 復發拍 → 同列復活 detected＋重開拍必投、reopen_count=1。"""
    inc = _point_db(monkeypatch, tmp_path)
    deliveries = []
    job = _job()
    with cron_jobs.use_cron_store(tmp_path):
        cron_jobs.save_jobs([job])
        _tick_failing(job, tmp_path, deliveries, error="nightly ingest exploded")
        assert len(deliveries) == 1
        (row,) = inc.list_incidents()
        inc_id = row["id"]
        assert inc.ack_incident(inc_id) is True

        # Tolerance window: one post-ack repeat stays silent.
        _tick_failing(job, tmp_path, deliveries, error="nightly ingest exploded")
        assert len(deliveries) == 1, "one repeat inside the window must not re-ping"
        mid = inc.get_incident(inc_id)
        assert mid["state"] == "closed" and mid["post_ack_hits"] == 1

        # Second repeat: threshold hit → the SAME row revives and the ping goes out.
        _tick_failing(job, tmp_path, deliveries, error="nightly ingest exploded")
        assert len(deliveries) == 2, "hitting the re-open gate must alert again"
        after = inc.get_incident(inc_id)
        assert after["state"] == "detected"
        assert after["reopen_count"] == 1
        assert after["post_ack_hits"] == 0 and after["post_ack_days"] == ""
        assert after["alerted_at"] is None and after["closed_at"] is None
        assert after["reopened_at"]
        assert inc.count_incidents() == 1, "re-open revives the same row, never a new one"


def test_single_post_ack_repeat_stays_suppressed(monkeypatch, tmp_path, cron_owner):
    """負測: ack → 1 復發拍未達閘值 → 仍抑制零投遞。"""
    inc = _point_db(monkeypatch, tmp_path)
    deliveries = []
    job = _job()
    with cron_jobs.use_cron_store(tmp_path):
        cron_jobs.save_jobs([job])
        _tick_failing(job, tmp_path, deliveries, error="boom below gate")
        assert len(deliveries) == 1
        inc_id = inc.list_incidents()[0]["id"]
        assert inc.ack_incident(inc_id) is True

        _tick_failing(job, tmp_path, deliveries, error="boom below gate")

        assert len(deliveries) == 1, "under the gate the ack keeps holding"
        row = inc.get_incident(inc_id)
        assert row["state"] == "closed"
        assert row["post_ack_hits"] == 1
        assert row["post_ack_days"] == inc._hermes_now().date().isoformat()
        assert row["reopen_count"] == 0


def test_post_ack_days_spanning_two_days_reopen_on_the_first_repeat(monkeypatch, tmp_path, cron_owner):
    """跨日測: post_ack_days 人造跨 2 日 → 1 拍亦重開必投。"""
    inc = _point_db(monkeypatch, tmp_path)
    deliveries = []
    job = _job()
    with cron_jobs.use_cron_store(tmp_path):
        cron_jobs.save_jobs([job])
        _tick_failing(job, tmp_path, deliveries, error="boom day span")
        assert len(deliveries) == 1
        inc_id = inc.list_incidents()[0]["id"]
        assert inc.ack_incident(inc_id) is True

        # A repeat was already counted on a distinct earlier day; today's repeat is
        # only the second HIT, but the day span (>= 2 distinct days) trips the gate.
        with inc._transaction() as conn:
            conn.execute(
                "UPDATE cron_incidents SET post_ack_hits=1, post_ack_days='2020-01-01' "
                "WHERE id=?", (inc_id,))

        _tick_failing(job, tmp_path, deliveries, error="boom day span")

        assert len(deliveries) == 2, "two distinct days must re-open even on one hit"
        row = inc.get_incident(inc_id)
        assert row["state"] == "detected"
        assert row["reopen_count"] == 1
        assert row["post_ack_hits"] == 0 and row["post_ack_days"] == ""


def test_repeated_reopen_cycles_keep_bumping_reopen_count(monkeypatch, tmp_path):
    """Store level: after a re-open, acking again re-arms the gate and the counter
    restarts from zero (a re-open must not inherit stale hit counts)."""
    inc = _point_db(monkeypatch, tmp_path)
    inc_id, _ = inc.upsert_incident("job-1", "same flaky text")
    inc.ack_incident(inc_id)

    inc.upsert_incident("job-1", "same flaky text")
    _, is_new = inc.upsert_incident("job-1", "same flaky text")
    assert is_new is True
    assert inc.get_incident(inc_id)["reopen_count"] == 1

    # Alerted → acked again → the gate runs a fresh window from zero.
    inc.set_incident_state(inc_id, "alerted")
    assert inc.ack_incident(inc_id) is True
    assert inc.upsert_incident("job-1", "same flaky text") == (inc_id, False)
    _, is_new = inc.upsert_incident("job-1", "same flaky text")
    assert is_new is True
    row = inc.get_incident(inc_id)
    assert row["reopen_count"] == 2 and row["state"] == "detected"


def test_schema_upgrade_adds_post_ack_columns_idempotently(monkeypatch, tmp_path):
    """舊庫原位升級冪等: legacy table without the new columns upgrades on open, twice."""
    db = tmp_path / "cron" / "executions.db"
    db.parent.mkdir(parents=True)
    conn = sqlite3.connect(db)
    conn.execute(
        """CREATE TABLE cron_incidents (
             id TEXT PRIMARY KEY, job_id TEXT NOT NULL, error_sig TEXT NOT NULL,
             state TEXT NOT NULL, failure_type TEXT NOT NULL DEFAULT 'unknown',
             first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL,
             acked_at TEXT, alerted_at TEXT, closed_at TEXT,
             error TEXT NOT NULL, output_file TEXT)""")
    conn.execute(
        "INSERT INTO cron_incidents (id, job_id, error_sig, state, first_seen_at,"
        " last_seen_at, error) VALUES ('old_1','job-old','sig','closed',"
        " '2020-01-01T00:00:00+08:00','2020-01-01T00:00:00+08:00','legacy')")
    conn.commit()
    conn.close()
    monkeypatch.setattr(incidents, "EXECUTIONS_FILE", db)

    for _ in range(2):  # idempotent in-place upgrade
        with incidents._transaction() as _upgraded:
            pass

    with incidents._connect() as probe:
        cols = {r[1] for r in probe.execute("PRAGMA table_info(cron_incidents)")}
    assert {"post_ack_hits", "post_ack_days", "reopen_count", "reopened_at"} <= cols
    row = incidents.get_incident("old_1")
    assert row["post_ack_hits"] == 0 and row["post_ack_days"] == ""
    assert row["reopen_count"] == 0 and row["reopened_at"] is None


# ── FR-2: a green run ages the ack ─────────────────────────────────────────


def test_recovered_run_ages_the_operator_ack_and_resets_counters(monkeypatch, tmp_path):
    """closed → resolved on a successful run; the old ack's counters do not leak into
    the next window; a repeat after healing is a new event (reopens immediately)."""
    inc = _point_db(monkeypatch, tmp_path)
    inc_id, _ = inc.upsert_incident("job-9", "known flaky")
    inc.ack_incident(inc_id)
    inc.upsert_incident("job-9", "known flaky")  # one suppressed post-ack hit
    assert inc.get_incident(inc_id)["post_ack_hits"] == 1

    assert inc.close_incidents_for_recovered_job("job-9") == 1

    row = inc.get_incident(inc_id)
    assert row["state"] == "resolved"
    assert row["post_ack_hits"] == 0 and row["post_ack_days"] == ""
    _, reopened = inc.upsert_incident("job-9", "known flaky")
    assert reopened is True
    assert inc.get_incident(inc_id)["state"] == "detected"


def test_ack_does_not_survive_a_green_tick_at_scheduler_level(monkeypatch, tmp_path, cron_owner):
    """老化測: ack → 成功拍 → closed 轉 resolved → 同指紋再失敗 → 立即必投。"""
    inc = _point_db(monkeypatch, tmp_path)
    deliveries = []
    job = _job()
    with cron_jobs.use_cron_store(tmp_path):
        cron_jobs.save_jobs([job])
        _tick_failing(job, tmp_path, deliveries, error="boom aging")
        assert len(deliveries) == 1
        inc_id = inc.list_incidents()[0]["id"]
        assert inc.ack_incident(inc_id) is True

        # Green run: the real success composition path resolves the job's incidents.
        content, *_ = sched._compose_run_delivery(
            job, success=True, error=None, final_response="all good", output_file=None)
        assert content == "all good"
        assert inc.get_incident(inc_id)["state"] == "resolved"

        _tick_failing(job, tmp_path, deliveries, error="boom aging")
        assert len(deliveries) == 2, "the aged ack must not suppress the next repeat"
        assert inc.get_incident(inc_id)["state"] == "detected"
