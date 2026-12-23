from typing import Generic, Optional, TypeVar
from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel

T = TypeVar("T")


class ApiModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class ApiResponse(ApiModel, Generic[T]):
    """所有接口的统一响应包，成功和业务失败都用它"""
    code: int = 0
    message: str = "ok"
    data: Optional[T] = None


class FailedItem(ApiModel):
    """批量操作里单条失败的明细"""
    name: str
    error: str
