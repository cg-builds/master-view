"""Write protection: same-origin, CSRF token, and Cloudflare Access JWT checks.

Every browser write must pass all three:
1. Origin (and Sec-Fetch-Site when sent) match this site.
2. X-CSRF-Token equals HMAC(secret, mv_csrf cookie); the cookie is HttpOnly and SameSite=Strict.
3. A Cloudflare Access JWT (Cf-Access-Jwt-Assertion) signed by the keys of the Access team named in
   ACCESS_TEAM_DOMAIN (required; e.g. "myteam"). ACCESS_AUD pins the Access application; when it is unset,
   the first valid token from that team pins its audience in /data/access.json.
Sensitive reads (logs, server panel, activity, ask) need check 3 as well.
REQUIRE_ACCESS=0 turns check 3 off, for local testing only.
"""

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import urlopen

DATA = Path(os.environ.get("DATA_DIR", "/data"))
PUBLIC_HOSTS = {h.strip().lower() for h in os.environ.get("PUBLIC_HOSTS", "master.cg-builds.com").split(",") if h.strip()}
REQUIRE_ACCESS = os.environ.get("REQUIRE_ACCESS", "1") != "0"
COOKIE = "mv_csrf"
TEAM_RE = re.compile(r"^https://([a-z0-9-]+)\.cloudflareaccess\.com$")
SHA256_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")

_secret = None
_lock = threading.Lock()
_certs = {"team": "", "at": 0.0, "keys": {}}


class Denied(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code = code


def secret() -> bytes:
    global _secret
    with _lock:
        if _secret is None:
            p = DATA / "csrf_secret"
            try:
                _secret = bytes.fromhex(p.read_text().strip())
            except (OSError, ValueError):
                _secret = secrets.token_bytes(32)
                p.write_text(_secret.hex())
                p.chmod(0o600)
        return _secret


def csrf_for(cookie: str) -> str:
    return hmac.new(secret(), ("csrf:" + cookie).encode(), hashlib.sha256).hexdigest()


def cookie_value(headers) -> str:
    for part in (headers.get("Cookie") or "").split(";"):
        k, _, v = part.strip().partition("=")
        if k == COOKIE and re.fullmatch(r"[0-9a-f]{32}", v):
            return v
    return ""


def is_https(headers) -> bool:
    return headers.get("X-Forwarded-Proto", "").lower() == "https" or '"https"' in headers.get("Cf-Visitor", "")


def session(headers):
    """(csrf token, Set-Cookie header or None) for GET /api/session."""
    c = cookie_value(headers)
    set_cookie = None
    if not c:
        c = secrets.token_hex(16)
        set_cookie = f"{COOKIE}={c}; Path=/; HttpOnly; SameSite=Strict; Max-Age=31536000" + ("; Secure" if is_https(headers) else "")
    return csrf_for(c), set_cookie


def check_origin(headers):
    host = (headers.get("Host") or "").lower()
    origin = headers.get("Origin") or ""
    if not origin:
        raise Denied(403, "missing Origin header")
    try:
        o = urlparse(origin)
    except ValueError:
        raise Denied(403, "bad Origin")
    allowed = {h for h in PUBLIC_HOSTS} | ({host} if host else set())
    local = o.hostname in ("127.0.0.1", "localhost")
    if o.netloc.lower() not in allowed or o.scheme not in (("https", "http") if local else ("https",)):
        raise Denied(403, "cross-origin request refused")
    sfs = headers.get("Sec-Fetch-Site")
    if sfs and sfs != "same-origin":
        raise Denied(403, "cross-site request refused")


def check_csrf(headers):
    c = cookie_value(headers)
    given = headers.get("X-CSRF-Token") or ""
    if not c or not given or not hmac.compare_digest(given, csrf_for(c)):
        raise Denied(403, "bad or missing CSRF token; reload the page")


# ---------- Cloudflare Access JWT ----------

def b64u(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def rsa_verify(n: int, e: int, msg: bytes, sig: bytes) -> bool:
    k = (n.bit_length() + 7) // 8
    if len(sig) != k:
        return False
    m = pow(int.from_bytes(sig, "big"), e, n).to_bytes(k, "big")
    digest = SHA256_PREFIX + hashlib.sha256(msg).digest()
    expected = b"\x00\x01" + b"\xff" * (k - 3 - len(digest)) + b"\x00" + digest
    return hmac.compare_digest(m, expected)


def keys_for(team: str) -> dict:
    with _lock:
        if _certs["team"] == team and time.time() - _certs["at"] < 3600:
            return _certs["keys"]
    with urlopen(f"https://{team}.cloudflareaccess.com/cdn-cgi/access/certs", timeout=10) as r:
        jwks = json.load(r)
    keys = {k["kid"]: (int.from_bytes(b64u(k["n"]), "big"), int.from_bytes(b64u(k["e"]), "big"))
            for k in jwks.get("keys", []) if k.get("kty") == "RSA"}
    with _lock:
        _certs.update(team=team, at=time.time(), keys=keys)
    return keys


TEAM = os.environ.get("ACCESS_TEAM_DOMAIN", "").replace("https://", "").split(".")[0].strip().lower()


def pinned_aud() -> str:
    if os.environ.get("ACCESS_AUD"):
        return os.environ["ACCESS_AUD"]
    try:
        return json.loads((DATA / "access.json").read_text()).get("aud", "")
    except (OSError, ValueError):
        return ""


def verify_access(headers) -> str:
    """Email from a valid Access JWT. Raises Denied when Access is required and the token is bad."""
    tok = headers.get("Cf-Access-Jwt-Assertion") or ""
    if not tok:
        if REQUIRE_ACCESS:
            raise Denied(401, "no Cloudflare Access token on this request")
        return "local"
    try:
        h64, p64, s64 = tok.split(".")
        head, payload = json.loads(b64u(h64)), json.loads(b64u(p64))
    except ValueError:
        raise Denied(401, "malformed Access token")
    if head.get("alg") != "RS256":
        raise Denied(401, "unexpected Access token algorithm")
    if not TEAM:
        raise Denied(503, "ACCESS_TEAM_DOMAIN is not set on the server")
    m = TEAM_RE.match(payload.get("iss", ""))
    if not m or m.group(1) != TEAM:
        raise Denied(401, "Access token from another team")
    team = TEAM
    aud = payload.get("aud")
    auds = aud if isinstance(aud, list) else [aud]
    pin = pinned_aud()
    if pin and pin not in auds:
        raise Denied(401, "Access token for another Access application")
    now = time.time()
    if payload.get("exp", 0) < now - 30 or payload.get("nbf", 0) > now + 30:
        raise Denied(401, "Access token expired; reload the page")
    try:
        keys = keys_for(team)
    except Exception as e:
        raise Denied(503, f"cannot fetch Access keys: {e}")
    key = keys.get(head.get("kid"))
    if not key or not rsa_verify(key[0], key[1], f"{h64}.{p64}".encode(), b64u(s64)):
        raise Denied(401, "Access token signature does not verify")
    if not pin and auds and isinstance(auds[0], str) and auds[0]:
        (DATA / "access.json").write_text(json.dumps({"team": team, "aud": auds[0], "source": "first use",
                                                      "pinned_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}))
    return str(payload.get("email") or payload.get("common_name") or "access")


def access_state() -> dict:
    return {"required": REQUIRE_ACCESS, "team": TEAM, "aud_pinned": bool(pinned_aud())}


def check_write(headers) -> str:
    """All three checks for a browser write. Returns who made it."""
    check_origin(headers)
    check_csrf(headers)
    return verify_access(headers)
