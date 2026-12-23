import { act, screen, waitFor } from "@testing-library/react";
import { HttpResponse, http } from "msw";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { AppJobDialog } from "@/components/AppJobDialog";
import { renderWithProviders } from "@/test/render";
import { startJob } from "@/test/startJob";
import { server } from "@/test/server";

function jsonError(status: number, code: string) {
  return HttpResponse.json({ error: { code, params: {} } }, { status });
}

describe("AppJobDialog", () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("reports job completion while its progress dialog is hidden", async () => {
    server.use(http.get("*/api/v1/apps/jobs/job-1", () =>
      HttpResponse.json({ id: "job-1", kind: "delete", state: "done", error: null }),
    ));
    const onDone = vi.fn();

    renderWithProviders(
      <AppJobDialog jobId="job-1" title="palmimo-teleop" visible={false} onClose={vi.fn()} onDone={onDone} />,
    );
    await act(() => vi.advanceTimersByTimeAsync(0));

    expect(onDone).toHaveBeenCalledWith(expect.objectContaining({ id: "job-1", state: "done" }));
    expect(screen.queryByRole("alertdialog", { hidden: true })).not.toBeInTheDocument();
  });

  it("shows leftover paths as a warning when a delete job completes", async () => {
    const detail = "could not remove /var/lib/palmimo/app-data-trash/jold";
    server.use(
      http.get("*/api/v1/apps/jobs/:jobId", () =>
        HttpResponse.json({ id: "job-1", kind: "delete", state: "done", error: detail }),
      ),
    );

    renderWithProviders(<AppJobDialog jobId="job-1" title="palmimo-teleop" onClose={vi.fn()} onDone={vi.fn()} />);
    await act(() => vi.advanceTimersByTimeAsync(0));

    expect(await screen.findByRole("alert")).toHaveTextContent(detail);
    expect(screen.getByRole("status")).toHaveTextContent("Completed");
    expect(screen.getByRole("button", { name: "Close" })).toBeInTheDocument();
  });

  it("shows a terminal message and stops polling when the job endpoint answers 404", async () => {
    let callCount = 0;
    server.use(
      http.get("*/api/v1/apps/jobs/:jobId", () => {
        callCount += 1;
        return jsonError(404, "job_not_found");
      }),
    );
    const onDone = vi.fn();

    renderWithProviders(<AppJobDialog jobId="job-1" title="palmimo-teleop" onClose={vi.fn()} onDone={onDone} />);
    await act(() => vi.advanceTimersByTimeAsync(0));

    expect(await screen.findByText("This job is no longer known to the Portal")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Close" })).toBeInTheDocument();
    expect(onDone).not.toHaveBeenCalled();

    const callsAfterFirstError = callCount;
    // Without the refetchInterval fix, react-query keeps the previous (nonexistent) cached
    // "running" data around on a fetch error and keeps polling forever.
    await act(() => vi.advanceTimersByTimeAsync(5_000));
    expect(callCount).toBe(callsAfterFirstError);
  });

  describe("losing contact with a running job", () => {
    const running = { ...startJob, id: "job-1", kind: "install", state: "running", step: "sync" };

    /** Serves a running job once, then whatever `later` returns. */
    function renderJob(later: () => Response) {
      let calls = 0;
      server.use(
        http.get("*/api/v1/apps/jobs/job-1", () => {
          calls += 1;
          return calls === 1 ? HttpResponse.json(running) : later();
        }),
      );
      const onDone = vi.fn();
      renderWithProviders(<AppJobDialog jobId="job-1" title="Face" onClose={vi.fn()} onDone={onDone} />);
      return onDone;
    }

    it.each([
      ["a dropped connection", () => HttpResponse.error()],
      ["a server error", () => jsonError(500, "http_error")],
    ])("keeps polling after %s and reports the job done", async (_name, failure) => {
      let failed = false;
      const onDone = renderJob(() => {
        if (failed) return HttpResponse.json({ ...running, state: "done" });
        failed = true;
        return failure();
      });
      expect(await screen.findByText("Syncing dependencies")).toBeInTheDocument();
      await act(() => vi.advanceTimersByTimeAsync(3_000));

      await waitFor(() => expect(onDone).toHaveBeenCalledOnce());
    });

    it("goes from reconnecting to not answering while polls keep failing", async () => {
      renderJob(() => HttpResponse.error());
      await screen.findByText("Syncing dependencies");

      await act(() => vi.advanceTimersByTimeAsync(10_000));
      expect(screen.getByText("Reconnecting to Palmimo…")).toBeInTheDocument();
      await act(() => vi.advanceTimersByTimeAsync(2 * 60 * 1000));
      expect(screen.getByText("Palmimo isn't answering")).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Check again" })).toBeInTheDocument();
    });

    it("offers a login instead of a progress bar when the session ends", async () => {
      renderJob(() => jsonError(401, "not_authenticated"));
      await screen.findByText("Syncing dependencies");
      await act(() => vi.advanceTimersByTimeAsync(1_500));

      expect(await screen.findByText("Your session ended")).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Log in" })).toBeInTheDocument();
      expect(screen.queryByRole("progressbar")).not.toBeInTheDocument();
    });

    it("shows the elapsed time and the duration hint while an install runs", async () => {
      renderJob(() => HttpResponse.json(running));
      await screen.findByText("Syncing dependencies");
      await act(() => vi.advanceTimersByTimeAsync(65_000));

      expect(screen.getByText(/^Elapsed 1:\d\d$/)).toBeInTheDocument();
      expect(screen.getByText("Large apps can take about 10 minutes.")).toBeInTheDocument();
    });
  });

  // git stderr tail instead of the same "check your PAT's scope" guidance a synchronous
  // preview/install 403 already gets from ApiErrorAlert.
  it("shows the PAT-scope guidance for a failed job with a git_credential_rejected error_code", async () => {
    server.use(
      http.get("*/api/v1/apps/jobs/:jobId", () =>
        HttpResponse.json({
          id: "job-1",
          app_id: "git.palmimo-teleop",
          kind: "update",
          state: "failed",
          step: "fetch",
          error: "git clone exited 128: fatal: unable to access: The requested URL returned error: 403",
          error_code: "git_credential_rejected",
          started_at: 0,
          finished_at: 1,
          lock_generated: false,
          dropped_bindings: [],
          dropped_params: [],
        }),
      ),
    );

    renderWithProviders(<AppJobDialog jobId="job-1" title="palmimo-teleop" onClose={vi.fn()} onDone={vi.fn()} />);
    await act(() => vi.advanceTimersByTimeAsync(0));

    expect(await screen.findByText(/Git credentials were rejected/)).toBeInTheDocument();
  });
});

it.each(["firmware", "assets", "launch"])("renders localized start progress for %s", async (step) => {
  server.use(http.get("*/api/v1/apps/jobs/start-1", () => HttpResponse.json({ ...startJob, step })));
  renderWithProviders(<AppJobDialog jobId="start-1" title="Face" onClose={vi.fn()} onDone={vi.fn()} />);
  expect(await screen.findByRole("progressbar")).toBeInTheDocument();
  await waitFor(() => {
    expect(screen.getByRole("status")).not.toBeEmptyDOMElement();
    expect(screen.getByRole("status").textContent).not.toBe(step);
  });
});

it("shows a warning on a successful start", async () => {
  server.use(http.get("*/api/v1/apps/jobs/start-1", () => HttpResponse.json({ ...startJob, state: "done", warning: "absent" })));
  const done = vi.fn();
  renderWithProviders(<AppJobDialog jobId="start-1" title="Face" onClose={vi.fn()} onDone={done} />);
  expect(await screen.findByRole("alert")).not.toBeEmptyDOMElement();
  expect(screen.getByRole("alertdialog")).toBeInTheDocument();
  expect(done).toHaveBeenCalledOnce();
});

it.each([
  ["install", "Face assets have not been installed yet"],
  ["update", "Face assets have not been installed yet. could not remove old app files"],
  ["delete", "could not remove display assets for zip.face"],
] as const)("shows the face asset warning for a completed %s job in the cleanup alert", async (kind, error) => {
  server.use(http.get("*/api/v1/apps/jobs/job-1", () => HttpResponse.json({
    ...startJob, id: "job-1", kind, state: "done", error,
  })));
  renderWithProviders(<AppJobDialog jobId="job-1" title="Face" onClose={vi.fn()} onDone={vi.fn()} />);
  expect(await screen.findByRole("alert")).toHaveTextContent(error);
  expect(screen.getByRole("status")).toHaveTextContent("Completed");
});
