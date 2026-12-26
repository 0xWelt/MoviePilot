"""
qBittorrent 未配置状态和强制作种开关兼容性。
"""

from unittest.mock import Mock

import pytest

import app.modules.qbittorrent.qbittorrent as client_module
from app.application.download import protection
from app.modules.qbittorrent.qbittorrent import Qbittorrent


@pytest.mark.parametrize("host", [None, ""])
@pytest.mark.parametrize("force_resume", [None, False, True])
def test_missing_host_keeps_state_and_reconnect_safe(monkeypatch, host, force_resume):
    """
    缺少地址时状态查询及重连不应崩溃或尝试网络连接。
    """
    factory = Mock()
    monkeypatch.setattr(client_module.qbittorrentapi, "Client", factory)
    client = Qbittorrent(host=host, force_resume=force_resume)
    assert client.qbc is None
    assert client.is_inactive() is False
    assert client.is_force_resume() is force_resume
    assert client.reconnect() is None
    assert client.qbc is None
    assert client.get_torrents() == ([], True)
    assert client.get_completed_torrents() is None
    assert client.get_downloading_torrents() is None
    factory.assert_not_called()


@pytest.mark.parametrize("force_resume", [None, False, True])
def test_configured_force_resume_preserves_raw_flag(monkeypatch, force_resume):
    """
    保留显式 None、False 和 True，不在类型收紧时隐式改变开关值。
    """
    sdk = Mock()
    monkeypatch.setattr(Qbittorrent, "_Qbittorrent__login_qbittorrent", lambda _self: sdk)
    client = Qbittorrent(host="https://qb.invalid", port=443, force_resume=force_resume)
    assert client.qbc is sdk
    assert client.is_inactive() is False
    assert client.is_force_resume() is force_resume


def test_tag_filter_ignores_spaces_after_commas():
    """
    TORRENT_TAG 配成 "MOVIEPILOT, TV" 时，整理轮询按去掉空白后的标签匹配，与已有任务受理确认标签的解析一致；
    否则受理时确认两个标签都在，轮询却在找带前导空格的 " TV"，追加的剧集下完也不会整理。
    """
    client = Qbittorrent.__new__(Qbittorrent)
    client.qbc = Mock()
    client.qbc.torrents_info.return_value = [
        {"hash": "both", "tags": "MOVIEPILOT, TV"}, {"hash": "one", "tags": "MOVIEPILOT"},
    ]

    torrents, error = client.get_torrents(tags="MOVIEPILOT, TV")

    assert error is False
    assert [torrent["hash"] for torrent in torrents] == ["both"]


def test_select_download_files_waits_for_unwanted_priority_before_wanted(monkeypatch):
    """
    qBittorrent 异步生效 filePrio 时，先确认 unwanted=0 已回读生效，再仅设置仍为 0 的目标文件并最终校验。
    """
    import app.modules.qbittorrent as qb_module
    from app.modules.qbittorrent import QbittorrentModule

    monkeypatch.setattr(qb_module, "get_runtime_setting", lambda key, default=None: [".mkv"])
    monkeypatch.setattr(qb_module.time, "sleep", lambda _s: None)
    server = Mock()
    server.is_force_resume.return_value = False
    server.set_files.return_value = True
    server.start_torrents.return_value = True
    server.get_files.side_effect = [
        [
            {"id": 0, "name": "Show.S01E01.mkv", "priority": 1},
            {"id": 1, "name": "Show.S01E02.mkv", "priority": 1},
            {"id": 2, "name": "Show.S01E03.mkv", "priority": 1},
        ],
        [
            {"id": 0, "name": "Show.S01E01.mkv", "priority": 1},
            {"id": 1, "name": "Show.S01E02.mkv", "priority": 1},
            {"id": 2, "name": "Show.S01E03.mkv", "priority": 1},
        ],
        [
            {"id": 0, "name": "Show.S01E01.mkv", "priority": 0},
            {"id": 1, "name": "Show.S01E02.mkv", "priority": 0},
            {"id": 2, "name": "Show.S01E03.mkv", "priority": 1},
        ],
    ]

    ok, _msg = QbittorrentModule._select_download_files(server, "abc", {3}, None)

    assert ok is True
    assert server.set_files.call_count == 1
    assert server.set_files.call_args.kwargs == {
        "torrent_hash": "abc", "file_ids": [0, 1], "priority": 0,
    }
    server.start_torrents.assert_called_once_with("abc")


def test_select_download_files_refuses_start_when_unwanted_priority_never_settles(monkeypatch):
    """
    若回读一直未能确认 unwanted=0，不得启动整包下载。
    """
    import app.modules.qbittorrent as qb_module
    from app.modules.qbittorrent import QbittorrentModule

    monkeypatch.setattr(qb_module, "get_runtime_setting", lambda key, default=None: [".mkv"])
    monkeypatch.setattr(qb_module.time, "sleep", lambda _s: None)
    server = Mock()
    server.set_files.return_value = True
    server.get_files.return_value = [
        {"id": 0, "name": "Show.S01E01.mkv", "priority": 1},
        {"id": 1, "name": "Show.S01E02.mkv", "priority": 1},
    ]

    ok, msg = QbittorrentModule._select_download_files(server, "abc", {2}, None)

    assert ok is False
    assert "未确认" in msg
    server.start_torrents.assert_not_called()


@pytest.mark.parametrize("action", ["start", "stop", "selection", "force_start", "recheck", "delete", "detach"])
def test_guard_claim_targets_exact_client_and_action(monkeypatch, action):
    """
    复用预占时每个实际动作都校验连接与动作，拒绝后不能再向下载器发请求。
    """
    client = Qbittorrent.__new__(Qbittorrent)
    client.qbc = Mock()
    client._force_resume = True
    claim = {"op_id": "test", "owner": "host", "revision": 1, "token": "opaque"}
    consumer = Mock(side_effect=[None, ValueError("opaque")])
    monkeypatch.setattr(protection, "_consumer", consumer)
    monkeypatch.setattr(protection, "_guard", Mock(side_effect=AssertionError()))
    methods = {
        "start": lambda: client.start_torrents("a" * 40, guard_claim=claim),
        "stop": lambda: client.stop_torrents("a" * 40, guard_claim=claim),
        "force_start": lambda: client.torrents_set_force_start("a" * 40, guard_claim=claim),
        "selection": lambda: client.set_files(torrent_hash="a" * 40, file_ids=[2], priority=1, guard_claim=claim),
        "recheck": lambda: client.recheck_torrents("a" * 40, guard_claim=claim),
        "delete": lambda: client.delete_torrents(True, "a" * 40, guard_claim=claim),
        "detach": lambda: client.delete_torrents(False, "a" * 40, guard_claim=claim),
    }
    assert methods[action]()
    effect = consumer.call_args.args[0]
    assert effect.action == action and effect.client is client.qbc and effect.hashes == ("a" * 40,)
    assert not methods[action]()
    assert len(client.qbc.method_calls) == 1
    assert "guard_claim" not in client.qbc.method_calls[0].kwargs


@pytest.mark.parametrize("as_generator", [True, False])
def test_guard_freezes_selectors_before_consume(monkeypatch, as_generator):
    """
    提交前只遍历一次输入，调用方后续修改的任务和文件都不能扩大授权范围。
    """
    client = Qbittorrent.__new__(Qbittorrent)
    client.qbc = Mock()
    tasks, indices = ["a" * 40], [1]
    claim = {"op_id": "test", "owner": "host", "revision": 1, "token": "opaque"}

    def consume(effect, _claim):
        """
        验证时修改原对象，复现调用期间列表增长。
        """
        assert effect.hashes == ("a" * 40,)
        if effect.action == "selection":
            assert effect.file_ids == (1,)
            indices.append(2)
        else:
            tasks.append("b" * 40)

    monkeypatch.setattr(protection, "_consumer", consume)
    monkeypatch.setattr(protection, "_guard", Mock())
    assert client.start_torrents(iter(tasks) if as_generator else tasks, guard_claim=claim)
    client.qbc.torrents_resume.assert_called_once_with(torrent_hashes=("a" * 40,))
    assert client.set_files(torrent_hash=tasks[0], file_ids=iter(indices) if as_generator else indices,
                            priority=1, guard_claim=claim)
    client.qbc.torrents_file_priority.assert_called_once_with(torrent_hash=tasks[0], file_ids=(1,), priority=1)


def test_guard_rejects_unbounded_selectors(monkeypatch):
    """
    拒绝全选、字符串分隔的任务及含重复或负索引的选集。
    """
    client = Qbittorrent.__new__(Qbittorrent)
    client.qbc = Mock()
    consume = Mock()
    monkeypatch.setattr(protection, "_consumer", consume)
    monkeypatch.setattr(protection, "_guard", Mock())
    claim = {"op_id": "test", "owner": "host", "revision": 1, "token": "opaque"}
    for value in ("all", "a" * 40 + "|" + "b" * 40, ["a" * 40, "A" * 40], iter([])):
        assert not client.start_torrents(value, guard_claim=claim)
    for value in ("1|2", [True], [1, 1], [-1], iter([])):
        assert not client.set_files(torrent_hash="a" * 40, file_ids=value, priority=1, guard_claim=claim)
    consume.assert_not_called()
    assert not client.qbc.method_calls
