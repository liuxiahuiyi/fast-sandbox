from sqlalchemy import Boolean, Column, Integer, MetaData, String, Table

metadata = MetaData()

access_tokens = Table(
    "access_tokens",
    metadata,
    Column("id", String(32), primary_key=True),
    Column("username", String(64), nullable=False, index=True),
    Column("name", String(128), nullable=False),
    Column("hash", String(64), nullable=False, unique=True),
    Column("scopes", String(256), nullable=False),
    Column("created_at", Integer, nullable=False),
    Column("expires_at", Integer, nullable=False),
    Column("revoked_at", Integer),
    Column("last_used_at", Integer),
)

ui_sessions = Table(
    "ui_sessions",
    metadata,
    Column("id_hash", String(64), primary_key=True),
    Column("username", String(64), nullable=False),
    Column("csrf_token", String(64), nullable=False),
    Column("expires_at", Integer, nullable=False, index=True),
)

mount_placeholders = Table(
    "mount_placeholders",
    metadata,
    Column("tenant", String(64), primary_key=True),
    Column("project", String(64), primary_key=True),
    Column("path", String(4096), primary_key=True),
    Column("kind", String(4), nullable=False),
    Column("created_at", Integer, nullable=False),
)

projects = Table(
    "projects",
    metadata,
    Column("name", String(64), primary_key=True),
    Column("auto_join", Boolean, nullable=False),
    Column("created_by", String(64), nullable=False, index=True),
    Column("created_at", Integer, nullable=False),
)

project_members = Table(
    "project_members",
    metadata,
    Column("project", String(64), primary_key=True),
    Column("username", String(64), primary_key=True, index=True),
    Column("role", String(8), nullable=False),
    Column("created_at", Integer, nullable=False),
)
