import { useQueryClient } from "@tanstack/react-query";
import { Upload } from "lucide-react";
import type * as React from "react";
import { useState } from "react";
import { useTranslation } from "react-i18next";

import { PortalApiError } from "@/api/client";
import {
  getListStandardAssetsApiV1DisplayAssetsStandardGetQueryKey,
  useDeleteStandardAssetApiV1DisplayAssetsStandardNameDelete,
  useListStandardAssetsApiV1DisplayAssetsStandardGet,
  usePreviewStandardAssetApiV1DisplayAssetsStandardNamePreviewPost,
  usePutStandardAssetApiV1DisplayAssetsStandardNamePut,
} from "@/api/generated/display-assets/display-assets";
import type { DisplayAssetPreviewResponse, DisplaySyncResult, StandardAssetInfo } from "@/api/generated/models";
import { getGetStatusApiV1SystemStatusGetQueryKey } from "@/api/generated/system/system";
import { DisplayAssetPreview, DisplayPreviewNote } from "@/components/DisplayAssetPreview";
import { ApiErrorAlert } from "@/components/ApiErrorAlert";
import { PageHeader, SectionHeader } from "@/components/PageHeader";
import { Alert, AlertDescription } from "@/components/ui/alert";
import {
  AlertDialog, AlertDialogCancel, AlertDialogContent, AlertDialogDescription,
  AlertDialogFooter, AlertDialogHeader, AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { appText } from "@/lib/appText";
import { DISPLAY_ASSET_GROUPS, type DisplayAssetGroup, displayAssetGroup } from "@/lib/displayAssetGroup";
import { displayAssetName } from "@/lib/displayAssetName";
import { formatBytes } from "@/lib/formatBytes";

const MAX_FILE_BYTES = 16 * 1024 * 1024;
const ACCEPTED_FILES = ".json,.gif,.png,.jpg,.jpeg";

type FaceDialog =
  | { mode: "choose"; asset: StandardAssetInfo }
  | { mode: "review"; asset: StandardAssetInfo; file: File; preview: DisplayAssetPreviewResponse }
  | { mode: "reset"; asset: StandardAssetInfo }
  | { mode: "delete-orphan"; name: string }
  | null;

export function DisplayAssetsPanel() {
  const { t, i18n } = useTranslation();
  const queryClient = useQueryClient();
  const list = useListStandardAssetsApiV1DisplayAssetsStandardGet({ query: { staleTime: 60_000, refetchOnWindowFocus: false } });
  const [dialog, setDialog] = useState<FaceDialog>(null);
  const [previewVersion, setPreviewVersion] = useState(0);
  const [outcome, setOutcome] = useState<DisplaySyncResult | null>(null);
  const [fileTooLarge, setFileTooLarge] = useState(false);
  const preview = usePreviewStandardAssetApiV1DisplayAssetsStandardNamePreviewPost();
  const saved = (response: { sync: DisplaySyncResult }) => {
    setDialog(null);
    setPreviewVersion((version) => version + 1);
    setOutcome(response.sync);
    void queryClient.invalidateQueries({ queryKey: getListStandardAssetsApiV1DisplayAssetsStandardGetQueryKey() });
    void queryClient.invalidateQueries({ queryKey: getGetStatusApiV1SystemStatusGetQueryKey() });
  };
  const save = usePutStandardAssetApiV1DisplayAssetsStandardNamePut({ mutation: {
    onSuccess: saved,
    onError: (error) => {
      if (error instanceof PortalApiError && error.code === "display_asset_preview_expired") {
        setDialog((current) => current?.mode === "review" ? { mode: "choose", asset: current.asset } : current);
      }
    },
  } });
  const reset = useDeleteStandardAssetApiV1DisplayAssetsStandardNameDelete({ mutation: { onSuccess: saved } });
  const busy = preview.isPending || save.isPending || reset.isPending;
  const saving = save.isPending || reset.isPending;
  const show = (next: FaceDialog) => {
    preview.reset();
    save.reset();
    reset.reset();
    setFileTooLarge(false);
    setOutcome(null);
    setDialog(next);
  };
  const choose = (asset: StandardAssetInfo, file: File) => {
    show({ mode: "choose", asset });
    if (file.size > MAX_FILE_BYTES) {
      setFileTooLarge(true);
      return;
    }
    preview.mutate({ name: asset.name, data: { file } }, {
      onSuccess: (result) => setDialog({ mode: "review", asset, file, preview: result }),
    });
  };
  const sourceUrl = (name: string, variant: "default" | "override") =>
    `/api/v1/display-assets/standard/${encodeURIComponent(name)}/source?variant=${variant}&v=${previewVersion}`;
  const currentUrl = (asset: StandardAssetInfo) => sourceUrl(asset.name, asset.overridden ? "override" : "default");
  const describe = (asset: StandardAssetInfo) => appText(asset.translations, i18n.language, "description", asset.description ?? "");

  const asset = dialog && dialog.mode !== "delete-orphan" ? dialog.asset : null;
  const name = asset ? displayAssetName(t, asset.name) : dialog?.mode === "delete-orphan" ? dialog.name : "";
  const diagnostics = preview.error instanceof PortalApiError && Array.isArray(preview.error.params.errors)
    ? preview.error.params.errors.filter((entry): entry is { message: string; path?: string } =>
      typeof entry === "object" && entry !== null && typeof entry.message === "string") : [];
  const syncMessage = outcome?.result === "busy" ? t("settings.display.syncBusy")
    : outcome?.result === "skipped" ? t("settings.display.syncSkipped")
    : outcome?.result === "failed" ? t("settings.display.syncFailed") : t("settings.display.syncDone");
  const title = dialog?.mode === "review" ? t("settings.display.confirmTitle", { name })
    : dialog?.mode === "reset" ? t("settings.display.resetTitle", { name })
    : dialog?.mode === "delete-orphan" ? t("settings.display.deleteTitle", { name })
    : t("settings.display.replaceTitle", { name });
  const description = dialog?.mode === "reset" ? t("settings.display.resetDescription")
    : dialog?.mode === "delete-orphan" ? t("settings.display.deleteDescription")
    : asset ? describe(asset) : "";
  const groupText: Record<DisplayAssetGroup, { title: string; description: string }> = {
    feelings: { title: t("settings.display.groups.feelings.title"), description: t("settings.display.groups.feelings.description") },
    answers: { title: t("settings.display.groups.answers.title"), description: t("settings.display.groups.answers.description") },
    system: { title: t("settings.display.groups.system.title"), description: t("settings.display.groups.system.description") },
  };

  return (
    <div className="flex flex-col gap-8">
      <PageHeader title={t("settings.display.title")} description={t("settings.display.description")} />
      {outcome && <div className="sticky top-18 z-10 rounded-lg bg-background"><Alert role={outcome.result === "failed" ? "alert" : "status"} variant={outcome.result === "failed" ? "destructive" : "default"}>
        <AlertDescription>{syncMessage}</AlertDescription>
        {outcome.reason && <p className="break-words text-sm">{outcome.reason}</p>}
      </Alert></div>}
      <ApiErrorAlert error={list.error} />
      {list.data ? <>
        {list.data.standard.length === 0 && <p className="text-sm text-muted-foreground">{t("settings.display.empty")}</p>}
        {DISPLAY_ASSET_GROUPS.map((group) => {
          const faces = list.data.standard.filter((face) => displayAssetGroup(face.name) === group);
          return faces.length > 0 && <section key={group} className="flex flex-col gap-3">
            <SectionHeader title={groupText[group].title} description={groupText[group].description} />
            <ul className="grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-4 lg:gap-4">
              {faces.map((face) => {
                const faceName = displayAssetName(t, face.name);
                return <li key={face.name} className="relative flex min-w-0 flex-col overflow-hidden rounded-xl border border-border bg-card text-[13px] transition-colors hover:border-muted-foreground has-[:focus-visible]:ring-2 has-[:focus-visible]:ring-ring">
                  <DisplayAssetPreview src={currentUrl(face)} retryBusy={false} label={faceName} className="h-32 w-full rounded-none py-3" />
                  {face.overridden && <Badge variant="secondary" className="absolute top-2 left-2">{t("settings.display.overridden")}</Badge>}
                  <div className="flex flex-1 flex-col gap-1 p-3">
                    <h3 className="text-sm font-semibold [overflow-wrap:anywhere]">{faceName}</h3>
                    <p className="text-muted-foreground [overflow-wrap:anywhere]">{describe(face)}</p>
                    <button
                      type="button"
                      aria-label={face.overridden ? t("settings.display.changeFace", { name: faceName }) : t("settings.display.replaceFace", { name: faceName })}
                      onClick={() => show({ mode: "choose", asset: face })}
                      className="mt-auto w-fit cursor-pointer pt-1 font-medium underline underline-offset-2 outline-none after:absolute after:inset-0"
                    >
                      {face.overridden ? t("settings.display.change") : t("settings.display.replace")}
                    </button>
                  </div>
                </li>;
              })}
            </ul>
          </section>;
        })}
        {list.data.orphan_overrides.length > 0 && <section className="flex flex-col gap-3">
          <SectionHeader title={t("settings.display.orphans")} description={t("settings.display.orphanDescription")} />
          <ul className="divide-y divide-border rounded-xl border border-border text-[13px]">
            {list.data.orphan_overrides.map((orphan) => <li key={orphan} className="flex items-center justify-between gap-3 px-5 py-4">
              <span className="min-w-0 break-all font-mono">{orphan}</span>
              <Button variant="dangerGhost" size="sm" onClick={() => show({ mode: "delete-orphan", name: orphan })}>{t("settings.display.deleteOrphan")}</Button>
            </li>)}
          </ul>
        </section>}
      </> : list.isLoading ? <p className="text-sm text-muted-foreground">{t("common.loading")}</p> : null}
      <AlertDialog open={dialog !== null} onOpenChange={(open) => { if (!open && !busy) setDialog(null); }}>
        <AlertDialogContent className="max-h-[85dvh] w-[calc(100%_-_2rem)] max-w-lg overflow-y-auto">
          <AlertDialogHeader>
            <AlertDialogTitle>{title}</AlertDialogTitle>
            <AlertDialogDescription>{description}</AlertDialogDescription>
          </AlertDialogHeader>
          {asset && <div className="grid grid-cols-2 gap-3">
            <FaceFrame caption={t("settings.display.current")}>
              <DisplayAssetPreview src={currentUrl(asset)} retryBusy={false} label={t("settings.display.current")} className="h-40 w-full py-3" />
            </FaceFrame>
            {dialog?.mode === "review" ? <FaceFrame caption={t("settings.display.new")}>
              <DisplayAssetPreview src={dialog.file} label={t("settings.display.new")} className="h-40 w-full py-3" />
            </FaceFrame> : dialog?.mode === "reset" ? <FaceFrame caption={t("settings.display.original")}>
              <DisplayAssetPreview src={sourceUrl(asset.name, "default")} retryBusy={false} label={t("settings.display.original")} className="h-40 w-full py-3" />
            </FaceFrame> : <FaceFrame caption={t("settings.display.yourFile")}>
              <FileDropZone disabled={busy} onChoose={(file) => choose(asset, file)} />
            </FaceFrame>}
          </div>}
          {dialog?.mode === "choose" && <>
            <p className="text-[13px] text-muted-foreground">{t("settings.display.fileHint")}</p>
            {preview.isPending && <p role="status" className="text-sm">{t("settings.display.previewing")}</p>}
            {fileTooLarge && <Alert variant="destructive"><AlertDescription>{t("settings.display.fileTooLarge")}</AlertDescription></Alert>}
            <ApiErrorAlert error={preview.error} />
            {diagnostics.length > 0 && <ul className="list-inside list-disc break-words text-sm">
              {diagnostics.map((entry, index) => <li key={index}>{entry.path ? `${entry.path}: ` : ""}{entry.message}</li>)}
            </ul>}
          </>}
          {dialog?.mode === "review" && <div className="flex flex-col gap-3 text-sm">
            <div className="flex items-center justify-between gap-3">
              <span className="min-w-0 [overflow-wrap:anywhere]">{dialog.file.name}</span>
              <Button variant="ghost" size="sm" disabled={busy} onClick={() => show({ mode: "choose", asset: dialog.asset })}>{t("settings.display.chooseAnother")}</Button>
            </div>
            <DisplayPreviewNote />
            {(dialog.preview.kind !== "vector" || dialog.preview.params_lost.length > 0) && <div className="rounded-lg border border-warning-border bg-warning-soft p-3 text-warning-foreground">
              {dialog.preview.kind !== "vector" && <p>{t("settings.display.rasterWarning")}</p>}
              {dialog.preview.params_lost.length > 0 && <>
                <p>{t("settings.display.paramsLost")}</p>
                <ul className="mt-1 list-inside list-disc">{dialog.preview.params_lost.map((sid) => <li key={sid}>{appText(dialog.asset.translations, i18n.language, `params.${sid}`, sid)}</li>)}</ul>
              </>}
            </div>}
            {dialog.preview.warnings.length > 0 && <div>
              <h3 className="font-medium">{t("settings.display.warnings")}</h3>
              <ul className="mt-1 list-inside list-disc break-words">{dialog.preview.warnings.map((warning, index) => <li key={index}>{warning.message}</li>)}</ul>
            </div>}
            {!dialog.preview.capacity.ok && <Alert variant="destructive">
              <p>{t("settings.display.capacityExceeded", { size: formatBytes(dialog.preview.capacity.short_by, i18n.language) })}</p>
              {dialog.preview.capacity.apps_no_longer_fit.length > 0 && <>
                <p>{t("settings.display.appsNoLongerFit")}</p>
                <ul className="list-inside list-disc break-all">{dialog.preview.capacity.apps_no_longer_fit.map((id) => <li key={id}>{id}</li>)}</ul>
              </>}
            </Alert>}
          </div>}
          <ApiErrorAlert error={save.error ?? reset.error} />
          <AlertDialogFooter>
            {dialog?.mode === "choose" && dialog.asset.overridden && <Button variant="outline" className="sm:mr-auto" disabled={busy} onClick={() => show({ mode: "reset", asset: dialog.asset })}>{t("settings.display.reset")}</Button>}
            <AlertDialogCancel disabled={busy}>{t("common.cancel")}</AlertDialogCancel>
            {dialog?.mode === "review" && <Button disabled={busy || !dialog.preview.capacity.ok} onClick={() => save.mutate({ name: dialog.asset.name, data: { token: dialog.preview.token } })}>
              {saving ? t("settings.display.saving") : t("settings.display.save")}
            </Button>}
            {dialog?.mode === "reset" && <Button disabled={busy} onClick={() => reset.mutate({ name: dialog.asset.name })}>
              {saving ? t("settings.display.saving") : t("settings.display.reset")}
            </Button>}
            {dialog?.mode === "delete-orphan" && <Button variant="destructive" disabled={busy} onClick={() => reset.mutate({ name: dialog.name })}>
              {saving ? t("settings.display.saving") : t("settings.display.deleteOrphan")}
            </Button>}
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  );
}

function FaceFrame({ caption, children }: { caption: string; children: React.ReactNode }) {
  return <div className="flex min-w-0 flex-col gap-1.5">
    <p className="text-[13px] font-semibold">{caption}</p>
    {children}
  </div>;
}

function FileDropZone({ disabled, onChoose }: { disabled: boolean; onChoose: (file: File) => void }) {
  const { t } = useTranslation();
  return <label
    onDragOver={(event) => event.preventDefault()}
    onDrop={(event) => {
      event.preventDefault();
      const file = event.dataTransfer.files[0];
      if (file && !disabled) onChoose(file);
    }}
    className="flex h-40 cursor-pointer flex-col items-center justify-center gap-1 rounded-lg border border-dashed border-muted-foreground bg-subtle p-3 text-center text-sm hover:bg-accent has-[:disabled]:cursor-default has-[:disabled]:opacity-50 has-[:focus-visible]:ring-2 has-[:focus-visible]:ring-ring"
  >
    <Upload className="size-5" aria-hidden />
    <span className="font-semibold">{t("settings.display.chooseFile")}</span>
    <span className="text-[13px] text-muted-foreground">{t("settings.display.dropHint")}</span>
    <input
      type="file"
      accept={ACCEPTED_FILES}
      className="sr-only"
      disabled={disabled}
      onChange={(event) => {
        const file = event.currentTarget.files?.[0];
        event.currentTarget.value = "";
        if (file) onChoose(file);
      }}
    />
  </label>;
}
