import type * as React from "react";
import { useTranslation } from "react-i18next";
import { Toaster as Sonner } from "sonner";

/** Mounted once, in routes/__root.tsx. Toasts carry news that needs no action here and now; anything the user must act on stays on the page. */
export function Toaster() {
  const { t } = useTranslation();
  return (
    <Sonner
      theme="system"
      closeButton
      containerAriaLabel={t("common.notifications")}
      toastOptions={{ closeButtonAriaLabel: t("common.close") }}
      style={
        {
          "--normal-bg": "var(--card)",
          "--normal-text": "var(--card-foreground)",
          "--normal-border": "var(--border)",
          "--border-radius": "var(--radius)",
        } as React.CSSProperties
      }
    />
  );
}
