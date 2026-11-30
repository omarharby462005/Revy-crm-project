from sqlalchemy import select
from werkzeug.security import check_password_hash, generate_password_hash

from extensions import db
from models import User
from utils.email_utils import normalize_username


# Keep the password check comparable when the username is unknown.
_DUMMY_HASH = generate_password_hash("unused credential verification placeholder")


def authenticate(username: str, password: str) -> User | None:
    username = normalize_username(username)
    user = None
    if username and password and len(username) <= 255:
        user = db.session.scalar(select(User).where(User.email == username))
    if not check_password_hash(user.password_hash if user is not None else _DUMMY_HASH, password):
        return None
    if user is None or user.email != username or not user.is_active:
        return None
    return user
