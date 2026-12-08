"""Binary ordering shared by identity captures and MySQL repair hints."""

from typing import Any


def binary_collation(connection: Any) -> str:
    if connection.vendor == "mysql":
        return "utf8mb4_nopad_bin" if connection.mysql_is_mariadb else "utf8mb4_0900_bin"
    return {"postgresql": "C", "sqlite": "BINARY"}[connection.vendor]
