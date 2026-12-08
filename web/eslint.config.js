import js from "@eslint/js";
import tseslint from "typescript-eslint";
import reactHooks from "eslint-plugin-react-hooks";

export default tseslint.config(
  { ignores: ["dist"] },
  js.configs.recommended,
  ...tseslint.configs.recommended,
  {
    // Node scripts (run by hand, spec 045); the callbacks they hand to the browser name its globals.
    files: ["scripts/**/*.mjs"],
    languageOptions: {
      globals: Object.fromEntries(
        ["console", "process", "URL", "document", "window", "navigator", "location", "caches", "fetch", "Image", "getComputedStyle"].map((name) => [name, "readonly"]),
      ),
    },
  },
  {
    files: ["**/*.{ts,tsx}"],
    plugins: { "react-hooks": reactHooks },
    rules: {
      ...reactHooks.configs.recommended.rules,
      // No raw HTML from React (docs/frontend/02-security-baseline.md, spec 015).
      "no-restricted-syntax": [
        "error",
        {
          selector: "JSXAttribute[name.name='dangerouslySetInnerHTML']",
          message: "Raw HTML is not allowed; render text, or sanitise markdown with DOMPurify first.",
        },
      ],
    },
  },
);
