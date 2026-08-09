#!/usr/bin/env node
// Build-time leak gate. Walks the built dist/ (the bytes that actually ship) and
// fails closed on any machine-specific / operator-identity leak. This is the
// rendered-HTML backstop to the Python redactor: redaction scrubs generated
// markdown/JSON, but the static .astro narrative and bundled JS only get caught
// here. Run as `npm run scan` after `astro build`; non-zero exit on any hit.
//
// Keep the deny-list aligned with rubrics/publication-deny.yaml + public-readiness.yaml
// and scripts/journey_synth/leak_scan.py (same intent, two surfaces).
import { readdirSync, readFileSync, statSync, existsSync } from "node:fs";
import { join, extname } from "node:path";

const DIST = process.argv[2] || "dist";
const EXTS = new Set([".html", ".js", ".css", ".json", ".txt", ".xml", ".svg"]);

// [label, regex]. Operator/company identity tokens are assembled from fragments
// at runtime, so the literal identity strings never appear in this published file
// (it is the detector, but the repo preflight rightly forbids literal identity
// even here, exactly as repo_preflight.py assembles its own rules).
const j = (...p) => p.join("");
const RULES = [
  ["hardware-gb10", /\bGB10\b/i],
  ["hardware-dgx", /\bDGX\b/i],
  ["hardware-grace-blackwell", /grace\s*blackwell/i],
  ["operator-hostname", new RegExp(j("pro", "max", "gb10") + "[\\w-]*", "i")],
  ["location", /\b(tokyo|japan)\b/i],
  ["price", /\$\s?4[,.]?0{3}\b/],
  ["operator-home-path", /\/(home|Users)\/[a-z0-9._-]+/i],
  ["runtime-path-autoswe", /(~|\$HOME)?\/?\.autoswe\//],
  ["runtime-path-claude", /(~|\$HOME)?\/?\.claude\//],
  ["data-autoswe", /\/data\/autoswe/],
  ["operator-username", new RegExp("\\b(" + [j("brad", "lay"), j("bm", "at", "japan"), j("dell", "admin")].join("|") + ")\\b")],
  ["company-domain", new RegExp(j("bm", "at") + "\\.co\\.jp", "i")],
  ["company-name", new RegExp("\\b" + j("BM", "AT") + "\\b")],
  ["private-ip", /\b(10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3})\b/],
];

function walk(dir) {
  const out = [];
  for (const name of readdirSync(dir)) {
    const p = join(dir, name);
    const st = statSync(p);
    if (st.isDirectory()) out.push(...walk(p));
    else if (EXTS.has(extname(p))) out.push(p);
  }
  return out;
}

if (!existsSync(DIST)) {
  console.error(`leak-scan: dist dir not found: ${DIST} (build first)`);
  process.exit(2);
}

const hits = [];
for (const file of walk(DIST)) {
  const lines = readFileSync(file, "utf8").split("\n");
  lines.forEach((line, i) => {
    for (const [label, re] of RULES) {
      const m = line.match(re);
      if (m) hits.push({ file, line: i + 1, label, snippet: m[0], context: line.trim().slice(0, 120) });
    }
  });
}

if (hits.length) {
  console.error(`\nleak-scan FAILED: ${hits.length} leak(s) in ${DIST}\n`);
  for (const h of hits) {
    console.error(`  ${h.file}:${h.line}  [${h.label}]  "${h.snippet}"`);
    console.error(`      ${h.context}`);
  }
  console.error("\nGenericize the source (no machine/operator specifics) and rebuild.\n");
  process.exit(1);
}
console.log(`leak-scan: clean (${DIST})`);
