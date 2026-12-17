import { defineConfig } from "@playwright/test";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { existsSync } from "node:fs";
const cached = join(
  process.env.LOCALAPPDATA || "",
  "ms-playwright",
  "chromium_headless_shell-1228",
  "chrome-headless-shell-win64",
  "chrome-headless-shell.exe",
);
const python = join(
  "..",
  "backend",
  ".venv",
  process.platform === "win32" ? "Scripts/python.exe" : "bin/python",
);
export default defineConfig({
  testDir: "e2e",
  workers: 1,
  timeout: 45000,
  use: {
    baseURL: "http://127.0.0.1:18765",
    launchOptions: {
      executablePath:
        process.env.WRITER_CHROMIUM ||
        (existsSync(cached) ? cached : undefined),
    },
  },
  webServer: {
    command: `"${python}" -m uvicorn app.main:app --app-dir ../backend --port 18765`,
    url: "http://127.0.0.1:18765/api/v1/projects",
    env: { WRITER_DATA: join(tmpdir(), "writer-e2e-" + Date.now()) },
  },
});
