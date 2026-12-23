import type { SystemStatus } from "@/api/generated/models";

export function systemStatus(overrides: Partial<SystemStatus> = {}): SystemStatus {
  return {
    state: "connected",
    hostname: "palmimo-405",
    auth_state: "set",
    device_id: "405",
    versions: { portal: "0.4.0", sdk: null },
    last_wifi_attempt: null,
    adapters: "fake",
    state_dir: "/tmp",
    ntp_synchronized: true,
    disk_free_bytes: 5_000_000_000,
    disk_total_bytes: 32_000_000_000,
    ...overrides,
  };
}
