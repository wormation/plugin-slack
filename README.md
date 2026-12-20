# Slack for Wormation

Install `slack` 0.2.0 on Wormation v0.31.0 or later with protocol 0.3 active on
the fleet. Verify the bundle SHA-256 against its release digest and follow
your tenant's signing policy. Approve `slack.com` and HTTP credential
access. Select an HTTP Bearer credential for `https://slack.com` with the
intended workspace's bot token. The worker applies it to requests.

## Use `slack.messages`

Import `smoke.json`, bind the credential and run with one item (`{}`).
The flow requests one public channel using `channels:read` and maps `ok`,
`channels` and the next cursor. It never posts a message. **List channels**
(`channels`) calls `GET /api/conversations.list` once per input. Set query
pairs such as `types`, `limit` and `cursor`. For private channels also grant
`groups:read`. Each page is one item, even if `channels` is empty. Check
`{{ $json.ok }}` and pass a nonempty `{{ $json.response_metadata.next_cursor }}`
as `cursor` for the next page. Stop when Slack returns an empty cursor.

**Send message** (`send`, the default) posts one JSON payload per item to
`/api/chat.postMessage`. Grant `chat:write` and invite the bot to the
channel. Use a mapped object (`{{ $json.data }}`) or JSON such as:

```json
{"channel":"C123","text":"*Build* {{ $json.result }}","mrkdwn":true}
```

The default payload is `{}`. A successful post returns the Slack receipt.
Check `{{ $json.ok }}` before using `{{ $json.ts }}`. HTTP 200 with
`ok: false` is a normal output: use `{{ $json.ok ? $json.ts : $json.error }}`.
HTTP failures including 429, malformed JSON and lost responses take the
error path. With default settings, the node sends one request per attempted
item and does not retry these failures. **Retry on failure** is opt-in. You
can enable it for channel reads. Leave it off for **Send message**: retrying
the node can duplicate earlier posts in a failed batch. If a reply is lost
or a worker stops during a send, the post may already exist. Check Slack
before rerunning the node.

## Breaking changes and migration from 0.1.0

1. Approve and enable 0.2.0 separately. Keep the prior version, credential,
   grants and compatible workers available for pinned flows and queued runs.
   The native `integration.slack` replacement still targets 0.1.0.
2. Review the upgrade in a draft. Confirm the same workspace, credential,
   query and payload. Existing retry settings still apply. Disable any
   configured retries on writes before running the draft.
3. Slack data is now returned directly. Change `{{ $json.body.ok }}` to
   `{{ $json.ok }}` and remove the same `body.` prefix from receipt, error
   and cursor mappings. To retain legacy mappings, enable **Raw data (full
   response)** (`useRawData: true`). This returns one redacted
   `{status, headers, body}` per successful request, including an empty array.
   The checkbox accepts only booleans and defaults to `false`.
4. Save and reopen the draft. Review expression results and downstream action
   counts before publishing. To roll back, discard the draft or restore and
   republish the previous revision. Restoring a revision does not undo posts.

Direct output splits only a top-level array, preserving order and duplicates.
`[]` emits no items and skips downstream actions. Objects retain nested arrays
and business keys. Scalars and non-object array elements use `value`; a
top-level null or an empty HTTP body emits `{}`. Each result keeps its input
origin. The worker deadline, 100,000-item limit and 16 MiB serialized output
budget span all windows. Lower host limits apply. Keep custom base URLs,
batches above 1,024 inputs and responses over 10 MiB native.

## Verification

Use the matching debug server and the isolated worker built with
`python3 crates/plugin-host/fixtures/mock_worker.py` in the core checkout.
From this checkout, with a fresh bundle path, run:

```sh
cargo fmt --check
cargo clippy --locked --all-targets -- -D warnings
cargo test --locked
sh build.sh
wasm-tools component wit plugin.wasm
../../wormation/target/debug/wormation-server plugin pack \
  --manifest manifest.toml --component plugin.wasm --output target/slack.wormation-plugin
python3 -B parity.py --wormation ../../wormation --export-smoke smoke.json
```

The guest uses SDK 0.3.0 and exports `wormation:node/node@0.3.0`. Parity uses
disposable Postgres and a loopback service. Use `--bundle PATH` for a CI
candidate. Omit `--export-smoke` to verify the checked-in pin. Supply
`--previous PATH` with the published 0.1.0 bundle to verify draft upgrades
and rollback. `--migration` additionally checks the old native replacement
with that bundle. Use `--marketplace` only for a published candidate.

Releases use the [Wormation release action](https://github.com/wormation/plugin-release-action) on version tags matching the package manifest.
