import "@testing-library/jest-dom/vitest";
import { cleanup } from "@testing-library/react";
import { toast } from "sonner";
import { afterAll, afterEach, beforeAll, beforeEach } from "vitest";

import i18n from "@/i18n";
import { HttpResponse, http } from "msw";

import { server } from "./server";
import { stubMatchMedia } from "./matchMedia";

// `@testing-library/react` auto-registers `afterEach(cleanup)` only when it
// detects a global `afterEach`; this project runs vitest without
// `test.globals`, so register it explicitly to unmount DOM trees between tests.
afterEach(cleanup);

// Sonner replays toasts that are still active to the next `Toaster` that mounts.
afterEach(() => void toast.dismiss());

// jsdom has no `matchMedia`; default every test to a mobile viewport (no
// query matches) so `AppShell`'s drawer tests keep working without each one
// stubbing it. A test exercising desktop behavior calls `stubMatchMedia(true)`
// itself to override this before rendering.
beforeEach(() => stubMatchMedia(false));

// jsdom lacks the pointer-capture and scrollIntoView APIs that Radix Select and Sonner call.
Element.prototype.hasPointerCapture ??= () => false;
Element.prototype.setPointerCapture ??= () => undefined;
Element.prototype.releasePointerCapture ??= () => undefined;
Element.prototype.scrollIntoView ??= () => undefined;
window.scrollTo = () => undefined;

// `i18next-browser-languagedetector` picks a language from the jsdom
// environment; force English once here so tests asserting on rendered copy
// don't depend on jsdom's default.
beforeAll(async () => {
  await i18n.changeLanguage("en");
});

// `onUnhandledRequest: "error"` makes an unstubbed request fail loudly
// instead of hitting the real network. `resetHandlers` after each test drops
// per-test `server.use(...)` overrides so tests don't leak handlers.
beforeEach(() => server.use(http.get("*/api/v1/platform/update", () => HttpResponse.json({
  job: { state: "idle", step: null, target_version: null, error: null, started_at: null, finished_at: null },
}))));

beforeAll(() => server.listen({ onUnhandledRequest: "error" }));
afterEach(() => server.resetHandlers());
afterAll(() => server.close());
