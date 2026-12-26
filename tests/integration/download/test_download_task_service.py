"""
下载任务应用服务与 ChainBase 任务操作锁测试。
"""

from unittest.mock import Mock

import pytest

from app.application.download import protection
from app.application.download.tasks import DownloadTaskMutationService, DownloadTaskService
from app.application.history import DownloadHistorySnapshot
from app.chain.base import ChainBase
from app.runtime.locks import downloader_task_locks
from app.schemas.transfer import DownloaderTorrent
from app.schemas.types import MediaSource


def test_download_task_service_enriches_history_and_controls_task():
    """
    下载任务查询应附加历史媒体信息，控制方法只转发规范参数。
    """
    torrent = DownloaderTorrent(hash="hash")
    history = DownloadHistorySnapshot(
        id=1,
        path="/downloads/test",
        media_source=MediaSource.TMDB,
        media_id="123",
        type="电影",
        title="测试电影",
        seasons="1",
        episodes="2",
        poster="poster",
        image="backdrop",
        torrent_site="站点",
        userid="1",
        username="alice",
    )
    calls = []
    service = DownloadTaskService(
        list_torrents=lambda **kwargs: [torrent],
        get_history_by_hashes=lambda hashes: {hashes[0]: history},
        start_torrents=lambda **kwargs: calls.append(("start", kwargs)) or True,
        stop_torrents=lambda **kwargs: calls.append(("stop", kwargs)) or True,
        remove_torrents=lambda **kwargs: calls.append(("remove", kwargs)) or True,
    )

    assert service.downloading("qb") == [torrent]
    assert torrent.media is not None
    assert torrent.media.media_id == "123"
    assert torrent.username == "alice"
    assert service.set_downloading("hash", "start", "qb") is True
    assert service.set_downloading("hash", "stop", "qb") is True
    assert service.remove_downloading("hash", "qb") is True
    assert [call[0] for call in calls] == ["start", "stop", "remove"]


def test_download_task_service_rejects_unknown_operation():
    """
    未知操作保持旧的 False 返回语义。
    """
    service = DownloadTaskService(
        list_torrents=lambda **_kwargs: [],
        get_history_by_hashes=lambda _hashes: {},
        start_torrents=lambda **_kwargs: True,
        stop_torrents=lambda **_kwargs: True,
        remove_torrents=lambda **_kwargs: True,
    )

    assert service.set_downloading("hash", "pause") is False


@pytest.mark.parametrize("method,args", [
    ("stop_torrents", (["HASH"], "qb")),
    ("start_torrents", (["HASH"], "qb")),
    ("set_torrents_tag", ("HASH", ["标签"], "qb")),
    ("update_torrent", ("HASH", "qb")),
    ("remove_torrents", ("HASH", False, "qb")),
    ("transfer_completed", ("HASH", "qb")),
])
def test_chain_task_mutations_hold_task_lock(method, args):
    """
    ChainBase 上改动下载任务的入口都按 hash 持有任务锁，与订阅追加文件互斥。

    否则用户刚点了暂停，订阅会凭暂停前读到的"运行中"往任务里追加文件并记成已下载；
    Transmission 只能整体覆盖标签，交错写标签时后写的会覆盖先写的。
    """
    stripe = downloader_task_locks._locks[downloader_task_locks._stripe("HASH")]
    held = []
    chain = ChainBase.__new__(ChainBase)
    chain.run_module = Mock(side_effect=lambda *_args, **_kwargs: held.append(stripe._is_owned()) or True)

    getattr(chain, method)(*args)

    assert held == [True]
    assert not stripe._is_owned()


def test_downloading_preserves_downloader_tags():
    """
    下载任务展示保持下载器原始标签，不特殊处理内部前缀或空标签。
    """
    reference = "mp-task-" + "c" * 32
    torrents = [
        DownloaderTorrent(hash="with-tags", tags=f"MOVIEPILOT,{reference},PT,保种"),
        DownloaderTorrent(hash="only-reference", tags=reference),
        DownloaderTorrent(hash="plain-tags", tags="MOVIEPILOT,PT"),
        DownloaderTorrent(hash="no-tags"),
    ]
    service = DownloadTaskService(
        list_torrents=lambda **_kwargs: torrents,
        get_history_by_hashes=lambda _hashes: {},
        start_torrents=lambda **_kwargs: True,
        stop_torrents=lambda **_kwargs: True,
        remove_torrents=lambda **_kwargs: True,
    )

    result = service.downloading()

    assert result[0].tags == f"MOVIEPILOT,{reference},PT,保种"
    assert result[1].tags == reference
    assert result[2].tags == "MOVIEPILOT,PT"
    assert result[3].tags is None


@pytest.mark.parametrize("history_retained", [True, False])
def test_owned_tasks_use_internal_binding_and_exact_downloader(history_retained):
    """
    本人任务通过内部记录匹配下载器与 Hash，改名及删除旧标签不影响归属。
    """
    reference = "mp-task-" + "a" * 32
    torrents = [
        DownloaderTorrent(downloader="first", hash="shared", tags="moviepilot,PT"),
        DownloaderTorrent(downloader="second", hash="shared", tags=reference),
        DownloaderTorrent(downloader="first", hash="other", tags=reference),
        DownloaderTorrent(hash="shared", tags=reference),
        DownloaderTorrent(downloader="first", tags=reference),
    ]
    history = DownloadHistorySnapshot(
        id=1, path="/downloads/test", type="电影", title="自己的电影",
        downloader="first", download_hash="shared", username="旧账号名",
    )
    seen = []

    def lookup(owner, tasks):
        """
        记录按当前账号提交的查询范围。
        """
        seen.append((owner, tasks))
        return {("first", "shared"): history if history_retained else None} if owner == "account-before-rename" else {}

    service = DownloadTaskService(
        list_torrents=lambda **_kwargs: torrents,
        get_history_by_hashes=lambda _hashes: {},
        start_torrents=lambda **_kwargs: True,
        stop_torrents=lambda **_kwargs: True,
        remove_torrents=lambda **_kwargs: True,
        get_owned_tasks=lookup,
    )
    (result,) = service.downloading(owner_identity="account-before-rename")
    if history_retained:
        assert result.media and result.media.title == "自己的电影"
    else:
        assert result.media is None
    assert result.tags == "moviepilot,PT"
    assert torrents[0].tags == "moviepilot,PT"
    assert service.downloading(owner_identity="different-account") == []
    tasks = [("first", "other"), ("first", "shared"), ("second", "shared")]
    assert seen == [("account-before-rename", tasks), ("different-account", tasks)]


def test_protected_category_rejects_ambiguous_hash(monkeypatch):
    """
    两端同哈希时不能凭返回顺序移动任务。
    """
    monkeypatch.setattr(protection, "_guard", Mock())
    update = Mock()
    service = DownloadTaskMutationService(
        list_torrents=Mock(return_value=[DownloaderTorrent(downloader=name) for name in ("a", "b")]),
        set_tags=Mock(), set_downloading=Mock(), update_torrent=update,
    )
    with pytest.raises(ValueError, match="唯一"):
        service.update(hash_value="a" * 40, category="test")
    update.assert_not_called()


def test_protected_legacy_controls_require_one_owner(monkeypatch):
    """
    未传实例的启动和删除请求在唯一匹配时兼容，歧义或空结果不回落。
    """
    monkeypatch.setattr(protection, "_guard", Mock())
    clients = [DownloaderTorrent(downloader=name) for name in ("one", "two")]
    start, remove = Mock(return_value=True), Mock(return_value=True)
    service = DownloadTaskService(lambda **_: clients, Mock(), start, Mock(), remove)
    assert not service.set_downloading("id", "start")
    assert not service.remove_downloading("id")
    start.assert_not_called()
    remove.assert_not_called()
    clients.pop()
    assert service.remove_downloading("id")
    remove.assert_called_once_with(hashs=["id"], downloader="one")
    clients.clear()
    assert not service.remove_downloading("id")


@pytest.mark.parametrize("method", ["get", "patch"])
@pytest.mark.parametrize("case,expected", [
    ("both", None), ("failed", None), ("invalid", None), ("missing", None), ("empty", None),
    ("unique", "B"), ("explicit", "B"), ("unprotected", "A"),
])
def test_pause_resolves_only_complete_unique_queries(monkeypatch, method, case, expected):
    """
    覆盖原生暂停和高级更新的真实路由、任务服务、模块与包装器。替换权限、配置和 SDK 边界。
    """
    import inspect

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.endpoints import download as endpoint
    from app.application import service
    from app.chain.download.facade import DownloadChain
    from app.modules.qbittorrent import QbittorrentModule
    from app.modules.qbittorrent.qbittorrent import Qbittorrent
    from app.schemas.system import DownloaderConf

    digest = "a" * 40
    if case == "unprotected" and method == "patch":
        expected = "B"
    configs = [DownloaderConf(name=name, type="qbittorrent", enabled=True) for name in ("A", "B")]
    monkeypatch.setattr(service, "_config_loader", lambda *_: configs)
    monkeypatch.setattr(protection, "_guard", None if case == "unprotected" else Mock(side_effect=AssertionError))
    module = object.__new__(QbittorrentModule)
    servers = {}
    for name in ("A", "B"):
        server = object.__new__(Qbittorrent)
        server.qbc = Mock()
        present = case != "empty" and (name == "B" or case in {"both", "explicit"})
        server.qbc.torrents_info.return_value = [
            dict(hash=digest, name="demo.mkv", save_path="/data", content_path="/data/demo.mkv",
                 state="downloading", total_size=4, progress=0.5, upspeed=0)
        ] if present else []
        servers[name] = server
    if case in {"failed", "explicit"}:
        servers["A"].qbc.torrents_info.side_effect = TimeoutError()
    if case == "invalid":
        servers["A"].qbc.torrents_info.return_value = None
    module._instances = {"B": servers["B"]} if case == "missing" else servers
    monkeypatch.setattr(module, "get_default_config_name", lambda: "A")
    monkeypatch.setattr(module, "normalize_return_path", lambda path, _: str(path))
    chain = object.__new__(DownloadChain)
    chain.download_history_repository = Mock()
    chain.run_module = lambda operation, **kwargs: getattr(module, operation)(**kwargs)
    monkeypatch.setattr(endpoint, "DownloadChain", lambda: chain)
    app = FastAPI()
    app.include_router(endpoint.router, prefix="/download")
    for handler in (endpoint.stop, endpoint.update_task):
        app.dependency_overrides[inspect.signature(handler).parameters["_"].default.dependency] = lambda: None
    with TestClient(app) as client:
        if method == "get":
            response = client.get(f"/download/stop/{digest}", params={"name": "B"} if case == "explicit" else {})
        else:
            payload = {"action": "stop"}
            if case == "explicit":
                payload["downloader"] = "B"
            response = client.patch(f"/download/{digest}", json=payload)
    assert response.status_code == 200
    result = response.json()
    assert result["success"] is (expected is not None)
    if expected is None:
        assert "下载器" in result["message"]
    for name, server in servers.items():
        assert server.qbc.torrents_pause.call_count == int(name == expected)
        if case == "explicit" or (case == "unprotected" and method == "get"):
            server.qbc.torrents_info.assert_not_called()
