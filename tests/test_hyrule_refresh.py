"""Background refreshes must remain retryable after a failed session or worker launch."""
import importlib.util
import sys
import threading
from pathlib import Path
from types import SimpleNamespace as Stub
from unittest.mock import Mock, patch

import pytest


@pytest.fixture(scope="module", params=["plugins.v2", "plugins.v3"])
def entrypoint(request):
    path = Path(__file__).resolve().parents[1] / request.param / "subtitlemanualupload" / "__init__.py"
    spec = importlib.util.spec_from_file_location("hyrule_refresh_test", path)
    module = importlib.util.module_from_spec(spec)
    host = {
        spec.name: module,
        "app.plugins": Stub(_PluginBase=object),
        "app.schemas.types": Stub(EventType=Stub(TransferComplete=1)),
        "app.db.models.transferhistory": Stub(TransferHistory=None),
        "app.sdk.events": Stub(eventmanager=Stub(register=lambda event: lambda func: func)),
        "app.sdk.logging": Stub(logger=Mock()),
        "app.db.session": Stub(SessionFactory=None),
    }
    with patch.dict(sys.modules, host):
        spec.loader.exec_module(module)
        yield module


@pytest.fixture
def refresh(entrypoint, tmp_path, monkeypatch):
    plugin = entrypoint.SubtitleManualUpload()
    plugin.init_plugin()
    plugin._studio = entrypoint.Studio(tmp_path, entrypoint.DEFAULT.copy(), None)
    plugin.get_data = lambda *args, **kwargs: {}
    page, session = Mock(return_value=[]), Stub(close=Mock())
    monkeypatch.setattr(entrypoint, "logger", Mock())
    monkeypatch.setattr(entrypoint, "SessionFactory", lambda: session)
    monkeypatch.setattr(entrypoint, "TransferHistory", Stub(list_by_page=page))
    monkeypatch.setattr(entrypoint, "threading", Stub(Thread=lambda *, target, **kw: Stub(start=target)))
    return entrypoint, plugin, session, page


@pytest.fixture
def waiting(refresh):
    module, _, _, _ = refresh
    tasks = []
    module.threading.Thread = lambda *, target, **kw: Stub(start=lambda: tasks.append(target))
    return tasks


@pytest.mark.parametrize("read_error", [None, OSError("missing page"), StopIteration()])
def test_session_close_failure_allows_a_new_refresh(refresh, read_error):
    module, plugin, session, page = refresh
    page.side_effect = read_error
    session.close.side_effect = ValueError("close failed")
    plugin.refresh()
    assert not plugin._indexing and not plugin._index_lock.locked()
    reason = type(read_error).__name__ if read_error else ""
    assert plugin._index_error == ("索引读取失败：" + reason if reason else "")
    assert page.call_args.kwargs["db"] is session
    expected = [reason, "ValueError"] if reason else ["ValueError"]
    assert [call.args[1] for call in module.logger.warning.call_args_list] == expected
    session.close.side_effect = page.side_effect = None
    plugin.refresh()
    assert page.call_count == session.close.call_count == 2
    assert not plugin._indexing and not plugin._index_error


@pytest.mark.parametrize("method", ["refresh", "inventory_scan"])
@pytest.mark.parametrize("construct", [True, False])
def test_failed_start_does_not_keep_worker_busy(refresh, method, construct, monkeypatch):
    module, plugin, _, page = refresh
    retry = getattr(plugin, method)
    launch = module.threading.Thread
    error = RuntimeError("no worker")
    fail = Mock(side_effect=error)
    module.threading.Thread = fail if construct else lambda **kwargs: Stub(start=fail)
    with pytest.raises(RuntimeError) as failure:
        retry()
    assert failure.value is error
    assert not plugin._indexing and not plugin._inventory_progress
    assert not plugin._index_lock.locked() and not plugin._inventory_lock.locked()
    module.threading.Thread = launch
    monkeypatch.setattr(module.inventory, "configured_servers", lambda: [])
    monkeypatch.setattr(module.inventory, "scan", Mock(return_value=None))
    retry()
    assert (page if method == "refresh" else module.inventory.scan).call_count == 1


@pytest.mark.parametrize("fail_history", [False, True])
def test_live_refresh_owns_only_its_original_lock(refresh, waiting, fail_history):
    module, plugin, session, page = refresh
    plugin.refresh()
    plugin.refresh()
    assert len(waiting) == 1 and plugin._indexing
    old_lock = plugin._index_lock
    plugin._studio, plugin._index_lock = object(), threading.Lock()
    plugin._index_lock.acquire()
    plugin._history_error = "new history"
    plugin._index_error = "new index"
    page.side_effect = OSError("old index")
    if fail_history:
        plugin.get_data = Mock(side_effect=OSError("history unavailable"))
    session.close.side_effect = OSError("closed during reset")
    waiting.pop()()
    assert not old_lock.locked()
    assert plugin._indexing and plugin._index_lock.locked()
    assert plugin._history_error == "new history" and plugin._index_error == "new index"
    plugin._index_lock.release()


@pytest.mark.parametrize("replace", [True, False])
def test_late_inventory_save_cannot_publish_after_stop_or_reload(refresh, monkeypatch, replace):
    module, plugin, _, _ = refresh

    def replace_studio(*args):
        if not replace:
            plugin._studio.stop.set()
            return
        plugin._studio = object()
        plugin._inventory_progress = "new scan"
        plugin._inventory_snapshot = {"new": True}

    monkeypatch.setattr(module.inventory, "configured_servers", lambda: [])
    monkeypatch.setattr(module.inventory, "scan", Mock(return_value={"old": True}))
    monkeypatch.setattr(module, "save_json", replace_studio)
    plugin.inventory_scan()
    assert plugin._inventory_progress == ("new scan" if replace else "")
    assert plugin._inventory_snapshot == ({"new": True} if replace else {})


def test_no_session_does_not_trigger_a_close_failure(refresh):
    module, plugin, _, page = refresh
    module.SessionFactory = None
    plugin.refresh()
    assert page.call_args.kwargs["db"] is None
    assert not plugin._index_error and not module.logger.warning.called


def test_reset_precedes_unlock_when_reporting_a_failure_raises(refresh, waiting, monkeypatch):
    module, plugin, session, _ = refresh
    lock, busy = plugin._index_lock, []

    def release():
        busy.append(plugin._indexing)
        lock.release()

    plugin._index_lock = Stub(acquire=lock.acquire, release=release)
    session.close.side_effect = OSError("close failed")
    error = RuntimeError("cannot log")
    monkeypatch.setattr(module, "logger", Stub(warning=Mock(side_effect=error)))
    plugin.refresh()
    with pytest.raises(RuntimeError) as failure:
        waiting.pop()()
    assert failure.value is error and busy == [False] and not lock.locked()


@pytest.mark.parametrize("mode", ["error", "success", "stopped", "replaced"])
def test_inventory_worker_releases_only_its_own_lock(refresh, waiting, monkeypatch, mode):
    module, plugin, _, _ = refresh
    saved = []
    old_lock, old_studio = plugin._inventory_lock, plugin._studio
    snapshot = {"items": ["synthetic"]}
    monkeypatch.setattr(module, "save_json", lambda path, data: saved.append(data))
    monkeypatch.setattr(module.inventory, "configured_servers", lambda: [])

    def scan(_, paths, progress, stop, mapping):
        progress("busy")
        if mode == "error":
            raise ValueError("expected fixture error")
        if mode == "stopped":
            old_studio.stop.set()
        return snapshot

    monkeypatch.setattr(module.inventory, "scan", scan)
    plugin.inventory_scan()
    plugin.inventory_scan()
    assert len(waiting) == 1 and plugin._inventory_progress and old_lock.locked()
    if mode == "replaced":
        plugin._studio, plugin._inventory_lock = object(), threading.Lock()
        plugin._inventory_lock.acquire()
        plugin._inventory_progress = "replacement"
        plugin._inventory_snapshot = {"owner": "replacement"}
    waiting.pop()()
    assert not old_lock.locked()
    assert saved == ([snapshot] if mode == "success" else [])
    if mode == "replaced":
        assert plugin._inventory_progress == "replacement" and plugin._inventory_lock.locked()
        assert plugin._inventory_snapshot == {"owner": "replacement"}
        plugin._inventory_lock.release()
    else:
        assert plugin._inventory_progress == ""
        assert plugin._inventory_error == ("expected fixture error" if mode == "error" else "")
        assert plugin._inventory_snapshot == (snapshot if mode == "success" else {})


@pytest.mark.parametrize("method", ["refresh", "inventory_scan"])
@pytest.mark.parametrize("timing", ["before_lock", "during_acquire"])
def test_reload_cannot_leave_the_replacement_busy(refresh, waiting, method, timing):
    _, plugin, _, _ = refresh
    field = "_index_lock" if method == "refresh" else "_inventory_lock"
    original, lock = plugin._studio, getattr(plugin, field)
    replacement = Mock(wraps=threading.Lock())

    def switch():
        plugin._studio = object()
        setattr(plugin, field, replacement)

    def acquire(*args, **kwargs):
        acquired = lock.acquire(*args, **kwargs)
        switch()
        return acquired

    if timing == "before_lock":
        switch()
        plugin._active = lambda: original
    else:
        setattr(plugin, field, Stub(acquire=acquire, release=lock.release))
    getattr(plugin, method)()
    replacement.acquire.assert_not_called()
    assert not waiting and not lock.locked() and not replacement.locked()
    assert not plugin._indexing and not plugin._inventory_progress
