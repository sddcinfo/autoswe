import { test, expect, type Page } from "@playwright/test";

/**
 * Validation suite for the autoswe journey site (single-source static build).
 *
 * Content now comes entirely from site-data.json + the iters content collection
 * baked at build time. There is NO runtime /api fetch. Run against a local
 * server (default localhost:8765); override with BASE_URL. The server may be in
 * publish mode (--public) - these tests never touch /api or /raw, so they pass
 * either way.
 */

async function noConsoleErrors(page: Page) {
  const errors: string[] = [];
  page.on("console", (msg) => msg.type() === "error" && errors.push(msg.text()));
  page.on("pageerror", (err) => errors.push(`uncaught: ${err.message}`));
  return () => errors;
}

const ISO_RE = /\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/;
const HUMAN_DATE_RE = /\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) \d{1,2}, \d{4}/;

test.describe("storytelling shell", () => {
  test("home page tells the story (genericized, no machine specifics)", async ({ page }) => {
    const getErrors = await noConsoleErrors(page);
    const res = await page.goto("/");
    expect(res?.status()).toBe(200);

    await expect(page.getByRole("heading", { level: 1 })).toContainText("rewriting");
    await expect(page.getByText("On one local machine. Fully private.")).toBeVisible();
    await expect(page.getByText("iterations attempted")).toBeVisible();
    await expect(page.getByText("bypass attempts denied")).toBeVisible();

    const body = await page.locator("body").innerText();
    for (const leak of ["GB10", "DGX", "$4,000", ".autoswe", ".claude", "Tokyo"]) {
      expect(body).not.toContain(leak);
    }
    expect(getErrors()).toEqual([]);
  });

  test("nav reaches every section incl parity + health", async ({ page, isMobile }) => {
    await page.goto("/");
    const sections = [
      { label: "How it works", path: "/how" },
      { label: "Journey", path: "/journey" },
      { label: "Parity", path: "/parity" },
      { label: "Health", path: "/health" },
      { label: "Lessons", path: "/lessons" },
      { label: "Receipts", path: "/receipts" },
      { label: "About", path: "/about" },
    ];
    for (const s of sections) {
      if (isMobile) await page.getByRole("button", { name: /menu/i }).click();
      await page.locator("header nav").getByRole("link", { name: s.label, exact: true }).first().click();
      await expect(page).toHaveURL(new RegExp(s.path.replace(/\//g, "\\/")));
    }
  });
});

test.describe("theme", () => {
  test("dark/light toggle persists and applies before paint", async ({ page }) => {
    await page.emulateMedia({ colorScheme: "light" });
    await page.goto("/");
    expect(await page.evaluate(() => document.documentElement.classList.contains("dark"))).toBe(false);
    expect(await page.evaluate(() => getComputedStyle(document.documentElement).getPropertyValue("--color-bg").trim())).toBe("#fff");
    await page.click("#theme-toggle");
    expect(await page.evaluate(() => document.documentElement.classList.contains("dark"))).toBe(true);
    expect(await page.evaluate(() => localStorage.getItem("theme"))).toBe("dark");
    expect(await page.evaluate(() => getComputedStyle(document.documentElement).getPropertyValue("--color-bg").trim())).toBe("#0a0e14");
    await page.reload({ waitUntil: "commit" });
    expect(await page.evaluate(() => document.documentElement.classList.contains("dark"))).toBe(true);
  });
});

test.describe("how-it-works page", () => {
  test("explains the four roles + state machine", async ({ page }) => {
    const getErrors = await noConsoleErrors(page);
    expect((await page.goto("/how"))?.status()).toBe(200);
    await expect(page.getByText("Four roles, four AIs")).toBeVisible();
    await expect(page.getByText("Writer", { exact: true })).toBeVisible();
    await expect(page.getByText("Judge", { exact: true })).toBeVisible();
    await expect(page.getByText("PLAN_REVIEW", { exact: true })).toBeVisible();
    expect(getErrors()).toEqual([]);
  });
});

test.describe("journey page (all iters from the collection)", () => {
  test("lists every iter as a table with human dates", async ({ page }) => {
    const getErrors = await noConsoleErrors(page);
    expect((await page.goto("/journey"))?.status()).toBe(200);
    const rows = await page.locator("tbody tr").count();
    expect(rows).toBeGreaterThanOrEqual(20);
    const body = await page.locator("body").innerText();
    expect(body).not.toMatch(ISO_RE);
    expect(body).toMatch(HUMAN_DATE_RE);
    expect(getErrors()).toEqual([]);
  });

  test("per-iter page renders metrics + body, no runtime fetch", async ({ page }) => {
    const getErrors = await noConsoleErrors(page);
    const res = await page.goto("/journey/epoch-1-iter-0238");
    expect(res?.status()).toBe(200);
    await expect(page.getByRole("heading", { level: 1, name: /Iteration 238/i })).toBeVisible();
    await expect(page.getByText("local tokens").first()).toBeVisible();
    expect(getErrors()).toEqual([]);
  });
});

test.describe("parity page", () => {
  test("renders the four-state matrix + counts", async ({ page }) => {
    const getErrors = await noConsoleErrors(page);
    expect((await page.goto("/parity"))?.status()).toBe(200);
    await expect(page.getByText(/green/).first()).toBeVisible();
    await expect(page.getByText(/manual/).first()).toBeVisible();
    // green cells render as success-colored squares
    const green = await page.locator("td span.bg-\\(--color-success\\)").count();
    expect(green).toBeGreaterThan(0);
    expect(getErrors()).toEqual([]);
  });
});

test.describe("health page", () => {
  test("renders telemetry sections (graceful when empty)", async ({ page }) => {
    const getErrors = await noConsoleErrors(page);
    expect((await page.goto("/health"))?.status()).toBe(200);
    await expect(page.getByText("generation throughput", { exact: true })).toBeVisible();
    await expect(page.getByRole("heading", { name: "Meta-judge health score" })).toBeVisible();
    expect(getErrors()).toEqual([]);
  });
});

test.describe("lessons page", () => {
  test("narrative + structured data, no runtime fetch", async ({ page }) => {
    const getErrors = await noConsoleErrors(page);
    expect((await page.goto("/lessons"))?.status()).toBe(200);
    await expect(page.getByRole("heading", { name: "The polling anti-pattern" })).toBeVisible();
    await expect(page.getByRole("heading", { name: "The bypass incident" })).toBeVisible();
    expect(getErrors()).toEqual([]);
  });
});

test.describe("receipts page", () => {
  test("token accounting + timeline + genericized catalogue (no raw paths)", async ({ page }) => {
    const getErrors = await noConsoleErrors(page);
    expect((await page.goto("/receipts"))?.status()).toBe(200);
    await expect(page.getByRole("heading", { name: "Token accounting" })).toBeVisible();
    await expect(page.getByRole("heading", { name: "What the loop captures, every run" })).toBeVisible();
    const body = await page.locator("body").innerText();
    expect(body).not.toContain(".autoswe");
    expect(body).not.toContain(".claude");
    expect(body).not.toContain("GB10");
    expect(getErrors()).toEqual([]);
  });
});

test.describe("about page", () => {
  test("describes the stack (genericized host)", async ({ page }) => {
    const getErrors = await noConsoleErrors(page);
    expect((await page.goto("/about"))?.status()).toBe(200);
    await expect(page.getByText("Qwen3.6 35B-A3B FP8")).toBeVisible();
    await expect(page.getByText("A single on-device machine", { exact: true })).toBeVisible();
    const body = await page.locator("body").innerText();
    expect(body).not.toContain("DGX");
    expect(getErrors()).toEqual([]);
  });
});

test.describe("visual snapshots (manual review)", () => {
  for (const [path, name] of [["/", "home"], ["/parity", "parity"], ["/journey", "journey"], ["/health", "health"]] as const) {
    test(`${name} @ desktop`, async ({ page }) => {
      await page.goto(path);
      await page.waitForLoadState("networkidle");
      await page.screenshot({ path: `test-results/snap-${name}.png`, fullPage: true });
    });
  }
});
