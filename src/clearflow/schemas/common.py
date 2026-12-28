from __future__ import annotations

from decimal import Decimal
from typing import Annotated

from pydantic import Field

Money = Annotated[Decimal, Field(gt=0, max_digits=20, decimal_places=4)]
Rate = Annotated[Decimal, Field(gt=0, max_digits=24, decimal_places=8)]
