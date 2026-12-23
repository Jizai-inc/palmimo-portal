import type { TFunction } from "i18next";

import type { AppSourceInfo } from "@/api/generated/models";

/** Host and `owner/repo` from a git URL, `.git` suffix stripped. `null` for a URL with fewer than
 * two path segments (not a shape any real app source has). */
function parseRepo(url: string): { host: string; repo: string } | null {
  let parsed: URL;
  try {
    parsed = new URL(url);
  } catch {
    return null;
  }
  const parts = parsed.pathname.split("/").filter(Boolean);
  if (parts.length < 2) return null;
  return { host: parsed.hostname, repo: `${parts[0]}/${parts[1].replace(/\.git$/, "")}` };
}

/** Where a non-official app's code came from. */
export function appSourceLabel(t: TFunction, source: Pick<AppSourceInfo, "type" | "url">): string {
  if (source.type === "zip") return t("apps.sourceZip");
  const parsed = source.url ? parseRepo(source.url) : null;
  if (parsed?.host === "github.com") return t("apps.sourceGithub", { repo: parsed.repo });
  return t("apps.sourceGit", { repo: parsed?.repo ?? source.url ?? "git" });
}
