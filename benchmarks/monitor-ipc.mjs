// Send one request at a time so a full pipe or a queued response cannot hide latency.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { createHash } from "node:crypto";
import { once } from "node:events";
import { createInterface } from "node:readline";

const child = spawn("python", ["-B", "benchmarks/monitor_ticks.py"], { stdio: ["pipe", "pipe", "inherit"] });
const closed = once(child, "close");
const lines = createInterface({ input: child.stdout, crlfDelay: Infinity })[Symbol.asyncIterator]();
const digest = createHash("sha256");
try {
  for (const size of [20, 100, 300]) {
    const times = [];
    let first;
    for (let i = -5; i < 101; i++) {
      const start = performance.now();
      child.stdin.write(size + "\n");
      const { value: line, done } = await lines.next();
      assert.ok(!done, "Python stopped before sending a result");
      const event = JSON.parse(line);
      if (i >= 0) times.push(performance.now() - start);

      if (first === undefined) {
        first = line;
        assert.equal(event.event, "monitorTick");
        const { rows, ...payload } = event.payload;
        assert.equal(payload.snapshot.rows.length, size);
        // Normalize only the redundant field. Preserve every snapshot field in the proof.
        if (rows !== undefined) assert.deepEqual(rows, payload.snapshot.rows);
        digest.update(JSON.stringify({ ...event, payload }));
      } else {
        assert.equal(line, first);
      }
    }
    if (process.argv.includes("--stats")) {
      times.sort((a, b) => a - b);
      console.log(JSON.stringify({ rows: size, jsonBytes: Buffer.byteLength(first), medianMs: times[50], p95Ms: times[95] }));
    }
  }
} finally {
  child.stdin.end();
}
assert.equal((await lines.next()).done, true);
assert.equal((await closed)[0], 0);
console.log(digest.digest("hex"));
