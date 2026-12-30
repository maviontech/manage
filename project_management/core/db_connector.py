# db_connector.py
from typing import Dict, Any

import pymysql
from django.conf import settings

def get_connection_from_config(config: Dict[str, Any]):
    """
    Connect using a config dict:
    {
      'db_engine': 'mysql',
      'db_name': 'tenant_acme',
      'db_host': '127.0.0.1',
      'db_port': 3306,
      'db_user': 'tenant_1',
      'db_password': '...'
    }
    """
    engine = config.get('db_engine', 'mysql')
    if engine != 'mysql':
        raise ValueError("Only MySQL is supported in this setup")

    conn = pymysql.connect(
        host=config.get('db_host', '127.0.0.1'),
        port=int(config.get('db_port', 3306)),
        user=config.get('db_user'),
        password=config.get('db_password'),
        database=config.get('db_name'),
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=True
    )
    return conn


def get_master_connection():
    """Connect to the MySQL database that holds the tenant registry."""
    return get_connection_from_config({
        "db_host": settings.MYSQL_ADMIN_HOST,
        "db_port": settings.MYSQL_ADMIN_PORT,
        "db_user": settings.MYSQL_ADMIN_USER,
        "db_password": settings.MYSQL_ADMIN_PWD,
        "db_name": settings.MASTER_DB_NAME,
    })


def get_tenant_connection(tenant):
    """Open a connection for a tenant record from the MySQL registry."""
    return get_connection_from_config({
        **tenant,
        "db_engine": "mysql",
        "db_host": tenant.get("db_host") or settings.MYSQL_ADMIN_HOST,
        "db_port": tenant.get("db_port") or settings.MYSQL_ADMIN_PORT,
    })
