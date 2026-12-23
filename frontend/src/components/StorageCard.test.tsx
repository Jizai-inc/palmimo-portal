import { screen } from "@testing-library/react";
import { expect, it } from "vitest";

import { getGetStatusApiV1SystemStatusGetMockHandler } from "@/api/generated/system/system.msw";
import { StorageCard } from "@/components/StorageCard";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";
import { systemStatus } from "@/test/systemStatusFixture";

const LOW_HINT = "Storage is almost full. Delete apps you don't use to free up space.";

it("shows free and total storage with the used share", async () => {
  server.use(getGetStatusApiV1SystemStatusGetMockHandler(systemStatus({ disk_free_bytes: 8_000_000_000 })));
  renderWithProviders(<StorageCard />);

  expect(await screen.findByText("8 GB free of 32 GB")).toBeInTheDocument();
  expect(screen.getByRole("meter", { name: "Storage used" })).toHaveAttribute("aria-valuenow", "75");
  expect(screen.queryByText(LOW_HINT)).not.toBeInTheDocument();
});

it("suggests deleting apps below 1 GB free", async () => {
  server.use(getGetStatusApiV1SystemStatusGetMockHandler(systemStatus({ disk_free_bytes: 999_000_000 })));
  renderWithProviders(<StorageCard />);

  expect(await screen.findByText(LOW_HINT)).toBeInTheDocument();
});
