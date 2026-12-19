import { getFiletypeFromFileName } from "@pierre/diffs";
import { File, type FileOptions } from "@pierre/diffs/react";
import { useEffect, useMemo, useState, type ReactNode } from "react";
import { useTranslation } from "react-i18next";

import { PortalApiError } from "@/api/client";
import {
  getDownloadAppDataApiV1AppsIdDataDownloadGetUrl,
  getGetAppDataImageApiV1AppsIdDataImageGetUrl,
  useGetAppDataContentApiV1AppsIdDataContentGet,
} from "@/api/generated/apps/apps";
import type { AppDataContentResponse, AppDataEntry } from "@/api/generated/models";
import { ApiErrorAlert } from "@/components/ApiErrorAlert";
import { Button } from "@/components/ui/button";
import { isAppDataAppMissing } from "@/lib/appData";
import { bundledLanguages } from "@/lib/appDataLanguages";
import { copyText } from "@/lib/copyText";
import { formatBytes } from "@/lib/formatBytes";
import { formatLocalTimestamp } from "@/lib/formatTimestamp";

const MAX_PREVIEW_BYTES = 1_048_576;
const fileOptions: FileOptions<undefined, undefined> = {
  theme: { dark: "pierre-dark", light: "pierre-light" },
  themeType: "system",
  overflow: "wrap",
  disableFileHeader: true,
  unsafeCSS: `
    :host {
      --diffs-bg: var(--card);
      --diffs-fg: var(--card-foreground);
      --diffs-fg-number-override: var(--muted-foreground);
    }
    [data-line] span {
      --app-data-syntax-color: light-dark(
        var(--diffs-token-light, var(--diffs-fg)),
        var(--diffs-token-dark, var(--diffs-fg))
      );
      color: color-mix(in srgb, var(--app-data-syntax-color) 40%, var(--diffs-fg));
      background-color: transparent;
    }
  `,
};

type PreviewProps = {
  id: string;
  path: string;
  entry: AppDataEntry;
  onMissing: (error: PortalApiError) => void;
};

export function AppDataPreview(props: PreviewProps) {
  const { t } = useTranslation();
  const { entry } = props;
  let reason;
  if (entry.kind === "symlink") reason = t("appData.symlinkNotShown");
  else if (entry.kind === "other") reason = t("appData.otherNotShown");
  else if (!entry.readable) reason = t("appData.unreadable");
  else if (!entry.openable) reason = t("appData.unopenable");
  else if (entry.kind === "dir") {
    return <p className="p-4 text-sm text-muted-foreground">{t("appData.selectFile")}</p>;
  }

  return reason ? (
    <PreviewPane entry={entry}><p className="p-4 text-sm text-muted-foreground">{reason}</p></PreviewPane>
  ) : <FilePreview {...props} />;
}

function PreviewPane({ entry, actions, children }: { entry: AppDataEntry; actions?: ReactNode; children: ReactNode }) {
  const { t, i18n } = useTranslation();
  const size = entry.kind === "dir" ? "—" : formatBytes(entry.size, i18n.language);
  const date = formatLocalTimestamp(entry.modified_at, { locale: i18n.language });
  return (
    <section aria-label={entry.name} className="flex min-h-0 min-w-0 flex-col overflow-hidden">
      <header className="flex shrink-0 flex-wrap items-center gap-x-3 gap-y-2 border-b border-border px-4 py-2">
        <div className="min-w-0">
          <h3 className="font-mono text-sm font-semibold [overflow-wrap:anywhere]">{entry.name}</h3>
          <p className="text-xs text-muted-foreground">{t("appData.fileMetadata", { size, date })}</p>
        </div>
        {actions ? <div className="ml-auto flex flex-wrap items-center gap-2">{actions}</div> : null}
      </header>
      {children}
    </section>
  );
}

function FilePreview({ id, path, entry, onMissing }: PreviewProps) {
  const { t } = useTranslation();
  const [bytes, setBytes] = useState<number>();
  const content = useGetAppDataContentApiV1AppsIdDataContentGet(id, { path, bytes }, {
    query: { refetchOnMount: "always", refetchOnWindowFocus: false },
  });

  useEffect(() => {
    if (isAppDataAppMissing(content.error)) onMissing(content.error);
  }, [content.error, onMissing]);

  const data = content.data?.path === path ? content.data : undefined;
  if (content.error || content.isFetching || !data) {
    const unreadable = content.error instanceof PortalApiError && content.error.code === "app_data_unreadable";
    return (
      <PreviewPane entry={entry}>
        <div className="p-4">
          {content.error && !unreadable ? <ApiErrorAlert error={content.error} /> : (
            <p className="text-sm text-muted-foreground">
              {t(unreadable ? "appData.unreadable" : "common.loading")}
            </p>
          )}
        </div>
      </PreviewPane>
    );
  }

  const download = (
    <Button variant="outline" size="sm" className="border-muted-foreground focus-visible:ring-foreground" asChild>
      <a href={getDownloadAppDataApiV1AppsIdDataDownloadGetUrl(id, { path })} download>{t("appData.download")}</a>
    </Button>
  );
  if (data.image_type || data.binary) {
    return (
      <PreviewPane entry={entry} actions={download}>
        {data.image_type ? <ImagePreview id={id} path={path} name={entry.name} /> : (
          <p className="p-4 text-sm text-muted-foreground">{t("appData.binaryNotShown")}</p>
        )}
      </PreviewPane>
    );
  }
  return (
    <TextPreview
      entry={entry}
      content={data}
      download={download}
      loadMore={bytes === undefined ? () => setBytes(MAX_PREVIEW_BYTES) : undefined}
    />
  );
}

function ImagePreview({ id, path, name }: { id: string; path: string; name: string }) {
  const { t } = useTranslation();
  const [failed, setFailed] = useState(false);
  return failed ? <p className="p-4 text-sm text-muted-foreground">{t("appData.imageFailed")}</p> : (
    <div className="flex min-h-0 flex-1 items-center justify-center p-4">
      <img
        className="max-h-full min-h-0 max-w-full object-contain"
        src={getGetAppDataImageApiV1AppsIdDataImageGetUrl(id, { path })}
        alt={name}
        onError={() => setFailed(true)}
      />
    </div>
  );
}

function TextPreview({
  entry, content, download, loadMore,
}: {
  entry: AppDataEntry;
  content: AppDataContentResponse;
  download: ReactNode;
  loadMore?: () => void;
}) {
  const { t } = useTranslation();
  const [original, setOriginal] = useState(false);
  const [copyResult, setCopyResult] = useState<boolean>();
  const text = content.text ?? "";
  const language = getFiletypeFromFileName(entry.name);
  const formatted = useMemo(() => {
    if (language !== "json" || content.limited) return undefined;
    try {
      return JSON.stringify(JSON.parse(text), null, 2);
    } catch {
      return undefined;
    }
  }, [content.limited, language, text]);
  const contents = original ? text : formatted ?? text;
  const name = entry.name;
  const file = useMemo(() => ({
    name,
    contents,
    lang: Object.hasOwn(bundledLanguages, language) ? language : "text" as const,
  }), [contents, language, name]);

  return (
    <PreviewPane entry={entry} actions={
      <>
        {formatted !== undefined ? (
          <div role="group" aria-label={t("appData.display")} className="flex rounded-md border border-muted-foreground">
            <Button variant={original ? "ghost" : "default"} size="sm" className="focus-visible:z-10 focus-visible:ring-foreground" aria-pressed={!original} onClick={() => setOriginal(false)}>
              {t("appData.formatted")}
            </Button>
            <Button variant={original ? "default" : "ghost"} size="sm" className="focus-visible:z-10 focus-visible:ring-foreground" aria-pressed={original} onClick={() => setOriginal(true)}>
              {t("appData.original")}
            </Button>
          </div>
        ) : null}
        <Button variant="outline" size="sm" className="border-muted-foreground focus-visible:ring-foreground" onClick={async () => setCopyResult(await copyText(contents))}>
          {t("appData.copy")}
        </Button>
        {download}
        {copyResult !== undefined ? <span role="status" className="text-xs text-muted-foreground">{t(copyResult ? "appData.copied" : "appData.copyFailed")}</span> : null}
      </>
    }>
      {content.limited ? (
        <div className="flex shrink-0 flex-wrap items-center gap-2 border-b border-border bg-subtle px-4 py-2">
          <p role="note" className="text-sm text-muted-foreground">{t(loadMore ? "appData.previewLimited" : "appData.largePreviewLimited")}</p>
          {loadMore ? <Button variant="outline" size="sm" className="border-muted-foreground focus-visible:ring-foreground" onClick={loadMore}>{t("appData.loadMore")}</Button> : null}
        </div>
      ) : null}
      <div className="min-h-0 flex-1 overflow-auto">
        <File file={file} options={fileOptions} disableWorkerPool />
      </div>
    </PreviewPane>
  );
}
