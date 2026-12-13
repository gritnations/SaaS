// ESLint covers new JavaScript at the repository root only.
import js from "@eslint/js";

const browser = Object.fromEntries(
  [
    "window",
    "document",
    "location",
    "history",
    "fetch",
    "URL",
    "URLSearchParams",
    "Blob",
    "Intl",
    "setTimeout",
    "sessionStorage",
    "localStorage",
    "navigator",
    "atob",
    "TextDecoder",
  ].map((name) => [name, "readonly"]),
);

export default [
  { ignores: ["node_modules/**", ".venv/**"] },
  js.configs.recommended,
  { files: ["public/**/*.js", "site/**/*.js"], languageOptions: { sourceType: "module", globals: browser } },
  { files: ["site/stamp-version.mjs"], languageOptions: { globals: { console: "readonly" } } },
];
