from dataclasses import dataclass, field
from typing import Any
import json


@dataclass
class WireMessage:
    msg_type: str
    sender: str
    payload: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> str:
        return json.dumps({
            "msg_type": self.msg_type,
            "sender": self.sender,
            "payload": self.payload,
        })

    @classmethod
    def from_json(cls, raw: str) -> "WireMessage":
        data = json.loads(raw)
        return cls(
            msg_type=data["msg_type"],
            sender=data["sender"],
            payload=data.get("payload", {}),
        )