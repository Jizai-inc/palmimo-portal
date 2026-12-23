import { expect, it } from "vitest";

import { formatBytes } from "@/lib/formatBytes";

it.each([
  [512, "512 B"],
  [4_096, "4.1 KB"],
  [999_000_000, "999 MB"],
  [1_000_000_000, "1 GB"],
  [3_300_000_000, "3.3 GB"],
  [32_400_000_000, "32 GB"],
])("formats %i bytes as %s", (bytes, expected) => {
  expect(formatBytes(bytes, "en")).toBe(expected);
});
