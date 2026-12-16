import { createFileRoute } from "@tanstack/react-router";

import { TelemetryPanel } from "@/components/TelemetryPanel";

export const Route = createFileRoute("/settings/telemetry")({
  component: TelemetryPanel,
});
