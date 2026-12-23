import { useTranslation } from "react-i18next";

import { ProgressBar } from "@/components/ProgressBar";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import type { JobLink } from "@/lib/useJobWatch";

/** Replaces a job's progress while the page cannot hear from it. */
export function JobLinkNotice({
  link,
  checking,
  onCheckAgain,
  onLogIn,
}: {
  link: Exclude<JobLink, "ok">;
  checking: boolean;
  onCheckAgain: () => void;
  onLogIn: () => void;
}) {
  const { t } = useTranslation();

  if (link === "session-ended") {
    return (
      <div className="flex flex-col gap-3">
        <Alert>
          <AlertTitle>{t("jobLink.sessionEndedTitle")}</AlertTitle>
          <AlertDescription>{t("jobLink.sessionEndedBody")}</AlertDescription>
        </Alert>
        <Button className="w-fit" onClick={onLogIn}>
          {t("jobLink.logInButton")}
        </Button>
      </div>
    );
  }

  if (link === "lost") {
    return (
      <div className="flex flex-col gap-3">
        <Alert variant="destructive">
          <AlertTitle>{t("jobLink.lostTitle")}</AlertTitle>
          <AlertDescription>{t("jobLink.lostBody")}</AlertDescription>
        </Alert>
        <Button variant="outline" className="w-fit" onClick={onCheckAgain} disabled={checking}>
          {t("jobLink.checkAgainButton")}
        </Button>
      </div>
    );
  }

  return (
    <div className="flex flex-col gap-2 rounded-lg bg-muted p-3">
      <p role="status" className="text-sm font-medium">{t("jobLink.reconnectingTitle")}</p>
      <p className="text-sm text-muted-foreground">{t("jobLink.reconnectingBody")}</p>
      <ProgressBar label={t("common.inProgress")} />
    </div>
  );
}
