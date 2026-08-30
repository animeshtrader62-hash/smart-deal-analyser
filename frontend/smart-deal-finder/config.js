// Single source of truth for the backend API base URL.
//
// script.js and migrate.html both read window.DEAL_FINDER_API_BASE and fall back
// to localhost during development, so this file only needs to be loaded before
// them. It contains public configuration only - never put API keys, database
// credentials, or Firebase Admin material in this file.
window.DEAL_FINDER_API_BASE =
  "https://p01--smart-deal-analyser--ghm5n7hf9hlh.code.run";
