import { vi } from "vitest";

export function deferDownload(path: string) {
  let release!: () => void;
  const pending = new Promise<void>((resolve) => { release = resolve; });
  let markBodyRead!: () => void;
  const bodyRead = new Promise<void>((resolve) => { markBodyRead = resolve; });
  let signal: AbortSignal | null | undefined;
  const originalFetch = globalThis.fetch;

  // Deliver the body even after cancellation to exercise the guard before saving.
  const spy = vi.spyOn(globalThis, "fetch").mockImplementation(async (input, options) => {
    if (typeof input !== "string" || !input.startsWith(`${path}?`)) return originalFetch(input, options);
    signal = options?.signal;
    await pending;
    const response = new Response("file", { headers: { "Content-Type": "application/octet-stream" } });
    const readBlob = response.blob.bind(response);
    response.blob = async () => {
      const blob = await readBlob();
      markBodyRead();
      return blob;
    };
    return response;
  });

  return {
    get signal() { return signal; },
    release,
    bodyRead,
    restore: () => spy.mockRestore(),
  };
}
