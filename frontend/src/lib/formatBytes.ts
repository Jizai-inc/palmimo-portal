const UNITS = [
  ["GB", 1_000_000_000],
  ["MB", 1_000_000],
  ["KB", 1_000],
] as const;

export function formatBytes(bytes: number, locale: string): string {
  const [unit, divisor] = UNITS.find(([, size]) => bytes >= size) ?? (["B", 1] as const);
  const value = bytes / divisor;
  const formatted = value.toLocaleString(locale, {
    maximumFractionDigits: value < 10 && unit !== "B" ? 1 : 0,
  });
  return `${formatted} ${unit}`;
}
