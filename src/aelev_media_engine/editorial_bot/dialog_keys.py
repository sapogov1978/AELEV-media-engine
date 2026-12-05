import base64
import hmac
import re
from dataclasses import dataclass
from uuid import UUID

from pydantic import JsonValue

_CALLBACK = re.compile(r"([a-z]{1,12})\.([A-Za-z0-9_-]{22})\.([0-9]{1,6})\.[A-Za-z0-9_-]{16}")
_EMPTY = UUID(int=0)


def _encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


@dataclass(frozen=True, slots=True)
class DialogAction:
    operation: str
    target: UUID | None
    position: int = 0

    @classmethod
    def parse(cls, data: str) -> "DialogAction":
        match = _CALLBACK.fullmatch(data)
        if match is None:
            raise ValueError("Некорректная кнопка")
        operation, encoded, position = match.groups()
        target = UUID(bytes=base64.urlsafe_b64decode(f"{encoded}=="))
        return cls(operation, target if target != _EMPTY else None, int(position))

    def sign(self, secret: bytes, editor: UUID, version: str = "navigation") -> str:
        target = _encode((self.target or _EMPTY).bytes)
        reference = f"{self.operation}.{target}.{self.position}"
        proof = hmac.digest(secret, f"{editor}:{reference}:{version}".encode(), "sha256")[:12]
        return f"{reference}.{_encode(proof)}"

    def verifies(self, data: str, secret: bytes, editor: UUID, version: str = "navigation") -> bool:
        return hmac.compare_digest(data, self.sign(secret, editor, version))


def dialog_button(
    secret: bytes,
    editor: UUID,
    label: str,
    operation: str,
    target: UUID | None = None,
    position: int = 0,
    *,
    version: str = "navigation",
) -> dict[str, JsonValue]:
    action = DialogAction(operation, target, position)
    return {"text": label, "callback_data": action.sign(secret, editor, version)}
