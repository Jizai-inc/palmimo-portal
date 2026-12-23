export const DISPLAY_ASSET_GROUPS = ["feelings", "answers", "system"] as const;

export type DisplayAssetGroup = (typeof DISPLAY_ASSET_GROUPS)[number];

export function displayAssetGroup(name: string): DisplayAssetGroup {
  if (name.startsWith("system.")) return "system";
  return name === "maru" || name === "batsu" ? "answers" : "feelings";
}
