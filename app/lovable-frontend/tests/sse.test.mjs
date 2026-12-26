import test from "node:test";
import assert from "node:assert/strict";
import { createSSEParser, consumeSSEStream } from "../src/lib/sse.ts";

test("parses events split across arbitrary byte boundaries including \n\n", () => {
  const events = [];
  const parser = createSSEParser((ev, data) => events.push({ ev, data }));
  const full = new TextEncoder().encode(
    'event: thinking\ndata: {"text":"plan"}\n\nevent: token\ndata: {"text":"hello"}\n\n'
  );
  // Feed 1 byte at a time to stress every possible boundary
  for (let i = 0; i < full.length; i++) {
    parser.feed(full.subarray(i, i + 1));
  }
  parser.flush();
  assert.deepEqual(events, [
    { ev: "thinking", data: { text: "plan" } },
    { ev: "token", data: { text: "hello" } },
  ]);
});

test("handles CRLF (\r\n\r\n) split across chunks", () => {
  const events = [];
  const parser = createSSEParser((ev, data) => events.push({ ev, data }));
  parser.feed('event: progress\r');
  parser.feed('\ndata: {"value":3,"max":8}\r');
  parser.feed('\n\r');
  parser.feed('\nevent: done\r\ndata: {}\r\n\r\n');
  parser.flush();
  assert.deepEqual(events, [
    { ev: "progress", data: { value: 3, max: 8 } },
    { ev: "done", data: {} },
  ]);
});

test("ignores heartbeat comments and preserves multi-byte UTF-8 across chunks", () => {
  const events = [];
  const parser = createSSEParser((ev, data) => events.push({ ev, data }));
  const payload = new TextEncoder().encode(
    ': heartbeat\n\nevent: token\ndata: {"text":"café 🚀"}\n\n: keepalive\n\n'
  );
  // Split right inside multi-byte emoji sequence
  const emojiIdx = payload.indexOf(0xf0);
  assert.ok(emojiIdx > 0, "expected 4-byte UTF-8 emoji sequence");
  parser.feed(payload.subarray(0, emojiIdx + 2));
  parser.feed(payload.subarray(emojiIdx + 2));
  parser.flush();
  assert.deepEqual(events, [{ ev: "token", data: { text: "café 🚀" } }]);
});

test("joins multi-line data fields and survives malformed JSON without throwing", () => {
  const events = [];
  const errors = [];
  const parser = createSSEParser(
    (ev, data) => events.push({ ev, data }),
    (raw, ev) => errors.push({ raw, ev })
  );
  parser.feed('event: token\ndata: {\ndata: "text":"multi"\ndata: }\n\n');
  parser.feed('event: broken\ndata: {not valid json\n\n');
  parser.feed('event: done\ndata: {"ok":true}\n\n');
  parser.flush();

  assert.deepEqual(events, [
    { ev: "token", data: { text: "multi" } },
    { ev: "done", data: { ok: true } },
  ]);
  assert.equal(errors.length, 1);
  assert.equal(errors[0].ev, "broken");
});

test("consumeSSEStream reads a ReadableStream end-to-end", async () => {
  const events = [];
  const enc = new TextEncoder();
  const stream = new ReadableStream({
    start(controller) {
      controller.enqueue(enc.encode('event: session\ndata: {"effective_content_mode":"standard"}\n'));
      controller.enqueue(enc.encode('\nevent: done\ndata: {}\n\n'));
      controller.close();
    },
  });
  await consumeSSEStream(stream, (ev, data) => events.push({ ev, data }));
  assert.deepEqual(events, [
    { ev: "session", data: { effective_content_mode: "standard" } },
    { ev: "done", data: {} },
  ]);
});
