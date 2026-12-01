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

CHANNEL_URI = "ws://127.0.0.1:8765"
BOB_URI = "ws://127.0.0.1:8766"


class AliceAgent:
    def __init__(
        self,
        name: str = "Agent-Alice",
        num_qubits: int = 1024,
        sample_fraction: float = 0.25,
        qber_threshold: float = 0.11,
        max_retries: int = 6,
        low_water_bits: int = 512,
        rotate_every_n_messages: int = 1,
    ):
        self.name = name
        self.num_qubits = num_qubits
        self.sample_fraction = sample_fraction
        self.qber_threshold = qber_threshold
        self.max_retries = max_retries
        self.low_water_bits = low_water_bits
        self.rotate_every_n_messages = rotate_every_n_messages
        self.bases = ["Z", "X"]
        self.key_pool: list[int] = []
        self.inbox: list[dict] = []
        self.messages_sent: int = 0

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
            raise ValueError(f"Insufficient key bits in Alice pool ({len(self.key_pool)} < {num_bits})")
        bits = self.key_pool[:num_bits]
        self.key_pool = self.key_pool[num_bits:]
        return bits

    async def set_channel_params(
        self, channel_ws, channel_noise: float | None = None, eve_intercept_rate: float | None = None
    ):
        payload = {}
        if channel_noise is not None:
            payload["channel_noise"] = channel_noise
        if eve_intercept_rate is not None:
            payload["eve_intercept_rate"] = eve_intercept_rate
        req = WireMessage(msg_type="set_config", sender=self.name, payload=payload)
        await channel_ws.send(req.to_json())
        resp = WireMessage.from_json(await channel_ws.recv())
        return resp.payload

    async def negotiate_key_round(self, channel_ws, bob_ws) -> bool:
        alice_bits = [random.randint(0, 1) for _ in range(self.num_qubits)]
        alice_bases = [random.choice(self.bases) for _ in range(self.num_qubits)]
        prepared_states = [[b, base] for b, base in zip(alice_bits, alice_bases)]

        tx_msg = WireMessage(
            msg_type="transmit_pulses",
            sender=self.name,
            payload={"states": prepared_states},
        )
        await channel_ws.send(tx_msg.to_json())
        tx_resp = WireMessage.from_json(await channel_ws.recv())
        transmitted_states = tx_resp.payload["states"]

        return await self._two_step_bb84(channel_ws, bob_ws, alice_bits, alice_bases, transmitted_states)

    async def _two_step_bb84(
        self,
        channel_ws,
        bob_ws,
        alice_bits: list[int],
        alice_bases: list[str],
        transmitted_states: list[list],
    ) -> bool:
        measure_req = WireMessage(
            msg_type="bb84_measure_only",
            sender=self.name,
            payload={"transmitted_states": transmitted_states},
        )
        await bob_ws.send(measure_req.to_json())
        measure_resp = WireMessage.from_json(await bob_ws.recv())
        bob_bases: list[str] = measure_resp.payload["bob_bases"]
        bob_bits: list[int] = measure_resp.payload["bob_bits"]

        matched_indices = [
            i for i in range(len(alice_bases)) if alice_bases[i] == bob_bases[i]
        ]
        if len(matched_indices) < 16:
            print(f"[{self.name}] [ABORT] Too few sifted bits ({len(matched_indices)}).")
            return False

        sample_size = max(1, int(len(matched_indices) * self.sample_fraction))
        sample_positions = sorted(random.sample(range(len(matched_indices)), sample_size))

        alice_sample_bits = [alice_bits[matched_indices[pos]] for pos in sample_positions]
        bob_sample_bits = [bob_bits[matched_indices[pos]] for pos in sample_positions]

        errors = sum(1 for a, b in zip(alice_sample_bits, bob_sample_bits) if a != b)
        qber = errors / sample_size

        remaining_indices = [
            matched_indices[pos]
            for pos in range(len(matched_indices))
            if pos not in set(sample_positions)
        ]
        alice_final_key = [alice_bits[idx] for idx in remaining_indices]

        commit_msg = WireMessage(
            msg_type="bb84_commit",
            sender=self.name,
            payload={
                "qber": round(qber, 4),
                "qber_threshold": self.qber_threshold,
                "remaining_indices": remaining_indices,
            },
        )
        await bob_ws.send(commit_msg.to_json())
        commit_resp = WireMessage.from_json(await bob_ws.recv())

        if qber > self.qber_threshold or not commit_resp.payload.get("accepted", False):
            print(
                f"[{self.name}] [ABORT] QBER={qber:.2%} exceeded threshold "
                f"({self.qber_threshold:.2%}). Discarding key!"
            )
            return False

        num_pairs = len(alice_final_key) // 2
        p1_parities = [
            alice_final_key[i * 2] ^ alice_final_key[i * 2 + 1]
            for i in range(num_pairs)
        ]
        p1_msg = WireMessage(
            msg_type="reconcile_parity_p1",
            sender=self.name,
            payload={"parities": p1_parities},
        )
        await bob_ws.send(p1_msg.to_json())
        p1_resp = WireMessage.from_json(await bob_ws.recv())
        kept_pair_indices: list[int] = p1_resp.payload.get("kept_pair_indices", [])

        pass1_bits: list[int] = []
        for pair_idx in kept_pair_indices:
            start = pair_idx * 2
            if start + 1 < len(alice_final_key):
                pass1_bits.extend([alice_final_key[start], alice_final_key[start + 1]])

        shuffle_seed = random.randint(1, 2**31 - 1)
        rng = random.Random(shuffle_seed)
        indices = list(range(len(pass1_bits)))
        rng.shuffle(indices)
        shuffled_bits = [pass1_bits[i] for i in indices]

        num_blocks = len(shuffled_bits) // 4
        p2_parities = [
            shuffled_bits[i * 4]
            ^ shuffled_bits[i * 4 + 1]
            ^ shuffled_bits[i * 4 + 2]
            ^ shuffled_bits[i * 4 + 3]
            for i in range(num_blocks)
        ]
        p2_msg = WireMessage(
            msg_type="reconcile_parity_p2",
            sender=self.name,
            payload={
                "shuffle_seed": shuffle_seed,
                "block_parities": p2_parities,
            },
        )
        await bob_ws.send(p2_msg.to_json())
        p2_resp = WireMessage.from_json(await bob_ws.recv())
        kept_block_indices: list[int] = p2_resp.payload.get("kept_block_indices", [])

        reconciled_bits: list[int] = []
        for blk_idx in kept_block_indices:
            start = blk_idx * 4
            if start + 3 < len(shuffled_bits):
                reconciled_bits.extend(shuffled_bits[start : start + 4])

        amplified_bits = self.privacy_amplify(reconciled_bits)
        self.key_pool.extend(amplified_bits)
        print(
            f"[{self.name}] [OK] QBER={qber:.2%} | P1={len(pass1_bits)}b -> P2={len(reconciled_bits)}b "
            f"-> +{len(amplified_bits)} amplified bits (Alice pool: {len(self.key_pool)} bits)"
        )
        return True

    async def ensure_key_bits(self, channel_ws, bob_ws, needed_bits: int) -> bool:
        attempts = 0
        while len(self.key_pool) < needed_bits and attempts < self.max_retries:
            attempts += 1
            print(
                f"[{self.name}] Negotiating key (attempt {attempts}/{self.max_retries}, "
                f"pool={len(self.key_pool)}/{needed_bits} bits)..."
            )
            await self.negotiate_key_round(channel_ws, bob_ws)
        return len(self.key_pool) >= needed_bits

    async def rotate_keys_if_needed(self, channel_ws, bob_ws, force_round: bool = False) -> None:
        if force_round:
            print(f"[{self.name}] [ROTATE] Scheduled key rotation triggered (pool={len(self.key_pool)} bits)...")
            await self.negotiate_key_round(channel_ws, bob_ws)

        attempts = 0
        while len(self.key_pool) < self.low_water_bits and attempts < self.max_retries:
            attempts += 1
            print(
                f"[{self.name}] [ROTATE] Pool below low-water mark ({len(self.key_pool)}/{self.low_water_bits} bits) "
                f"-> refresh attempt {attempts}/{self.max_retries}..."
            )
            await self.negotiate_key_round(channel_ws, bob_ws)

    async def check_bob_outbound(self, channel_ws, bob_ws) -> int:
        delivered = 0
        while True:
            req = WireMessage(
                msg_type="poll_outbound",
                sender=self.name,
                payload={},
            )
            await bob_ws.send(req.to_json())

            while True:
                raw = await bob_ws.recv()
                msg = WireMessage.from_json(raw)
                if msg.msg_type == "need_key_bits":
                    bob_needed = int(msg.payload.get("needed_bits", 0))
                    print(
                        f"[{self.name}] Bob requested key top-up ({bob_needed} bits) for custom message..."
                    )
                    await self.ensure_key_bits(channel_ws, bob_ws, bob_needed)
                    done_msg = WireMessage(
                        msg_type="key_topup_done",
                        sender=self.name,
                        payload={"alice_pool_bits": len(self.key_pool)},
                    )
                    await bob_ws.send(done_msg.to_json())
                elif msg.msg_type == "queued_outbound_msg":
                    if not msg.payload.get("has_message", False):
                        return delivered
                    cipher_hex = msg.payload["ciphertext_hex"]
                    num_bits = int(msg.payload["num_bits"])
                    await self.ensure_key_bits(channel_ws, bob_ws, num_bits)
                    rx_key = self.consume_key(num_bits)
                    plaintext = self.xor_bytes(bytes.fromhex(cipher_hex), rx_key).decode(
                        "utf-8", errors="replace"
                    )
                    self.inbox.append({"from": msg.sender, "text": plaintext})
                    delivered += 1
                    print(
                        f"[{self.name}] Decrypted custom message from {msg.sender}: \"{plaintext}\" "
                        f"(Alice pool: {len(self.key_pool)} bits)"
                    )
                    break

    async def send_encrypted(self, channel_ws, bob_ws, plaintext: str) -> bool:
        raw_bytes = plaintext.encode("utf-8")
        needed_bits = len(raw_bytes) * 8

        ok = await self.ensure_key_bits(channel_ws, bob_ws, needed_bits)
        if not ok:
            print(f"[{self.name}] [HALT] Could not establish secure key for message.")
            return False

        tx_key = self.consume_key(needed_bits)
        ciphertext = self.xor_bytes(raw_bytes, tx_key)

        msg = WireMessage(
            msg_type="encrypted_message",
            sender=self.name,
            payload={
                "ciphertext_hex": ciphertext.hex(),
                "num_bits": needed_bits,
            },
        )
        await bob_ws.send(msg.to_json())

        while True:
            resp = WireMessage.from_json(await bob_ws.recv())
            if resp.msg_type == "need_key_bits":
                bob_needed = int(resp.payload.get("needed_bits", 0))
                print(
                    f"[{self.name}] Bob requested key top-up ({bob_needed} bits needed for reply)..."
                )
                await self.ensure_key_bits(channel_ws, bob_ws, bob_needed)
                done_msg = WireMessage(
                    msg_type="key_topup_done",
                    sender=self.name,
                    payload={"alice_pool_bits": len(self.key_pool)},
                )
                await bob_ws.send(done_msg.to_json())
            elif resp.msg_type == "message_ack":
                ack = resp
                break

        print(f"[{self.name}] Sent message -> Bob ack: {ack.payload}")

        decrypted_ok = ack.payload.get("status") == "decrypted"
        if decrypted_ok:
            reply_hex = ack.payload.get("reply_ciphertext_hex")
            reply_bits = int(ack.payload.get("reply_num_bits", 0))
            if reply_hex and reply_bits > 0:
                rx_key = self.consume_key(reply_bits)
                raw_reply = self.xor_bytes(bytes.fromhex(reply_hex), rx_key)
                reply_text = raw_reply.decode("utf-8", errors="replace")
                self.inbox.append({"from": ack.sender, "text": reply_text})
                print(f"[{self.name}] Decrypted reply from {ack.sender}: \"{reply_text}\"")

            self.messages_sent += 1
            should_rotate = (
                self.rotate_every_n_messages > 0
                and (self.messages_sent % self.rotate_every_n_messages == 0)
            )
            await self.rotate_keys_if_needed(channel_ws, bob_ws, force_round=should_rotate)

        return decrypted_ok


async def interactive_chat_loop(alice: AliceAgent, channel_ws, bob_ws) -> None:
    print("\n=== Interactive QKD Chat Started ===")
    print("Type any message in Alice> or Bob> whenever you want.")
    print("Alice checks Bob's queue before/after each prompt and on :sync.")
    print("Alice commands: :eve <0.0-1.0> | :noise <0.0-1.0> | :pool | :inbox | :sync | :help | quit\n")

    while True:
        await alice.check_bob_outbound(channel_ws, bob_ws)

        try:
            line = await asyncio.to_thread(input, "Alice> ")
        except (EOFError, KeyboardInterrupt):
            print("\n[Agent-Alice] Exiting chat...")
            break

        text = line.strip()
        if not text:
            await alice.check_bob_outbound(channel_ws, bob_ws)
            continue

        lower = text.lower()
        if lower in {"quit", "exit", ":q"}:
            print("[Agent-Alice] Ending session...")
            break

        if lower == ":help":
            print("  :eve <rate>    -> set Eve intercept rate (e.g., :eve 0.8 or :eve 0.0)")
            print("  :noise <rate>  -> set channel noise rate (e.g., :noise 0.01)")
            print("  :pool          -> show current Alice key_pool bits and messages_sent")
            print("  :inbox         -> show decrypted messages received from Bob")
            print("  :sync          -> poll Bob's terminal queue right now")
            print("  quit / exit    -> close Alice client")
            continue

        if lower == ":sync":
            count = await alice.check_bob_outbound(channel_ws, bob_ws)
            print(f"[{alice.name}] Sync complete ({count} new message(s) from Bob).")
            continue

        if lower == ":pool":
            print(
                f"[{alice.name}] Pool: {len(alice.key_pool)} bits | "
                f"Messages sent: {alice.messages_sent} | Low-water: {alice.low_water_bits}"
            )
            continue

        if lower == ":inbox":
            if not alice.inbox:
                print(f"[{alice.name}] Inbox is empty.")
            else:
                for idx, item in enumerate(alice.inbox, start=1):
                    print(f"  {idx}. [{item['from']}]: {item['text']}")
            continue

        if lower.startswith(":eve "):
            try:
                rate = float(text.split(maxsplit=1)[1])
                if not (0.0 <= rate <= 1.0):
                    raise ValueError("Rate out of range")
                cfg = await alice.set_channel_params(channel_ws, eve_intercept_rate=rate)
                print(f"[{alice.name}] Updated channel config: {cfg}")
            except ValueError:
                print("Usage: :eve <float between 0.0 and 1.0>")
            continue

        if lower.startswith(":noise "):
            try:
                noise = float(text.split(maxsplit=1)[1])
                if not (0.0 <= noise <= 1.0):
                    raise ValueError("Noise out of range")
                cfg = await alice.set_channel_params(channel_ws, channel_noise=noise)
                print(f"[{alice.name}] Updated channel config: {cfg}")
            except ValueError:
                print("Usage: :noise <float between 0.0 and 1.0>")
            continue

        await alice.send_encrypted(channel_ws, bob_ws, text)


async def main():
    print("[Agent-Alice] Starting up...")
    alice = AliceAgent(
        name="Agent-Alice",
        num_qubits=1024,
        sample_fraction=0.25,
        qber_threshold=0.11,
        max_retries=6,
        low_water_bits=512,
        rotate_every_n_messages=1,
    )

    print(f"[Agent-Alice] Connecting to {CHANNEL_URI} and {BOB_URI}...")
    async with websockets.connect(CHANNEL_URI) as channel_ws, websockets.connect(BOB_URI) as bob_ws:
        print("[Agent-Alice] Connected to both services.")
        await alice.set_channel_params(channel_ws, channel_noise=0.01, eve_intercept_rate=0.0)
        await interactive_chat_loop(alice, channel_ws, bob_ws)

    print("[Agent-Alice] Done.")


if __name__ == "__main__":
    asyncio.run(main())