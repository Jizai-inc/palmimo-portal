import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { toast } from "sonner";

import { AppJobDialog } from "@/components/AppJobDialog";
import { type BackgroundInstall, unwatchInstall, useBackgroundInstalls } from "@/lib/backgroundInstalls";
import { refreshAppQueries } from "@/lib/refreshAppQueries";
import { useAppJob } from "@/lib/useAppJob";

/** Mounted once, in routes/__root.tsx, so an install's result is reported whichever screen the user is on. */
export function BackgroundInstalls({ onOpenApp }: { onOpenApp: (appId: string) => void }) {
  const { t } = useTranslation();
  const installs = useBackgroundInstalls();
  const [details, setDetails] = useState<BackgroundInstall | null>(null);

  return (
    <>
      {installs.map((install) => (
        <InstallWatcher key={install.jobId} install={install} onOpenApp={onOpenApp} onShowDetails={() => setDetails(install)} />
      ))}
      <AppJobDialog
        jobId={details?.jobId ?? null}
        title={t("apps.jobDialogTitle", { name: details?.name ?? "" })}
        onClose={() => setDetails(null)}
        onDone={() => undefined}
      />
    </>
  );
}

function InstallWatcher({
  install: { jobId, name },
  onOpenApp,
  onShowDetails,
}: {
  install: BackgroundInstall;
  onOpenApp: (appId: string) => void;
  onShowDetails: () => void;
}) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const { data: job, running } = useAppJob(jobId);

  useEffect(() => {
    if (running) return;
    unwatchInstall(jobId);
    void refreshAppQueries(queryClient);
    const showDetails = { label: t("apps.installToastDetails"), onClick: onShowDetails };
    // The id keeps StrictMode's double effect from stacking a second toast.
    if (job?.state === "failed") {
      toast.error(t("apps.installToastFailed", { name }), { id: jobId, duration: Infinity, action: showDetails });
    } else if (job?.state === "done" && job.error) {
      toast.warning(t("apps.installToastWarning", { name }), { id: jobId, duration: Infinity, action: showDetails });
    } else if (job?.state === "done") {
      const appId = job.app_id;
      toast.success(t("apps.installToastDone", { name }), {
        id: jobId,
        duration: 10_000,
        action: appId ? { label: t("apps.installToastOpen"), onClick: () => onOpenApp(appId) } : undefined,
      });
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [running]);

  return null;
}
