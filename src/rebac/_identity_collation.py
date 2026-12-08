"""Identity collation choices and server padding semantics."""

from collections.abc import Iterable
from typing import Any

from django.db import DatabaseError


def binary_collation(connection: Any) -> str:
    if connection.vendor == "mysql":
        return "utf8mb4_nopad_bin" if connection.mysql_is_mariadb else "utf8mb4_0900_bin"
    return {"postgresql": "C", "sqlite": "BINARY"}[connection.vendor]


def padding_by_collation(connection: Any, collations: Iterable[str]) -> dict[str, str]:
    """Ask MySQL and MariaDB alike whether each collation ignores trailing spaces."""
    names = sorted(set(collations))
    if not names:
        return {}
    padding = {}
    qn = connection.ops.quote_name
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT COLLATION_NAME, CHARACTER_SET_NAME FROM information_schema.COLLATIONS"
        )
        charsets = dict(cursor.fetchall())
        for name in names:
            charset = charsets.get(name)
            if not isinstance(charset, str):
                raise DatabaseError(f"Character set unavailable for collation {name!r}")
            # Quote both identifiers: `binary` is also a reserved SQL word.
            cursor.execute(
                f"SELECT CONVERT('a' USING {qn(charset)}) COLLATE {qn(name)} "
                f"= CONVERT('a ' USING {qn(charset)})"
            )
            row = cursor.fetchone()
            if row is None or row[0] not in (0, 1):
                raise DatabaseError(f"Padding comparison unavailable for collation {name!r}")
            padding[name] = "NO PAD" if row[0] == 0 else "PAD SPACE"
    return padding
