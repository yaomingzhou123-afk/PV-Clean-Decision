import os
import uuid

from fastapi_users import FastAPIUsers
from fastapi_users.authentication import (
    AuthenticationBackend,
    Authenticator,
    BearerTransport,
    JWTStrategy,
)

from auth.manager import get_user_manager
from auth.models import User

bearer_transport = BearerTransport(tokenUrl="/auth/jwt/login")


def get_jwt_strategy() -> JWTStrategy:
    lifetime = int(os.getenv("AUTH_TOKEN_LIFETIME", "86400"))
    secret = os.getenv("AUTH_SECRET", "dev-only-secret-please-set-AUTH_SECRET-in-env")
    return JWTStrategy(secret=secret, lifetime_seconds=lifetime)


auth_backend = AuthenticationBackend(
    name="jwt",
    transport=bearer_transport,
    get_strategy=get_jwt_strategy,
)

fastapi_users = FastAPIUsers[User, uuid.UUID](get_user_manager, [auth_backend])
authenticator = Authenticator([auth_backend], get_user_manager)

current_active_user = authenticator.current_user(active=True)
current_optional_user = authenticator.current_user(active=True, optional=True)