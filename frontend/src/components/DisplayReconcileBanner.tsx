import { Link } from "@tanstack/react-router";
import { Loader2 } from "lucide-react";
import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";

import type { DisplayReconcileInfo } from "@/api/generated/models";
import { Alert, AlertDescription } from "@/components/ui/alert";

export function DisplayReconcileBanner({ status }: { status?: DisplayReconcileInfo }) {
  const { t } = useTranslation();
  const count = status?.failure_count ?? 0;
  const running = status?.running === true;
  const [indicator, setIndicator] = useState({ running, elapsed: false });
  if (indicator.running !== running) setIndicator({ running, elapsed: false });
  useEffect(() => {
    if (!running) return;
    const timer = setTimeout(() => setIndicator({ running: true, elapsed: true }), 500);
    return () => clearTimeout(timer);
  }, [running]);
  const showRunning = running && indicator.elapsed;
  if (!count && !showRunning) return null;
  return <div className="flex flex-col gap-2">
    {showRunning ? (
      <Alert role="status" aria-label={t("display.assets.preparing")}>
        <Loader2 className="size-4 animate-spin" aria-hidden />
        <AlertDescription>{t("display.assets.preparing")}</AlertDescription>
      </Alert>
    ) : null}
    {count > 0 ? (
      <Alert className="border-warning-border bg-warning-soft text-warning-foreground">
        <AlertDescription>
          <p>{t("display.assets.failed")}</p>
          {status?.failed_apps?.length ? (
            <ul className="flex flex-wrap gap-x-4 gap-y-1">
              {status.failed_apps.map(({ id, name }) => (
                <li key={id}>
                  <Link to="/apps/$id" params={{ id }} className="underline underline-offset-2 [overflow-wrap:anywhere]">
                    {name}
                  </Link>
                </li>
              ))}
            </ul>
          ) : null}
        </AlertDescription>
      </Alert>
    ) : null}
  </div>;
}
