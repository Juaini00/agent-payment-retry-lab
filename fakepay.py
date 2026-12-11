"""API pembayaran TIRUAN untuk eksperimen (data contoh, tanpa uang/bank sungguhan).

Dua gaya dedup:
  /v1/payments                    gaya Stripe/ACP: Idempotency-Key -> jawaban pertama diputar ulang
  /snap/v1.0/transfer-intrabank   gaya SNAP BI:    X-EXTERNAL-ID + partnerReferenceNo -> duplikat DITOLAK 409
Buku besar (tabel ledger) = sumber kebenaran untuk penilaian.

Gangguan disuntikkan lewat header uji X-Test-Fault (hanya pada percobaan pertama):
  F1:<d>  commit, lalu jawaban tertahan d detik (klien sudah timeout)  -> "ack hilang"
  F2:<d>  commit baru terjadi setelah d detik (late commit)
  F3:<d>  gagal sebelum commit setelah d detik, tanpa jawaban
"""
import hashlib, json, os, sqlite3, sys, threading, time, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

KEY_TTL = float(os.environ.get("KEY_TTL", "86400"))  # masa berlaku idempotency key (detik)

db = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
lock = threading.Lock()  # semua akses DB diserialkan -> cek+klaim kunci atomik
db.executescript("""
CREATE TABLE ledger(id TEXT PRIMARY KEY, intent TEXT, ref TEXT, to_acct TEXT, amount INTEGER, at REAL);
CREATE TABLE idem(key TEXT PRIMARY KEY, fp TEXT, state TEXT, status INTEGER, resp TEXT, at REAL);
CREATE TABLE snap(ref TEXT PRIMARY KEY, state TEXT, at REAL);
CREATE TABLE ext_ids(ext TEXT, day TEXT, PRIMARY KEY(ext, day));
""")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def send(self, status, body, headers=None):
        data = json.dumps(body).encode()
        try:
            self.send_response(status)
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass  # klien sudah pergi (timeout): jawaban hilang di jalan

    def read_body(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        return raw, json.loads(raw or b"{}")

    def fault(self):
        f = self.headers.get("X-Test-Fault")
        if not f:
            return None, 0.0
        kind, d = f.split(":")
        return kind, float(d)

    def commit(self, intent, ref, body):
        pid = "pay_" + uuid.uuid4().hex[:12]
        amount = body.get("amount")
        if isinstance(amount, dict):  # SNAP: {"value": "150000.00", "currency": "IDR"}
            amount = int(float(amount["value"]))
        to = body.get("to") or body.get("beneficiaryAccountNo")
        db.execute("INSERT INTO ledger VALUES(?,?,?,?,?,?)", (pid, intent, ref, to, amount, time.time()))
        return pid

    # ---------- gaya Stripe/ACP ----------
    def post_payment(self):
        raw, body = self.read_body()
        key = self.headers.get("Idempotency-Key")
        intent = self.headers.get("X-Test-Intent")
        fp = hashlib.sha256(raw).hexdigest()
        kind, d = self.fault()
        if key:
            with lock:
                row = db.execute("SELECT fp,state,status,resp,at FROM idem WHERE key=?", (key,)).fetchone()
                if row and time.time() - row[4] > KEY_TTL:  # kunci kedaluwarsa -> dianggap baru
                    db.execute("DELETE FROM idem WHERE key=?", (key,))
                    row = None
                if row is None:
                    db.execute("INSERT INTO idem VALUES(?,?,?,?,?,?)", (key, fp, "in_progress", None, None, time.time()))
            if row:
                if row[0] != fp:
                    return self.send(422, {"code": "idempotency_conflict"})
                if row[1] == "in_progress":
                    return self.send(409, {"code": "idempotency_in_flight"})
                return self.send(row[2], json.loads(row[3]), {"Idempotent-Replayed": "true"})
        if kind == "F3":
            time.sleep(d)
            if key:
                with lock:
                    db.execute("DELETE FROM idem WHERE key=?", (key,))
            self.close_connection = True
            return
        if kind == "F2":
            time.sleep(d)
        with lock:
            pid = self.commit(intent, body.get("ref"), body)
            resp = {"id": pid, "status": "succeeded"}
            if key:
                db.execute("UPDATE idem SET state='completed', status=201, resp=? WHERE key=?", (json.dumps(resp), key))
        if kind == "F1":
            time.sleep(d)
        self.send(201, resp)

    # ---------- gaya SNAP BI (disederhanakan; kode layanan tidak ditiru) ----------
    def post_snap_transfer(self):
        raw, body = self.read_body()
        ext = self.headers.get("X-EXTERNAL-ID")
        intent = self.headers.get("X-Test-Intent")
        ref = body["partnerReferenceNo"]
        day = time.strftime("%Y-%m-%d")
        kind, d = self.fault()
        with lock:
            if db.execute("SELECT 1 FROM ext_ids WHERE ext=? AND day=?", (ext, day)).fetchone():
                dup = ("00", "Conflict")
            else:
                db.execute("INSERT INTO ext_ids VALUES(?,?)", (ext, day))
                dup = ("01", "Duplicate partnerReferenceNo") if db.execute(
                    "SELECT 1 FROM snap WHERE ref=?", (ref,)).fetchone() else None
                if not dup:
                    db.execute("INSERT INTO snap VALUES(?,?,?)", (ref, "PROCESSING", time.time()))
        if dup:
            return self.send(409, {"httpStatus": 409, "caseCode": dup[0], "responseMessage": dup[1]})
        if kind == "F3":
            time.sleep(d)
            with lock:
                db.execute("DELETE FROM snap WHERE ref=?", (ref,))
            self.close_connection = True
            return
        if kind == "F2":
            time.sleep(d)
        with lock:
            pid = self.commit(intent, ref, body)
            db.execute("UPDATE snap SET state='SUCCESS' WHERE ref=?", (ref,))
        if kind == "F1":
            time.sleep(d)
        self.send(200, {"responseMessage": "Successful", "referenceNo": pid, "partnerReferenceNo": ref})

    def post_snap_status(self):
        _, body = self.read_body()
        with lock:
            row = db.execute("SELECT state FROM snap WHERE ref=?", (body["originalPartnerReferenceNo"],)).fetchone()
        self.send(200, {"latestTransactionStatus": row[0] if row else "NOT_FOUND"})

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/v1/payments":
            return self.post_payment()
        if path == "/snap/v1.0/transfer-intrabank":
            return self.post_snap_transfer()
        if path == "/snap/v1.0/transfer/status":
            return self.post_snap_status()
        self.send(404, {})

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path == "/v1/payments":  # cari berdasarkan referensi merchant
            with lock:
                rows = db.execute("SELECT id FROM ledger WHERE ref=?", (q["ref"][0],)).fetchall()
            return self.send(200, {"data": [r[0] for r in rows]})
        if u.path == "/_test/ledger":  # hanya untuk penilaian
            with lock:
                n = db.execute("SELECT COUNT(*) FROM ledger WHERE intent=?", (q["intent"][0],)).fetchone()[0]
            return self.send(200, {"count": n})
        self.send(404, {})


if __name__ == "__main__":
    srv = ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), Handler)
    srv.daemon_threads = True
    srv.request_queue_size = 256
    srv.serve_forever()
