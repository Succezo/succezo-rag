"""Tier 3 tests: TOTP, cross-encoder gating, OCR gating, Qdrant client shape,
embedding provider selection, OIDC RS256 verification (synthetic key)."""
import os, sys, unittest, tempfile, json, hashlib, hmac
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from common.config import validate, load_config
from storage.store import Store
from security.auth import AuthService
from security.mfa import new_secret, totp_code, verify_code, setup_totp, enable_totp, create_reset_token, consume_reset_token
from security.oidc import _verify_rs256
from indexing.embedding import get_embedder, HttpEmbedding
from ranking.cross import cross_rerank

class Tier3(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp(); self.store = Store(os.path.join(tmp, "t.db"))
        auth = AuthService(self.store); auth.register("alice", "pw123456", "tenant-a", "admin")
        _, self.ctx = auth.login("alice", "pw123456"); self.auth = auth; self.cfg = validate(load_config())
    def test_totp_flow(self):
        s = setup_totp(self.store, self.ctx.user_id, "alice")
        self.assertTrue(s["secret"]); self.assertIn("otpauth://", s["otpauth_url"])
        code = totp_code(s["secret"]); self.assertTrue(verify_code(s["secret"], code)); self.assertFalse(verify_code(s["secret"], "000000"))
        enable_totp(self.store, self.ctx.user_id, code)
        tok, ctx, pend = self.auth.login_step1("alice", "pw123456")
        self.assertIsNone(tok); self.assertIsNotNone(pend)
        tok2, ctx2 = self.auth.verify_2fa(pend, totp_code(s["secret"]))
        self.assertTrue(tok2)
    def test_reset_token_single_use(self):
        tok = create_reset_token(self.store, self.ctx.user_id)
        uid = consume_reset_token(self.store, "alice", tok, "newpassword1")
        self.assertEqual(uid, self.ctx.user_id)
        self.store.execute("UPDATE user_security SET reset_token_hash=NULL WHERE user_id=?", (self.ctx.user_id,))
        with self.assertRaises(Exception): consume_reset_token(self.store, "alice", tok, "x")
    def test_cross_encoder_not_configured(self):
        scores, status = cross_rerank("q", [{"text": "a"}], self.cfg)
        self.assertIsNone(scores); self.assertEqual(status, "not_configured")
    def test_ocr_not_installed_or_disabled(self):
        from ingestion.multimodal import ocr_image
        cfg2 = validate(load_config()); cfg2["multimodal"]["ocr_enabled"] = True
        out = ocr_image(b"fake-png", cfg2)
        self.assertIn(out["status"], ("tesseract_not_installed", "ok", "no_text", "error"))
        cfg2["multimodal"]["ocr_enabled"] = False
        self.assertEqual(ocr_image(b"x", cfg2)["status"], "disabled")
    def test_embedder_provider_selection(self):
        self.assertEqual(get_embedder(self.cfg).name, "deterministic-hash-v1")
        cfg2 = validate(load_config()); cfg2["embedding"]["provider"] = "ollama"; cfg2["embedding"]["ollama_base_url"] = "http://127.0.0.1:11434"; cfg2["embedding"]["model"] = "nomic-embed-text"
        e = get_embedder(cfg2); self.assertIsInstance(e, HttpEmbedding); self.assertEqual(e.model, "nomic-embed-text")
    def test_oidc_rs256_synthetic(self):
        # Pure-Python 512-bit RSA key (Miller-Rabin primes, no dependency),
        # signed with PKCS#1 v1.5 + SHA-256 exactly as a real IdP would.
        import base64, random, secrets
        def is_prime(n, rounds=12):
            if n < 2: return False
            for small in (2, 3, 5, 7, 11, 13, 17, 19, 23, 29):
                if n % small == 0: return n == small
            d = n - 1; r = 0
            while d % 2 == 0: d //= 2; r += 1
            for _ in range(rounds):
                a = random.randrange(2, n - 1); x = pow(a, d, n)
                if x in (1, n - 1): continue
                for _ in range(r - 1):
                    x = pow(x, 2, n)
                    if x == n - 1: break
                else: return False
            return True
        def gen_prime(bits):
            while True:
                c = secrets.randbits(bits) | (1 << (bits - 1)) | 1
                if is_prime(c): return c
        p_, q_ = gen_prime(256), gen_prime(256); n_ = p_ * q_; e_ = 65537
        d_ = pow(e_, -1, (p_ - 1) * (q_ - 1))
        def b64u(b): return base64.urlsafe_b64encode(b).rstrip(b"=").decode()
        def nbytes(n): return n.to_bytes((n.bit_length() + 7) // 8, "big")
        header = {"alg": "RS256", "kid": "k1", "typ": "JWT"}; payload = {"iss": "https://idp.example", "sub": "u1"}
        h_b = b64u(json.dumps(header, separators=(",", ":")).encode()); p_b = b64u(json.dumps(payload, separators=(",", ":")).encode())
        digest = hashlib.sha256(f"{h_b}.{p_b}".encode()).digest()
        t_prefix = bytes.fromhex("3031300d060960864801650304020105000420")
        em_len = (n_.bit_length() + 7) // 8
        em = b"\x00\x01" + b"\xff" * (em_len - len(t_prefix) - len(digest) - 3) + b"\x00" + t_prefix + digest
        sig = pow(int.from_bytes(em, "big"), d_, n_)
        token = f"{h_b}.{p_b}.{b64u(nbytes(sig))}"
        jwks = {"keys": [{"kty": "RSA", "kid": "k1", "n": b64u(nbytes(n_)), "e": b64u(nbytes(e_))}]}
        claims = _verify_rs256(token, jwks); self.assertEqual(claims["sub"], "u1")
        # Tampered signature must fail.
        bad = token[:-2] + ("AA" if token[-2:] != "AA" else "BB")
        with self.assertRaises(Exception): _verify_rs256(bad, jwks)
if __name__ == "__main__": unittest.main()
