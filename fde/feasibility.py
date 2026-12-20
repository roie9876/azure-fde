"""Optional regional checks for the resources in the reviewed starter templates."""

import asyncio
import csv
import json
import os
import re
from collections import Counter
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_HALF_UP, localcontext
from typing import NamedTuple
from uuid import UUID

import httpx

from .constraints import capacity_bound
from .runtime import now


REGIONS = "https://learn.microsoft.com/en-us/azure/reliability/regions-list"
PRICES = "https://prices.azure.com/api/retail/prices"


class Meter(NamedTuple):
    service: str
    product: str
    sku: str
    name: str
    unit: str
    basis: str


METERS = {
    "azurerm_service_plan": Meter("Azure App Service", "Azure App Service Premium v3 Plan - Linux", "P1 v3",
                                 "P1 v3 App", "1 Hour", "730 hours per Linux P1v3 worker"),
    "azurerm_servicebus_namespace": Meter("Service Bus", "Service Bus", "Premium", "Premium Messaging Unit",
                                         "1/Hour", "730 hours per Premium messaging unit"),
    "azurerm_storage_account": Meter("Storage", "General Block Blob v2", "Hot LRS", "Hot LRS Data Stored",
                                     "1 GB/Month", "Average Hot LRS block blob GB per account"),
    "azurerm_log_analytics_workspace": Meter("Log Analytics", "Log Analytics", "Analytics Logs",
                                             "Analytics Logs Data Ingestion", "1 GB", "Billable GB per workspace after allowances"),
}


async def region_code(client, region):
    candidate = region.lower().replace(" ", "")
    if not re.fullmatch(r"[a-z][a-z0-9]{2,39}", candidate):
        return None
    response = await client.get(REGIONS, params={"accept": "text/markdown"}, headers={"Accept": "text/markdown"})
    response.raise_for_status()
    if not response.headers.get("content-type", "").startswith("text/markdown") or len(response.content) > 500_000:
        return None
    for row in csv.reader(response.text.splitlines(), delimiter="|", quoting=csv.QUOTE_NONE):
        if len(row) == 8 and row[-2].strip() == candidate:
            return candidate
    return None


def money(value):
    return str(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def retention_comparison(quantity, days, period_days, base_rate, tier_rate, minimum_days):
    """Compare prorated capacity with a tier that charges for a minimum duration."""
    if any(not amount.is_finite() or amount <= 0 for amount in (quantity, base_rate, tier_rate)):
        raise ValueError("Supply positive capacity and rates.")
    if any(type(value) is not int or value <= 0 for value in (days, period_days, minimum_days)):
        raise ValueError("Supply positive whole-day durations.")
    with localcontext() as context:
        context.prec = 64
        billed_days = max(days, minimum_days)
        base = quantity * base_rate * days
        tier = quantity * tier_rate * billed_days
        crossover = None
        if tier_rate <= base_rate:
            crossover = int((tier_rate * minimum_days / base_rate).to_integral_value(rounding=ROUND_CEILING))
        return dict(base_usd=money(base / period_days), tier_usd=money(tier / period_days),
                    billed_days=billed_days, early_deletion_usd=money(quantity * tier_rate * (billed_days - days) / period_days),
                    first_day_no_more_expensive=crossover)


def consumption_subtotal(tiers, quantity):
    """Apply marginal prices to usage expressed in the meter's own billing units."""
    if not quantity.is_finite() or quantity < 0 or 0 not in tiers:
        raise ValueError("Require nonnegative usage and a rate from zero")
    subtotal = Decimal(0)
    previous = Decimal(0)
    for start, rate in sorted(tiers.items()):
        if not start.is_finite() or not rate.is_finite() or min(start, rate) < 0:
            raise ValueError("Invalid consumption tier")
        subtotal += max(Decimal(0), quantity - start) * (rate - previous)
        previous = rate
    return subtotal


async def estimate(client, region, kind, count, quantity):
    meter = METERS[kind]
    match = dict(serviceName=meter.service, productName=meter.product, skuName=meter.sku, meterName=meter.name,
                 armRegionName=region)
    filters = " and ".join(f"{key} eq '{value}'" for key, value in {**match, "priceType": "Consumption"}.items())
    row = dict(**match, count=count, quantity=quantity, basis=meter.basis, unit=meter.unit, monthly=None,
               currency="USD", priceType="Consumption", status="unverified")
    try:
        response = await client.get(PRICES, params={"$filter": filters, "currencyCode": "'USD'"})
        response.raise_for_status()
        if len(response.content) > 500_000:
            return row
        result = response.json(parse_float=Decimal)
        if result.get("NextPageLink"):
            return dict(row, status="incomplete rates")
        tiers = {}
        identifiers = set()
        for entry in result["Items"]:
            if (any(entry.get(key) != value for key, value in match.items()) or entry.get("type") != "Consumption"
                    or entry.get("currencyCode") != "USD" or entry.get("unitOfMeasure") != meter.unit
                    or entry.get("reservationTerm") or entry["effectiveStartDate"][:10] > now()[:10]):
                continue
            start, rate = Decimal(str(entry["tierMinimumUnits"])), Decimal(str(entry["retailPrice"]))
            if not start.is_finite() or not rate.is_finite() or min(start, rate) < 0 or start in tiers:
                return dict(row, status="ambiguous rates")
            identifiers.add((entry["meterId"], entry.get("armSkuName", ""), entry["effectiveStartDate"]))
            tiers[start] = rate
        if len(identifiers) != 1 or 0 not in tiers or not any(tiers.values()):
            return row
        meter_id, arm_sku, effective = identifiers.pop()
        row.update(meter_id=meter_id, arm_sku=arm_sku, effective=effective, url=str(response.request.url),
                   tiers=[dict(start=str(start), rate=str(tiers[start])) for start in sorted(tiers)])
        if meter.unit == "1 GB":
            paid = [rate for rate in tiers.values() if rate > 0]
            if len(paid) != 1:
                return dict(row, status="ambiguous rates")
            tiers = {Decimal(0): paid[0]}
        if quantity is None:
            return dict(row, status="usage required")
        subtotal = consumption_subtotal(tiers, Decimal(quantity))
        return dict(row, monthly=money(subtotal * count), status="estimated")
    except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError, InvalidOperation):
        return row


async def retail(client, region, components, blob_gb=None, logs_gb=None):
    counts = Counter(part["terraform"] for node in components for part in node["resources"])
    usage = {"azurerm_storage_account": blob_gb, "azurerm_log_analytics_workspace": logs_gb}
    lines = await asyncio.gather(*(estimate(client, region, kind, count, usage.get(kind, 730))
                                   for kind, count in counts.items() if kind in METERS))
    known = [Decimal(line["monthly"]) for line in lines if line["monthly"] is not None]
    return dict(lines=lines, subtotal=money(sum(known)) if known else None, unpriced=sorted(counts.keys() - METERS.keys()),
                exclusions="Partial USD retail estimate. Excludes network traffic, operations, private endpoints, "
                           "retention add-ons, taxes, discounts, existing resources and manual work.")


def local_subscription():
    if os.getenv("FDE_MANAGED_IDENTITY") == "1":
        return None
    try:
        return str(UUID(os.getenv("FDE_CHECK_SUBSCRIPTION", "")))
    except ValueError:
        return None


async def cli(subscription, *args):
    try:
        process = await asyncio.create_subprocess_exec(
            "az", *args, "--subscription", subscription, "--only-show-errors", "--output", "json",
            env=dict(os.environ, AZURE_EXTENSION_USE_DYNAMIC_INSTALL="no", AZURE_CORE_COLLECT_TELEMETRY="no"),
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        try:
            async with asyncio.timeout(12):
                output, _ = await process.communicate()
                if process.returncode == 0 and len(output) <= 1_000_000:
                    return json.loads(output)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
    except (OSError, TimeoutError, ValueError):
        pass
    return None


def quota(label, count, usage, limit, source):
    if not all(re.fullmatch(r"[0-9]{1,15}", str(value)) for value in (usage, limit)) or int(limit) <= 0:
        return dict(item=label, status="unverified", detail="Usage or limit not established.", source=source)
    bound = capacity_bound(Decimal(usage), Decimal(count), Decimal(limit))
    return dict(item=label, status="over limit" if bound.headroom < 0 else "at limit" if not bound.headroom else "within limit",
                detail=f"{usage} used + {count} proposed / {limit} limit. Remaining: {bound.headroom}.", source=source)


async def network_quota(subscription, region, count):
    scope = f"/subscriptions/{subscription}/providers/Microsoft.Network/locations/{region}"
    args = ("--scope", scope, "--query", "[?name=='VirtualNetworks'].properties | [0]")
    limits, usage = await asyncio.gather(cli(subscription, "quota", "list", *args),
                                        cli(subscription, "quota", "usage", "list", *args))
    if (isinstance(limits, dict) and isinstance(usage, dict) and limits.get("isQuotaApplicable") is True
            and limits.get("unit") == usage.get("unit") == "Count"):
        return quota("Virtual networks", count, (usage.get("usages") or {}).get("value"),
                     (limits.get("limit") or {}).get("value"), "Microsoft.Quota / VirtualNetworks")
    direct = await cli(subscription, "network", "list-usages", "--location", region, "--query",
                       "[?name.value=='VirtualNetworks'] | [0]")
    direct = direct if isinstance(direct, dict) and str(direct.get("unit")).lower() == "count" else {}
    return quota("Virtual networks", count, direct.get("currentValue"), direct.get("limit"), "Microsoft.Network / usages")


async def regional_checks(subscription, region, components):
    if not subscription or subscription != local_subscription() or not re.fullmatch(r"[a-z][a-z0-9]{2,39}", region):
        raise ValueError("Regional checks require the configured local subscription and a listed Azure region.")
    counts = Counter(node["kind"] for node in components if node["action"] == "create")
    rows = []
    if counts["virtual_network"]:
        rows.append(await network_quota(subscription, region, counts["virtual_network"]))
    if counts["web_app"]:
        places = await cli(subscription, "appservice", "list-locations", "--sku", "P1V3", "--linux-workers-enabled",
                           "--query", "[].name")
        found = isinstance(places, list) and any(str(name).lower().replace(" ", "") == region for name in places)
        rows.append(dict(item="App Service Linux P1v3", status="listed" if found else "unverified",
                         detail="Regional worker listing only. Plan quota and scale-unit capacity unverified.",
                         source="Microsoft.Web / geoRegions"))
    if counts["storage"]:
        url = f"https://management.azure.com/subscriptions/{subscription}/providers/Microsoft.Storage/skus?api-version=2024-01-01"
        query = f"value[?kind=='StorageV2' && name=='Standard_LRS' && contains(locations,'{region}')].{{limits:restrictions}}"
        skus, usage = await asyncio.gather(cli(subscription, "rest", "--method", "get", "--url", url, "--query", query),
                                         cli(subscription, "storage", "account", "show-usage", "--location", region))
        listed = isinstance(skus, list) and len(skus) == 1 and skus[0] == {"limits": []}
        rows.append(dict(item="StorageV2 Standard_LRS", status="listed" if listed else "unverified",
                         detail="Only an unrestricted regional SKU listing is counted.", source="Microsoft.Storage / skus"))
        usage = usage if isinstance(usage, dict) and str(usage.get("unit")).lower() == "count" else {}
        rows.append(quota("Storage accounts", counts["storage"], usage.get("currentValue"), usage.get("limit"),
                          "Microsoft.Storage / usages"))
    for kind in sorted(counts.keys() - {"storage", "virtual_network", "web_app"}):
        rows.append(dict(item=kind, status="unverified", detail="SKU and quota require a provider-specific check.",
                         source="Not queried"))
    return rows


async def assess(components, region, *, pricing=False, blob_gb=None, logs_gb=None, subscription=None):
    report = dict(region=None, checked_at=now(), pricing=None, checks=[], source=REGIONS,
                  account=f"...{subscription[-4:]}" if subscription else None)
    async with httpx.AsyncClient(timeout=6, follow_redirects=False) as client:
        try:
            code = await region_code(client, region)
        except (httpx.HTTPError, ValueError, csv.Error):
            code = None
        if not code:
            return report
        report["region"] = code
        if pricing:
            report["pricing"] = await retail(client, code, components, blob_gb, logs_gb)
        if subscription:
            report["checks"] = await regional_checks(subscription, code, components)
    return report