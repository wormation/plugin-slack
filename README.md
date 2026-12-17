# Slack for Wormation

Install `slack` on Wormation v0.31.0 or later with protocol 0.3 active on
the fleet. Verify the bundle SHA-256 against its release digest and follow
your tenant's signing policy. Approve `slack.com` and HTTP credential
access. Select an HTTP Bearer credential for `https://slack.com` with the
intended workspace's bot token. The worker applies it to requests.

## Use `slack.messages`

Import `smoke.json`, bind the credential and run with one item (`{}`).
The flow lists one public channel using `channels:read`. **List channels**
(`channels`) calls `GET /api/conversations.list` once per input. Set query
pairs such as `types`, `limit` and `cursor`. For private channels also grant
`groups:read`. Pass a nonempty `{{ $json.body.response_metadata.next_cursor }}`
as `cursor` for the next page.

**Send message** (`send`, the default) posts one JSON payload per item to
`/api/chat.postMessage`. Grant `chat:write` and invite the bot to the
channel. Use a mapped object (`{{ $json.data }}`) or JSON such as:

```json
{"channel":"C123","text":"*Build* {{ $json.result }}","mrkdwn":true}
```

The default payload is `{}`. Outputs contain `status`, `headers` and `body`.
Check `{{ $json.body.ok }}` before using `{{ $json.body.ts }}`: HTTP 200
with `ok: false` is a normal output with `{{ $json.body.error }}`. HTTP
failures including 429 take the error path. Check Slack before retrying an
uncertain write to avoid duplicate posts.

## Migration and verification

Review the native `integration.slack` draft replacement and confirm the same
workspace credential, query and payload before applying. Publish separately.
To roll back, discard the draft or restore and republish the native revision.
Keep custom base URLs, batches above 1,024 items and bodies exceeding 10 MiB
native. The worker deadline and total output budget span all items.

Run `cargo test --locked`, `sh build.sh`, then `wormation-server plugin pack
--manifest manifest.toml --component plugin.wasm --output target/slack.wormation-plugin`.
With the debug server and isolated worker built via
`python3 crates/plugin-host/fixtures/mock_worker.py` in the core checkout,
run `python3 -B parity.py --wormation ../../wormation`. This uses a disposable
tenant and mock transport. Supply `--bundle PATH --export-smoke smoke.json`
for a CI candidate. For a published asset with a matching core replacement
catalog use `--bundle PATH --marketplace --migration`.

Releases use the [Wormation release action](https://github.com/wormation/plugin-release-action) on version tags matching the package manifest.
