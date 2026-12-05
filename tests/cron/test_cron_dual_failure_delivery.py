"""Failure notices fan out to multiple targets with per-target isolation (P355 甲·票二).

The failure lane (``failure_deliver``) accepts the same comma-separated multi-target
grammar as ``deliver`` — pinned shape for job 515601885f5e: the command group AND the
operator DM. One leg failing (error string or raised transport fault) must never mute
the other legs; the failed target is named in the log and in the returned error
(fi_guards ``send_alert`` P327 dual-send semantics). Jobs with a single target behave
byte-identically to before.
"""

from unittest.mock import patch


def _telegram_gateway_config():
    from gateway.config import GatewayConfig, Platform, PlatformConfig
    config = GatewayConfig()
    config.platforms[Platform.TELEGRAM] = PlatformConfig(enabled=True)
    return config


def _dual_failure_lane(tmp_path, monkeypatch):
    """Failure lane pointing at the command group AND the operator DM (job
    515601885f5e's pinned shape): comma-separated multi-target, warnings on."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text(
        "display:\n  suppress_warning_notifications: false\n"
        "platforms:\n  telegram:\n    enabled: true\n"
    )
    return {
        "id": "dual-1", "name": "dual lane", "deliver": "local",
        "failure_deliver": "telegram:-1004368128611,telegram:8741631483",
    }


def test_dual_failure_targets_both_receive_the_notice(tmp_path, monkeypatch):
    from cron import scheduler_delivery as sd
    job = _dual_failure_lane(tmp_path, monkeypatch)
    chats = []

    def fake_standalone(t, content, media, target_errors, delivery_errors):
        chats.append(str(t.chat_id))
        return True

    with patch("gateway.config.load_gateway_config", return_value=_telegram_gateway_config()), \
         patch("cron.scheduler_delivery._deliver_standalone", side_effect=fake_standalone):
        assert sd._deliver_result(job, "nightly ingest failed", for_failure=True) is None

    assert chats == ["-1004368128611", "8741631483"]


def test_dual_failure_target_raising_does_not_block_the_other(tmp_path, monkeypatch, caplog):
    """雙投隔離測: 雙目標單邊擲例外 → 他邊照投＋log 含 target＋錯誤含 target。"""
    import logging

    from cron import scheduler_delivery as sd
    job = _dual_failure_lane(tmp_path, monkeypatch)
    chats = []

    def fake_standalone(t, content, media, target_errors, delivery_errors):
        chats.append(str(t.chat_id))
        if str(t.chat_id) == "-1004368128611":
            raise RuntimeError("transport exploded on the group leg")
        return True

    with patch("gateway.config.load_gateway_config", return_value=_telegram_gateway_config()), \
         patch("cron.scheduler_delivery._deliver_standalone", side_effect=fake_standalone), \
         caplog.at_level(logging.ERROR, logger="cron.scheduler_delivery"):
        error = sd._deliver_result(job, "nightly ingest failed", for_failure=True)

    assert chats == ["-1004368128611", "8741631483"], (
        "one target raising must never stop the other leg")
    assert error and "-1004368128611" in error, "the failed leg is reported with its target"
    assert any("-1004368128611" in r.getMessage() for r in caplog.records), (
        "the failure log names the target")


def test_single_target_jobs_are_unaffected(tmp_path, monkeypatch):
    """回歸: 他 job 單目標失敗投遞行為零變化（回傳 None、照投、無多余錯誤）。"""
    from cron import scheduler_delivery as sd
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text(
        "display:\n  suppress_warning_notifications: false\n"
        "platforms:\n  telegram:\n    enabled: true\n"
    )
    job = {"id": "single-1", "name": "single", "deliver": "local",
           "failure_deliver": "telegram:-1004368128611"}
    chats = []

    def fake_standalone(t, content, media, target_errors, delivery_errors):
        chats.append(str(t.chat_id))
        return True

    with patch("gateway.config.load_gateway_config", return_value=_telegram_gateway_config()), \
         patch("cron.scheduler_delivery._deliver_standalone", side_effect=fake_standalone):
        assert sd._deliver_result(job, "notice", for_failure=True) is None

    assert chats == ["-1004368128611"]
