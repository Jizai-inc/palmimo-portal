import { HttpResponse, http } from "msw";
import { expect, it } from "vitest";

import { downloadAppDataApiV1AppsIdDataDownloadGet } from "@/api/generated/apps/apps";
import { server } from "@/test/server";

it("preserves binary bytes returned by the app data download", async () => {
  const bytes = Uint8Array.of(0, 128, 255);
  server.use(
    http.get("*/api/v1/apps/:id/data/download", () => HttpResponse.arrayBuffer(bytes.buffer)),
  );

  const download = await downloadAppDataApiV1AppsIdDataDownloadGet("zip.test", { path: "binary" });

  expect(new Uint8Array(await download.arrayBuffer())).toEqual(bytes);
});
