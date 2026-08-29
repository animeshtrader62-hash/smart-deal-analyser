"""Conservative product deduplication with strong-identifier precedence."""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Set
from urllib.parse import parse_qsl, urlencode, urlsplit

_TRACKING_QUERY_KEYS = {
    "ref",
    "ref_",
    "tag",
    "linkcode",
    "creative",
    "creativeasin",
    "ascsubtag",
    "affid",
    "affextparam1",
    "affextparam2",
    "otracker",
    "otracker1",
    "marketplace",
}
_TRACKING_PREFIXES = ("utm_", "mc_", "pk_")


def _is_tracking_parameter(key: str) -> bool:
    normalized = key.casefold()
    return normalized in _TRACKING_QUERY_KEYS or normalized.startswith(_TRACKING_PREFIXES)


def _normalize_url(url: str) -> str:
    """Drop only known tracking parameters; preserve unknown variant identity."""
    try:
        parsed = urlsplit((url or "").strip())
    except ValueError:
        return ""
    if parsed.scheme.casefold() not in {"http", "https"} or not parsed.netloc:
        return ""
    host = parsed.hostname.casefold() if parsed.hostname else ""
    if host.startswith("www."):
        host = host[4:]
    path = parsed.path.rstrip("/") or "/"
    identity_query = sorted(
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if not _is_tracking_parameter(key)
    )
    query = urlencode(identity_query)
    return f"{host}{path}" + (f"?{query}" if query else "")


def _store_product_id(url: str) -> str:
    value = url or ""
    match = re.search(r"/(?:gp/)?dp/([A-Za-z0-9]{10})(?:[/?]|$)", value, re.IGNORECASE)
    if match:
        return f"amazon:{match.group(1).upper()}"
    try:
        query = parse_qsl(urlsplit(value).query, keep_blank_values=False)
    except ValueError:
        query = []
    for key, item in query:
        if key.casefold() == "pid" and item:
            return f"flipkart:{item.upper()}"
    match = re.search(r"/(\d{5,})/buy(?:[/?]|$)", value, re.IGNORECASE)
    if match:
        return f"myntra:{match.group(1)}"
    return ""


def _completeness_score(product: Dict[str, Any]) -> int:
    return (
        (3 if product.get("price") is not None else 0)
        + (2 if product.get("image") else 0)
        + (
            2
            if product.get("original_price") is not None
            and product.get("discount") is not None
            else 0
        )
        + (1 if product.get("rating") is not None else 0)
        + (1 if product.get("reviews") is not None else 0)
        + (1 if product.get("brand") else 0)
    )


def _keys_for(product: Dict[str, Any]) -> List[str]:
    link = str(product.get("affiliate_url") or product.get("link") or "")
    product_id = _store_product_id(link)
    if product_id:
        return [f"pid:{product_id}"]
    normalized_url = _normalize_url(link)
    # Exact title equality is not identity: color/size/seller variants often
    # share titles. Without a store ID, only a safely canonicalized URL merges.
    return [f"url:{normalized_url}"] if normalized_url else []


def deduplicate(products: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if not products:
        return []

    key_to_cluster: Dict[str, int] = {}
    clusters: List[Optional[Dict[str, Any]]] = []
    cluster_keys: List[Set[str]] = []

    for product in products:
        keys = set(_keys_for(product))
        matches = {key_to_cluster[key] for key in keys if key in key_to_cluster}
        matches = {index for index in matches if clusters[index] is not None}
        if not matches:
            index = len(clusters)
            clusters.append(product)
            cluster_keys.append(keys)
            for key in keys:
                key_to_cluster[key] = index
            continue

        primary = min(matches)
        candidates = [product] + [
            clusters[index] for index in matches if clusters[index] is not None
        ]
        clusters[primary] = max(candidates, key=_completeness_score)
        merged_keys = set(keys)
        for index in matches:
            merged_keys.update(cluster_keys[index])
            if index != primary:
                clusters[index] = None
                cluster_keys[index].clear()
        cluster_keys[primary] = merged_keys
        for key in merged_keys:
            key_to_cluster[key] = primary

    return [product for product in clusters if product is not None]
