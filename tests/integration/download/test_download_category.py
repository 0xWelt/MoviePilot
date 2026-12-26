"""
下载链到 qBittorrent SDK 的分类与自动管理参数回归。
"""

from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import app.chain.download.submission as submission
from app.application.directory import DirectoryHelper, specified_download_save_path
from app.application.download import protection
from app.chain.download import DownloadChain
from app.domain.context import Context, MediaInfo, MusicInfo, TorrentInfo
from app.domain.metainfo import MetaInfo
from app.modules.qbittorrent import QbittorrentModule
from app.modules.qbittorrent.qbittorrent import Qbittorrent
from app.schemas.system import TransferDirectoryConf
from app.schemas.types import MediaType


@pytest.fixture
def qb_download():
    """
    执行真实下载链、模块和客户端逻辑，仅替换 SDK 与提交后的结算。
    """
    torrent_hash = "a" * 40
    server = Qbittorrent.__new__(Qbittorrent)
    server.qbc = Mock()
    server.qbc.torrents_add.return_value = {"added_torrent_ids": [torrent_hash]}
    server._sequentail = False
    server._first_last_piece = False
    server._force_resume = False
    server.delete_torrents_tag = Mock(return_value=True)
    server.get_content_layout = Mock(return_value="Original")
    module = QbittorrentModule.__new__(QbittorrentModule)
    module.get_instance = Mock(return_value=server)
    module.normalize_path = Mock(side_effect=lambda path, _name: path.as_posix())
    chain = DownloadChain.__new__(DownloadChain)
    chain.run_module = lambda method, **kwargs: getattr(module, method)(**kwargs)
    chain._settle_accepted_download = Mock()
    chain._record_rejected_download = Mock()
    # 没有下载历史：提交前读取确认记录时返回空结果，读失败会让提交按失败处理。
    chain.download_history_repository = Mock()
    chain.download_history_repository.get_by_hashes.return_value = {}
    return chain, server, torrent_hash


@pytest.mark.parametrize("auto_manage", [True, False])
@pytest.mark.parametrize(
    "media_type,media_source,music_type,category,expected_category",
    [
        (MediaType.MUSIC, "doubanmusic", "album", "", "音乐"),
        (MediaType.MUSIC, "musicbrainz", "recording", "", "音乐"),
        (MediaType.MUSIC, None, "album", "", "音乐"),
        (MediaType.MUSIC, None, "artist", "", "音乐"),
        (MediaType.MUSIC, "doubanmusic", "album", "音乐/古典", "音乐/古典"),
        (MediaType.MOVIE, "douban", None, "外语电影", "外语电影"),
        (MediaType.TV, "tmdb", None, "国产剧", "国产剧"),
        (MediaType.MOVIE, "tmdb", None, "", None),
        (MediaType.TV, "tmdb", None, "", None),
    ],
)
def test_download_category_reaches_qbittorrent_sdk(
    qb_download, auto_manage, media_type, media_source, music_type, category, expected_category,
):
    """
    音乐缺分类时兜底，已有分类优先，自动管理关闭时仍显式使用指定路径。
    """
    chain, server, torrent_hash = qb_download
    server._category = auto_manage
    if media_type == MediaType.MUSIC:
        media = MusicInfo(
            media_source=media_source,
            media_id="1001" if media_source else None,
            music_type=music_type,
            title="示例专辑",
            album_type="Album",
            metadata_category="Album",
            library_category=category,
        )
    else:
        media = MediaInfo(
            type=media_type, media_source=media_source, media_id="1001",
            title="示例影视", library_category=category,
        )
    original_media = media.to_dict()
    prepared = SimpleNamespace(
        torrent_content=f"magnet:?xt=urn:btih:{torrent_hash}",
        torrent=SimpleNamespace(site_cookie=""),
        download_dir=Path("/downloads/requested"),
        media=media,
        site_downloader=None,
    )

    result, _message = chain._submit_prepared_download(
        prepared=prepared, context=Context(media_info=media), episodes=None,
        channel=None, source="Manual", downloader="qb", userid=None, username=None,
        label=None, custom_words=None, governance=None,
    )

    assert result == torrent_hash
    server.qbc.torrents_add.assert_called_once()
    submitted = server.qbc.torrents_add.call_args.kwargs
    assert submitted["category"] == (expected_category if auto_manage else None)
    assert submitted["use_auto_torrent_management"] is bool(auto_manage and expected_category)
    assert submitted["save_path"] == "/downloads/requested"
    assert media.to_dict() == original_media
    chain._settle_accepted_download.assert_called_once()
    chain._record_rejected_download.assert_not_called()


@pytest.fixture
def routed_download(qb_download, monkeypatch):
    """
    走真实准备与提交路径，隔离站点、识别、下载器及持久化。
    """
    chain, server, torrent_hash = qb_download
    server._category = False
    chain.messagehelper = Mock()
    media = MediaInfo(type=MediaType.MOVIE, title="Demo")
    context = Context(
        meta_info=MetaInfo("Demo.2026"),
        media_info=media,
        torrent_info=TorrentInfo(site=7, title="Demo", enclosure="https://test.invalid/file/1"),
    )
    helper = Mock()
    helper.get_fileinfo_from_torrent_content.return_value = ("", [])
    monkeypatch.setattr(submission, "TorrentHelper", lambda: helper)
    monkeypatch.setattr(submission, "MediaChain", lambda: SimpleNamespace(supplement_tmdb_info=lambda *_: media))
    monkeypatch.setattr(chain, "_apply_resource_download_event", lambda *args: (
        specified_download_save_path(args[5]), None,
    ))
    monkeypatch.setattr(chain, "_resolve_media_download_dir", lambda save_path, **_: (
        "local", Path(save_path or "/downloads"), "",
    ))
    monkeypatch.setattr(chain, "_apply_resource_submit_event", lambda **_: None)
    route = protection.DownloadRoute(7, "target", "node", 1)
    router = Mock(return_value=route)
    guard = Mock(side_effect=lambda _: nullcontext())
    monkeypatch.setattr(protection, "_guard", None)
    monkeypatch.setattr(protection, "_router", None)
    protection.configure_download_guard(enabled=True, guard=guard, router=router)

    def execute(downloader=None, save_path=None):
        """
        省略实例模拟手动未选下载器，传入实例模拟订阅指定。
        """
        return chain._execute_download_single(
            context, torrent_content=f"magnet:?xt=urn:btih:{torrent_hash}", downloader=downloader,
            source="subscribe" if downloader else "Manual", save_path=save_path, return_detail=True,
        )

    return SimpleNamespace(
        execute=execute, context=context, client=server.qbc, router=router,
        guard=guard, route=route, digest=torrent_hash, chain=chain,
    )


@pytest.mark.parametrize("requested", [None, "target"])
def test_routing_reaches_bound_client_without_category(routed_download, requested):
    """
    手动未选或订阅已选正确实例时，分类缺省不改变目标。
    """
    result, _ = routed_download.execute(requested)
    assert result == routed_download.digest
    routed_download.router.assert_called_with(7, (("https", "test.invalid", 443),))
    effect = routed_download.guard.call_args.args[0]
    assert effect.client is routed_download.client
    assert effect.route == routed_download.route
    routed_download.client.torrents_add.assert_called_once()
    assert routed_download.client.torrents_add.call_args.kwargs["category"] is None


@pytest.mark.parametrize("case", ["request", "site", "origin", "missing", "offline", "revision", "connection"])
def test_routing_rejects_conflicts_before_submit(routed_download, case):
    """
    模板冲突、来源不明、失联、换绑和实际连接不符均不得向默认下载器投递。
    """
    torrent = routed_download.context.torrent_info
    if case == "site":
        torrent.site_downloader = "other"
    elif case == "origin":
        torrent.site = 9
    elif case == "missing":
        torrent.enclosure = None
    elif case == "offline":
        routed_download.router.side_effect = ConnectionError()
    elif case == "revision":
        routed_download.router.side_effect = [
            routed_download.route, protection.DownloadRoute(7, "target", "replacement", 2),
        ]
    elif case == "connection":
        routed_download.guard.side_effect = protection.DownloadConflict()
    result, reason = routed_download.execute("other" if case == "request" else None)
    assert result is None and reason
    routed_download.client.torrents_add.assert_not_called()


@pytest.mark.parametrize("media_type,expected", [(MediaType.MOVIE, "/films"), (MediaType.TV, "/shows")])
@pytest.mark.parametrize("requested", [None, "target"])
def test_routing_uses_bound_media_directory(routed_download, monkeypatch, media_type, expected, requested):
    """
    手动和订阅的空目录按真实路由和媒体类型选择，宿主优先目录不能覆盖已绑定的根。
    """
    routed_download.context.media_info.type = media_type
    roots = (("MOVIE", "/films"), ("TV", "/shows"))
    routed_download.router.return_value = replace(routed_download.route, media_roots=roots)
    directories = [TransferDirectoryConf(storage="local", download_path="/downloads")]
    directories.extend(TransferDirectoryConf(storage="local", download_path=path, media_type=MediaType[kind].value)
                       for kind, path in roots)
    monkeypatch.setattr(DirectoryHelper, "get_dirs", staticmethod(lambda: directories))

    result, _ = routed_download.execute(requested, " ")

    assert result == routed_download.digest
    assert routed_download.client.torrents_add.call_args.kwargs["save_path"] == expected
    assert routed_download.guard.call_args.args[0].paths == (expected,)


@pytest.mark.parametrize("event_path", [None, "/event"])
def test_routing_keeps_selected_path(routed_download, monkeypatch, event_path):
    """
    绑定没有可用默认值时，调用方或事件指定的有效目录仍交给原有准入检查。
    """
    routed_download.router.return_value = replace(routed_download.route, media_roots=())
    if event_path:
        monkeypatch.setattr(routed_download.chain, "_apply_resource_download_event", lambda *_: (event_path, None))

    result, _ = routed_download.execute(save_path=None if event_path else "/chosen")

    assert result == routed_download.digest
    assert routed_download.client.torrents_add.call_args.kwargs["save_path"] == (event_path or "/chosen")


@pytest.mark.parametrize("case", [
    "missing", "other", "duplicate", "unlisted", "ambiguous", "changed", "cleared", "remote", "escape", "relative", "revoked",
])
def test_routing_rejects_unproven_media_directory(routed_download, monkeypatch, case):
    """
    目录缺失、不适用、不唯一、事件清空原选项或提交前目录改变均不得回退或加种。
    """
    roots = (("MOVIE", "/films"),)
    directories = [TransferDirectoryConf(storage="local", download_path="/films", media_type=MediaType.MOVIE.value)]
    if case == "missing":
        roots = ()
    elif case == "other":
        directories[0].media_type = MediaType.TV.value
    elif case == "duplicate":
        roots *= 2
    elif case == "unlisted":
        directories.clear()
    elif case == "ambiguous":
        directories *= 2
    elif case == "remote":
        directories[0].storage = "remote"
    elif case == "relative":
        directories[0].download_path = "films"
        roots = (("MOVIE", "films"),)
    elif case == "escape":
        monkeypatch.setattr(submission, "build_media_download_path", lambda *_: Path("/films/../outside"))
    elif case == "revoked":
        monkeypatch.setattr(routed_download.chain, "_apply_resource_submit_event", lambda **_: directories.clear())
    elif case == "cleared":
        monkeypatch.setattr(routed_download.chain, "_apply_resource_download_event", lambda *_: (None, None))
    monkeypatch.setattr(DirectoryHelper, "get_dirs", staticmethod(lambda: directories))
    route = replace(routed_download.route, media_roots=roots)
    routed_download.router.return_value = route
    if case == "changed":
        routed_download.router.side_effect = [route, replace(route, media_roots=(("MOVIE", "/other"),))]

    result, reason = routed_download.execute(save_path="/chosen" if case == "cleared" else None)

    assert result is None and reason
    routed_download.client.torrents_add.assert_not_called()
