import { describe, expect, it } from "vitest";

import { parseRange } from "../src/range";

describe("parseRange", () => {
  it.each([
    ["bytes=0-499", { start: 0, end: 499 }],
    ["bytes=500-999", { start: 500, end: 999 }],
    ["bytes=0-0", { start: 0, end: 0 }],
    ["bytes=999-999", { start: 999, end: 999 }],
    ["bytes=900-", { start: 900, end: 999 }],
    ["bytes=0-", { start: 0, end: 999 }],
    ["bytes=-100", { start: 900, end: 999 }],
    ["bytes=-5000", { start: 0, end: 999 }],
    ["bytes=990-5000", { start: 990, end: 999 }],
    [" bytes=10-20 ", { start: 10, end: 20 }],
  ])("reads %j of a 1000 byte file", (header, expected) => {
    expect(parseRange(header, 1000)).toEqual(expected);
  });

  it.each(["bytes=1000-", "bytes=1000-1001", "bytes=5000-6000", "bytes=-0"])(
    "finds %j unsatisfiable in a 1000 byte file",
    (header) => {
      expect(parseRange(header, 1000)).toBe("unsatisfiable");
    },
  );

  it.each([
    null,
    "",
    "bytes=-",
    "bytes=20-10",
    "bytes=0-10,20-30",
    "items=0-10",
    "bytes=a-b",
    "bytes=1.5-2",
    "bytes=-1-2",
    "bytes 0-10",
    "bytes=99999999999999999999-",
  ])("serves the whole file for %j", (header) => {
    expect(parseRange(header, 1000)).toBeNull();
  });

  it("has nothing to offer from an empty file", () => {
    expect(parseRange("bytes=0-", 0)).toBe("unsatisfiable");
    expect(parseRange("bytes=-10", 0)).toBe("unsatisfiable");
  });
});
