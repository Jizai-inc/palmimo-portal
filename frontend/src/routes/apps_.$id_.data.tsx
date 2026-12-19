import { Link, createFileRoute } from "@tanstack/react-router";
import { lazy, Suspense } from "react";
import { useTranslation } from "react-i18next";

import { AppShell } from "@/components/AppShell";

const AppDataPage = lazy(() => import("@/components/AppDataPage").then(({ AppDataPage }) => ({ default: AppDataPage })));

export const Route = createFileRoute("/apps_/$id_/data")({
  component: AppDataScreen,
});

function AppDataScreen() {
  const { id } = Route.useParams();
  const { t } = useTranslation();
  return (
    <AppShell fitViewport title={id} breadcrumbs={[<Link key="apps" to="/apps">{t("apps.title")}</Link>, <Link key="app" to="/apps/$id" params={{ id }}>{id}</Link>, <span key="data">{t("appData.title")}</span>]}>
      <Suspense fallback={<p className="text-sm text-muted-foreground">{t("common.loading")}</p>}>
        <AppDataPage key={id} id={id} />
      </Suspense>
    </AppShell>
  );
}
