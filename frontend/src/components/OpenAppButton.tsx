import { ExternalLink } from "lucide-react";
import { useTranslation } from "react-i18next";

import { Button } from "@/components/ui/button";

export function OpenAppButton({ url }: { url: string }) {
  const { t } = useTranslation();
  return (
    <Button asChild>
      <a href={url} target="_blank" rel="noreferrer">
        {t("apps.openButton")}
        <ExternalLink className="size-3.5" aria-hidden />
      </a>
    </Button>
  );
}
