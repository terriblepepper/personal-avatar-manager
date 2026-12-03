"""Strict model-tool arguments with support for Gemini's integral numberValue."""
from types import UnionType
from typing import Union, get_args, get_origin

from pydantic import BaseModel, ConfigDict, field_validator


class ToolArguments(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)

    @field_validator('*', mode='before')
    @classmethod
    def integral_number(cls, value, info):
        if type(value) is float and value.is_integer():
            annotation = cls.model_fields[info.field_name].annotation
            if annotation is int or (get_origin(annotation) in (UnionType, Union)
                                     and set(get_args(annotation)) == {int, type(None)}):
                return int(value)
        return value
