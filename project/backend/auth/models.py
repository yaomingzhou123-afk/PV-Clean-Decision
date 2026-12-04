from fastapi_users_db_sqlalchemy import SQLAlchemyBaseUserTableUUID

from auth.db import Base


class User(SQLAlchemyBaseUserTableUUID, Base):
    pass