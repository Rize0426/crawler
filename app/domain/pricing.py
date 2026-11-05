"""Volume pricing shared by domestic/overseas previews, drafts and exports."""

from decimal import Decimal, DecimalException, ROUND_FLOOR, ROUND_HALF_UP, localcontext
from typing import Literal

from pydantic import BaseModel


UNIT_COST = Decimal("0.005714")
TARGET_MARGIN = Decimal("0.84")
MIN_PRICE = Decimal("0.99")
CENT = Decimal("0.01")
# The existing JSON/TypeScript price contract represents cents using numbers.
MAX_PRICE = Decimal("90071992547409.91")


def uses_formula_pricing(form: dict, skus: list) -> bool:
    """Explicit choice wins; ordinary imports keep their supplied SKU prices."""
    choice = form.get("price_mode")
    if choice in {"custom", "formula"}:
        return choice == "formula"
    if form.get("publication_template") == "amazon-us-v1" or form.get("product_processing_profile") == "amazon-us-v1":
        return False
    if form.get("product_processing_profile") == "miaoshou-v1":
        return True
    if form.get("publication_template") == "miaoshou-crossborder-v1":
        return "pricing" in form or all(sku.price.value is None for sku in skus)
    return False


class PricingSettings(BaseModel):
    mode: Literal["domestic", "overseas"] = "domestic"
    currency: Literal["CNY", "USD"] = "CNY"
    target_margin: Decimal | None = None
    exchange_rate: Decimal = Decimal("6.6644")
    discount: Decimal = Decimal("1")


class ProductPricing(BaseModel):
    currency: str = "CNY"
    mode: str = "domestic"
    target_margin: str = "84.00"
    exchange_rate: str = "6.6644"
    usd_price: str | None = None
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


def calculate_product_pricing(dimensions_mm: tuple, settings: PricingSettings | dict | None = None) -> ProductPricing | None:
    """Missing axes leave a draft unpriced; every supplied axis must be valid."""
    settings = PricingSettings.model_validate(settings or {})
    margin = settings.target_margin if settings.target_margin is not None else (
        Decimal("0.9656") if settings.mode == "overseas" else TARGET_MARGIN
    )
    if not margin.is_finite() or not 0 <= margin < 1:
        raise ValueError("目标毛利率必须大于等于 0 且小于 100%")
    if not settings.exchange_rate.is_finite() or settings.exchange_rate <= 0:
        raise ValueError("汇率必须为有限正数")
    if not settings.discount.is_finite() or not 0 < settings.discount <= 1:
        raise ValueError("折扣必须大于 0 且不超过 1")
    if settings.mode == "domestic" and settings.currency != "CNY":
        raise ValueError("国内定价使用 CNY")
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
            raw_price = cost / (Decimal("1") - margin) * settings.discount
            usd_price = None
            if settings.mode == "overseas":
                raw_usd = raw_price / settings.exchange_rate
                usd_price = adjust_price(raw_usd)
                raw_price = raw_usd if settings.currency == "USD" else usd_price * settings.exchange_rate
            final_price = adjust_price(raw_price)
            # Reject amounts that the legacy numeric SKU contract cannot round-trip.
            if Decimal(str(float(final_price))) != final_price:
                raise ValueError("售价超出可支持的金额精度")
            revenue_cny = final_price * settings.exchange_rate if settings.currency == "USD" else final_price
            actual_margin = (revenue_cny - cost) / revenue_cny * Decimal("100")
            return ProductPricing(
                currency=settings.currency, mode=settings.mode,
                target_margin=format(margin * 100, ".2f"),
                exchange_rate=format(settings.exchange_rate, "f"),
                usd_price=format(usd_price, ".2f") if usd_price is not None else None,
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
