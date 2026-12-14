import base64, json, os, subprocess, sys, tempfile, time, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
D = tempfile.mkdtemp()
os.environ.update(DATA_DIR=D, ACCESS_TEAM_DOMAIN="myteam", REQUIRE_ACCESS="1")
import guard

def b64(b): return base64.urlsafe_b64encode(b).rstrip(b"=").decode()

class T(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = os.path.join(D, "k.pem")
        subprocess.run(["openssl", "genrsa", "-out", cls.key, "2048"], check=True, capture_output=True)
        txt = subprocess.run(["openssl", "rsa", "-in", cls.key, "-noout", "-text"], check=True, capture_output=True, text=True).stdout
        mod = txt.split("modulus:")[1].split("publicExponent")[0]
        n = int("".join(mod.split()).replace(":", ""), 16)
        guard.keys_for = lambda team: {"k1": (n, 65537)} if team == "myteam" else {}

    def tok(self, iss="https://myteam.cloudflareaccess.com", aud="app1", exp=None, kid="k1"):
        h = b64(json.dumps({"alg": "RS256", "kid": kid}).encode())
        p = b64(json.dumps({"iss": iss, "aud": [aud], "exp": exp or time.time() + 600, "email": "me@x"}).encode())
        sig = subprocess.run(["openssl", "dgst", "-sha256", "-sign", self.key], input=f"{h}.{p}".encode(), capture_output=True, check=True).stdout
        return f"{h}.{p}.{b64(sig)}"

    def test_flow(self):
        H = lambda t: {"Cf-Access-Jwt-Assertion": t}
        with self.assertRaises(guard.Denied):
            guard.verify_access({})
        with self.assertRaises(guard.Denied):
            guard.verify_access(H(self.tok(iss="https://evil.cloudflareaccess.com")))
        with self.assertRaises(guard.Denied):
            guard.verify_access(H(self.tok(exp=time.time() - 300)))
        t = self.tok()
        bad = t[:-6] + ("AAAAAA" if not t.endswith("AAAAAA") else "BBBBBB")
        with self.assertRaises(guard.Denied):
            guard.verify_access(H(bad))
        self.assertEqual(guard.verify_access(H(t)), "me@x")   # pins aud app1
        with self.assertRaises(guard.Denied):
            guard.verify_access(H(self.tok(aud="app2")))
        self.assertEqual(guard.verify_access(H(self.tok())), "me@x")

if __name__ == "__main__":
    unittest.main()
