import { Fragment, useRef } from "react";
import { useTranslation } from "react-i18next";

import type { AppSummary } from "@/api/generated/models";
import { appIdNamePart } from "@/components/AppIdLabel";
import { appSourceLabel } from "@/lib/appSourceSummary";
import { cn } from "@/lib/utils";

export function AppMetaLine({ app, isDefault, className }: {
  app: Pick<AppSummary, "id" | "label" | "name" | "source">;
  isDefault: boolean;
  className?: string;
}) {
  const { t } = useTranslation();
  const { official, public_app_id: publicAppId } = app.source;
  // The catalog reports null while it is unreachable, so the last known answer stands in.
  const lastOfficial = useRef<boolean | null>(null);
  if (official !== null) lastOfficial.current = official;
  const isOfficial = official ?? (publicAppId ? lastOfficial.current : null);

  const parts = [
    app.label ? app.id : null,
    app.name !== appIdNamePart(app.id) ? app.name : null,
    publicAppId && isOfficial === null ? t("appAdd.catalogOfficialUnknown") : null,
    isOfficial ? t("appAdd.catalogOfficialBadge") : appSourceLabel(t, app.source),
    isDefault ? t("apps.startsWithPalmimo") : null,
  ].filter((part) => part !== null);

  return (
    <p className={cn("text-[13px] text-muted-foreground [overflow-wrap:anywhere]", className)}>
      {parts.map((part, index) => (
        <Fragment key={part}>
          {index > 0 ? " · " : null}
          <span>{part}</span>
        </Fragment>
      ))}
    </p>
  );
}
