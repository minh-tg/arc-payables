"""Requests for the same data at the same moment share one answer, and never an outdated one."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

NODE = shutil.which("node")
APP = Path(__file__).resolve().parents[1] / "src/arc_payables/web/app.js"

HARNESS = """
import assert from 'node:assert/strict';
const staffSession = {mode: 'demo', csrf: null};
const usesOIDC = () => false, apiKey = () => key, approvalToken = () => 'token', uuid4 = () => 'id';
class ApiError extends Error { constructor(status, detail) { super(String(status)); this.status = status; } }
let key = '', sent = [], now = 0;
const performance = {now: () => now};
const fetch = (path, options) => new Promise((resolve) => sent.push({path, method: options.method,
  answer: (body, ok = true) => resolve({ok, status: ok ? 200 : 500, headers: new Map(), text: async () => JSON.stringify(body)})}));
const paths = () => sent.map((request) => `${request.method} ${request.path}`);
SOURCE

const [first, second] = [api('/a'), api('/a')];
api('/b');
assert.deepEqual(paths(), ['GET /a', 'GET /b']);
sent[0].answer({rows: [1]});
const [mine, yours] = await Promise.all([first, second]);
mine.rows.push(2);
assert.deepEqual(yours, {rows: [1]}, 'one page must not change what the other shows');

sent = [];
const before = api('/a');
const write = api('/pay', {method: 'POST'});
const during = api('/a');
sent[1].answer({});
await write;
const after = api('/a');
assert.deepEqual(paths(), ['GET /a', 'POST /pay', 'GET /a', 'GET /a']);
sent[0].answer('old'); sent[2].answer('unsure'); sent[3].answer('new');
assert.deepEqual([await before, await during, await after], ['old', 'unsure', 'new']);

sent = [];
const failing = [api('/a'), api('/a')];
sent[0].answer({}, false);
for (const request of failing) await assert.rejects(request, {status: 500});
api('/a');
assert.equal(sent.length, 2, 'a failed answer is not kept');

sent = [];
api('/stalled');
now += 999;
api('/stalled');
assert.equal(sent.length, 1);
now += 1;
const retry = api('/stalled');
assert.equal(sent.length, 2, 'a request that never answers must not hold up the next one');
sent[1].answer('fresh');
assert.equal(await retry, 'fresh');

sent = [];
api('/c');
key = 'other-person';
api('/c');
assert.equal(sent.length, 2, 'another key is another request');
"""


@pytest.mark.skipif(NODE is None, reason="node is required for console behavior checks")
def test_simultaneous_reads_share_one_request(tmp_path):
    source = APP.read_text()
    match = re.search(r"const SHARED_FOR_MS = .*?\nexport async function api\(.*?\n\}\n", source, re.S)
    assert match, "Could not locate the request helper"
    script = tmp_path / "requests.mjs"
    script.write_text(HARNESS.replace("SOURCE", match.group().replace("export async", "async")))
    result = subprocess.run([NODE, str(script)], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
