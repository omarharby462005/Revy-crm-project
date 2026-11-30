import os

from sqlalchemy.engine import URL


def load_config():
    return {
        "ENABLE_DEV_SEED": os.environ.get("CRM_ENABLE_DEV_SEED") == "1",
        "CRM_AGENT_API_KEY": os.environ.get("CRM_AGENT_API_KEY", ""),
        "SECRET_KEY": os.environ["SECRET_KEY"],
        "SESSION_COOKIE_SECURE": os.environ.get("CRM_SESSION_COOKIE_SECURE") == "1",
        "SQLALCHEMY_DATABASE_URI": URL.create(
            "mysql+pymysql",
            username=os.environ["MYSQL_USER"],
            password=os.environ["MYSQL_PASSWORD"],
            host=os.environ["DB_HOST"],
            port=int(os.environ.get("DB_PORT", "3306")),
            database=os.environ["MYSQL_DATABASE"],
            query={"charset": "utf8mb4"},
        ),
        "SQLALCHEMY_ENGINE_OPTIONS": {
            "hide_parameters": True,
            "pool_pre_ping": True,
            "connect_args": {
                "connect_timeout": 2,
                "read_timeout": 3,
                "init_command": "SET SESSION innodb_lock_wait_timeout = 2",
            },
        },
    }
