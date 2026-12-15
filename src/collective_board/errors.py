"""Stable domain errors returned by all entry points."""

from dataclasses import dataclass


@dataclass(slots=True)
class CollectiveError(Exception):
    code: str
    message: str
    retryable: bool = False
    data: dict | None = None

    def as_dict(self) -> dict:
        result = {"code": self.code, "message": self.message, "retryable": self.retryable}
        if self.data is not None:
            result["data"] = self.data
        return result


def invalid(message: str) -> CollectiveError:
    return CollectiveError("INVALID_INPUT", message)
