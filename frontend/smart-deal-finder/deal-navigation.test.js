"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const {
  resolveProductUrl,
  buildHistorySearchUrl,
} = require("./deal-navigation.js");

test("deal URL prefers a real affiliate redirect", () => {
  assert.equal(
    resolveProductUrl({
      affiliate_url: "https://fktr.in/affiliate",
      original_url: "https://www.flipkart.com/item?pid=P1",
    }),
    "https://fktr.in/affiliate",
  );
});

test("deal URL falls back to the original merchant URL", () => {
  assert.equal(
    resolveProductUrl({
      affiliate_url: null,
      original_url: "https://www.croma.com/product",
    }),
    "https://www.croma.com/product",
  );
});

test("old Google-only records retain their existing safe fallback", () => {
  assert.equal(
    resolveProductUrl({
      affiliate_url: "https://www.google.com/search?ibp=shop&q=phone",
    }),
    "https://www.google.com/search?ibp=shop&q=phone",
  );
});

test("unsafe and missing deal links are rejected", () => {
  assert.equal(
    resolveProductUrl({
      affiliate_url: "javascript:alert(1)",
      original_url: "http://merchant.example/item",
    }),
    "",
  );
});

test("History replay preserves store, price, discount, brand, and sort", () => {
  const relative = buildHistorySearchUrl({
    query: "laptop",
    filters: {
      platform: "Amazon",
      category: "Laptops",
      brand: "Lenovo",
      minPrice: 0,
      maxPrice: 50000,
      minDiscount: 20,
      sortBy: "discount",
    },
  });
  const url = new URL(relative, "https://app.example/");
  assert.equal(url.pathname, "/search.html");
  assert.deepEqual(Object.fromEntries(url.searchParams), {
    q: "laptop",
    platform: "Amazon",
    category: "Laptops",
    brand: "Lenovo",
    min_price: "0",
    max_price: "50000",
    min_discount: "20",
    sort_by: "discount",
  });
});


test("private, loopback, link-local, and reserved IP literals are rejected", () => {
  const { normalizeHttpsUrl } = require("./deal-navigation.js");
  for (const host of [
    "127.0.0.1",
    "10.0.0.5",
    "169.254.1.2",
    "192.0.2.10",
  ]) {
    assert.equal(normalizeHttpsUrl(`https://${host}/deal`), "");
  }
  assert.equal(normalizeHttpsUrl("https://8.8.8.8/deal"), "https://8.8.8.8/deal");
  assert.equal(
    resolveProductUrl({
      affiliate_url: "https://127.0.0.1/private",
      original_url: "https://merchant.example/deal",
    }),
    "https://merchant.example/deal",
  );
});

test("category wizard History keeps prices and omits dual-store exact filter", () => {
  const { buildWizardHistoryFilters } = require("./deal-navigation.js");
  const state = {
    category: "shoes-men",
    brandName: "Nike",
    priceMin: 1000,
    priceMax: 5000,
    discount: 20,
  };

  assert.deepEqual(buildWizardHistoryFilters(state, true), {
    platform: "",
    category: "shoes-men",
    brand: "Nike",
    minPrice: 1000,
    maxPrice: 5000,
    minDiscount: 20,
  });
  assert.equal(buildWizardHistoryFilters(state, false).platform, "flipkart");
});


test("legacy dual-store History rows replay without an impossible exact platform", () => {
  const { normalizeHistoryPlatform } = require("./deal-navigation.js");
  assert.equal(normalizeHistoryPlatform("flipkart,myntra"), "");
  assert.equal(normalizeHistoryPlatform("Myntra, Flipkart"), "");
  assert.equal(normalizeHistoryPlatform("Amazon"), "Amazon");

  const relative = buildHistorySearchUrl({
    query: "nike shoes",
    filters: {
      platform: "flipkart,myntra",
      category: "shoes-men",
      minPrice: 1000,
      maxPrice: 5000,
    },
  });
  const url = new URL(relative, "https://app.example/");
  assert.equal(url.searchParams.has("platform"), false);
  assert.equal(url.searchParams.get("category"), "shoes-men");
  assert.equal(url.searchParams.get("min_price"), "1000");
  assert.equal(url.searchParams.get("max_price"), "5000");
});
