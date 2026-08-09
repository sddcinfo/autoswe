import { defineConfig, devices } from "@playwright/test";

// Defaults to a local server. Override with BASE_URL=http://<host>:8765
// to run against a remote instance.
const BASE_URL = process.env.BASE_URL ?? "http://localhost:8765";

export default defineConfig({
  testDir: "./tests",
  fullyParallel: true,
  forbidOnly: !!process.env.CI,
  retries: 0,
  reporter: [["list"], ["html", { open: "never" }]],
  use: {
    baseURL: BASE_URL,
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
    // Point at an already-installed Chromium when the bundled revision isn't
    // downloaded (offline / pinned environments): set PLAYWRIGHT_CHROME to the
    // chrome binary. Falls back to Playwright's managed browser otherwise.
    launchOptions: process.env.PLAYWRIGHT_CHROME
      ? { executablePath: process.env.PLAYWRIGHT_CHROME }
      : undefined,
  },
  projects: [
    {
      name: "chromium-desktop",
      use: { ...devices["Desktop Chrome"], viewport: { width: 1440, height: 900 } },
    },
    {
      // Mobile responsive check on chromium (no extra browser install).
      // Viewport matches iPhone 17 Pro Max - see user device-viewports memory.
      name: "chromium-mobile",
      use: {
        ...devices["Desktop Chrome"],
        viewport: { width: 430, height: 932 },
        isMobile: true,
        hasTouch: true,
      },
    },
  ],
});
