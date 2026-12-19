import { Link, createFileRoute, useNavigate } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";

import { useGetAppApiV1AppsNameGet } from "@/api/generated/apps/apps";
import { AppDataDialog } from "@/components/AppDataDialog";
import { AppDetailPanel } from "@/components/AppDetailPanel";
import { AppShell } from "@/components/AppShell";
import { isAppDataPath } from "@/lib/appData";

export const Route = createFileRoute("/apps_/$id")({
  validateSearch: ({ data }: Record<string, unknown>): { data?: string } =>
    typeof data === "string" ? { data: isAppDataPath(data) ? data : "" } : {},
  component: AppDetailScreen,
});

function AppDetailScreen() {
  const { id } = Route.useParams();
  const { data } = Route.useSearch();
  const { t } = useTranslation();
  const navigate = useNavigate({ from: Route.fullPath });
  // Reads the detail panel's cached query without fetching on its own.
  const { data: app } = useGetAppApiV1AppsNameGet(id, { query: { enabled: false } });
  const title = app?.label ?? id;
  return (
    <AppShell title={title} breadcrumbs={[<Link key="apps" to="/apps">{t("apps.title")}</Link>, <span key="app">{title}</span>]}>
      <AppDetailPanel id={id} onDeleted={() => void navigate({ to: "/apps" })} />
      {data !== undefined ? (
        <AppDataDialog
          key={id}
          id={id}
          path={data}
          onSelect={(path) => void navigate({
            search: (previous) => previous.data === undefined ? previous : { data: path },
            replace: true,
            resetScroll: false,
          })}
          onClose={() => void navigate({ search: {}, replace: true, resetScroll: false })}
        />
      ) : null}
    </AppShell>
  );
}
