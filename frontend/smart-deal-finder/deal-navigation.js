(function attachDealNavigation(root, factory) {
  const api = factory();
  if (typeof module === "object" && module.exports) {
    module.exports = api;
  }
  if (root) {
    root.DealNavigation = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function createApi() {
  "use strict";

  function isUnsafeIpv4Literal(hostname) {
    const parts = hostname.split(".");
    if (parts.length !== 4 || !parts.every((part) => /^\d+$/.test(part))) {
      return false;
    }
    const octets = parts.map(Number);
    if (octets.some((part) => part < 0 || part > 255)) return true;
    const [a, b, c] = octets;
    return (
      a === 0 ||
      a === 10 ||
      a === 127 ||
      (a === 100 && b >= 64 && b <= 127) ||
      (a === 169 && b === 254) ||
      (a === 172 && b >= 16 && b <= 31) ||
      (a === 192 && b === 0 && (c === 0 || c === 2)) ||
      (a === 192 && b === 88 && c === 99) ||
      (a === 192 && b === 168) ||
      (a === 198 && (b === 18 || b === 19)) ||
      (a === 198 && b === 51 && c === 100) ||
      (a === 203 && b === 0 && c === 113) ||
      a >= 224
    );
  }

  function normalizeHttpsUrl(value) {
    if (!value || typeof value !== "string") return "";
    try {
      const parsed = new URL(value.trim());
      const hostname = parsed.hostname.toLowerCase().replace(/\.$/, "");
      if (
        parsed.protocol !== "https:" ||
        parsed.username ||
        parsed.password ||
        !hostname.includes(".") ||
        hostname === "localhost" ||
        hostname.endsWith(".localhost") ||
        hostname.includes(":") ||
        isUnsafeIpv4Literal(hostname)
      ) {
        return "";
      }
      return parsed.href;
    } catch {
      return "";
    }
  }

  function resolveProductUrl(product) {
    if (!product || typeof product !== "object") return "";
    const candidates = [
      product.affiliate_url,
      product.affiliateUrl,
      product.original_url,
      product.originalUrl,
      product.url,
      product.link,
    ];
    for (const candidate of candidates) {
      const normalized = normalizeHttpsUrl(candidate);
      if (normalized) return normalized;
    }
    return "";
  }

  function normalizeHistoryPlatform(value) {
    const platform = String(value ?? "").trim();
    // Older wizard rows stored two stores as one exact filter. The backend's
    // platform contract is singular, so omit any legacy comma-separated value.
    return platform.includes(",") ? "" : platform;
  }

  function buildHistorySearchUrl(entry) {
    const filters = entry?.filters || {};
    const params = new URLSearchParams();
    const values = [
      ["q", entry?.query],
      ["platform", normalizeHistoryPlatform(filters.platform)],
      ["category", filters.category],
      ["brand", filters.brand],
      ["min_price", filters.minPrice],
      ["max_price", filters.maxPrice],
      ["min_discount", filters.minDiscount],
      ["sort_by", filters.sortBy],
    ];
    for (const [name, value] of values) {
      if (value !== null && value !== undefined && String(value).trim() !== "") {
        params.set(name, String(value));
      }
    }
    const query = params.toString();
    return query ? `search.html?${query}` : "search.html";
  }

  function buildWizardHistoryFilters(state, isFashion) {
    return {
      // Fashion searches span both stores, so replay must not apply an invalid
      // comma-separated exact platform filter.
      platform: isFashion ? "" : "flipkart",
      category: state?.category || "",
      brand: state?.brandName || "",
      minPrice: state?.priceMin,
      maxPrice: state?.priceMax,
      minDiscount: state?.discount,
    };
  }

  return {
    normalizeHttpsUrl,
    resolveProductUrl,
    normalizeHistoryPlatform,
    buildHistorySearchUrl,
    buildWizardHistoryFilters,
  };
});
