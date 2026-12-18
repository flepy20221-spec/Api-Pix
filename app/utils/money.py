"""Uma única representação de reais em todas as etapas do pagamento."""
import re
from decimal import Decimal


def normalize_amount(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,8}(?:\.[0-9]{1,2})?", value):
        raise ValueError("Use um valor em reais com até oito dígitos inteiros e duas casas decimais.")
    amount = Decimal(value)
    if amount <= 0:
        raise ValueError("O valor do Pix deve ser positivo.")
    return format(amount, ".2f")
