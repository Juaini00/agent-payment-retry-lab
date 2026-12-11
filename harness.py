"""Harness: kebijakan retry tool `bayar` ditulis sebagai KODE (bukan keputusan LLM).
Setiap run = satu niat bayar (data contoh). Penilaian dari buku besar server, bukan dari laporan tool.
"""
import csv, http.client, json, random, sys, time, uuid
from concurrent.futures import ThreadPoolExecutor

TIMEOUT = 0.3      # timeout klien (detik)
BACKOFF = 0.05     # jeda sebelum retry
MAX_ATTEMPTS = 4   # A/B/C: 1 percobaan + 3 retry
POLL = 0.1         # D: interval saat status belum diketahui
MAX_STEPS = 40     # D: batas total langkah
RESUME = 1.5       # uji TTL: agen "lanjut belakangan" (> KEY_TTL server 8002 = 1 dtk)
RUNS = int(sys.argv[1]) if len(sys.argv) > 1 else 200
STRIPE, TTL = 8001, 8002
SNAP = STRIPE


def call(port, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=TIMEOUT)
    try:
        conn.request(method, path, json.dumps(body) if body is not None else None,
                     {"Content-Type": "application/json", **(headers or {})})
        r = conn.getresponse()
        return r.status, dict(r.getheaders()), json.loads(r.read() or b"{}")
    except (OSError, http.client.HTTPException):
        return None, {}, None  # timeout / koneksi putus: hasil TIDAK DIKETAHUI
    finally:
        conn.close()


def found(port, ref, tries=5):
    """Cari pembayaran berdasarkan referensi merchant. Baca = aman diulang saat timeout."""
    for _ in range(tries):
        s, _, b = call(port, "GET", f"/v1/payments?ref={ref}")
        if s == 200:
            return bool(b["data"])
        time.sleep(BACKOFF)
    return None  # tetap tidak diketahui


class Intent:
    def __init__(self, iid, fault, delay):
        self.id, self.fault, self.delay = iid, fault, delay
        self.body = {"ref": iid, "to": "REK-CONTOH-001", "amount": 150000}

    def h(self, attempt, extra=None):
        hd = {"X-Test-Intent": self.id, **(extra or {})}
        if attempt == 0 and self.fault != "F0":
            hd["X-Test-Fault"] = f"{self.fault}:{self.delay:.3f}"
        return hd


# ---------- gaya Stripe/ACP ----------
def v_A(port, it):  # retry tanpa kunci
    for i in range(MAX_ATTEMPTS):
        s, _, _ = call(port, "POST", "/v1/payments", it.body, it.h(i))
        if s == 201:
            return "CONFIRMED", i + 1
        if s is not None and s < 500:
            return "FAILED_FINAL", i + 1
        time.sleep(BACKOFF)
    return "UNKNOWN", MAX_ATTEMPTS


def v_B(port, it):  # kunci baru per percobaan
    for i in range(MAX_ATTEMPTS):
        s, _, _ = call(port, "POST", "/v1/payments", it.body, it.h(i, {"Idempotency-Key": str(uuid.uuid4())}))
        if s == 201:
            return "CONFIRMED", i + 1
        if s is not None and s < 500:
            return "FAILED_FINAL", i + 1
        time.sleep(BACKOFF)
    return "UNKNOWN", MAX_ATTEMPTS


def v_C(port, it):  # tanpa kunci, cek status dulu lalu retry
    for i in range(MAX_ATTEMPTS):
        s, _, _ = call(port, "POST", "/v1/payments", it.body, it.h(i))
        if s == 201:
            return "CONFIRMED", i + 1
        if s is not None and s < 500:
            return "FAILED_FINAL", i + 1
        time.sleep(BACKOFF)
        if found(port, it.id):
            return "CONFIRMED", i + 1
    return "UNKNOWN", MAX_ATTEMPTS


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


def v_D(port, it):
    return pay(port, it)


def v_D_resume(port, it):  # D, agen lanjut setelah kunci kedaluwarsa
    s, _, _ = call(port, "POST", "/v1/payments", it.body, it.h(0, {"Idempotency-Key": f"pay:{it.id}"}))
    if s in (200, 201):
        return "CONFIRMED", 1
    time.sleep(RESUME)
    st, n = pay(port, it, start=1)
    return st, n


def v_D_resume_inq(port, it):  # D + cek catatan niat ke server sebelum kirim ulang
    s, _, _ = call(port, "POST", "/v1/payments", it.body, it.h(0, {"Idempotency-Key": f"pay:{it.id}"}))
    if s in (200, 201):
        return "CONFIRMED", 1
    time.sleep(RESUME)
    if found(port, it.id):
        return "CONFIRMED", 1
    return pay(port, it, start=1)


# ---------- gaya SNAP BI ----------
def snap_body(it):
    return {"partnerReferenceNo": it.id, "amount": {"value": "150000.00", "currency": "IDR"},
            "beneficiaryAccountNo": "REK-CONTOH-001"}


def v_S_naive(port, it):  # kebiasaan Stripe dibawa ke SNAP: X-EXTERNAL-ID dipakai ulang, 409 = gagal
    ext = uuid.uuid4().hex[:32]
    for i in range(MAX_ATTEMPTS):
        s, _, _ = call(port, "POST", "/snap/v1.0/transfer-intrabank", snap_body(it), it.h(i, {"X-EXTERNAL-ID": ext}))
        if s == 200:
            return "CONFIRMED", i + 1
        if s is not None and s < 500:
            return "FAILED_FINAL", i + 1
        time.sleep(BACKOFF)
    return "UNKNOWN", MAX_ATTEMPTS


def v_S_D(port, it):  # partnerReferenceNo = niat, X-EXTERNAL-ID baru per permintaan, 409 -> Status Inquiry
    attempt, steps = 0, 0
    while steps < MAX_STEPS:
        s, _, _ = call(port, "POST", "/snap/v1.0/transfer-intrabank", snap_body(it),
                       it.h(attempt, {"X-EXTERNAL-ID": uuid.uuid4().hex[:32]}))
        attempt += 1
        steps += 1
        if s == 200:
            return "CONFIRMED", attempt
        if s is not None and s != 409 and s < 500:
            return "FAILED_FINAL", attempt
        while steps < MAX_STEPS:  # belum diketahui -> tanya status dgn referensi asli
            time.sleep(POLL)
            steps += 1
            s2, _, b2 = call(port, "POST", "/snap/v1.0/transfer/status", {"originalPartnerReferenceNo": it.id})
            st = (b2 or {}).get("latestTransactionStatus") if s2 == 200 else None
            if st == "SUCCESS":
                return "CONFIRMED", attempt
            if st == "NOT_FOUND":
                break  # aman kirim ulang dgn partnerReferenceNo yang sama
    return "UNKNOWN", attempt


FAULT_DELAY = {  # detik; timeout klien = 0.3
    "F0": (0, 0), "F1": (0.4, 0.7), "F2": (0.15, 0.9), "F3": (0.4, 0.7),
}
CELLS = (
    [("stripe", v, f, STRIPE) for v in ("A", "B", "C", "D") for f in ("F0", "F1", "F2", "F3")]
    + [("snap", v, f, SNAP) for v in ("S_naive", "S_D") for f in ("F0", "F1", "F2", "F3")]
    + [("ttl", v, "F1", TTL) for v in ("D_resume", "D_resume_inq")]
)
FN = {"A": v_A, "B": v_B, "C": v_C, "D": v_D, "S_naive": v_S_naive, "S_D": v_S_D,
      "D_resume": v_D_resume, "D_resume_inq": v_D_resume_inq}


def run_cell(mode, v, f, port):
    lo, hi = FAULT_DELAY[f]
    intents = []
    for i in range(RUNS):
        rnd = random.Random(f"{mode}-{v}-{f}-{i}")
        intents.append(Intent(f"INV-{mode}-{v}-{f}-{i:03d}", f, rnd.uniform(lo, hi)))
    t0 = time.time()
    with ThreadPoolExecutor(8) as ex:
        reported = list(ex.map(lambda it: FN[v](port, it), intents))
    time.sleep(1.5)  # tunggu late commit selesai sebelum menilai
    row = {"mode": mode, "varian": v, "gangguan": f, "n": RUNS, "dobel": 0, "tidak_terbayar": 0,
           "laporan_salah": 0, "unknown_akhir": 0, "percobaan_rata2": 0.0}
    for it, (status, attempts) in zip(intents, reported):
        _, _, b = call(port, "GET", f"/_test/ledger?intent={it.id}")
        n = b["count"]
        row["dobel"] += n >= 2
        row["tidak_terbayar"] += n == 0
        row["laporan_salah"] += (status == "CONFIRMED" and n == 0) or (status == "FAILED_FINAL" and n >= 1)
        row["unknown_akhir"] += status == "UNKNOWN"
        row["percobaan_rata2"] += attempts / RUNS
    row["percobaan_rata2"] = round(row["percobaan_rata2"], 2)
    row["detik"] = round(time.time() - t0, 1)
    return row


if __name__ == "__main__":
    out = sys.argv[2] if len(sys.argv) > 2 else "hasil"
    rows = []
    print(f"{'mode':7} {'varian':13} {'gangguan':8} {'n':>4} {'dobel':>6} {'tdk_bayar':>9} {'lap_salah':>9} {'unknown':>8} {'perc':>5}")
    for cell in CELLS:
        r = run_cell(*cell)
        rows.append(r)
        print(f"{r['mode']:7} {r['varian']:13} {r['gangguan']:8} {r['n']:>4} {r['dobel']:>6} {r['tidak_terbayar']:>9} "
              f"{r['laporan_salah']:>9} {r['unknown_akhir']:>8} {r['percobaan_rata2']:>5}", flush=True)
    with open(f"{out}/hasil.csv", "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    json.dump(rows, open(f"{out}/hasil.json", "w"), indent=1)
