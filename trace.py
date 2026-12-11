"""Jejak asli satu run (untuk adegan pembuka): varian B dan D, gangguan F1, data contoh."""
import json, sys, time
import harness as h

_call = h.call
T0 = time.time()


def traced(port, method, path, body=None, headers=None):
    hd = headers or {}
    key = hd.get("Idempotency-Key", "-")
    t = time.time() - T0
    s, rh, b = _call(port, method, path, body, headers)
    if path.startswith("/_test"):
        return s, rh, b
    res = "TIMEOUT" if s is None else str(s)
    print(f"[{t:5.2f}s] {method} {path}  Idempotency-Key={key}  -> {res}", flush=True)
    return s, rh, b


h.call = traced
for name, fn in (("B", h.v_B), ("D", h.v_D)):
    iid = f"INV-0412-{name}"
    print(f"\n== varian {name}: bayar {iid} Rp150.000 (data contoh), gangguan F1 ==")
    status, n = fn(h.STRIPE, h.Intent(iid, "F1", 0.5))
    time.sleep(1.0)
    _, _, b = _call(h.STRIPE, "GET", f"/_test/ledger?intent={iid}")
    print(f"tool melapor: {status} | baris di buku besar: {b['count']}")
