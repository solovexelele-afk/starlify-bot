"""Один раз: python gen_vapid.py  -> печатает две строки для переменных окружения Render. Приватный ключ никому не показывай."""
import base64
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives import serialization as s
k = ec.generate_private_key(ec.SECP256R1())
pub = k.public_key().public_bytes(s.Encoding.X962, s.PublicFormat.UncompressedPoint)
priv = k.private_numbers().private_value.to_bytes(32, 'big')
b = lambda x: base64.urlsafe_b64encode(x).rstrip(b'=').decode()
print('VAPID_PUBLIC=' + b(pub))
print('VAPID_PRIVATE=' + b(priv))
