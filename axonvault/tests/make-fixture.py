"""Create one-day TLS identities and issuer pins for a private temporary directory."""
import base64
import hashlib
import json
import secrets
import subprocess
import sys
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

root = Path(sys.argv[1])
if list(root.iterdir()):
    raise ValueError("Expected an empty private fixture directory")


def openssl(*args):
    subprocess.run(["openssl", *args], cwd=root, check=True, capture_output=True)


def b64(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj",
        "/CN=AxonVault isolated test CA", "-keyout", "ca.key", "-out", "ca.pem",
        "-addext", "basicConstraints=critical,CA:TRUE")
for name, host in (("edge", "app.axonos.test"), ("issuer", "issuer"), ("vault", "vault")):
    part = root / name
    part.mkdir()
    openssl("req", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=" + host,
            "-keyout", str(part / "tls.key"), "-out", "leaf.csr")
    (root / "leaf.ext").write_text("extendedKeyUsage=serverAuth\nsubjectAltName=DNS:" + host + "\n")
    openssl("x509", "-req", "-in", "leaf.csr", "-CA", "ca.pem", "-CAkey", "ca.key",
            "-CAcreateserial", "-days", "1", "-extfile", "leaf.ext", "-out", str(part / "tls.pem"))
(root / "edge/ca.pem").write_bytes((root / "ca.pem").read_bytes())
# The test HTTPS proxy shares the gate's network namespace and connects over loopback.
(root / "proxy-ip").write_text("127.0.0.1\n")
(root / "proxy-ip").chmod(0o444)
key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
(root / "issuer/signing.pem").write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                          serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
(root / "issuer/subject.key").write_bytes(secrets.token_bytes(32))
(root / "issuer/lookup.dsn").write_text("postgresql://vault_test:test-only@postgres/gate")
pub = key.public_key()
kid = b64(hashlib.sha256(pub.public_bytes(serialization.Encoding.DER,
                                         serialization.PublicFormat.SubjectPublicKeyInfo)).digest())
n = pub.public_numbers().n
(root / "vault/jwks.json").write_text(json.dumps({"keys": [
    dict(kty="RSA", kid=kid, use="sig", alg="RS256", e="AQAB", n=b64(n.to_bytes(256, "big")))]}))
# The enclosing mktemp directory is 0700. Individual read-only mounts must
# also be readable by the different unprivileged container UIDs.
for name in ("issuer", "vault", "edge"):
    part = root / name
    part.chmod(0o755)
    for item in part.iterdir():
        item.chmod(0o444)
