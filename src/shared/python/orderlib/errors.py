"""Custom errors. Step Functions matches them by class name in Retry/Catch."""


class TemporaryPaymentError(Exception):
    """The payment provider is temporarily unavailable. Safe to retry."""


class PermanentPaymentError(Exception):
    """The payment was declined. Retrying will not help."""


class InsufficientStockError(Exception):
    """Stock ran out between the availability check and the inventory update."""


class NotificationError(Exception):
    """The customer notification could not be delivered."""


class OrderStateError(Exception):
    """The order record is not in the state this step expects."""
