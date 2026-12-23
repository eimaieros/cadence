/**
 * Server-sent events, from the text of a stream as it arrives.
 *
 * Lines may end in \n, \r\n or \r, and a chunk may end anywhere: in the middle
 * of an event, or of a line ending.
 */

export interface SseEvent {
  /** The `event:` field, or `"message"` when the frame omits it. */
  event: string;
  /** The `data:` field. Multiple `data:` lines are joined with newlines, per spec. */
  data: string;
}

export class SseParser {
  private buffer = "";
  private pendingCR = false;

  /** Takes the next chunk, and gives the events that are complete with it. */
  push(chunk: string): SseEvent[] {
    // A \r at the end may be half of a \r\n. Counted as a line ending of its own,
    // the \n that follows would make a blank line, and end the event early.
    let normalised = "";
    if (this.pendingCR) {
      normalised = "\n";
      if (chunk.startsWith("\n")) chunk = chunk.slice(1);
      this.pendingCR = false;
    }
    if (chunk.endsWith("\r")) {
      this.pendingCR = true;
      chunk = chunk.slice(0, -1);
    }
    normalised += chunk.replace(/\r\n/g, "\n").replace(/\r/g, "\n");
    this.buffer += normalised;

    const parts = this.buffer.split("\n\n");
    this.buffer = parts.pop() ?? "";

    const out: SseEvent[] = [];
    for (const part of parts) {
      const e = parseFrame(part);
      if (e) out.push(e);
    }
    return out;
  }

  /** What is left at the end, from a server that didn't close its last event. */
  flush(): SseEvent[] {
    if (this.pendingCR) {
      this.buffer += "\n";
      this.pendingCR = false;
    }
    const rest = this.buffer;
    this.buffer = "";
    const e = rest.trim() ? parseFrame(rest) : null;
    return e ? [e] : [];
  }
}

/** One frame — the text between two blank lines — into an event, or null. */
function parseFrame(frame: string): SseEvent | null {
  let event = "message";
  const data: string[] = [];

  for (const line of frame.split("\n")) {
    if (line.startsWith(":")) continue; // a comment, to keep the connection open

    const i = line.indexOf(":");
    const field = i === -1 ? line : line.slice(0, i);
    // One space after the colon isn't part of the value. A second one is.
    let value = i === -1 ? "" : line.slice(i + 1);
    if (value.startsWith(" ")) value = value.slice(1);

    if (field === "event") event = value.trim();
    else if (field === "data") data.push(value);
  }

  if (!data.length) return null;
  return { event, data: data.join("\n") };
}
