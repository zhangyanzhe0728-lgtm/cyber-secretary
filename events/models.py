"""事件来源和事件的数据结构，不包含接入、存储或处理逻辑。"""

from dataclasses import dataclass
from typing import Generic, TypeVar

T = TypeVar('T')


@dataclass
class EventSource(Generic[T]):
    """一份具体的来源配置，T 表示该接入类型的配置结构。"""

    id: str                     # 来源唯一标识，例如 notes
    name: str                   # 展示名称，例如会议纪要
    kind: str                   # 接入类型，例如 manual、timer
    config: T                  # 该接入类型所需的配置


@dataclass
class Event(Generic[T]):
    """一次实际发生的事件。

    字段名与事件 JSON 保持一致，可用 dataclasses.asdict 转为字典。
    时间使用包含时区的 ISO 8601 字符串。
    T 表示具体事件的数据结构，内容应为可 JSON 序列化的数据。
    类型标注用于说明结构，本模块不执行运行时校验。
    """

    id: str                     # 事件唯一标识，同一事件重复采集时保持不变
    sourceId: str               # 引用 EventSource.id
    type: str                   # 事件类型，例如 dingtalk.message.received
    occurredAt: str             # 原事件发生时间
    receivedAt: str             # 本系统首次接收时间
    data: T                    # 该事件类型的具体业务内容
