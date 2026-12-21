import { getFiletypeFromFileName } from "@pierre/diffs";
import { File, type FileOptions } from "@pierre/diffs/react";
import { useMutation } from "@tanstack/react-query";
import { useCallback, useEffect, useMemo, useState, type ReactNode } from "react";
import { useTranslation } from "react-i18next";

import { customFetch, downloadFile, PortalApiError } from "@/api/client";
import {
  getDownloadAppDataApiV1AppsIdDataDownloadGetUrl,
  getGetAppDataImageApiV1AppsIdDataImageGetUrl,
  useGetAppDataContentApiV1AppsIdDataContentGet,
} from "@/api/generated/apps/apps";
import type { AppDataContentResponse, AppDataEntry } from "@/api/generated/models";
import { ApiErrorAlert } from "@/components/ApiErrorAlert";
import { Button } from "@/components/ui/button";
import { bundledLanguages } from "@/lib/appDataLanguages";
import { copyText } from "@/lib/copyText";
import { formatBytes } from "@/lib/formatBytes";
import { formatJson } from "@/lib/formatJson";
import { formatLocalTimestamp } from "@/lib/formatTimestamp";

const MAX_PREVIEW_BYTES = 1_048_576;
const IMAGE_TYPES = new Set(["image/png", "image/jpeg", "image/gif", "image/webp"]);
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
  onError: (error: unknown) => void;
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
  ) : <FilePreview key={JSON.stringify([props.id, props.path])} {...props} />;
}

function PreviewPane({ entry, size = entry.size, actions, children }: {
  entry: AppDataEntry;
  size?: number;
  actions?: ReactNode;
  children: ReactNode;
}) {
  const { t, i18n } = useTranslation();
  const displaySize = entry.kind === "dir" ? "—" : formatBytes(size, i18n.language);
  const date = formatLocalTimestamp(entry.modified_at, { locale: i18n.language });
  return (
    <section aria-label={entry.name} className="flex min-h-0 min-w-0 flex-col overflow-hidden">
      <header className="flex shrink-0 flex-wrap items-center gap-x-3 gap-y-2 border-b border-border px-4 py-2">
        <div className="min-w-0">
          <h3 className="font-mono text-sm font-semibold [overflow-wrap:anywhere]">{entry.name}</h3>
          <p className="text-xs text-muted-foreground">{t("appData.fileMetadata", { size: displaySize, date })}</p>
        </div>
        {actions ? <div className="ml-auto flex flex-wrap items-center gap-2">{actions}</div> : null}
      </header>
      {children}
    </section>
  );
}

function FilePreview({ id, path, entry, onError }: PreviewProps) {
  const { t } = useTranslation();
  const [moreRequested, setMoreRequested] = useState(false);
  const [imageFailed, setImageFailed] = useState(false);
  const failImage = useCallback(() => setImageFailed(true), []);
  const downloadFileMutation = useMutation({
    mutationFn: () => downloadFile(getDownloadAppDataApiV1AppsIdDataDownloadGetUrl(id, { path }), entry.name),
  });
  const content = useGetAppDataContentApiV1AppsIdDataContentGet(id, { path }, {
    query: { refetchOnMount: "always", refetchOnWindowFocus: false },
  });
  const more = useGetAppDataContentApiV1AppsIdDataContentGet(id, { path, bytes: MAX_PREVIEW_BYTES }, {
    query: { enabled: moreRequested, refetchOnWindowFocus: false },
  });

  useEffect(() => {
    if (content.error) onError(content.error);
  }, [content.error, onError]);

  const initialData = content.data?.path === path ? content.data : undefined;
  if (content.error || content.isFetching || !initialData) {
    const unreadable = content.error instanceof PortalApiError && content.error.code === "app_data_unreadable";
    return (
      <PreviewPane entry={entry}>
        <div className="p-4">
          {content.error && !unreadable ? <ApiErrorAlert error={content.error} /> : (
            <p role={unreadable ? undefined : "status"} className="text-sm text-muted-foreground">
              {t(unreadable ? "appData.unreadable" : "common.loading")}
            </p>
          )}
        </div>
      </PreviewPane>
    );
  }

  const download = (
    <>
      <Button
        type="button"
        variant="outline"
        size="sm"
        className="border-muted-foreground focus-visible:ring-foreground"
        disabled={downloadFileMutation.isPending}
        aria-busy={downloadFileMutation.isPending}
        onClick={() => downloadFileMutation.mutate()}
      >
        {t(downloadFileMutation.isPending ? "common.downloading" : "appData.download")}
      </Button>
      <ApiErrorAlert error={downloadFileMutation.error} />
    </>
  );
  const moreData = moreRequested && more.data?.path === path ? more.data : undefined;
  const data = moreData ?? initialData;
  if (data.image_type && !imageFailed) {
    return (
      <PreviewPane entry={entry} size={data.size} actions={download}>
        <ImagePreview id={id} path={path} name={entry.name} onError={failImage} />
      </PreviewPane>
    );
  }

  const noPreview = data.image_too_large ? t("errors.app_data_too_large")
    : imageFailed && data.text == null ? t("appData.imageFailed")
    : data.binary && data.text == null ? t("appData.binaryNotShown") : null;
  if (noPreview) {
    return (
      <PreviewPane entry={entry} size={data.size} actions={download}>
        <p className="p-4 text-sm text-muted-foreground">{noPreview}</p>
      </PreviewPane>
    );
  }

  function loadMore() {
    if (more.isFetching) return;
    if (moreRequested) void more.refetch();
    else setMoreRequested(true);
  }

  return (
    <TextPreview
      entry={entry}
      content={data}
      download={download}
      loadMore={moreData ? undefined : loadMore}
      loadingMore={moreRequested && more.isFetching}
      loadMoreError={moreRequested ? more.error : null}
    />
  );
}

function ImagePreview({ id, path, name, onError }: { id: string; path: string; name: string; onError: () => void }) {
  const { t } = useTranslation();
  const [src, setSrc] = useState<string>();

  useEffect(() => {
    const controller = new AbortController();
    let objectUrl: string | undefined;

    void customFetch<Blob>(getGetAppDataImageApiV1AppsIdDataImageGetUrl(id, { path }), { signal: controller.signal })
      .then((image) => {
        if (controller.signal.aborted) return;
        if (!IMAGE_TYPES.has(image?.type)) {
          onError();
          return;
        }
        objectUrl = URL.createObjectURL(image);
        setSrc(objectUrl);
      })
      .catch(() => {
        if (!controller.signal.aborted) onError();
      });

    return () => {
      controller.abort();
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [id, path, onError]);

  if (!src) return <p role="status" className="p-4 text-sm text-muted-foreground">{t("common.loading")}</p>;
  return (
    <div className="flex min-h-0 flex-1 items-center justify-center p-4">
      <img
        className="max-h-full min-h-0 max-w-full object-contain"
        src={src}
        alt={name}
        onError={onError}
      />
    </div>
  );
}

function TextPreview({
  entry, content, download, loadMore, loadingMore, loadMoreError,
}: {
  entry: AppDataEntry;
  content: AppDataContentResponse;
  download: ReactNode;
  loadMore?: () => void;
  loadingMore: boolean;
  loadMoreError: unknown;
}) {
  const { t } = useTranslation();
  const [showFormatted, setShowFormatted] = useState(false);
  const [copyResult, setCopyResult] = useState<boolean>();
  const text = content.text ?? "";
  const language = getFiletypeFromFileName(entry.name);
  const canFormat = useMemo(() => {
    if (language !== "json" || content.limited) return false;
    try {
      JSON.parse(text);
      return true;
    } catch {
      return false;
    }
  }, [content.limited, language, text]);
  const contents = useMemo(() => showFormatted && canFormat ? formatJson(text) : text, [canFormat, showFormatted, text]);
  const name = entry.name;
  const file = useMemo(() => ({
    name,
    contents,
    lang: Object.hasOwn(bundledLanguages, language) ? language : "text" as const,
  }), [contents, language, name]);

  return (
    <PreviewPane entry={entry} size={content.size} actions={
      <>
        {canFormat ? (
          <div role="group" aria-label={t("appData.display")} className="flex rounded-md border border-muted-foreground">
            <Button variant={showFormatted ? "default" : "ghost"} size="sm" className="focus-visible:z-10 focus-visible:ring-foreground" aria-pressed={showFormatted} onClick={() => setShowFormatted(true)}>
              {t("appData.formatted")}
            </Button>
            <Button variant={showFormatted ? "ghost" : "default"} size="sm" className="focus-visible:z-10 focus-visible:ring-foreground" aria-pressed={!showFormatted} onClick={() => setShowFormatted(false)}>
              {t("appData.original")}
            </Button>
          </div>
        ) : null}
        <Button variant="outline" size="sm" className="border-muted-foreground focus-visible:ring-foreground" onClick={async () => setCopyResult(await copyText(text))}>
          {t("appData.copy")}
        </Button>
        {download}
        {copyResult !== undefined ? <span role="status" className="text-xs text-muted-foreground">{copyResult ? t("appData.copied") : t("appData.copyFailed")}</span> : null}
      </>
    }>
      {content.limited ? (
        <div className="flex shrink-0 flex-wrap items-center gap-2 border-b border-border bg-subtle px-4 py-2">
          <p role="note" className="text-sm text-muted-foreground">{loadMore ? t("appData.previewLimited") : t("appData.largePreviewLimited")}</p>
          {loadMore ? <Button variant="outline" size="sm" className="border-muted-foreground focus-visible:ring-foreground" aria-busy={loadingMore} onClick={loadMore}>{t("appData.loadMore")}</Button> : null}
        </div>
      ) : null}
      {loadingMore ? <p role="status" className="sr-only">{t("common.loading")}</p> : null}
      {loadMoreError ? <div className="px-4 py-2"><ApiErrorAlert error={loadMoreError} /></div> : null}
      <div className="min-h-0 flex-1 overflow-auto">
        <File file={file} options={fileOptions} disableWorkerPool />
      </div>
    </PreviewPane>
  );
}
