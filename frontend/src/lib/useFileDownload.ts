import { useMutation } from "@tanstack/react-query";
import { useEffect, useRef } from "react";

import { downloadFile } from "@/api/client";

export function useFileDownload() {
  const active = useRef<AbortController | null>(null);
  const { mutate, reset, variables, isPending, error } = useMutation({
    mutationFn: ({ url, filename, signal }: { url: string; filename: string; signal: AbortSignal }) =>
      downloadFile(url, filename, signal),
  });

  useEffect(() => () => active.current?.abort(), []);

  function start(url: string, filename: string) {
    active.current?.abort();
    const controller = new AbortController();
    active.current = controller;
    mutate({ url, filename, signal: controller.signal });
  }

  function cancel() {
    active.current?.abort();
    active.current = null;
    reset();
  }

  return { start, cancel, url: variables?.url, isPending, error };
}
