"""The input contract, shared by training and serving. Month lists run from newest to oldest."""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

MONTHS = 6
ROW_WIDTH = 1 + 3 * MONTHS

Money = Annotated[float, Field(ge=-1e8, le=1e8, allow_inf_nan=False)]
Payment = Annotated[float, Field(ge=0, le=1e8, allow_inf_nan=False)]
PayStatus = Annotated[int, Field(ge=-2, le=9)]  # months late; 0 and below = not late


class Features(BaseModel):
    model_config = ConfigDict(extra="forbid")

    credit_limit: Annotated[float, Field(gt=0, le=1e8, allow_inf_nan=False)]
    pay_status: Annotated[list[PayStatus], Field(min_length=MONTHS, max_length=MONTHS)]
    bill_amounts: Annotated[list[Money], Field(min_length=MONTHS, max_length=MONTHS)]
    payment_amounts: Annotated[list[Payment], Field(min_length=MONTHS, max_length=MONTHS)]

    def to_row(self) -> list[float]:
        return [self.credit_limit, *self.pay_status, *self.bill_amounts, *self.payment_amounts]

    @classmethod
    def from_row(cls, row: list[float]) -> "Features":
        return cls(
            credit_limit=row[0],
            pay_status=[int(value) for value in row[1:7]],
            bill_amounts=row[7:13],
            payment_amounts=row[13:19],
        )
