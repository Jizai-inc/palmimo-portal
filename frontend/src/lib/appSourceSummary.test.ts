import { describe, expect, it } from "vitest";

import i18n from "@/i18n";
import { appSourceLabel } from "@/lib/appSourceSummary";

describe("appSourceLabel", () => {
  it.each([
    [{ type: "git", url: "https://github.com/alice/teleop.git" }, "From GitHub: alice/teleop"],
    [{ type: "git", url: "https://gitlab.com/alice/teleop" }, "From alice/teleop"],
    [{ type: "git", url: "not a url" }, "From not a url"],
    [{ type: "zip", url: null }, "Uploaded as a ZIP"],
  ] as const)("describes %o as %s", (source, expected) => {
    expect(appSourceLabel(i18n.t.bind(i18n), source)).toBe(expected);
  });
});
