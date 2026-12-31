"""Phone alerts through the browser's own notification service (Web Push).

Each alert is encrypted on this PC for one phone (RFC 8291), so the service
that delivers it can't read it. If this PC is offline, alerts wait and go out
when the internet is back.
"""

import base64
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

try:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
except ImportError:
    ec = None

# The page tells this PC where to send alerts, so only accept the real
# notification services and never an address of somebody's choosing.
SERVICES = re.compile(
    r"^(fcm\.googleapis\.com|([a-z0-9-]+\.)*push\.services\.mozilla\.com"
    r"|web\.push\.apple\.com|([a-z0-9-]+\.)*notify\.windows\.com)$")
KEEP_TRYING = 6 * 3600


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def point(key):
    return key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def encrypt(message, phone_key, phone_secret):
    """RFC 8291, aes128gcm, one record."""
    ours = ec.generate_private_key(ec.SECP256R1())
    theirs = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), phone_key)
    our_point = point(ours.public_key())
    salt = os.urandom(16)

    def derive(length, salt, info, secret):
        return HKDF(hashes.SHA256(), length, salt, info).derive(secret)

    secret = derive(32, phone_secret, b"WebPush: info\0" + phone_key + our_point,
                    ours.exchange(ec.ECDH(), theirs))
    key = derive(16, salt, b"Content-Encoding: aes128gcm\0", secret)
    nonce = derive(12, salt, b"Content-Encoding: nonce\0", secret)
    sealed = AESGCM(key).encrypt(nonce, message + b"\x02", None)
    return salt + (4096).to_bytes(4, "big") + bytes([len(our_point)]) + our_point + sealed


class Push:
    def __init__(self, path, read_json, write_private, log):
        self.path = path
        self.write = write_private
        self.log = log
        self.lock = threading.Condition()
        self.waiting = []  # [give up at, next try, delay, endpoint, message]
        self.key = None
        saved = read_json(path, {})
        self.phones = saved.get("phones", {})
        self.secret = saved.get("key")
        if ec is None:
            return
        if not self.secret:
            self.secret = b64(ec.generate_private_key(ec.SECP256R1()).private_numbers()
                              .private_value.to_bytes(32, "big"))
            self._save()
        self.key = ec.derive_private_key(int.from_bytes(unb64(self.secret), "big"), ec.SECP256R1())
        threading.Thread(target=self._work, daemon=True).start()

    def public_key(self):
        return b64(point(self.key.public_key())) if self.key else None

    def _save(self):
        self.write(self.path, json.dumps({"key": self.secret, "phones": self.phones}))

    def add(self, subscription):
        """Returns an error, or an empty string."""
        if not self.key:
            return "Alerts need the python-cryptography package on the PC."
        try:
            endpoint = subscription["endpoint"]
            keys = subscription["keys"]
            address = urlsplit(endpoint)
            if address.scheme != "https" or address.port or not SERVICES.match(address.hostname or ""):
                return "This browser's notification service isn't supported."
            if len(unb64(keys["auth"])) != 16:
                return "The phone sent an incomplete request."
            ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), unb64(keys["p256dh"]))
        except (KeyError, TypeError, ValueError):
            return "The phone sent an incomplete request."
        with self.lock:
            self.phones[endpoint] = {"p256dh": keys["p256dh"], "auth": keys["auth"]}
            while len(self.phones) > 10:
                del self.phones[next(iter(self.phones))]
            self._save()
        return ""

    def remove(self, endpoint):
        with self.lock:
            if self.phones.pop(endpoint, None):
                self._save()

    def remove_all(self):
        with self.lock:
            self.phones = {}
            self.waiting = []
            self._save()

    def send(self, title, body, tag="alert", only=None):
        message = json.dumps({"title": title, "body": body, "tag": tag, "t": int(time.time())}).encode()
        now = time.time()
        with self.lock:
            for endpoint in self.phones:
                if only in (None, endpoint):
                    self.waiting.append([now + KEEP_TRYING, now, 5, endpoint, message])
            self.lock.notify()

    def _work(self):
        while True:
            with self.lock:
                now = time.time()
                due = [item for item in self.waiting if item[1] <= now]
                if not due:
                    soonest = min((item[1] for item in self.waiting), default=None)
                    self.lock.wait(None if soonest is None else max(0.2, soonest - now))
                    continue
                item = due[0]
                phone = self.phones.get(item[3])
            result = self._deliver(item[3], phone, item[4]) if phone else "gone"
            with self.lock:
                if item not in self.waiting:
                    continue
                if result == "later" and time.time() < item[0]:
                    item[1] = time.time() + item[2]
                    item[2] = min(60, item[2] * 2)
                    continue
                self.waiting.remove(item)
                if result == "gone" and self.phones.pop(item[3], None):
                    self._save()

    def _token(self, endpoint):
        address = urlsplit(endpoint)
        head = b64(json.dumps({"typ": "JWT", "alg": "ES256"}).encode())
        claims = b64(json.dumps({"aud": f"https://{address.netloc}", "exp": int(time.time()) + 3600,
                                 "sub": "mailto:room-watch@example.com"}).encode())
        r, s = decode_dss_signature(self.key.sign(f"{head}.{claims}".encode(), ec.ECDSA(hashes.SHA256())))
        return f"{head}.{claims}.{b64(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"

    def _deliver(self, endpoint, phone, message):
        """Returns done, later or gone."""
        try:
            request = urllib.request.Request(endpoint, method="POST", headers={
                "Authorization": f"vapid t={self._token(endpoint)}, k={self.public_key()}",
                "Content-Encoding": "aes128gcm", "Content-Type": "application/octet-stream",
                "TTL": str(KEEP_TRYING), "Urgency": "high", "User-Agent": "RoomWatch",
            }, data=encrypt(message, unb64(phone["p256dh"]), unb64(phone["auth"])))
            with urllib.request.urlopen(request, timeout=15):
                return "done"
        except urllib.error.HTTPError as error:
            if error.code in (404, 410):
                return "gone"
            self.log(f"alert: the service answered {error.code} {error.read(200)!r}")
            return "later" if error.code == 429 or error.code >= 500 else "done"
        except OSError:
            return "later"
        except Exception as error:  # one bad phone must not stop the others
            self.log(f"alert: {error!r}")
            return "done"
