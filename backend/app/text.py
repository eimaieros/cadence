"""Text the database will take.

PostgreSQL can't store U+0000. A string that is stored goes through
:data:`StoredText`, so one with a NUL in it is a 422 and not a crash at the INSERT.
"""

from __future__ import annotations

from typing import Annotated

from pydantic import AfterValidator


def reject_nul(value: str) -> str:
    if "\x00" in value:
        raise ValueError("text cannot contain NUL characters")
    return value


StoredText = Annotated[str, AfterValidator(reject_nul)]
