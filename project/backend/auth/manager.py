import os
import uuid

from fastapi import Depends, Request
from fastapi_users import BaseUserManager, UUIDIDMixin
from fastapi_users_db_sqlalchemy import SQLAlchemyUserDatabase
from sqlalchemy.ext.asyncio import AsyncSession

from auth.db import get_async_session
from auth.models import User


def auth_secret() -> str:
    return os.getenv("AUTH_SECRET", "dev-only-secret-please-set-AUTH_SECRET-in-env")


class UserManager(UUIDIDMixin, BaseUserManager[User, uuid.UUID]):
    reset_password_token_secret = auth_secret()
    verification_token_secret = auth_secret()

    async def on_after_register(self, user: User, request: Request | None = None) -> None:
        return None


async def get_user_db(session: AsyncSession = Depends(get_async_session)):
    yield SQLAlchemyUserDatabase(session, User)


async def get_user_manager(user_db: SQLAlchemyUserDatabase = Depends(get_user_db)):
    yield UserManager(user_db)