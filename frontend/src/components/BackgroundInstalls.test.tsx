import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { HttpResponse, http } from "msw";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { AppJobInfo } from "@/api/generated/models";
import { AppJobDialog } from "@/components/AppJobDialog";
import { BackgroundInstalls } from "@/components/BackgroundInstalls";
import { Toaster } from "@/components/ui/toaster";
import { unwatchInstall, watchInstall } from "@/lib/backgroundInstalls";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";
import { startJob } from "@/test/startJob";

const RUNNING: AppJobInfo = { ...startJob, id: "job-1", app_id: "palmimo.face", kind: "install", state: "running", step: "sync" };

let job: AppJobInfo;

function renderHost(onOpenApp = vi.fn()) {
  renderWithProviders(
    <>
      <BackgroundInstalls onOpenApp={onOpenApp} />
      <Toaster />
    </>,
  );
  act(() => watchInstall({ jobId: "job-1", name: "Face" }));
  return onOpenApp;
}

describe("BackgroundInstalls", () => {
  beforeEach(() => {
    job = RUNNING;
    server.use(http.get("*/api/v1/apps/jobs/job-1", () => HttpResponse.json(job)));
  });

  afterEach(() => {
    act(() => unwatchInstall("job-1"));
  });

  it("announces a finished install once and opens the app from the toast", async () => {
    const user = userEvent.setup();
    const onOpenApp = renderHost();
    job = { ...RUNNING, state: "done" };

    expect(await screen.findByText("Face is installed", undefined, { timeout: 3_000 })).toBeInTheDocument();
    expect(screen.getAllByText("Face is installed")).toHaveLength(1);
    await user.click(screen.getByRole("button", { name: "View app" }));
    expect(onOpenApp).toHaveBeenCalledWith("palmimo.face");
  });

  it.each([
    ["a failed install", { state: "failed", error: "disk full" }, "Face could not be installed"],
    ["an install that needs follow-up", { state: "done", error: "could not remove old files" }, "Face is installed, but needs follow-up"],
  ])("shows the full message of %s from the toast", async (_name, result, message) => {
    const user = userEvent.setup();
    renderHost();
    job = { ...RUNNING, ...result };

    expect(await screen.findByText(message, undefined, { timeout: 3_000 })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Show details" }));
    expect(await within(await screen.findByRole("alertdialog")).findByText(new RegExp(result.error))).toBeInTheDocument();
  });

  it("stays silent about a job the Portal no longer knows", async () => {
    let calls = 0;
    server.use(
      http.get("*/api/v1/apps/jobs/job-1", () => {
        calls += 1;
        return HttpResponse.json({ error: { code: "job_not_found", params: {} } }, { status: 404 });
      }),
    );
    renderHost();

    await waitFor(() => expect(calls).toBe(1));
    await act(() => new Promise((resolve) => setTimeout(resolve, 100)));
    expect(screen.queryByText(/^Face/)).not.toBeInTheDocument();
  });
});

describe("AppJobDialog onCloseRunning", () => {
  it.each([
    ["running", 1],
    ["failed", 0],
  ])("for a %s job is called %i times on close", async (state, times) => {
    const user = userEvent.setup();
    const onCloseRunning = vi.fn();
    server.use(http.get("*/api/v1/apps/jobs/job-1", () => HttpResponse.json({ ...RUNNING, state, error: state === "failed" ? "disk full" : null })));
    renderWithProviders(<AppJobDialog jobId="job-1" title="Face" onClose={vi.fn()} onCloseRunning={onCloseRunning} onDone={vi.fn()} />);

    await screen.findByText(state === "failed" ? /disk full/ : "Syncing dependencies");
    await user.click(screen.getByRole("button", { name: "Close" }));
    expect(onCloseRunning).toHaveBeenCalledTimes(times);
  });
});
