"""CNY volume pricing shared by previews, product drafts and exports."""

from decimal import Decimal, DecimalException, ROUND_FLOOR, ROUND_HALF_UP, localcontext

from pydantic import BaseModel


UNIT_COST = Decimal("0.005714")
TARGET_MARGIN = Decimal("0.84")
MIN_PRICE = Decimal("0.99")
CENT = Decimal("0.01")
# The existing JSON/TypeScript price contract represents cents using numbers.
MAX_PRICE = Decimal("90071992547409.91")


class ProductPricing(BaseModel):
    currency: str = "CNY"
    volume_cm3: str
    production_cost: str
    production_cost_display: str
    raw_price: str
    rounded_price: str
    final_price: str
    actual_margin: str


def adjust_price(raw_price: Decimal) -> Decimal:
    if not raw_price.is_finite() or raw_price < 0 or raw_price > MAX_PRICE:
        raise ValueError("理论售价超出可支持的金额范围")
    rounded = raw_price.quantize(CENT, rounding=ROUND_HALF_UP)
    integer = rounded.to_integral_value(rounding=ROUND_FLOOR)
    return max(MIN_PRICE, integer + (MIN_PRICE if rounded - integer > Decimal("0.20") else -CENT))


def calculate_product_pricing(dimensions_mm: tuple) -> ProductPricing | None:
    """Missing axes leave a draft unpriced; every supplied axis must be valid."""
    if len(dimensions_mm) != 3:
        raise ValueError("必须提供长、宽、高三个尺寸（mm）")
    dimensions: list[Decimal] = []
    for value in dimensions_mm:
        if value is None:
            continue
        try:
            dimension = Decimal(str(value))
        except (DecimalException, ValueError) as error:
            raise ValueError("长宽高必须为有限正数（mm）") from error
        if not dimension.is_finite() or dimension <= 0:
            raise ValueError("长宽高必须为有限正数（mm）")
        dimensions.append(dimension)
    if len(dimensions) != 3:
        return None
    try:
        with localcontext() as context:
            context.prec = max(80, sum(len(value.as_tuple().digits) for value in dimensions) + 32)
            volume = dimensions[0] * dimensions[1] * dimensions[2] / Decimal("1000")
            cost = volume * UNIT_COST
            raw_price = cost / (Decimal("1") - TARGET_MARGIN)
            final_price = adjust_price(raw_price)
            # Reject amounts that the legacy numeric SKU contract cannot round-trip.
            if Decimal(str(float(final_price))) != final_price:
                raise ValueError("售价超出可支持的金额精度")
            actual_margin = (final_price - cost) / final_price * Decimal("100")
            return ProductPricing(
                volume_cm3=format(volume.normalize(), "f"),
                production_cost=format(cost.normalize(), "f"),
                production_cost_display=format(cost.quantize(CENT, rounding=ROUND_HALF_UP), ".2f"),
                raw_price=format(raw_price.normalize(), "f"),
                rounded_price=format(raw_price.quantize(CENT, rounding=ROUND_HALF_UP), ".2f"),
                final_price=format(final_price, ".2f"),
                actual_margin=format(actual_margin.quantize(CENT, rounding=ROUND_HALF_UP), ".2f"),
            )
    except DecimalException as error:
        raise ValueError("尺寸或计算金额超出可支持的范围") from error
