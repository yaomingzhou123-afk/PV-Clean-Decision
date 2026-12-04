import uuid

from fastapi_users import schemas
from pydantic import field_validator


class UserRead(schemas.BaseUser[uuid.UUID]):
    pass


class UserCreate(schemas.BaseUserCreate):
    @field_validator("password")
    @classmethod
    def password_policy(cls, value: str) -> str:
        if len(value) < 8:
            raise ValueError("密码至少 8 位")
        if not any(ch.isalpha() for ch in value) or not any(ch.isdigit() for ch in value):
            raise ValueError("密码需同时包含字母和数字")
        return value


class UserUpdate(schemas.BaseUserUpdate):
    @field_validator("password")
    @classmethod
    def password_policy(cls, value: str | None) -> str | None:
        if value is None:
            return value
        if len(value) < 8:
            raise ValueError("密码至少 8 位")
        if not any(ch.isalpha() for ch in value) or not any(ch.isdigit() for ch in value):
            raise ValueError("密码需同时包含字母和数字")
        return value