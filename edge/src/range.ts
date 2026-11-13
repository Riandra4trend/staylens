/**
 * Byte ranges (RFC 9110 section 14), so browsers can seek inside the preview films.
 *
 * The assets binding answers a Range request with the complete file, so the Worker cuts the
 * requested window out itself. Only a single range is honoured; a request for several ranges
 * gets the whole file, which the specification allows.
 */

export interface ByteRange {
  /** First byte, inclusive. */
  start: number;
  /** Last byte, inclusive. */
  end: number;
}

/**
 * The window a Range header asks for in a file of `size` bytes.
 * `null`: no usable range, serve the whole file. `"unsatisfiable"`: answer 416.
 */
export function parseRange(header: string | null, size: number): ByteRange | "unsatisfiable" | null {
  if (header === null || !Number.isSafeInteger(size) || size < 0) {
    return null;
  }
  const match = /^bytes=(\d*)-(\d*)$/.exec(header.trim());
  if (match === null) {
    return null;
  }
  const [first, last] = [match[1] ?? "", match[2] ?? ""];
  if (first === "" && last === "") {
    return null;
  }
  if (first === "") {
    // "bytes=-N": the final N bytes.
    const length = Number(last);
    if (!Number.isSafeInteger(length)) {
      return null;
    }
    return length === 0 || size === 0
      ? "unsatisfiable"
      : { start: Math.max(0, size - length), end: size - 1 };
  }
  const start = Number(first);
  const end = last === "" ? size - 1 : Number(last);
  if (!Number.isSafeInteger(start) || !Number.isSafeInteger(end) || (last !== "" && end < start)) {
    return null;
  }
  return start >= size ? "unsatisfiable" : { start, end: Math.min(end, size - 1) };
}
