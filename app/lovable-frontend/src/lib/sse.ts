export interface SSEParser {
  feed(chunk: Uint8Array | string): void;
  flush(): void;
}

export type SSEEventHandler = (event: string, data: unknown) => void;
export type SSEParseErrorHandler = (raw: string, event: string, error: unknown) => void;

/**
 * Zero-dependency, streaming Server-Sent Events parser.
 * - Handles arbitrary byte/string chunk boundaries, including \n\n and \r\n\r\n split across chunks.
 * - Preserves partial multi-byte UTF-8 sequences via TextDecoder({ stream: true }).
 * - Joins multi-line `data:` fields with `\n`.
 * - Ignores comment lines (e.g. `: heartbeat`).
 * - Never throws on malformed JSON payloads.
 */
export function createSSEParser(
  onEvent: SSEEventHandler,
  onParseError?: SSEParseErrorHandler
): SSEParser {
  const decoder = new TextDecoder("utf-8");
  let buffer = "";
  let trailingCR = false;

  const dispatchBlock = (block: string) => {
    if (!block) return;
    let eventName = "message";
    const dataLines: string[] = [];

    for (const line of block.split("\n")) {
      if (!line || line.startsWith(":")) {
        // Comment / heartbeat or empty line
        continue;
      }
      const colonIdx = line.indexOf(":");
      const field = colonIdx === -1 ? line : line.slice(0, colonIdx);
      let value = colonIdx === -1 ? "" : line.slice(colonIdx + 1);
      if (value.startsWith(" ")) {
        value = value.slice(1);
      }

      if (field === "event") {
        eventName = value.trim() || "message";
      } else if (field === "data") {
        dataLines.push(value);
      }
      // Ignore id / retry / unknown fields safely
    }

    if (dataLines.length === 0) return;
    const raw = dataLines.join("\n");
    try {
      const parsed: unknown = JSON.parse(raw);
      onEvent(eventName, parsed);
    } catch (err) {
      if (onParseError) {
        onParseError(raw, eventName, err);
      }
    }
  };

  const appendText = (text: string) => {
    if (!text) return;
    let normalized = text;
    if (trailingCR) {
      if (normalized.startsWith("\n")) {
        normalized = normalized.slice(1);
      }
      trailingCR = false;
    }
    if (normalized.endsWith("\r")) {
      trailingCR = true;
      normalized = normalized.slice(0, -1) + "\n";
    }
    normalized = normalized.replace(/\r\n/g, "\n").replace(/\r/g, "\n");
    buffer += normalized;

    let sepIdx = buffer.indexOf("\n\n");
    while (sepIdx !== -1) {
      const block = buffer.slice(0, sepIdx);
      buffer = buffer.slice(sepIdx + 2);
      dispatchBlock(block);
      sepIdx = buffer.indexOf("\n\n");
    }
  };

  return {
    feed(chunk: Uint8Array | string) {
      if (typeof chunk === "string") {
        appendText(chunk);
      } else if (chunk.byteLength > 0) {
        appendText(decoder.decode(chunk, { stream: true }));
      }
    },
    flush() {
      const tail = decoder.decode();
      if (tail) {
        appendText(tail);
      }
      trailingCR = false;
      if (buffer.trim()) {
        dispatchBlock(buffer);
      }
      buffer = "";
    },
  };
}

export async function consumeSSEStream(
  stream: ReadableStream<Uint8Array>,
  onEvent: SSEEventHandler,
  onParseError?: SSEParseErrorHandler
): Promise<void> {
  const parser = createSSEParser(onEvent, onParseError);
  const reader = stream.getReader();
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      if (value) parser.feed(value);
    }
    parser.flush();
  } finally {
    reader.releaseLock();
  }
}
