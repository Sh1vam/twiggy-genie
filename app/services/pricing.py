from __future__ import annotations

import math

from ..config import settings


def delivery_fee(subtotal_inr: int, distance_km: float) -> int:
    if subtotal_inr >= settings.free_delivery_above_inr:
        return 0
    extra_km = math.ceil(max(distance_km - 1.0, 0.0))  # first km is included
    return min(settings.delivery_cap_inr, settings.delivery_base_inr + settings.delivery_per_km_inr * extra_km)


def breakdown(subtotal_inr: int, distance_km: float) -> dict:
    if not settings.fees_enabled:
        return dict(subtotal_inr=subtotal_inr, delivery_fee_inr=0, platform_fee_inr=0, taxes_inr=0, total_inr=subtotal_inr)
    fee = delivery_fee(subtotal_inr, distance_km)
    taxes = int(round(subtotal_inr * settings.gst_rate))
    return dict(subtotal_inr=subtotal_inr, delivery_fee_inr=fee, platform_fee_inr=settings.platform_fee_inr,
                taxes_inr=taxes, total_inr=subtotal_inr + fee + settings.platform_fee_inr + taxes)
