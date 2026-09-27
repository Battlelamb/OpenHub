import process from 'node:process'
import { defineConfig } from '@playwright/test'
import base from './playwright.config'

// A fresh browser and synthetic HTTP responses; never the live :7788 service.
export default defineConfig({
  ...base,
  testMatch: 'pi-devices.offline.spec.ts',
  retries: 0,
  use: { ...base.use, baseURL: 'http://127.0.0.1:17973', trace: 'off', launchOptions: { executablePath: process.env.PI_HUB_TEST_CHROMIUM } },
  webServer: {
    command: 'python3 e2e/pi-devices-server.py',
    url: 'http://127.0.0.1:17973/dashboard/login',
    reuseExistingServer: false,
    timeout: 10000,
  },
})
