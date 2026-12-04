import os

from fastapi import APIRouter

from auth.schemas import UserCreate, UserRead, UserUpdate
from auth.users import auth_backend, fastapi_users

router = APIRouter()

router.include_router(
    fastapi_users.get_auth_router(auth_backend),
    prefix="/auth/jwt",
    tags=["认证"],
)

if os.getenv("ALLOW_REGISTRATION", "1") != "0":
    router.include_router(
        fastapi_users.get_register_router(UserRead, UserCreate),
        prefix="/auth",
        tags=["认证"],
    )

router.include_router(
    fastapi_users.get_reset_password_router(),
    prefix="/auth",
    tags=["认证"],
)

router.include_router(
    fastapi_users.get_verify_router(UserRead),
    prefix="/auth",
    tags=["认证"],
)

router.include_router(
    fastapi_users.get_users_router(UserRead, UserUpdate),
    prefix="/users",
    tags=["用户"],
)