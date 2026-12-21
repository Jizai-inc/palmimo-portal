import { Link, createFileRoute, useNavigate, useRouter } from "@tanstack/react-router";
import { useRef } from "react";
import { useTranslation } from "react-i18next";

import { useGetAppApiV1AppsNameGet } from "@/api/generated/apps/apps";
import { AppDataDialog } from "@/components/AppDataDialog";
import { AppDetailPanel } from "@/components/AppDetailPanel";
import { AppShell } from "@/components/AppShell";
import { isAppDataPath } from "@/lib/appData";

declare module "@tanstack/react-router" {
  interface HistoryState {
    appDataOpenedFrom?: string;
  }
}

export const Route = createFileRoute("/apps_/$id")({
  validateSearch: ({ data }: Record<string, unknown>): { data?: string } => ({
    data: typeof data !== "string" ? undefined : isAppDataPath(data) ? data : "",
  }),
  component: AppDetailScreen,
});

function AppDetailScreen() {
  const { id } = Route.useParams();
  const { data } = Route.useSearch();
  const dataDialogOpen = data !== undefined;
  const { t } = useTranslation();
  const navigate = useNavigate({ from: Route.fullPath });
  const { history } = useRouter();
  const openDataLink = useRef<HTMLAnchorElement>(null);
  // Reads the detail panel's cached query without fetching on its own.
  const { data: app } = useGetAppApiV1AppsNameGet(id, { query: { enabled: false } });
  const title = app?.label ?? id;

  function closeData() {
    if (history.location.state.appDataOpenedFrom === id && history.canGoBack()) history.back();
    else void navigate({ search: {}, replace: true, resetScroll: false });
  }

  return (
    <>
      <AppShell
        title={title}
        breadcrumbs={[<Link key="apps" to="/apps">{t("apps.title")}</Link>, <span key="app">{title}</span>]}
        inert={dataDialogOpen}
      >
        <AppDetailPanel
          id={id}
          onDeleted={() => void navigate({ to: "/apps" })}
          openDataLinkRef={openDataLink}
          dataDialogOpen={dataDialogOpen}
        />
      </AppShell>
      {data !== undefined ? (
        <AppDataDialog
          key={id}
          id={id}
          path={data}
          onSelect={(path) => void navigate({
            search: (previous) => previous.data === undefined ? previous : { data: path },
            state: true,
            replace: true,
            resetScroll: false,
          })}
          onClose={closeData}
          restoreFocus={() => openDataLink.current?.focus()}
        />
      ) : null}
    </>
  );
}
