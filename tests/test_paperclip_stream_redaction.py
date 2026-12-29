"""Split-chunk checks for the run-log secret filter. All secrets are made up.

The stream filter shipped in the redaction patch runs under Node. The
whole-text filter given to it is a small stand-in for server/src/redaction.ts,
which needs Paperclip's source tree: the patch's own extra patterns plus rules
for Bearer, --token and a JSON key, which upstream Paperclip provides.
"""

from __future__ import annotations

from typing import Any

from tests.test_paperclip_zulip_reliability import extract_added_file, run_node

PRELUDE = r"""
const h = await import(urls["helpers.ts"]);
const SECRET = "Zq9vTr4mWx2pLk8nBd6sHc3f";
const MARK = h.REDACTED_EVENT_VALUE;
const whole = (input) => {
  const categories = new Set();
  const text = h.applyExtraSecretPatterns(input, categories)
    .replace(/(\bBearer|--token)(\s+)(?!\*)[^\s*]+/g, `$1$2${MARK}`)
    .replace(/("apiKey"\s*:\s*")(?!\*)[^"\n]+"/g, `$1${MARK}"`);
  if (text !== input) categories.add("stand_in");
  return { text, categories: [...categories] };
};
const run = (parts, stream = "stdout", options = {}) => {
  const filter = h.createStreamingSecretRedactorWithFn(whole, options);
  return parts.map((part) => filter.chunk(stream, part)).join("")
    + filter.finish(stream);
};
const pieces = (text) => [text.slice(0, 8), text.slice(8, 16), text.slice(16)];
const BEGIN = "-----BEGIN " + "RSA PRIVATE KEY-----";
const END = "-----END " + "RSA PRIVATE KEY-----";
"""


def probe(script: str) -> dict[str, Any]:
    helpers = extract_added_file(
        "paperclip-secret-redaction-boundaries.patch",
        "server/src/secret-redaction-helpers.ts",
    )
    return run_node(PRELUDE + script, {"helpers.ts": helpers})


def test_secrets_split_at_every_position_stay_hidden() -> None:
    out = probe(
        r"""
const cases = [
  "AKIAQ7ZKPLM3XNVB2RTD",
  `{"apiKey":"${SECRET}"}`,
  `password: "${SECRET}"`,
  `postgres://app:${SECRET}@db.local/x`,
  `cli --token\n${SECRET}`,
  `Authorization: Bearer\n${SECRET}`,
  `Authorization: Bearer\n\n\n${SECRET}`,
  `{"apiKey":\n"${SECRET}"}`,
  `api_key\n= ${SECRET}`,
  `api_key\n=\n${SECRET}`,
  `${BEGIN}\n${SECRET}\n${END}`,
];
const leaks = [];
let tried = 0;
for (const secretCase of cases) {
  // Below and above the old 512 limit, and above the new limit.
  for (const [pad, limit] of [[0, 65536], [600, 65536], [300, 200]]) {
    const input = "x ".repeat(pad / 2) + "\n" + secretCase + " ;end\n";
    for (let at = 0; at <= input.length; at += 1) {
      for (const stream of ["stdout", "stderr"]) {
        tried += 1;
        const got = run([input.slice(0, at), input.slice(at)], stream,
          { maxLineChars: limit });
        if (/Zq9vTr|Bd6sHc|AKIAQ7|XNVB2/.test(got)) leaks.push([secretCase, at]);
      }
    }
  }
}
return { leaks: leaks.slice(0, 3), tried };
"""
    )
    assert out["leaks"] == []
    assert out["tried"] > 5000


def test_run_ending_inside_a_private_key_leaves_only_a_marker() -> None:
    out = probe(
        r"""
const key = `${BEGIN}\n${(SECRET + "\n").repeat(4)}${END}`;
const bad = [];
for (let at = BEGIN.length; at < key.length; at += 1) {
  const got = run(pieces(key.slice(0, at)), "stderr");
  if (got !== MARK) bad.push([at, got]);
}
return { bad: bad.slice(0, 3) };
"""
    )
    assert out["bad"] == []


def test_over_limit_line_is_dropped_and_still_guards_the_next_line() -> None:
    out = probe(
        r"""
const long = "y".repeat(70000);
const input = `${long} Authorization: Bearer\n${SECRET}\nafter\n`;
const hits = [];
const got = run([input.slice(0, 65000), input.slice(65000, 70010),
  input.slice(70010)], "stdout", { onRedact: (cats) => hits.push(...cats) });
const exact = "z".repeat(65536);
return {
  got,
  overLimit: hits.includes("over_limit_line"),
  exactKept: run([exact + "\n"]) === exact + "\n",
  unfinished: run(["z".repeat(65537)]) === MARK,
  blankDropped: run([`--token\n${" ".repeat(90)}\n${SECRET}\n`], "stdout",
    { maxLineChars: 80 }),
  manyNames: run([...Array(40).fill("refresh the token\n"),
    `--token\n${SECRET}\n`], "stdout", { maxLineChars: 80 }),
};
"""
    )
    marker = "***REDACTED***"
    assert out["got"] == f"{marker}\n{marker}\nafter\n"
    assert out["overLimit"] is True
    assert out["exactKept"] is True
    assert out["unfinished"] is True
    for key in ("blankDropped", "manyNames"):
        assert "Zq9vTr" not in out[key]


def test_random_cuts_match_filtering_in_one_piece() -> None:
    out = probe(
        r"""
const parts = [`cli --token\n${SECRET}`, "Authorization: Bearer", SECRET,
  '"apiKey":', `"${SECRET}"`, "password:", "token", "=", "\n", "\n", " ",
  "plain text", BEGIN, END, "-----", "x".repeat(90)];
let seed = 1;
const random = (n) => (seed = (seed * 48271) % 2147483647) % n;
const different = [];
for (let trial = 0; trial < 4000; trial += 1) {
  let input = "";
  for (let n = random(8) + 1; n > 0; n -= 1) {
    input += parts[random(parts.length)] + ["\n", " ", ""][random(3)];
  }
  const cut = [];
  for (let at = 0; at < input.length;) {
    const size = random(random(2) ? 5 : 60) + 1;
    cut.push(input.slice(at, at + size));
    at += size;
  }
  const options = { maxLineChars: trial % 2 ? 80 : 65536 };
  if (run(cut, "stdout", options) !== run([input], "stdout", options)) {
    different.push(input);
  }
}
return { different: different.slice(0, 3) };
"""
    )
    assert out["different"] == []


def test_ordinary_text_and_certificates_come_out_unchanged() -> None:
    text = (
        "Build started\n\nrefreshing the token\ndone -- 3 files\n"
        "-----BEGIN CERTIFICATE-----\nMIIBfake\n-----END CERTIFICATE-----\n"
        "-----\nlast line without newline -----BEG"
    )
    out = probe(
        f"""
const text = {text!r};
const changed = [];
for (let at = 0; at <= text.length; at += 1) {{
  if (run([text.slice(0, at), text.slice(at)]) !== text) changed.push(at);
}}
return {{ changed }};
"""
    )
    assert out["changed"] == []


def test_released_text_is_split_for_the_live_view() -> None:
    out = probe(
        r"""
const byteLen = (s) => Buffer.byteLength(s, "utf8");
const text = "a".repeat(8191) + "\u{1F600}" + "b".repeat(9000);
const got = h.splitForLiveView(text);
const cjk = "漢".repeat(4000);
const cjkGot = h.splitForLiveView(cjk);
const emoji = "🔑".repeat(2500);
const emojiGot = h.splitForLiveView(emoji);
return {
  same: got.join("") === text,
  longestBytes: Math.max(...got.map(byteLen)),
  wholePair: got[1].startsWith("\u{1F600}"),
  empty: h.splitForLiveView("").length,
  cjkSame: cjkGot.join("") === cjk,
  cjkMaxBytes: Math.max(...cjkGot.map(byteLen)),
  cjkCounts: cjkGot.length,
  emojiSame: emojiGot.join("") === emoji,
  emojiMaxBytes: Math.max(...emojiGot.map(byteLen)),
  emojiCounts: emojiGot.length,
};
"""
    )
    assert out == {
        "same": True,
        "longestBytes": 8192,
        "wholePair": True,
        "empty": 0,
        "cjkSame": True,
        "cjkMaxBytes": 8190,
        "cjkCounts": 2,
        "emojiSame": True,
        "emojiMaxBytes": 8192,
        "emojiCounts": 2,
    }


def test_private_key_header_without_end_line_stops_hiding_after_the_limit() -> None:
    out = probe(
        r"""
const body = "MIIB" + "Ab3+/9".repeat(10) + "\n";
const under = body.repeat(100);
const over = body.repeat(300);
const hits = [];
const log = `${BEGIN}\n${over}next step ok\ndone`;
const got = run([log], "stdout", { onRedact: (cats) => hits.push(...cats) });
const cuts = [];
for (let size of [1, 7, 64, 4096]) {
  const parts = [];
  for (let at = 0; at < log.length; at += size) {
    parts.push(log.slice(at, at + size));
  }
  cuts.push(run(parts) === got);
}
const escaped = `{"k":"${BEGIN}\\n${"Ab3+".repeat(6000)}"}\nall fine\n`;
return {
  got,
  cuts,
  reported: hits.includes("unfinished_private_key"),
  short: run([`${BEGIN}\n${under}next step ok\n`]) === MARK,
  lastLine: run([`${BEGIN}\n${over}all done`]).endsWith("\nall done"),
  keyOnly: run([`${BEGIN}\n${over}`]) === MARK,
  escaped: run([escaped]),
  shortTail: run([`${BEGIN}\n${over}Ab3+9q==\n`]) === MARK,
  longKeyLine: run([`${BEGIN}\n${over}${"w ".repeat(60)}\nall fine\n`], "stdout",
    { maxLineChars: 80 }),
};
"""
    )
    marker = "***REDACTED***"
    note = f"{marker} [no END line after a private key header; output was dropped]"
    assert out["got"] == f"{marker}\n{note}\nnext step ok\ndone"
    assert out["cuts"] == [True] * 4
    assert out["reported"] is True
    assert out["short"] is True
    assert out["lastLine"] is True
    assert out["keyOnly"] is True
    assert out["shortTail"] is True
    assert out["escaped"] == f'{{"k":"{marker}\n{note}\nall fine\n'
    assert out["longKeyLine"] == f"{marker}\n{note}\nall fine\n"


def test_text_returned_at_the_end_of_a_run_is_appended_in_pieces() -> None:
    out = probe(
        r"""
const filter = h.createStreamingSecretRedactorWithFn(whole);
const held = "a".repeat(20000) + ` --token ${SECRET}`;
const early = filter.chunk("stdout", held);
const tail = filter.finish("stdout");
const appended = [];
const append = h.splitAppendsForLiveView(async (stream, piece) => {
  appended.push([stream, piece]);
});
await append("stdout", tail);
await append("stderr", "");
return {
  early,
  count: appended.length,
  longest: Math.max(...appended.map(([, piece]) => piece.length)),
  same: appended.map(([, piece]) => piece).join("") === tail,
  leaked: tail.includes(SECRET),
};
"""
    )
    assert out == {
        "early": "",
        "count": 3,
        "longest": 8192,
        "same": True,
        "leaked": False,
    }
