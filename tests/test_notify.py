import base64
import hashlib
import hmac
import urllib.parse
import unittest

from binance_and_crypto_payment import CryptoPaymentNotify, CryptoPaymentException, StatusCode
from binance_and_crypto_payment.utils import php_http_build_query

# Dummy test credentials (not real keys)
PUB = "test_public_key_0123456789abcdef"
SEC = "test_secret_key_fedcba9876543210"


class FakeRequest:
    """Django-like request."""
    def __init__(self, post, headers=None):
        self.POST = post
        self.headers = headers or {}


def sign(fields, secret, public):
    data = {k: "" for k in CryptoPaymentNotify.REQUIRED_FIELDS}
    data.update(fields)
    qs = urllib.parse.urlencode(php_http_build_query(dict(sorted(data.items()))))
    sig = hmac.new(secret.encode(), qs.encode(), hashlib.sha256).hexdigest()
    return "Bearer " + base64.b64encode(f"{public}:{sig}".encode()).decode()


def forged_empty_key_request(fields):
    """The attack from the report: HMAC with an empty key, empty public key."""
    s = urllib.parse.urlencode(sorted((k, v) for k, v in fields.items() if v))
    sig = hmac.new(b"", s.encode(), hashlib.sha256).hexdigest()
    auth = base64.b64encode(f":{sig}".encode()).decode()
    return FakeRequest(dict(fields), {"Authorization": "Bearer " + auth})


PAID = {"order_id": "10", "transaction_id": "FORGED-10", "status_code": "200",
        "coin_rcv_amnt": "1", "confirm_rcv_amnt": "99999"}
CANCEL = {"order_id": "11", "transaction_id": "X", "status_code": "20000"}


class EmptyKeyVulnerability(unittest.TestCase):
    def assertRejected(self, notify, req, code=StatusCode.AUTH_ERROR):
        with self.assertRaises(CryptoPaymentException) as cm:
            notify.process(req)
        self.assertEqual(cm.exception.code, code)
        return cm.exception

    def test_forged_paid_callback_rejected_when_keys_empty(self):
        e = self.assertRejected(CryptoPaymentNotify("", ""), forged_empty_key_request(PAID))
        self.assertIn("not configured", e.message)

    def test_forged_cancel_callback_rejected_when_keys_empty(self):
        self.assertRejected(CryptoPaymentNotify("", ""), forged_empty_key_request(CANCEL))

    def test_none_keys_rejected(self):
        self.assertRejected(CryptoPaymentNotify(None, None), forged_empty_key_request(PAID))

    def test_whitespace_partial_and_placeholder_keys_rejected(self):
        for pub, sec in [("  ", "  "), (PUB, ""), ("", SEC),
                         ("your_public_key", "your_secret_key")]:
            self.assertRejected(CryptoPaymentNotify(pub, sec), forged_empty_key_request(PAID))

    def test_empty_key_signature_rejected_when_keys_configured(self):
        self.assertRejected(CryptoPaymentNotify(PUB, SEC), forged_empty_key_request(PAID))

    def test_full_field_empty_key_forgery_rejected(self):
        req = FakeRequest(dict(PAID), {"Authorization": sign(PAID, "", "")})
        self.assertRejected(CryptoPaymentNotify("", ""), req)


class Verification(unittest.TestCase):
    def setUp(self):
        self.notify = CryptoPaymentNotify(PUB, SEC)

    def test_valid_paid_callback(self):
        req = FakeRequest(dict(PAID), {"Authorization": sign(PAID, SEC, PUB)})
        r = self.notify.process(req)
        self.assertEqual(r["type"], "success")
        self.assertEqual(r["data"]["order_id"], "10")

    def test_valid_cancel_callback(self):
        req = FakeRequest(dict(CANCEL), {"Authorization": sign(CANCEL, SEC, PUB)})
        self.assertEqual(self.notify.process(req)["type"], "cancelled")

    def test_authstr_fallback(self):
        post = dict(PAID, authStr=sign(PAID, SEC, PUB)[7:])
        self.assertEqual(self.notify.process(FakeRequest(post))["type"], "success")

    def test_wrong_secret(self):
        req = FakeRequest(dict(PAID), {"Authorization": sign(PAID, "wrong", PUB)})
        with self.assertRaises(CryptoPaymentException):
            self.notify.process(req)

    def test_wrong_public_key(self):
        req = FakeRequest(dict(PAID), {"Authorization": sign(PAID, SEC, "other")})
        with self.assertRaises(CryptoPaymentException):
            self.notify.process(req)

    def test_tampered_amount(self):
        req = FakeRequest(dict(PAID, confirm_rcv_amnt="1"), {"Authorization": sign(PAID, SEC, PUB)})
        with self.assertRaises(CryptoPaymentException):
            self.notify.process(req)

    def test_malformed_auth(self):
        for h in ["Bearer !!!", "Bearer " + base64.b64encode(b"nocolon").decode(),
                  "Bearer " + base64.b64encode(f"{PUB}:".encode()).decode()]:
            with self.assertRaises(CryptoPaymentException):
                self.notify.process(FakeRequest(dict(PAID), {"Authorization": h}))

    def test_missing_auth(self):
        with self.assertRaises(CryptoPaymentException) as cm:
            self.notify.process(FakeRequest(dict(PAID)))
        self.assertEqual(cm.exception.code, StatusCode.AUTH_ERROR)

    def test_order_validator_rejects_foreign_order(self):
        req = FakeRequest(dict(PAID), {"Authorization": sign(PAID, SEC, PUB)})
        with self.assertRaises(CryptoPaymentException) as cm:
            self.notify.process(req, order_validator=lambda d: False)
        self.assertEqual(cm.exception.code, StatusCode.ORDER_NOT_FOUND)
        self.assertEqual(self.notify.process(req, order_validator=lambda d: True)["type"], "success")

    def test_process_data_for_fastapi(self):
        r = self.notify.process_data({"authorization": sign(PAID, SEC, PUB)}, dict(PAID))
        self.assertEqual(r["type"], "success")


class PaymentRequestKeys(unittest.TestCase):
    def test_payment_refuses_empty_keys(self):
        from binance_and_crypto_payment import CryptoPaymentClient
        with self.assertRaises(ValueError):
            CryptoPaymentClient("", "").payment("1", 10, data={
                "redirect_url": "x", "notify_url": "x", "cancel_url": "x"})

    def test_payment_surfaces_api_validation_error(self):
        from unittest import mock
        from binance_and_crypto_payment import CryptoPaymentClient
        resp = mock.Mock(status_code=422)
        resp.json.return_value = {"errors": {"notify_url": ["The notify url must be a public website address"]}}
        with mock.patch("binance_and_crypto_payment.request.requests.post", return_value=resp):
            r = CryptoPaymentClient(PUB, SEC).payment("1", 10, data={
                "redirect_url": "x", "notify_url": "x", "cancel_url": "x"})
        self.assertFalse(r["status"])
        self.assertEqual(r["message"], "The notify url must be a public website address")
        self.assertEqual(r["http_status"], 422)
        self.assertIn("notify_url", r["errors"])


if __name__ == "__main__":
    unittest.main()
