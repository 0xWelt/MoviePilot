"""
下载任务及其文件副作用的同步准入边界。
"""

from collections.abc import Iterable, MutableSequence
from contextlib import AbstractContextManager, ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Callable, Iterator, Optional


class DownloadConflict(RuntimeError):
    """
    无法在提交前证明任务或文件可以安全变更。
    """


@dataclass(frozen=True, slots=True)
class DownloadRoute:
    """
    根据真实来源核准的下载实例。查找名称不作为持久身份。

    :param site_id: 核准的目标站点标识
    :param downloader: 宿主唯一查找名称
    :param instance_key: 绑定的稳定实例标识
    :param revision: 核准时的绑定修订
    :param media_roots: 同一绑定核准的媒体类型名与本地根目录对。None 沿用宿主默认，空元组禁止默认选目录
    """

    site_id: int
    downloader: str
    instance_key: str
    revision: int
    media_roots: tuple[tuple[str, str], ...] | None = field(default=None, repr=False)


Origin = tuple[str, str, int]
DownloadRouter = Callable[[int, tuple[Origin, ...]], DownloadRoute]
_router: Optional[DownloadRouter] = None
_route: ContextVar[Optional[DownloadRoute]] = ContextVar("download_route", default=None)
_pause_query: ContextVar[Optional[set[str]]] = ContextVar("pause_query", default=None)


@contextmanager
def pause_query() -> Iterator[set[str]]:
    """
    仅在未指定实例的受保护暂停查询中收集成功查询的下载器，防止部分列表被当作唯一结果。

    :return: 本次成功应答的下载器名称集合
    """
    names: set[str] = set()
    token = _pause_query.set(names)
    try:
        yield names
    finally:
        _pause_query.reset(token)


def invalid_pause_response(torrents: object) -> bool:
    """
    暂停定位时，在包装器把空值归一成空列表之前识别异常响应。

    :param torrents: 下载器返回的任务集合
    :return: 本次暂停查询是否收到非列表响应
    """
    return _pause_query.get() is not None and not isinstance(torrents, MutableSequence)


def record_pause_query(name: Optional[str], failed: bool) -> None:
    """
    在完成目标哈希查询后记录该实例，空列表也代表成功查询。

    :param name: 本次查询使用的下载器名称
    :param failed: 是否查询失败
    """
    names = _pause_query.get()
    if names is not None and name and failed is False:
        names.add(name)


@dataclass(frozen=True, slots=True)
class DownloadEffect:
    """
    执行者即将提交的操作。文件位置由保护方结合当前卷映射和真实任务清单解析。

    :param action: 操作种类，删除任务与同时删除文件必须区分
    :param client: 本次调用实际使用的连接，仅用于比对已绑定实例，不得序列化或记录
    :param hashes: 本次涉及的全部任务哈希或新种子的已知别名
    :param paths: 操作涉及的位置，迁移及重命名按源、目标顺序提供
    :param category: 下载器分类，空字符串表示清除
    :param downloader: 已有记录中的实例名称，仅用于查找
    :param storage: 文件所在存储标识
    :param route: 本次提交核准的实例，保护方须在实际请求前复核连接与修订
    :param files: 新增种子中的相对路径及字节大小，未知时为空
    :param file_ids: 选集请求实际影响的文件序号，未知时为空
    :param paused: 新增任务是否明确要求暂停加入
    :param priority: 下载器选集请求中的目标优先级
    """

    action: str
    client: Optional[object] = field(default=None, repr=False)
    hashes: tuple[str, ...] = ()
    paths: tuple[str, ...] = ()
    category: Optional[str] = None
    downloader: Optional[str] = None
    storage: Optional[str] = None
    route: Optional[DownloadRoute] = None
    files: tuple[tuple[str, int], ...] = ()
    file_ids: tuple[int, ...] = ()
    paused: bool = False
    priority: Optional[int] = None


DownloadGuard = Callable[[DownloadEffect], AbstractContextManager[None]]
ClaimConsumer = Callable[[DownloadEffect, dict[str, object]], None]
_guard: Optional[DownloadGuard] = None
_consumer: Optional[ClaimConsumer] = None


def _unavailable(_effect: DownloadEffect) -> AbstractContextManager[None]:
    """
    已要求保护但适配器未就绪时拒绝提交。
    """
    raise DownloadConflict("下载资源保护尚未就绪")


def configure_download_guard(
    *, enabled: bool, guard: Optional[DownloadGuard] = None, router: Optional[DownloadRouter] = None,
    consume: Optional[ClaimConsumer] = None,
) -> None:
    """
    在启动下载服务前由组合层一次性配置，停机完成后再解除。

    :param enabled: 启用共享资源保护；普通单端默认不安装
    :param guard: 先预占真实作用集，再锁内核实绑定与策略，覆盖实际提交直至取得回执。
        异常或结果不明时保留引用并对账，禁止自动重发或吞掉执行异常
    :param router: 根据站点标识和脱敏来源核实当前绑定，失联或无法唯一定位时拒绝
    :param consume: 在调用方已持有的保护范围内原子校验并消费单次凭证，未通过必须抛出异常
    """
    global _guard, _router, _consumer
    _consumer = consume if enabled and guard is not None else None
    _router = router if enabled else None
    _guard = (guard if guard is not None else _unavailable) if enabled else None


def resolve_download_route(
    site_id: Optional[int], origins: tuple[Origin, ...], requested: Optional[str],
) -> Optional[DownloadRoute]:
    """
    校验实际资源对应的目标，禁止把订阅模板或手工指定的冲突实例当成回退依据。

    :param site_id: 资源事件处理后的目标站点
    :param origins: 资源下载链接及详情页的协议、主机与端口，不传递路径和查询参数
    :param requested: 调用方或站点已经指定的实例
    :return: 受管路由，普通单端返回空
    :raises DownloadConflict: 证据不足、实例故障或指定目标不一致
    """
    if not protection_enabled():
        return None
    router = _router
    if router is None or type(site_id) is not int or site_id <= 0 or not origins:
        raise DownloadConflict("无法核实下载来源，请从目标站点重新选择资源")
    try:
        route = router(site_id, origins)
        if (route.site_id != site_id or not route.downloader or not route.instance_key
                or type(route.revision) is not int or route.revision <= 0):
            raise ValueError
    except Exception:
        raise DownloadConflict("无法核实站点绑定，请检查目标下载器及站点配置") from None
    if requested and requested != route.downloader:
        raise DownloadConflict("所选下载器与站点绑定冲突，请清空指定下载器或选择站点绑定的实例")
    return route


@contextmanager
def scoped_download_route(route: Optional[DownloadRoute]) -> Iterator[None]:
    """
    仅向本次同步提交传递冻结路由，嵌套调用及异常返回时恢复外层上下文。
    """
    token = _route.set(route)
    try:
        yield
    finally:
        _route.reset(token)


def supports_guard_claim() -> bool:
    """
    仅在安装了实际消费器后允许调用方复用同一操作的预占。
    """
    return _consumer is not None


def _consume(effect: DownloadEffect, claim: dict[str, object]) -> None:
    """
    严格限制内存凭证结构，失败只返回固定原因，不传递适配器异常正文。
    """
    consume = _consumer
    if (consume is None or type(claim) is not dict or set(claim) != {"op_id", "owner", "revision", "token"}
            or type(claim["revision"]) is not int or claim["revision"] <= 0
            or not all(isinstance(claim[key], str) and claim[key] for key in ("op_id", "owner", "token"))):
        raise DownloadConflict("无法复用下载操作预占")
    try:
        if consume(effect, claim.copy()) is not None:
            raise DownloadConflict("下载操作未获确认")
    except Exception:
        raise DownloadConflict("下载操作未获准入") from None


def protection_enabled() -> bool:
    """
    返回是否需要对实例歧义及旧入口执行保护。
    """
    return _guard is not None


@contextmanager
def protect_download(
    action: str,
    client: Optional[object] = None,
    hashes: Iterable[str] = (),
    *,
    paths: tuple[str, ...] = (),
    category: Optional[str] = None,
    downloader: Optional[str] = None,
    storage: Optional[str] = None,
    files: tuple[tuple[str, int], ...] = (),
    file_ids: tuple[int, ...] = (),
    guard_claim: Optional[dict[str, object]] = None,
    paused: bool = False,
    priority: Optional[int] = None,
) -> Iterator[None]:
    """
    在执行线程中包住实际副作用，不能提前在异步入队处解除。

    :param action: 交给保护方解释的操作种类
    :param client: 已捕获的实际连接，锁内不得重新查找默认实例
    :param hashes: 目标任务或种子别名
    :param paths: 实际操作路径，包括尚未存在的目标
    :param category: 可能引起自动迁移的分类
    :param downloader: 记录关联的实例查找名
    :param storage: 源路径的存储
    :param files: 新增任务的文件清单与预期大小
    :param file_ids: 选集修改中的文件序号
    :param guard_claim: 仅供预占消费器同步核实的单次凭证，不写入操作快照
    :param paused: 新增时是否暂停
    :param priority: 选集修改优先级
    :raises DownloadConflict: 未获得准入或无法确认结果
    """
    guard = _guard
    if guard is None and guard_claim is None:
        yield
        return
    identities = (hashes,) if isinstance(hashes, str) else tuple(hashes)
    route = _route.get() if action in {"add", "selection", "start", "force_start"} else None
    effect = DownloadEffect(
        action=action, client=client, hashes=identities, paths=paths, category=category, downloader=downloader,
        storage=storage, route=route, files=files, file_ids=file_ids, paused=paused, priority=priority,
    )
    if guard_claim is not None:
        _consume(effect, guard_claim)
        yield
        return
    if guard is None or (action == "add" and route is None):
        raise DownloadConflict("未核实站点路由，无法提交下载任务")
    with ExitStack() as stack:
        try:
            stack.enter_context(guard(effect))
        except Exception:
            # 准入异常不能进入下载器普通失败后的查重、追加或回退分支。
            raise DownloadConflict("下载资源未获准入") from None
        yield
