# BB84 QKD Multi-Agent Simulator

A local multi-agent simulator for BB84 quantum key distribution (QKD) and encrypted chat. Alice and Bob communicate over WebSockets while a separate quantum-channel service simulates transmission, channel noise, and an optional intercept-resend eavesdropper (Eve).

> **Educational prototype:** this project demonstrates a simplified protocol flow, not production-grade cryptography. Its WebSocket connections are unencrypted and unauthenticated, and its parity filtering and SHA-256-based key reduction are simplified. Do not use it to protect real communications.

## Architecture

| Component | Responsibility | Local endpoint |
| --- | --- | --- |
| Quantum Channel + Eve (`channel_service/server.py`) | Receives Alice's prepared bit/basis states, optionally simulates Eve measuring and resending in a random basis, applies bit-flip noise, and reports channel statistics. | `ws://127.0.0.1:8765` |
| Bob (`bob_service/agent.py`) | Measures received states, participates in key reconciliation, maintains a key pool and inbox, and decrypts messages from Alice. Bob also encrypts queued replies and messages for Alice. | `ws://127.0.0.1:8766` |
| Alice (`alice_service/agent.py`) | Prepares BB84 states, coordinates key negotiation, initiates encrypted chat, handles channel settings, and polls for Bob's queued messages. | Connects to both services |
| Shared wire models (`common/models.py`) | Defines `WireMessage`, the JSON envelope shared by the services: `msg_type`, `sender`, and a `payload` object. | — |

The channel starts with 1% bit-flip noise and Eve disabled. Alice applies those same settings when she connects. Both services bind to loopback, so the example is intended to run on one machine.

## Protocol and key handling

1. **BB84 preparation and measurement:** Alice generates random bits and `Z`/`X` bases (1,024 states by default). The channel forwards altered states to Bob, who independently chooses measurement bases.
2. **Sifting and QBER check:** Alice and Bob retain matching-basis positions. Alice reveals a random sample (25% by default) to estimate the quantum bit error rate (QBER). A round is discarded if QBER exceeds 11%, or if fewer than 16 sifted bits are available.
3. **Two-pass parity filtering:** the remaining bits are filtered in matching 2-bit parity pairs. Alice then deterministically shuffles the surviving bits using a shared seed and filters matching 4-bit parity blocks. This simulator discards mismatching pairs/blocks rather than correcting individual errors.
4. **Privacy amplification:** each complete 64-bit block is represented as a bit string, hashed with SHA-256, and reduced to its first 32 digest bits. Incomplete final blocks are ignored. Alice and Bob independently derive and append the resulting bits to their pools.
5. **Encrypted chat:** a message is UTF-8 encoded and XORed byte-by-byte with one consumed key bit per message bit. The ciphertext is sent as hex over the Bob WebSocket connection. Keys are removed from each pool as they are consumed.
6. **Top-ups and rotation:** Alice negotiates additional rounds when she needs more bits, including when Bob requests enough for a queued message or reply. Alice also schedules a key round after each successful message by default and attempts to replenish its pool below a 512-bit low-water mark.

The channel is a simulator, not a quantum network: states are ordinary data sent through a WebSocket. The simplified key derivation and XOR transport do not provide authentication, and the disclosed parity data and seed are part of this demonstration rather than a complete security proof.

## Setup

Requirements: Python 3.10+ and a terminal for each service. The dependency list is in [`requirements.txt`](requirements.txt).

From the project root, create and activate a virtual environment and install dependencies:

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

On macOS/Linux, activate with `source .venv/bin/activate` instead.

## Run the services

Open three terminals in the project root, activate the virtual environment in each, and start one service per terminal in this order:

```powershell
python -m channel_service.server
```

```powershell
python -m bob_service.agent
```

```powershell
python -m alice_service.agent
```

Alice connects to the channel and Bob, then opens an interactive prompt. Type a message at `Alice>` to encrypt and send it to Bob. Bob can type at `Bob>` to queue a message for Alice; Alice checks Bob's queue before and after each prompt, or immediately when you enter `:sync`.

Stop each service with `Ctrl+C` (or use `quit` in Alice's prompt).

## Interactive commands

Commands are entered at the Alice prompt unless noted:

| Command | Effect |
| --- | --- |
| `:eve <rate>` | Set Eve's intercept-resend rate, from `0.0` to `1.0` (for example, `:eve 0.8`). |
| `:noise <rate>` | Set channel bit-flip noise, from `0.0` to `1.0` (for example, `:noise 0.01`). |
| `:pool` | Show the local key-pool size and message counters. |
| `:inbox` | List decrypted messages received by the current agent. |
| `:sync` | Poll Bob's terminal queue now (Alice only). |
| `:help` | Show commands for the current agent. |
| `quit` | Exit Alice's chat client. `exit` and `:q` are also accepted by Alice. |

At `Bob>`, any ordinary text queues an encrypted message for Alice. Bob supports `:pool`, `:inbox`, and `:help`; queued messages are delivered when Alice next polls.

## References

1. C. H. Bennett and G. Brassard, "Quantum cryptography: Public key distribution and coin tossing," in *Proc. IEEE Int. Conf. Comput., Syst. Signal Process.*, Bangalore, India, Dec. 1984, pp. 175–179.
2. P. W. Shor and J. Preskill, "Simple proof of security of the BB84 quantum key distribution protocol," *Phys. Rev. Lett.*, vol. 85, no. 2, pp. 441–444, Jul. 2000, doi: 10.1103/PhysRevLett.85.441.
3. G. Brassard and L. Salvail, "Secret-key reconciliation by public discussion," in *Advances in Cryptology — EUROCRYPT '93* (Lecture Notes in Computer Science, vol. 765). Berlin, Germany: Springer, 1994, pp. 410–423, doi: 10.1007/3-540-48285-7_35.
4. C. H. Bennett, G. Brassard, C. Crépeau, and U. M. Maurer, "Generalized privacy amplification," *IEEE Trans. Inf. Theory*, vol. 41, no. 6, pp. 1915–1923, Nov. 1995, doi: 10.1109/18.476316.
