"""A new key pair for phone notifications, printed once. Put both in the server's settings; never in the code."""
import base64

from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

if __name__ == "__main__":
    key = ec.generate_private_key(ec.SECP256R1())
    text = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()
    print("VAPID_PUBLIC_KEY=" + text(key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)))
    print("VAPID_PRIVATE_KEY=" + text(key.private_numbers().private_value.to_bytes(32, "big")))
