import threading


def test_start_pipeline_rejects_duplicate_running_pipeline(monkeypatch):
    from app import pipeline

    started = threading.Event()
    release = threading.Event()

    def fake_run_pipeline(config):
        started.set()
        release.wait(timeout=5)

    monkeypatch.setattr(pipeline, "_run_pipeline", fake_run_pipeline)
    with pipeline._pipeline_start_lock:
        pipeline._pipeline_thread = None

    try:
        assert pipeline.start_pipeline({"pipeline": {"target_balance": 1}}) is True
        assert started.wait(timeout=1)
        assert pipeline.is_pipeline_running() is True
        assert pipeline.start_pipeline({"pipeline": {"target_balance": 2}}) is False
    finally:
        with pipeline._pipeline_start_lock:
            thread = pipeline._pipeline_thread
        release.set()
        if thread is not None:
            thread.join(timeout=2)
        with pipeline._pipeline_start_lock:
            pipeline._pipeline_thread = None


def test_start_pipeline_allows_restart_after_thread_exits(monkeypatch):
    from app import pipeline

    calls = []

    def fake_run_pipeline(config):
        calls.append(config)

    monkeypatch.setattr(pipeline, "_run_pipeline", fake_run_pipeline)
    with pipeline._pipeline_start_lock:
        pipeline._pipeline_thread = None

    assert pipeline.start_pipeline({"run": 1}) is True
    with pipeline._pipeline_start_lock:
        thread = pipeline._pipeline_thread
    if thread is not None:
        thread.join(timeout=2)

    assert pipeline.is_pipeline_running() is False
    assert pipeline.start_pipeline({"run": 2}) is True
    with pipeline._pipeline_start_lock:
        thread = pipeline._pipeline_thread
    if thread is not None:
        thread.join(timeout=2)

    assert calls == [{"run": 1}, {"run": 2}]
    with pipeline._pipeline_start_lock:
        pipeline._pipeline_thread = None


def test_failed_start_does_not_undo_a_stop(monkeypatch, tmp_path):
    import pytest
    from app import pipeline, state
    from app.services import buff_checkout_guard as guard

    instance = state.State()
    instance.request_stop()
    monkeypatch.setattr(guard, "_GUARD_PATH", tmp_path / "gate.json")
    monkeypatch.setattr(pipeline, "get_state", lambda: instance)
    monkeypatch.setattr(pipeline, "get_pipeline_start_blocker", lambda: {})
    monkeypatch.setattr(pipeline, "get_buff_credentials", lambda: {})
    with pytest.raises(ValueError, match="BUFF"):
        pipeline.start_pipeline({}, authorization={"account_id": "A"})
    assert instance.is_stop_requested()


def test_stop_during_start_checks_wins_over_the_earlier_start(monkeypatch, tmp_path):
    from app import pipeline, state
    from app.services import buff_checkout_guard as guard

    instance = state.State()
    instance.request_stop()
    launched = []

    def stop_again():
        instance.request_stop()
        return {}

    monkeypatch.setattr(guard, "_GUARD_PATH", tmp_path / "gate.json")
    monkeypatch.setattr(pipeline, "get_state", lambda: instance)
    monkeypatch.setattr(pipeline, "get_pipeline_start_blocker", stop_again)
    monkeypatch.setattr(pipeline, "_run_pipeline", lambda _: launched.append(True))
    assert not pipeline.start_pipeline({})
    assert instance.is_stop_requested() and not launched
