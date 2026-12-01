import asyncio
import hashlib
import random
import sys
from pathlib import Path
import websockets

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from common.models import WireMessage

BOB_HOST = "127.0.0.1"
BOB_PORT = 8766


class BobAgent:
    def __init__(self, name: str = "Agent-Bob", qber_threshold: float = 0.11):
        self.name = name
        self.qber_threshold = qber_threshold
        self.bases = ["Z", "X"]
        self.key_pool: list[int] = []
        self.inbox: list[dict] = []
        self.messages_received: int = 0
        self.messages_sent: int = 0
        self.outbound_queue: asyncio.Queue[str] = asyncio.Queue()
        self._last_bob_bits: list[int] = []
        self._last_kept_bits: list[int] = []
        self._pass1_bits: list[int] = []

    @staticmethod
    def measure_state(bit: int, prep_basis: str, measure_basis: str) -> int:
        if prep_basis == measure_basis:
            return bit
        return random.randint(0, 1)

    @staticmethod
    def xor_bytes(data: bytes, key_bits: list[int]) -> bytes:
        out = bytearray()
        for i, byte in enumerate(data):
            key_byte = 0
            for offset in range(8):
                key_byte = (key_byte << 1) | key_bits[i * 8 + offset]
            out.append(byte ^ key_byte)
        return bytes(out)

    @staticmethod
    def privacy_amplify(bits: list[int], chunk_size: int = 64, out_bits_per_chunk: int = 32) -> list[int]:
        amplified: list[int] = []
        num_chunks = len(bits) // chunk_size
        for c_idx in range(num_chunks):
            chunk = bits[c_idx * chunk_size : (c_idx + 1) * chunk_size]
            bit_str = "".join(str(b) for b in chunk)
            digest_bytes = hashlib.sha256(bit_str.encode("utf-8")).digest()
            digest_bits: list[int] = []
            for byte in digest_bytes:
                for shift in range(7, -1, -1):
                    digest_bits.append((byte >> shift) & 1)
            amplified.extend(digest_bits[:out_bits_per_chunk])
        return amplified

    def consume_key(self, num_bits: int) -> list[int]:
        if len(self.key_pool) < num_bits:
            raise ValueError(f"Insufficient key bits in Bob pool ({len(self.key_pool)} < {num_bits})")
        bits = self.key_pool[:num_bits]
        self.key_pool = self.key_pool[num_bits:]
        return bits

    def process_control_message(self, msg: WireMessage) -> WireMessage | None:
        if msg.msg_type == "bb84_measure_only":
            transmitted_states: list[list] = msg.payload["transmitted_states"]
            bob_bases = [random.choice(self.bases) for _ in range(len(transmitted_states))]
            bob_bits = [
                self.measure_state(int(state[0]), str(state[1]), b_basis)
                for state, b_basis in zip(transmitted_states, bob_bases)
            ]
            self._last_bob_bits = bob_bits
            return WireMessage(
                msg_type="bb84_measured",
                sender=self.name,
                payload={"bob_bases": bob_bases, "bob_bits": bob_bits},
            )

        elif msg.msg_type == "bb84_commit":
            qber = float(msg.payload["qber"])
            threshold = float(msg.payload["qber_threshold"])
            remaining_indices: list[int] = msg.payload["remaining_indices"]
            accepted = qber <= threshold
            if accepted:
                last_bits = getattr(self, "_last_bob_bits", [])
                added = [last_bits[i] for i in remaining_indices if i < len(last_bits)]
                self._last_kept_bits = added
                self._pass1_bits = []
                print(
                    f"\n[{self.name}] [OK] QBER={qber:.2%} | Staged {len(added)} bits for reconciliation"
                )
            else:
                self._last_kept_bits = []
                self._pass1_bits = []
                print(f"\n[{self.name}] [ABORT] QBER={qber:.2%} > {threshold:.2%}. Discarded.")
            return WireMessage(
                msg_type="bb84_commit_result",
                sender=self.name,
                payload={"accepted": accepted},
            )

        elif msg.msg_type == "reconcile_parity_p1":
            alice_parities: list[int] = msg.payload["parities"]
            bits = self._last_kept_bits
            kept_pair_indices: list[int] = []
            pass1_bits: list[int] = []

            for pair_idx, a_parity in enumerate(alice_parities):
                start = pair_idx * 2
                if start + 1 >= len(bits):
                    break
                b0, b1 = bits[start], bits[start + 1]
                if (b0 ^ b1) == a_parity:
                    kept_pair_indices.append(pair_idx)
                    pass1_bits.extend([b0, b1])

            self._last_kept_bits = []
            self._pass1_bits = pass1_bits
            print(
                f"[{self.name}] Pass 1 (2-bit): kept {len(kept_pair_indices)}/{len(alice_parities)} pairs "
                f"({len(pass1_bits)} bits)"
            )
            return WireMessage(
                msg_type="reconcile_p1_ack",
                sender=self.name,
                payload={"kept_pair_indices": kept_pair_indices},
            )

        elif msg.msg_type == "reconcile_parity_p2":
            shuffle_seed = int(msg.payload["shuffle_seed"])
            alice_block_parities: list[int] = msg.payload["block_parities"]

            rng = random.Random(shuffle_seed)
            indices = list(range(len(self._pass1_bits)))
            rng.shuffle(indices)
            shuffled_bits = [self._pass1_bits[i] for i in indices]
            self._pass1_bits = []

            kept_block_indices: list[int] = []
            reconciled_bits: list[int] = []

            for blk_idx, a_parity in enumerate(alice_block_parities):
                start = blk_idx * 4
                if start + 3 >= len(shuffled_bits):
                    break
                block = shuffled_bits[start : start + 4]
                b_parity = block[0] ^ block[1] ^ block[2] ^ block[3]
                if b_parity == a_parity:
                    kept_block_indices.append(blk_idx)
                    reconciled_bits.extend(block)

            amplified_bits = self.privacy_amplify(reconciled_bits)
            self.key_pool.extend(amplified_bits)
            print(
                f"[{self.name}] Pass 2 (4-bit): kept {len(kept_block_indices)}/{len(alice_block_parities)} blocks "
                f"({len(reconciled_bits)} bits) -> +{len(amplified_bits)} amplified bits "
                f"(Bob pool: {len(self.key_pool)} bits)"
            )
            return WireMessage(
                msg_type="reconcile_p2_ack",
                sender=self.name,
                payload={"kept_block_indices": kept_block_indices},
            )

        return None

    async def _request_topup_if_needed(self, websocket, needed_bits: int, context_label: str) -> bool:
        if len(self.key_pool) >= needed_bits:
            return True

        print(
            f"\n[{self.name}] Pool low for {context_label} ({len(self.key_pool)}/{needed_bits} bits). "
            "Requesting key top-up from Alice..."
        )
        req = WireMessage(
            msg_type="need_key_bits",
            sender=self.name,
            payload={"needed_bits": needed_bits, "current_bits": len(self.key_pool)},
        )
        await websocket.send(req.to_json())

        while True:
            raw_sub = await websocket.recv()
            sub_msg = WireMessage.from_json(raw_sub)
            if sub_msg.msg_type == "key_topup_done":
                break
            ctrl_reply = self.process_control_message(sub_msg)
            if ctrl_reply is not None:
                await websocket.send(ctrl_reply.to_json())

        return len(self.key_pool) >= needed_bits

    async def flush_queued_outbound(self, websocket) -> None:
        if self.outbound_queue.empty():
            reply = WireMessage(
                msg_type="queued_outbound_msg",
                sender=self.name,
                payload={"has_message": False},
            )
            await websocket.send(reply.to_json())
            return

        plaintext = await self.outbound_queue.get()
        raw_bytes = plaintext.encode("utf-8")
        needed_bits = len(raw_bytes) * 8

        ok = await self._request_topup_if_needed(websocket, needed_bits, "custom outbound message")
        if not ok:
            print(
                f"\n[{self.name}] Still insufficient key bits for custom message "
                f"({len(self.key_pool)}/{needed_bits} bits). Re-queuing."
            )
            await self.outbound_queue.put(plaintext)
            reply = WireMessage(
                msg_type="queued_outbound_msg",
                sender=self.name,
                payload={"has_message": False},
            )
            await websocket.send(reply.to_json())
            return

        tx_key = self.consume_key(needed_bits)
        ciphertext = self.xor_bytes(raw_bytes, tx_key)
        self.messages_sent += 1
        print(
            f"\n[{self.name}] Sending custom encrypted message #{self.messages_sent} to Alice: "
            f"\"{plaintext}\" ({needed_bits} bits | Bob pool: {len(self.key_pool)} bits)"
        )
        reply = WireMessage(
            msg_type="queued_outbound_msg",
            sender=self.name,
            payload={
                "has_message": True,
                "ciphertext_hex": ciphertext.hex(),
                "num_bits": needed_bits,
            },
        )
        await websocket.send(reply.to_json())

    async def build_encrypted_reply(self, websocket, incoming_text: str) -> tuple[str | None, int]:
        reply_text = f"Bob reply #{self.messages_received}: got '{incoming_text[:28]}'"
        reply_bytes = reply_text.encode("utf-8")
        needed_bits = len(reply_bytes) * 8

        ok = await self._request_topup_if_needed(websocket, needed_bits, "reply")
        if not ok:
            print(
                f"\n[{self.name}] Still insufficient key bits after top-up "
                f"({len(self.key_pool)}/{needed_bits} bits). Skipping reply."
            )
            return None, 0

        tx_key = self.consume_key(needed_bits)
        ciphertext = self.xor_bytes(reply_bytes, tx_key)
        print(
            f"\n[{self.name}] Encrypted reply to Alice: \"{reply_text}\" "
            f"({needed_bits} bits | Bob pool: {len(self.key_pool)} bits)"
        )
        return ciphertext.hex(), needed_bits


async def handle_alice(websocket, bob: BobAgent):
    async for raw_msg in websocket:
        msg = WireMessage.from_json(raw_msg)

        ctrl_reply = bob.process_control_message(msg)
        if ctrl_reply is not None:
            await websocket.send(ctrl_reply.to_json())
            continue

        if msg.msg_type == "poll_outbound":
            await bob.flush_queued_outbound(websocket)
            continue

        if msg.msg_type == "encrypted_message":
            cipher_hex = msg.payload["ciphertext_hex"]
            num_bits = int(msg.payload["num_bits"])
            try:
                rx_key = bob.consume_key(num_bits)
                raw_decrypted = bob.xor_bytes(bytes.fromhex(cipher_hex), rx_key)
                plaintext = raw_decrypted.decode("utf-8", errors="replace")
                bob.messages_received += 1
                bob.inbox.append({"from": msg.sender, "text": plaintext})
                print(
                    f"\n[{bob.name}] Decrypted from {msg.sender}: \"{plaintext}\" "
                    f"(Bob pool: {len(bob.key_pool)} bits)"
                )

                reply_hex, reply_bits = await bob.build_encrypted_reply(websocket, plaintext)
                reply = WireMessage(
                    msg_type="message_ack",
                    sender=bob.name,
                    payload={
                        "status": "decrypted",
                        "remaining_key_bits": len(bob.key_pool),
                        "reply_ciphertext_hex": reply_hex,
                        "reply_num_bits": reply_bits,
                    },
                )
            except Exception as exc:
                reply = WireMessage(
                    msg_type="message_ack",
                    sender=bob.name,
                    payload={"status": "error", "error": str(exc)},
                )
            await websocket.send(reply.to_json())


async def bob_chat_loop(bob: BobAgent) -> None:
    print("\n=== Bob Interactive Sender Ready ===")
    print("Type any message and press Enter to queue an encrypted message to Alice.")
    print("Commands: :pool | :inbox | :help\n")

    while True:
        try:
            line = await asyncio.to_thread(input, "Bob> ")
        except (EOFError, KeyboardInterrupt):
            print("\n[Agent-Bob] Chat input stopped.")
            break

        text = line.strip()
        if not text:
            continue

        lower = text.lower()
        if lower == ":help":
            print("  <any text> -> queue an encrypted message for Alice")
            print("  :pool      -> show Bob key_pool bits and message counters")
            print("  :inbox     -> show decrypted messages received from Alice")
            continue

        if lower == ":pool":
            print(
                f"[{bob.name}] Pool: {len(bob.key_pool)} bits | "
                f"Sent: {bob.messages_sent} | Received: {bob.messages_received} | "
                f"Queued: {bob.outbound_queue.qsize()}"
            )
            continue

        if lower == ":inbox":
            if not bob.inbox:
                print(f"[{bob.name}] Inbox is empty.")
            else:
                for idx, item in enumerate(bob.inbox, start=1):
                    print(f"  {idx}. [{item['from']}]: {item['text']}")
            continue

        await bob.outbound_queue.put(text)
        print(f"[{bob.name}] Queued message for Alice (pending: {bob.outbound_queue.qsize()}).")


async def main():
    bob = BobAgent(name="Agent-Bob", qber_threshold=0.11)
    print(f"[{bob.name}] Listening on ws://{BOB_HOST}:{BOB_PORT}")
    async with websockets.serve(lambda ws: handle_alice(ws, bob), BOB_HOST, BOB_PORT):
        await asyncio.gather(
            bob_chat_loop(bob),
            asyncio.Future(),
        )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n[Agent-Bob] Shutting down.")