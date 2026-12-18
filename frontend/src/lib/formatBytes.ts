export function formatBytes(bytes: number, locale: string): string {
  const unit = bytes >= 1_000_000 ? "MB" : bytes >= 1_000 ? "KB" : "B";
  const value = bytes / (unit === "MB" ? 1_000_000 : unit === "KB" ? 1_000 : 1);
  const formatted = value.toLocaleString(locale, {
    maximumFractionDigits: value < 10 && unit !== "B" ? 1 : 0,
  });
  return `${formatted} ${unit}`;
}
