import { defineConfig } from '@playwright/test';

export default defineConfig({
  testDir: './tests',
  timeout: 420_000,
  expect: { timeout: 30_000 },
  fullyParallel: false,
  workers: 1,
  retries: 0,
  reporter: [['line']],
  outputDir: process.env.METRO_LIVE_ARTIFACT_DIR || './test-results',
  use: {
    trace: 'off',
    screenshot: 'off',
    video: 'off',
  },
});
