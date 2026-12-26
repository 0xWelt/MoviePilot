"""
通过真实 SDK 和 HTTP 表单验证新旧 qBittorrent 的跳过校验参数。
"""

from collections.abc import Iterator
from email import policy
from email.parser import BytesParser
from typing import Union
from unittest.mock import Mock
from urllib.parse import parse_qs, urlparse

import pytest
from qbittorrentapi import Client
from requests import PreparedRequest, Response
from requests.adapters import HTTPAdapter
from requests.exceptions import Timeout

from app.application.download import protection
from app.modules.qbittorrent.qbittorrent import Qbittorrent


def _form_fields(request: PreparedRequest) -> dict[str, str]:
    """
    读取实际准备发送的 URL 编码或 multipart 表单字段。
    """
    body = request.body
    assert isinstance(body, (str, bytes))
    content_type = str(request.headers["Content-Type"])
    if content_type.startswith("multipart/form-data"):
        assert isinstance(body, bytes)
        message = BytesParser(policy=policy.default).parsebytes(
            f"Content-Type: {content_type}\r\n\r\n".encode() + body
        )
        fields = {}
        for part in message.iter_parts():
            if part.get_filename() is not None:
                continue
            value = part.get_payload(decode=True)
            assert isinstance(value, bytes)
            fields[str(part.get_param("name", header="Content-Disposition"))] = value.decode()
        return fields
    text = body.decode() if isinstance(body, bytes) else body
    return {key: values[0] for key, values in parse_qs(text).items()}


@pytest.fixture(
    params=[("v4.6.7", "2.8.19"), ("v5.2.1", "2.14.1"), ("v5.3.0", "2.16.2")],
    ids=["qb46", "qb52", "qb53"],
)
def qb_client(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest,
) -> Iterator[tuple[Qbittorrent, list[PreparedRequest]]]:
    """
    保留真实 SDK 和请求序列化，只在 HTTP 发送边界回放下载器响应。
    """
    app_version, web_api_version = request.param
    added: list[PreparedRequest] = []

    def send(
        _adapter: HTTPAdapter, prepared: PreparedRequest, **_kwargs: object,
    ) -> Response:
        """
        回放版本和添加响应，拦截全部网络发送并记录添加请求。
        """
        path = urlparse(prepared.url).path
        response = Response()
        response.status_code = 200
        response.request = prepared
        response.encoding = "utf-8"
        if path == "/api/v2/app/version":
            response._content = app_version.encode()
        elif path == "/api/v2/app/webapiVersion":
            response._content = web_api_version.encode()
        else:
            assert path == "/api/v2/torrents/add"
            assert prepared.method == "POST"
            added.append(prepared)
            response._content = b"Ok."
        return response

    monkeypatch.setattr(HTTPAdapter, "send", send)
    sdk = Client(host="http://qb.example.test", FORCE_SCHEME_FROM_HOST=True)
    monkeypatch.setattr(Qbittorrent, "_Qbittorrent__login_qbittorrent", lambda _self: sdk)
    client = Qbittorrent(host="http://qb.example.test", category=True)
    try:
        yield client, added
    finally:
        sdk._trigger_session_initialization()


@pytest.mark.parametrize("content", ["magnet:?xt=urn:btih:" + "a" * 40, b"torrent-content"])
@pytest.mark.parametrize("skip_checking", [False, True])
def test_skip_checking_reaches_both_api_fields(
    qb_client: tuple[Qbittorrent, list[PreparedRequest]],
    content: Union[str, bytes], skip_checking: bool,
) -> None:
    """
    转种时暂停添加、路径和标签保持不变，新旧校验字段均收到显式开关值。
    """
    client, added = qb_client
    assert client.add_torrent(
        content=content, is_paused=True, download_dir="/downloads/seed",
        tag="转移做种", category="电影", is_skip_checking=skip_checking,
    ) == (True, [])

    assert len(added) == 1
    fields = _form_fields(added[0])
    expected = str(skip_checking).lower()
    assert fields["skip_checking"].lower() == expected
    assert fields["seedMode"].lower() == expected
    assert fields["paused"].lower() == "true"
    assert fields["stopped"].lower() == "true"
    assert fields["savepath"] == "/downloads/seed"
    assert fields["tags"] == "转移做种"
    assert fields["category"] == "电影"
    assert fields["autoTMM"].lower() == "true"


@pytest.mark.parametrize("kwargs", [{}, {"is_skip_checking": None}], ids=["omitted", "none"])
def test_regular_add_does_not_enable_seed_mode(
    qb_client: tuple[Qbittorrent, list[PreparedRequest]], kwargs: dict[str, None],
) -> None:
    """
    普通添加省略或传入空校验选项时，不启用任何跳过校验字段。
    """
    client, added = qb_client
    assert client.add_torrent(content=b"torrent-content", **kwargs) == (True, [])
    fields = _form_fields(added[0])
    assert "skip_checking" not in fields
    assert "seedMode" not in fields


def test_explicit_seed_mode_is_preserved(
    qb_client: tuple[Qbittorrent, list[PreparedRequest]],
) -> None:
    """
    原样透传调用方显式指定的新字段，保留既有扩展参数优先级。
    """
    client, added = qb_client
    assert client.add_torrent(
        content=b"torrent-content", is_skip_checking=False, seedMode=True,
    ) == (True, [])
    fields = _form_fields(added[0])
    assert fields["seedMode"].lower() == "true"


def test_guard_claim_is_consumed_once_outside_sdk_form(qb_client, monkeypatch):
    """
    持有同次提交凭证时不再重复预占，真实 SDK 表单与错误均不得包含内存凭证。
    """
    client, added = qb_client
    client._category = False
    claim = {"op_id": "example", "owner": "test", "revision": 2, "token": "memory-only"}
    content = b"d4:infod6:lengthi4e4:name5:a.mkv12:piece lengthi4e6:pieces20:abcdefghijklmnopqrstee"
    for key in ("_guard", "_consumer", "_router"):
        monkeypatch.setattr(protection, key, None)
    assert not client.supports_guard_claim()
    with pytest.raises(protection.DownloadConflict):
        client.add_torrent(content=content, guard_claim=claim)
    guard = Mock(side_effect=AssertionError("不能二次预占"))
    consumer = Mock(side_effect=[None, ValueError(claim["token"])])
    protection.configure_download_guard(enabled=True, guard=guard, consume=consumer)
    assert client.supports_guard_claim()
    assert client.add_torrent(content=content, guard_claim=claim, is_paused=True) == (True, [])
    effect, received = consumer.call_args.args
    assert effect.client is client.qbc and effect.paused and effect.files == (("a.mkv", 4),)
    assert received == claim and received is not claim
    with pytest.raises(protection.DownloadConflict) as failure:
        client.add_torrent(content=content, guard_claim=claim)
    assert claim["token"] not in str(failure.value)
    assert len(added) == 1
    assert "guard_claim" not in _form_fields(added[0])
    assert b"memory-only" not in added[0].body
    guard.assert_not_called()


def test_invalid_claim_and_layout_do_not_reach_sdk(qb_client, monkeypatch):
    """
    额外字段、错误修订和可覆盖保存路径的参数无法进入消费器。
    """
    client, added = qb_client
    client._category = False
    consumer = Mock()
    monkeypatch.setattr(protection, "_consumer", consumer)
    monkeypatch.setattr(protection, "_guard", Mock())
    claim = {"op_id": "test", "owner": "a", "revision": 1, "token": "opaque"}
    content = b"d4:infod6:lengthi4e4:name5:a.mkv12:piece lengthi4e6:pieces20:abcdefghijklmnopqrstee"
    for invalid in ({}, dict(claim, revision=True), dict(claim, extra="field")):
        with pytest.raises(protection.DownloadConflict):
            client.add_torrent(content=content, guard_claim=invalid)
    with pytest.raises(protection.DownloadConflict):
        client.add_torrent(content=content, guard_claim=claim, rename="other")
    consumer.assert_not_called()
    assert not added


@pytest.mark.parametrize("flags", [
    {}, {"is_skip_checking": False}, {"skip_checking": False}, {"seedMode": False},
    {"is_skip_checking": False, "skip_checking": False, "seedMode": False},
])
def test_claimed_add_normalizes_all_check_flags(qb_client, monkeypatch, flags):
    """
    同一次提交的默认值及显式关闭都必须在真实表单保留校验，且新旧停态相同。
    """
    client, added = qb_client
    client._category = False
    monkeypatch.setattr(protection, "_consumer", Mock(return_value=None))
    monkeypatch.setattr(protection, "_guard", Mock())
    claim = {"op_id": "test", "owner": "a", "revision": 1, "token": "opaque"}
    content = b"d4:infod6:lengthi4e4:name5:a.mkv12:piece lengthi4e6:pieces20:abcdefghijklmnopqrstee"
    client.add_torrent(content, download_dir="/data/demo", is_paused=True, guard_claim=claim, **flags)
    fields = _form_fields(added[0])
    assert fields["skip_checking"].lower() == fields["seedMode"].lower() == "false"
    assert fields["paused"].lower() == fields["stopped"].lower() == "true"
    assert fields["contentLayout"] == "Original" and fields["savepath"] == "/data/demo"


@pytest.mark.parametrize("options", [
    {"is_skip_checking": False, "seedMode": True}, {"skip_checking": True}, {"is_skip_checking": True},
    {"skip_checking": 0}, {"seedMode": "false"}, {"is_skip_checking": None},
    {"is_stopped": False}, {"stopped": False}, {"paused": False}, {"savepath": "/other"},
    {"download_path": "/other"}, {"contentLayout": "Subfolder"}, {"is_root_folder": True},
    {"autoTMM": True}, {"forced": True}, {"data": {"seedMode": True}},
])
def test_claimed_add_rejects_aliases_before_consumption(qb_client, monkeypatch, options):
    """
    矛盾字段和隐式覆盖路径在消费及请求前拒绝。
    """
    client, added = qb_client
    client._category = False
    consume = Mock()
    monkeypatch.setattr(protection, "_consumer", consume)
    monkeypatch.setattr(protection, "_guard", Mock())
    claim = {"op_id": "test", "owner": "a", "revision": 1, "token": "opaque"}
    with pytest.raises(protection.DownloadConflict):
        client.add_torrent(b"sample", is_paused=True, guard_claim=claim, **options)
    consume.assert_not_called()
    assert not added


@pytest.mark.parametrize("status", [200, 204, 403, 500, 307, 308, None])
def test_claimed_add_never_replays_transport(qb_client, monkeypatch, status):
    """
    在真实 SDK 请求出口按方法统计变更、认证与版本查询，超时及异常响应不重放。
    """

    client, _ = qb_client
    client._category = False
    actions = []
    consume = Mock(return_value=None)
    monkeypatch.setattr(protection, "_consumer", consume)
    monkeypatch.setattr(protection, "_guard", Mock())

    def send(_adapter, prepared, **_kwargs):
        """
        不访问网络，重定向也只能进入这个隔离出口。
        """
        path = urlparse(prepared.url).path
        actions.append(path)
        response = Response()
        response.request = prepared
        response.status_code = 200
        response._content = b"2.16.2"
        if path.endswith("/add"):
            if status is None:
                raise Timeout()
            response.status_code = status
            response._content = b"" if status == 204 else b"Ok."
            response.headers["Location"] = "/api/v2/torrents/add"
        return response

    monkeypatch.setattr(HTTPAdapter, "send", send)
    claim = {"op_id": "test", "owner": "host", "revision": 3, "token": "opaque"}
    content = b"d4:infod6:lengthi4e4:name5:a.mkv12:piece lengthi4e6:pieces20:abcdefghijklmnopqrstee"
    if status == 200:
        assert client.add_torrent(content, guard_claim=claim) == (True, [])
    else:
        with pytest.raises(protection.DownloadConflict):
            client.add_torrent(content, guard_claim=claim)
    assert actions.count("/api/v2/torrents/add") == 1
    assert "/api/v2/auth/login" not in actions
    consume.assert_called_once()
