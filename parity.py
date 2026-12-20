"""Replay the native HTTP adapter and installed guest against isolated transport."""
import argparse
import base64
import hashlib
import json
from pathlib import Path
import sys

ORIGIN = "https://slack.com"
TOKEN = "fixture-slack-sentinel"
NATIVE = "integration.slack"
ITEM = {"cursor": "itr+1/=", "data": {"channel": "C123", "text": "Café & Co",
        "blocks": [{"type":"section","text":{"type":"mrkdwn","text":"*Hello* <@U123>"}}]}}
LIST = dict(operation="channels", query=[
    dict(name="types", value="public_channel,private_channel"),
    dict(name="limit", value="1"), dict(name="cursor", value="{{ $json.cursor }}")])
SEND = dict(operation="send", body="{{ $json.data }}")
BODY = {"ok": True, "channels": [{"id": "C123"}], "response_metadata": {"next_cursor": "next"}}
RECEIPT = {"ok": True, "channel": "C123", "ts": "123.456", "message": ITEM["data"]}
REVOKED = {"ok": False, "error": "token_revoked"}
EMPTY = {"ok": True, "channels": [], "response_metadata": {"next_cursor": ""}}
MIXED = [{"id": 1}, 2, None, [3], 2]
EXPANDED = [{"id": 1}, {"value": 2}, {"value": None}, {"value": [3]}, {"value": 2}]
OLD_SHA = "b490ab3e253cd33a59bb4fe6bfa514823b962a13524a2c83754bc0b3d53c7246"
SUMMARY = dict(keepOnlySet=True, assignments=[
    dict(name="ok", value="{{ $json.ok }}"),
    dict(name="channels", value="{{ $json.channels }}"),
    dict(name="cursor", value='{{ $json.ok ? $json.response_metadata.next_cursor : "" }}')])


def save_and_reopen(call, flow):
    saved = call("FlowService/SaveFlow", flow=flow, expectedDraftVersion=flow["draftVersion"])["flow"]
    reopened = call("FlowService/GetFlow", id=saved["id"])["flow"]
    assert saved["nodes"] == reopened["nodes"]
    return reopened


def draft_output(call, flow, items, node="out"):
    run = call("RunService/StartRun", flowId=flow["id"], draft=flow, inputJson=json.dumps(items))["runId"]
    call("RunService/WatchRun", runId=run)
    state = call("RunService/GetRun", runId=run)["state"]["run"]
    assert state["status"] == "succeeded", state.get("error")
    result = call("RunService/GetNodeData", runId=run, nodeId=node, side="DATA_SIDE_OUTPUT")
    return json.loads(result.get("itemsJson") or "[]")


def downstream(call, node, credential, raw, expected, items=None):
    flow = call("FlowService/CreateFlow", name="Slack downstream")["flow"]
    start, = flow["nodes"]
    root = "$json.body" if raw else "$json"
    config = dict(SEND, credential=credential)
    if node != NATIVE:
        config["useRawData"] = raw
    output = dict(keepOnlySet=True, assignments=[
        dict(name="ok", value="{{ ROOT.ok }}".replace("ROOT", root)),
        dict(name="result", value="{{ ROOT.ok ? ROOT.ts : ROOT.error }}".replace("ROOT", root))])
    if items:
        output["assignments"].append(dict(name="source", value="{{ $('%s').linked().data.text }}" % start["id"]))
    flow.update(nodes=[start, dict(id="read", type=node, configJson=json.dumps(config)),
                       dict(id="out", type="core.set", configJson=json.dumps(output))],
                edges=[{"from":start["id"], "to":"read"}, {"from":"read", "to":"out"}])
    reopened = save_and_reopen(call, flow)
    step = next(n for n in reopened["nodes"] if n["id"] == "read")
    assert json.loads(step["configJson"]) == config
    assert draft_output(call, reopened, items or [ITEM]) == expected


def upgrade(call, old, kind, credential, calls):
    """Review both operations in a draft and restore the old pins without executing sends."""
    for config in [LIST, SEND]:
        flow = call("FlowService/CreateFlow", name="Slack upgrade")["flow"]
        start, = flow["nodes"]
        step = dict(id="step", type=old, configJson=json.dumps(dict(config, credential=credential)))
        flow.update(nodes=[start, step], edges=[{"from": start["id"], "to": "step"}])
        original = save_and_reopen(call, flow)
        version = original["draftVersion"]
        call("VersionService/PublishFlow", flowId=flow["id"], expectedDraftVersion=version,
             expectedPublishedVersion=original.get("publishedVersion", "0"))
        current = call("FlowService/GetFlow", id=flow["id"])["flow"]
        updated = dict(config, credential=credential, useRawData=True)
        selection = dict(nodeId="step", source=old, target=kind, configJson=json.dumps(updated))
        review = call("FlowService/ReviewPluginUpgrade", flow=current, selection=[selection])
        assert review.get("review") and review.get("patch"), review.get("diagnostics")
        patch, = review["patch"]
        assert patch["target"] == kind and json.loads(patch["configJson"]) == updated
        step = next(n for n in current["nodes"] if n["id"] == "step")
        step.update(type=patch["target"], configJson=patch["configJson"])
        draft = save_and_reopen(call, current)
        assert draft["publishedVersion"] == version
        restored = call("VersionService/RestoreVersion", flowId=flow["id"], version=version,
                        expectedDraftVersion=draft["draftVersion"])["flow"]
        assert restored["nodes"] == original["nodes"] and not calls
    print("0.1.0 -> 0.2.0 draft review and rollback passed for channels and send", flush=True)


def retry_read(call, kind, credential):
    """Prove an operator can still opt into retries on a read."""
    flow = call("FlowService/CreateFlow", name="Retry Slack channel read")["flow"]
    start, = flow["nodes"]
    step = dict(id="step", type=kind, configJson=json.dumps(dict(LIST, credential=credential)),
                settings=dict(retry=dict(maxAttempts=2, backoff="BACKOFF_FIXED", delayMs=100, maxDelayMs=100)))
    flow.update(nodes=[start, step], edges=[{"from": start["id"], "to": "step"}])
    assert draft_output(call, save_and_reopen(call, flow), [ITEM], "step") == [BODY]


def check(api, args):
    calls = []
    mode = "list"

    def respond(method, path, headers, raw):
        calls.append((method, path, headers.get("Content-Type"), raw))
        assert headers["x-fixture-origin"] == ORIGIN
        if mode == "header":
            assert headers["X-Api-Key"] == TOKEN
        else:
            assert headers["Authorization"] == "Bearer " + TOKEN
        if mode in ["denied", "rate"]:
            return (403 if mode == "denied" else 429), {"error": TOKEN}
        if mode == "lost":
            return None, None
        if mode == "retry-read" and len(calls) == 1:
            return 429, {"error":"ratelimited"}
        if mode == "pages":
            return 200, BODY if len(calls) == 1 else EMPTY
        if mode == "channels-empty":
            return 200, EMPTY
        if mode == "mixed":
            return 200, [] if len(calls) == 1 else MIXED
        if mode == "no-items":
            return 200, []
        if mode == "send-batch":
            return 200, {"ok":True, "ts":json.loads(raw)["text"]}
        if mode == "partial" and len(calls) == 16:
            return 429, {"error":TOKEN}
        if mode == "item-limit":
            return 200, [0] * 100_000 if len(calls) == 16 else [{}]
        if mode == "byte-limit":
            # Two 8 MiB objects exceed the limit only by the JSON array framing.
            return 200, b'{"s":"' + b'x' * (8*1024*1024 - 8) + b'"}' if len(calls) in (1,16) else []
        if mode == "invalid":
            return 200, b"not-json"
        if mode in ["boundary","oversize"]:
            return 200, json.dumps(BODY).encode().ljust(10*1024*1024 + int(mode == "oversize"))
        if mode == "empty":
            return 204, b""
        if mode == "echo":
            return 200, {"token":TOKEN}, {"X-Echo":TOKEN}
        if mode == "revoked":
            return 200, REVOKED
        return 200, RECEIPT if method == "POST" else BODY, {"X-Request-Id":"fixture"}

    def account(call, origin=ORIGIN):
        return call("CredentialService/CreateCredential", name="Bearer "+origin, type="httpBearer",
                    fields=dict(origin=origin, token=TOKEN))["credential"]["id"]

    if args.migration:
        with api.tenant(respond) as call:
            rows = api.native_resume(call, NATIVE, dict(LIST, credential=account(call)), [ITEM])
            assert rows[0]["body"] == BODY
    with api.tenant(respond) as call:
        if args.previous:
            assert hashlib.sha256(args.previous.read_bytes()).hexdigest() == OLD_SHA
            previous = api.install(call, args.previous)
            old, = previous["kinds"]
            old_activation = dict(package="slack", version=previous["version"], installation=previous["installation"],
                                  enabled=True, hosts=["slack.com"], allowCredential=True, acknowledgeUnsigned=True)
            call("PluginService/SetPluginActivation", **old_activation)
        plugin = api.install(call, args.bundle, "wormation/plugin-slack" if args.marketplace else None)
        kind, = plugin["kinds"]
        component = base64.b64decode(json.loads(args.bundle.read_bytes())["component"])
        assert kind == "tenantpkg.slack.slack.messages@0.2.0:" + hashlib.sha256(component).hexdigest()
        activation = dict(package="slack", version=plugin["version"], installation=plugin["installation"],
                          enabled=True, hosts=["slack.com"], allowCredential=True, acknowledgeUnsigned=True)
        credential = account(call)
        if args.previous:
            # Warm the old component before requesting a breakpoint: a cold
            # compilation delay can itself consume the first step attempt.
            calls.clear()
            baseline = api.run(call, old, dict(LIST, credential=credential), [ITEM])
            assert len(calls) == 1 and json.loads(baseline["itemsJson"])[0]["body"] == BODY
            calls.clear()
            paused = api.resume_snapshot(call, old, dict(LIST, credential=credential), [ITEM],
                                         before_resume=lambda: call("PluginService/SetPluginActivation", **activation))
            assert len(calls) == 1 and json.loads(paused["itemsJson"])[0]["body"] == BODY
            print("Paused 0.1.0 read retained its envelope across activation", flush=True)
        else:
            call("PluginService/SetPluginActivation", **activation)
        smoke = {"format":1, "variables":{}, "flows":[{
            "key":"ee843edf-373a-410d-911a-ae85b90bb6d7", "name":"Slack · list channels",
            "credentials":[{"type":"httpBearer","name":"Slack smoke account"}],
            "settings":{"tags":["node-smoke-test"]},
            "definition":{"edges":[{"from":"start","to":"read"},{"from":"read","to":"out"}],"nodes":[
                {"id":"start","type":"trigger.start","position":{"x":0,"y":0},"config":{}},
                {"id":"read","type":kind,"position":{"x":270,"y":0},
                  "config":{"operation":"channels","credential":"rustmation:credential:0",
                            "query":[{"name":"limit","value":"1"}]}},
                {"id":"out","type":"core.set","position":{"x":540,"y":0},"config":SUMMARY}
            ]}}]}
        if args.marketplace or not args.export_smoke:
            assert json.loads(Path("smoke.json").read_text()) == smoke
        flow_id, = call("VersionService/ImportBundle",bundleJson=json.dumps(smoke))["flowIds"]
        wrong = account(call, "https://other.invalid")
        header = call("CredentialService/CreateCredential", name="Header", type="httpHeader",
                      fields=dict(origin=ORIGIN, header="X-Api-Key",value=TOKEN))["credential"]["id"]
        print(kind, hashlib.sha256(args.bundle.read_bytes()).hexdigest(), flush=True)
        calls.clear()
        if args.previous:
            upgrade(call, old, kind, credential, calls)
        imported = call("FlowService/GetFlow", id=flow_id)["flow"]
        step = next(n for n in imported["nodes"] if n["id"] == "read")
        step["configJson"] = json.dumps(dict(json.loads(step["configJson"]), credential=credential))
        imported = save_and_reopen(call, imported)
        assert draft_output(call, imported, [{}]) == [dict(ok=True, channels=BODY["channels"], cursor="next")]
        assert len(calls) == 1 and calls[0][:2] == ("GET", "/api/conversations.list?limit=1")
        mode = "pages"
        calls.clear()
        page = dict(operation="channels", credential=credential,
                    query=[dict(name="cursor", value="{{ $json.response_metadata.next_cursor }}")])
        imported["nodes"].append(dict(id="next", type=kind, configJson=json.dumps(page)))
        imported["edges"].append({"from":"read", "to":"next"})
        assert draft_output(call, save_and_reopen(call, imported), [{}], "next") == [EMPTY]
        assert len(calls) == 2 and calls[1][:2] == ("GET", "/api/conversations.list?cursor=next")
        print("Imported smoke and cursor draft passed", flush=True)
        mode = "retry-read"
        calls.clear()
        retry_read(call, kind, credential)
        assert len(calls) == 2 and calls[0] == calls[1] and calls[0][0] == "GET"
        print("Operator-enabled read retry: 2 GETs after an initial 429", flush=True)
        for mode, config, count, ok in [
            ("list",LIST,1,True), ("header",LIST,1,True),
            ("first",dict(operation="channels",body="{"),1,True),
            ("send",SEND,1,True), ("default",{},1,True),
            ("embedded",dict(SEND,body='{"channel":"{{ $json.data.channel }}","text":"Hi"}'),1,True),
            ("revoked",SEND,1,True),
            ("malformed",dict(SEND,body="{"),0,False), ("invalid",LIST,1,False),
            ("denied",LIST,1,False), ("rate",SEND,1,False), ("empty",LIST,1,True),
            ("wrong",LIST,0,False), ("echo",LIST,1,True),
            ("boundary",LIST,1,True), ("oversize",LIST,1,False), ("batch",LIST,16,True),
            ("channels-empty",LIST,1,True), ("lost",SEND,1,False)
        ]:
            variants_seen = []
            selected = {"header":header, "wrong":wrong}.get(mode, credential)
            variants = [(NATIVE, config), (kind, dict(config, useRawData=True)), (kind, config)]
            for node, settings in variants:
                calls.clear()
                result = api.run(call, node, dict(settings,credential=selected), [ITEM]*(16 if mode=="batch" else 1))
                assert TOKEN not in json.dumps(result)
                assert len(calls)==count and result["status"]==("succeeded" if ok else "failed"), (
                    mode,node,len(calls),result.get("error"))
                if mode in ("rate", "lost"):
                    # api.run supplies no retry settings. Count the actual posts
                    # after the run has finished, including a lost acknowledgement.
                    post, = calls
                    assert post[:2] == ("POST", "/api/chat.postMessage")
                    assert json.loads(post[3]) == ITEM["data"]
                    if mode == "rate":
                        assert "429" in result["error"]
                rows = json.loads(result.get("itemsJson") or "[]")
                if node == NATIVE or settings.get("useRawData"):
                    for row in rows:
                        row["headers"].pop("date",None)
                variants_seen.append((calls.copy(),rows))
            native, full, direct = variants_seen
            assert native == full, mode
            assert native[0] == direct[0], mode
            expected = {"empty":{}, "echo":{"token":"[redacted]"}, "revoked":REVOKED,
                        "channels-empty":EMPTY}.get(mode, BODY if config.get("operation") == "channels" else RECEIPT)
            assert rows == ([expected]*count if ok else []), (mode,rows)
            if mode=="send":
                assert calls[0][:2] == ("POST","/api/chat.postMessage")
                assert json.loads(calls[0][3])==ITEM["data"]
            if mode=="default":
                assert json.loads(calls[0][3]) == {}
            if mode=="list":
                assert calls[0][:2] == ("GET","/api/conversations.list?types=public_channel%2Cprivate_channel&limit=1&cursor=itr%2B1%2F%3D")
            print(mode,count,"requests per implementation",flush=True)
        mode = "revoked"
        for node, raw in [(NATIVE,True), (kind,True), (kind,False)]:
            calls.clear()
            downstream(call,node,credential,raw,[dict(ok=False,result="token_revoked")])
            assert len(calls) == 1
        batch = [dict(data=dict(channel="C123",text=str(i))) for i in range(17)]
        mode = "send-batch"
        for raw in [False, True]:
            calls.clear()
            downstream(call,kind,credential,raw,[dict(ok=True,result=str(i),source=str(i)) for i in range(17)],batch)
            assert [json.loads(c[3]) for c in calls] == [i["data"] for i in batch]
        mode = "partial"
        for collect in [False, True]:
            calls.clear()
            result = api.run(call,kind,dict(SEND,credential=credential),batch,collect=collect)
            assert TOKEN not in json.dumps(result)
            assert len(calls) == (17 if collect else 16)
            assert [json.loads(c[3]) for c in calls] == [i["data"] for i in batch[:len(calls)]]
            if collect:
                failure, = result["failures"]
                assert "429" in failure["error"] and batch[15] == failure["item"]
                assert json.loads(result["itemsJson"]) == [RECEIPT]*16
            else:
                assert result["status"] == "failed" and "429" in result["error"]
        mode = "mixed"
        for raw in [False,True]:
            calls.clear()
            result = api.run(call,kind,dict(LIST,credential=credential,useRawData=raw),[ITEM,ITEM])
            rows = json.loads(result["itemsJson"])
            assert len(calls) == 2
            if raw:
                assert [r["body"] for r in rows] == [[],MIXED]
            else:
                assert rows == EXPANDED
        mode = "no-items"
        calls.clear()
        assert draft_output(call, imported, [{}], "next") == [] and len(calls) == 1
        for mode, reason in [("item-limit", "100,000"), ("byte-limit", "16 MiB")]:
            calls.clear()
            result = api.run(call,kind,dict(LIST,credential=credential),[ITEM]*17)
            assert len(calls) == 16 and reason in result["error"], result.get("error")
        calls.clear()
        result = api.run(call,kind,dict(SEND,credential=credential,useRawData="true"),[ITEM])
        assert not calls and result["status"] == "failed", result
        print("Saved modes, guarded receipts, stop/collect, mixed and empty arrays, limit and invalid flag passed",flush=True)
        calls.clear()
        def withdraw():
            call("PluginService/SetPluginActivation",**dict(activation,allowCredential=False))
        result = api.resume_snapshot(call,kind,dict(SEND,credential=credential),[ITEM],before_resume=withdraw)
        assert result["status"]=="failed" and not calls and TOKEN not in json.dumps(result)
        call("PluginService/SetPluginActivation",**activation)
        if args.migration:
            for selected, base, replacement in [(credential,ORIGIN,header),(wrong,ORIGIN,wrong),
                                                  (credential,"https://other.invalid",credential)]:
                flow=call("FlowService/CreateFlow",name="Slack blocker")["flow"]
                start,=flow["nodes"]
                flow.update(nodes=[start,dict(id="step",type=NATIVE,
                    configJson=json.dumps(dict(LIST,credential=selected,baseUrl=base)))],
                    edges=[{"from":start["id"],"to":"step"}])
                saved=call("FlowService/SaveFlow",flow=flow,expectedDraftVersion=flow["draftVersion"])["flow"]
                preview=call("FlowService/ReviewPluginReplacement",flowId=saved["id"],nodeId="step",
                             draftVersion=saved["draftVersion"],credentialId=replacement)
                assert preview["blockers"] and not preview.get("review")
            for config, selected in [(LIST, credential),(SEND, header)]:
                api.migration(call,[(NATIVE,selected),(old,selected)],config,old_activation)
            assert not calls
        print("Post-enqueue credential revocation passed",flush=True)
        other=call("TeamService/CreateTenant",name="Second",slug="second")["tenantId"]
        call("TeamService/SwitchTenant",tenantId=other)
        assert not call("PluginService/ListPlugins").get("plugins")
        try:
            api.run(call,kind,dict(SEND,credential=credential),[ITEM])
        except RuntimeError as err:
            assert TOKEN not in str(err)
        else:
            raise AssertionError("foreign Slack node unexpectedly admitted")
        assert not calls
        print("Tenant isolation passed",flush=True)
        if args.export_smoke:
            args.export_smoke.write_text(json.dumps(smoke,ensure_ascii=False,indent=2)+"\n")


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wormation",type=Path,default=Path("../../wormation"))
    parser.add_argument("--bundle",type=Path,default=Path("target/slack.wormation-plugin"))
    parser.add_argument("--export-smoke",type=Path)
    parser.add_argument("--previous",type=Path,help="Published slack-0.1.0 bundle for upgrade and rollback")
    parser.add_argument("--migration",action="store_true")
    parser.add_argument("--marketplace",action="store_true")
    args=parser.parse_args()
    if args.migration and not args.previous:
        parser.error("--migration requires --previous for the approved native replacement")
    sys.path.insert(0,str(args.wormation.resolve()/"crates/plugin-host/fixtures"))
    import integration
    check(integration,args)
