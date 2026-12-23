import { useTranslation } from "react-i18next";

import { useGetStatusApiV1SystemStatusGet } from "@/api/generated/system/system";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { formatBytes } from "@/lib/formatBytes";
import { INSTALL_LOW_DISK_BYTES } from "@/lib/storage";

export function InstallStorageNotice() {
  const { t, i18n } = useTranslation();
  const { data: status } = useGetStatusApiV1SystemStatusGet();
  if (!status) return null;

  const free = formatBytes(status.disk_free_bytes, i18n.language);
  if (status.disk_free_bytes >= INSTALL_LOW_DISK_BYTES) {
    return <p className="text-sm text-muted-foreground">{t("storage.installFree", { free })}</p>;
  }
  return (
    <Alert>
      <AlertDescription>{t("storage.installLow", { free })}</AlertDescription>
    </Alert>
  );
}
