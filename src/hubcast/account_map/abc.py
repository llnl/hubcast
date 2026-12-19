from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass(frozen=True)
class SourceUser:
    """A user on the source forge."""

    login: str
    id: int


class AccountMap(ABC):
    """
    An abstract interface defining an account map.
    Maps usernames from a source forge to a destination forge.
    """

    @abstractmethod
    async def __call__(self, source_user: SourceUser) -> str | None:
        """
        Return the corresponding destination forge user for a given source forge user
        if one exists.
        """
