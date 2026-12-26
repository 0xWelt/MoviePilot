"""
下载任务及其文件副作用的同步准入边界。
"""

from contextlib import AbstractContextManager, ExitStack, contextmanager
from dataclasses import dataclass, field
from typing import Callable, Iterator, Optional, Union


class DownloadConflict(RuntimeError):
    """
    无法在提交前证明任务或文件可以安全变更。
    """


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
    """

    action: str
    client: Optional[object] = field(default=None, repr=False)
    hashes: tuple[str, ...] = ()
    paths: tuple[str, ...] = ()
    category: Optional[str] = None
    downloader: Optional[str] = None
    storage: Optional[str] = None


DownloadGuard = Callable[[DownloadEffect], AbstractContextManager[None]]
_guard: Optional[DownloadGuard] = None


def _unavailable(_effect: DownloadEffect) -> AbstractContextManager[None]:
    """
    已要求保护但适配器未就绪时拒绝提交。
    """
    raise DownloadConflict("下载资源保护尚未就绪")


def configure_download_guard(*, enabled: bool, guard: Optional[DownloadGuard] = None) -> None:
    """
    在启动下载服务前由组合层一次性配置，停机完成后再解除。

    :param enabled: 启用共享资源保护；普通单端默认不安装
    :param guard: 先预占真实作用集，再锁内核实绑定与策略，覆盖实际提交直至取得回执。
        异常或结果不明时保留引用并对账，禁止自动重发或吞掉执行异常
    """
    global _guard
    _guard = (guard if guard is not None else _unavailable) if enabled else None


def protection_enabled() -> bool:
    """
    返回是否需要对实例歧义及旧入口执行保护。
    """
    return _guard is not None


@contextmanager
def protect_download(
    action: str,
    client: Optional[object] = None,
    hashes: Union[str, list[str], tuple[str, ...]] = (),
    *,
    paths: tuple[str, ...] = (),
    category: Optional[str] = None,
    downloader: Optional[str] = None,
    storage: Optional[str] = None,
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
    :raises DownloadConflict: 未获得准入或无法确认结果
    """
    guard = _guard
    if guard is None:
        yield
        return
    identities = (hashes,) if isinstance(hashes, str) else tuple(hashes)
    effect = DownloadEffect(action, client, identities, paths, category, downloader, storage)
    with ExitStack() as stack:
        try:
            stack.enter_context(guard(effect))
        except Exception:
            # 准入异常不能进入下载器普通失败后的查重、追加或回退分支。
            raise DownloadConflict("下载资源未获准入") from None
        yield
