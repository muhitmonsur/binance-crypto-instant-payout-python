import base64
import binascii
import hashlib
import hmac
import urllib.parse

from .utils import php_http_build_query, key_is_set
from .exceptions import CryptoPaymentException
from .constants import StatusCode


class CryptoPaymentNotify:
    """
    Verifies a PayerURL payment callback (notify_url).

    Order of checks:
      1. Both API keys must be configured. While either key is empty (or a
         sample placeholder), EVERY callback is rejected. This stops anyone
         from forging a callback signed with an empty key.
      2. Authorization: Bearer base64(public_key:signature) must be well formed.
      3. The public key must match (constant-time compare).
      4. The HMAC-SHA256 signature must match (constant-time compare).
      5. Only then are the fields and status code read.

    Optional ``order_validator(data) -> bool``: when given, it is called after
    the signature check and must return True only if the order exists and was
    placed with PayerURL. Otherwise the callback is rejected with 2051.
    """

    REQUIRED_FIELDS = [
        "order_id", "ext_transaction_id", "transaction_id", "status_code",
        "note", "confirm_rcv_amnt", "confirm_rcv_amnt_curr",
        "coin_rcv_amnt", "coin_rcv_amnt_curr", "txn_time"
    ]

    def __init__(self, public_key, secret_key, order_validator=None):
        self.public_key = str(public_key or "").strip()
        self.secret_key = str(secret_key or "").strip()
        self.order_validator = order_validator

    def process(self, request, order_validator=None):
        """
        Verify a callback from a Django (request.POST) or Flask (request.form)
        request. For FastAPI / Starlette use ``process_data`` with
        ``await request.form()``.
        """
        return self.process_data(
            self._get_headers(request),
            self._get_post(request),
            order_validator=order_validator,
        )

    def process_data(self, headers, post, order_validator=None):
        """
        Verify a callback from its headers mapping and form-data mapping.
        Works with any framework.
        """
        headers = headers if headers is not None else {}
        post = post if post is not None else {}

        # 1. Reject everything until both credentials are configured
        self._ensure_configured()

        # 2-3. Authorization header + public key
        public_key, signature = self._decode_auth(headers, post)
        self._validate_public_key(public_key)

        # 4. Signature over the raw fields, before any value is trusted
        data = self._extract_data(post)
        self._verify_signature(data, signature)

        # 5. Fields + status
        self._validate_required(data)
        data["status_code"] = self._parse_status_code(data["status_code"])
        status_type = self._validate_status(data)

        # 6. Order must belong to this gateway (optional, merchant supplied)
        validator = order_validator or self.order_validator
        if validator is not None and not validator(data):
            raise CryptoPaymentException(
                "Order not found or not placed with PayerURL",
                StatusCode.ORDER_NOT_FOUND
            )

        return {
            "status": True,
            "type": status_type,  # success / cancelled
            "data": data
        }

    # ---------------- PRIVATE ---------------- #

    def _ensure_configured(self):
        if not key_is_set(self.public_key) or not key_is_set(self.secret_key):
            raise CryptoPaymentException(
                "Gateway not configured: PayerURL public key and secret key must be set",
                StatusCode.AUTH_ERROR,
                http_status=403
            )

    @staticmethod
    def _get_post(request):
        post = getattr(request, "POST", None)  # Django
        if post is None:
            post = getattr(request, "form", None)  # Flask / Werkzeug
        if post is None or callable(post):
            raise TypeError(
                "Unsupported request object. For FastAPI / Starlette call "
                "notify.process_data(request.headers, await request.form())"
            )
        return post

    @staticmethod
    def _get_headers(request):
        headers = getattr(request, "headers", None)
        return headers if headers is not None else {}

    @staticmethod
    def _get_header(headers, name):
        value = headers.get(name)
        if value is None and isinstance(headers, dict):
            # plain dicts are case sensitive
            for k, v in headers.items():
                if str(k).lower() == name.lower():
                    value = v
                    break
        return str(value or "")

    def _decode_auth(self, headers, post):
        auth_header = self._get_header(headers, "Authorization").strip()

        if auth_header:
            if auth_header[:7].lower() == "bearer ":
                auth_header = auth_header[7:]
            auth_str = auth_header.strip()
        else:
            auth_str = str(post.get("authStr", "") or "").strip()

        if not auth_str:
            raise CryptoPaymentException(
                "authStr not found",
                StatusCode.AUTH_ERROR,
                http_status=403
            )

        try:
            decoded = base64.b64decode(auth_str, validate=True).decode("utf-8")
        except (binascii.Error, ValueError, UnicodeDecodeError):
            raise CryptoPaymentException(
                "Invalid authorization format",
                StatusCode.AUTH_FORMAT_ERROR,
                http_status=403
            )

        if ":" not in decoded:
            raise CryptoPaymentException(
                "Invalid authorization format",
                StatusCode.AUTH_FORMAT_ERROR,
                http_status=403
            )

        public_key, signature = decoded.split(":", 1)
        public_key, signature = public_key.strip(), signature.strip()

        if not public_key or not signature:
            raise CryptoPaymentException(
                "Credentials no match",
                StatusCode.AUTH_ERROR,
                http_status=403
            )

        return public_key, signature

    def _validate_public_key(self, key):
        if not hmac.compare_digest(key.encode(), self.public_key.encode()):
            raise CryptoPaymentException(
                "Public key mismatch",
                StatusCode.AUTH_ERROR,
                http_status=403
            )

    def _extract_data(self, post):
        return {key: str(post.get(key, "") or "") for key in self.REQUIRED_FIELDS}

    def _verify_signature(self, data, signature_received):
        sorted_data = dict(sorted(data.items()))
        flat = php_http_build_query(sorted_data)
        query_string = urllib.parse.urlencode(flat)

        correct_signature = hmac.new(
            self.secret_key.encode(),
            query_string.encode(),
            hashlib.sha256
        ).hexdigest()

        if not hmac.compare_digest(correct_signature.encode(), signature_received.encode()):
            raise CryptoPaymentException(
                "Signature not matched",
                StatusCode.AUTH_ERROR,
                http_status=403
            )

    @staticmethod
    def _validate_required(data):
        if not data.get("transaction_id", "").strip():
            raise CryptoPaymentException(
                "Transaction ID not found",
                StatusCode.VALIDATION_ERROR
            )
        if not data.get("order_id", "").strip():
            raise CryptoPaymentException(
                "Order ID not found",
                StatusCode.VALIDATION_ERROR
            )

    @staticmethod
    def _parse_status_code(value):
        try:
            return int(value)
        except (TypeError, ValueError):
            raise CryptoPaymentException(
                "Invalid status code",
                StatusCode.INVALID_STATUS
            )

    @staticmethod
    def _validate_status(data):
        # Cancelled payment
        if data.get("status_code") == StatusCode.ORDER_CANCELLED:  # 20000
            return "cancelled"

        # Successful payment
        if data.get("status_code") == StatusCode.STATUS_CODE_OK:  # 200
            return "success"

        raise CryptoPaymentException(
            "Order not complete",
            StatusCode.VALIDATION_ERROR
        )
