# duet: the two-machine ensemble plate for lamellar

[lamellar](https://github.com/lamellar26/lamellar) is armor for small local models: plates you add one at a time, each making a small model more capable. **duet** pairs two local machines running **different open-weight models** (for example, Gemma 4 26B MoE on Machine A + Qwen 27B Dense on Machine B) to reach frontier-class accuracy completely offline, with zero cloud API cost.

```
lamellar pack install https://github.com/lamellar26/lamellar-pack-duet
```

## How Ensemble works

Unlike multi-round debate (where models often copy each other's mistakes and slow down), **duet ensemble** never asks a model to rewrite a winning answer:

1. **Parallel independent solve** — As soon as a task arrives, the host runs locally while the peer solves the same task in parallel over LAN via `lamellar.entry.server`.
2. **Exact-agreement early exit** — If both machines independently reach the same numeric answer, multiple-choice letter, or functionally equivalent code, the answer is delivered immediately with zero extra calls.
3. **Deterministic verification first** —
   - **Code tasks**: extracts both functions, executes embedded doctests + generated edge-case differential tests in an isolated subprocess, and picks the passing candidate verbatim.
   - **Constrained formatting tasks**: checks explicit constraints (word/sentence counts, keywords, JSON, casing, forbidden characters) deterministically and triggers a targeted fix only when needed.
   - **Custom domain packs**: other lamellar plates can register an `ensemble_verify` hook to score candidates deterministically before any LLM judge runs.
4. **Anonymized `think=True` pairwise judge** — Only on genuine disagreements, candidates are presented in deterministic pseudo-random order (`Candidate 1` vs `Candidate 2`, zero position bias) to a deep-thinking verifier, and the winning candidate is delivered **verbatim**.
5. **Graceful single-machine fallback** — If the peer is offline, busy, or times out, the host delivers its own answer cleanly without failing the task.

## Measured (120-question benchmark, seed=42)

Two consumer 16 GB VRAM machines (Machine A: `gemma26` MoE 96K as Host; Machine B: `qwen27` Dense 96K as Peer), compared against single-machine runs and a cloud frontier baseline:

| Benchmark (30 each) | Single Qwen 27B | Duet Ensemble (Qwen Host + Gemma Peer) | Duet Ensemble (Gemma Host + Qwen Peer) | Cloud Grok (USD 8.72) |
| :--- | :---: | :---: | :---: | :---: |
| **GSM8K** (math) | — | 30 / 30 (100%) | **30 / 30 (100%)** | — |
| **HumanEval** (code) | — | 30 / 30 (100%) | **30 / 30 (100%)** | — |
| **IFEval** (constraints) | — | 30 / 30 (100%) | 28 / 30 (93.3%) | — |
| **GPQA Diamond** (science) | — | 24 / 30 (80.0%) | **27 / 30 (90.0%)** | — |
| **Total** | — | 114 / 120 (95.0%) | **115 / 120 (95.8%)** | **115 / 120 (95.8%)** |
| **Wall time** | 112.3 min | 139.0 min | **111.6 min** | — |

Key finding: putting the fast MoE model (`gemma26`) as Host cuts total wall time by 20% (even faster than a single dense 27B model) while giving the `think=True` pairwise judge full headroom on hard GPQA disagreements (90% GPQA).

## Setup

### 1. Peer machine (Machine B)

Run a standard `lamellar` web entry bound to your LAN interface (no `duet` plate installed on the peer):

```bash
python3 -m lamellar.entry.server --config ~/.lamellar-peer/entry.json
```

Keep the peer API key in a `600`-permission file and restrict the peer port to Machine A's LAN/VPN IP via firewall.

### 2. Host machine (Machine A)

Copy `duet.example.json` to `<state_dir>/duet/duet.json` and place the peer API key in `<state_dir>/duet/peer_key` (`chmod 600`):

```json
{
  "peer_url": "http://192.168.1.20:8106",
  "key_file": "peer_key",
  "peer_model": "qwen3.8:27b",
  "timeout": 600,
  "mode": "ensemble"
}
```

Enable the plate in `worker.json`:

```json
{
  "packs": ["duet"],
  "duet": { "mode": "ensemble" }
}
```

Or toggle per run with an environment variable:

```bash
LAMELLAR_DUET=ensemble lamellar run "Solve..."
```

## Custom domain verifiers (`ensemble_verify` hook)

Any domain plate can plug deterministic verification straight into `duet` without modifying `duet` itself:

```python
def my_verifier(task, host_ans, peer_ans, cfg):
    # Return None if not applicable to this task.
    # Otherwise return {"pick": "host" | "peer", "how": "my_pack:rules"}
    # or {"pick": "judge", "host_text": ..., "peer_text": ..., "rubric": ..., "how": "my_pack:judge"}
    ...

def register(api):
    api.on("ensemble_verify", my_verifier)
```

## Tests

```bash
git clone https://github.com/lamellar26/lamellar
git clone https://github.com/lamellar26/lamellar-pack-duet duet
cd duet && LAMELLAR_CORE=../lamellar python3 -m unittest discover -s tests -v
```

Apache-2.0. See `LICENSE`.
