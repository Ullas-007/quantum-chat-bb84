import asyncio
import json
import random
import sys
from pathlib import Path
import websockets

# Ensure project root (D:\qkd-agent-grid) is importable when running this script directly
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from common.models import WireMessage

HOST = "127.0.0.1"
PORT = 8765


class QuantumChannelNode:
    def __init__(self, channel_noise: float = 0.01, eve_intercept_rate: float = 0.0):
        self.channel_noise = channel_noise
        self.eve_intercept_rate = eve_intercept_rate
        self.bases = ["Z", "X"]
        self.total_pulses_seen = 0
        self.total_eve_intercepts = 0

    @staticmethod
    def measure_state(bit: int, prep_basis: str, measure_basis: str) -> int:
        if prep_basis == measure_basis:
            return bit
        return random.randint(0, 1)

    def process_pulses(self, states: list[list]) -> list[list]:
        """Each incoming state is [bit, basis]. Returns transmitted [bit, basis] states."""
        transmitted: list[list] = []
        intercepts_this_batch = 0

        for item in states:
            bit = int(item[0])
            basis = str(item[1])
            self.total_pulses_seen += 1

            # 1. Eve intercept-resend attack
            if self.eve_intercept_rate > 0 and random.random() < self.eve_intercept_rate:
                eve_basis = random.choice(self.bases)
                eve_bit = self.measure_state(bit, basis, eve_basis)
                bit = eve_bit
                basis = eve_basis
                intercepts_this_batch += 1
                self.total_eve_intercepts += 1

            # 2. Intrinsic channel bit-flip noise
            if self.channel_noise > 0 and random.random() < self.channel_noise:
                bit ^= 1

            transmitted.append([bit, basis])

        if intercepts_this_batch > 0:
            print(
                f"[EVE] Intercepted & resent {intercepts_this_batch}/{len(states)} pulses "
                f"(cumulative: {self.total_eve_intercepts}/{self.total_pulses_seen})"
            )

        return transmitted


async def handle_client(websocket, node: QuantumChannelNode):
    async for raw_msg in websocket:
        try:
            msg = WireMessage.from_json(raw_msg)
        except Exception as exc:
            err = WireMessage(
                msg_type="error",
                sender="channel_service",
                payload={"error": f"Invalid message format: {exc}"},
            )
            await websocket.send(err.to_json())
            continue

        if msg.msg_type == "transmit_pulses":
            states = msg.payload.get("states", [])
            out_states = node.process_pulses(states)
            reply = WireMessage(
                msg_type="pulses_transmitted",
                sender="channel_service",
                payload={
                    "states": out_states,
                    "channel_noise": node.channel_noise,
                    "eve_active": node.eve_intercept_rate > 0,
                },
            )
            await websocket.send(reply.to_json())

        elif msg.msg_type == "set_config":
            if "channel_noise" in msg.payload:
                node.channel_noise = max(0.0, min(1.0, float(msg.payload["channel_noise"])))
            if "eve_intercept_rate" in msg.payload:
                node.eve_intercept_rate = max(
                    0.0, min(1.0, float(msg.payload["eve_intercept_rate"]))
                )
            print(
                f"[CONFIG] Updated -> channel_noise={node.channel_noise:.2%}, "
                f"eve_intercept_rate={node.eve_intercept_rate:.2%}"
            )
            reply = WireMessage(
                msg_type="config_updated",
                sender="channel_service",
                payload={
                    "channel_noise": node.channel_noise,
                    "eve_intercept_rate": node.eve_intercept_rate,
                },
            )
            await websocket.send(reply.to_json())

        elif msg.msg_type == "get_stats":
            reply = WireMessage(
                msg_type="stats",
                sender="channel_service",
                payload={
                    "total_pulses_seen": node.total_pulses_seen,
                    "total_eve_intercepts": node.total_eve_intercepts,
                    "channel_noise": node.channel_noise,
                    "eve_intercept_rate": node.eve_intercept_rate,
                },
            )
            await websocket.send(reply.to_json())

        else:
            reply = WireMessage(
                msg_type="error",
                sender="channel_service",
                payload={"error": f"Unknown msg_type: {msg.msg_type}"},
            )
            await websocket.send(reply.to_json())


async def main():
    # Start with 1% channel noise and 0% Eve interception (can be toggled dynamically)
    node = QuantumChannelNode(channel_noise=0.01, eve_intercept_rate=0.0)
    print(f"[CHANNEL] Starting Quantum Channel + Eve service on ws://{HOST}:{PORT}")
    print(f"[CHANNEL] Initial noise={node.channel_noise:.1%}, eve_rate={node.eve_intercept_rate:.1%}")

    async with websockets.serve(lambda ws: handle_client(ws, node), HOST, PORT):
        await asyncio.Future()  # Run forever until stopped with Ctrl+C


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n[CHANNEL] Shutting down channel service.")