import { Link } from "@tanstack/react-router";
import { useEffect, type Ref } from "react";
import { useTranslation } from "react-i18next";

import { useGetAppDataUsageApiV1AppsIdDataUsageGet } from "@/api/generated/apps/apps";
import { useGetPlatformApiV1PlatformGet } from "@/api/generated/platform/platform";
import { ApiErrorAlert } from "@/components/ApiErrorAlert";
import { Button } from "@/components/ui/button";
import { formatAppDataUsage, isAppDataAppMissing, supportsAppData } from "@/lib/appData";

export function AppDataBrowser({ id, onMissing, openDataLinkRef }: {
  id: string;
  onMissing?: (id: string) => void;
  openDataLinkRef?: Ref<HTMLAnchorElement>;
}) {
  const { t, i18n } = useTranslation();
  const platform = useGetPlatformApiV1PlatformGet();
  const supported = platform.data !== undefined && supportsAppData(platform.data.installed_version);
  const usage = useGetAppDataUsageApiV1AppsIdDataUsageGet(id, {
    query: { enabled: supported && !platform.error },
  });
  const appMissing = supported && isAppDataAppMissing(usage.error);

  useEffect(() => {
    if (appMissing) onMissing?.(id);
  }, [appMissing, id, onMissing]);

  const error = platform.error ?? usage.error;
  if (error) return <ApiErrorAlert error={error} />;
  if ((platform.data && !supported) || usage.data?.available === false) {
    return <p className="text-sm text-muted-foreground">{t("appData.needsPlatform")}</p>;
  }
  if (!usage.data) return <p className="text-sm text-muted-foreground">{t("common.loading")}</p>;

  return (
    <div className="flex flex-wrap items-center justify-between gap-3">
      <p className="text-sm text-muted-foreground">{formatAppDataUsage(t, i18n.language, usage.data)}</p>
      <Button variant="outline" size="sm" asChild>
        <Link ref={openDataLinkRef} to="/apps/$id" params={{ id }} search={{ data: "" }} state={{ appDataOpenedFrom: id }} resetScroll={false}>{t("appData.open")}</Link>
      </Button>
    </div>
  );
}
