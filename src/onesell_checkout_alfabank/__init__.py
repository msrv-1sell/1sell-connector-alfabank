"""Alfa-Bank RBS acquiring through checkout-adapter/v1 on an isolated bench."""

from decimal import Decimal
from hashlib import sha256
from http.client import HTTPConnection, HTTPException
import json
import os
import re
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import UUID

OFFICIAL_FORM_HOST = "alfa.rbsuat.com"
LOOPBACK = "127.0.0.1"
PORT = 8414
PATHS = {
    "register": "/payment/rest/register.do",
    "status": "/payment/rest/getOrderStatusExtended.do",
    "refund": "/payment/rest/refund.do",
}
GATEWAY_RUB = {"643", "810"}
MAX_MINOR = 999_999_999_999
MAX_RESPONSE = 1_048_576
LOGIN = re.compile(r"[A-Za-z0-9._-]{1,30}")
REFERRAL = re.compile(r"[0-9]{12}")
MONEY_DECIMAL = re.compile(r"(?:0|[1-9][0-9]{0,9})\.[0-9]{2}")
UNSIGNED = re.compile(r"(?:0|[1-9][0-9]{0,11})")


class ProviderError(Exception):
    """The bank reply cannot support a checkout state."""


def _operation_ref(context, order_id, operation_id, purpose, length):
    if not isinstance(order_id, str) or not order_id or len(order_id) > 256:
        raise ValueError("payment_order_invalid")
    bound = [purpose, context["tenant_id"], context["profile_id"], context["profile_version"],
             order_id, str(UUID(operation_id))]
    data = json.dumps(bound, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    return sha256(data).hexdigest()[:length]


def _provider_id(value):
    if not isinstance(value, str) or len(value) != 36:
        raise ValueError("payment_provider_id_invalid")
    result = str(UUID(value))
    if result != value.lower():
        raise ValueError("payment_provider_id_invalid")
    return result


def _minor(request):
    money = request["money"]
    value = money["minor_units"]
    if money["currency"] != "RUB" or type(value) is not int or not 1 <= value <= MAX_MINOR:
        raise ValueError("payment_amount_invalid")
    return value


def _provider_minor(value):
    if isinstance(value, str) and UNSIGNED.fullmatch(value):
        value = int(value)
    if type(value) is not int or not 0 <= value <= MAX_MINOR:
        raise ProviderError("payment_provider_amount_invalid")
    return value


def _zero(value):
    return type(value) is int and value == 0 or value == "0"


def _url(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 512 or any(
        c.isspace() or ord(c) < 32 or c == "\\" for c in value
    ):
        raise ValueError("payment_url_invalid")
    url = urlsplit(value)
    if (url.scheme != "https" or not url.hostname or url.username is not None
            or url.password is not None or url.port not in (443, None) or url.fragment):
        raise ValueError("payment_url_invalid")
    return url


def _form_url(value, provider_id):
    url = _url(value)
    query = parse_qs(url.query, keep_blank_values=True, max_num_fields=16)
    if (url.hostname != OFFICIAL_FORM_HOST or not url.path.startswith("/payment/merchants/")
            or not url.path.endswith(".html") or query.get("mdOrder") != [provider_id]
            or query.keys() - {"mdOrder", "lang"}):
        raise ValueError("payment_provider_form_mismatch")
    return value


def _json_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ProviderError("payment_provider_json_duplicate")
        value[key] = item
    return value


def _outcome(request, state="unknown", external_id=None, redirect_url=None):
    out = {"status": state, "money": request["money"]}
    if external_id is not None:
        out["external_id"] = external_id
    if redirect_url is not None:
        out["redirect_url"] = redirect_url
    return out


class AlfaBankCheckout:
    def manifest(self):
        return {
            "contract": "checkout-adapter/v1", "kind": "payment", "adapter_id": "alfabank",
            "adapter_version": "0.1.0", "title": "Альфа-Банк", "mode": "test",
            "countries": ["RU"], "currencies": ["RUB"],
            "methods": [{"id": "card", "title": "Банковская карта"}],
            "capabilities": ["payment.minor-units", "payment.start", "payment.lookup",
                             "payment.refund", "payment.partial-refund"],
            "fields": [{"id": "api-login", "title": "Тестовый API-логин", "type": "secret", "required": True},
                       {"id": "api-password", "title": "Тестовый API-пароль", "type": "secret", "required": True}],
            "redirect_hosts": [OFFICIAL_FORM_HOST],
        }

    @staticmethod
    def _credentials(context):
        if context["country"] != "RU" or context["currency"] != "RUB":
            raise ValueError("payment_profile_scope_invalid")
        if os.getenv("ONESELL_ALFABANK_REHEARSAL") != "1":
            raise ValueError("payment_rehearsal_required")
        login = context["secrets"].get("api-login")
        password = context["secrets"].get("api-password")
        if (not isinstance(login, str) or not LOGIN.fullmatch(login) or not isinstance(password, str)
                or not 1 <= len(password) <= 30 or not password.isprintable()):
            raise ValueError("payment_profile_secret_invalid")
        return {"userName": login, "password": password}

    def check(self, context):
        self._credentials(context)
        return "format_only"

    def _post(self, context, method, params):
        form = urlencode({**self._credentials(context), **params}).encode("ascii")
        connection = HTTPConnection(LOOPBACK, PORT, timeout=5)
        try:
            connection.request("POST", PATHS[method], body=form, headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
            })
            response = connection.getresponse()
            if response.status != 200 or response.headers.get_content_type() != "application/json":
                raise ProviderError("payment_provider_unavailable")
            body = response.read(MAX_RESPONSE + 1)
        except (OSError, HTTPException):
            raise ProviderError("payment_provider_unavailable") from None
        finally:
            connection.close()
        if len(body) > MAX_RESPONSE:
            raise ProviderError("payment_provider_response_too_large")
        value = json.loads(body, object_pairs_hook=_json_object)
        if not isinstance(value, dict):
            raise ProviderError("payment_provider_response_invalid")
        return value

    def _status(self, context, order, original, external_id=None):
        selector = {"orderId": external_id} if external_id is not None else {"orderNumber": order}
        status = self._post(context, "status", selector)
        if not _zero(status.get("errorCode", 0)) or status.get("orderNumber") != order:
            raise ProviderError("payment_provider_scope_mismatch")
        attributes = status.get("attributes")
        if not isinstance(attributes, list) or not all(isinstance(item, dict) for item in attributes):
            raise ProviderError("payment_provider_scope_mismatch")
        identity = [item.get("value") for item in attributes if item.get("name") == "mdOrder"]
        if len(identity) != 1:
            raise ProviderError("payment_provider_scope_mismatch")
        identity = _provider_id(identity[0])
        currency = status.get("currency", "810")
        if (external_id is not None and external_id != identity
                or str(currency) not in GATEWAY_RUB or _provider_minor(status.get("amount")) != original):
            raise ProviderError("payment_provider_scope_mismatch")
        return status, identity

    def start_payment(self, context, request):
        if request.get("method_id") != "card":
            raise ValueError("payment_method_unsupported")
        if request.get("external_id") is not None:
            return self.lookup_payment(context, request)
        charge = _minor(request)
        order = _operation_ref(context, request["order_id"], request["operation_id"], "payment", 32)
        url = request.get("return_url")
        _url(url)
        try:
            reply = self._post(context, "register", {"orderNumber": order, "amount": charge,
                                                    "currency": "643", "returnUrl": url})
            if _zero(reply.get("errorCode", 0)):
                identity = _provider_id(reply.get("orderId"))
                redirect = _form_url(reply.get("formUrl"), identity)
                status, _ = self._status(context, order, charge, identity)
                if _provider_minor(status.get("orderStatus")) in {0, 1, 5}:
                    return _outcome(request, "pending", identity, redirect)
        except (ProviderError, ValueError):
            return _outcome(request)
        return _outcome(request)

    def lookup_payment(self, context, request):
        if request.get("method_id") != "card":
            raise ValueError("payment_method_unsupported")
        external = request.get("external_id")
        if external is not None:
            external = _provider_id(external)
        charge = _minor(request)
        order = _operation_ref(context, request["order_id"], request["operation_id"], "payment", 32)
        try:
            state, identity = self._status(context, order, charge, external)
            code = _provider_minor(state.get("orderStatus"))
            if code in {0, 1, 5}:
                return _outcome(request, "pending", identity)
            if code == 3 or code == 6 and state.get("actionCode") in (-2007, "-2007"):
                return _outcome(request, "cancelled", identity)
            if code == 6:
                return _outcome(request, "failed", identity)
            if code == 2 and _zero(state.get("actionCode")) and state.get("paymentWay") == "CARD":
                funds = state.get("paymentAmountInfo")
                if (isinstance(funds, dict) and funds.get("paymentState") == "DEPOSITED"
                        and _provider_minor(funds.get("depositedAmount")) == charge
                        and _provider_minor(funds.get("refundedAmount")) == 0):
                    return _outcome(request, "succeeded", identity)
        except (ProviderError, ValueError):
            return _outcome(request)
        return _outcome(request)

    def _refund_status(self, context, request):
        amount = request["payment_amount"]
        if not isinstance(amount, str) or not MONEY_DECIMAL.fullmatch(amount):
            raise ValueError("refund_payment_amount_invalid")
        original = int(Decimal(amount) * 100)
        charge = _minor(request)
        if charge > original or original > MAX_MINOR:
            raise ValueError("refund_payment_amount_invalid")
        order = _operation_ref(context, request["order_id"], request["payment_operation_id"], "payment", 32)
        intent = _operation_ref(context, request["order_id"], request["operation_id"], "refund", 30)
        payment_id = _provider_id(request["payment_external_id"])
        external = request.get("external_id")
        if external is not None and external != intent:
            raise ProviderError("refund_provider_scope_mismatch")
        state, _ = self._status(context, order, original, payment_id)
        code = _provider_minor(state.get("orderStatus"))
        funds = state.get("paymentAmountInfo")
        if code not in {2, 4} or state.get("paymentWay") != "CARD" or not isinstance(funds, dict):
            raise ProviderError("refund_provider_scope_mismatch")
        deposited = _provider_minor(funds.get("depositedAmount"))
        refunded = _provider_minor(funds.get("refundedAmount"))
        if deposited + refunded != original or (code == 2 and funds.get("paymentState") != "DEPOSITED"):
            raise ProviderError("refund_provider_amount_mismatch")
        history = state.get("refunds", [])
        if not isinstance(history, list) or not all(isinstance(row, dict) for row in history):
            raise ProviderError("refund_provider_history_invalid")
        matches = [row for row in history if row.get("externalRefundId") == intent]
        if len(matches) > 1:
            raise ProviderError("refund_provider_history_invalid")
        observed = None
        if matches:
            row = matches[0]
            reference = row.get("referenceNumber")
            if (_zero(row.get("actionCode")) and isinstance(reference, str) and REFERRAL.fullmatch(reference)
                    and _provider_minor(row.get("amount")) == charge and refunded >= charge):
                observed = _outcome(request, "succeeded", intent)
            else:
                raise ProviderError("refund_provider_proof_unavailable")
        # A fresh write requires a complete, settled history. Reconciliation of a
        # known intent can still return its exact positive proof.
        references = [row.get("externalRefundId") for row in history]
        history_complete = (
            all(isinstance(ref, str) and re.fullmatch(r"[a-z0-9]{1,30}", ref) for ref in references)
            and len(set(references)) == len(references)
            and all(_zero(row.get("actionCode")) and isinstance(row.get("referenceNumber"), str)
                    and REFERRAL.fullmatch(row["referenceNumber"]) for row in history)
            and sum(_provider_minor(row.get("amount")) for row in history) == refunded
        )
        return observed, payment_id, intent, deposited, charge, history_complete

    def lookup_refund(self, context, request):
        try:
            observed, *_ = self._refund_status(context, request)
            return observed or _outcome(request)
        except (ProviderError, ValueError):
            return _outcome(request)

    def start_refund(self, context, request):
        try:
            observed, payment_id, intent, deposited, charge, history_complete = self._refund_status(context, request)
            if observed is not None:
                return observed
            if request.get("external_id") is not None or deposited < charge or not history_complete:
                return _outcome(request)
            try:
                self._post(context, "refund", {"orderId": payment_id, "amount": charge,
                                              "expectedDepositedAmount": deposited, "externalRefundId": intent})
            except (ProviderError, ValueError):
                return _outcome(request)
            return self.lookup_refund(context, request)
        except (ProviderError, ValueError):
            return _outcome(request)


def factory():
    return AlfaBankCheckout()
