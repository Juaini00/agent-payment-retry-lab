# agent-payment-retry-lab

**An idempotency key does not stop a double charge if the key belongs to the attempt instead of the intent.**

A small, reproducible lab: a mock payment API, retry policies for an AI-agent payment tool written as code, injected faults, and the ledger as the source of truth. 5,200 runs, no network, sample data only.

> Indonesian write-up: [LINK-DEVTO] · Video: [LINK-YOUTUBE]

## Result (double charges out of 200 runs)

| Retry policy | Ack lost (F1) | Late commit (F2) |
|---|---:|---:|
| A. Retry, no key | 193 | 159 |
| B. New UUID key per attempt | 197 | 163 |
| C. No key, check status then resend | 0 | 151 |
| **D. Key derived from the intent + three states** | **0** | **0** |

All four policies had 0 double charges and 0 unpaid on F0 (no fault) and F3 (fails before commit).

**SNAP BI–style mock:**
- API style: duplicates are rejected with `409` instead of replayed.
- Stripe habits (reuse `X-EXTERNAL-ID`, read `409` as failure): no double charges, but **197/200** reported FAILED after the money moved (F1), and **191/200** never paid (F3).
- Using the original `partnerReferenceNo` with Status Inquiry fixed both (0/200).

**Key expiry:** with a 1 s key TTL and an agent that resumes 1.5 s later, D double-charges **199/200**. A ledger lookup by reference before resending brings it to **0/200**. That lookup has the same late-commit hole as policy C, and that case is not tested.

Raw data: [`hasil/hasil.csv`](hasil/hasil.csv), [`hasil/terminal.txt`](hasil/terminal.txt), and a single traced run in [`hasil/trace.txt`](hasil/trace.txt).

## The policy that held

```python
def pay(port, it, start=0):  # D: kunci dari niat + tiga status
    key = f"pay:{it.id}"                      # identitas NIAT, bukan percobaan
    for step in range(start, MAX_STEPS):
        s, _, _ = call(port, "POST", "/v1/payments", it.body,
                       it.h(step, {"Idempotency-Key": key}))
        if s in (200, 201):
            return "CONFIRMED", step + 1
        if s is None or s >= 500 or s == 409:  # belum diketahui:
            time.sleep(POLL)                   # hanya boleh ulang dgn kunci SAMA
            continue
        return "FAILED_FINAL", step + 1        # 422 / 4xx lain: final
    return "UNKNOWN", MAX_STEPS
```

It depends on the server claiming the key (`in_progress`) before it commits, and answering `409 idempotency_in_flight` for the same key while the first request is still running (`fakepay.py`). Without that, D leaks on late commits the same way C does.

## Run it

Requires Docker. Runs in a fresh `python:3.12-slim` container with `--network none`. With Colima or Docker Desktop on macOS, keep the folder inside your home directory so it can be mounted.

```sh
./run.sh 200        # full matrix, ~5–6 minutes; writes hasil/
./run.sh 10         # quick check
```

Single traced run (policies B and D, fault F1):

```sh
docker run --rm --network none -v "$PWD":/x:ro python:3.12-slim \
  sh -c 'cd /x; python fakepay.py 8001 & sleep 1; python -B trace.py'
```

## Files

| File | What it is |
|---|---|
| `fakepay.py` | Mock payment API (SQLite in memory) with a Stripe/ACP-style endpoint (replay) and a simplified SNAP-style endpoint (reject + status inquiry). Fault injection via the test header `X-Test-Fault`. |
| `harness.py` | Retry policies A–D, SNAP variants, TTL test, and grading from the ledger. |
| `trace.py` | Prints one real run of policies B and D. |
| `run.sh` | Runs everything in an isolated container. |

## Method

- Client timeout 0.3 s, 8 runs in parallel, 200 runs per cell, 26 cells.
- Faults hit only the first attempt, with delays drawn from a fixed per-run seed:
  - **F1:** commit, then hold the response 0.4–0.7 s.
  - **F2:** commit after 0.15–0.9 s.
  - **F3:** abort before commit after 0.4–0.7 s.
- Grading counts ledger rows per intent after a 1.5 s settle. A *wrong report* means the tool said CONFIRMED with 0 rows, or FAILED with ≥1 row.

## Limits

- **Mock API, not a real PSP or bank.** The SNAP-style endpoint is simplified: service codes are not reproduced, and F3 deletes the record instead of marking it failed.
- **Retry policies are code, not LLM decisions.** This lab does not measure model behaviour. For that, see the preprints below.
- **Status inquiry is immediately consistent here.** Real providers may lag; Midtrans, for example, asks for a 10-minute buffer.
- **D treats every 4xx except 409 as final.** 408 and 429 should be retryable. The mock never returns them, or 5xx. APIs also differ on 5xx: Stripe v1 replays a stored `500`, while ACP forbids caching 5xx.
- **Environment noise.** About 1% of requests timed out with no fault, and some first attempts never reached the server, so 1–5% of injected faults did not happen. That is why the figures are 193 or 197 rather than 200. F2 percentages depend on the chosen delay range; read the pattern, not the exact number.
- **Intent durability is assumed** (`it.id`), not implemented.

## Sources

- [IETF draft-ietf-httpapi-idempotency-key-header-09](https://www.ietf.org/archive/id/draft-ietf-httpapi-idempotency-key-header-09.html) (Internet-Draft, not an RFC)
- [Stripe: Idempotent requests](https://docs.stripe.com/api/idempotent_requests)
- [Agentic Commerce Protocol, RFC agentic checkout §6](https://github.com/agentic-commerce-protocol/agentic-commerce-protocol)
- [ASPI SNAP: Transfer Kredit](https://apidevportal.aspi-indonesia.or.id/api-services/transfer-kredit)
- [MCP: Cancellation](https://modelcontextprotocol.io/specification/latest/basic/utilities/cancellation)
- [LangGraph: Fault tolerance](https://docs.langchain.com/oss/python/langgraph/fault-tolerance)
- [AWS Builders' Library: Making retries safe with idempotent APIs](https://aws.amazon.com/builders-library/making-retries-safe-with-idempotent-APIs/)
- Preprints (not peer reviewed): [arXiv:2609.29095](https://arxiv.org/abs/2609.29095), [arXiv:2610.15884](https://arxiv.org/abs/2610.15884)

## Authorship

Code and text were written with an AI coding agent, directed and reviewed by Juaini. Sample data only; no real accounts, banks or customers.

## License

MIT
