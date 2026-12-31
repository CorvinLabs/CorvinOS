import { defineConfig } from "@playwright/test";

/** Mail & Calendar in a real browser. Build the console first (scripts/console-deploy.sh). */
const PORT = process.env.CORVIN_MAIL_E2E_PORT ?? "8852";

export default defineConfig({
  testDir: "./tests/e2e",
  testMatch: "mail-and-calendar.spec.ts",
  workers: 1,
  timeout: 180_000,
  use: { baseURL: `http://127.0.0.1:${PORT}`, viewport: { width: 1600, height: 950 }, trace: "retain-on-failure" },
  webServer: {
    command: "bash scripts/start-mail-e2e-backend.sh",
    url: `http://127.0.0.1:${PORT}/console/`,
    reuseExistingServer: false,
    timeout: 120_000,
  },
});
