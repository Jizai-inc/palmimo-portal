import { defaultParseSearch, redirect } from "@tanstack/react-router";

import { PortalApiError } from "@/api/client";
import { getStatusApiV1WifiStatusGet } from "@/api/generated/wifi/wifi";
import {
  getGetStatusApiV1SystemStatusGetQueryKey,
  getGetStatusApiV1SystemStatusGetQueryOptions,
} from "@/api/generated/system/system";
import type { SystemStatus } from "@/api/generated/models";
import { queryClient } from "@/lib/queryClient";
import { NAV_ITEMS } from "@/lib/navigation";

/**
 * The screen the route guard (routes/__root.tsx's `beforeLoad`) sends the browser to, derived
 * from `GET /api/v1/system/status` plus a lightweight session probe.
 */
export type AuthGate =
  | { screen: "status-error"; reason: "unavailable" | "corrupt"; hasIdentity: boolean }
  | { screen: "setup" }
  | { screen: "login"; variant: "sticker" | "normal"; hasIdentity: boolean }
  | { screen: "change-password" }
  | { screen: "wifi" }
  | { screen: "dashboard" };

export const GATE_PATHS: Record<AuthGate["screen"], string> = {
  "status-error": "/status-error",
  setup: "/setup",
  login: "/login",
  "change-password": "/change-password",
  wifi: "/wifi",
  dashboard: "/home",
};

/**
 * Every authenticated route reachable once the gate has resolved to `"dashboard"`. Derived
 * from `NAV_ITEMS` (lib/navigation.ts) so a route added there is automatically reachable here.
 */
export const DASHBOARD_FAMILY_PATHS: readonly string[] = NAV_ITEMS.map((item) => item.to);

/**
 * Whether `pathname` is reachable while the guard has resolved to `gate`, beyond the canonical
 * `GATE_PATHS[gate.screen]` target. Narrow carve-outs:
 *
 * - `"dashboard"` also allows every {@link DASHBOARD_FAMILY_PATHS} entry, plus `/wifi` and
 *   `/wifi/waiting` (the reconfigure flow reuses them).
 * - `"wifi"` also allows `/wifi/waiting`.
 * - `"status-error"` with `reason === "unavailable"` also allows `/wifi/waiting`: connecting
 *   tears the AP down and `system/status` can transiently fail in that window, so the waiting
 *   screen's own polling must keep running. Not granted for `"corrupt"`, a durable problem.
 * - `/reset-login` is reachable only from `"login"` (normal variant) or `"status-error"`
 *   (corrupt), and only with `gate.hasIdentity` -- otherwise the server refuses with 409/403.
 */
export function isPathAllowedForGate(gate: AuthGate, pathname: string): boolean {
  if (pathname === GATE_PATHS[gate.screen]) {
    return true;
  }
  // The trailing "/" keeps `/settingsfoo` from matching `/settings`.
  if (
    gate.screen === "dashboard" &&
    (DASHBOARD_FAMILY_PATHS as string[]).some((path) => pathname === path || pathname.startsWith(`${path}/`))
  ) {
    return true;
  }
  if (gate.screen === "dashboard" && (pathname === "/wifi" || pathname === "/wifi/waiting")) {
    return true;
  }
  if (gate.screen === "wifi" && pathname === "/wifi/waiting") {
    return true;
  }
  if (gate.screen === "status-error" && gate.reason === "unavailable" && pathname === "/wifi/waiting") {
    return true;
  }
  if (pathname === "/reset-login") {
    if (gate.screen === "login" && gate.variant === "normal" && gate.hasIdentity) {
      return true;
    }
    if (gate.screen === "status-error" && gate.reason === "corrupt" && gate.hasIdentity) {
      return true;
    }
  }
  return false;
}

/**
 * Probe session state via `GET /api/v1/wifi/status`, doubling as a session check without a
 * dedicated "whoami" endpoint: 200 -> full session; 403 `initial_password_must_be_changed` ->
 * valid initial-mode session; 401 `not_authenticated` -> none. `signal` bounds the fetch itself
 * (see `resolveAuthGateSafely`) -- an aborted fetch rejects with `AbortError`, which is not a
 * `PortalApiError` and so rethrows, same as any other unexpected failure.
 */
async function probeSession(signal?: AbortSignal): Promise<"full" | "initial" | "none"> {
  try {
    await getStatusApiV1WifiStatusGet({ signal });
    return "full";
  } catch (error) {
    if (error instanceof PortalApiError) {
      if (error.code === "initial_password_must_be_changed") {
        return "initial";
      }
      if (error.code === "not_authenticated") {
        return "none";
      }
    }
    throw error;
  }
}

/** Resolve the current system status into the screen the guard should route to. */
export async function resolveAuthGate(status: SystemStatus, signal?: AbortSignal): Promise<AuthGate> {
  const hasIdentity = status.device_id != null;
  if (status.auth_state === "unavailable") {
    return { screen: "status-error", reason: "unavailable", hasIdentity };
  }
  if (status.auth_state === "corrupt") {
    return { screen: "status-error", reason: "corrupt", hasIdentity };
  }
  if (status.auth_state === "open_setup") {
    return { screen: "setup" };
  }

  const session = await probeSession(signal);
  if (session === "none") {
    return { screen: "login", variant: status.auth_state === "initial" ? "sticker" : "normal", hasIdentity };
  }
  if (session === "initial") {
    return { screen: "change-password" };
  }
  return status.state === "connected" ? { screen: "dashboard" } : { screen: "wifi" };
}

/**
 * Bound on how long {@link resolveAuthGateSafely} waits for its probes, for every route other
 * than `/wifi/waiting` (see {@link shouldSkipAuthGate}): a same-origin `fetch` with no timeout
 * of its own can hang for a long, OS-dependent stretch, and `beforeLoad` awaits this on every
 * navigation.
 */
const GATE_PROBE_TIMEOUT_MS = 5_000;

function withTimeout<T>(promise: Promise<T>, ms: number): Promise<T> {
  return new Promise<T>((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error("auth gate probe timed out")), ms);
    promise.then(
      (value) => {
        clearTimeout(timer);
        resolve(value);
      },
      (error: unknown) => {
        clearTimeout(timer);
        reject(error);
      },
    );
  });
}

/**
 * The guard's entry point: fetches `system/status` and resolves the gate, never letting a
 * failure of either probe escape as a thrown error -- otherwise a failed fetch would reject
 * `beforeLoad` and land on the router's default error boundary instead of a screen this app owns.
 *
 * On timeout, cancels the still-hung `system/status` query: React Query keeps a fetch that
 * outlives our race in flight and hands the same unsettled promise to the next caller, so
 * without this every subsequent navigation would time out again instead of getting a fresh
 * attempt. `probeSession`'s direct fetch is bounded the same way but natively, via its own
 * `AbortSignal.timeout` -- it isn't routed through the query cache, so there's nothing to cancel.
 */
export async function resolveAuthGateSafely(): Promise<AuthGate> {
  const systemStatusQueryKey = getGetStatusApiV1SystemStatusGetQueryKey();
  try {
    const status = await withTimeout(
      queryClient.fetchQuery(getGetStatusApiV1SystemStatusGetQueryOptions()),
      GATE_PROBE_TIMEOUT_MS,
    );
    return await resolveAuthGate(status, AbortSignal.timeout(GATE_PROBE_TIMEOUT_MS));
  } catch {
    void queryClient.cancelQueries({ queryKey: systemStatusQueryKey });
    return { screen: "status-error", reason: "unavailable", hasIdentity: false };
  }
}

/**
 * Whether the root guard (`routes/__root.tsx`) must skip {@link resolveAuthGateSafely}
 * entirely for `pathname`, rather than merely time-bounding it. `/wifi/waiting` runs precisely
 * while the network is gone (AP-disconnection-asymmetry), so any probe there is meaningless or
 * harmful, and a submit-to-waiting transition must be 0ms, not bounded by
 * {@link GATE_PROBE_TIMEOUT_MS}. Safe to skip: every gate reachable during AP teardown already
 * carves out `/wifi/waiting` (`isPathAllowedForGate`); the route's own `beforeLoad`
 * (`wifiWaitingGate.ts`'s `shouldRedirectToWifiScan`) bounces malformed/stale entries back to
 * `/wifi`, which re-gates; and its outcome handlers navigate to `/home` or `/wifi`, both
 * re-gated on arrival. The residual exposure -- a deep link can render this screen in a state
 * the gate would otherwise have redirected out of -- is UX-only and self-resolving the moment
 * one of those outcome handlers fires; the server remains the actual access boundary.
 */
export function shouldSkipAuthGate(pathname: string): boolean {
  return pathname === "/wifi/waiting";
}

export function validateAuthRedirectSearch({ redirect: target }: Record<string, unknown>): { redirect?: string } {
  if (typeof target !== "string" || !target.startsWith("/") || target.startsWith("//") || target.startsWith("/\\")) {
    return { redirect: undefined };
  }
  try {
    const origin = window.location.origin;
    const url = new URL(target, origin);
    if (url.origin === origin && !url.pathname.startsWith("//")) {
      return { redirect: url.pathname + url.search };
    }
  } catch {
    return { redirect: undefined };
  }
  return { redirect: undefined };
}

/**
 * The root guard's decision for one navigation to `pathname`: resolve the gate (unless
 * {@link shouldSkipAuthGate} applies) and redirect away if `pathname` isn't allowed under it.
 * Factored out of `routes/__root.tsx`'s `beforeLoad` so it's callable, and testable, without a
 * full TanStack Router `beforeLoad` context.
 */
export async function runAuthGate(pathname: string, searchStr = ""): Promise<void> {
  if (shouldSkipAuthGate(pathname)) {
    return;
  }
  const gate = await resolveAuthGateSafely();
  if (!isPathAllowedForGate(gate, pathname)) {
    if (gate.screen === "login" || gate.screen === "change-password") {
      const leavingAuthForm = pathname === GATE_PATHS.login || pathname === GATE_PATHS["change-password"];
      const { redirect: returnTo } = leavingAuthForm
        ? validateAuthRedirectSearch(defaultParseSearch(searchStr))
        : { redirect: pathname + searchStr };
      throw redirect({ to: GATE_PATHS[gate.screen], search: { redirect: returnTo } });
    }
    const search = gate.screen === "status-error" ? { reason: gate.reason } : undefined;
    throw redirect({ to: GATE_PATHS[gate.screen], search });
  }
}
