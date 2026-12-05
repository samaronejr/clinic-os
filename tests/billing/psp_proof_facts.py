"""One set of synthetic payment facts for the public oracle and its workload."""

from uuid import UUID

from apps.billing.psp_contracts import PaymentRequest, PaymentStatus

KEY = UUID("10000000-0000-0000-0000-000000000057")
TARGET = UUID("20000000-0000-0000-0000-000000000057")
SECRET = b"synthetic-psp-fixture-authentication"
REQUEST = PaymentRequest(KEY, "charge", TARGET, "pix", 10000)
PAID = PaymentStatus("fixture-psp-57", "settled", 10000, "BRL", 2, 100)
