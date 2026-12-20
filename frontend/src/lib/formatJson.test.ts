import { expect, it } from "vitest";

import { formatJson } from "@/lib/formatJson";

it("indents nested JSON and keeps empty arrays and objects compact", () => {
  const input = ' \n { "a" : [ { "b": [ true , null ] }, { }, [ ] ] } \t';
  expect(formatJson(input)).toBe(`{
  "a": [
    {
      "b": [
        true,
        null
      ]
    },
    {},
    []
  ]
}`);
});

it("preserves whitespace, punctuation, and escapes inside JSON strings", () => {
  const value = String.raw`" a\"b\\c\u0064\/e\t\n { [ , : ] } "`;
  expect(formatJson(`{ "key" : ${value} }`)).toBe(`{\n  "key": ${value}\n}`);
});

it.each(["-0", "1.20E+10", "true", "null"])("keeps scalar JSON %s intact", (value) => {
  expect(formatJson(` \t${value}\n `)).toBe(value);
});
